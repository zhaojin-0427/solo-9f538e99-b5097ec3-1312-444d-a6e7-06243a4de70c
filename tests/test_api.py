"""End-to-end tests over the HTTP API, covering the accounting rules."""

import pytest


def make_shift(client, loads: int, frames: int) -> int:
    resp = client.post("/api/shifts", json={"label": "test", "max_loads": loads, "max_frames": frames})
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


def test_happy_path_completes_with_two_passes(client):
    # Offset +10: picture 100-104 -> sound 110-114.
    shift = make_shift(client, loads=2, frames=20)
    order = make_order(client, shift, 10, [shot("A", 100, 104)])

    plan = client.get(f"/api/orders/{order}/plan").json()
    assert plan["feasible"] is True
    assert plan["claimable"] is True
    assert len(plan["passes"]) == 1
    assert plan["passes"][0]["pic_range"] == [100, 104]
    assert plan["passes"][0]["sound_range"] == [110, 114]
    assert plan["plan_usage"] == {"loads": 1, "frames": 5}

    claim = client.post(f"/api/orders/{order}/claims", json={"note": "装片一"}).json()
    assert claim["scan"]["seq"] == 1
    assert claim["order_usage"] == {"loads": 1, "frames": 5}
    assert claim["shift_remaining"] == {"loads": 1, "frames": 15}

    # Claiming again before reporting is refused.
    blocked = client.post(f"/api/orders/{order}/claims", json={})
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "PREVIOUS_SCAN_OPEN"

    scan_id = claim["scan"]["id"]
    receipt = client.post(
        f"/api/scans/{scan_id}/report",
        json={"pic_read": list(range(100, 105)), "sound_read": list(range(110, 115))},
    ).json()
    assert receipt["status"] == "reported"
    assert receipt["deliverable_shots"] == ["A"]
    assert receipt["order_status"] == "complete"
    assert receipt["order_usage"] == {"loads": 1, "frames": 5}

    detail = client.get(f"/api/orders/{order}").json()
    assert detail["status"] == "complete"
    assert detail["shots"][0]["status"] == "deliverable"


def test_preread_picture_only_still_needs_sound(client):
    shift = make_shift(client, loads=2, frames=10)
    order = make_order(client, shift, 2, [shot("A", 10, 14, pre_pic=range(10, 15))])

    plan = client.get(f"/api/orders/{order}/plan").json()
    assert plan["missing_frames_total"] == {"pic": 0, "sound": 5}
    # Sound-only gaps still require scanning their picture coordinate.
    assert plan["passes"][0]["pic_range"] == [10, 14]

    claim = client.post(f"/api/orders/{order}/claims", json={}).json()
    client.post(
        f"/api/scans/{claim['scan']['id']}/report",
        json={"pic_read": list(range(10, 15)), "sound_read": list(range(12, 17))},
    )
    detail = client.get(f"/api/orders/{order}").json()
    assert detail["deliverable_shots"] == ["A"]


def test_failed_pass_is_charged_and_can_resume(client):
    shift = make_shift(client, loads=3, frames=20)
    order = make_order(client, shift, 0, [shot("A", 0, 9)])

    first = client.post(f"/api/orders/{order}/claims", json={}).json()
    assert first["order_usage"] == {"loads": 1, "frames": 10}

    receipt = client.post(
        f"/api/scans/{first['scan']['id']}/report",
        json={"failed": True},
    ).json()
    assert receipt["status"] == "failed"
    assert receipt["charged"]["refunded"] is False
    assert receipt["deliverable_shots"] == []

    # Nothing was read, so the same 10 frames are still required.
    assert client.get(f"/api/orders/{order}").json()["usage"] == {"loads": 1, "frames": 10}

    second = client.post(f"/api/orders/{order}/claims", json={}).json()
    assert second["scan"]["seq"] == 2
    assert second["order_usage"] == {"loads": 2, "frames": 20}
    client.post(
        f"/api/scans/{second['scan']['id']}/report",
        json={"pic_read": list(range(0, 10)), "sound_read": list(range(0, 10))},
    )
    detail = client.get(f"/api/orders/{order}").json()
    assert detail["deliverable_shots"] == ["A"]
    assert detail["usage"] == {"loads": 2, "frames": 20}


