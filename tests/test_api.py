import importlib

import pytest
from fastapi.testclient import TestClient


NIGHT = {
    "trips": [
        {"trip_id": "G1001", "planned_departure": 60, "latest_departure": 75},
        {"trip_id": "G2001", "planned_departure": 68, "latest_departure": 120},
        {"trip_id": "G3001", "planned_departure": 100, "latest_departure": 130},
    ],
    "connections": [
        {
            "connection_id": "C1",
            "from_trip_id": "G1001",
            "to_trip_id": "G2001",
            "min_transfer_minutes": 10,
        },
        {
            "connection_id": "C2",
            "from_trip_id": "G2001",
            "to_trip_id": "G3001",
            "min_transfer_minutes": 25,
        },
    ],
}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("LASTBUS_DB_PATH", str(tmp_path / "night.db"))
    import app.main as main

    importlib.reload(main)
    with TestClient(main.app) as test_client:
        yield test_client


def test_docs_available(client):
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").json()["info"]["title"] == "末班接驳调度 API"


def test_put_and_get_night_roundtrip(client):
    resp = client.put("/api/night", json=NIGHT)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [t["trip_id"] for t in body["trips"]] == ["G1001", "G2001", "G3001"]
    assert body["actuals"] == []

    fetched = client.get("/api/night").json()
    assert fetched["connections"] == NIGHT["connections"]
    assert fetched["snapshot_digest"] == body["snapshot_digest"]


def test_limits_enforced(client):
    too_many = {
        "trips": [
            {"trip_id": f"T{i}", "planned_departure": 10, "latest_departure": 60}
            for i in range(11)
        ],
        "connections": [],
    }
    assert client.put("/api/night", json=too_many).status_code == 422

    trips = [
        {"trip_id": f"T{i}", "planned_departure": 10, "latest_departure": 60}
        for i in range(10)
    ]
    # 12 条接驳只能复用同一对车次之外的组合；这里用 T0->T1 起、
    # 跳到 T9->T0 方向不构成重复对，共 12 条。
    pairs = [(f"T{i}", f"T{j}") for i in range(10) for j in range(10) if i != j]
    conns = [
        {
            "connection_id": f"C{i}",
            "from_trip_id": src,
            "to_trip_id": dst,
            "min_transfer_minutes": 1,
        }
        for i, (src, dst) in enumerate(pairs[:12])
    ]
    assert len(trips) == 10 and len(conns) == 12
    assert client.put("/api/night", json={"trips": trips, "connections": conns}).status_code == 200

    conns_13 = conns + [
        {
            "connection_id": "CX",
            "from_trip_id": "T0",
            "to_trip_id": "T9",
            "min_transfer_minutes": 1,
        }
    ]
    assert client.put("/api/night", json={"trips": trips, "connections": conns_13}).status_code == 422


def test_semantic_validation(client):
    bad_latest = {
        "trips": [{"trip_id": "A", "planned_departure": 30, "latest_departure": 20}],
        "connections": [],
    }
    assert client.put("/api/night", json=bad_latest).status_code == 422

    unknown_trip = {
        "trips": [{"trip_id": "A", "planned_departure": 10, "latest_departure": 40}],
        "connections": [
            {
                "connection_id": "C1",
                "from_trip_id": "A",
                "to_trip_id": "ZZZ",
                "min_transfer_minutes": 5,
            }
        ],
    }
    assert client.put("/api/night", json=unknown_trip).status_code == 422

    duplicate = {
        "trips": [
            {"trip_id": "A", "planned_departure": 10, "latest_departure": 40},
            {"trip_id": "A", "planned_departure": 12, "latest_departure": 40},
        ],
        "connections": [],
    }
    assert client.put("/api/night", json=duplicate).status_code == 422


def test_dispatch_requires_night(client):
    assert client.get("/api/dispatch", params={"current_minute": 0}).status_code == 404


