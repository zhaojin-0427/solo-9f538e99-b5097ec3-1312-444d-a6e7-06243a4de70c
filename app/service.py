"""Domain logic for the sound-film re-scan order service.

Vocabulary used throughout:
  * shift   – 班次.  Carries the two hard limits: loads and scanned frames.
  * order   – 返扫单 for one reel.  One order holds several shots.
  * shot    – 镜头.  A contiguous picture range; its sound range is the
              picture range shifted by the order's fixed offset.
  * scan    – 一趟/装片.  One contiguous picture segment actually scanned.
  * pass    – 计划中的一趟 from the planner (before it is claimed).

Accounting rules implemented here:
  * A claim charges the *whole* segment length plus one load, immediately.
    A failed pass is never refunded.
  * Only one scan may be open per order; the next claim waits for the report.
  * Reports list the frames actually read on each path.  A report is idempotent
    (same body -> one accounting entry) and immutable (different body -> 409).
  * The planner rebuilds from confirmed reads and the remaining shift allowance;
    it bridges gaps only when the load limit forces it (scanned gaps are charged).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

from . import db


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details

    def payload(self) -> dict[str, Any]:
        body: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details is not None:
            body["details"] = self.details
        return body


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def compress_frames(frames: Iterable[int]) -> list[list[int]]:
    """Collapse a set of frame numbers into inclusive [start, end] ranges."""
    nums = sorted(set(frames))
    if not nums:
        return []
    out: list[list[int]] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
            continue
        out.append([start, prev])
        start = prev = n
    out.append([start, prev])
    return out


# ---------------------------------------------------------------------------
# shifts
# ---------------------------------------------------------------------------


def create_shift(label: str | None, max_loads: int, max_frames: int) -> dict[str, Any]:
    with db.tx() as conn:
        cur = conn.execute(
            "INSERT INTO shifts (label, max_loads, max_frames, created_at) VALUES (?, ?, ?, ?)",
            (label, max_loads, max_frames, _now()),
        )
        shift_id = int(cur.lastrowid)
        row = _shift_row(conn, shift_id)
    return _shift_view(row)


def get_shift(shift_id: int) -> dict[str, Any]:
    conn = db.connect()
    try:
        row = _shift_row(conn, shift_id)
        if row is None:
            raise ApiError(404, "SHIFT_NOT_FOUND", f"班次 {shift_id} 不存在")
        return _shift_view(row)
    finally:
        conn.close()


def _shift_row(conn: sqlite3.Connection, shift_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM shifts WHERE id = ?", (shift_id,)).fetchone()


def _shift_view(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "label": row["label"],
        "max_loads": row["max_loads"],
        "max_frames": row["max_frames"],
        "loads_used": row["loads_used"],
        "frames_used": row["frames_used"],
        "remaining": {
            "loads": row["max_loads"] - row["loads_used"],
            "frames": row["max_frames"] - row["frames_used"],
        },
        "created_at": row["created_at"],
    }


# ---------------------------------------------------------------------------
# orders
# ---------------------------------------------------------------------------


def create_order(
    shift_id: int,
    reel_code: str,
    offset: int,
    shots: list[dict[str, Any]],
) -> dict[str, Any]:
    codes: set[str] = set()
    prepared: list[dict[str, Any]] = []

    for shot in shots:
        code = str(shot["code"]).strip()
        if not code:
            raise ApiError(422, "INVALID_SHOT", "镜头编号不能为空")
        if code in codes:
            raise ApiError(422, "INVALID_SHOT", f"镜头编号重复: {code}")
        codes.add(code)

        pic_start = int(shot["pic_start"])
        pic_end = int(shot["pic_end"])
        if pic_start < 0 or pic_end < pic_start:
            raise ApiError(
                422,
                "INVALID_SHOT_RANGE",
                f"镜头 {code} 的画格范围无效: {pic_start}-{pic_end}",
            )
        sound_start = pic_start + offset
        sound_end = pic_end + offset
        if sound_start < 0:
            raise ApiError(
                422,
                "INVALID_SOUND_RANGE",
                f"镜头 {code} 的声带范围经偏移后为负: {sound_start}",
            )

        pre_pic = sorted({int(f) for f in shot.get("pre_read_pic", [])})
        pre_sound = sorted({int(f) for f in shot.get("pre_read_sound", [])})
        bad_pic = [f for f in pre_pic if not (pic_start <= f <= pic_end)]
        if bad_pic:
            raise ApiError(
                422,
                "INVALID_PRE_READ",
                f"镜头 {code} 的已读画格超出画幅范围",
                {"frame_path": "pic", "frames": bad_pic},
            )
        bad_sound = [f for f in pre_sound if not (sound_start <= f <= sound_end)]
        if bad_sound:
            raise ApiError(
                422,
                "INVALID_PRE_READ",
                f"镜头 {code} 的已读声带格超出声幅范围",
                {"frame_path": "sound", "frames": bad_sound},
            )
        prepared.append(
            {
                "code": code,
                "pic_start": pic_start,
                "pic_end": pic_end,
                "sound_start": sound_start,
                "sound_end": sound_end,
                "pre_pic": pre_pic,
                "pre_sound": pre_sound,
            }
        )

    # Overlapping picture ranges would make a frame ambiguous for delivery
    # marking, so reject them up front.
    ordered = sorted(prepared, key=lambda s: s["pic_start"])
    for prev, cur in zip(ordered, ordered[1:]):
        if cur["pic_start"] <= prev["pic_end"]:
            raise ApiError(
                422,
                "SHOTS_OVERLAP",
                f"镜头 {prev['code']} 与 {cur['code']} 的画格范围重叠",
                {
                    "first": {"code": prev["code"], "range": [prev["pic_start"], prev["pic_end"]]},
                    "second": {"code": cur["code"], "range": [cur["pic_start"], cur["pic_end"]]},
                },
            )

    with db.tx() as conn:
        shift = _shift_row(conn, shift_id)
        if shift is None:
            raise ApiError(404, "SHIFT_NOT_FOUND", f"班次 {shift_id} 不存在")
        exists = conn.execute(
            "SELECT id FROM orders WHERE shift_id = ? AND reel_code = ?",
            (shift_id, reel_code),
        ).fetchone()
        if exists:
            raise ApiError(
                409,
                "REEL_ALREADY_ORDERED",
                f"该班次下胶片 {reel_code} 已有返扫单",
                {"order_id": exists["id"]},
            )

        cur = conn.execute(
            """
            INSERT INTO orders
                (shift_id, reel_code, offset, created_at, original_shift_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (shift_id, reel_code, offset, _now(), shift_id),
        )
        order_id = int(cur.lastrowid)

        for shot in prepared:
            cur = conn.execute(
                """
                INSERT INTO shots
                    (order_id, code, pic_start, pic_end, sound_start, sound_end)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    shot["code"],
                    shot["pic_start"],
                    shot["pic_end"],
                    shot["sound_start"],
                    shot["sound_end"],
                ),
            )
            shot_id = int(cur.lastrowid)
            for frame in shot["pre_pic"]:
                _insert_read(conn, order_id, "pic", frame, "preread", None)
            for frame in shot["pre_sound"]:
                _insert_read(conn, order_id, "sound", frame, "preread", None)

        _refresh_shot_statuses(conn, order_id)
        detail = _order_detail(conn, order_id)
    return detail


def _insert_read(
    conn: sqlite3.Connection,
    order_id: int,
    path: str,
    frame: int,
    source: str,
    scan_id: int | None,
) -> bool:
    """Insert a read; return True only if this frame was not read before."""
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO reads (order_id, path, frame_no, source, scan_id)
        VALUES (?, ?, ?, ?, ?)
        """,
        (order_id, path, frame, source, scan_id),
    )
    return cur.rowcount == 1


