"""База recorder.db: схема из раздела «База» описания ms-cam-recorder."""
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS streamer (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    position        INTEGER NOT NULL DEFAULT 0,
    pinned          INTEGER NOT NULL DEFAULT 0,
    record_enabled  INTEGER NOT NULL DEFAULT 0,
    sync_enabled    INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT    NOT NULL,
    temp_path_id    TEXT    NOT NULL,
    name            TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS channel (
    id              INTEGER PRIMARY KEY,
    streamer_id     INTEGER NOT NULL,
    position        INTEGER NOT NULL,
    url             TEXT    NOT NULL,
    adapter         TEXT    NOT NULL,
    site            TEXT    NOT NULL,
    site_channel_id TEXT    NOT NULL,
    title           TEXT    NOT NULL,
    auth_status     TEXT,
    live_state      TEXT,
    checked_at      TEXT,
    last_live_at    TEXT,
    created_at      TEXT    NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS channel_site_uq ON channel(site, site_channel_id);

CREATE TABLE IF NOT EXISTS record (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id            INTEGER REFERENCES channel(id) ON DELETE SET NULL,
    streamer_id           INTEGER NOT NULL,
    site                  TEXT    NOT NULL,
    streamer_name         TEXT    NOT NULL,
    streamer_temp_path_id TEXT    NOT NULL,
    status                TEXT    NOT NULL,
    finish_reason         TEXT,
    height                INTEGER,
    tracks                TEXT    NOT NULL DEFAULT 'av',
    media_url             TEXT,
    audio_url             TEXT,
    started_at            TEXT    NOT NULL,
    finished_at           TEXT,
    last_task_seq         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS record_channel ON record(channel_id);

CREATE TABLE IF NOT EXISTS segment (
    record_id   INTEGER NOT NULL,
    track       TEXT    NOT NULL DEFAULT 'av',
    seq         INTEGER NOT NULL,
    ext         TEXT    NOT NULL,
    duration    REAL    NOT NULL,
    size        INTEGER NOT NULL,
    height      INTEGER NOT NULL,
    created_at  TEXT    NOT NULL,
    after_pause INTEGER NOT NULL DEFAULT 0,
    downloaded  INTEGER NOT NULL DEFAULT 0,
    init_file   TEXT,
    PRIMARY KEY (record_id, track, seq)
);
CREATE INDEX IF NOT EXISTS segment_downloaded ON segment(downloaded, record_id, seq);

CREATE TABLE IF NOT EXISTS build_task (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id             INTEGER NOT NULL,
    type                  TEXT    NOT NULL,
    streamer_name         TEXT    NOT NULL,
    site                  TEXT    NOT NULL,
    streamer_temp_path_id TEXT    NOT NULL,
    init                  TEXT    NOT NULL,
    segments              TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS setting (
    id               INTEGER PRIMARY KEY,
    disk_min_free_gb INTEGER NOT NULL
);
INSERT OR IGNORE INTO setting (id, disk_min_free_gb) VALUES (1, 2);
"""


def now() -> str:
    """Текущее время в UTC, ISO 8601 с миллисекундами."""
    return iso(datetime.now(timezone.utc))


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


class Db:
    """Одно соединение SQLite на процесс, доступ под замком: запись редкая, нагрузка — один пользователь."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute('PRAGMA journal_mode=WAL')
        self._lock = threading.RLock()
        try:
            with self._lock:
                self._create()
                # При удалении канала record.channel_id становится NULL (ON DELETE SET NULL).
                self._conn.execute('PRAGMA foreign_keys=ON')
        except BaseException:
            self._conn.close()
            raise

    def _create(self):
        for statement in SCHEMA.split(';'):
            if statement.strip():
                self._conn.execute(statement)

    # ------------------------------------------------------------------ запросы

    def all(self, sql: str, *args) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def one(self, sql: str, *args) -> dict | None:
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
            return dict(row) if row else None

    def run(self, sql: str, *args) -> int:
        """Выполняет запрос, возвращает id вставленной строки или число изменённых."""
        with self._lock:
            cur = self._conn.execute(sql, args)
            return cur.lastrowid if sql.lstrip().upper().startswith('INSERT') else cur.rowcount

    def run_many(self, sql: str, rows: list[tuple]) -> int:
        """Один запрос на много строк в одной транзакции, возвращает число изменённых строк."""
        with self.transaction():
            before = self._conn.total_changes
            self._conn.executemany(sql, rows)
            return self._conn.total_changes - before

    @contextmanager
    def transaction(self):
        """Все запросы внутри — одной транзакцией: либо прошли все, либо ни один. Вложенная входит во внешнюю."""
        with self._lock:
            if self._conn.in_transaction:
                yield self
                return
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
