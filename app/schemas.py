"""请求/响应模型与录入校验。"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

MAX_TRIPS = 10
MAX_CONNECTIONS = 12

TripId = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=64),
]
ConnectionId = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=64),
]


class TripIn(BaseModel):
    trip_id: TripId = Field(description="车次编号，当晚唯一")
    planned_departure: int = Field(
        ge=0, description="计划发车时刻（当晚起算的整数分钟）"
    )
    latest_departure: int = Field(
        ge=0, description="允许的最晚发车时刻（录入上限，整数分钟）"
    )

    @model_validator(mode="after")
    def _check_window(self) -> "TripIn":
        if self.latest_departure < self.planned_departure:
            raise ValueError(
                f"车次 {self.trip_id}: 最晚发车时刻不能早于计划时刻"
            )
        return self


class ConnectionIn(BaseModel):
    connection_id: ConnectionId = Field(description="接驳编号，当晚唯一")
    from_trip_id: TripId = Field(description="前车（乘客到达的车次）")
    to_trip_id: TripId = Field(description="后车（乘客要换乘的车次）")
    min_transfer_minutes: int = Field(
        ge=0,
        description="从前车发出到乘客能登上后车所需的最少分钟数",
    )

    @model_validator(mode="after")
    def _check_direction(self) -> "ConnectionIn":
        if self.from_trip_id == self.to_trip_id:
            raise ValueError(f"接驳 {self.connection_id}: 前后车不能相同")
        return self


class NightIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "trips": [
                    {
                        "trip_id": "G1001",
                        "planned_departure": 60,
                        "latest_departure": 75,
                    },
                    {
                        "trip_id": "G2001",
                        "planned_departure": 68,
                        "latest_departure": 120,
                    },
                    {
                        "trip_id": "G3001",
                        "planned_departure": 100,
                        "latest_departure": 130,
                    },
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
        }
    )

    trips: list[TripIn] = Field(
        min_length=1, max_length=MAX_TRIPS, description="最多 10 趟车"
    )
    connections: list[ConnectionIn] = Field(
        default_factory=list,
        max_length=MAX_CONNECTIONS,
        description="最多 12 条接驳",
    )

    @model_validator(mode="after")
    def _check_consistency(self) -> "NightIn":
        trip_ids = [trip.trip_id for trip in self.trips]
        if len(set(trip_ids)) != len(trip_ids):
            raise ValueError("车次编号不能重复")

        known = set(trip_ids)
        connection_ids: set[str] = set()
        pairs: set[tuple[str, str]] = set()
        for conn in self.connections:
            if conn.connection_id in connection_ids:
                raise ValueError(f"接驳编号重复: {conn.connection_id}")
            connection_ids.add(conn.connection_id)
            if conn.from_trip_id not in known or conn.to_trip_id not in known:
                raise ValueError(
                    f"接驳 {conn.connection_id}: 前后车必须是本晚已录入的车次"
                )
            pair = (conn.from_trip_id, conn.to_trip_id)
            if pair in pairs:
                raise ValueError(
                    f"接驳 {conn.connection_id}: 同一对前后车已存在接驳"
                )
            pairs.add(pair)
        return self


class ActualIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"example": {"minute": 72}}
    )
    minute: int = Field(
        ge=0, description="实发时刻（当晚起算的整数分钟），超出窗口也照实保留"
    )


class ActualReportResponse(BaseModel):
    trip_id: str
    created: bool = Field(description="true 表示这次是首次上报并已写入")
    actual_departure: int = Field(description="最终保留的实发时刻")
    first_reported_at: str
    outside_plan_window: bool = Field(
        description="实发是否落在录入的 [计划时刻, 最晚时刻] 之外（仅提示，不影响保留）"
    )
    message: str
    annotation: dict | None = Field(
        default=None,
        description="若当前班表已签单且本车原列停运，这里是挂到交班单上的实发附记",
    )
    sheet_id: str | None = Field(default=None, description="附记所属交班单号（如有）")


class NightTripView(BaseModel):
    trip_id: str
    planned_departure: int
    latest_departure: int
    actual_departure: int | None = None


class ConnectionView(BaseModel):
    connection_id: str
    from_trip_id: str
    to_trip_id: str
    min_transfer_minutes: int


class ActualEntry(BaseModel):
    trip_id: str
    minute: int
    recorded_at: str
    outside_plan_window: bool


class NightResponse(BaseModel):
    trips: list[NightTripView]
    connections: list[ConnectionView]
    actuals: list[ActualEntry]
    snapshot_digest: str


class ActualSnapshot(BaseModel):
    digest: str
    actual_count: int


class TripInstruction(BaseModel):
    trip_id: str
    planned_departure: int
    latest_departure: int
    status: Literal["actual", "pending", "overdue"]
    earliest_departure: int | None = Field(
        None, description="待发车窗口下界 max(当前时刻, 计划时刻)；已实发/待核为 null"
    )
    actual_departure: int | None = None
    suggested_departure: int | None = Field(
        None, description="建议发车时刻；已实发取实发，待核为 null"
    )
    delay_minutes: int | None = Field(
        None, description="待发车建议时刻相对计划时刻的晚点；其他状态为 null"
    )
    outside_plan_window: bool | None = Field(
        None, description="仅已实发车：实发是否超出录入窗口"
    )


class ConnectionInstruction(BaseModel):
    connection_id: str
    from_trip_id: str
    to_trip_id: str
    min_transfer_minutes: int
    status: Literal["kept", "unkept", "review"]
    from_departure: int | None = None
    to_departure: int | None = None
    gap_minutes: int | None = Field(
        None, description="后车发车 - 前车发车；任一端无时刻则为 null"
    )
    slack_minutes: int | None = Field(
        None, description="gap - 最少换乘分钟；负数表示没保住"
    )
    reason: str


class DispatchResponse(BaseModel):
    current_minute: int
    actual_snapshot: ActualSnapshot
    actual_departures: dict[str, int] = Field(
        description="本份答复使用的已提交实发快照"
    )
    trips: list[TripInstruction]
    connections: list[ConnectionInstruction]
    kept_connection_ids: list[str]
    unkept_connection_ids: list[str]
    review_connection_ids: list[str]
    overdue_trip_ids: list[str]
    total_delay_minutes: int = Field(
        description="待发车建议时刻相对计划时刻的总晚点"
    )


class DeleteNightResponse(BaseModel):
    deleted: bool
    actuals_discarded: int


class HealthResponse(BaseModel):
    status: str


# ---------------------------------------------------------------------------
# 夜班交班签单
# ---------------------------------------------------------------------------

# 这些键都可能被调用方用来表达“确认停运的车次”。
_SUSPENDED_LIST_KEYS = (
    "suspended_trip_ids",
    "suspended_ids",
    "suspended_trips",
    "suspended",
    "suspend_trip_ids",
    "cancelled_trip_ids",
    "canceled_trip_ids",
    "cancelled_ids",
    "canceled_ids",
    "cancelled_trips",
    "canceled_trips",
    "cancelled",
    "canceled",
    "cancel_trip_ids",
    "out_of_service_trip_ids",
    "out_of_service_ids",
    "out_of_service_trips",
    "out_of_service",
    "stopped_trip_ids",
    "stopped_trips",
    "stopped",
    "disrupted_trip_ids",
    "outage_trip_ids",
    # 该接口唯一需要提交的就是停运清单，因此通用 id 键也按停运清单解释：
    "trip_ids",
    "ids",
)

# 这些键可能携带“每车一项结果”的对象数组/映射。
_RESULT_CONTAINER_KEYS = (
    "results",
    "trip_results",
    "items",
    "entries",
    "confirmations",
    "trip_statuses",
    "statuses",
    "manifest",
    "trips",
)


def _coerce_id_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            if isinstance(item, str):
                if item.strip():
                    out.append(item.strip())
            elif isinstance(item, dict):
                tid = item.get("trip_id") or item.get("id")
                if isinstance(tid, str) and tid.strip():
                    out.append(tid.strip())
        return out
    return []


def _suspended_from_object(item: dict[str, Any]) -> str | None:
    tid = item.get("trip_id") or item.get("id")
    if not isinstance(tid, str) or not tid.strip():
        return None
    tid = tid.strip()
    for flag_key in ("suspended", "cancelled", "canceled", "out_of_service", "stopped"):
        if item.get(flag_key) is True:
            return tid
    status_value = item.get("status") or item.get("result") or item.get("state")
    if isinstance(status_value, str):
        lowered = status_value.strip().lower().replace("-", "_").replace(" ", "_")
        if any(
            token in lowered
            for token in ("suspend", "cancel", "out_of_service", "stopped", "停运", "取消")
        ):
            return tid
    return None


class SignOffIn(BaseModel):
    """签单请求。

    规范写法 ``{"suspended_trip_ids": ["G1002"]}``；同时兼容常见的
    cancelled 命名、裸字符串数组、以及每车结果对象等写法。
    实发时刻不需要也不接受在本接口填报——签单一律以已入账实发为准。
    """

    model_config = ConfigDict(
        extra="ignore",
        json_schema_extra={
            "example": {
                "suspended_trip_ids": ["G1002"],
                "note": "整夜施工，G1002 已核实停运",
                "operator": "站务员李某",
            }
        },
    )

    suspended_trip_ids: list[TripId] = Field(
        default_factory=list, description="已核实停运的车次编号"
    )
    note: str | None = Field(default=None, max_length=500, description="交班备注")
    operator: str | None = Field(default=None, max_length=64, description="交班人/站务员")

    @model_validator(mode="before")
    @classmethod
    def _normalize_body(cls, data: Any) -> Any:
        # 兼容直接 POST 一个字符串数组：["G1002", "G1003"]
        if isinstance(data, list):
            return {"suspended_trip_ids": _coerce_id_list(data)}
        if not isinstance(data, dict):
            return data

        merged: list[str] = []

        def absorb(values: list[str]) -> None:
            for value in values:
                if value not in merged:
                    merged.append(value)

        for key in _SUSPENDED_LIST_KEYS:
            if key in data:
                absorb(_coerce_id_list(data[key]))

        # {"results": [{"trip_id": "G1", "status": "suspended"}, ...]}
        for key in _RESULT_CONTAINER_KEYS:
            container = data.get(key)
            if isinstance(container, list):
                for item in container:
                    if isinstance(item, str):
                        # 纯字符串条目：本接口只接收停运清单，按停运车次吸收。
                        absorb(_coerce_id_list([item]))
                    elif isinstance(item, dict):
                        tid = _suspended_from_object(item)
                        if tid:
                            absorb([tid])
            elif isinstance(container, dict):
                # {"G1002": "suspended", "G1001": "actual"}
                for tid, status_value in container.items():
                    item = {"trip_id": tid}
                    if isinstance(status_value, str):
                        item["status"] = status_value
                    elif isinstance(status_value, dict):
                        item = {**status_value, "trip_id": tid}
                    suspended_id = _suspended_from_object(item)
                    if suspended_id:
                        absorb([suspended_id])

        # 兜底：未识别的扁平键，若值本身就是停运状态词（如 {"G1002": "cancelled"}）
        known = set(_SUSPENDED_LIST_KEYS) | set(_RESULT_CONTAINER_KEYS) | {
            "note",
            "operator",
        }
        for key, value in data.items():
            if key in known:
                continue
            if isinstance(value, str) and _suspended_from_object(
                {"trip_id": key, "status": value}
            ):
                absorb([str(key)])
            elif value is True and isinstance(key, str):
                # {"G1002": true} 过于宽泛，可能是其他布尔语义，不做猜测。
                continue

        normalized = dict(data)
        normalized["suspended_trip_ids"] = merged
        return normalized


class SupplementIn(BaseModel):
    """对交班单补报实发（车次可放在 body 或 path 中）。"""

    model_config = ConfigDict(
        extra="ignore",
        json_schema_extra={"example": {"trip_id": "G1002", "minute": 96}},
    )

    trip_id: TripId | None = Field(default=None, description="补报车次（path 已给时可省）")
    minute: int = Field(ge=0, description="实发时刻（当晚起算的整数分钟），只记首次")
    note: str | None = Field(default=None, max_length=500)

    @model_validator(mode="before")
    @classmethod
    def _normalize_keys(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        if "minute" not in normalized:
            for alias in (
                "actual_minute",
                "actual_departure",
                "actual_departure_minute",
                "departure_minute",
                "time",
            ):
                if alias in normalized and normalized[alias] is not None:
                    normalized["minute"] = normalized[alias]
                    break
        if not normalized.get("trip_id"):
            for alias in ("id", "trip", "tripId"):
                if alias in normalized and normalized[alias] is not None:
                    normalized["trip_id"] = normalized[alias]
                    break
        return normalized