def test_reading_one_bad_frame_then_finishing(client):
    """A pass where one picture frame comes back blank is charged in full;
    the next plan asks only for that frame and the still-missing sound."""
    shift = make_shift(client, loads=3, frames=30)
    order = make_order(client, shift, 0, [shot("A", 0, 4)])

    claim = client.post(f"/api/orders/{order}/claims", json={}).json()
    scan_id = claim["scan"]["id"]
    client.post(
        f"/api/scans/{scan_id}/report",
        json={"pic_read": [0, 1, 3, 4], "sound_read": [0, 1, 2, 3, 4]},
    )

    plan = client.get(f"/api/orders/{order}/plan").json()
    assert plan["feasible"] is True
    assert plan["missing"] == [
        {
            "shot_code": "A",
            "pic_ranges": [[2, 2]],
            "sound_ranges": [],
            "pic_frames": 1,
            "sound_frames": 0,
        }
    ]
    assert plan["passes"][0]["pic_range"] == [2, 2]

    claim2 = client.post(f"/api/orders/{order}/claims", json={}).json()
    assert claim2["charged"]["frames"] == 1
    client.post(
        f"/api/scans/{claim2['scan']['id']}/report",
        json={"pic_read": [2], "sound_read": [2]},
    )
    detail = client.get(f"/api/orders/{order}").json()
    assert detail["deliverable_shots"] == ["A"]
    assert detail["usage"] == {"loads": 2, "frames": 6}


def test_shortfall_reports_missing_frames_and_blocks_claim(client):
    shift = make_shift(client, loads=2, frames=5)
    order = make_order(client, shift, 0, [shot("A", 0, 9)])

    plan = client.get(f"/api/orders/{order}/plan").json()
    assert plan["feasible"] is False
    assert plan["claimable"] is False
    assert plan["shortfall"]["frames"] == 5
    assert plan["missing_frames_total"] == {"pic": 10, "sound": 10}
    assert plan["missing"][0]["pic_ranges"] == [[0, 9]]

    resp = client.post(f"/api/orders/{order}/claims", json={})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "INSUFFICIENT_ALLOWANCE"


def test_multiple_shots_deliver_independently(client):
    shift = make_shift(client, loads=3, frames=40)
    order = make_order(
        client,
        shift,
        5,
        [
            shot("A", 100, 103),
            shot("B", 200, 203),
        ],
    )
    plan = client.get(f"/api/orders/{order}/plan").json()
    assert len(plan["passes"]) == 2
    assert plan["plan_usage"] == {"loads": 2, "frames": 8}

    first = client.post(f"/api/orders/{order}/claims", json={}).json()
    client.post(
        f"/api/scans/{first['scan']['id']}/report",
        json={"pic_read": [100, 101, 102, 103], "sound_read": [105, 106, 107, 108]},
    )
    detail = client.get(f"/api/orders/{order}").json()
    assert detail["deliverable_shots"] == ["A"]
    assert detail["pending_shots"] == ["B"]

    second = client.post(f"/api/orders/{order}/claims", json={}).json()
    assert second["scan"]["pic_range"] == [200, 203]
    client.post(
        f"/api/scans/{second['scan']['id']}/report",
        json={"pic_read": [200, 201, 202, 203], "sound_read": [205, 206, 207, 208]},
    )
    assert client.get(f"/api/orders/{order}").json()["status"] == "complete"


def test_bridging_gap_when_loads_tight(client):
    """Two shots 10 frames apart with only one load left: the gap is scanned
    and charged as part of the single pass."""
    shift = make_shift(client, loads=1, frames=40)
    order = make_order(
        client,
        shift,
        0,
        [
            shot("A", 0, 4, pre_pic=[0, 1, 3, 4], pre_sound=range(0, 5)),
            shot("B", 15, 19, pre_pic=[15, 16, 18, 19], pre_sound=range(15, 20)),
        ],
        reel="R-002",
    )
    plan = client.get(f"/api/orders/{order}/plan").json()
    assert plan["feasible"] is True
    assert len(plan["passes"]) == 1
    assert plan["passes"][0]["pic_range"] == [2, 17]
    assert plan["passes"][0]["frames_charged"] == 16
    assert plan["passes"][0]["bridged_gap_frames"] == 14

    claim = client.post(f"/api/orders/{order}/claims", json={}).json()
    client.post(
        f"/api/scans/{claim['scan']['id']}/report",
        json={"pic_read": [2, 17], "sound_read": [2, 17]},
    )
    detail = client.get(f"/api/orders/{order}").json()
    assert detail["deliverable_shots"] == ["A", "B"]


