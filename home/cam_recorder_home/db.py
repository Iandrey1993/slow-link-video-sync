"""База home.db: задания на сборку, полученные от Recorder (README программы, раздел «База»)."""
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS build_task (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id             INTEGER NOT NULL,
    type                  TEXT    NOT NULL,
    streamer_name         TEXT    NOT NULL,
    site                  TEXT    NOT NULL,
    streamer_temp_path_id TEXT    NOT NULL,
    work_dir              TEXT    NOT NULL,
    init                  TEXT    NOT NULL,
    segments              TEXT    NOT NULL,
    output                TEXT,
    build                 INTEGER NOT NULL DEFAULT 0,
    failed_attempts       INTEGER NOT NULL DEFAULT 0,
    error                 TEXT
);

CREATE TABLE IF NOT EXISTS setting (
    id           INTEGER PRIMARY KEY,
    last_task_id INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO setting (id, last_task_id) VALUES (1, 0);
"""


class HomeDb:
    """Одно соединение SQLite, доступ под замком. Загрузчики и пополнение очереди с базой не работают."""

    def __init__(self, path: Path):
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._conn.execute('PRAGMA journal_mode=WAL')
        self._conn.executescript(SCHEMA)

    def all(self, sql: str, *args) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def one(self, sql: str, *args) -> dict | None:
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
            return dict(row) if row else None

    def run(self, sql: str, *args) -> int:
        with self._lock:
            return self._conn.execute(sql, args).rowcount

    @contextmanager
    def transaction(self):
        with self._lock:
            self._conn.execute('BEGIN IMMEDIATE')
            try:
                yield self
                self._conn.execute('COMMIT')
            except BaseException:
                self._conn.execute('ROLLBACK')
                raise

    def close(self):
        with self._lock:
            self._conn.close()
