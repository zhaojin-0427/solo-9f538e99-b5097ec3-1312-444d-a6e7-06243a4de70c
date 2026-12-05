"""Concurrency checks: stock can never be double-booked."""

import concurrent.futures
import os
import tempfile

os.environ.setdefault("SCAN_DB_PATH", os.path.join(tempfile.mkdtemp(prefix="scan-conc-"), "c.db"))

from app import db, service  # noqa: E402


def setup_shift(loads, frames):
    db.init_db()
    shift = service.create_shift("conc", loads, frames)
    return shift["id"]


def test_two_orders_compete_for_last_load():
    shift = setup_shift(loads=1, frames=20)
    a = service.create_order(shift, "RA", 0, [{"code": "A", "pic_start": 0, "pic_end": 4}])
    b = service.create_order(shift, "RB", 0, [{"code": "B", "pic_start": 100, "pic_end": 104}])

    def try_claim(order_id):
        try:
            return ("ok", service.claim(order_id, None))
        except service.ApiError as exc:
            return ("err", exc.code)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(try_claim, [a["id"], b["id"]]))

    codes = sorted(r[0] if r[0] == "ok" else r[1] for r in results)
    assert codes.count("ok") == 1, codes
    assert "INSUFFICIENT_ALLOWANCE" in codes

    shift_after = service.get_shift(shift)
    assert shift_after["loads_used"] == 1
    assert shift_after["frames_used"] == 5


def test_same_order_double_claim_only_one_wins():
    shift = setup_shift(loads=2, frames=20)
    order = service.create_order(shift, "RC", 0, [{"code": "A", "pic_start": 0, "pic_end": 4}])

    def try_claim(_):
        try:
            return ("ok", service.claim(order["id"], None))
        except service.ApiError as exc:
            return ("err", exc.code)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(try_claim, [0, 0]))

    assert [r[0] for r in results].count("ok") == 1
    assert "PREVIOUS_SCAN_OPEN" in [r[1] for r in results if r[0] == "err"]
    assert service.get_shift(shift)["loads_used"] == 1
