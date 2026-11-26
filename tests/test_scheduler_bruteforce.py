"""用穷举所有整数发车时刻，对拍调度器的字典序最优性。"""

from itertools import product

import pytest

from app.scheduler import ConnectionSpec, TripSpec, schedule


def _overdue(trips, actuals, current_minute):
    return {
        t.trip_id
        for t in trips
        if t.trip_id not in actuals and current_minute > t.latest_departure
    }


def brute_force(trips, connections, actuals, current_minute):
    """小规模穷举：返回 (最多保住条数, 该条数下最小总晚点)。

    与调度器一致：待核车不参与排班，涉及待核车的接驳不计入保住条数；
    总晚点只统计待发车。
    """
    overdue = _overdue(trips, actuals, current_minute)
    schedulable = [t for t in trips if t.trip_id not in overdue]
    eligible = [
        c
        for c in connections
        if c.from_trip_id not in overdue and c.to_trip_id not in overdue
    ]

    windows = []
    for trip in schedulable:
        if trip.trip_id in actuals:
            windows.append([actuals[trip.trip_id]])
        else:
            lo = max(current_minute, trip.planned_departure)
            windows.append(list(range(lo, trip.latest_departure + 1)))

    best = None
    for combo in product(*windows):
        dep = dict(zip([t.trip_id for t in schedulable], combo))
        kept = sum(
            1
            for conn in eligible
            if dep[conn.to_trip_id] >= dep[conn.from_trip_id] + conn.min_transfer_minutes
        )
        delay = sum(
            dep[t.trip_id] - t.planned_departure
            for t in schedulable
            if t.trip_id not in actuals
        )
        key = (-kept, delay)
        if best is None or key < best:
            best = key
    return best


CASES = [
    # (trips, connections, actuals, current)
    (
        [("A", 0, 4), ("B", 1, 6), ("C", 2, 8)],
        [("C1", "A", "B", 2), ("C2", "B", "C", 3)],
        {},
        0,
    ),
    (
        [("A", 0, 5), ("B", 1, 5), ("C", 2, 7)],
        [("C1", "A", "B", 4), ("C2", "B", "C", 4), ("C3", "A", "C", 5)],
        {"C": 3},
        1,
    ),
    (
        [("A", 0, 3), ("B", 0, 3), ("C", 1, 6), ("D", 2, 8)],
        [
            ("C1", "A", "B", 2),
            ("C2", "B", "C", 2),
            ("C3", "C", "D", 1),
            ("C4", "A", "D", 4),
        ],
        {"A": 1},
        1,
    ),
    (
        [("A", 2, 6), ("B", 3, 9)],
        [("C1", "A", "B", 3), ("C2", "B", "A", 3)],
        {},
        1,
    ),
    (
        [("A", 0, 6), ("B", 0, 6), ("C", 0, 6)],
        [
            ("C1", "A", "B", 2),
            ("C2", "B", "C", 2),
            ("C3", "C", "A", 2),
        ],
        {"B": 3},
        0,
    ),
    (
        [("A", 0, 2), ("B", 1, 5)],
        [("C1", "A", "B", 4)],
        {},
        4,
    ),
]


@pytest.mark.parametrize("trips,connections,actuals,current", CASES)
def test_matches_brute_force(trips, connections, actuals, current):
    trip_specs = [
        TripSpec(trip_id=t, planned_departure=p, latest_departure=l)
        for t, p, l in trips
    ]
    conn_specs = [
        ConnectionSpec(
            connection_id=c,
            from_trip_id=src,
            to_trip_id=dst,
            min_transfer_minutes=w,
        )
        for c, src, dst, w in connections
    ]

    expected = brute_force(trip_specs, conn_specs, actuals, current)
    result = schedule(trip_specs, conn_specs, actuals, current)

    assert expected is not None
    assert (-len(result.kept_connection_ids), result.total_delay_minutes) == expected


def test_randomized_cross_check():
    import random

    rng = random.Random(20261126)
    for iteration in range(150):
        n = rng.randint(2, 4)
        trip_specs = []
        for i in range(n):
            planned = rng.randint(0, 5)
            latest = planned + rng.randint(0, 4)
            trip_specs.append(
                TripSpec(
                    trip_id=f"T{i}",
                    planned_departure=planned,
                    latest_departure=latest,
                )
            )
        pairs = [(i, j) for i in range(n) for j in range(n) if i != j]
        rng.shuffle(pairs)
        conn_specs = [
            ConnectionSpec(
                connection_id=f"C{k}",
                from_trip_id=f"T{i}",
                to_trip_id=f"T{j}",
                min_transfer_minutes=rng.randint(0, 4),
            )
            for k, (i, j) in enumerate(pairs[: rng.randint(0, min(5, len(pairs)))])
        ]
        actuals = {}
        for trip in trip_specs:
            if rng.random() < 0.2:
                actuals[trip.trip_id] = rng.randint(0, 8)
        current = rng.randint(0, 4)

        expected = brute_force(trip_specs, conn_specs, actuals, current)
        result = schedule(trip_specs, conn_specs, actuals, current)

        assert expected is not None
        assert (-len(result.kept_connection_ids), result.total_delay_minutes) == expected, (
            iteration,
            trip_specs,
            conn_specs,
            actuals,
            current,
            result,
        )