def test_idempotent_report_and_immutable_report(client):
    shift = make_shift(client, loads=2, frames=20)
    order = make_order(client, shift, 0, [shot("A", 0, 4)])
    claim = client.post(f"/api/orders/{order}/claims", json={}).json()
    scan_id = claim["scan"]["id"]
    body = {"pic_read": [0, 1, 2], "sound_read": [0, 1, 2]}

    first = client.post(f"/api/scans/{scan_id}/report", json=body)
    assert first.status_code == 200
    assert first.json()["duplicate"] is False

    again = client.post(f"/api/scans/{scan_id}/report", json=body)
    assert again.status_code == 200
    assert again.json()["duplicate"] is True
    assert again.json()["new_reads"] == first.json()["new_reads"]

    # Usage did not change on the repeat.
    detail = client.get(f"/api/orders/{order}").json()
    assert detail["usage"] == {"loads": 1, "frames": 5}
    assert detail["shots"][0]["pic_frames_read"] == 3

    changed = client.post(
        f"/api/scans/{scan_id}/report",
        json={"pic_read": [0, 1, 2, 3, 4], "sound_read": [0, 1, 2, 3, 4]},
    )
    assert changed.status_code == 409
    assert changed.json()["error"]["code"] == "SCAN_ALREADY_REPORTED"


def test_report_frames_outside_scan_rejected(client):
    shift = make_shift(client, loads=2, frames=20)
    order = make_order(client, shift, 5, [shot("A", 0, 4)])
    claim = client.post(f"/api/orders/{order}/claims", json={}).json()
    scan_id = claim["scan"]["id"]
    resp = client.post(
        f"/api/scans/{scan_id}/report",
        json={"pic_read": [0, 1, 2], "sound_read": [4, 5, 6]},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["details"]["frame_path"] == "sound"


def test_order_validation_rejects_bad_ranges_and_prereads(client):
    shift = make_shift(client, loads=2, frames=20)
    bad = client.post(
        f"/api/orders?shift_id={shift}",
        json={"reel_code": "R-9", "offset": 3, "shots": [shot("A", 5, 2)]},
    )
    assert bad.status_code == 422

    bad_pre = client.post(
        f"/api/orders?shift_id={shift}",
        json={"reel_code": "R-8", "offset": 3, "shots": [shot("A", 0, 4, pre_pic=[9])]},
    )
    assert bad_pre.status_code == 422
    assert bad_pre.json()["error"]["code"] == "INVALID_PRE_READ"


def test_duplicate_reel_rejected_within_shift(client):
    shift = make_shift(client, loads=2, frames=20)
    make_order(client, shift, 0, [shot("A", 0, 4)])
    dup = client.post(
        f"/api/orders?shift_id={shift}",
        json={"reel_code": "R-001", "offset": 0, "shots": [shot("B", 0, 4)]},
    )
    assert dup.status_code == 409


def test_overlapping_shots_rejected(client):
    shift = make_shift(client, loads=2, frames=20)
    resp = client.post(
        f"/api/orders?shift_id={shift}",
        json={
            "reel_code": "R-OV",
            "offset": 0,
            "shots": [shot("A", 0, 4), shot("B", 4, 8)],
        },
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "SHOTS_OVERLAP"


def test_no_remaining_loads_blocks_with_shortfall(client):
    shift = make_shift(client, loads=1, frames=20)
    order = make_order(client, shift, 0, [shot("A", 0, 4)]) 
    first = client.post(f"/api/orders/{order}/claims", json={}).json()
    client.post(f"/api/scans/{first['scan']['id']}/report", json={"failed": True})

    plan = client.get(f"/api/orders/{order}/plan").json()
    assert plan["feasible"] is False
    assert plan["shortfall"]["loads"] >= 1
    assert plan["shortfall"]["missing_frames"] == 5
    resp = client.post(f"/api/orders/{order}/claims", json={})
    assert resp.status_code == 409
