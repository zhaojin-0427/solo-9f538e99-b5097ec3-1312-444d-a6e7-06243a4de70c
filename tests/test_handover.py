"""End-to-end tests for reel handover between shifts (接卷).

Rules covered:
  * handover keeps the original order number and moves it to the new shift;
  * takeover rejected when the new shift already holds the same reel, or when
    the submitting from-shift is not the reel's current shift;
  * an unreported pass survives the handover: it is reported with the same
    scan id, a repeat returns the original receipt, and its charge stays with
    the old shift;
  * the taking-over shift claims against actual missing frames and its own
    allowance, and must name the current shift; the old shift is turned away;
  * every pass records the shift that was charged at claim time, including
    failed passes, and old charges never migrate with the reel;
  * the ledger survives a restart with the same SQLite file, including an
    old-schema database that is migrated in place.
"""

from __future__ import annotations

import os
import tempfile

from app import db, service


def make_shift(client, loads: int, frames: int, label: str | None = None) -> int:
    resp = client.post(
        "/api/shifts",
        json={"label": label or f"shift-{loads}-{frames}", "max_loads": loads, "max_frames": frames},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def make_order(client, shift_id: int, offset: int, shots: list[dict], reel: str = "R-001") -> int:
    resp = client.post(
        f"/api/orders?shift_id={shift_id}",
        json={"reel_code": reel, "offset": offset, "shots": shots},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def shot(code, start, end, pre_pic=(), pre_sound=()):
    return {
        "code": code,
        "pic_start": start,
        "pic_end": end,
        "pre_read_pic": list(pre_pic),
        "pre_read_sound": list(pre_sound),
    }


def test_handover_keeps_order_number_and_moves_current_shift(client):
    old = make_shift(client, 3, 40, "早班")
    new = make_shift(client, 3, 40, "夜班")
    order_id = make_order(client, old, 0, [shot("A", 0, 4)])

    resp = client.post(
        f"/api/orders/{order_id}/handover",
        json={"from_shift_id": old, "to_shift_id": new, "note": "交接"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    # The taking-over shift gets a usable order number: the same one.
    assert body["order"]["id"] == order_id
    assert body["order"]["current_shift_id"] == new
    assert body["order"]["original_shift_id"] == old
    assert body["order"]["handover_count"] == 1
    assert body["order"]["handed_over"] is True
    assert body["handover"]["from_shift"]["id"] == old
    assert body["handover"]["to_shift"]["id"] == new

    detail = client.get(f"/api/orders/{order_id}").json()
    assert detail["shift"]["id"] == new
    assert len(detail["handovers"]) == 1


def test_handover_rejected_when_takeover_shift_has_same_reel(client):
    old = make_shift(client, 3, 40)
    new = make_shift(client, 3, 40)
    order_id = make_order(client, old, 0, [shot("A", 0, 4)], reel="R-X")
    # The taking-over shift already has an order for the same reel.
    other = make_order(client, new, 0, [shot("B", 0, 4)], reel="R-X")

    resp = client.post(
        f"/api/orders/{order_id}/handover",
        json={"from_shift_id": old, "to_shift_id": new},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "TAKEOVER_REEL_EXISTS"
    assert resp.json()["error"]["details"]["existing_order_id"] == other

    # The original order keeps being processed under the old shift.
    detail = client.get(f"/api/orders/{order_id}").json()
    assert detail["current_shift_id"] == old
    assert detail["handovers"] == []


def test_handover_rejected_when_from_shift_is_not_current(client):
    old = make_shift(client, 3, 40)
    new = make_shift(client, 3, 40)
    third = make_shift(client, 3, 40)
    order_id = make_order(client, old, 0, [shot("A", 0, 4)])

    resp = client.post(
        f"/api/orders/{order_id}/handover",
        json={"from_shift_id": third, "to_shift_id": new},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "FROM_SHIFT_MISMATCH"
    assert resp.json()["error"]["details"]["current_shift_id"] == old

    # A successful handover, then replaying the original from-shift fails too.
    ok = client.post(
        f"/api/orders/{order_id}/handover",
        json={"from_shift_id": old, "to_shift_id": new},
    )
    assert ok.status_code == 201
    again = client.post(
        f"/api/orders/{order_id}/handover",
        json={"from_shift_id": old, "to_shift_id": third},
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "FROM_SHIFT_MISMATCH"


def test_late_report_of_old_pass_after_handover_keeps_idempotent_receipt(client):
    old = make_shift(client, 3, 40, "早班")
    new = make_shift(client, 3, 40, "夜班")
    order_id = make_order(client, old, 0, [shot("A", 0, 9)])

    # Old shift claims one pass and goes off shift without reporting.
    claim = client.post(f"/api/orders/{order_id}/claims", json={}).json()
    scan_id = claim["scan"]["id"]
    assert claim["scan"]["charged_shift_id"] == old

    handover = client.post(
        f"/api/orders/{order_id}/handover",
        json={"from_shift_id": old, "to_shift_id": new},
    )
    assert handover.status_code == 201
    assert handover.json()["handover"]["open_scan"]["scan_id"] == scan_id

    # The taking-over shift cannot claim while the old pass is still open.
    blocked = client.post(
        f"/api/orders/{order_id}/claims", json={"shift_id": new}
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "PREVIOUS_SCAN_OPEN"

    # The old pass is reported late with its original scan id.
    report_body = {"pic_read": list(range(0, 5)), "sound_read": list(range(0, 5))}
    receipt = client.post(f"/api/scans/{scan_id}/report", json=report_body)
    assert receipt.status_code == 200
    first = receipt.json()
    assert first["status"] == "reported"
    # The late report still settles against the old shift's ledger.
    assert first["charged"]["shift_id"] == old

    # Re-sending the identical report returns the original receipt, no double entry.
    dup = client.post(f"/api/scans/{scan_id}/report", json=report_body)
    assert dup.status_code == 200
    assert dup.json()["duplicate"] is True
    assert dup.json()["scan_id"] == scan_id
    assert dup.json()["new_reads"] == first["new_reads"]

    # A different body for the same pass is still rejected as an amendment.
    changed = client.post(
        f"/api/scans/{scan_id}/report",
        json={"pic_read": list(range(0, 6)), "sound_read": list(range(0, 6))},
    )
    assert changed.status_code == 409
    assert changed.json()["error"]["code"] == "SCAN_ALREADY_REPORTED"


def test_takeover_shift_claims_missing_frames_on_its_own_allowance(client):
    old = make_shift(client, 2, 10, "早班")
    new = make_shift(client, 2, 8, "夜班")
    order_id = make_order(client, old, 0, [shot("A", 0, 9)])

    first = client.post(f"/api/orders/{order_id}/claims", json={}).json()
    client.post(
        f"/api/scans/{first['scan']['id']}/report",
        json={"pic_read": list(range(0, 5)), "sound_read": list(range(0, 5))},
    )
    # Old shift ledger: one pass charged the whole 10-frame segment up front.
    assert client.get(f"/api/shifts/{old}").json()["frames_used"] == 10

    client.post(
        f"/api/orders/{order_id}/handover",
        json={"from_shift_id": old, "to_shift_id": new},
    )

    # Claiming without naming the current shift is refused.
    no_shift = client.post(f"/api/orders/{order_id}/claims", json={})
    assert no_shift.status_code == 409
    assert no_shift.json()["error"]["code"] == "CURRENT_SHIFT_REQUIRED"

    # The old shift naming itself is turned away too.
    old_try = client.post(
        f"/api/orders/{order_id}/claims", json={"shift_id": old}
    )
    assert old_try.status_code == 409
    assert old_try.json()["error"]["code"] == "SHIFT_NOT_CURRENT"

    # The planner now works from the new shift's allowance and actual gaps.
    plan = client.get(f"/api/orders/{order_id}/plan").json()
    assert plan["passes"][0]["pic_range"] == [5, 9]
    assert plan["shift_remaining"] == {"loads": 2, "frames": 8}

    second = client.post(
        f"/api/orders/{order_id}/claims", json={"shift_id": new, "note": "夜班接扫"}
    )
    assert second.status_code == 201, second.text
    claim_body = second.json()
    assert claim_body["scan"]["seq"] == 2
    assert claim_body["scan"]["charged_shift_id"] == new
    assert claim_body["charged"]["shift_id"] == new

    # Old shift untouched; new shift charged exactly the remaining pass.
    old_after = client.get(f"/api/shifts/{old}").json()
    new_after = client.get(f"/api/shifts/{new}").json()
    assert (old_after["loads_used"], old_after["frames_used"]) == (1, 10)
    assert (new_after["loads_used"], new_after["frames_used"]) == (1, 5)

    client.post(
        f"/api/scans/{claim_body['scan']['id']}/report",
        json={"pic_read": list(range(5, 10)), "sound_read": list(range(5, 10))},
    )
    detail = client.get(f"/api/orders/{order_id}").json()
    assert detail["status"] == "complete"
    # Per-pass attribution answers "which shift paid for this".
    by_shift = {c["shift"]["id"]: c for c in detail["charges_by_shift"]}
    assert by_shift[old]["loads"] == 1 and by_shift[old]["frames"] == 10
    assert by_shift[new]["loads"] == 1 and by_shift[new]["frames"] == 5
    assert [s["charged_shift_id"] for s in detail["scans"]] == [old, new]


def test_failed_pass_after_handover_is_charged_to_current_shift(client):
    old = make_shift(client, 2, 20)
    new = make_shift(client, 2, 20)
    order_id = make_order(client, old, 0, [shot("A", 0, 9)])

    client.post(
        f"/api/orders/{order_id}/handover",
        json={"from_shift_id": old, "to_shift_id": new},
    )
    claim = client.post(
        f"/api/orders/{order_id}/claims", json={"shift_id": new}
    ).json()
    receipt = client.post(
        f"/api/scans/{claim['scan']['id']}/report", json={"failed": True}
    ).json()
    assert receipt["status"] == "failed"
    assert receipt["charged"]["refunded"] is False
    assert receipt["charged"]["shift_id"] == new

    new_after = client.get(f"/api/shifts/{new}").json()
    old_after = client.get(f"/api/shifts/{old}").json()
    assert (new_after["loads_used"], new_after["frames_used"]) == (1, 10)
    assert (old_after["loads_used"], old_after["frames_used"]) == (0, 0)


def test_double_handover_chain_and_claim_timing(client):
    s1 = make_shift(client, 2, 20, "早班")
    s2 = make_shift(client, 2, 20, "夜班")
    s3 = make_shift(client, 2, 20, "次日早班")
    order_id = make_order(client, s1, 0, [shot("A", 0, 9)])

    first = client.post(f"/api/orders/{order_id}/claims", json={}).json()
    client.post(f"/api/scans/{first['scan']['id']}/report", json={"failed": True})

    assert client.post(
        f"/api/orders/{order_id}/handover",
        json={"from_shift_id": s1, "to_shift_id": s2},
    ).status_code == 201
    assert client.post(
        f"/api/orders/{order_id}/handover",
        json={"from_shift_id": s2, "to_shift_id": s3},
    ).status_code == 201

    detail = client.get(f"/api/orders/{order_id}").json()
    assert detail["current_shift_id"] == s3
    assert detail["handover_count"] == 2
    assert [h["from_shift"]["id"] for h in detail["handovers"]] == [s1, s2]

    # Only the latest current shift can claim.
    assert client.post(
        f"/api/orders/{order_id}/claims", json={"shift_id": s2}
    ).status_code == 409
    claim = client.post(
        f"/api/orders/{order_id}/claims", json={"shift_id": s3}
    )
    assert claim.status_code == 201
    assert claim.json()["scan"]["charged_shift_id"] == s3


def test_never_handed_order_still_claims_without_shift_id(client):
    shift = make_shift(client, 2, 20)
    order_id = make_order(client, shift, 0, [shot("A", 0, 4)])
    # Original request format: empty body, no shift_id.
    resp = client.post(f"/api/orders/{order_id}/claims", json={})
    assert resp.status_code == 201
    assert resp.json()["scan"]["charged_shift_id"] == shift


def test_handover_unknown_entities_and_same_shift(client):
    old = make_shift(client, 2, 20)
    order_id = make_order(client, old, 0, [shot("A", 0, 4)])

    missing_order = client.post(
        "/api/orders/9999/handover",
        json={"from_shift_id": old, "to_shift_id": 9999},
    )
    assert missing_order.status_code == 404

    missing_shift = client.post(
        f"/api/orders/{order_id}/handover",
        json={"from_shift_id": 9998, "to_shift_id": 9999},
    )
    assert missing_shift.status_code == 404

    same = client.post(
        f"/api/orders/{order_id}/handover",
        json={"from_shift_id": old, "to_shift_id": old},
    )
    assert same.status_code == 422
    assert same.json()["error"]["code"] == "SAME_SHIFT_HANDOVER"


def test_state_survives_restart_on_same_sqlite_file(client):
    db_file = os.environ["SCAN_DB_PATH"]
    old = make_shift(client, 1, 10, "早班")
    new = make_shift(client, 2, 20, "夜班")
    order_id = make_order(client, old, 0, [shot("A", 0, 9)])
    claim = client.post(f"/api/orders/{order_id}/claims", json={}).json()
    client.post(
        f"/api/scans/{claim['scan']['id']}/report",
        json={"pic_read": list(range(0, 5)), "sound_read": list(range(0, 5))},
    )
    client.post(
        f"/api/orders/{order_id}/handover",
        json={"from_shift_id": old, "to_shift_id": new},
    )

    # Simulate a process restart: re-init the schema on the same file.
    db.init_db()

    detail = client.get(f"/api/orders/{order_id}").json()
    assert detail["current_shift_id"] == new
    assert detail["handovers"][0]["to_shift"]["id"] == new
    assert detail["scans"][0]["charged_shift_id"] == old

    # The new shift can resume the reel after the restart.
    claim2 = client.post(
        f"/api/orders/{order_id}/claims", json={"shift_id": new}
    )
    assert claim2.status_code == 201
    assert claim2.json()["scan"]["charged_shift_id"] == new


def test_legacy_schema_database_is_migrated_and_backfilled():
    tmp = tempfile.mkdtemp(prefix="scan-migrate-")
    legacy_path = os.path.join(tmp, "legacy.db")
    saved_path = os.environ["SCAN_DB_PATH"]
    os.environ["SCAN_DB_PATH"] = legacy_path
    try:
        import sqlite3

        # Hand-written v1 schema (no handover columns at all).
        conn = sqlite3.connect(legacy_path)
        conn.executescript(
            """
            CREATE TABLE shifts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT,
                max_loads INTEGER NOT NULL, max_frames INTEGER NOT NULL,
                loads_used INTEGER NOT NULL DEFAULT 0,
                frames_used INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT, shift_id INTEGER NOT NULL,
                reel_code TEXT NOT NULL, offset INTEGER NOT NULL,
                loads_used INTEGER NOT NULL DEFAULT 0,
                frames_used INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL,
                UNIQUE (shift_id, reel_code));
            CREATE TABLE shots (
                id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL,
                code TEXT NOT NULL, pic_start INTEGER NOT NULL, pic_end INTEGER NOT NULL,
                sound_start INTEGER NOT NULL, sound_end INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', UNIQUE (order_id, code));
            CREATE TABLE reads (
                id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL,
                path TEXT NOT NULL, frame_no INTEGER NOT NULL, source TEXT NOT NULL,
                scan_id INTEGER, UNIQUE (order_id, path, frame_no));
            CREATE TABLE scans (
                id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL,
                seq INTEGER NOT NULL, pic_start INTEGER NOT NULL, pic_end INTEGER NOT NULL,
                sound_start INTEGER NOT NULL, sound_end INTEGER NOT NULL,
                frames_charged INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'open',
                pic_read_count INTEGER, sound_read_count INTEGER, report_hash TEXT,
                report_json TEXT, note TEXT, created_at TEXT NOT NULL, reported_at TEXT,
                UNIQUE (order_id, seq));
            INSERT INTO shifts (id, label, max_loads, max_frames, created_at)
                VALUES (1, 'legacy', 3, 30, 't0');
            INSERT INTO orders (id, shift_id, reel_code, offset, created_at)
                VALUES (1, 1, 'R-OLD', 0, 't0');
            INSERT INTO scans (id, order_id, seq, pic_start, pic_end, sound_start,
                sound_end, frames_charged, status, created_at)
                VALUES (1, 1, 1, 0, 4, 0, 4, 5, 'reported', 't0');
            """
        )
        conn.commit()
        conn.close()

        db.init_db()  # applies ALTER TABLE migrations + back-fill

        conn = sqlite3.connect(legacy_path)
        conn.row_factory = sqlite3.Row
        cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)")}
        assert {"original_shift_id", "handover_count"} <= cols
        scan = conn.execute("SELECT charged_shift_id FROM scans WHERE id = 1").fetchone()
        assert scan[0] == 1  # back-filled with the order's owning shift
        handover_cols = {r[1] for r in conn.execute("PRAGMA table_info(handovers)")}
        assert {"from_shift_id", "to_shift_id", "open_scan_id"} <= handover_cols
        conn.close()

        # The service can operate on the migrated database.
        new_shift = service.create_shift("new", 2, 20)
        result = service.handover_reel(1, 1, new_shift["id"], None)
        assert result["order"]["current_shift_id"] == new_shift["id"]
        assert result["order"]["scans"][0]["charged_shift_id"] == 1
    finally:
        os.environ["SCAN_DB_PATH"] = saved_path