def _reads(conn: sqlite3.Connection, order_id: int, path: str) -> set[int]:
    rows = conn.execute(
        "SELECT frame_no FROM reads WHERE order_id = ? AND path = ?",
        (order_id, path),
    )
    return {int(r["frame_no"]) for r in rows}


def _shot_missing(shot: sqlite3.Row, pic_read: set[int], sound_read: set[int]) -> tuple[list[int], list[int]]:
    missing_pic = [f for f in range(shot["pic_start"], shot["pic_end"] + 1) if f not in pic_read]
    missing_sound = [
        f for f in range(shot["sound_start"], shot["sound_end"] + 1) if f not in sound_read
    ]
    return missing_pic, missing_sound


def _refresh_shot_statuses(conn: sqlite3.Connection, order_id: int) -> None:
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    pic_read = _reads(conn, order_id, "pic")
    sound_read = _reads(conn, order_id, "sound")
    shots = list(conn.execute("SELECT * FROM shots WHERE order_id = ? ORDER BY pic_start, id", (order_id,)))
    all_done = True
    for shot in shots:
        missing_pic, missing_sound = _shot_missing(shot, pic_read, sound_read)
        status = "deliverable" if not missing_pic and not missing_sound else "pending"
        if status != shot["status"]:
            conn.execute("UPDATE shots SET status = ? WHERE id = ?", (status, shot["id"]))
        if status != "deliverable":
            all_done = False
    status = "complete" if shots and all_done else "open"
    conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))


