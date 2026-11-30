"""События страницы на ПК: пересылает события Recorder и добавляет свои (BR-33, ADR-15)."""
import asyncio
import json
import logging
import os
import threading
from pathlib import Path

from . import problems as P
from .config import Config
from .paths import TEMP
from .server import CertMismatch, NotConfigured, Server, ServerUnavailable
from .sync import Syncer, server_ok, server_problem

log = logging.getLogger(__name__)

COUNT_INTERVAL = 5          # пауза между подсчётами сегментов на диске
GIB = 1024 ** 3


def sse(name: str, data) -> str:
    return f'event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n'


def parse_sse(lines):
    """Строки потока → (имя события, данные). Непонятные данные пропускаются."""
    name, data = None, []
    for line in lines:
        if line.startswith('event:'):
            name = line[6:].strip()
        elif line.startswith('data:'):
            data.append(line[5:].strip())
        elif not line:
            if name and data:
                try:
                    yield name, json.loads('\n'.join(data))
                except ValueError:
                    log.error('событие %s не разобралось', name)
            name, data = None, []


class Page:
    """Открытая страница. Не успевает читать — ждёт только последнее состояние каждого события."""

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self.ready = asyncio.Event()
        self.lock = threading.Lock()
        self.pending: dict[str, object] = {}
        self.sent: dict[str, object] = {}

    def send(self, name: str, data):
        with self.lock:
            self.pending[name] = data
        try:
            self.loop.call_soon_threadsafe(self.ready.set)
        except RuntimeError:
            pass                # цикл событий уже остановлен

    def take(self) -> list[tuple[str, object]]:
        with self.lock:
            items, self.pending = list(self.pending.items()), {}
            return items


class Session:
    """Работа, пока открыта хотя бы одна страница: соединение с Recorder, сравнения и подсчёт объёма."""

    def __init__(self):
        self.stop = threading.Event()
        self.close_stream = lambda: None


