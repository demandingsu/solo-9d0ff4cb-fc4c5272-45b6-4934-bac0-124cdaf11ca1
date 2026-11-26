from app.scheduler import ConnectionSpec, TripSpec, schedule


def trip(trip_id, planned, latest):
    return TripSpec(trip_id=trip_id, planned_departure=planned, latest_departure=latest)


def conn(cid, src, dst, minutes):
    return ConnectionSpec(
        connection_id=cid,
        from_trip_id=src,
        to_trip_id=dst,
        min_transfer_minutes=minutes,
    )


def dep(result, trip_id):
    return result.trip_states[trip_id].departure


def test_keeps_both_and_uses_earliest_bounds():
    trips = [
        trip("G1001", 60, 75),
        trip("G2001", 68, 120),
        trip("G3001", 100, 130),
    ]
    connections = [conn("C1", "G1001", "G2001", 10), conn("C2", "G2001", "G3001", 25)]

    result = schedule(trips, connections, {}, current_minute=0)

    assert result.kept_connection_ids == {"C1", "C2"}
    assert dep(result, "G1001") == 60
    assert dep(result, "G2001") == 70
    assert dep(result, "G3001") == 100
    assert result.total_delay_minutes == 2
    assert result.trip_states["G2001"].earliest_departure == 68


def test_current_minute_raises_pending_earliest():
    trips = [trip("A", 10, 30), trip("B", 20, 60)]
    connections = [conn("C1", "A", "B", 15)]

    result = schedule(trips, connections, {}, current_minute=25)

    assert dep(result, "A") == 25  # max(current, planned)
    assert dep(result, "B") == 40
    assert result.kept_connection_ids == {"C1"}
    assert result.total_delay_minutes == (25 - 10) + (40 - 20)


def test_fixed_actual_is_not_moved_and_feeds_constraint():
    trips = [trip("A", 10, 20), trip("B", 20, 60)]
    connections = [conn("C1", "A", "B", 15)]

    result = schedule(trips, connections, {"A": 18}, current_minute=5)

    assert dep(result, "A") == 18
    assert result.trip_states["A"].status == "actual"
    assert dep(result, "B") == 33
    assert result.kept_connection_ids == {"C1"}
    assert result.total_delay_minutes == 33 - 20


def test_actual_may_exceed_latest_and_still_drives_schedule():
    trips = [trip("A", 10, 20), trip("B", 20, 60)]
    connections = [conn("C1", "A", "B", 15)]

    result = schedule(trips, connections, {"A": 40}, current_minute=5)

    assert dep(result, "A") == 40
    assert result.kept_connection_ids == {"C1"}
    assert dep(result, "B") == 55


def test_actual_that_breaks_downstream_latest_marks_connection_unkept():
    trips = [trip("A", 10, 20), trip("B", 20, 30)]
    connections = [conn("C1", "A", "B", 25)]

    result = schedule(trips, connections, {"A": 20}, current_minute=5)

    assert result.kept_connection_ids == set()
    assert result.unkept_connection_ids == {"C1"}
    # B 仍可在窗口内发出，只是接驳没保住
    assert dep(result, "B") == 20


def test_trade_off_keeps_max_then_minimizes_total_delay():
    # C1 与 C2 无法同时保住（B 需 >= A+20 且 B <= C-10 = 20）。
    # 保住 C2 时总晚点 0；保住 C1 时总晚点 10。
    trips = [
        trip("A", 10, 100),
        trip("B", 20, 100),
        trip("C", 30, 100),
    ]
    connections = [conn("C1", "A", "B", 20), conn("C2", "B", "C", 10)]

    result = schedule(trips, connections, {"C": 30}, current_minute=0)

    assert result.kept_connection_ids == {"C2"}
    assert result.unkept_connection_ids == {"C1"}
    assert result.total_delay_minutes == 0
    assert dep(result, "B") == 20
    assert dep(result, "A") == 10


def test_cycle_keeps_only_one_connection_deterministically():
    trips = [trip("A", 10, 30), trip("B", 10, 30)]
    connections = [conn("C1", "A", "B", 5), conn("C2", "B", "A", 5)]

    first = schedule(trips, connections, {}, current_minute=0)
    second = schedule(trips, list(reversed(connections)), {}, current_minute=0)

    assert len(first.kept_connection_ids) == 1
    assert first.kept_connection_ids == second.kept_connection_ids
    assert (dep(first, "A"), dep(first, "B")) == (dep(second, "A"), dep(second, "B"))


def test_shared_upstream_serves_both_connections_with_minimal_delay():
    trips = [
        trip("A", 10, 40),
        trip("B", 20, 60),
        trip("C", 25, 60),
    ]
    connections = [conn("C1", "A", "B", 20), conn("C2", "A", "C", 30)]

    result = schedule(trips, connections, {}, current_minute=0)

    assert result.kept_connection_ids == {"C1", "C2"}
    assert dep(result, "A") == 10
    assert dep(result, "B") == 30
    assert dep(result, "C") == 40
    assert result.total_delay_minutes == 10 + 15


def test_overdue_trip_and_its_connections_are_isolated():
    trips = [trip("A", 10, 20), trip("B", 30, 40), trip("C", 50, 90)]
    connections = [conn("C1", "A", "B", 5), conn("C2", "B", "C", 5)]

    result = schedule(trips, connections, {}, current_minute=25)

    # A 过了最晚 20 仍未实发 -> 待核；C1 与 A 相关 -> 待核
    assert result.overdue_trip_ids == {"A"}
    assert result.review_connection_ids == {"C1"}
    assert result.unkept_connection_ids == set()
    assert result.kept_connection_ids == {"C2"}
    assert dep(result, "B") == 30
    assert dep(result, "C") == 50
    assert result.trip_states["A"].status == "overdue"
    assert result.trip_states["A"].departure is None
    # B、C 仍按窗口正常排
    assert dep(result, "B") == 30
    assert result.trip_states["C"].earliest_departure == 50


def test_current_equal_latest_is_still_pending():
    trips = [trip("A", 10, 20)]
    result = schedule(trips, [], {}, current_minute=20)

    assert result.overdue_trip_ids == set()
    assert result.trip_states["A"].status == "pending"
    assert result.trip_states["A"].earliest_departure == 20


def test_empty_connections_just_use_windows():
    trips = [trip("A", 10, 20), trip("B", 30, 40)]

    result = schedule(trips, [], {}, current_minute=15)

    assert dep(result, "A") == 15
    assert dep(result, "B") == 30
    assert result.total_delay_minutes == 5


def test_impossible_connection_is_reported_unkept():
    trips = [trip("A", 10, 20), trip("B", 20, 25)]
    connections = [conn("C1", "A", "B", 100)]

    result = schedule(trips, connections, {}, current_minute=0)

    assert result.unkept_connection_ids == {"C1"}
    assert dep(result, "A") == 10
    assert dep(result, "B") == 20