def test_actual_first_report_wins(client):
    client.put("/api/night", json=NIGHT)
    first = client.post("/api/trips/G1001/actual", json={"minute": 72})
    assert first.status_code == 200
    assert first.json()["created"] is True
    assert first.json()["actual_departure"] == 72

    second = client.post("/api/trips/G1001/actual", json={"minute": 99})
    assert second.status_code == 200
    assert second.json()["created"] is False
    assert second.json()["actual_departure"] == 72
    assert "未覆盖" in second.json()["message"]

    night = client.get("/api/night").json()
    assert [a["minute"] for a in night["actuals"] if a["trip_id"] == "G1001"] == [72]


def test_actual_outside_window_is_kept_and_flagged(client):
    client.put("/api/night", json=NIGHT)
    resp = client.post("/api/trips/G1001/actual", json={"minute": 140})
    assert resp.status_code == 200
    assert resp.json()["actual_departure"] == 140
    assert resp.json()["outside_plan_window"] is True

    dispatch = client.get("/api/dispatch", params={"current_minute": 70}).json()
    trip = next(t for t in dispatch["trips"] if t["trip_id"] == "G1001")
    assert trip["status"] == "actual"
    assert trip["suggested_departure"] == 140
    assert trip["outside_plan_window"] is True


def test_actual_unknown_trip_404(client):
    client.put("/api/night", json=NIGHT)
    assert client.post("/api/trips/NOPE/actual", json={"minute": 1}).status_code == 404


def test_dispatch_full_shape_and_snapshot(client):
    client.put("/api/night", json=NIGHT)
    client.post("/api/trips/G1001/actual", json={"minute": 72})

    resp = client.get("/api/dispatch", params={"current_minute": 70})
    assert resp.status_code == 200
    body = resp.json()

    assert body["current_minute"] == 70
    assert body["actual_departures"] == {"G1001": 72}
    assert body["actual_snapshot"]["actual_count"] == 1

    trips = {t["trip_id"]: t for t in body["trips"]}
    assert trips["G1001"]["status"] == "actual"
    assert trips["G1001"]["suggested_departure"] == 72
    assert trips["G2001"]["status"] == "pending"
    assert trips["G2001"]["earliest_departure"] == 70  # max(70, 68)
    assert trips["G2001"]["suggested_departure"] == 82
    assert trips["G3001"]["suggested_departure"] == 107
    assert body["kept_connection_ids"] == ["C1", "C2"]
    assert body["unkept_connection_ids"] == []
    assert body["review_connection_ids"] == []


def test_dispatch_uses_single_snapshot_for_all_fields(client):
    client.put("/api/night", json=NIGHT)
    client.post("/api/trips/G1001/actual", json={"minute": 72})
    body = client.get("/api/dispatch", params={"current_minute": 70}).json()

    digest = body["actual_snapshot"]["digest"]
    night = client.get("/api/night").json()
    assert digest == night["snapshot_digest"]
    assert night["actuals"][0]["trip_id"] == "G1001"

    actual_trip = next(t for t in body["trips"] if t["trip_id"] == "G1001")
    assert actual_trip["actual_departure"] == body["actual_departures"]["G1001"]


def test_pending_earliest_uses_later_of_current_and_planned(client):
    client.put("/api/night", json=NIGHT)
    body = client.get("/api/dispatch", params={"current_minute": 90}).json()

    trips = {t["trip_id"]: t for t in body["trips"]}
    assert trips["G2001"]["earliest_departure"] == 90
    assert trips["G1001"]["status"] == "overdue"
    assert trips["G1001"]["suggested_departure"] is None
    assert body["overdue_trip_ids"] == ["G1001"]
    assert body["review_connection_ids"] == ["C1"]
    # C2 不涉及待核车，但 G2001 已待发，G3001 也待发
    assert body["kept_connection_ids"] == ["C2"]
    assert body["unkept_connection_ids"] == []


