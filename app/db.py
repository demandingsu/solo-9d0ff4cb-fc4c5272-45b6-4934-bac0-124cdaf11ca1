"""SQLite 持久化：一晚的班次、接驳和实发记录。"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Sequence

from .scheduler import ConnectionSpec, TripSpec

SCHEMA = """
CREATE TABLE IF NOT EXISTS trips (
    trip_id        TEXT PRIMARY KEY,
    planned_minute INTEGER NOT NULL CHECK (planned_minute >= 0),
    latest_minute  INTEGER NOT NULL CHECK (latest_minute >= planned_minute),
    position       INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS connections (
    connection_id       TEXT PRIMARY KEY,
    from_trip_id        TEXT NOT NULL REFERENCES trips(trip_id) ON DELETE CASCADE,
    to_trip_id          TEXT NOT NULL REFERENCES trips(trip_id) ON DELETE CASCADE,
    min_transfer_minutes INTEGER NOT NULL CHECK (min_transfer_minutes >= 0),
    position            INTEGER NOT NULL,
    UNIQUE (from_trip_id, to_trip_id),
    CHECK (from_trip_id <> to_trip_id)
);

CREATE TABLE IF NOT EXISTS actual_departures (
    trip_id     TEXT PRIMARY KEY REFERENCES trips(trip_id) ON DELETE CASCADE,
    minute      INTEGER NOT NULL,
    recorded_at TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Night:
    trips: list[TripSpec]
    connections: list[ConnectionSpec]
    actuals: dict[str, int]


def open_db(path: str | os.PathLike[str]) -> sqlite3.Connection:
    db_path = Path(path)
    if db_path.parent and not db_path.parent.exists():
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(path: str | os.PathLike[str]) -> None:
    with open_db(path) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)


@contextmanager
def read_snapshot(path: str | os.PathLike[str]) -> Iterator[sqlite3.Connection]:
    """单个读事务，保证一次答复只看到一份已提交的实发记录。"""
    conn = open_db(path)
    try:
        conn.execute("BEGIN")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


@contextmanager
def write_tx(path: str | os.PathLike[str]) -> Iterator[sqlite3.Connection]:
    conn = open_db(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _load_trips(conn: sqlite3.Connection) -> list[TripSpec]:
    rows = conn.execute(
        "SELECT trip_id, planned_minute, latest_minute FROM trips ORDER BY position"
    ).fetchall()
    return [
        TripSpec(
            trip_id=row["trip_id"],
            planned_departure=row["planned_minute"],
            latest_departure=row["latest_minute"],
        )
        for row in rows
    ]


def _load_connections(conn: sqlite3.Connection) -> list[ConnectionSpec]:
    rows = conn.execute(
        "SELECT connection_id, from_trip_id, to_trip_id, min_transfer_minutes "
        "FROM connections ORDER BY position"
    ).fetchall()
    return [
        ConnectionSpec(
            connection_id=row["connection_id"],
            from_trip_id=row["from_trip_id"],
            to_trip_id=row["to_trip_id"],
            min_transfer_minutes=row["min_transfer_minutes"],
        )
        for row in rows
    ]


def _load_actuals(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT trip_id, minute FROM actual_departures ORDER BY trip_id"
    ).fetchall()
    return {row["trip_id"]: row["minute"] for row in rows}


def load_night(conn: sqlite3.Connection) -> Night | None:
    trips = _load_trips(conn)
    if not trips:
        return None
    return Night(
        trips=trips,
        connections=_load_connections(conn),
        actuals=_load_actuals(conn),
    )


def night_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM trips LIMIT 1").fetchone() is not None


def has_actuals(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute("SELECT 1 FROM actual_departures LIMIT 1").fetchone() is not None
    )


def replace_night(
    conn: sqlite3.Connection,
    trips: Sequence[TripSpec],
    connections: Sequence[ConnectionSpec],
) -> None:
    """整体替换班次与接驳（调用方保证事务与“实发保护”检查）。"""
    conn.execute("DELETE FROM actual_departures")
    conn.execute("DELETE FROM connections")
    conn.execute("DELETE FROM trips")
    conn.executemany(
        "INSERT INTO trips (trip_id, planned_minute, latest_minute, position) "
        "VALUES (?, ?, ?, ?)",
        [
            (trip.trip_id, trip.planned_departure, trip.latest_departure, i)
            for i, trip in enumerate(trips)
        ],
    )
    conn.executemany(
        "INSERT INTO connections "
        "(connection_id, from_trip_id, to_trip_id, min_transfer_minutes, position) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (
                conn_spec.connection_id,
                conn_spec.from_trip_id,
                conn_spec.to_trip_id,
                conn_spec.min_transfer_minutes,
                i,
            )
            for i, conn_spec in enumerate(connections)
        ],
    )


def clear_night(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM actual_departures")
    conn.execute("DELETE FROM connections")
    conn.execute("DELETE FROM trips")


def record_actual(conn: sqlite3.Connection, trip_id: str, minute: int) -> bool:
    """首次上报写入并返回 True；已有实发则不覆盖，返回 False。"""
    recorded_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT OR IGNORE INTO actual_departures (trip_id, minute, recorded_at) "
        "VALUES (?, ?, ?)",
        (trip_id, minute, recorded_at),
    )
    return cur.rowcount == 1


def get_actual(conn: sqlite3.Connection, trip_id: str) -> int | None:
    row = conn.execute(
        "SELECT minute FROM actual_departures WHERE trip_id = ?", (trip_id,)
    ).fetchone()
    return None if row is None else row["minute"]
