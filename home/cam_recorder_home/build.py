"""Сборка видео: забирает у Recorder задания, хранит их в home.db и собирает MP4 по одному (BR-20, BR-21, ADR-13).

Сохранённое задание выполняется без сервера и без загрузчиков: всё нужное — в его строке и в файлах на диске.
"""
import base64
import json
import logging
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

from . import problems as P
from .config import Config
from .db import HomeDb
from .paths import TEMP, download_dir_of, work_dir
from .server import Server, ServerError
from .sync import SERVER_ERRORS, server_problem

log = logging.getLogger(__name__)

MAIN_TRACKS = ('video', 'av')
TYPES = ('build', 'last', 'clean')


class BuildError(Exception):
    """Задание не собралось: попытка засчитывается."""


class Later(Exception):
    """Папка недоступна или занята: попытка не считается, задание повторит следующий запуск."""


def safe_name(name: str) -> str:
    """Знаки, которые Windows не разрешает в именах, — на `_` (BR-20)."""
    return re.sub(r'[\\/:*?"<>|]', '_', name)


def local_time(utc: str) -> datetime:
    return datetime.fromisoformat(utc.replace('Z', '+00:00')).astimezone()


class Builder(threading.Thread):
    def __init__(self, cfg: Config, db: HomeDb, server: Server, problems: P.Problems, run=subprocess.run):
        super().__init__(name='build', daemon=True)
        self.cfg = cfg
        self.db = db
        self.server = server
        self.problems = problems
        self.ffmpeg_run = run
        self.stop_event = threading.Event()
        self._running = threading.Lock()

    # ------------------------------------------------------------------ запуск по таймеру

    def run(self):
        try:
            self.reset_attempts()
        except Exception:
            log.exception('сборка: попытки не обнулились')
        while not self.stop_event.is_set():
            try:
                self.run_pass()
            except Exception:
                log.exception('сборка видео упала')
            self.stop_event.wait(self.cfg.build_interval)

    def stop(self):
        self.stop_event.set()

    def reset_attempts(self):
        """При старте программы отложенные задания снова можно пробовать."""
        self.db.run('UPDATE build_task SET failed_attempts = 0 WHERE build = 0')

    def run_pass(self) -> bool:
        """Один запуск. False — предыдущий ещё идёт или папка не выбрана."""
        if not self.cfg.download_dir or not self._running.acquire(blocking=False):
            return False
        try:
            if not self.server.down.is_set():
                self.fetch()
            taken: set[int] = set()
            while not self.stop_event.is_set():
                row = self._next(taken)
                if row is None:
                    break
                taken.add(row['id'])
                self._build(row)
            self._close_records()
            return True
        finally:
            self._running.release()

    def _next(self, taken: set[int]) -> dict | None:
        rows = self.db.all("SELECT * FROM build_task WHERE type IN ('build', 'last') AND build = 0 AND failed_attempts < ? "
                           'ORDER BY id', self.cfg.build_attempts)
        return next((r for r in rows if r['id'] not in taken), None)

    # ------------------------------------------------------------------ новые задания

    def fetch(self):
        """Забрать задания после последнего сохранённого. Тем же запросом Recorder удаляет прежние."""
        after = self.db.one('SELECT last_task_id FROM setting WHERE id = 1')['last_task_id']
        try:
            data = self.server.json('GET', '/v1/build/tasks', params={'after': after, 'limit': self.cfg.build_tasks_limit})
        except ServerError as e:
            if e.status == 409 and e.body.get('code') == 'TASKS_RESET':
                # Базу Recorder создали заново: следующий запуск начнёт с первого задания.
                self.db.run('UPDATE setting SET last_task_id = 0 WHERE id = 1')
                return
            log.error('задания на сборку: сервер ответил %s', e)
            server_problem(self.problems, self.server, e)
            return
        except SERVER_ERRORS as e:
            log.error('задания на сборку не получены: %s', e)
            server_problem(self.problems, self.server, e)
            return
        try:
            self._save(data['tasks'])
        except Exception:
            log.exception('задания на сборку не сохранены')

    def _save(self, tasks: list[dict]):
        if not tasks:
            return
        with self.db.transaction():
            for t in tasks:
                if t['type'] not in TYPES or not isinstance(t['segments'], list) or not isinstance(t['init'], dict):
                    raise ValueError(f'непонятное задание {t.get("id")}')
                folder = work_dir(self.cfg.download_dir, t['streamer_temp_path_id'], t['record_id'])
                self.db.run('INSERT INTO build_task (record_id, type, streamer_name, site, streamer_temp_path_id, work_dir, '
                            'init, segments) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                            t['record_id'], t['type'], t['streamer_name'], t['site'], t['streamer_temp_path_id'], str(folder),
                            json.dumps(t['init']), json.dumps(t['segments']))
            self.db.run('UPDATE setting SET last_task_id = ? WHERE id = 1', max(t['id'] for t in tasks))

    # ------------------------------------------------------------------ одно задание

    def _build(self, row: dict):
        try:
            self._build_task(row)
        except Later as e:
            log.error('сборка отложена: %s', e)
            self.problems.set(P.ASSEMBLE, str(e), of=row['id'])
        except Exception as e:
            self._failed(row, e)

    def _failed(self, row: dict, e: Exception):
        """Записать ошибку. Остальные задания собираются дальше."""
        log.error('сборка задания %s (запись %s): %s', row['id'], row['record_id'], e,
                  exc_info=None if isinstance(e, BuildError) else e)
        attempts = row['failed_attempts'] + 1
        try:
            self.db.run('UPDATE build_task SET failed_attempts = ?, error = ? WHERE id = ?', attempts, str(e), row['id'])
            saved = self.db.one('SELECT output FROM build_task WHERE id = ?', row['id'])
        except Exception:
            log.exception('ошибка сборки не записана')
            return
        if attempts >= self.cfg.build_attempts:
            name = Path(saved['output']).stem if saved and saved['output'] else row['streamer_name']
            self.problems.set(P.ASSEMBLE, name, of=row['id'])

    def _build_task(self, row: dict):
        folder = Path(row['work_dir'])
        segments = json.loads(row['segments'])
        if not download_dir_of(folder).is_dir():
            raise Later(f'папка {download_dir_of(folder)} недоступна')
        self.problems.clear_of(P.ASSEMBLE, row['id'])
        present = []
        for s in segments:
            if self._file(folder, s).is_file():
                present.append(s)
            else:
                log.error('сборка задания %s: нет файла %s', row['id'], self._file(folder, s))
        if any(s['track'] in MAIN_TRACKS for s in present):
            output = Path(row['output']) if row['output'] else self._choose_output(row, segments)
            if not output.is_file():
                self._make_video(folder, json.loads(row['init']), present, output)
                self.problems.clear_of(P.ASSEMBLE, row['id'])
        for s in segments:
            self._file(folder, s).unlink(missing_ok=True)
        self.db.run('UPDATE build_task SET build = 1 WHERE id = ?', row['id'])

    @staticmethod
    def _file(folder: Path, s: dict) -> Path:
        return folder / s['track'] / f'{s["seq"]}.{s["ext"]}'

    # ------------------------------------------------------------------ путь к MP4

    def _choose_output(self, row: dict, segments: list[dict]) -> Path:
        others = [Path(r['output']) for r in self.db.all('SELECT output FROM build_task WHERE id != ? AND output IS NOT NULL',
                                                         row['id'])]
        folder = self._streamer_folder(row)
        times = [local_time(s['created_at']) for s in segments if s['track'] in MAIN_TRACKS]
        first, last = min(times), max(times)
        site = safe_name(row['site'].lower())
        base = f'{first:%d.%m.%y %H.%M.%S} - {last:%H.%M.%S}' + (f' {site}' if site else '')
        path, n = folder / f'{base}.mp4', 1
        while path.exists() or path in others:
            n += 1
            path = folder / f'{base} ({n}).mp4'
        self.db.run('UPDATE build_task SET output = ? WHERE id = ?', str(path), row['id'])
        return path

    def _streamer_folder(self, row: dict) -> Path:
        """Папка готовых MP4. Каналы дописываются к имени через пробел, поэтому папка с прежним именем — та, с имени
        которой полное имя начинается, а дальше идёт пробел. Она переименовывается, если в ней нет незаконченного."""
        root = Path(self.cfg.download_dir).absolute()
        full = safe_name(row['streamer_name'])
        try:
            names = [p.name for p in root.iterdir() if (full == p.name or full.startswith(p.name + ' ')) and p.is_dir()]
        except OSError as e:
            raise Later(f'папка {root} недоступна: {e}') from e
        if not names:
            return root / full
        current = root / max(names, key=len)
        if current.name == full:
            return current
        waiting = self.db.all('SELECT output FROM build_task WHERE id != ? AND build = 0 AND output IS NOT NULL', row['id'])
        if any(Path(r['output']).parent == current for r in waiting):
            return current
        try:
            current.rename(root / full)
        except OSError as e:
            raise Later(f'папка {current} не переименовалась') from e
        return root / full

    # ------------------------------------------------------------------ плейлисты и FFmpeg

    def _make_video(self, folder: Path, init: dict, present: list[dict], output: Path):
        playlists: dict[str, Path] = {}
        for track in ('av', 'video', 'audio'):
            files = sorted((s for s in present if s['track'] == track), key=lambda s: s['seq'])
            if not files:
                continue
            fmp4 = any(s['ext'] == 'm4s' for s in files)
            if fmp4 and track not in init:
                if track == 'audio':
                    continue                    # видео без звука
                raise BuildError(f'нет начального файла дорожки {track}')
            try:
                if fmp4:
                    (folder / track / 'init.mp4').write_bytes(base64.b64decode(init[track]))
                playlists[track] = folder / track / 'build.m3u8'
                playlists[track].write_text(self._playlist(files, fmp4), encoding='utf-8')
            except (OSError, ValueError) as e:
                raise BuildError(f'плейлист дорожки {track}: {e}') from e
        self._ffmpeg(playlists, output)

    @staticmethod
    def _playlist(files: list[dict], fmp4: bool) -> str:
        target = max(1, *(int(float(s['duration'])) + 1 for s in files))
        lines = ['#EXTM3U', '#EXT-X-VERSION:7', f'#EXT-X-TARGETDURATION:{target}', '#EXT-X-MEDIA-SEQUENCE:0']
        if fmp4:
            lines.append('#EXT-X-MAP:URI="init.mp4"')
        previous = None
        for s in files:
            if s['after_pause'] or (previous is not None and s['seq'] != previous + 1):
                lines.append('#EXT-X-DISCONTINUITY')
            previous = s['seq']
            lines += [f'#EXTINF:{float(s["duration"]):.3f},', f'{s["seq"]}.{s["ext"]}']
        return '\n'.join([*lines, '#EXT-X-ENDLIST']) + '\n'

    def _ffmpeg(self, playlists: dict[str, Path], output: Path):
        """Сборка без перекодирования во временный файл рядом с готовым. Видео и звук совмещаются по меткам времени."""
        cmd = [self.cfg.ffmpeg, '-y', '-loglevel', 'error']
        maps = []
        for n, (track, index) in enumerate(playlists.items()):
            cmd += ['-allowed_extensions', 'ALL', '-i', str(index)]
            # Только видео и звук: служебные дорожки сайтов (у Twitch — метаданные ID3) в mp4 не кладутся.
            for kind in {'av': 'va', 'video': 'v', 'audio': 'a'}[track]:
                maps += ['-map', f'{n}:{kind}?']
        tmp = output.with_name(output.stem + '.part.mp4')
        cmd += [*maps, '-dn', '-sn', '-c', 'copy', str(tmp)]
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            flags = subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0
            res = self.ffmpeg_run(cmd, capture_output=True, text=True, timeout=3600, creationflags=flags)
            if res.returncode != 0 or not tmp.is_file():
                raise BuildError(f'ffmpeg: {(res.stderr or "").strip()[-500:] or res.returncode}')
            tmp.replace(output)
        except (OSError, subprocess.SubprocessError) as e:
            raise BuildError(str(e)) from e
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError as e:
                log.error('не удалить %s: %s', tmp, e)

    # ------------------------------------------------------------------ закрыть завершённые записи

    def _close_records(self):
        """Запись закончена и всё её собрано — рабочая папка удаляется целиком, потом строки её заданий."""
        groups: dict[str, list[dict]] = {}
        for r in self.db.all('SELECT id, type, build, work_dir FROM build_task ORDER BY id'):
            groups.setdefault(r['work_dir'], []).append(r)
        for path, rows in groups.items():
            if not any(r['type'] in ('last', 'clean') for r in rows):
                continue
            if any(r['type'] != 'clean' and not r['build'] for r in rows):
                continue
            try:
                self._remove(Path(path))
            except OSError as e:
                log.error('рабочая папка %s не удалена: %s', path, e)
                continue
            for r in rows:
                self.db.run('DELETE FROM build_task WHERE id = ?', r['id'])
                self.problems.clear_of(P.ASSEMBLE, r['id'])

    @staticmethod
    def _remove(folder: Path):
        if not download_dir_of(folder).is_dir():
            raise FileNotFoundError(f'папка {download_dir_of(folder)} недоступна')
        if folder.parents[1].name != TEMP:
            raise OSError(f'{folder} — не рабочая папка')
        if folder.exists():
            shutil.rmtree(folder)
