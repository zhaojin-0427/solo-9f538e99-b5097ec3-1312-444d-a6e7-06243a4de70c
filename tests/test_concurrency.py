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


def test_handover_races_claim_charge_lands_on_exactly_one_shift():
    """A claim and a handover touching the same order are serialized.

    Whichever wins, exactly one shift is charged once, the scan's
    charged_shift_id matches the shift that paid, and the order ends up owned
    by the taking-over shift.
    """
    old = setup_shift(loads=2, frames=20)
    new = service.create_shift("next", 2, 20)["id"]
    order = service.create_order(
        old, "RD", 0, [{"code": "A", "pic_start": 0, "pic_end": 4}]
    )
    order_id = order["id"]

    def try_claim(_):
        try:
            # No handover yet: the shift-less request format is valid; if the
            # handover commits first, the same call is rejected as needing
            # the current shift, and we retry against the new shift.
            try:
                return ("ok", service.claim(order_id, None, None))
            except service.ApiError as exc:
                if exc.code == "CURRENT_SHIFT_REQUIRED":
                    return ("ok", service.claim(order_id, None, new))
                raise
        except service.ApiError as exc:
            return ("err", exc.code)

    def try_handover(_):
        try:
            return ("ok", service.handover_reel(order_id, old, new, None))
        except service.ApiError as exc:
            return ("err", exc.code)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda fn: fn(0), [try_claim, try_handover]))

    assert sorted(r[0] for r in results) == ["ok", "ok"], results

    detail = service.get_order(order_id)
    assert detail["current_shift_id"] == new
    assert len(detail["scans"]) == 1
    scan = detail["scans"][0]
    charged = scan["charged_shift_id"]
    assert charged in (old, new)

    # Exactly one load and five frames total, on the charged shift only.
    old_after = service.get_shift(old)
    new_after = service.get_shift(new)
    total_loads = old_after["loads_used"] + new_after["loads_used"]
    total_frames = old_after["frames_used"] + new_after["frames_used"]
    assert total_loads == 1
    assert total_frames == 5
    if charged == old:
        assert (old_after["loads_used"], old_after["frames_used"]) == (1, 5)
        assert (new_after["loads_used"], new_after["frames_used"]) == (0, 0)
    else:
        assert (new_after["loads_used"], new_after["frames_used"]) == (1, 5)
        assert (old_after["loads_used"], old_after["frames_used"]) == (0, 0)


def test_two_concurrent_handovers_both_targeting_same_shift():
    """Two orders for different reels can hand over to one shift, but two
    competing handovers of the same order to the same shift can't both win."""
    old = setup_shift(loads=2, frames=20)
    new = service.create_shift("next", 2, 20)["id"]
    order = service.create_order(
        old, "RE", 0, [{"code": "A", "pic_start": 0, "pic_end": 4}]
    )
    order_id = order["id"]

    def try_handover(_):
        try:
            return ("ok", service.handover_reel(order_id, old, new, None))
        except service.ApiError as exc:
            return ("err", exc.code)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(try_handover, [0, 0]))

    assert [r[0] for r in results].count("ok") == 1
    assert "FROM_SHIFT_MISMATCH" in [r[1] for r in results if r[0] == "err"]
    detail = service.get_order(order_id)
    assert detail["handover_count"] == 1
    assert detail["current_shift_id"] == new
