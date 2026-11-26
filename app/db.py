"""SQLite 持久化：一晚的班次、接驳、实发记录以及交班签单。"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence
from uuid import uuid4

from .scheduler import ConnectionSpec, TripSpec

DEFAULT_DB_PATH = "lastbus.db"
GENERATION_META_KEY = "current_generation_id"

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

-- 键值元数据：当前在用班表的“世代”。每次录入/重录换一个新世代，
-- 交班单按世代唯一，重录后同号车次属于另一个世代，不会串入旧单。
CREATE TABLE IF NOT EXISTS app_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 交班单（签单）。payload_json 保存签发瞬间的完整冻结快照
-- （各车结论、接驳判定），因此清空/重录后仍可凭单号查原单。
CREATE TABLE IF NOT EXISTS signoff_sheets (
    sheet_id      TEXT PRIMARY KEY,
    sheet_no      INTEGER NOT NULL UNIQUE,
    sheet_code    TEXT NOT NULL UNIQUE,
    generation_id TEXT NOT NULL UNIQUE,
    issued_at     TEXT NOT NULL,
    payload_json  TEXT NOT NULL
);

-- 单级“实发附记”。班表在用期间，单上列为停运的车补报实发且首次
-- 入账时，把附记复制到这里；此后即使班表被清空/重录，旧单仍带附记。
CREATE TABLE IF NOT EXISTS sheet_annotations (
    sheet_id    TEXT NOT NULL REFERENCES signoff_sheets(sheet_id) ON DELETE CASCADE,
    trip_id     TEXT NOT NULL,
    minute      INTEGER NOT NULL,
    recorded_at TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (sheet_id, trip_id)
);

CREATE INDEX IF NOT EXISTS idx_sheet_annotations_sheet
    ON sheet_annotations(sheet_id);
"""


def database_path() -> str:
    """数据库路径：优先 ``LASTBUS_DB_PATH`` 环境变量，默认当前目录。"""
    return os.environ.get("LASTBUS_DB_PATH", DEFAULT_DB_PATH)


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
) -> str:
    """整体替换班次与接驳（调用方保证事务与“实发保护”检查）。

    同时轮换班表世代并返回新的 generation_id：重录后的同号车次属于
    新世代，旧交班单按 generation_id 隔离，不会被串改。
    """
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
    return rotate_generation(conn)


def clear_night(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM actual_departures")
    conn.execute("DELETE FROM connections")
    conn.execute("DELETE FROM trips")
    # 清空后当前世代失效（置空）；旧单与单级附记保留，仍可凭单号查询。
    set_meta(conn, GENERATION_META_KEY, "")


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


# ---------------------------------------------------------------------------
# 班表世代（generation）
# ---------------------------------------------------------------------------


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else row["value"]


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO app_meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def rotate_generation(conn: sqlite3.Connection) -> str:
    generation_id = uuid4().hex
    set_meta(conn, GENERATION_META_KEY, generation_id)
    return generation_id


def current_generation_id(
    conn: sqlite3.Connection, *, create_if_missing: bool = False
) -> str | None:
    """当前在用班表的世代；清空后返回 None。

    对旧版本库（已有班次但没有世代记录）可在写事务里补一个世代。
    """
    value = get_meta(conn, GENERATION_META_KEY)
    if value:
        return value
    if create_if_missing and night_exists(conn):
        return rotate_generation(conn)
    return None


# ---------------------------------------------------------------------------
# 交班单与附记
# ---------------------------------------------------------------------------


def next_sheet_number(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(sheet_no), 0) + 1 AS n FROM signoff_sheets"
    ).fetchone()
    return int(row["n"])


def insert_sheet(
    conn: sqlite3.Connection,
    *,
    sheet_id: str,
    sheet_no: int,
    sheet_code: str,
    generation_id: str,
    issued_at: str,
    payload_json: str,
) -> None:
    conn.execute(
        "INSERT INTO signoff_sheets "
        "(sheet_id, sheet_no, sheet_code, generation_id, issued_at, payload_json) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (sheet_id, sheet_no, sheet_code, generation_id, issued_at, payload_json),
    )


def get_sheet_by_generation(conn: sqlite3.Connection, generation_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM signoff_sheets WHERE generation_id = ?", (generation_id,)
    ).fetchone()


def get_sheet_by_identifier(conn: sqlite3.Connection, identifier: str) -> sqlite3.Row | None:
    """按 单号ID / 人类单号(sheet_code) / 顺序号(sheet_no) 查单。"""
    row = conn.execute(
        "SELECT * FROM signoff_sheets WHERE sheet_id = ? OR sheet_code = ?",
        (identifier, identifier),
    ).fetchone()
    if row is not None or not identifier.isdigit():
        return row
    return conn.execute(
        "SELECT * FROM signoff_sheets WHERE sheet_no = ?", (int(identifier),)
    ).fetchone()


def list_sheet_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT sheet_id, sheet_no, sheet_code, generation_id, issued_at, payload_json "
        "FROM signoff_sheets ORDER BY sheet_no"
    ).fetchall()


def add_annotation(
    conn: sqlite3.Connection,
    *,
    sheet_id: str,
    trip_id: str,
    minute: int,
    recorded_at: str,
) -> bool:
    """写入一条单级实发附记（每车至多一条，首次为准）。"""
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT OR IGNORE INTO sheet_annotations "
        "(sheet_id, trip_id, minute, recorded_at, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (sheet_id, trip_id, minute, recorded_at, created_at),
    )
    return cur.rowcount == 1


def list_annotations(conn: sqlite3.Connection, sheet_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT sheet_id, trip_id, minute, recorded_at, created_at "
        "FROM sheet_annotations WHERE sheet_id = ? ORDER BY trip_id",
        (sheet_id,),
    ).fetchall()


def attach_annotation_for_current_sheet(
    conn: sqlite3.Connection,
    trip_id: str,
    minute: int,
    recorded_at: str,
) -> dict[str, Any] | None:
    """实发首次入账后的钩子：若当前世代已有交班单且本车在单内，
    把该实发复制为单级附记。返回附记字典；不满足条件返回 None。

    只认“当前世代”的单，因此重录后新班表同号车次的上报绝不会
    串到旧单上。
    """
    generation_id = current_generation_id(conn)
    if not generation_id:
        return None
    sheet = get_sheet_by_generation(conn, generation_id)
    if sheet is None:
        return None

    import json

    payload = json.loads(sheet["payload_json"])
    suspended_trip_ids = {
        item["trip_id"]
        for item in payload.get("trips", [])
        if item.get("result") == "suspended"
    }
    if trip_id not in suspended_trip_ids:
        return None

    add_annotation(
        conn,
        sheet_id=sheet["sheet_id"],
        trip_id=trip_id,
        minute=minute,
        recorded_at=recorded_at,
    )
    rows = list_annotations(conn, sheet["sheet_id"])
    for row in rows:
        if row["trip_id"] == trip_id:
            return {
                "sheet_id": sheet["sheet_id"],
                "trip_id": row["trip_id"],
                "minute": row["minute"],
                "recorded_at": row["recorded_at"],
                "created_at": row["created_at"],
            }
    return None