class PageEvents:
    def __init__(self, cfg: Config, server: Server, problems: P.Problems, syncer: Syncer, build_revision: str | None):
        self.cfg = cfg
        self.server = server
        self.problems = problems
        self.syncer = syncer
        self.build_revision = build_revision
        self.session: Session | None = None
        self.streamers: list[dict] | None = None        # последние данные Recorder
        self.disk: dict | None = None
        self._pages: set = set()
        self._lock = threading.RLock()
        self._counts: tuple[Path, dict[str, dict]] | None = None

    # ------------------------------------------------------------------ страницы

    def open(self, page):
        """Страница подключилась: сразу state и то, что уже пришло от Recorder. Первая открывает соединение с ним."""
        with self._lock:
            self._pages.add(page)
            self._send_state(page, self._state())
            if self.streamers is not None:
                self._send_streamers(page, self._with_local())
            if self.disk is not None:
                page.send('disk', self.disk)
            if self.session is None:
                self.session = Session()
                for name, work in (('recorder', self._read_recorder), ('ticks', self._tick_loop), ('counts', self._count_loop)):
                    threading.Thread(target=work, args=(self.session,), name=f'page-{name}', daemon=True).start()

    def close(self, page):
        """Страница закрыта. Последняя — закрывает соединение с Recorder и останавливает подсчёт."""
        with self._lock:
            self._pages.discard(page)
            if self._pages or self.session is None:
                return
            session, self.session = self.session, None
            self.streamers = self.disk = None
            session.stop.set()
        session.close_stream()

    def stop(self):
        with self._lock:
            pages = list(self._pages)
        for page in pages:
            self.close(page)

    async def stream(self):
        """События одной страницы, пока она их читает."""
        loop = asyncio.get_running_loop()
        page = Page(loop)
        await asyncio.to_thread(self.open, page)
        try:
            next_ping = loop.time() + self.cfg.events_ping_interval
            while True:
                page.ready.clear()
                for name, data in page.take():
                    yield sse(name, data)
                left = next_ping - loop.time()
                if left > 0:
                    try:
                        await asyncio.wait_for(page.ready.wait(), left)
                        continue
                    except asyncio.TimeoutError:
                        pass
                next_ping = loop.time() + self.cfg.events_ping_interval
                yield sse('ping', {})
        finally:
            self.close(page)

    # ------------------------------------------------------------------ соединение с Recorder

    def _read_recorder(self, session: Session):
        while not session.stop.is_set():
            if self.server.down.is_set():
                session.stop.wait(0.1)
                continue
            try:
                again = self._read_once(session)
            except Exception:
                log.exception('события Recorder')
                again = False
            if not again:
                session.stop.wait(self.cfg.server_probe_interval)

    def _read_once(self, session: Session) -> bool:
        """Одно соединение. True — открыть снова сразу: поток оборвался или сервер недоступен и его уже ждут."""
        got = False
        try:
            with self.server.events(self.cfg.events_timeout) as r:
                if r.status_code != 200:
                    if r.status_code == 401:
                        self.problems.set(P.TOKEN)
                    return False
                server_ok(self.problems)
                session.close_stream = lambda: self.server.abort(r)
                if session.stop.is_set():
                    return False
                for name, data in parse_sse(r.iter_lines()):
                    if session.stop.is_set():
                        return False
                    got = True
                    self._from_recorder(session, name, data)
        except ServerUnavailable as e:
            server_problem(self.problems, self.server, e)
            return not isinstance(e, NotConfigured)
        except CertMismatch as e:
            server_problem(self.problems, self.server, e)
            return False
        except Exception as e:
            if not session.stop.is_set():
                log.error('соединение с Recorder потеряно: %s', e)
        return got

    def _from_recorder(self, session: Session, name: str, data):
        with self._lock:
            if self.session is not session:
                return
            if name == 'streamers':
                self.streamers = data
                full = self._with_local()
                for page in self._pages:
                    self._send_streamers(page, full)
            elif name == 'disk':
                self.disk = data
                for page in self._pages:
                    page.send('disk', data)

    # ------------------------------------------------------------------ изменения Home

    def _tick_loop(self, session: Session):
        while not session.stop.wait(self.cfg.events_interval):
            try:
                self.tick()
            except Exception:
                log.exception('события страницы: сравнение упало')

    def tick(self):
        """Сравнить state и объём «на ПК» с отправленным каждой странице."""
        state = self._state()
        with self._lock:
            full = self._with_local() if self.streamers is not None else None
            shown = self._local_view(full) if full is not None else None
            for page in self._pages:
                if page.sent.get('state') != state:
                    self._send_state(page, state)
                if full is not None and page.sent.get('local') != shown:
                    self._send_streamers(page, full)

    def _state(self) -> dict:
        return {
            'problems': self.problems.list(),
            'download_dir': str(self.cfg.download_dir) if self.cfg.download_dir else None,
            'speed': self.syncer.speed(),
            'build_revision': self.build_revision,
        }

    @staticmethod
    def _send_state(page, state: dict):
        page.sent['state'] = state
        page.send('state', state)

    def _send_streamers(self, page, full: list[dict]):
        page.sent['local'] = self._local_view(full)
        page.send('streamers', full)

    @staticmethod
    def _local_view(full: list[dict]) -> dict:
        """Видимая часть local: объём с точностью 0,01 ГБ."""
        return {st['id']: None if st['local']['bytes'] is None else round(st['local']['bytes'] / GIB, 2) for st in full}

    def _with_local(self) -> list[dict]:
        return [{**st, 'local': self.local(st['temp_path_id'])} for st in self.streamers]

    # ------------------------------------------------------------------ объём «на ПК»

    def local(self, temp_path_id: str) -> dict:
        """Последний подсчёт. Папки нет — нули, выбранную папку ещё не считали — null."""
        directory, counts = self.cfg.download_dir, self._counts
        if directory is None:
            return {'segments': 0, 'bytes': 0}
        if counts is None or counts[0] != directory:
            return {'segments': None, 'bytes': None}
        return dict(counts[1].get(temp_path_id, {'segments': 0, 'bytes': 0}))

    def _count_loop(self, session: Session):
        while not session.stop.is_set():
            try:
                self.count()
            except Exception:
                log.exception('подсчёт сегментов на ПК не удался')
            session.stop.wait(COUNT_INTERVAL)

    def count(self):
        """Сколько сегментов и байт лежит в рабочих папках каждого стримера."""
        directory = self.cfg.download_dir
        if directory is None:
            return
        result: dict[str, dict] = {}
        root = directory / TEMP
        for entry in (list(os.scandir(root)) if root.is_dir() else []):
            if not entry.is_dir():
                continue
            info = result[entry.name] = {'segments': 0, 'bytes': 0}
            for folder, _dirs, files in os.walk(entry.path):
                for name in files:
                    if name.endswith(('.ts', '.m4s')):
                        try:
                            info['bytes'] += os.stat(os.path.join(folder, name)).st_size
                            info['segments'] += 1
                        except OSError:
                            pass                # файл собрали и удалили прямо сейчас
        self._counts = (directory, result)

