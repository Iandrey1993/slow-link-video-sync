"""Конфиг home.env рядом с программой."""
import os
import re
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

_UNITS = {'s': 1, 'm': 60, 'h': 3600}


def base_dir() -> Path:
    """Папка программы: рядом с .exe, а при запуске из исходников — CAMREC_HOME_DIR или текущая."""
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(os.environ.get('CAMREC_HOME_DIR', os.getcwd())).resolve()


def parse_duration(value: str) -> float:
    m = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*', value)
    if not m:
        raise ValueError(f'не понимаю длительность: {value!r}')
    return float(m.group(1)) * _UNITS[m.group(2) or 's']


def read_env(path: Path) -> dict[str, str]:
    values = {}
    if path.exists():
        for line in path.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            values[key.strip()] = value.strip().strip('"')
    return values


def write_env_value(path: Path, key: str, value: str):
    """Меняет одну строку KEY=... и сохраняет остальные строки и комментарии как есть."""
    lines = path.read_text(encoding='utf-8').splitlines() if path.exists() else []
    for i, line in enumerate(lines):
        if line.strip().startswith(key + '='):
            lines[i] = f'{key}={value}'
            break
    else:
        lines.append(f'{key}={value}')
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


@dataclass
class Config:
    dir: Path
    server_url: str
    api_token: str
    web_port: int
    download_dir: Path | None
    ack_interval: float = 60
    segment_attempts: int = 3
    segment_timeout: float = 10
    download_connections: int = 20
    api_connections: int = 10
    queue_refill_interval: float = 5
    queue_min: int = 50
    queue_batch: int = 300
    ack_batch: int = 100
    build_interval: float = 60
    build_tasks_limit: int = 10
    build_attempts: int = 3
    server_probe_interval: float = 5
    events_interval: float = 1
    events_ping_interval: float = 15
    events_timeout: float = 30
    _lock = threading.Lock()

    @property
    def env_path(self) -> Path:
        return self.dir / 'home.env'

    @property
    def home_db(self) -> Path:
        return self.dir / 'home.db'

    @property
    def root_crt(self) -> Path:
        return self.dir / 'root.crt'

    @property
    def logs_dir(self) -> Path:
        return self.dir / 'logs'

    @property
    def ffmpeg(self) -> str:
        local = self.dir / 'ffmpeg.exe'
        if local.exists():
            return str(local)
        return os.environ.get('CAMREC_FFMPEG', 'ffmpeg')

    def set_download_dir(self, path: Path):
        with self._lock:
            self.download_dir = path
            write_env_value(self.env_path, 'DOWNLOAD_DIR', str(path))


def load(directory: Path | None = None) -> Config:
    d = directory or base_dir()
    env = read_env(d / 'home.env')
    download = env.get('DOWNLOAD_DIR') or ''
    return Config(
        dir=d,
        server_url=env.get('SERVER_URL', '').rstrip('/'),
        api_token=env.get('API_TOKEN', ''),
        web_port=int(env.get('WEB_PORT') or 8765),
        download_dir=Path(download) if download else None,
        ack_interval=parse_duration(env.get('ACK_INTERVAL') or '60s'),
        segment_attempts=max(1, int(env.get('SEGMENT_ATTEMPTS') or 3)),
        segment_timeout=parse_duration(env.get('SEGMENT_TIMEOUT') or '10s'),
        download_connections=max(1, int(env.get('DOWNLOAD_CONNECTIONS') or 20)),
        api_connections=max(1, int(env.get('API_CONNECTIONS') or 10)),
        queue_refill_interval=parse_duration(env.get('QUEUE_REFILL_INTERVAL') or '5s'),
        queue_min=max(1, int(env.get('QUEUE_MIN') or 50)),
        queue_batch=max(1, int(env.get('QUEUE_BATCH') or 300)),
        ack_batch=max(1, int(env.get('ACK_BATCH') or 100)),
        build_interval=parse_duration(env.get('BUILD_INTERVAL') or '1m'),
        build_tasks_limit=min(100, max(1, int(env.get('BUILD_TASKS_LIMIT') or 10))),
        build_attempts=max(1, int(env.get('BUILD_ATTEMPTS') or 3)),
        server_probe_interval=parse_duration(env.get('SERVER_PROBE_INTERVAL') or '5s'),
        events_interval=parse_duration(env.get('EVENTS_INTERVAL') or '1s'),
        events_ping_interval=parse_duration(env.get('EVENTS_PING_INTERVAL') or '15s'),
        events_timeout=parse_duration(env.get('EVENTS_TIMEOUT') or '30s'),
    )