# ---------------------------------------------------------------------------
# order detail
# ---------------------------------------------------------------------------


def get_order(order_id: int) -> dict[str, Any]:
    conn = db.connect()
    try:
        return _order_detail(conn, order_id)
    finally:
        conn.close()


def _order_detail(conn: sqlite3.Connection, order_id: int) -> dict[str, Any]:
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None:
        raise ApiError(404, "ORDER_NOT_FOUND", f"返扫单 {order_id} 不存在")
    shift = _shift_row(conn, order["shift_id"])
    pic_read = _reads(conn, order_id, "pic")
    sound_read = _reads(conn, order_id, "sound")

    shot_views: list[dict[str, Any]] = []
    deliverable: list[str] = []
    for shot in conn.execute(
        "SELECT * FROM shots WHERE order_id = ? ORDER BY pic_start, id", (order_id,)
    ):
        missing_pic, missing_sound = _shot_missing(shot, pic_read, sound_read)
        if shot["status"] == "deliverable":
            deliverable.append(shot["code"])
        shot_views.append(
            {
                "code": shot["code"],
                "status": shot["status"],
                "pic_range": [shot["pic_start"], shot["pic_end"]],
                "sound_range": [shot["sound_start"], shot["sound_end"]],
                "pic_frames_total": shot["pic_end"] - shot["pic_start"] + 1,
                "sound_frames_total": shot["sound_end"] - shot["sound_start"] + 1,
                "pic_frames_read": (shot["pic_end"] - shot["pic_start"] + 1) - len(missing_pic),
                "sound_frames_read": (shot["sound_end"] - shot["sound_start"] + 1) - len(missing_sound),
                "missing_pic_ranges": compress_frames(missing_pic),
                "missing_sound_ranges": compress_frames(missing_sound),
                "missing_pic_frames": len(missing_pic),
                "missing_sound_frames": len(missing_sound),
            }
        )

    scans = []
    for scan in conn.execute(
        "SELECT * FROM scans WHERE order_id = ? ORDER BY seq", (order_id,)
    ):
        scans.append(_scan_view(scan))

    handovers = [
        _handover_view(conn, row)
        for row in conn.execute(
            "SELECT * FROM handovers WHERE order_id = ? ORDER BY id", (order_id,)
        )
    ]

    # Charges split by the shift that actually paid each pass.  Old debts
    # stay with the old shift even after the reel moves on.
    charges_by_shift: dict[int, dict[str, int]] = {}
    for scan in conn.execute(
        "SELECT charged_shift_id, COUNT(*) AS loads, SUM(frames_charged) AS frames "
        "FROM scans WHERE order_id = ? GROUP BY charged_shift_id",
        (order_id,),
    ):
        charges_by_shift[int(scan["charged_shift_id"])] = {
            "loads": int(scan["loads"]),
            "frames": int(scan["frames"] or 0),
        }
    charges_view = [
        {
            "shift": _shift_view(_shift_row(conn, shift_id)),
            "loads": item["loads"],
            "frames": item["frames"],
        }
        for shift_id, item in sorted(charges_by_shift.items())
    ]

    return {
        "id": order["id"],
        "reel_code": order["reel_code"],
        "offset": order["offset"],
        "status": order["status"],
        "created_at": order["created_at"],
        "shift": _shift_view(shift),
        "current_shift_id": order["shift_id"],
        "original_shift_id": order["original_shift_id"],
        "handover_count": order["handover_count"],
        "handed_over": order["handover_count"] > 0,
        "handovers": handovers,
        "usage": {"loads": order["loads_used"], "frames": order["frames_used"]},
        "charges_by_shift": charges_view,
        "shots": shot_views,
        "deliverable_shots": deliverable,
        "pending_shots": [s["code"] for s in shot_views if s["status"] != "deliverable"],
        "scans": scans,
    }


