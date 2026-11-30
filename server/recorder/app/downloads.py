"""Скачивание сегментов с сайта: общий пул загрузчиков, у каждой записи свой стек (ADR-14)."""
import asyncio
import logging
import time
from dataclasses import dataclass, field

import httpx

from .config import Config
from .db import Db, now

log = logging.getLogger(__name__)

SEGMENT, INIT = 'segment', 'init'


@dataclass(eq=False)
class Task:
    """Задание на скачивание с сайта. added_at — по монотонным часам: от него считается срок задания."""
    kind: str
    record_id: int
    track: str
    url: str
    added_at: float
    seq: int | None = None
    ext: str | None = None
    duration: float = 0.0
    height: int | None = None
    init_file: str | None = None
    after_pause: bool = False

    @property
    def file_name(self) -> str:
        return self.init_file if self.kind == INIT else f'{self.seq}.{self.ext}'


@dataclass
class RecordMemory:
    """Списки записи в памяти. После перезапуска они пустые."""
    stack: list[Task] = field(default_factory=list)             # новые сверху, верх — конец списка
    loads: set[Task] = field(default_factory=set)               # качаются сейчас
    issued: int = 0                                             # наибольший выданный номер записи
    read: dict[str, int] = field(default_factory=dict)          # дорожка → наибольший номер из плейлиста
    inits: dict[str, list[tuple[str, str]]] = field(default_factory=dict)   # дорожка → (адрес, имя), последний в конце
    last_new: dict[str, float] = field(default_factory=dict)    # дорожка → время последнего успешного сегмента


