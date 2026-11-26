"""夜班交班签单：校验、唯一签单、补报附记、清空/重录隔离。"""

import importlib
import threading

import pytest
from fastapi.testclient import TestClient

from app.schemas import SignOffIn
from app.signoff_api import create_signoff


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("LASTBUS_DB_PATH", str(tmp_path / "signoff.db"))
    import app.main as main

    importlib.reload(main)
    with TestClient(main.app) as test_client:
        yield test_client


NIGHT = {
    "trips": [
        {"trip_id": "G1001", "planned_departure": 60, "latest_departure": 90},
        {"trip_id": "G1002", "planned_departure": 65, "latest_departure": 95},
        {"trip_id": "G2001", "planned_departure": 80, "latest_departure": 120},
    ],
    "connections": [
        {
            "connection_id": "C1",
            "from_trip_id": "G1001",
            "to_trip_id": "G2001",
            "min_transfer_minutes": 15,
        },
        {
            "connection_id": "C2",
            "from_trip_id": "G1002",
            "to_trip_id": "G2001",
            "min_transfer_minutes": 30,
        },
    ],
}


def _seed_actuals(client):
    # G1001 实发 72，G2001 实发 80 -> C1 间隔 8 < 15 失接
    client.post("/api/trips/G1001/actual", json={"minute": 72})
    client.post("/api/trips/G2001/actual", json={"minute": 80})


def test_docs_expose_sign_supplement_and_query(client):
    spec = client.get("/openapi.json").json()
    paths = spec["paths"]
    assert "/api/signoffs" in paths
    assert "post" in paths["/api/signoffs"]
    assert "get" in paths["/api/signoffs"]
    assert "/api/signoffs/{sheet_id}" in paths
    assert "/api/signoffs/{sheet_id}/supplements" in paths
    # 既有报实发接口就是补报入口，仍在 /docs
    assert "/api/trips/{trip_id}/actual" in paths
    assert client.get("/docs").status_code == 200


def test_signoff_requires_night(client):
    resp = client.post("/api/signoffs", json={"suspended_trip_ids": []})
    assert resp.status_code == 404


