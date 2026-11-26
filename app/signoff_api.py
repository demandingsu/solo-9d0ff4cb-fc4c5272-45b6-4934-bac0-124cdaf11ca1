"""交班签单的 HTTP 接口（与具体 URL 前缀无关，可被挂到多组别名下）。

规范前缀 ``/api/signoffs``：

- ``POST /api/signoffs``                 签单（提交已核实停运车次）
- ``GET  /api/signoffs``                 单号列表 / 按查询参数查单
- ``GET  /api/signoffs/{sheet_id}``      凭单号查原单与实发附记
- ``POST /api/signoffs/{id}/supplements``                 body 带 trip_id
- ``POST /api/signoffs/{id}/trips/{trip_id}/actual``      路径带车次补报

同一个 router 在 ``app.main`` 里还会挂到 sheets/handovers/orders 等
常见命名前缀下（别名默认不出现在 /docs，避免文档重复）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.encoders import jsonable_encoder

from . import db, signoff
from .schemas import ActualIn, SignOffIn, SupplementIn

router = APIRouter(tags=["签单/交班单"])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load_sheet_view(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    reconcile_current: bool,
) -> dict[str, Any]:
    """取出冻结快照并合并单级附记。

    若该单正是当前在用世代的单，再用 actual_departures 做一次内存对账，
    使得绕过 API 直接写库的首次实发也能在查单时看到；历史世代/已清空
    班表绝不参与对账，因此新班表同号车次不会串入旧单。
    """
    payload = json.loads(row["payload_json"])
    annotation_rows: list[Any] = list(db.list_annotations(conn, row["sheet_id"]))
    known_trips = {item["trip_id"] for item in payload.get("trips", [])}
    # 只有签发结论为“停运”的车，其后出现的实发才算“补报附记”；
    # 签发时已报实发的车属于结论本身，不能被当成附记。
    suspended_trips = {
        item["trip_id"]
        for item in payload.get("trips", [])
        if item.get("result") == signoff.RESULT_SUSPENDED
    }
    annotated = {item["trip_id"] for item in annotation_rows}

    current_generation_id = db.current_generation_id(conn)
    if reconcile_current and row["generation_id"] == current_generation_id:
        actual_rows = conn.execute(
            "SELECT trip_id, minute, recorded_at FROM actual_departures"
        ).fetchall()
        for actual_row in actual_rows:
            trip_id = actual_row["trip_id"]
            if (
                trip_id in known_trips
                and trip_id in suspended_trips
                and trip_id not in annotated
            ):
                annotation_rows.append(
                    {
                        "trip_id": trip_id,
                        "minute": actual_row["minute"],
                        "recorded_at": actual_row["recorded_at"],
                        "created_at": actual_row["recorded_at"],
                    }
                )
                annotated.add(trip_id)

    return signoff.decorate_with_annotations(payload, annotation_rows)


def _validation_rejection(evaluation: signoff.SignoffEvaluation):
    """构造“整单退回”的 422 响应：顶层与 detail 内都带三类车次清单。"""
    from fastapi.responses import JSONResponse

    groups = evaluation.error_groups()
    message = signoff.signoff_error_message(groups)
    short_groups = {
        "missing": groups["missing_trip_ids"],
        "both": groups["both_trip_ids"],
        "unknown": groups["unknown_trip_ids"],
    }
    content = {
        "ok": False,
        "rejected": True,
        "error": "signoff_validation_failed",
        "message": message,
        "detail": {"message": message, **groups, **short_groups},
        **groups,
        **short_groups,
    }
    return JSONResponse(status_code=422, content=jsonable_encoder(content))


@router.post("")
@router.post("/", include_in_schema=False)
@router.post("/sign", include_in_schema=False)
@router.post("/issue", include_in_schema=False)
@router.post("/confirm", include_in_schema=False)
@router.put("")
@router.put("/", include_in_schema=False)
def create_signoff(
    payload: SignOffIn | None = Body(default=None),
    suspended: list[str] | None = Query(default=None, description="停运车次（query 形式）"),
    cancelled: list[str] | None = Query(default=None, description="同 suspended"),
) -> Any:
    """签发交班单。同一班表世代重复调用只返回原单号。"""
    body = payload or SignOffIn()
    suspended_ids = list(body.suspended_trip_ids)
    for query_ids in (suspended, cancelled):
        if query_ids:
            for trip_id in query_ids:
                if trip_id not in suspended_ids:
                    suspended_ids.append(trip_id)

    try:
        with db.write_tx(db.database_path()) as conn:
            generation_id = db.current_generation_id(conn, create_if_missing=True)
            if generation_id is None:
                raise HTTPException(
                    status_code=404,
                    detail="尚未录入当晚班表，无法签单；请先 PUT /api/night",
                )

            existing = db.get_sheet_by_generation(conn, generation_id)
            if existing is not None:
                view = _load_sheet_view(conn, existing, reconcile_current=True)
                view.update(
                    {
                        "created": False,
                        "already_signed": True,
                        "idempotent_replay": True,
                        "duplicate": True,
                        "message": "同一份班表已签过交班单，返回原单号",
                    }
                )
                return view

            night = db.load_night(conn)
            assert night is not None  # generation 存在意味着班表存在

            evaluation = signoff.evaluate_signoff(
                night.trips, night.actuals, suspended_ids
            )
            if not evaluation.valid:
                return _validation_rejection(evaluation)

            recorded_rows = conn.execute(
                "SELECT trip_id, recorded_at FROM actual_departures"
            ).fetchall()
            recorded_at = {row["trip_id"]: row["recorded_at"] for row in recorded_rows}

            issued_at = _now()
            sheet_no = db.next_sheet_number(conn)
            sheet_id = "SO-" + uuid4().hex[:12]
            sheet_code = f"QD-{sheet_no:04d}"
            sheet_payload = signoff.build_sheet_payload(
                sheet_id=sheet_id,
                sheet_no=sheet_no,
                sheet_code=sheet_code,
                generation_id=generation_id,
                issued_at=issued_at,
                trips=night.trips,
                connections=night.connections,
                actuals=night.actuals,
                recorded_at=recorded_at,
                suspended_trip_ids=evaluation.suspended_trip_ids,
                note=body.note,
                operator=body.operator,
            )
            db.insert_sheet(
                conn,
                sheet_id=sheet_id,
                sheet_no=sheet_no,
                sheet_code=sheet_code,
                generation_id=generation_id,
                issued_at=issued_at,
                payload_json=json.dumps(sheet_payload, ensure_ascii=False),
            )
            row = db.get_sheet_by_identifier(conn, sheet_id)
            assert row is not None
            view = _load_sheet_view(conn, row, reconcile_current=False)
            view.update(
                {
                    "created": True,
                    "already_signed": False,
                    "idempotent_replay": False,
                    "duplicate": False,
                }
            )
            return view
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc


@router.get("")
@router.get("/", include_in_schema=False)
def list_signoffs(
    sheet_id: str | None = Query(default=None),
    id: str | None = Query(default=None),
    generation_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """列出全部交班单；带 sheet_id/id 查询参数时等价于凭单号查单。"""
    identifier = sheet_id or id
    if identifier:
        return {"sheet": _get_sheet_or_404(identifier), "queried_by": "sheet_id"}

    with db.read_snapshot(db.database_path()) as conn:
        rows = db.list_sheet_rows(conn)
        items = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            items.append(
                {
                    key: payload.get(key)
                    for key in (
                        "sheet_id",
                        "sheet_no",
                        "sheet_code",
                        "generation_id",
                        "issued_at",
                        "suspended_trip_ids",
                        "actual_trip_ids",
                        "kept_connection_ids",
                        "missed_connection_ids",
                        "suspended_connection_ids",
                        "counts",
                    )
                }
            )
            items[-1]["id"] = payload.get("sheet_id")
            items[-1]["message"] = payload.get("message")
        if generation_id:
            items = [item for item in items if item["generation_id"] == generation_id]
    return {
        "sheets": items,
        "items": items,
        "total": len(items),
        "count": len(items),
    }


def _get_sheet_or_404(identifier: str) -> dict[str, Any]:
    try:
        with db.read_snapshot(db.database_path()) as conn:
            row = db.get_sheet_by_identifier(conn, identifier)
            if row is None:
                raise HTTPException(
                    status_code=404, detail=f"找不到交班单号: {identifier}"
                )
            return _load_sheet_view(conn, row, reconcile_current=True)
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc


@router.get("/no/{sheet_code}")
def get_sheet_by_code(sheet_code: str) -> dict[str, Any]:
    """按人类单号（如 QD-0001）查单。"""
    return _get_sheet_or_404(sheet_code)


@router.get("/latest")
def get_latest_sheet() -> dict[str, Any]:
    """取最近签发的一张交班单（按顺序号）。"""
    try:
        with db.read_snapshot(db.database_path()) as conn:
            row = conn.execute(
                "SELECT * FROM signoff_sheets ORDER BY sheet_no DESC LIMIT 1"
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="还没有任何交班单")
            return _load_sheet_view(conn, row, reconcile_current=True)
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc


@router.get("/current")
def get_current_sheet() -> dict[str, Any]:
    """取当前在用班表对应的交班单（尚未签单则 404）。"""
    try:
        with db.read_snapshot(db.database_path()) as conn:
            generation_id = db.current_generation_id(conn)
            if not generation_id:
                raise HTTPException(status_code=404, detail="当前没有在用班表")
            row = db.get_sheet_by_generation(conn, generation_id)
            if row is None:
                raise HTTPException(status_code=404, detail="当前班表尚未签单")
            return _load_sheet_view(conn, row, reconcile_current=True)
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc


@router.get("/{sheet_id}")
def get_signoff(sheet_id: str) -> dict[str, Any]:
    """凭单号查原单；返回冻结的签发结论与后续补报的实发附记。"""
    return _get_sheet_or_404(sheet_id)


def _supplement(identifier: str, trip_id: str | None, minute: int | None) -> dict[str, Any]:
    if not trip_id:
        raise HTTPException(status_code=422, detail="补报必须提供 trip_id")
    if minute is None:
        raise HTTPException(status_code=422, detail="补报必须提供 minute")

    try:
        with db.write_tx(db.database_path()) as conn:
            row = db.get_sheet_by_identifier(conn, identifier)
            if row is None:
                raise HTTPException(
                    status_code=404, detail=f"找不到交班单号: {identifier}"
                )
            snapshot = json.loads(row["payload_json"])
            sheet_trip_ids = {item["trip_id"] for item in snapshot.get("trips", [])}
            if trip_id not in sheet_trip_ids:
                raise HTTPException(
                    status_code=404,
                    detail=f"车次 {trip_id} 不在交班单 {row['sheet_id']} 内",
                )

            current_generation_id = db.current_generation_id(conn)
            if current_generation_id != row["generation_id"]:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "该交班单对应的班表已清空或重录；旧单只保留原结论与附记，"
                        "不能再通过旧单补报。请直接对当前班表车次调用 "
                        "POST /api/trips/{trip_id}/actual。"
                    ),
                )

            trip_row = conn.execute(
                "SELECT planned_minute, latest_minute FROM trips WHERE trip_id = ?",
                (trip_id,),
            ).fetchone()
            if trip_row is None:
                raise HTTPException(
                    status_code=409,
                    detail="当前班表中已无该车次，无法补报；旧单结论与附记保持不变",
                )

            created = db.record_actual(conn, trip_id, minute)
            stored = conn.execute(
                "SELECT minute, recorded_at FROM actual_departures WHERE trip_id = ?",
                (trip_id,),
            ).fetchone()
            assert stored is not None
            annotation = db.attach_annotation_for_current_sheet(
                conn,
                trip_id,
                stored["minute"],
                stored["recorded_at"],
            )
            view = _load_sheet_view(conn, row, reconcile_current=False)
            entry_annotation = None
            for trip_entry in view["trips"]:
                if trip_entry["trip_id"] == trip_id:
                    entry_annotation = trip_entry.get("annotation")
                    break
            sheet_id = row["sheet_id"]
            kept_minute = stored["minute"]
            recorded_at = stored["recorded_at"]
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc

    if created:
        message = "补报已入账（首次），交班单已增加实发附记；签发结论照旧"
    else:
        message = f"该车已有实发 {kept_minute} 分钟，按只记首次规则未覆盖"
    return {
        "sheet_id": sheet_id,
        "id": sheet_id,
        "order_id": sheet_id,
        "trip_id": trip_id,
        "created": created,
        "duplicate": not created,
        "actual_departure": kept_minute,
        "minute": kept_minute,
        "first_reported_at": recorded_at,
        "recorded_at": recorded_at,
        "message": message,
        "annotation": entry_annotation or annotation,
        "sheet": view,
    }


@router.post("/{sheet_id}/supplements")
@router.put("/{sheet_id}/supplements")
def supplement_by_body(sheet_id: str, payload: SupplementIn) -> dict[str, Any]:
    """对单补报，车次放在 body：{"trip_id": "G1002", "minute": 96}。"""
    return _supplement(sheet_id, payload.trip_id, payload.minute)


@router.post("/{sheet_id}/supplement", include_in_schema=False)
@router.put("/{sheet_id}/supplement", include_in_schema=False)
def supplement_by_body_singular(sheet_id: str, payload: SupplementIn) -> dict[str, Any]:
    return _supplement(sheet_id, payload.trip_id, payload.minute)


@router.post("/{sheet_id}/actual", include_in_schema=False)
@router.put("/{sheet_id}/actual", include_in_schema=False)
def supplement_actual_alias(sheet_id: str, payload: SupplementIn) -> dict[str, Any]:
    """路径形如 /api/signoffs/{单号}/actual，车次仍放在 body。"""
    return _supplement(sheet_id, payload.trip_id, payload.minute)


@router.post("/{sheet_id}/annotations", include_in_schema=False)
def supplement_annotation_alias(sheet_id: str, payload: SupplementIn) -> dict[str, Any]:
    """补报附记的别名：/api/signoffs/{单号}/annotations。"""
    return _supplement(sheet_id, payload.trip_id, payload.minute)


@router.post("/{sheet_id}/trips/{trip_id}/actual")
def supplement_by_path_actual(
    sheet_id: str, trip_id: str, payload: ActualIn
) -> dict[str, Any]:
    """路径指定车次的补报，请求体与普通报实发一致：{"minute": 96}。"""
    return _supplement(sheet_id, trip_id, payload.minute)


@router.post("/{sheet_id}/trips/{trip_id}/supplement", include_in_schema=False)
def supplement_by_path_named(
    sheet_id: str, trip_id: str, payload: ActualIn
) -> dict[str, Any]:
    return _supplement(sheet_id, trip_id, payload.minute)