class Downloader:
    """Загрузчик — задача asyncio на одно задание; одновременно их не больше SITE_CONNECTIONS."""

    def __init__(self, cfg: Config, db: Db, http: httpx.AsyncClient, clock=time.monotonic):
        self.cfg = cfg
        self.db = db
        self.http = http
        self.clock = clock
        self.records: dict[int, RecordMemory] = {}
        self.started = False
        self._running: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ пул

    def start(self):
        self.started = True
        self.kick()

    async def stop(self):
        self.started = False
        for t in list(self._running):
            t.cancel()
        await asyncio.gather(*self._running, return_exceptions=True)

    def kick(self):
        """Свободные загрузчики берут задания."""
        while self.started and (task := self.take()):
            t = asyncio.create_task(self.process(task))
            self._running.add(t)
            t.add_done_callback(self._running.discard)

    # ------------------------------------------------------------------ стеки записей

    def open(self, rid: int) -> RecordMemory:
        """Стек записи: от начала записи до её завершения, в том числе на паузе."""
        return self.records.setdefault(rid, RecordMemory())

    def push(self, rid: int, segments: list[Task], inits: list[Task]):
        """Новые номера ложатся сверху, начальный файл — на самый верх."""
        memory = self.open(rid)
        memory.stack += segments
        memory.stack += inits
        memory.issued = max([memory.issued, *(t.seq for t in segments)])
        self.kick()

    def queued(self, rid: int, track: str, init_file: str) -> bool:
        """Начальный файл уже стоит в стеке или качается."""
        memory = self.open(rid)
        return any(t.kind == INIT and t.track == track and t.init_file == init_file
                   for tasks in (memory.stack, memory.loads) for t in tasks)

    def discard(self, rid: int):
        """Выбросить стек, начатые загрузки закончатся сами."""
        if rid in self.records:
            self.records[rid].stack.clear()

    def settle(self, rid: int):
        """Стек завершённой записи, который опустел и ничего не качает, удаляется: его доля достаётся остальным."""
        memory = self.records.get(rid)
        if memory is None or memory.stack or memory.loads:
            return
        row = self.db.one('SELECT status FROM record WHERE id = ?', rid)
        if row is None or row['status'] == 'FINISHED':
            del self.records[rid]
            self.kick()

    def drop(self, rid: int):
        """Запись удалена — вместе с ней её стек."""
        self.records.pop(rid, None)
        self.kick()

    def share(self) -> int:
        """Сколько загрузок может занять одна запись."""
        return max(1, self.cfg.site_connections // max(1, len(self.records)))

    def take(self) -> Task | None:
        """Верхнее задание записи с непустым стеком, у которой загрузок меньше её доли. Подходят несколько — той,
        у которой загрузок меньше."""
        if sum(len(m.loads) for m in self.records.values()) >= self.cfg.site_connections:
            return None
        share = self.share()
        ready = [m for m in self.records.values() if m.stack and len(m.loads) < share]
        if not ready:
            return None
        memory = min(ready, key=lambda m: len(m.loads))
        task = memory.stack.pop()
        memory.loads.add(task)
        return task

    # ------------------------------------------------------------------ одно задание

    def _left(self, task: Task) -> float:
        """Сколько заданию осталось жить."""
        return self.cfg.site_task_max_age - (self.clock() - task.added_at)

    async def process(self, task: Task):
        try:
            if self._left(task) < 0 or not self.db.one('SELECT id FROM record WHERE id = ?', task.record_id):
                return
            size = await self._download(task)
            if size is not None and task.kind == SEGMENT:
                self._save(task, size)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('скачивание с сайта упало: запись %s, %s/%s', task.record_id, task.track, task.file_name)
        finally:
            memory = self.records.get(task.record_id)
            if memory is not None:
                memory.loads.discard(task)
                self.settle(task.record_id)
            self.kick()

    async def _download(self, task: Task) -> int | None:
        """Файл целиком или None: попытки или срок задания закончились."""
        path = self.cfg.segments_dir / str(task.record_id) / task.track / task.file_name
        part = path.with_name(path.name + '.part')
        attempts = self.cfg.site_init_attempts if task.kind == INIT else self.cfg.site_segment_attempts
        reason = ''
        try:
            for _ in range(attempts):
                if self._left(task) < 0:
                    reason = 'вышел срок задания'
                    break
                try:
                    await self._attempt(task, part)
                    part.replace(path)
                    return path.stat().st_size
                except Exception as e:
                    reason = f'{type(e).__name__} {e}'.strip()
                    part.unlink(missing_ok=True)
        finally:
            part.unlink(missing_ok=True)
        log.error('не скачано с сайта: запись %s, %s/%s: %s', task.record_id, task.track, task.file_name, reason)
        return None

    async def _attempt(self, task: Task, part):
        """Одна попытка. Время ограничивает только httpx: соединение, отправка запроса и каждая порция данных — не
        дольше SITE_SEGMENT_TIMEOUT. Срок задания проверяется после каждой порции, запрос снаружи не обрывается (ADR-14)."""
        part.parent.mkdir(parents=True, exist_ok=True)
        request = self.http.build_request('GET', task.url, timeout=self.cfg.site_segment_timeout)
        response = await self.http.send(request, stream=True, follow_redirects=True)
        try:
            response.raise_for_status()
            with open(part, 'wb') as f:
                async for chunk in response.aiter_bytes():      # порции — как пришли
                    if self._left(task) < 0:
                        raise TimeoutError('вышел срок задания')
                    f.write(chunk)
        finally:
            await response.aclose()

    def _save(self, task: Task, size: int):
        """Строка сегмента. Запись ещё есть: она удаляется позже, чем заканчивается срок задания."""
        created = now()
        with self.db.transaction():
            self.db.run('INSERT INTO segment (record_id, track, seq, ext, duration, size, height, created_at, '
                        'after_pause, init_file) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING',
                        task.record_id, task.track, task.seq, task.ext, task.duration, size, task.height or 0, created,
                        int(task.after_pause), task.init_file)
            self.db.run('UPDATE channel SET last_live_at = ? WHERE id = (SELECT channel_id FROM record WHERE id = ?)',
                        created, task.record_id)
        memory = self.records.get(task.record_id)
        if memory is not None:
            memory.last_new[task.track] = self.clock()
