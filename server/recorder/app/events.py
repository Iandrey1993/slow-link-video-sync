"""События страницы на сервере: Server-Sent Events для телефона и Home (BR-33, ADR-15)."""
import asyncio
import json
import logging

from . import disk
from .config import Config
from .db import Db
from .streamers import list_streamers

log = logging.getLogger(__name__)

ON_AIR = ('LIVE', 'PRIVATE')


def sse(name: str, data) -> str:
    return f'event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n'


def _gb(size: int) -> float:
    """Точность страницы: ГБ с двумя знаками."""
    return round(size / disk.GIB, 2)


def disk_dto(cfg: Config, db: Db) -> dict:
    return {**disk.usage(cfg.segments_dir), 'min_free_gb': disk.min_free_gb(db)}


def _disk_view(d: dict) -> dict:
    return {**d, **{k: _gb(d[k]) for k in ('total', 'used', 'free')}}


def _streamers_view(streamers: list[dict]) -> list[dict]:
    """То, что видно на странице: у каналов в эфире вместо времени зелёная точка, объём — с точностью 0,01 ГБ."""
    view = []
    for st in streamers:
        channels = []
        for ch in st['channels']:
            shown = dict(ch)
            if ch['live_state'] in ON_AIR:
                shown['last_live_at'] = None
            if ch['capture']:
                shown['capture'] = {**ch['capture'], 'bytes': _gb(ch['capture']['bytes'])}
            channels.append(shown)
        online = any(ch['live_state'] in ON_AIR or ch['capture'] for ch in st['channels'])
        view.append({**st, 'channels': channels, 'pending_bytes': _gb(st['pending_bytes']),
                     'last_live_at': None if online else st['last_live_at']})
    return view


class Feed:
    """Одно соединение: что в него отправлено и что ждёт отправки. Не успевает читать — ждёт только последнее."""

    def __init__(self):
        self.sent: dict[str, object] = {}
        self.pending: dict[str, object] = {}
        self.ready = asyncio.Event()

    def changes(self, streamers: list[dict], disk_data: dict) -> list[tuple[str, object]]:
        """События, которых не хватает получателю. Они запоминаются как отправленные."""
        result = []
        for name, data, view in (('streamers', streamers, _streamers_view(streamers)), ('disk', disk_data, _disk_view(disk_data))):
            if name not in self.sent or self.sent[name] != view:
                self.sent[name] = view
                result.append((name, data))
        return result

    def offer(self, streamers: list[dict], disk_data: dict):
        for name, data in self.changes(streamers, disk_data):
            self.pending[name] = data
            self.ready.set()


class Events:
    def __init__(self, cfg: Config, db: Db):
        self.cfg = cfg
        self.db = db
        self._feeds: set[Feed] = set()
        self._ticker: asyncio.Task | None = None

    @property
    def connections(self) -> int:
        return len(self._feeds)

    def collect(self) -> tuple[list[dict], dict]:
        return list_streamers(self.db), disk_dto(self.cfg, self.db)

    async def _collect(self):
        """Данные страниц или None: собрать не удалось, следующая попытка — через EVENTS_INTERVAL."""
        try:
            return await asyncio.to_thread(self.collect)
        except Exception:
            log.exception('события страницы: данные не собрались')
            return None

    async def _tick(self):
        """Пока есть соединения, данные собираются один раз для всех."""
        while True:
            await asyncio.sleep(self.cfg.events_interval)
            data = await self._collect()
            if data is not None:
                for feed in list(self._feeds):
                    feed.offer(*data)

    async def stream(self):
        """События одного соединения, пока получатель его не закроет."""
        loop = asyncio.get_running_loop()
        feed = Feed()
        try:
            data = await self._collect()
            if data is not None:
                feed.offer(*data)
            self._feeds.add(feed)
            if self._ticker is None or self._ticker.done():
                self._ticker = asyncio.create_task(self._tick())
            next_ping = loop.time() + self.cfg.events_ping_interval
            while True:
                while feed.pending:
                    name = next(iter(feed.pending))
                    yield sse(name, feed.pending.pop(name))
                feed.ready.clear()
                left = next_ping - loop.time()
                if left > 0:
                    try:
                        await asyncio.wait_for(feed.ready.wait(), left)
                        continue
                    except asyncio.TimeoutError:
                        pass
                next_ping = loop.time() + self.cfg.events_ping_interval
                yield sse('ping', {})
        finally:
            self._feeds.discard(feed)
            if not self._feeds and self._ticker is not None:
                self._ticker.cancel()
                self._ticker = None
