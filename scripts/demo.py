"""Run the demo flow against a live service, using only the standard library.

Usage: python scripts/demo.py [--base-url http://localhost:8000]
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request


def call(base: str, method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"{method} {path} -> {exc.code}: {exc.read().decode()}") from exc


def show(title: str, body: dict) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(body, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    shift = call(base, "POST", "/api/shifts", {"label": "demo", "max_loads": 3, "max_frames": 40})
    show("开班", shift)

    order = call(
        base,
        "POST",
        f"/api/orders?shift_id={shift['id']}",
        {
            "reel_code": "DEMO-REEL",
            "offset": 5,
            "shots": [
                {
                    "code": "A",
                    "pic_start": 100,
                    "pic_end": 104,
                    "pre_read_pic": [100],
                    "pre_read_sound": [105],
                }
            ],
        },
    )
    show("建单", order)

    plan = call(base, "GET", f"/api/orders/{order['id']}/plan")
    show("领单前计划", plan)

    claim = call(base, "POST", f"/api/orders/{order['id']}/claims", {"note": "demo 装片"})
    show("领第一趟", claim)

    scan_id = claim["scan"]["id"]
    body = {"pic_read": [101, 102, 103, 104], "sound_read": [106, 107, 108, 109]}
    receipt = call(base, "POST", f"/api/scans/{scan_id}/report", body)
    show("回报", receipt)

    dup = call(base, "POST", f"/api/scans/{scan_id}/report", body)
    show("同一回报重传", dup)

    detail = call(base, "GET", f"/api/orders/{order['id']}")
    show(
        "交片核对",
        {
            "status": detail["status"],
            "deliverable_shots": detail["deliverable_shots"],
            "pending_shots": detail["pending_shots"],
            "usage": detail["usage"],
        },
    )


if __name__ == "__main__":
    main()