def test_signoff_happy_path_records_results_and_verdicts(client):
    client.put("/api/night", json=NIGHT)
    _seed_actuals(client)

    resp = client.post("/api/signoffs", json={"suspended_trip_ids": ["G1002"]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["created"] is True
    sheet_id = body["sheet_id"]
    assert sheet_id and body["sheet_code"].startswith("QD-")

    # 每趟车都有结果
    results = {t["trip_id"]: t["result"] for t in body["trips"]}
    assert results == {"G1001": "actual", "G1002": "suspended", "G2001": "actual"}

    # C1: 80-72=8 < 15 -> 失接；C2 涉及停运 G1002 -> 另列
    assert body["kept_connection_ids"] == []
    assert body["missed_connection_ids"] == ["C1"]
    assert body["suspended_connection_ids"] == ["C2"]

    c1 = next(c for c in body["connections"] if c["connection_id"] == "C1")
    assert c1["verdict"] == "missed"
    assert c1["gap_minutes"] == 8
    assert c1["slack_minutes"] == -7
    assert c1["verdict_label"] == "失接"

    c2 = next(c for c in body["connections"] if c["connection_id"] == "C2")
    assert c2["verdict"] == "suspended"
    assert c2["verdict_label"] == "涉及停运"
    assert c2["gap_minutes"] is None

    # 查单返回同一份内容
    fetched = client.get(f"/api/signoffs/{sheet_id}").json()
    assert fetched["sheet_id"] == sheet_id
    assert fetched["missed_connection_ids"] == ["C1"]


def test_signoff_lists_missing_both_unknown_and_rejects_whole_sheet(client):
    client.put("/api/night", json=NIGHT)
    client.post("/api/trips/G1001/actual", json={"minute": 72})

    # G1001 已有实发却又报停运 -> both；G2001/G1002 无结果 -> missing；
    # G9 班表外 -> unknown
    resp = client.post(
        "/api/signoffs", json={"suspended_trip_ids": ["G1001", "G9", "G9"]}
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["both_trip_ids"] == ["G1001"]
    assert set(body["missing_trip_ids"]) == {"G1002", "G2001"}
    assert body["unknown_trip_ids"] == ["G9"]
    # detail 里也带分组
    assert body["detail"]["unknown_trip_ids"] == ["G9"]
    assert "G9" in body["message"]

    # 整单退回：没有生成任何单
    assert client.get("/api/signoffs").json()["total"] == 0

    # 补齐后可以正常签发
    client.post("/api/trips/G2001/actual", json={"minute": 80})
    ok = client.post("/api/signoffs", json={"suspended_trip_ids": ["G1002"]})
    assert ok.status_code == 200


def test_signoff_idempotent_returns_original_sheet_id(client):
    client.put("/api/night", json=NIGHT)
    _seed_actuals(client)
    first = client.post("/api/signoffs", json={"suspended_trip_ids": ["G1002"]})
    sid = first.json()["sheet_id"]

    # 即使再签时提交内容不同，也只返回原单号，不新增
    second = client.post("/api/signoffs", json={"suspended_trip_ids": []})
    assert second.status_code == 200
    body = second.json()
    assert body["sheet_id"] == sid
    assert body["created"] is False
    assert body["already_signed"] is True

    listing = client.get("/api/signoffs").json()
    assert listing["total"] == 1


def test_signoff_without_body_succeeds_when_every_trip_has_actual(client):
    night = {
        "trips": [
            {"trip_id": "A", "planned_departure": 10, "latest_departure": 60},
            {"trip_id": "B", "planned_departure": 20, "latest_departure": 60},
        ],
        "connections": [
            {
                "connection_id": "C1",
                "from_trip_id": "A",
                "to_trip_id": "B",
                "min_transfer_minutes": 5,
            }
        ],
    }
    client.put("/api/night", json=night)
    client.post("/api/trips/A/actual", json={"minute": 10})
    client.post("/api/trips/B/actual", json={"minute": 20})

    resp = client.post("/api/signoffs")
    assert resp.status_code == 200, resp.text
    assert resp.json()["suspended_trip_ids"] == []
    assert resp.json()["kept_connection_ids"] == ["C1"]


def test_alternative_request_shapes_are_accepted(client):
    client.put("/api/night", json=NIGHT)
    _seed_actuals(client)

    r1 = client.post("/api/signoffs", json={"cancelled_trip_ids": ["G1002"]})
    assert r1.status_code == 200, r1.text
    sid = r1.json()["sheet_id"]

    # 重复签返回原单，因此下面用新班表验证其他形态
    client.put("/api/night?force=true", json=NIGHT)
    _seed_actuals(client)
    r2 = client.post("/api/signoffs", json=["G1002"])
    assert r2.status_code == 200, r2.text
    assert r2.json()["sheet_id"] != sid

    client.put("/api/night?force=true", json=NIGHT)
    _seed_actuals(client)
    r3 = client.post(
        "/api/signoffs",
        json={"results": [{"trip_id": "G1002", "status": "cancelled"}]},
    )
    assert r3.status_code == 200, r3.text
    assert r3.json()["suspended_trip_ids"] == ["G1002"]

    client.put("/api/night?force=true", json=NIGHT)
    _seed_actuals(client)
    r4 = client.post("/api/signoffs?suspended=G1002")
    assert r4.status_code == 200, r4.text
    assert r4.json()["suspended_trip_ids"] == ["G1002"]


def test_get_unknown_sheet_404(client):
    assert client.get("/api/signoffs/NOPE").status_code == 404


def test_supplement_shows_annotation_but_conclusion_is_frozen(client):
    client.put("/api/night", json=NIGHT)
    _seed_actuals(client)
    sid = client.post(
        "/api/signoffs", json={"suspended_trip_ids": ["G1002"]}
    ).json()["sheet_id"]

    # 交错：签单之后补报停运车实发
    rep = client.post("/api/trips/G1002/actual", json={"minute": 96})
    assert rep.status_code == 200
    assert rep.json()["created"] is True
    assert rep.json()["annotation"]["sheet_id"] == sid

    # 只收首次：再报 120 不覆盖
    again = client.post("/api/trips/G1002/actual", json={"minute": 120})
    assert again.json()["created"] is False
    assert again.json()["actual_departure"] == 96

    sheet = client.get(f"/api/signoffs/{sid}").json()
    trip = next(t for t in sheet["trips"] if t["trip_id"] == "G1002")
    # 签发结论照旧：仍是停运，签发时实发为空
    assert trip["result"] == "suspended"
    assert trip["actual_departure"] is None
    # 附记可见
    assert trip["supplementary_actual"] == 96
    assert trip["annotation"]["minute"] == 96
    assert len(sheet["annotations"]) == 1
    # 接驳结论照旧：C2 仍在停运另列组，不会因为补报而改判
    assert sheet["suspended_connection_ids"] == ["C2"]
    c2 = next(c for c in sheet["connections"] if c["connection_id"] == "C2")
    assert c2["verdict"] == "suspended"

    # 单级补报入口同样遵守只记首次，并回带整单
    sup = client.post(
        f"/api/signoffs/{sid}/supplements",
        json={"trip_id": "G1002", "minute": 120},
    )
    assert sup.status_code == 200
    assert sup.json()["created"] is False
    assert sup.json()["sheet"]["sheet_id"] == sid

    # 路径带车次的补报入口
    sup2 = client.post(
        f"/api/signoffs/{sid}/trips/G1002/actual", json={"minute": 130}
    )
    assert sup2.status_code == 200
    assert sup2.json()["actual_departure"] == 96


def test_sheet_scoped_supplement_rejects_unknown_trip(client):
    client.put("/api/night", json=NIGHT)
    _seed_actuals(client)
    sid = client.post(
        "/api/signoffs", json={"suspended_trip_ids": ["G1002"]}
    ).json()["sheet_id"]
    resp = client.post(
        f"/api/signoffs/{sid}/supplements",
        json={"trip_id": "G999", "minute": 1},
    )
    assert resp.status_code == 404


def test_sheet_and_annotation_survive_clear(client):
    client.put("/api/night", json=NIGHT)
    _seed_actuals(client)
    sid = client.post(
        "/api/signoffs", json={"suspended_trip_ids": ["G1002"]}
    ).json()["sheet_id"]
    client.post("/api/trips/G1002/actual", json={"minute": 96})

    deleted = client.delete("/api/night?force=true")
    assert deleted.status_code == 200

    sheet = client.get(f"/api/signoffs/{sid}").json()
    assert sheet["sheet_id"] == sid
    assert sheet["suspended_trip_ids"] == ["G1002"]
    assert sheet["annotations"][0]["minute"] == 96

    # 清空后旧单补报入口拒绝写入，避免无班表状态下产生歧义
    resp = client.post(
        f"/api/signoffs/{sid}/supplements",
        json={"trip_id": "G1002", "minute": 5},
    )
    assert resp.status_code == 409


def test_rerecord_same_trip_ids_do_not_cross_into_old_sheet(client):
    client.put("/api/night", json=NIGHT)
    _seed_actuals(client)
    old = client.post(
        "/api/signoffs", json={"suspended_trip_ids": ["G1002"]}
    ).json()
    old_id = old["sheet_id"]
    client.post("/api/trips/G1002/actual", json={"minute": 96})

    # 重录：同样的车次号，但时刻完全不同
    new_night = {
        "trips": [
            {"trip_id": "G1001", "planned_departure": 200, "latest_departure": 260},
            {"trip_id": "G1002", "planned_departure": 210, "latest_departure": 260},
            {"trip_id": "G2001", "planned_departure": 230, "latest_departure": 300},
        ],
        "connections": [],
    }
    put = client.put("/api/night?force=true", json=new_night)
    assert put.status_code == 200

    # 重录后对“同号车次”上报实发
    rep = client.post("/api/trips/G1002/actual", json={"minute": 211})
    assert rep.status_code == 200
    # 新世代还没有单，因此不会挂到旧单上
    assert rep.json()["annotation"] is None

    old_sheet = client.get(f"/api/signoffs/{old_id}").json()
    old_trip = next(t for t in old_sheet["trips"] if t["trip_id"] == "G1002")
    assert old_trip["planned_departure"] == 65  # 旧快照时刻
    assert old_trip["result"] == "suspended"
    assert old_trip["supplementary_actual"] == 96  # 仍是旧附记，不是 211
    assert old_sheet["annotations"][0]["minute"] == 96

    # 旧单的单级补报入口也拒绝串写
    conflict = client.post(
        f"/api/signoffs/{old_id}/supplements",
        json={"trip_id": "G1002", "minute": 212},
    )
    assert conflict.status_code == 409

    # 新班表签单得到新单号，G1002 在新单里是“已报实发 211”，无附记
    new_sheet = client.post(
        "/api/signoffs", json={"suspended_trip_ids": ["G1001", "G2001"]}
    )
    assert new_sheet.status_code == 200
    new_id = new_sheet.json()["sheet_id"]
    assert new_id != old_id
    new_body = client.get(f"/api/signoffs/{new_id}").json()
    new_trip = next(t for t in new_body["trips"] if t["trip_id"] == "G1002")
    assert new_trip["result"] == "actual"
    assert new_trip["actual_departure"] == 211
    assert new_body["annotations"] == []

    # 两张单都在列表中
    assert client.get("/api/signoffs").json()["total"] == 2


def test_query_by_sheet_code_and_numeric_no(client):
    client.put("/api/night", json=NIGHT)
    _seed_actuals(client)
    body = client.post(
        "/api/signoffs", json={"suspended_trip_ids": ["G1002"]}
    ).json()
    sid, code, no = body["sheet_id"], body["sheet_code"], body["sheet_no"]

    assert client.get(f"/api/signoffs/{code}").json()["sheet_id"] == sid
    assert client.get(f"/api/signoffs/no/{code}").json()["sheet_id"] == sid
    assert client.get(f"/api/signoffs/{no}").json()["sheet_id"] == sid
    # 关键字入口
    assert client.get("/api/signoffs/latest").json()["sheet_id"] == sid
    assert client.get("/api/signoffs/current").json()["sheet_id"] == sid
    # 查询参数风格
    assert client.get("/api/signoffs", params={"sheet_id": sid}).json()["sheet"][
        "sheet_id"
    ] == sid


def test_current_endpoint_404_after_clear(client):
    client.put("/api/night", json=NIGHT)
    _seed_actuals(client)
    client.post("/api/signoffs", json={"suspended_trip_ids": ["G1002"]})
    assert client.get("/api/signoffs/current").status_code == 200
    client.delete("/api/night?force=true")
    assert client.get("/api/signoffs/current").status_code == 404
    # latest 仍可查旧单
    assert client.get("/api/signoffs/latest").status_code == 200


def test_naming_aliases_return_same_sheet(client):
    client.put("/api/night", json=NIGHT)
    _seed_actuals(client)
    sid = client.post(
        "/api/signoffs", json={"suspended_trip_ids": ["G1002"]}
    ).json()["sheet_id"]

    assert client.get(f"/api/sheets/{sid}").status_code == 200
    assert client.get(f"/api/handovers/{sid}").status_code == 200
    assert client.get(f"/api/orders/{sid}").status_code == 200
    replay = client.put("/api/orders", json={"suspended_trip_ids": ["G1002"]})
    assert replay.status_code == 200
    assert replay.json()["sheet_id"] == sid
    assert client.post("/api/night/sign", json={}).json()["sheet_id"] == sid


def test_concurrent_first_signs_create_exactly_one_sheet(client, tmp_path, monkeypatch):
    import app.db as db

    path = str(tmp_path / "concurrent_sign.db")
    monkeypatch.setenv("LASTBUS_DB_PATH", path)
    db.init_db(path)
    from app.scheduler import TripSpec

    with db.write_tx(path) as conn:
        db.replace_night(conn, [TripSpec("A", 10, 60)], [])
        db.record_actual(conn, "A", 11)

    barrier = threading.Barrier(8)
    results: list[dict] = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        sheet = create_signoff(
            SignOffIn(suspended_trip_ids=[]),
            None,
            None,
        )
        with lock:
            results.append(sheet)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == 8
    assert len({r["sheet_id"] for r in results}) == 1
    assert sum(1 for r in results if r["created"]) == 1

    with db.read_snapshot(path) as conn:
        assert len(db.list_sheet_rows(conn)) == 1
