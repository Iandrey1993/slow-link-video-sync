"""Место на диске сервера и порог свободного места DISK_MIN_FREE (BR-11, BR-27)."""
import shutil
from pathlib import Path

GIB = 1024 ** 3


def usage(path: Path) -> dict:
    path.mkdir(parents=True, exist_ok=True)
    u = shutil.disk_usage(path)
    return {'total': u.total, 'used': u.total - u.free, 'free': u.free}


def min_free_gb(db) -> int:
    return db.one('SELECT disk_min_free_gb FROM setting WHERE id = 1')['disk_min_free_gb']


def is_full(db, path: Path) -> bool:
    """Свободно DISK_MIN_FREE или меньше — запись останавливается."""
    return usage(path)['free'] <= min_free_gb(db) * GIB