def _handover_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    from_shift = _shift_row(conn, row["from_shift_id"])
    to_shift = _shift_row(conn, row["to_shift_id"])
    open_scan = None
    if row["open_scan_id"] is not None:
        scan = conn.execute(
            "SELECT * FROM scans WHERE id = ?", (row["open_scan_id"],)
        ).fetchone()
        if scan is not None:
            open_scan = {
                "scan_id": scan["id"],
                "seq": scan["seq"],
                "status_at_handover": scan["status"],
            }
    return {
        "id": row["id"],
        "reel_code": row["reel_code"],
        "from_shift": _shift_view(from_shift),
        "to_shift": _shift_view(to_shift),
        "open_scan": open_scan,
        "note": row["note"],
        "created_at": row["created_at"],
    }


def _scan_view(scan: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": scan["id"],
        "seq": scan["seq"],
        "status": scan["status"],
        "pic_range": [scan["pic_start"], scan["pic_end"]],
        "sound_range": [scan["sound_start"], scan["sound_end"]],
        "frames_charged": scan["frames_charged"],
        # Which shift pays for this pass.  Settled at claim time and frozen,
        # so a later handover never moves old charges onto the new shift.
        "charged_shift_id": scan["charged_shift_id"],
        "pic_read_count": scan["pic_read_count"],
        "sound_read_count": scan["sound_read_count"],
        "note": scan["note"],
        "created_at": scan["created_at"],
        "reported_at": scan["reported_at"],
    }


# ---------------------------------------------------------------------------
# reel handover between shifts (接卷)
# ---------------------------------------------------------------------------


def handover_reel(
    order_id: int,
    from_shift_id: int,
    to_shift_id: int,
    note: str | None,
) -> dict[str, Any]:
    """Hand a reel over to the next shift, keeping the original order number.

    Rejections (the original order keeps being processed unchanged):
      * the order or either shift does not exist;
      * the order's current shift is not ``from_shift_id`` (交出班次不符);
      * both shifts are the same one;
      * the taking-over shift already holds an order for the same reel.
    An unreported pass does not block the handover: it stays reportable under
    its original scan id and is still charged to the shift that claimed it.
    """
    with db.tx() as conn:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise ApiError(404, "ORDER_NOT_FOUND", f"返扫单 {order_id} 不存在")

        from_shift = _shift_row(conn, from_shift_id)
        if from_shift is None:
            raise ApiError(404, "SHIFT_NOT_FOUND", f"交出班次 {from_shift_id} 不存在")
        to_shift = _shift_row(conn, to_shift_id)
        if to_shift is None:
            raise ApiError(404, "SHIFT_NOT_FOUND", f"接手班次 {to_shift_id} 不存在")

        if from_shift_id == to_shift_id:
            raise ApiError(
                422,
                "SAME_SHIFT_HANDOVER",
                "交出班次与接手班次不能相同",
                {"shift_id": from_shift_id},
            )

        if order["shift_id"] != from_shift_id:
            current = _shift_row(conn, order["shift_id"])
            raise ApiError(
                409,
                "FROM_SHIFT_MISMATCH",
                "交出班次与这卷的当前班次不符，退回接卷，原单照常办理",
                {
                    "order_id": order_id,
                    "reel_code": order["reel_code"],
                    "submitted_from_shift_id": from_shift_id,
                    "current_shift_id": order["shift_id"],
                    "current_shift_label": current["label"],
                },
            )

        clash = conn.execute(
            "SELECT id FROM orders WHERE shift_id = ? AND reel_code = ? AND id <> ?",
            (to_shift_id, order["reel_code"], order_id),
        ).fetchone()
        if clash:
            raise ApiError(
                409,
                "TAKEOVER_REEL_EXISTS",
                "接手班已有同卷单，退回接卷，原单照常办理",
                {
                    "reel_code": order["reel_code"],
                    "to_shift_id": to_shift_id,
                    "existing_order_id": clash["id"],
                },
            )

        open_scan = conn.execute(
            "SELECT * FROM scans WHERE order_id = ? AND status = 'open' ORDER BY seq LIMIT 1",
            (order_id,),
        ).fetchone()

        conn.execute(
            "INSERT INTO handovers "
            "(order_id, reel_code, from_shift_id, to_shift_id, open_scan_id, note, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                order_id,
                order["reel_code"],
                from_shift_id,
                to_shift_id,
                open_scan["id"] if open_scan else None,
                note,
                _now(),
            ),
        )
        # Keep the original order number: only its owning shift changes.
        conn.execute(
            "UPDATE orders SET shift_id = ?, handover_count = handover_count + 1 WHERE id = ?",
            (to_shift_id, order_id),
        )

        result = {
            "handover": _handover_view(
                conn,
                conn.execute(
                    "SELECT * FROM handovers WHERE order_id = ? ORDER BY id DESC LIMIT 1",
                    (order_id,),
                ).fetchone(),
            ),
            "order": _order_detail(conn, order_id),
        }
    return result