def test_review_connection_excluded_even_if_other_trip_pending(client):
    client.put("/api/night", json=NIGHT)
    body = client.get("/api/dispatch", params={"current_minute": 80}).json()

    # current=80 超过 G1001 最晚 75 -> G1001 待核
    assert body["overdue_trip_ids"] == ["G1001"]
    assert body["review_connection_ids"] == ["C1"]
    assert body["kept_connection_ids"] == ["C2"]
    # G2001 最早 80 -> G3001 需 105
    trips = {t["trip_id"]: t for t in body["trips"]}
    assert trips["G2001"]["suggested_departure"] == 80
    assert trips["G3001"]["suggested_departure"] == 105


def test_dispatch_trade_off_and_unkept_list(client):
    night = {
        "trips": [
            {"trip_id": "A", "planned_departure": 10, "latest_departure": 100},
            {"trip_id": "B", "planned_departure": 20, "latest_departure": 100},
            {"trip_id": "C", "planned_departure": 30, "latest_departure": 100},
        ],
        "connections": [
            {
                "connection_id": "C1",
                "from_trip_id": "A",
                "to_trip_id": "B",
                "min_transfer_minutes": 20,
            },
            {
                "connection_id": "C2",
                "from_trip_id": "B",
                "to_trip_id": "C",
                "min_transfer_minutes": 10,
            },
        ],
    }
    client.put("/api/night", json=night)
    client.post("/api/trips/C/actual", json={"minute": 30})

    body = client.get("/api/dispatch", params={"current_minute": 0}).json()

    assert body["kept_connection_ids"] == ["C2"]
    assert body["unkept_connection_ids"] == ["C1"]
    assert body["total_delay_minutes"] == 0
    conns = {c["connection_id"]: c for c in body["connections"]}
    assert conns["C1"]["status"] == "unkept"
    assert conns["C1"]["slack_minutes"] < 0
    assert conns["C2"]["status"] == "kept"
    assert conns["C2"]["slack_minutes"] == 0


def test_reentry_blocked_after_actuals_unless_forced(client):
    client.put("/api/night", json=NIGHT)
    client.post("/api/trips/G1001/actual", json={"minute": 72})

    blocked = client.put("/api/night", json=NIGHT)
    assert blocked.status_code == 409

    forced = client.put("/api/night", json=NIGHT, params={"force": True})
    assert forced.status_code == 200
    assert forced.json()["actuals"] == []


def test_delete_night_requires_force_when_actuals_exist(client):
    client.put("/api/night", json=NIGHT)
    client.post("/api/trips/G1001/actual", json={"minute": 72})

    assert client.delete("/api/night").status_code == 409
    deleted = client.delete("/api/night", params={"force": True})
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "actuals_discarded": 1}
    assert client.get("/api/night").json()["trips"] == []


def test_dispatch_rejects_negative_current(client):
    assert client.get("/api/dispatch", params={"current_minute": -1}).status_code == 422


def test_late_actual_after_latest_is_accepted_and_not_overdue(client):
    client.put("/api/night", json=NIGHT)
    # G1001 最晚 75，当前已 100，仍可补报实发
    resp = client.post("/api/trips/G1001/actual", json={"minute": 90})
    assert resp.status_code == 200
    assert resp.json()["actual_departure"] == 90
    assert resp.json()["outside_plan_window"] is True

    body = client.get("/api/dispatch", params={"current_minute": 100}).json()
    trips = {t["trip_id"]: t for t in body["trips"]}
    assert body["overdue_trip_ids"] == []
    assert body["review_connection_ids"] == []
    assert trips["G1001"]["status"] == "actual"
    assert trips["G1001"]["suggested_departure"] == 90
    # G2001 当前 100 起算，需 >= 90+10；G3001 需 >= 110+25
    assert trips["G2001"]["suggested_departure"] == 100
    assert trips["G3001"]["suggested_departure"] == 125
    assert body["kept_connection_ids"] == ["C1", "C2"]
    assert body["unkept_connection_ids"] == []


