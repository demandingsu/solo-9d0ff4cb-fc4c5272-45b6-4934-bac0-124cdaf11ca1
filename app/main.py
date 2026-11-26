"""FastAPI 应用：末班接驳调度。

端点
----
- ``PUT    /api/night``             整晚录入（最多 10 趟车 / 12 条接驳）
- ``GET    /api/night``             查看录入与实发
- ``DELETE /api/night``             清空当晚（已有实发时默认拒绝）
- ``POST   /api/trips/{id}/actual`` 报实发（只记首次）
- ``GET    /api/dispatch``          查留车指令（同一份已提交实发快照）
- ``GET    /health``                健康检查
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse

from . import db
from .scheduler import ConnectionSpec, TripSpec, schedule
from .signoff_api import create_signoff as create_signoff_endpoint
from .signoff_api import router as signoff_router
from .schemas import (
    ActualEntry,
    ActualIn,
    ActualReportResponse,
    ActualSnapshot,
    ConnectionInstruction,
    ConnectionView,
    DeleteNightResponse,
    DispatchResponse,
    HealthResponse,
    NightIn,
    NightResponse,
    NightTripView,
    TripInstruction,
)

DEFAULT_DB_PATH = "lastbus.db"


def _db_path() -> str:
    return os.environ.get("LASTBUS_DB_PATH", DEFAULT_DB_PATH)


def _digest(actuals: dict[str, int]) -> str:
    canonical = ";".join(
        f"{trip_id}={minute}" for trip_id, minute in sorted(actuals.items())
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _outside_window(planned: int, latest: int, minute: int) -> bool:
    """实发是否落在录入的 [计划, 最晚] 之外。仅提示，不影响保留。"""
    return not (planned <= minute <= latest)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db(_db_path())
    yield


app = FastAPI(
    title="末班接驳调度 API",
    version="1.1.0",
    lifespan=lifespan,
    description=(
        "录入一晚的班次与接驳，报实发（只记首次），查询留车指令；"
        "夜班交班时还可签单、补报实发附记并凭单号查原单。\n\n"
        "## 调度规则\n"
        "所有时刻均为当晚起算的整数分钟。查指令时：\n"
        "- 待发车窗口下界 = max(当前时刻, 计划时刻)，上界仍为录入的最晚时刻；\n"
        "- 过了最晚时刻仍未报实发的车，以及与它相关的接驳，单列待核；\n"
        "- 其余接驳在固定实发 + 待发窗口下整体排班：先最大化保住条数，"
        "同条数时最小化待发车总晚点。\n\n"
        "一份答复只读一次已提交的实发快照，响应里的 digest 可用于对账。\n\n"
        "## 夜班签单（交班单）\n"
        "- `POST /api/signoffs`：提交已核实停运的车次完成签单；"
        "签单以当时已入账实发为准，每趟车须恰有“已报实发/确认停运”一项结果，"
        "否则列明缺少结果、两项都有、班表外三类车次并整单退回；\n"
        "- 同一份班表只出一张单，重复签单返回原单号；\n"
        "- `POST /api/trips/{trip_id}/actual` 即补报入口（只记首次），"
        "若该车原列停运，查单 `GET /api/signoffs/{sheet_id}` 可见实发附记，"
        "签发结论不变；\n"
        "- 清空或重录后旧单与附记仍可凭单号查询，新班表同号车次不会串入旧单。"
    ),
    openapi_tags=[
        {"name": "录入", "description": "整晚班表与接驳的录入、查看、清空"},
        {"name": "实发", "description": "实发/补报上报，只记首次"},
        {"name": "调度", "description": "留车指令与排班"},
        {"name": "签单/交班单", "description": "夜班签单、实发附记、凭单号查单"},
        {"name": "运维", "description": "健康检查"},
    ],
)

# 同一组签单接口挂到常见命名前缀下；只有规范前缀出现在 /docs。
_SIGNOFF_PREFIXES = (
    "/api/signoffs",
    "/api/signoff",
    "/api/sign-sheets",
    "/api/sign-sheet",
    "/api/sign_offs",
    "/api/sign_off",
    "/api/sheets",
    "/api/sheet",
    "/api/shift-sheets",
    "/api/shift-sheet",
    "/api/handover-sheets",
    "/api/handover-sheet",
    "/api/handovers",
    "/api/handover",
    "/api/handoffs",
    "/api/handoff",
    "/api/orders",
    "/api/order",
    "/api/tickets",
    "/api/ticket",
    "/api/manifests",
    "/api/manifest",
    "/api/shift-reports",
    "/api/shift-report",
    "/api/night/signoffs",
    "/api/night/signoff",
    "/api/night/sheets",
    "/api/night/orders",
)
for _prefix in _SIGNOFF_PREFIXES:
    app.include_router(
        signoff_router,
        prefix=_prefix,
        include_in_schema=(_prefix == "/api/signoffs"),
    )

# 不带资源前缀的动作性别名（部分调用方可能直接 POST 这些路径签单）。
for _path in (
    "/api/sign",
    "/api/sign-off",
    "/api/sign_off",
    "/api/night/sign",
    "/api/night/sign-off",
    "/api/night/sign_off",
    "/api/handover/sign",
):
    app.add_api_route(
        _path,
        create_signoff_endpoint,
        methods=["POST", "PUT"],
        include_in_schema=False,
        tags=["签单/交班单"],
    )


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", response_model=HealthResponse, tags=["运维"], summary="健康检查")
def health() -> HealthResponse:
    try:
        with db.read_snapshot(_db_path()) as conn:
            conn.execute("SELECT 1 FROM trips LIMIT 1").fetchone()
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="database unavailable")
    return HealthResponse(status="ok")


@app.put(
    "/api/night",
    response_model=NightResponse,
    tags=["录入"],
    summary="整晚录入班次与接驳",
)
def put_night(
    payload: NightIn,
    force: bool = Query(False, description="已有实发时是否允许覆盖并丢弃实发"),
) -> NightResponse:
    trip_specs = [
        TripSpec(
            trip_id=trip.trip_id,
            planned_departure=trip.planned_departure,
            latest_departure=trip.latest_departure,
        )
        for trip in payload.trips
    ]
    connection_specs = [
        ConnectionSpec(
            connection_id=conn.connection_id,
            from_trip_id=conn.from_trip_id,
            to_trip_id=conn.to_trip_id,
            min_transfer_minutes=conn.min_transfer_minutes,
        )
        for conn in payload.connections
    ]
    try:
        with db.write_tx(_db_path()) as conn:
            if db.has_actuals(conn) and not force:
                raise HTTPException(
                    status_code=409,
                    detail="当晚已有实发记录；如需重新录入并丢弃实发，请加 ?force=true",
                )
            db.replace_night(conn, trip_specs, connection_specs)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"录入冲突: {exc}") from exc
    return _night_response()


def _night_response() -> NightResponse:
    with db.read_snapshot(_db_path()) as conn:
        night = db.load_night(conn)
        rows = conn.execute(
            "SELECT trip_id, minute, recorded_at FROM actual_departures "
            "ORDER BY trip_id"
        ).fetchall()
        entries = [
            (row["trip_id"], row["minute"], row["recorded_at"]) for row in rows
        ]

    if night is None:
        return NightResponse(
            trips=[], connections=[], actuals=[], snapshot_digest=_digest({})
        )

    trips_by_id = {trip.trip_id: trip for trip in night.trips}
    return NightResponse(
        trips=[
            NightTripView(
                trip_id=trip.trip_id,
                planned_departure=trip.planned_departure,
                latest_departure=trip.latest_departure,
                actual_departure=night.actuals.get(trip.trip_id),
            )
            for trip in night.trips
        ],
        connections=[
            ConnectionView(
                connection_id=conn.connection_id,
                from_trip_id=conn.from_trip_id,
                to_trip_id=conn.to_trip_id,
                min_transfer_minutes=conn.min_transfer_minutes,
            )
            for conn in night.connections
        ],
        actuals=[
            ActualEntry(
                trip_id=trip_id,
                minute=minute,
                recorded_at=recorded_at,
                outside_plan_window=_outside_window(
                    trips_by_id[trip_id].planned_departure,
                    trips_by_id[trip_id].latest_departure,
                    minute,
                ),
            )
            for trip_id, minute, recorded_at in entries
        ],
        snapshot_digest=_digest(night.actuals),
    )


@app.get(
    "/api/night",
    response_model=NightResponse,
    tags=["录入"],
    summary="查看当晚录入与实发",
)
def get_night() -> NightResponse:
    return _night_response()


@app.delete(
    "/api/night",
    response_model=DeleteNightResponse,
    tags=["录入"],
    summary="清空当晚数据",
)
def delete_night(
    force: bool = Query(False, description="已有实发时是否允许一并丢弃"),
) -> DeleteNightResponse:
    with db.write_tx(_db_path()) as conn:
        if not db.night_exists(conn):
            return DeleteNightResponse(deleted=False, actuals_discarded=0)
        actual_count = conn.execute(
            "SELECT COUNT(*) AS n FROM actual_departures"
        ).fetchone()["n"]
        if actual_count and not force:
            raise HTTPException(
                status_code=409,
                detail=f"已有 {actual_count} 条实发记录；如确认丢弃，请加 ?force=true",
            )
        db.clear_night(conn)
    return DeleteNightResponse(deleted=True, actuals_discarded=actual_count)


@app.post(
    "/api/trips/{trip_id}/actual",
    response_model=ActualReportResponse,
    tags=["实发"],
    summary="报实发/补报实发时刻（只记首次）",
    responses={404: {"description": "车次未录入"}},
)
@app.post(
    "/api/trips/{trip_id}/supplement",
    response_model=ActualReportResponse,
    tags=["实发"],
    include_in_schema=False,
)
def report_actual(trip_id: str, payload: ActualIn) -> ActualReportResponse:
    annotation: dict | None = None
    try:
        with db.write_tx(_db_path()) as conn:
            row = conn.execute(
                "SELECT planned_minute, latest_minute FROM trips WHERE trip_id = ?",
                (trip_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail=f"车次未录入: {trip_id}")
            planned, latest = row["planned_minute"], row["latest_minute"]
            created = db.record_actual(conn, trip_id, payload.minute)
            stored = conn.execute(
                "SELECT minute, recorded_at FROM actual_departures "
                "WHERE trip_id = ?",
                (trip_id,),
            ).fetchone()
            # 首次入账时，若当前世代已有交班单且本车在单内（通常原列停运），
            # 同步复制一条单级实发附记；重录后世代不同，不会碰到旧单。
            if created:
                raw_annotation = db.attach_annotation_for_current_sheet(
                    conn,
                    trip_id,
                    stored["minute"],
                    stored["recorded_at"],
                )
                if raw_annotation is not None:
                    annotation = {
                        "sheet_id": raw_annotation["sheet_id"],
                        "trip_id": raw_annotation["trip_id"],
                        "minute": raw_annotation["minute"],
                        "actual_departure": raw_annotation["minute"],
                        "recorded_at": raw_annotation["recorded_at"],
                        "created_at": raw_annotation["created_at"],
                        "kind": "actual_supplement",
                        "message": "补报已入账，交班单已增加实发附记；签发结论照旧",
                    }
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc

    kept = stored["minute"]
    outside = _outside_window(planned, latest, kept)
    if created:
        message = "已记录首次实发时刻"
        if annotation is not None:
            message += "；已记为交班单实发附记，签发结论不变"
    else:
        message = f"该车已有实发 {kept} 分钟，本次上报未覆盖"
    if outside:
        message += "（实发超出录入窗口，仍按实保留）"

    return ActualReportResponse(
        trip_id=trip_id,
        created=created,
        actual_departure=kept,
        first_reported_at=stored["recorded_at"],
        outside_plan_window=outside,
        message=message,
        annotation=annotation,
        sheet_id=annotation["sheet_id"] if annotation else None,
    )


@app.get(
    "/api/dispatch",
    response_model=DispatchResponse,
    tags=["调度"],
    summary="查留车指令",
    responses={404: {"description": "尚未录入当晚班次"}},
)
def get_dispatch(
    current_minute: int = Query(
        ..., ge=0, description="当前时刻（当晚起算的整数分钟）"
    ),
) -> DispatchResponse:
    # 只开一个读事务：班次、接驳、实发来自同一已提交状态。
    with db.read_snapshot(_db_path()) as conn:
        night = db.load_night(conn)
        if night is None:
            raise HTTPException(status_code=404, detail="尚未录入当晚班次")
        actuals = dict(night.actuals)

    digest = _digest(actuals)
    result = schedule(
        trips=night.trips,
        connections=night.connections,
        actuals=actuals,
        current_minute=current_minute,
    )

    trip_instructions = []
    for trip in night.trips:
        state = result.trip_states[trip.trip_id]
        outside = (
            _outside_window(
                trip.planned_departure, trip.latest_departure, state.departure
            )
            if state.status == "actual" and state.departure is not None
            else None
        )
        trip_instructions.append(
            TripInstruction(
                trip_id=trip.trip_id,
                planned_departure=trip.planned_departure,
                latest_departure=trip.latest_departure,
                status=state.status,
                earliest_departure=state.earliest_departure,
                actual_departure=actuals.get(trip.trip_id),
                suggested_departure=state.departure,
                delay_minutes=state.delay_minutes,
                outside_plan_window=outside,
            )
        )

    connection_instructions = []
    for conn in night.connections:
        from_state = result.trip_states[conn.from_trip_id]
        to_state = result.trip_states[conn.to_trip_id]
        if conn.connection_id in result.review_connection_ids:
            status = "review"
            reason = "涉及过了最晚时刻仍未报实发的车，需人工核实"
        elif conn.connection_id in result.kept_connection_ids:
            status = "kept"
            reason = "换乘间隔满足"
        else:
            status = "unkept"
            reason = "窗口内无法满足换乘间隔，未保住"
        gap = (
            None
            if from_state.departure is None or to_state.departure is None
            else to_state.departure - from_state.departure
        )
        connection_instructions.append(
            ConnectionInstruction(
                connection_id=conn.connection_id,
                from_trip_id=conn.from_trip_id,
                to_trip_id=conn.to_trip_id,
                min_transfer_minutes=conn.min_transfer_minutes,
                status=status,
                from_departure=from_state.departure,
                to_departure=to_state.departure,
                gap_minutes=gap,
                slack_minutes=(
                    None if gap is None else gap - conn.min_transfer_minutes
                ),
                reason=reason,
            )
        )

    return DispatchResponse(
        current_minute=current_minute,
        actual_snapshot=ActualSnapshot(digest=digest, actual_count=len(actuals)),
        actual_departures=dict(sorted(actuals.items())),
        trips=trip_instructions,
        connections=connection_instructions,
        kept_connection_ids=sorted(result.kept_connection_ids),
        unkept_connection_ids=sorted(result.unkept_connection_ids),
        review_connection_ids=sorted(result.review_connection_ids),
        overdue_trip_ids=sorted(result.overdue_trip_ids),
        total_delay_minutes=result.total_delay_minutes,
    )