# ---------------------------------------------------------------------------
# planning
# ---------------------------------------------------------------------------


@dataclass
class _Run:
    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start + 1


def _required_frames(shots: list[sqlite3.Row], pic_read: set[int], sound_read: set[int], offset: int):
    required: set[int] = set()
    missing: list[dict[str, Any]] = []
    pic_missing_total = sound_missing_total = 0
    for shot in shots:
        miss_pic, miss_sound = _shot_missing(shot, pic_read, sound_read)
        pic_missing_total += len(miss_pic)
        sound_missing_total += len(miss_sound)
        required.update(miss_pic)
        # A missing sound frame at s is scanned together with picture frame
        # s - offset, so that coordinate must be inside a scanned segment too.
        required.update(s - offset for s in miss_sound)
        if miss_pic or miss_sound:
            missing.append(
                {
                    "shot_code": shot["code"],
                    "pic_ranges": compress_frames(miss_pic),
                    "sound_ranges": compress_frames(miss_sound),
                    "pic_frames": len(miss_pic),
                    "sound_frames": len(miss_sound),
                }
            )
    return sorted(required), missing, pic_missing_total, sound_missing_total


def _runs(frames: list[int]) -> list[_Run]:
    out: list[_Run] = []
    for f in frames:
        if out and f == out[-1].end + 1:
            out[-1].end = f
        else:
            out.append(_Run(f, f))
    return out


def _gap_frames_in(start: int, end: int, required: list[int]) -> int:
    """Frames inside the pass that are scanned only to bridge a gap."""
    needed = set(required)
    return sum(1 for f in range(start, end + 1) if f not in needed)


def _group_runs(runs: list[_Run], max_groups: int) -> tuple[int, list[tuple[int, int]]]:
    """Merge the cheapest gaps until at most ``max_groups`` contiguous passes.

    All runs together are the frame-optimal plan.  Merging two adjacent groups
    bridges their gap and charges it, so reducing the number of passes by k
    costs exactly the k smallest gaps.  Returns (peak frame charge, pass list).
    """
    if not runs:
        return 0, []
    max_groups = max(1, min(max_groups, len(runs)))
    merge_needed = len(runs) - max_groups
    gaps = [(runs[i + 1].start - runs[i].end - 1, i) for i in range(len(runs) - 1)]
    bridge = {i for _, i in sorted(gaps, key=lambda x: (x[0], x[1]))[:merge_needed]}

    passes: list[tuple[int, int]] = []
    start = runs[0].start
    end = runs[0].end
    for i in range(len(runs) - 1):
        if i in bridge:
            end = runs[i + 1].end
        else:
            passes.append((start, end))
            start, end = runs[i + 1].start, runs[i + 1].end
    passes.append((start, end))

    frames = sum(end - start + 1 for start, end in passes)
    return frames, passes


def get_plan(order_id: int) -> dict[str, Any]:
    conn = db.connect()
    try:
        return _build_plan(conn, order_id)
    finally:
        conn.close()


