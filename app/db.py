"""SQLite persistence for the re-scan (补扫) order service.

The whole shift ledger lives in one SQLite file.  Every operation opens a
short-lived connection; read-modify-write operations run inside
``BEGIN IMMEDIATE`` so two simultaneous claims can never spend the same
stock twice.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

DEFAULT_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "scan.db")


def db_path() -> str:
    """Resolve the database path on every call (tests swap the env var)."""
    return os.path.abspath(os.environ.get("SCAN_DB_PATH", DEFAULT_DB_PATH))


SCHEMA = """
CREATE TABLE IF NOT EXISTS shifts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    label           TEXT,
    max_loads       INTEGER NOT NULL CHECK (max_loads >= 0),
    max_frames      INTEGER NOT NULL CHECK (max_frames >= 0),
    loads_used      INTEGER NOT NULL DEFAULT 0,
    frames_used     INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    shift_id        INTEGER NOT NULL REFERENCES shifts(id),
    reel_code       TEXT NOT NULL,
    offset          INTEGER NOT NULL,
    loads_used      INTEGER NOT NULL DEFAULT 0,
    frames_used     INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'open',
    created_at      TEXT NOT NULL,
    UNIQUE (shift_id, reel_code)
);

CREATE TABLE IF NOT EXISTS shots (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        INTEGER NOT NULL REFERENCES orders(id),
    code            TEXT NOT NULL,
    pic_start       INTEGER NOT NULL,
    pic_end         INTEGER NOT NULL,
    sound_start     INTEGER NOT NULL,
    sound_end       INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending',
    UNIQUE (order_id, code)
);

-- One row per frame that has been read, for either path.  Picture and
-- sound frames are kept in their own numbering schemes, so the same
-- integer may appear once under 'pic' and once under 'sound'.
CREATE TABLE IF NOT EXISTS reads (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        INTEGER NOT NULL REFERENCES orders(id),
    path            TEXT NOT NULL CHECK (path IN ('pic', 'sound')),
    frame_no        INTEGER NOT NULL,
    source          TEXT NOT NULL CHECK (source IN ('preread', 'scan')),
    scan_id         INTEGER REFERENCES scans(id),
    UNIQUE (order_id, path, frame_no)
);

CREATE TABLE IF NOT EXISTS scans (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        INTEGER NOT NULL REFERENCES orders(id),
    seq             INTEGER NOT NULL,
    pic_start       INTEGER NOT NULL,
    pic_end         INTEGER NOT NULL,
    sound_start     INTEGER NOT NULL,
    sound_end       INTEGER NOT NULL,
    frames_charged  INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open', 'reported', 'failed')),
    pic_read_count  INTEGER,
    sound_read_count INTEGER,
    report_hash     TEXT,
    report_json     TEXT,
    note            TEXT,
    created_at      TEXT NOT NULL,
    reported_at     TEXT,
    UNIQUE (order_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_shots_order ON shots(order_id);
CREATE INDEX IF NOT EXISTS idx_scans_order ON scans(order_id);
CREATE INDEX IF NOT EXISTS idx_reads_order ON reads(order_id);
"""


def connect() -> sqlite3.Connection:
    path = db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def tx(immediate: bool = True) -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()
