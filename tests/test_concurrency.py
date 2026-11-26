"""并发与快照一致性：一份答复只用一个已提交的实发快照。"""

import sqlite3
import threading

import pytest

import app.db as db
from app.scheduler import ConnectionSpec, TripSpec, schedule


def _night(tmp_path):
    path = str(tmp_path / "night.db")
    db.init_db(path)
    trips = [
        TripSpec("A", 10, 100),
        TripSpec("B", 20, 100),
        TripSpec("C", 30, 100),
    ]
    connections = [
        ConnectionSpec("C1", "A", "B", 20),
        ConnectionSpec("C2", "B", "C", 10),
    ]
    with db.write_tx(path) as conn:
        db.replace_night(conn, trips, connections)
    return path, trips, connections


def test_first_report_wins_under_concurrency(tmp_path):
    path, _, _ = _night(tmp_path)
    barrier = threading.Barrier(8)
    results: list[tuple[int, bool]] = []
    lock = threading.Lock()

    def worker(minute: int) -> None:
        barrier.wait()
        with db.write_tx(path) as conn:
            created = db.record_actual(conn, "A", minute)
            kept = db.get_actual(conn, "A")
            with lock:
                results.append((kept, created))

    threads = [threading.Thread(target=worker, args=(m,)) for m in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 8
    winners = [created for _, created in results]
    kept_values = {kept for kept, _ in results}
    assert sum(winners) == 1
    assert len(kept_values) == 1  # 所有并发上报看到同一个首次实发

    with db.read_snapshot(path) as conn:
        assert db.get_actual(conn, "A") in kept_values


def test_dispatch_snapshot_consistent_under_concurrent_reports(tmp_path):
    path, trips, connections = _night(tmp_path)
    stop = threading.Event()
    errors: list[str] = []

    def writer() -> None:
        minute = 40
        trip_ids = ["A", "B", "C"]
        while not stop.is_set():
            try:
                with db.write_tx(path) as conn:
                    db.record_actual(conn, trip_ids[minute % 3], minute)
                minute += 1
            except sqlite3.Error as exc:  # pragma: no cover - 不应发生
                errors.append(str(exc))
                return

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        for _ in range(60):
            with db.read_snapshot(path) as conn:
                night = db.load_night(conn)
                actuals = dict(night.actuals)
            result = schedule(trips, connections, actuals, current_minute=5)
            # 答复里的每个实发都必须是排班所用的那份快照里的值
            for trip_id, state in result.trip_states.items():
                if state.status == "actual":
                    assert trip_id in actuals
                    assert state.departure == actuals[trip_id]
    finally:
        stop.set()
        thread.join()

    assert errors == []


def test_read_snapshot_does_not_see_uncommitted_writes(tmp_path):
    path, _, _ = _night(tmp_path)

    committed = {}
    with db.write_tx(path) as conn:
        db.record_actual(conn, "A", 55)
        committed.update(db._load_actuals(conn))

    assert committed == {"A": 55}

    with db.read_snapshot(path) as conn:
        assert db.load_night(conn).actuals == {"A": 55}


def test_partial_write_rolls_back(tmp_path):
    path, _, _ = _night(tmp_path)
    with pytest.raises(RuntimeError):
        with db.write_tx(path) as conn:
            db.record_actual(conn, "A", 10)
            raise RuntimeError("boom")
    with db.read_snapshot(path) as conn:
        assert db.load_night(conn).actuals == {}