def _build_plan(conn: sqlite3.Connection, order_id: int) -> dict[str, Any]:
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None:
        raise ApiError(404, "ORDER_NOT_FOUND", f"返扫单 {order_id} 不存在")
    shift = _shift_row(conn, order["shift_id"])
    shots = list(conn.execute("SELECT * FROM shots WHERE order_id = ? ORDER BY pic_start, id", (order_id,)))
    pic_read = _reads(conn, order_id, "pic")
    sound_read = _reads(conn, order_id, "sound")
    required, missing, pic_missing_total, sound_missing_total = _required_frames(
        shots, pic_read, sound_read, order["offset"]
    )
    runs = _runs(required)

    loads_left = shift["max_loads"] - shift["loads_used"]
    frames_left = shift["max_frames"] - shift["frames_used"]
    open_scan = conn.execute(
        "SELECT * FROM scans WHERE order_id = ? AND status = 'open' ORDER BY seq LIMIT 1",
        (order_id,),
    ).fetchone()

    total_required = sum(r.length for r in runs)
    feasible = True
    shortfall: dict[str, Any] = {}
    passes_view: list[dict[str, Any]] = []
    plan_loads = plan_frames = 0

    if runs:
        if loads_left <= 0:
            feasible = False
            shortfall = {
                "loads": len(runs),
                "frames": total_required,
                "missing_frames": total_required,
            }
        else:
            plan_frames, grouped = _group_runs(runs, loads_left)
            plan_loads = len(grouped)
            if plan_frames > frames_left:
                feasible = False
                shortfall = {
                    "loads": 0,
                    "frames": plan_frames - frames_left,
                    "missing_frames": total_required,
                    "frames_needed_with_remaining_loads": plan_frames,
                }
            else:
                for idx, (start, end) in enumerate(grouped, start=1):
                    passes_view.append(
                        {
                            "index": idx,
                            "pic_range": [start, end],
                            "sound_range": [start + order["offset"], end + order["offset"]],
                            "frames_charged": end - start + 1,
                            "bridged_gap_frames": _gap_frames_in(start, end, required),
                        }
                    )

    complete = bool(shots) and all(not _shot_missing(s, pic_read, sound_read)[0] and not _shot_missing(s, pic_read, sound_read)[1] for s in shots)
    claimable = (not complete) and (not open_scan) and feasible and bool(passes_view)

    return {
        "order_id": order_id,
        "feasible": feasible,
        "claimable": claimable,
        "complete": complete,
        "passes": passes_view if feasible else [],
        "plan_usage": {"loads": plan_loads if feasible else 0, "frames": plan_frames if feasible else 0},
        "required_frames": total_required,
        "missing": missing,
        "missing_frames_total": {"pic": pic_missing_total, "sound": sound_missing_total},
        "order_usage": {"loads": order["loads_used"], "frames": order["frames_used"]},
        "usage_if_completed": {
            "loads": order["loads_used"] + (plan_loads if feasible else 0),
            "frames": order["frames_used"] + (plan_frames if feasible else 0),
        },
        "shift_remaining": {"loads": loads_left, "frames": frames_left},
        "shortfall": shortfall,
        "open_scan": _scan_view(open_scan) if open_scan else None,
        "note": _plan_note(feasible, complete, open_scan, len(passes_view)),
    }


def _plan_note(feasible: bool, complete: bool, open_scan: sqlite3.Row | None, pass_count: int) -> str:
    if complete:
        return "所有镜头画面与对应声带已读齐，整单可交片。"
    if open_scan is not None:
        return f"第 {open_scan['seq']} 趟尚未回报，回报后才能领下一趟。"
    if not feasible:
        return "余量不足以补齐，缺格见 missing / shortfall。"
    if pass_count:
        return f"余量够补齐，共 {pass_count} 趟。"
    return "计划已生成。"


# ---------------------------------------------------------------------------
# claiming a pass
# ---------------------------------------------------------------------------


