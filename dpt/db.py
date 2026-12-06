"""SQLite storage.

Decisions, orders and fills live in one append-only `ledger` table. Each row
stores the hash of the previous row, so editing or deleting any past row breaks
the chain (see `verify_ledger`). Publishing the latest hash every day (for
example by committing it to Git) proves that no decision was rewritten later.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .timeutil import now_jst

GENESIS = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS disclosures (
    disc_no      TEXT PRIMARY KEY,
    code         TEXT NOT NULL,
    name         TEXT,
    disc_date    TEXT NOT NULL,
    disc_time    TEXT,
    title        TEXT,
    status       TEXT,
    raw          TEXT NOT NULL,
    received_at  TEXT NOT NULL,
    selected     INTEGER NOT NULL DEFAULT 0,
    pdf_path     TEXT,
    pdf_sha256   TEXT,
    processed    INTEGER NOT NULL DEFAULT 0,   -- 0 pending, 1 decided, -1 gave up, -2 budget skip, -3 missed
    attempts     INTEGER NOT NULL DEFAULT 0,
    error        TEXT
);
CREATE INDEX IF NOT EXISTS idx_disc_pending ON disclosures(selected, processed);

CREATE TABLE IF NOT EXISTS ledger (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,          -- decision | order | fill
    ref         TEXT NOT NULL,          -- id of the entry (e.g. decision id)
    created_at  TEXT NOT NULL,
    payload     TEXT NOT NULL,          -- canonical JSON
    prev_hash   TEXT NOT NULL,
    hash        TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_ledger_kind ON ledger(kind);

CREATE TRIGGER IF NOT EXISTS ledger_no_update BEFORE UPDATE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS ledger_no_delete BEFORE DELETE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_bars (
    date   TEXT NOT NULL,
    code   TEXT NOT NULL,
    raw    TEXT NOT NULL,
    PRIMARY KEY (date, code)
);

CREATE TABLE IF NOT EXISTS equity_curve (
    date        TEXT PRIMARY KEY,
    cash        REAL NOT NULL,
    positions   REAL NOT NULL,
    equity      REAL NOT NULL,
    computed_at TEXT NOT NULL
);
"""


def canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def entry_hash(prev_hash: str, kind: str, ref: str, created_at: str, payload: str) -> str:
    h = hashlib.sha256()
    for part in (prev_hash, kind, ref, created_at, payload):
        h.update(part.encode("utf-8"))
        h.update(b"\x1f")
    return h.hexdigest()


class DB:
    def __init__(self, path: Path | str):
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    # ---- kv ----
    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    # ---- ledger ----
    def head_hash(self) -> str:
        row = self.conn.execute("SELECT hash FROM ledger ORDER BY seq DESC LIMIT 1").fetchone()
        return row["hash"] if row else GENESIS

    def append(self, kind: str, ref: str, payload: dict, created_at: datetime | None = None) -> str:
        ts = (created_at or now_jst()).isoformat(timespec="seconds")
        body = canonical(payload)
        with self.conn:
            prev = self.head_hash()
            h = entry_hash(prev, kind, ref, ts, body)
            self.conn.execute(
                "INSERT INTO ledger(kind,ref,created_at,payload,prev_hash,hash) VALUES(?,?,?,?,?,?)",
                (kind, ref, ts, body, prev, h),
            )
        return h

    def entries(self, kind: str | None = None) -> Iterator[dict]:
        q = "SELECT * FROM ledger" + (" WHERE kind=?" if kind else "") + " ORDER BY seq"
        for row in self.conn.execute(q, (kind,) if kind else ()):
            d = dict(row)
            d["payload"] = json.loads(d["payload"])
            yield d

    def has_ref(self, kind: str, ref: str) -> bool:
        return (
            self.conn.execute("SELECT 1 FROM ledger WHERE kind=? AND ref=?", (kind, ref)).fetchone()
            is not None
        )

    def verify_ledger(self) -> tuple[bool, int, str]:
        """Return (ok, rows_checked, message)."""
        prev = GENESIS
        n = 0
        for row in self.conn.execute("SELECT * FROM ledger ORDER BY seq"):
            n += 1
            if row["prev_hash"] != prev:
                return False, n, f"seq {row['seq']}: prev_hash mismatch"
            h = entry_hash(prev, row["kind"], row["ref"], row["created_at"], row["payload"])
            if h != row["hash"]:
                return False, n, f"seq {row['seq']}: hash mismatch"
            prev = h
        return True, n, prev
