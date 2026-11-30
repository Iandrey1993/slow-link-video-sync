"""Настройки recorder из окружения (файл recorder.env подключает docker-compose)."""
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import sites

DEFAULT_ADAPTERS = 'http://ms-adapter-ytdlp:8080'

_UNITS = {'s': 1, 'm': 60, 'h': 3600}


def parse_duration(value: str) -> float:
    """'60s', '5m', '1h' или просто число секунд."""
    m = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*', value)
    if not m:
        raise ValueError(f'не понимаю длительность: {value!r}')
    return float(m.group(1)) * _UNITS.get(m.group(2) or 's', 1)


def parse_durations(value: str) -> list[float]:
    """'1m,3m,5m,10m,15m' — список длительностей через запятую, хотя бы одна."""
    result = [parse_duration(v) for v in value.split(',') if v.strip()]
    if not result:
        raise ValueError(f'нужна хотя бы одна длительность: {value!r}')
    return result


@dataclass(frozen=True)
class Config:
    data_dir: Path
    channel_check_intervals: list = field(default_factory=lambda: [60, 180, 300, 600, 900])
    private_check_interval: float = 60
    switch_delay: float = 15
    main_private_check_interval: float = 60
    main_offline_check_interval: float = 300
    record_max_height: int = 1080
    broadcast_lost_timeout: float = 300
    no_segments_timeout: float = 15
    lost_check_interval: float = 30
    playlist_connections: int = 10
    playlist_timeout: float = 5
    site_connections: int = 60
    site_segment_timeout: float = 10
    site_segment_attempts: int = 3
    site_init_attempts: int = 5
    site_task_max_age: float = 120
    cleanup_interval: float = 120
    build_tasks_interval: float = 60
    record_settle_time: float = 180
    events_interval: float = 1
    events_ping_interval: float = 15
    piece_max: float = 3600
    adapters: list = field(default_factory=lambda: sites.parse_adapters(DEFAULT_ADAPTERS))

    @property
    def db_path(self) -> Path:
        return self.data_dir / 'recorder.db'

    @property
    def segments_dir(self) -> Path:
        return self.data_dir / 'segments'

    @property
    def cookies_dir(self) -> Path:
        return self.data_dir / 'cookies'

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / 'logs'


def load() -> Config:
    """Значение по умолчанию — в Config, строка окружения его переопределяет."""
    values = {'data_dir': Path(os.environ.get('DATA_DIR', '/data'))}

    def take(name: str, parse):
        raw = os.environ.get(name)
        if raw is not None and raw.strip():
            values[name.lower()] = parse(raw)

    take('CHANNEL_CHECK_INTERVALS', parse_durations)
    for name in ('PRIVATE_CHECK_INTERVAL', 'SWITCH_DELAY', 'MAIN_PRIVATE_CHECK_INTERVAL', 'MAIN_OFFLINE_CHECK_INTERVAL',
                 'BROADCAST_LOST_TIMEOUT', 'NO_SEGMENTS_TIMEOUT', 'LOST_CHECK_INTERVAL', 'PLAYLIST_TIMEOUT',
                 'SITE_SEGMENT_TIMEOUT', 'SITE_TASK_MAX_AGE', 'CLEANUP_INTERVAL', 'BUILD_TASKS_INTERVAL',
                 'RECORD_SETTLE_TIME', 'EVENTS_INTERVAL', 'EVENTS_PING_INTERVAL', 'PIECE_MAX'):
        take(name, parse_duration)
    for name in ('RECORD_MAX_HEIGHT', 'PLAYLIST_CONNECTIONS', 'SITE_CONNECTIONS', 'SITE_SEGMENT_ATTEMPTS',
                 'SITE_INIT_ATTEMPTS'):
        take(name, int)
    take('ADAPTERS', sites.parse_adapters)
    cfg = Config(**values)
    if cfg.record_settle_time <= cfg.site_task_max_age:
        # Иначе кусок собрался бы раньше, чем придут его сегменты с сайта (BR-21).
        raise ValueError('RECORD_SETTLE_TIME должен быть больше SITE_TASK_MAX_AGE')
    return cfg