def claim(order_id: int, note: str | None, shift_id: int | None = None) -> dict[str, Any]:
    with db.tx() as conn:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise ApiError(404, "ORDER_NOT_FOUND", f"返扫单 {order_id} 不存在")

        # A handed-over order may only be claimed against its current shift.
        # The old shift's requests are sent back; an order never handed over
        # still accepts the original, shift-less request format.
        if order["handover_count"] > 0:
            if shift_id is None:
                raise ApiError(
                    409,
                    "CURRENT_SHIFT_REQUIRED",
                    "该单已交接，领单须填当前班次",
                    {"order_id": order_id, "current_shift_id": order["shift_id"]},
                )
            if shift_id != order["shift_id"]:
                raise ApiError(
                    409,
                    "SHIFT_NOT_CURRENT",
                    "旧班请求退回：该单当前属于另一个班次",
                    {
                        "order_id": order_id,
                        "submitted_shift_id": shift_id,
                        "current_shift_id": order["shift_id"],
                    },
                )
        elif shift_id is not None and shift_id != order["shift_id"]:
            # Never-handed orders still name their owning shift implicitly;
            # a mismatched explicit value is rejected rather than silently
            # charging an unrelated shift.
            raise ApiError(
                409,
                "SHIFT_NOT_CURRENT",
                "所填班次不是该单所属班次",
                {
                    "order_id": order_id,
                    "submitted_shift_id": shift_id,
                    "current_shift_id": order["shift_id"],
                },
            )

        open_scan = conn.execute(
            "SELECT * FROM scans WHERE order_id = ? AND status = 'open' ORDER BY seq LIMIT 1",
            (order_id,),
        ).fetchone()
        if open_scan:
            raise ApiError(
                409,
                "PREVIOUS_SCAN_OPEN",
                f"第 {open_scan['seq']} 趟尚未回报，不能领下一趟",
                {"scan_id": open_scan["id"], "seq": open_scan["seq"]},
            )
        if order["status"] == "complete":
            raise ApiError(409, "ORDER_COMPLETE", "整单已齐，无可领的趟")

        plan = _build_plan(conn, order_id)
        if plan["complete"]:
            raise ApiError(409, "ORDER_COMPLETE", "整单已齐，无可领的趟")
        if not plan["feasible"]:
            raise ApiError(
                409,
                "INSUFFICIENT_ALLOWANCE",
                "班次余量不足以补齐缺格",
                {"missing": plan["missing"], "shortfall": plan["shortfall"], "shift_remaining": plan["shift_remaining"]},
            )
        if not plan["passes"]:
            raise ApiError(409, "NOTHING_TO_SCAN", "没有待补的格")

        first = plan["passes"][0]
        pic_start, pic_end = first["pic_range"]
        shift = _shift_row(conn, order["shift_id"])

        # Re-check after planning (plan already used the same snapshot, but
        # keep the invariant explicit).
        frames = pic_end - pic_start + 1
        if shift["max_frames"] - shift["frames_used"] < frames:
            raise ApiError(409, "INSUFFICIENT_FRAMES", "班次扫描格数余量不足")
        if shift["max_loads"] - shift["loads_used"] < 1:
            raise ApiError(409, "INSUFFICIENT_LOADS", "班次装片次数余量不足")

        seq = int(
            conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM scans WHERE order_id = ?", (order_id,)
            ).fetchone()[0]
        )
        cur = conn.execute(
            """
            INSERT INTO scans
                (order_id, seq, pic_start, pic_end, sound_start, sound_end,
                 frames_charged, status, charged_shift_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
            """,
            (
                order_id,
                seq,
                pic_start,
                pic_end,
                pic_start + order["offset"],
                pic_end + order["offset"],
                frames,
                shift["id"],
                _now(),
            ),
        )
        scan_id = int(cur.lastrowid)
        # Charge the whole segment and one load now; failures are not
        # refunded.  The charge lands on whichever shift owns the order at
        # claim time, and stays there through any later handover.
        conn.execute(
            "UPDATE orders SET loads_used = loads_used + 1, frames_used = frames_used + ? WHERE id = ?",
            (frames, order_id),
        )
        conn.execute(
            "UPDATE shifts SET loads_used = loads_used + 1, frames_used = frames_used + ? WHERE id = ?",
            (frames, shift["id"]),
        )

        scan = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
        order_after = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        shift_after = _shift_row(conn, shift["id"])
        shots = list(conn.execute("SELECT code, status FROM shots WHERE order_id = ?", (order_id,)))

    return {
        "order_id": order_id,
        "scan": _scan_view(scan),
        "charged": {
            "frames": frames,
            "loads": 1,
            "shift_id": shift_after["id"],
            "note": "领单即扣，失败不退还；扣在领成时所属的班",
        },
        "order_usage": {"loads": order_after["loads_used"], "frames": order_after["frames_used"]},
        "shift_usage": {"loads": shift_after["loads_used"], "frames": shift_after["frames_used"]},
        "shift_remaining": {
            "loads": shift_after["max_loads"] - shift_after["loads_used"],
            "frames": shift_after["max_frames"] - shift_after["frames_used"],
        },
        "shots": [{"code": s["code"], "status": s["status"]} for s in shots],
    }


# ---------------------------------------------------------------------------
# reporting
# ---------------------------------------------------------------------------


def get_scan(scan_id: int) -> dict[str, Any]:
    conn = db.connect()
    try:
        scan = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
        if scan is None:
            raise ApiError(404, "SCAN_NOT_FOUND", f"趟次 {scan_id} 不存在")
        return _scan_view(scan)
    finally:
        conn.close()