def test_early_actual_below_planned_is_kept_as_is(client):
    client.put("/api/night", json=NIGHT)
    resp = client.post("/api/trips/G2001/actual", json={"minute": 50})
    assert resp.status_code == 200
    assert resp.json()["actual_departure"] == 50
    assert resp.json()["outside_plan_window"] is True

    body = client.get("/api/dispatch", params={"current_minute": 60}).json()
    trips = {t["trip_id"]: t for t in body["trips"]}
    assert trips["G2001"]["status"] == "actual"
    assert trips["G2001"]["suggested_departure"] == 50
    # G1001 待发，需在 50-10=40 前发出已不可能 -> C1 未保住
    assert trips["G1001"]["suggested_departure"] == 60
    assert body["unkept_connection_ids"] == ["C1"]
    assert body["kept_connection_ids"] == ["C2"]
    assert trips["G3001"]["suggested_departure"] == 100


def test_pending_never_exceeds_latest_even_when_connection_wants_more(client):
    night = {
        "trips": [
            {"trip_id": "A", "planned_departure": 10, "latest_departure": 100},
            {"trip_id": "B", "planned_departure": 20, "latest_departure": 40},
        ],
        "connections": [
            {
                "connection_id": "C1",
                "from_trip_id": "A",
                "to_trip_id": "B",
                "min_transfer_minutes": 60,
            }
        ],
    }
    client.put("/api/night", json=night)
    client.post("/api/trips/A/actual", json={"minute": 90})

    body = client.get("/api/dispatch", params={"current_minute": 0}).json()
    trips = {t["trip_id"]: t for t in body["trips"]}
    assert trips["B"]["status"] == "pending"
    assert trips["B"]["suggested_departure"] == 20
    assert trips["B"]["suggested_departure"] <= trips["B"]["latest_departure"]
    assert body["unkept_connection_ids"] == ["C1"]
    conn = body["connections"][0]
    assert conn["status"] == "unkept"
    assert conn["slack_minutes"] < 0


def test_conflict_keeps_one_and_reports_the_other(client):
    night = {
        "trips": [
            {"trip_id": "A", "planned_departure": 10, "latest_departure": 100},
            {"trip_id": "B", "planned_departure": 20, "latest_departure": 100},
            {"trip_id": "C", "planned_departure": 30, "latest_departure": 100},
        ],
        "connections": [
            {
                "connection_id": "C1",
                "from_trip_id": "A",
                "to_trip_id": "B",
                "min_transfer_minutes": 20,
            },
            {
                "connection_id": "C2",
                "from_trip_id": "B",
                "to_trip_id": "C",
                "min_transfer_minutes": 10,
            },
        ],
    }
    client.put("/api/night", json=night)
    client.post("/api/trips/C/actual", json={"minute": 30})

    body = client.get("/api/dispatch", params={"current_minute": 0}).json()
    assert body["kept_connection_ids"] == ["C2"]
    assert body["unkept_connection_ids"] == ["C1"]
    conns = {c["connection_id"]: c for c in body["connections"]}
    assert conns["C1"]["from_departure"] == 10
    assert conns["C1"]["to_departure"] == 20
    assert conns["C2"]["slack_minutes"] == 0


def test_reentry_conflict_keeps_original_data(client):
    client.put("/api/night", json=NIGHT)
    client.post("/api/trips/G1001/actual", json={"minute": 72})

    changed = {
        "trips": [
            {"trip_id": "X", "planned_departure": 10, "latest_departure": 20}
        ],
        "connections": [],
    }
    assert client.put("/api/night", json=changed).status_code == 409

    night = client.get("/api/night").json()
    assert [t["trip_id"] for t in night["trips"]] == ["G1001", "G2001", "G3001"]
    assert [a["minute"] for a in night["actuals"]] == [72]
