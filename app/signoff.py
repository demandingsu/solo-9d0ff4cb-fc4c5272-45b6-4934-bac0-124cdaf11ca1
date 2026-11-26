"""夜班交班签单的纯领域逻辑：校验、建单、接驳判定、附记装饰。

一条业务规则对应这里的一组纯函数，方便单测与接口层共用：

- 每趟车在签发瞬间必须**恰有一种结果**：“已报实发”或“确认停运”；
- 缺少结果、两种结果都有、或交来班表外车次，都由 :func:`evaluate_signoff`
  归成三类车次清单，接口层据此退回整单；
- 接驳只按签发瞬间两车间的实发间隔与最少换乘分钟判定“接上/失接”，
  涉及停运车的接驳进单独一组；
- 签发结论冻结在单内，事后补报只以“实发附记”出现，不改结论。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .scheduler import ConnectionSpec, TripSpec

RESULT_ACTUAL = "actual"
RESULT_SUSPENDED = "suspended"

VERDICT_KEPT = "kept"          # 接上
VERDICT_MISSED = "missed"      # 失接
VERDICT_SUSPENDED = "suspended"  # 涉及停运，另列

RESULT_LABELS = {
    RESULT_ACTUAL: "已报实发",
    RESULT_SUSPENDED: "确认停运",
}
VERDICT_LABELS = {
    VERDICT_KEPT: "接上",
    VERDICT_MISSED: "失接",
    VERDICT_SUSPENDED: "涉及停运",
}

# 各种可能的“停运/取消”状态写法，用于兼容不同请求体。
SUSPENDED_TOKENS = (
    "suspend",
    "suspended",
    "cancel",
    "cancelled",
    "canceled",
    "out_of_service",
    "out-of-service",
    "stopped",
    "停运",
    "停开",
    "取消",
    "停驶",
)
ACTUAL_TOKENS = ("actual", "departed", "reported", "实发", "已发")


def dedupe_preserve_order(values: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


def looks_suspended_status(value: Any) -> bool:
    if value is True:
        return True
    if not isinstance(value, str):
        return False
    text = value.strip().lower().replace("-", "_").replace(" ", "_")
    if text in {"false", "0", "no"}:
        return False
    return any(token in text for token in SUSPENDED_TOKENS)


def looks_actual_status(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip().lower()
    return any(token in text for token in ACTUAL_TOKENS)


@dataclass(frozen=True)
class SignoffEvaluation:
    """三类问题车次 + 规范化后的停运清单。"""

    missing_trip_ids: list[str]
    both_trip_ids: list[str]
    unknown_trip_ids: list[str]
    suspended_trip_ids: list[str]  # 仅班表内、去重后的停运车（输入顺序）

    @property
    def valid(self) -> bool:
        return not (
            self.missing_trip_ids or self.both_trip_ids or self.unknown_trip_ids
        )

    def error_groups(self) -> dict[str, list[str]]:
        return {
            "missing_trip_ids": self.missing_trip_ids,
            "both_trip_ids": self.both_trip_ids,
            "unknown_trip_ids": self.unknown_trip_ids,
        }


def evaluate_signoff(
    trips: Sequence[TripSpec] | Sequence[str],
    actuals: Mapping[str, int],
    suspended_raw: Sequence[str],
) -> SignoffEvaluation:
    """按“每车恰有一项结果”校验整单。

    - unknown：交来的停运车不在班表内（按输入顺序、去重）；
    - both：班表内却同时已有实发的停运车（按班表顺序）；
    - missing：既无实发也未确认停运的班表车次（按班表顺序）。
    """
    trip_ids = [t.trip_id if isinstance(t, TripSpec) else str(t) for t in trips]
    schedule_set = set(trip_ids)

    suspended_input = dedupe_preserve_order(
        [str(x).strip() for x in suspended_raw if str(x).strip()]
    )
    unknown = [trip_id for trip_id in suspended_input if trip_id not in schedule_set]
    suspended_known = [trip_id for trip_id in suspended_input if trip_id in schedule_set]
    suspended_set = set(suspended_known)

    both = [
        trip_id
        for trip_id in trip_ids
        if trip_id in suspended_set and trip_id in actuals
    ]
    missing = [
        trip_id
        for trip_id in trip_ids
        if trip_id not in actuals and trip_id not in suspended_set
    ]
    return SignoffEvaluation(
        missing_trip_ids=missing,
        both_trip_ids=both,
        unknown_trip_ids=unknown,
        suspended_trip_ids=suspended_known,
    )


def digest_actuals(actuals: Mapping[str, int]) -> str:
    canonical = ";".join(
        f"{trip_id}={minute}" for trip_id, minute in sorted(actuals.items())
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def build_sheet_payload(
    *,
    sheet_id: str,
    sheet_no: int,
    sheet_code: str,
    generation_id: str,
    issued_at: str,
    trips: Sequence[TripSpec],
    connections: Sequence[ConnectionSpec],
    actuals: Mapping[str, int],
    recorded_at: Mapping[str, str] | None = None,
    suspended_trip_ids: Sequence[str],
    note: str | None = None,
    operator: str | None = None,
) -> dict[str, Any]:
    """构造冻结的交班单快照。调用前应已通过 :func:`evaluate_signoff`。"""
    recorded_at = recorded_at or {}
    suspended_set = set(suspended_trip_ids)

    trip_entries: list[dict[str, Any]] = []
    actual_ids: list[str] = []
    suspended_ids: list[str] = []
    for trip in trips:
        is_suspended = trip.trip_id in suspended_set
        if is_suspended:
            result = RESULT_SUSPENDED
            suspended_ids.append(trip.trip_id)
            actual_minute = None
        else:
            result = RESULT_ACTUAL
            actual_ids.append(trip.trip_id)
            actual_minute = int(actuals[trip.trip_id])
        trip_entries.append(
            {
                "trip_id": trip.trip_id,
                "position": len(trip_entries),
                "planned_departure": trip.planned_departure,
                "latest_departure": trip.latest_departure,
                "result": result,
                "status": result,
                "state": result,
                "result_label": RESULT_LABELS[result],
                # 以下两个布尔/别名字段方便不同调用方直接使用：
                "suspended": is_suspended,
                "cancelled": is_suspended,
                "canceled": is_suspended,
                "actual_departure": actual_minute,
                "minute": actual_minute,
                "recorded_at": (
                    recorded_at.get(trip.trip_id) if result == RESULT_ACTUAL else None
                ),
                # 附记在查单时填充；冻结快照里先留空。
                "annotation": None,
                "supplement": None,
                "annotations": [],
                "supplementary_actual": None,
                "supplementary_actual_recorded_at": None,
                "has_supplement": False,
            }
        )

    conn_entries: list[dict[str, Any]] = []
    kept_ids: list[str] = []
    missed_ids: list[str] = []
    suspended_conn_ids: list[str] = []
    trip_by_id = {trip.trip_id: trip for trip in trips}

    for conn in connections:
        from_suspended = conn.from_trip_id in suspended_set
        to_suspended = conn.to_trip_id in suspended_set
        base = {
            "connection_id": conn.connection_id,
            "from_trip_id": conn.from_trip_id,
            "to_trip_id": conn.to_trip_id,
            "min_transfer_minutes": conn.min_transfer_minutes,
        }
        if from_suspended or to_suspended:
            verdict = VERDICT_SUSPENDED
            suspended_conn_ids.append(conn.connection_id)
            from_dep = (
                None if from_suspended else int(actuals[conn.from_trip_id])
            )
            to_dep = None if to_suspended else int(actuals[conn.to_trip_id])
            reason = "接驳涉及已确认停运的车次，按要求另列，不判定接上/失接"
            gap = None
            slack = None
        else:
            from_dep = int(actuals[conn.from_trip_id])
            to_dep = int(actuals[conn.to_trip_id])
            gap = to_dep - from_dep
            slack = gap - conn.min_transfer_minutes
            if gap >= conn.min_transfer_minutes:
                verdict = VERDICT_KEPT
                kept_ids.append(conn.connection_id)
                reason = (
                    f"实发间隔 {gap} 分钟 ≥ 换乘 {conn.min_transfer_minutes} 分钟，接上"
                )
            else:
                verdict = VERDICT_MISSED
                missed_ids.append(conn.connection_id)
                reason = (
                    f"实发间隔 {gap} 分钟 < 换乘 {conn.min_transfer_minutes} 分钟，失接"
                )

        involves = verdict == VERDICT_SUSPENDED
        # status 沿用本仓库 /api/dispatch 的 kept/unkept 词表；
        # verdict 保留签单语义的 kept/missed/suspended（接上/失接/涉及停运）。
        status_value = {
            VERDICT_KEPT: "kept",
            VERDICT_MISSED: "unkept",
            VERDICT_SUSPENDED: "suspended",
        }[verdict]
        classification = {
            VERDICT_KEPT: "connected",
            VERDICT_MISSED: "missed",
            VERDICT_SUSPENDED: "involves_suspension",
        }[verdict]
        conn_entries.append(
            {
                **base,
                "verdict": verdict,
                "status": status_value,
                "state": status_value,
                "result": classification,
                "classification": classification,
                "verdict_label": VERDICT_LABELS[verdict],
                "from_departure": from_dep,
                "to_departure": to_dep,
                "gap_minutes": gap,
                "transfer_gap_minutes": gap,
                "actual_gap_minutes": gap,
                "slack_minutes": slack,
                "kept": verdict == VERDICT_KEPT,
                "connected": verdict == VERDICT_KEPT,
                "unkept": verdict == VERDICT_MISSED,
                "missed": verdict == VERDICT_MISSED,
                "involves_suspension": involves,
                "suspended": involves,
                "cancelled": involves,
                "canceled": involves,
                "excluded": involves,
                "reason": reason,
            }
        )

    return {
        "sheet_id": sheet_id,
        "id": sheet_id,
        "signoff_id": sheet_id,
        "handover_id": sheet_id,
        "order_id": sheet_id,
        "ticket_id": sheet_id,
        "sheet_no": sheet_no,
        "sheet_code": sheet_code,
        "signoff_no": sheet_code,
        "order_no": sheet_code,
        "generation_id": generation_id,
        "schedule_id": generation_id,
        "issued_at": issued_at,
        "signed_at": issued_at,
        "created_at": issued_at,
        "operator": operator,
        "note": note,
        "actual_snapshot": {
            "digest": digest_actuals(actuals),
            "actual_count": len(actual_ids),
        },
        "trips": trip_entries,
        "trip_results": trip_entries,
        "connections": conn_entries,
        "connection_results": conn_entries,
        "actual_trip_ids": actual_ids,
        "reported_trip_ids": actual_ids,
        "suspended_trip_ids": suspended_ids,
        "cancelled_trip_ids": suspended_ids,
        "canceled_trip_ids": suspended_ids,
        "kept_connection_ids": kept_ids,
        "connected_connection_ids": kept_ids,
        "missed_connection_ids": missed_ids,
        "unkept_connection_ids": missed_ids,
        "failed_connection_ids": missed_ids,
        "suspended_connection_ids": suspended_conn_ids,
        "cancelled_connection_ids": suspended_conn_ids,
        "canceled_connection_ids": suspended_conn_ids,
        "excluded_connection_ids": suspended_conn_ids,
        "skipped_connection_ids": suspended_conn_ids,
        "annotations": [],
        "supplements": [],
        "annotations_by_trip": {},
        "supplements_by_trip": {},
        "counts": {
            "trips_total": len(trip_entries),
            "actual": len(actual_ids),
            "suspended": len(suspended_ids),
            "connections_total": len(conn_entries),
            "kept": len(kept_ids),
            "missed": len(missed_ids),
            "suspended_connections": len(suspended_conn_ids),
            "supplements": 0,
        },
        "message": "签单已签发",
    }


def annotation_view(row: Any) -> dict[str, Any]:
    """把 sheet_annotations 行（sqlite.Row/dict 均可）转成对外结构。"""
    trip_id = row["trip_id"]
    return {
        "kind": "actual_supplement",
        "type": "actual",
        "trip_id": trip_id,
        "minute": row["minute"],
        "actual_departure": row["minute"],
        "supplementary_actual_departure": row["minute"],
        "recorded_at": row["recorded_at"],
        "created_at": row["created_at"],
        "note": f"补报实发 {row['minute']} 分钟（首次入账），签发结论不变",
        "text": f"实发附记：补报实发 {row['minute']} 分钟；原签发结论照旧",
    }


def decorate_with_annotations(
    payload: dict[str, Any], annotation_rows: Sequence[Any]
) -> dict[str, Any]:
    """把单级附记合并进冻结快照（不改动任何签发结论字段）。"""
    views = [annotation_view(row) for row in annotation_rows]
    by_trip = {view["trip_id"]: view for view in views}

    for entry in payload.get("trips", []):
        view = by_trip.get(entry["trip_id"])
        if view is None:
            continue
        entry["annotation"] = view
        entry["supplement"] = view
        entry["annotations"] = [view]
        entry["supplementary_actual"] = view["minute"]
        entry["supplementary_actual_recorded_at"] = view["recorded_at"]
        entry["has_supplement"] = True
        # 注意：entry["result"] 与 entry["actual_departure"] 保持签发时的
        # 冻结值（停运车仍为 "suspended" / None），附记不覆盖结论。

    payload["annotations"] = views
    payload["supplements"] = views
    payload["annotations_by_trip"] = by_trip
    payload["supplements_by_trip"] = by_trip
    payload["counts"]["supplements"] = len(views)
    return payload


def signoff_error_message(groups: Mapping[str, list[str]]) -> str:
    parts = ["签单校验未通过，整单退回："]
    labels = (
        ("missing_trip_ids", "缺少结果（既无已入账实发，也未确认停运）"),
        ("both_trip_ids", "实发与停运两项都有"),
        ("unknown_trip_ids", "填了班表外的车次"),
    )
    for key, label in labels:
        ids = groups.get(key) or []
        if ids:
            parts.append(f"{label}：{', '.join(ids)}。")
    return " ".join(parts)