def _report_hash(failed: bool, pic: list[int], sound: list[int]) -> str:
    canonical = json.dumps(
        {"failed": failed, "pic": sorted(set(pic)), "sound": sorted(set(sound))},
        separators=(",", ":"),
        sort_keys=True,
    )
    return canonical


def report_scan(scan_id: int, pic_frames: list[int], sound_frames: list[int], failed: bool, note: str | None) -> dict[str, Any]:
    pic_set = {int(f) for f in pic_frames}
    sound_set = {int(f) for f in sound_frames}
    # A failed pass may still have turned up usable frames; whatever was
    # actually read is recorded, but the segment is already paid for.
    body_hash = _report_hash(failed, list(pic_set), list(sound_set))

    with db.tx() as conn:
        scan = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
        if scan is None:
            raise ApiError(404, "SCAN_NOT_FOUND", f"趟次 {scan_id} 不存在")
        if scan["status"] != "open":
            if scan["report_hash"] == body_hash:
                receipt = json.loads(scan["report_json"])
                receipt["duplicate"] = True
                receipt["note"] = "同一回报重传，未重复入账"
                return receipt
            raise ApiError(
                409,
                "SCAN_ALREADY_REPORTED",
                "同一趟已回报，改报不予受理",
                {"scan_id": scan_id, "seq": scan["seq"], "status": scan["status"]},
            )

        pic_start, pic_end = scan["pic_start"], scan["pic_end"]
        sound_start, sound_end = scan["sound_start"], scan["sound_end"]
        bad_pic = [f for f in pic_set if not (pic_start <= f <= pic_end)]
        if bad_pic:
            raise ApiError(
                422,
                "FRAME_OUT_OF_SCAN",
                "画格不在本趟扫幅内",
                {"frame_path": "pic", "frames": sorted(bad_pic)},
            )
        bad_sound = [f for f in sound_set if not (sound_start <= f <= sound_end)]
        if bad_sound:
            raise ApiError(
                422,
                "FRAME_OUT_OF_SCAN",
                "声带格不在本趟扫幅内",
                {"frame_path": "sound", "frames": sorted(bad_sound)},
            )

        new_pic = new_sound = 0
        for frame in sorted(pic_set):
            if _insert_read(conn, scan["order_id"], "pic", frame, "scan", scan_id):
                new_pic += 1
        for frame in sorted(sound_set):
            if _insert_read(conn, scan["order_id"], "sound", frame, "scan", scan_id):
                new_sound += 1

        status = "failed" if failed else "reported"
        conn.execute(
            """
            UPDATE scans
               SET status = ?, pic_read_count = ?, sound_read_count = ?,
                   report_hash = ?, note = ?, reported_at = ?
             WHERE id = ?
            """,
            (
                status,
                len(pic_set),
                len(sound_set),
                body_hash,
                note,
                _now(),
                scan_id,
            ),
        )
        _refresh_shot_statuses(conn, scan["order_id"])

        order = conn.execute("SELECT * FROM orders WHERE id = ?", (scan["order_id"],)).fetchone()
        shots = list(conn.execute("SELECT code, status FROM shots WHERE order_id = ? ORDER BY pic_start, id", (scan["order_id"],)))
        receipt = {
            "scan_id": scan_id,
            "order_id": scan["order_id"],
            "seq": scan["seq"],
            "status": status,
            "duplicate": False,
            "charged": {
                "frames": scan["frames_charged"],
                "loads": 1,
                "refunded": False,
                "shift_id": scan["charged_shift_id"],
            },
            "new_reads": {"pic": new_pic, "sound": new_sound},
            "reported_reads": {"pic": len(pic_set), "sound": len(sound_set)},
            "shots": [{"code": s["code"], "status": s["status"]} for s in shots],
            "deliverable_shots": [s["code"] for s in shots if s["status"] == "deliverable"],
            "pending_shots": [s["code"] for s in shots if s["status"] != "deliverable"],
            "order_status": order["status"],
            "order_usage": {"loads": order["loads_used"], "frames": order["frames_used"]},
            "note": note,
            "accounting_note": "失败不退还：该趟扣的格数与一次装片照扣" if failed else "领单已扣的格数与装片按全段计",
            "reported_at": _now(),
        }
        conn.execute(
            "UPDATE scans SET report_json = ? WHERE id = ?",
            (json.dumps(receipt, ensure_ascii=False), scan_id),
        )
    return receipt
