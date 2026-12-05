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
    original_shift_id INTEGER,
    handover_count  INTEGER NOT NULL DEFAULT 0,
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
    -- The shift that was actually charged when this pass was claimed.
    -- Old charges stay with the old shift; a handover never moves them.
    charged_shift_id INTEGER NOT NULL REFERENCES shifts(id),
    created_at      TEXT NOT NULL,
    reported_at     TEXT,
    UNIQUE (order_id, seq)
);

-- One row per reel handover (接卷).  The order keeps its original number;
-- this table is the audit trail of which shift passed the reel to which.
CREATE TABLE IF NOT EXISTS handovers (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        INTEGER NOT NULL REFERENCES orders(id),
    reel_code       TEXT NOT NULL,
    from_shift_id   INTEGER NOT NULL REFERENCES shifts(id),
    to_shift_id     INTEGER NOT NULL REFERENCES shifts(id),
    open_scan_id    INTEGER REFERENCES scans(id),
    note            TEXT,
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_shots_order ON shots(order_id);
CREATE INDEX IF NOT EXISTS idx_scans_order ON scans(order_id);
CREATE INDEX IF NOT EXISTS idx_reads_order ON reads(order_id);
"""


# Columns added after the first release.  Databases created by the old
# schema are upgraded in place so an existing SQLite volume keeps working.
_MIGRATIONS = (
    (
        "orders",
        "original_shift_id",
        "ALTER TABLE orders ADD COLUMN original_shift_id INTEGER",
    ),
    (
        "orders",
        "handover_count",
        "ALTER TABLE orders ADD COLUMN handover_count INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "scans",
        "charged_shift_id",
        # Rows written by the old build are back-filled with the order's
        # shift at migration time: their charges did belong to that shift.
        "ALTER TABLE scans ADD COLUMN charged_shift_id INTEGER",
    ),
)

# Indexes that depend on post-release columns; created after migration so
# executing the base schema on an old database does not fail on missing columns.
_POST_MIGRATION_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_scans_charged_shift ON scans(charged_shift_id)",
    "CREATE INDEX IF NOT EXISTS idx_handovers_order ON handovers(order_id)",
    "CREATE INDEX IF NOT EXISTS idx_handovers_to_shift ON handovers(to_shift_id)",
)


def _apply_migrations(conn: sqlite3.Connection) -> None:
    for table, column, ddl in _MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(ddl)
    if conn.execute(
        "SELECT 1 FROM scans WHERE charged_shift_id IS NULL LIMIT 1"
    ).fetchone():
        conn.execute(
            """
            UPDATE scans
               SET charged_shift_id = (
                       SELECT o.shift_id FROM orders o WHERE o.id = scans.order_id
                   )
             WHERE charged_shift_id IS NULL
            """
        )
    for ddl in _POST_MIGRATION_INDEXES:
        conn.execute(ddl)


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
        _apply_migrations(conn)
    finally:
        conn.close()
