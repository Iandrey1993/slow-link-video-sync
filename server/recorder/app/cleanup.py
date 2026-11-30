"""Очистка сегментов: удаляет файлы, которые домашний ПК отметил скачанными (BR-10, BR-12)."""
import logging

from .config import Config
from .db import Db

log = logging.getLogger(__name__)


def clean_files(cfg: Config, db: Db):
    """Строки segment и начальные файлы остаются: из них собирается задание. Запись целиком удаляет создание заданий."""
    for s in db.all('SELECT record_id, track, seq, ext FROM segment WHERE downloaded = 1'):
        path = cfg.segments_dir / str(s['record_id']) / s['track'] / f'{s["seq"]}.{s["ext"]}'
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            log.error('не удалить %s: %s', path, e)
