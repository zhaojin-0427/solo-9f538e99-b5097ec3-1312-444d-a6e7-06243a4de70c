"""Run the demo flow against a live service, using only the standard library.

Covers both the basic claim/report loop and a night-shift takeover:
  1. open two shifts and an order on the early shift;
  2. the early shift claims one pass and leaves it unreported;
  3. the night shift takes the reel over (same order number) while the old
     pass is still open;
  4. the late report goes in under the original scan id, repeat returns the
     original receipt;
  5. the night shift claims the remaining frames on its own allowance.

Usage: python scripts/demo.py [--base-url http://localhost:8000]
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request


def call(base: str, method: str, path: str, body: dict | None = None, expect_error: bool = False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        payload = json.loads(exc.read().decode())
        if expect_error:
            return exc.code, payload
        raise SystemExit(f"{method} {path} -> {exc.code}: {payload}") from exc


def show(title: str, body) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(body, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    # --- shifts -----------------------------------------------------------
    early = call(base, "POST", "/api/shifts", {
        "label": "2026-12-05 早班", "max_loads": 3, "max_frames": 40,
    })[1]
    night = call(base, "POST", "/api/shifts", {
        "label": "2026-12-05 夜班", "max_loads": 2, "max_frames": 20,
    })[1]
    show("开班：早班 / 夜班", {"early_shift": early, "night_shift": night})

    # --- order on the early shift ----------------------------------------
    order = call(
        base,
        "POST",
        f"/api/orders?shift_id={early['id']}",
        {
            "reel_code": "DEMO-REEL",
            "offset": 5,
            "shots": [
                {
                    "code": "A",
                    "pic_start": 100,
                    "pic_end": 109,
                    "pre_read_pic": [100],
                    "pre_read_sound": [105],
                }
            ],
        },
    )[1]
    order_id = order["id"]
    show("早班建单", {"order_id": order_id, "reel_code": order["reel_code"]})

    # --- early shift claims one pass and goes off shift unreported --------
    claim = call(base, "POST", f"/api/orders/{order_id}/claims", {"note": "早班装片"})[1]
    scan_id = claim["scan"]["id"]
    show(
        "早班领一趟（未回报即下班）",
        {
            "scan_id": scan_id,
            "seq": claim["scan"]["seq"],
            "pic_range": claim["scan"]["pic_range"],
            "charged_shift_id": claim["scan"]["charged_shift_id"],
            "charged": claim["charged"],
        },
    )

    # --- night shift takes the reel over ---------------------------------
    handover = call(
        base,
        "POST",
        f"/api/orders/{order_id}/handover",
        {
            "from_shift_id": early["id"],
            "to_shift_id": night["id"],
            "note": "夜班接手，沿用原单号",
        },
    )[1]
    show(
        "接卷成功：接手班可用的单号仍是原号",
        {
            "usable_order_id": handover["order"]["id"],
            "current_shift_id": handover["order"]["current_shift_id"],
            "handover_count": handover["order"]["handover_count"],
            "open_scan": handover["handover"]["open_scan"],
        },
    )

    # Rejection examples: wrong from-shift, and same reel already on the shift.
    bad_from = call(
        base,
        "POST",
        f"/api/orders/{order_id}/handover",
        {"from_shift_id": early["id"], "to_shift_id": night["id"]},
        expect_error=True,
    )
    show("交出班次与当前班次不符 -> 退回", bad_from[1]["error"])

    # --- night shift cannot claim while the old pass is open --------------
    blocked = call(
        base,
        "POST",
        f"/api/orders/{order_id}/claims",
        {"shift_id": night["id"]},
        expect_error=True,
    )
    show("旧趟未报，接手班领单被挡", blocked[1]["error"])

    # --- the late report uses the original scan id ------------------------
    report_body = {
        "pic_read": list(range(101, 106)),
        "sound_read": list(range(106, 111)),
    }
    receipt = call(base, "POST", f"/api/scans/{scan_id}/report", report_body)[1]
    show(
        "旧趟迟报：仍凭原趟号，账记在早班",
        {
            "scan_id": receipt["scan_id"],
            "status": receipt["status"],
            "charged": receipt["charged"],
            "new_reads": receipt["new_reads"],
        },
    )
    dup = call(base, "POST", f"/api/scans/{scan_id}/report", report_body)[1]
    show("同一回报重传：返回原回执，不重复入账", {
        "duplicate": dup["duplicate"],
        "scan_id": dup["scan_id"],
        "new_reads": dup["new_reads"],
    })

    # --- night shift claims the actual remaining frames -------------------
    plan = call(base, "GET", f"/api/orders/{order_id}/plan")[1]
    show("回报后重排：按实际缺格与夜班余量", {
        "passes": plan["passes"],
        "shift_remaining": plan["shift_remaining"],
    })

    # The old shift naming itself is turned away.
    old_try = call(
        base,
        "POST",
        f"/api/orders/{order_id}/claims",
        {"shift_id": early["id"]},
        expect_error=True,
    )
    show("旧班请求领单 -> 退回", old_try[1]["error"])

    night_claim = call(
        base,
        "POST",
        f"/api/orders/{order_id}/claims",
        {"shift_id": night["id"], "note": "夜班装片"},
    )[1]
    show(
        "夜班领单：一趟只扣领成时所属的班",
        {
            "scan_id": night_claim["scan"]["id"],
            "seq": night_claim["scan"]["seq"],
            "pic_range": night_claim["scan"]["pic_range"],
            "charged": night_claim["charged"],
            "shift_remaining": night_claim["shift_remaining"],
        },
    )

    last_scan = night_claim["scan"]["id"]
    call(
        base,
        "POST",
        f"/api/scans/{last_scan}/report",
        {
            "pic_read": list(range(106, 110)),
            "sound_read": list(range(111, 115)),
        },
    )

    detail = call(base, "GET", f"/api/orders/{order_id}")[1]
    show(
        "交片核对：每趟扣在哪班都查得到，旧账不随卷转移",
        {
            "status": detail["status"],
            "current_shift_id": detail["current_shift_id"],
            "deliverable_shots": detail["deliverable_shots"],
            "charges_by_shift": detail["charges_by_shift"],
            "scans": [
                {"seq": s["seq"], "charged_shift_id": s["charged_shift_id"],
                 "frames_charged": s["frames_charged"], "status": s["status"]}
                for s in detail["scans"]
            ],
        },
    )


if __name__ == "__main__":
    main()
