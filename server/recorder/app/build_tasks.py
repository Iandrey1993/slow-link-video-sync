"""Создание заданий на сборку: проход по записям раз в BUILD_TASKS_INTERVAL (BR-16, BR-17, BR-20, BR-21, ADR-13)."""
import base64
import json
import logging
import re
import shutil
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import mp4
from .config import Config
from .db import Db, parse_time

log = logging.getLogger(__name__)

BUILD, LAST, CLEAN = 'build', 'last', 'clean'
MAIN_TRACKS = ('video', 'av')
_INIT = re.compile(r'init_(\d+)\.mp4')


class BuildTasks:
    def __init__(self, cfg: Config, db: Db, clock=lambda: datetime.now(timezone.utc)):
        self.cfg = cfg
        self.db = db
        self.clock = clock
        self._running = threading.Lock()

    # ------------------------------------------------------------------ проход

    def run_pass(self) -> bool:
        """Один проход. False — предыдущий ещё идёт."""
        if not self._running.acquire(blocking=False):
            return False
        try:
            for rec in self.db.all('SELECT * FROM record ORDER BY id'):
                try:
                    self._process(rec)
                except Exception:
                    log.exception('задания на сборку: запись %s', rec['id'])
            self._remove_orphans()
            return True
        finally:
            self._running.release()

    def _process(self, rec: dict):
        settled = self._settled(rec)
        if settled:
            if self._no_main_init(rec['id']):
                self._close(rec, CLEAN, [])
                return
            self.replace_missing_inits(rec)
        while True:
            last = self.db.one('SELECT last_task_seq FROM record WHERE id = ?', rec['id'])
            if last is None:
                return
            rows = self.db.all('SELECT * FROM segment WHERE record_id = ? AND seq > ? ORDER BY track, seq',
                               rec['id'], last['last_task_seq'])
            boundary = self.boundary(rec['id'], rows)
            if boundary is None:
                self._tail(rec, rows, settled)
                return
            piece = [r for r in rows if r['seq'] <= boundary]
            if not self._ready(rec, rows, piece, boundary, settled):
                return
            self._create(rec, piece)

    def _before(self, value: str) -> bool:
        """С этого времени прошло не меньше RECORD_SETTLE_TIME."""
        return self.clock() - parse_time(value) >= timedelta(seconds=self.cfg.record_settle_time)

    def _settled(self, rec: dict) -> bool:
        """Запись завершена не меньше RECORD_SETTLE_TIME назад: с сайта больше ничего не придёт."""
        return rec['status'] == 'FINISHED' and self._before(rec['finished_at'])

    # ------------------------------------------------------------------ начальные файлы

    def _folder(self, rid: int, track: str) -> Path:
        return self.cfg.segments_dir / str(rid) / track

    def _inits(self, rid: int, track: str) -> list[int]:
        """Номера имеющихся начальных файлов дорожки по возрастанию."""
        folder = self._folder(rid, track)
        names = [p.name for p in folder.iterdir()] if folder.is_dir() else []
        return sorted(int(m.group(1)) for m in map(_INIT.fullmatch, names) if m)

    def _no_main_init(self, rid: int) -> bool:
        """Сегменты fMP4 есть, а начального файла основной дорожки нет ни одного: собрать видео нельзя."""
        fmp4 = self.db.one('SELECT 1 AS x FROM segment WHERE record_id = ? AND init_file IS NOT NULL LIMIT 1', rid)
        return fmp4 is not None and not any(self._inits(rid, track) for track in MAIN_TRACKS)

    def replace_missing_inits(self, rec: dict):
        """Положенного файла нет на диске — берётся предыдущий имеющийся этой дорожки, а нет предыдущего — следующий."""
        rid = rec['id']
        changes = []
        have: dict[str, list[int]] = {}
        for s in self.db.all('SELECT track, seq, init_file FROM segment WHERE record_id = ? AND seq > ? '
                             'AND init_file IS NOT NULL', rid, rec['last_task_seq']):
            numbers = have.setdefault(s['track'], self._inits(rid, s['track']))
            if not numbers or s['init_file'] in {f'init_{n}.mp4' for n in numbers}:
                continue
            earlier = [n for n in numbers if n <= s['seq']]
            changes.append((f'init_{earlier[-1] if earlier else numbers[0]}.mp4', rid, s['track'], s['seq']))
        if changes:
            self.db.run_many('UPDATE segment SET init_file = ? WHERE record_id = ? AND track = ? AND seq = ?', changes)

    def _comparable(self, rid: int, track: str, name: str, cache: dict) -> bytes | None:
        """Начальный файл для сравнения. None, если файла нет или его не удалось разобрать."""
        if (track, name) not in cache:
            path = self._folder(rid, track) / name
            cache[track, name] = mp4.comparable(path.read_bytes()) if path.is_file() else None
        return cache[track, name]

    # ------------------------------------------------------------------ граница и готовность куска

    def boundary(self, rid: int, rows: list[dict]) -> int | None:
        """Последний номер куска по самой ранней границе длительности, высоты или начального файла."""
        ends = []
        total, height = 0.0, None
        for r in (r for r in rows if r['track'] in MAIN_TRACKS):
            if r['height']:
                if height and r['height'] != height:
                    ends.append(r['seq'] - 1)
                    break
                height = r['height']
            total += r['duration']
            if total + 1e-6 >= self.cfg.piece_max:
                ends.append(r['seq'])
                break
        cache: dict = {}
        for track in {r['track'] for r in rows}:
            previous = None
            for r in (r for r in rows if r['track'] == track and r['init_file']):
                current = self._comparable(rid, track, r['init_file'], cache)
                if current is None:
                    continue
                if previous is not None and current != previous:
                    ends.append(r['seq'] - 1)
                    break
                previous = current
        return min(ends) if ends else None

    def _ready(self, rec: dict, rows: list[dict], piece: list[dict], boundary: int, settled: bool) -> bool:
        if not all(r['downloaded'] for r in piece):
            return False
        if settled:
            return True
        # Запись идёт, на паузе или завершена недавно: все номера до границы должны уже прийти с сайта или быть брошены.
        for track in rec['tracks'].split(','):
            if not any(r['track'] == track and r['seq'] >= boundary and self._before(r['created_at']) for r in rows):
                return False
        needed = {(r['track'], r['init_file']) for r in piece if r['init_file']}
        return all((self._folder(rec['id'], track) / name).is_file() for track, name in needed)

    # ------------------------------------------------------------------ задания

    def _init_content(self, rid: int, piece: list[dict]) -> dict[str, str]:
        """Для каждой дорожки — содержимое её первого по номеру имеющегося начального файла."""
        result = {}
        for r in sorted(piece, key=lambda r: r['seq']):
            path = self._folder(rid, r['track']) / (r['init_file'] or '')
            if r['init_file'] and r['track'] not in result and path.is_file():
                result[r['track']] = base64.b64encode(path.read_bytes()).decode('ascii')
        return result

    def _insert(self, rid: int, kind: str, init: dict, piece: list[dict]):
        segments = [{'track': r['track'], 'seq': r['seq'], 'ext': r['ext'], 'duration': r['duration'],
                     'created_at': r['created_at'], 'after_pause': bool(r['after_pause'])}
                    for r in sorted(piece, key=lambda r: (r['track'], r['seq']))]
        # Имя берётся из строки записи сейчас: за время прохода стримеру могли добавить канал.
        self.db.run('INSERT INTO build_task (record_id, type, streamer_name, site, streamer_temp_path_id, init, segments) '
                    'SELECT id, ?, streamer_name, site, streamer_temp_path_id, ?, ? FROM record WHERE id = ?',
                    kind, json.dumps(init), json.dumps(segments), rid)

    def _create(self, rec: dict, piece: list[dict]):
        init = self._init_content(rec['id'], piece)
        with self.db.transaction():
            self._insert(rec['id'], BUILD, init, piece)
            self.db.run('UPDATE record SET last_task_seq = ? WHERE id = ?', max(r['seq'] for r in piece), rec['id'])

    def _tail(self, rec: dict, rows: list[dict], settled: bool):
        """Полных кусков больше нет: последний кусок завершённой записи или clean."""
        if not settled or not all(r['downloaded'] for r in rows):
            return
        self._close(rec, LAST if rows else CLEAN, rows)

    def _close(self, rec: dict, kind: str, piece: list[dict]):
        """Последнее задание записи: вместе с ним запись и её строки удаляются. Папку удалит конец прохода."""
        init = self._init_content(rec['id'], piece)
        with self.db.transaction():
            self._insert(rec['id'], kind, init, piece)
            self.db.run('DELETE FROM segment WHERE record_id = ?', rec['id'])
            self.db.run('DELETE FROM record WHERE id = ?', rec['id'])

    # ------------------------------------------------------------------ папки без записи

    def _folders(self) -> list[Path]:
        root = self.cfg.segments_dir
        return [p for p in root.iterdir() if p.name.isdigit() and p.is_dir()] if root.is_dir() else []

    @staticmethod
    def _remove_folder(path: Path):
        shutil.rmtree(path)

    def _remove_orphans(self):
        """Список папок читается раньше записей: строка record создаётся раньше папки, поэтому папка новой записи сюда
        не попадёт."""
        folders = self._folders()
        try:
            records = {r['id'] for r in self.db.all('SELECT id FROM record')}
        except Exception:
            log.exception('папки без записи: записи не прочитались, ничего не удаляю')
            return
        for folder in folders:
            if int(folder.name) in records:
                continue
            try:
                self._remove_folder(folder)
            except OSError as e:
                log.error('не удалить папку %s: %s', folder, e)
