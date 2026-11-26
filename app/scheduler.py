"""末班接驳排班的核心算法（纯函数，不访问数据库）。

模型
----
每趟车有一个发车时刻变量 d_i。已经报过实发的车 d_i 固定；未报实发的
车只能在窗口 ``[max(current, planned), latest]`` 内取值。

一条接驳 (from -> to, min_transfer) 被保住，当且仅当
``d_to - d_from >= min_transfer``。

目标按字典序：
1. 保住的接驳条数最多；
2. 待发车总晚点 ``sum(d_i - planned_i)`` 最少。

求解方法
--------
最多 12 条接驳，直接枚举“希望保住”的接驳子集（至多 2^12 个）。
对每个子集，用差分约束的最长路（Bellman-Ford）求出满足该子集的最小
发车时刻解；若最长路超过某车上限或出现正环，则子集不可行。最小解同时
也是该子集下总晚点最少的解。最后按上述目标在该子集的最小解中取最优。

为什么这样能得到全局最优：任意一个可行排班所满足的全部接驳构成一个
可行子集，而该子集的最小解不会更晚、不会少保接驳，因此最优排班一定
被某个子集的最小解复现。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence


@dataclass(frozen=True)
class TripSpec:
    trip_id: str
    planned_departure: int
    latest_departure: int


@dataclass(frozen=True)
class ConnectionSpec:
    connection_id: str
    from_trip_id: str
    to_trip_id: str
    min_transfer_minutes: int


@dataclass(frozen=True)
class TripState:
    status: str  # "actual" | "pending" | "overdue"
    earliest_departure: int | None
    departure: int | None
    delay_minutes: int | None


@dataclass
class ScheduleResult:
    trip_states: dict[str, TripState]
    kept_connection_ids: set[str]
    unkept_connection_ids: set[str]
    overdue_trip_ids: set[str]
    review_connection_ids: set[str]
    eligible_connection_ids: list[str]
    total_delay_minutes: int


def schedule(
    trips: Sequence[TripSpec],
    connections: Sequence[ConnectionSpec],
    actuals: Mapping[str, int],
    current_minute: int,
) -> ScheduleResult:
    """生成一版排班。

    ``actuals`` 必须来自同一份已提交的实发快照；函数内部不再读取任何外部
    状态。``connections`` 的先后顺序只影响连接结果的稳定排序，不影响最优值。
    """
    if current_minute < 0:
        raise ValueError("current_minute must be >= 0")

    trip_by_id = {t.trip_id: t for t in trips}
    if len(trip_by_id) != len(trips):
        raise ValueError("duplicate trip_id")

    # 1. 分类：实发固定 / 待发窗口 / 已过最晚时刻且无实发（待核）。
    overdue: set[str] = set()
    earliest: dict[str, int] = {}
    fixed: dict[str, int] = {}
    for trip in trips:
        if trip.trip_id in actuals:
            fixed[trip.trip_id] = actuals[trip.trip_id]
        elif current_minute > trip.latest_departure:
            overdue.add(trip.trip_id)
        else:
            earliest[trip.trip_id] = max(current_minute, trip.planned_departure)

    # 2. 与待核车相关的接驳单独列出，不参与排班。
    eligible: list[ConnectionSpec] = []
    review_ids: set[str] = set()
    for conn in connections:
        if conn.from_trip_id not in trip_by_id or conn.to_trip_id not in trip_by_id:
            raise ValueError(f"connection {conn.connection_id} refers to unknown trip")
        if conn.from_trip_id in overdue or conn.to_trip_id in overdue:
            review_ids.add(conn.connection_id)
        else:
            eligible.append(conn)

    pending_order = [t.trip_id for t in trips if t.trip_id in earliest]
    planned = {t.trip_id: t.planned_departure for t in trips}
    latest = {t.trip_id: t.latest_departure for t in trips}
    lower = {**earliest, **fixed}

    best_key: tuple | None = None
    best_dep: dict[str, int] | None = None
    best_kept: set[str] = set()

    for mask in range(1 << len(eligible)):
        selected = [conn for i, conn in enumerate(eligible) if (mask >> i) & 1]
        dep = _minimal_schedule(selected, lower, fixed, latest, len(trips))
        if dep is None:
            continue

        kept = {
            conn.connection_id
            for conn in eligible
            if dep[conn.to_trip_id]
            >= dep[conn.from_trip_id] + conn.min_transfer_minutes
        }
        delay = sum(dep[trip_id] - planned[trip_id] for trip_id in pending_order)
        # 前两项是业务目标；后面的元组只用于结果稳定，不改变最优性。
        key = (
            -len(kept),
            delay,
            tuple(dep[trip_id] for trip_id in pending_order),
            tuple(sorted(kept)),
        )
        if best_key is None or key < best_key:
            best_key = key
            best_dep = dep
            best_kept = kept

    if best_dep is None:  # 空集一定可行：每辆车取自己的窗口下界即可。
        raise RuntimeError("scheduler failed to find a feasible empty schedule")

    states: dict[str, TripState] = {}
    for trip in trips:
        trip_id = trip.trip_id
        if trip_id in fixed:
            states[trip_id] = TripState(
                status="actual",
                earliest_departure=None,
                departure=fixed[trip_id],
                delay_minutes=None,
            )
        elif trip_id in overdue:
            states[trip_id] = TripState(
                status="overdue",
                earliest_departure=None,
                departure=None,
                delay_minutes=None,
            )
        else:
            states[trip_id] = TripState(
                status="pending",
                earliest_departure=earliest[trip_id],
                departure=best_dep[trip_id],
                delay_minutes=best_dep[trip_id] - planned[trip_id],
            )

    eligible_ids = [conn.connection_id for conn in eligible]
    unkept = set(eligible_ids) - best_kept
    total_delay = sum(
        states[trip_id].delay_minutes or 0 for trip_id in pending_order
    )

    return ScheduleResult(
        trip_states=states,
        kept_connection_ids=best_kept,
        unkept_connection_ids=unkept,
        overdue_trip_ids=overdue,
        review_connection_ids=review_ids,
        eligible_connection_ids=eligible_ids,
        total_delay_minutes=total_delay,
    )


def _minimal_schedule(
    selected: Sequence[ConnectionSpec],
    lower: Mapping[str, int],
    fixed: Mapping[str, int],
    latest: Mapping[str, int],
    trip_count: int,
) -> dict[str, int] | None:
    """求满足 selected 的最小发车时刻；不可行返回 None。

    最小解（逐分量最小）由多源最长路给出。实发车不能移动，因此当约束
    试图把实发车往后推时直接判不可行；正环通过第 n 轮仍在松弛来识别。
    """
    dep = dict(lower)

    for _ in range(trip_count):
        changed = False
        for conn in selected:
            required = dep[conn.from_trip_id] + conn.min_transfer_minutes
            to_id = conn.to_trip_id
            current = dep[to_id]

            if to_id in fixed:
                if required > fixed[to_id]:
                    return None
                continue

            if required > current:
                if required > latest[to_id]:
                    return None
                dep[to_id] = required
                changed = True
        if not changed:
            return dep

    # n 轮后仍在变化：存在正环，永远无法同时满足。
    return None
