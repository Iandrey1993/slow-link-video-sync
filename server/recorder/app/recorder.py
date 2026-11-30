"""Слежение за стримами и переходы захвата (BR-04 — BR-08, BR-11, BR-25, BR-26, BR-30).

У каждого стримера своя задача asyncio. В каждый момент она делает одно из трёх:
захвата нет — проверяет каналы по расписанию (BR-04); идёт захват на одном канале — пишет его видеопоток (capture.py);
запись на паузе — проверяет каналы раз в PRIVATE_CHECK_INTERVAL (BR-26).
Переход на другой канал — одно правило для всех случаев (BR-30): спросить каналы по порядку, с main,
сразу перейти на первый открытый и SWITCH_DELAY проверять, появились ли в его плейлистах сегменты.
"""
import asyncio
import logging
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path

from . import cookies as cookies_mod
from . import disk, sites
from .build_tasks import BuildTasks
from .capture import EMPTY, ENDED, MAIN, PRIVATE, STOP, Capture, is_open
from .cleanup import clean_files
from .config import Config
from .db import Db, now
from .downloads import Downloader
from .playlists import Playlists

log = logging.getLogger(__name__)

RECORDING, PAUSED, FINISHED = 'RECORDING', 'PAUSED', 'FINISHED'
BROADCAST_ENDED, RECORDING_DISABLED, DISK_FULL, SERVICE_RESTARTED, SWITCHED = (
    'BROADCAST_ENDED', 'RECORDING_DISABLED', 'DISK_FULL', 'SERVICE_RESTARTED', 'SWITCHED')

CRASH_PAUSE = 60        # через сколько перезапускается упавшая задача стримера


class Recorder:
    def __init__(self, cfg: Config, db: Db, downloads: Downloader, playlists: Playlists, clock=time.monotonic):
        self.cfg = cfg
        self.db = db
        self.downloads = downloads
        self.playlists = playlists
        self.clock = clock
        self.build_tasks = BuildTasks(cfg, db)
        self.nap = asyncio.sleep
        self.tasks: dict[int, asyncio.Task] = {}            # стример → его задача
        self._side: dict[asyncio.Task, int] = {}            # отдельные проверки каналов → стример
        self._loops: list[asyncio.Task] = []
        self._wake: dict[int, asyncio.Event] = {}
        self._main_now: dict[int, asyncio.Event] = {}
        self._blocked: set[int] = set()                     # стримеров удаляют: новых проверок не запускать
        self._capture_lock = asyncio.Lock()
        self._ladder: dict[int, int] = {}                   # стример → сколько проверок подряд его нигде нет (BR-04)

    # ------------------------------------------------------------ запуск и остановка

    async def start(self):
        # Перезапуск прерывает идущие записи: стеки пропали вместе с памятью (BR-09).
        self.db.run('UPDATE record SET status = ?, finish_reason = ?, finished_at = ?, media_url = NULL '
                    'WHERE status IN (?, ?)', FINISHED, SERVICE_RESTARTED, now(), RECORDING, PAUSED)
        # Стрим проверяется у всех каналов, включён «Захват» или нет (BR-04).
        for st in self.db.all('SELECT id FROM streamer'):
            self.ensure(st['id'])
        self.downloads.start()
        self._loops = [asyncio.create_task(self.build_loop()), asyncio.create_task(self.cleanup_loop())]

    async def stop_all(self):
        tasks = [*self.tasks.values(), *self._side, *self._loops]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
        await self.downloads.stop()

    def ensure(self, sid: int):
        """Запускает задачу стримера или будит её: каналы проверяются сразу (BR-04, BR-05)."""
        if sid in self._blocked:
            return
        task = self.tasks.get(sid)
        if task and not task.done():
            self._wake.setdefault(sid, asyncio.Event()).set()
            return
        self._wake[sid] = asyncio.Event()
        self._main_now[sid] = asyncio.Event()
        self.tasks[sid] = asyncio.create_task(self._worker(sid), name=f'streamer-{sid}')

    async def stop(self, sid: int, reason: str | None = RECORDING_DISABLED):
        """Останавливает задачу стримера и отдельные проверки его каналов, дожидается их конца. Идущая запись или запись
        на паузе завершается с причиной reason, None — остаётся как есть."""
        task = self.tasks.pop(sid, None)
        self._wake.pop(sid, None)
        self._main_now.pop(sid, None)
        waiting = [t for t, owner in self._side.items() if owner == sid] + ([task] if task else [])
        for t in waiting:
            t.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)
        if reason:
            for rec in self.active_records(sid):
                self.finish(rec['id'], rec['channel_id'], reason)

    @asynccontextmanager
    async def stopped(self, ids: list[int]):
        """Захват и проверки стримеров остановлены, новые не запускаются, пока блок не закончится."""
        self._blocked |= set(ids)
        try:
            for sid in ids:
                await self.stop(sid, reason=None)
            yield
        finally:
            self._blocked -= set(ids)

    async def set_capture(self, ids: list[int], enabled: bool) -> int | None:
        """Меняет захват у списка. Если один из стримеров удалён, возвращает None. У кого захват уже включён, повторное
        включение ничего не делает."""
        ids = list(dict.fromkeys(ids))
        async with self._capture_lock:
            streamers = {row['id']: row['record_enabled'] for row in self.db.all('SELECT id, record_enabled FROM streamer')}
            if not streamers.keys() >= set(ids):
                return None
            if enabled:
                ids = [sid for sid in ids if not streamers[sid]]
            updated = self.db.run_many('UPDATE streamer SET record_enabled = ? WHERE id = ?',
                                       [(int(enabled), sid) for sid in ids])
            for sid in ids:
                if not enabled:
                    await self.stop(sid)
                if self._streamer(sid) is not None:
                    self.ensure(sid)
            return updated

    def check_channel_now(self, channel_id: int):
        """Стрим нового канала проверяется сразу после добавления (BR-04)."""
        row = self.db.one('SELECT * FROM channel WHERE id = ?', channel_id)
        if row is None or row['streamer_id'] in self._blocked:
            return
        t = asyncio.create_task(self.check(row))
        self._side[t] = row['streamer_id']
        t.add_done_callback(self._side_done)

    def _side_done(self, task: asyncio.Task):
        self._side.pop(task, None)
        if not task.cancelled() and task.exception():
            log.error('проверка канала упала', exc_info=task.exception())

    def main_signal(self, sid: int) -> asyncio.Event:
        return self._main_now.setdefault(sid, asyncio.Event())

    def check_main_now(self, sid: int):
        """Главным сделали другой канал: если захват не на нём, main проверяется сразу (BR-30)."""
        if sid in self._main_now:
            self._main_now[sid].set()
        self.ensure(sid)

    # ------------------------------------------------------------ фоновые проходы

    async def _loop(self, work, interval: float, name: str):
        """Сразу после запуска и потом по таймеру. Сбой прохода — в лог, следующий попробует снова."""
        while True:
            try:
                await asyncio.to_thread(work)
            except Exception:
                log.exception('%s: проход упал', name)
            await self.nap(interval)

    async def cleanup_loop(self):
        await self._loop(lambda: clean_files(self.cfg, self.db), self.cfg.cleanup_interval, 'очистка сегментов')

    async def build_loop(self):
        await self._loop(lambda: self.build_tasks.run_pass(), self.cfg.build_tasks_interval, 'создание заданий на сборку')

    # ------------------------------------------------------------ данные

    def _streamer(self, sid: int) -> dict | None:
        return self.db.one('SELECT * FROM streamer WHERE id = ?', sid)

    def channels(self, sid: int) -> list[dict]:
        return self.db.all('SELECT * FROM channel WHERE streamer_id = ? ORDER BY position, id', sid)

    def active_records(self, sid: int) -> list[dict]:
        return self.db.all('SELECT * FROM record WHERE streamer_id = ? AND channel_id IS NOT NULL AND status IN (?, ?) '
                           'ORDER BY id', sid, RECORDING, PAUSED)

    def capture_channel_id(self, sid: int) -> int | None:
        active = self.active_records(sid)
        return active[0]['channel_id'] if active else None

    def _capture_allowed(self, sid: int) -> bool:
        st = self._streamer(sid)
        return bool(st and st['record_enabled']) and not disk.is_full(self.db, self.cfg.segments_dir)

    # ------------------------------------------------------------ задача стримера

    async def _worker(self, sid: int):
        try:
            while await self.turn(sid) is not False:
                pass
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('слежение за стримером %s упало, перезапускаю через минуту', sid)
            await self.nap(CRASH_PAUSE)
            self.tasks.pop(sid, None)
            self.ensure(sid)

    async def turn(self, sid: int) -> bool | None:
        """Один шаг слежения. False — стримера больше нет."""
        if not self._streamer(sid):
            return False
        active = self.active_records(sid)
        if active and active[0]['status'] == PAUSED:
            await self._paused(sid, active[0])
            return None
        if active:
            await self._resume(sid, active[0])
            return None
        # Захвата нет: все каналы по порядку, main, потом additional (BR-04).
        checks = [(ch, await self.check(ch)) for ch in self.channels(sid)]
        if self._capture_allowed(sid):
            found = next(((ch, c) for ch, c in checks if is_open(c)), None)
            if found:
                await self._capture(sid, *found, verify=False)
                if self.active_records(sid):
                    return None               # запись встала на паузу
                # Захват кончился — следующая проверка по расписанию, а не сразу: сайт может ещё какое-то время
                # отвечать «идёт» про закончившийся стрим (BR-04).
        await self._idle_sleep(sid)
        return None

    def _next_check_interval(self, sid: int) -> float:
        """Лесенка CHANNEL_CHECK_INTERVALS (BR-04). Стример в сети хоть на одном сайте — идёт или непубличный — первый
        интервал, лесенка сначала. Нигде не в сети — нет стрима или внутренняя ошибка — следующий по списку,
        после последнего — последний, пока стример не появится."""
        steps = self.cfg.channel_check_intervals
        if any(ch['live_state'] in (sites.LIVE, sites.PRIVATE) for ch in self.channels(sid)):
            self._ladder[sid] = 0
            return steps[0]
        n = self._ladder.get(sid, 0)
        self._ladder[sid] = n + 1
        return steps[min(n, len(steps) - 1)]

    async def _idle_sleep(self, sid: int):
        """Захвата нет: следующая проверка по лесенке CHANNEL_CHECK_INTERVALS, а если «Захват» включён и какой-то
        канал непубличный — раз в PRIVATE_CHECK_INTERVAL (BR-04)."""
        st = self._streamer(sid)
        private = any(ch['live_state'] == sites.PRIVATE for ch in self.channels(sid))
        if st and st['record_enabled'] and private:
            self._ladder[sid] = 0                 # стример в сети: после непубличного периода лесенка начнётся сначала
            await self.sleep(sid, self.cfg.private_check_interval)
        else:
            await self.sleep(sid, self._next_check_interval(sid))

    async def sleep(self, sid: int, seconds: float):
        ev = self._wake.setdefault(sid, asyncio.Event())
        try:
            await asyncio.wait_for(ev.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
        ev.clear()

    async def _resume(self, sid: int, rec: dict):
        """Запись осталась RECORDING без задачи — задача упала и перезапустилась. Пишется дальше, со скачком."""
        ch = self.db.one('SELECT * FROM channel WHERE id = ?', rec['channel_id'])
        check = await self.check(ch)
        if is_open(check):
            await self._capture(sid, ch, check, verify=False, rid=rec['id'], after_pause=True)
            if not self.active_records(sid):
                await self._idle_sleep(sid)
            return
        if check.state in (sites.UNKNOWN, sites.LIVE):
            await self.nap(self.cfg.lost_check_interval)
            return
        nxt = await self._after(sid, ch, rec['id'], PRIVATE if check.state == sites.PRIVATE else ENDED, None, set())
        if nxt:
            await self._capture(sid, *nxt, verify=True)

    # ------------------------------------------------------------ захват и переходы

    def begin_record(self, sid: int, channel_id: int) -> int | None:
        """Новая запись. None — канал или стример уже удалён, захват выключен или места недостаточно."""
        if disk.is_full(self.db, self.cfg.segments_dir):
            return None
        with self.db.transaction():
            owner = self.db.one(
                'SELECT c.site, s.id, s.name, s.temp_path_id FROM channel c JOIN streamer s ON s.id = c.streamer_id '
                'WHERE c.id = ? AND s.id = ? AND s.record_enabled = 1', channel_id, sid)
            if owner is None:
                return None
            rid = self.db.run('INSERT INTO record (channel_id, streamer_id, site, streamer_name, streamer_temp_path_id, '
                              'status, started_at) VALUES (?, ?, ?, ?, ?, ?, ?)',
                              channel_id, owner['id'], owner['site'], owner['name'], owner['temp_path_id'], RECORDING, now())
        self.downloads.open(rid)
        return rid

    async def record_stream(self, sid: int, ch: dict, rid: int, quality: sites.Quality, after_pause: bool, verify: bool):
        return await Capture(self, sid, ch, rid, quality, after_pause, verify).run()

    async def _capture(self, sid: int, ch: dict, check: sites.LiveCheck, verify: bool,
                       rid: int | None = None, after_pause: bool = False):
        """Захват на канале ch и все переходы дальше, пока у стримера есть захват (BR-30)."""
        failed: set[int] = set()
        while True:
            if rid is None:
                rid = self.begin_record(sid, ch['id'])
                if rid is None:
                    return
            quality = sites.choose_quality(check.qualities, self.cfg.record_max_height)
            kind, data = await self.record_stream(sid, ch, rid, quality, after_pause, verify)
            if kind != EMPTY:
                failed.clear()
            nxt = await self._after(sid, ch, rid, kind, data, failed)
            # Просьба проверить каналы, пришедшая во время записи, больше не нужна: дальше — по расписанию.
            if sid in self._wake:
                self._wake[sid].clear()
            if nxt is None:
                return
            ch, check = nxt
            rid, after_pause, verify = None, False, True

    async def _after(self, sid: int, ch: dict, rid: int, kind: str, data, failed: set[int]):
        """Что делать, когда видеопоток канала захвата кончился. Возвращает (канал, проверка) для новой записи
        или None — захвата больше нет или запись на паузе."""
        if kind == STOP:
            return None
        if kind == MAIN:
            self.finish(rid, ch['id'], SWITCHED)
            return data
        if kind == EMPTY:
            # Проверка нового канала не прошла: пустая запись удаляется, ищется следующий открытый.
            self.delete_record(rid)
            failed.add(ch['id'])
            return await self._search(sid, exclude=failed)
        found = await self._search(sid, exclude={ch['id']} | failed)
        if found:
            self.finish(rid, ch['id'], SWITCHED)
            return found
        if kind == PRIVATE:
            # Стек записи сохраняется, остаток докачивается в фоне.
            self.db.run('UPDATE record SET status = ?, media_url = NULL, audio_url = NULL WHERE id = ?', PAUSED, rid)
            self.db.run("UPDATE channel SET live_state = 'PRIVATE' WHERE id = ?", ch['id'])
            return None
        self.finish(rid, ch['id'], BROADCAST_ENDED)
        return None

    async def _search(self, sid: int, exclude: set[int]):
        """Открытый стрим сейчас: каналы по порядку, с main, свежими запросами, не по прошлым проверкам."""
        if not self._capture_allowed(sid):
            return None
        for ch in self.channels(sid):
            if ch['id'] in exclude:
                continue
            check = await self.check(ch)
            if is_open(check):
                return ch, check
        return None

    async def _paused(self, sid: int, rec: dict):
        """Пауза (BR-26): раз в PRIVATE_CHECK_INTERVAL каналы по порядку, с main; первый открытый решает."""
        await self.sleep(sid, self.cfg.private_check_interval)
        pause_id = rec['channel_id']
        pause_check = None
        for ch in self.channels(sid):
            check = await self.check(ch)
            if ch['id'] == pause_id:
                pause_check = check
            if not is_open(check):
                continue
            if ch['id'] == pause_id:
                self.db.run('UPDATE record SET status = ? WHERE id = ?', RECORDING, rec['id'])
                await self._capture(sid, ch, check, verify=False, rid=rec['id'], after_pause=True)
            elif self._capture_allowed(sid):
                self.finish(rec['id'], pause_id, SWITCHED)
                await self._capture(sid, ch, check, verify=True)
            if not self.active_records(sid):
                await self._idle_sleep(sid)
            return
        if pause_check is not None and pause_check.state == sites.OFFLINE:
            self.finish(rec['id'], pause_id, BROADCAST_ENDED)

    def finish(self, rid: int, channel_id: int | None, reason: str):
        """FINISHED ставится сразу, остаток стека докачивается в фоне. При заполненном диске стек выбрасывается."""
        self.finish_row(rid, reason)
        if reason == BROADCAST_ENDED:
            self.db.run("UPDATE channel SET live_state = 'OFFLINE' WHERE id = ?", channel_id)
        if reason == DISK_FULL:
            self.downloads.discard(rid)
        self.downloads.settle(rid)

    def finish_row(self, rid: int, reason: str):
        self.db.run('UPDATE record SET status = ?, finish_reason = ?, finished_at = ?, media_url = NULL '
                    'WHERE id = ? AND status != ?', FINISHED, reason, now(), rid, FINISHED)

    def delete_record(self, rid: int):
        """Пустая запись после неудачной проверки нового канала."""
        with self.db.transaction():
            self.db.run('DELETE FROM segment WHERE record_id = ?', rid)
            self.db.run('DELETE FROM record WHERE id = ?', rid)
        self.downloads.drop(rid)
        shutil.rmtree(self.cfg.segments_dir / str(rid), ignore_errors=True)

    # ------------------------------------------------------------ проверка стрима и куки

    def cookie_path(self, channel_id: int) -> Path:
        return self.cfg.cookies_dir / f'{channel_id}.txt'

    def _cookies(self, ch: dict) -> str | None:
        """Текст кук канала, если они есть и не протухли (BR-25). Протухшие удаляются."""
        path = self.cookie_path(ch['id'])
        if not path.exists():
            return None
        try:
            expired = cookies_mod.is_expired(path)
        except cookies_mod.CookiesFormatError:
            expired = True
        if expired:
            path.unlink(missing_ok=True)
            self.db.run("UPDATE channel SET auth_status = 'EXPIRED' WHERE id = ?", ch['id'])
            return None
        return path.read_text(encoding='utf-8', errors='replace')

    async def check(self, ch: dict) -> sites.LiveCheck:
        """Состояние стрима от адаптера канала. UNKNOWN тоже записывается: на странице «внутренняя ошибка»."""
        check = await asyncio.to_thread(sites.check_live, ch['adapter'], ch['url'], self._cookies(ch))
        self.db.run('UPDATE channel SET live_state = ?, checked_at = ? WHERE id = ?', check.state, now(), ch['id'])
        if check.state in (sites.LIVE, sites.PRIVATE):
            self.db.run('UPDATE channel SET last_live_at = ? WHERE id = ?', now(), ch['id'])
        return check

    # ------------------------------------------------------------ рядом с записью

    async def watch_main(self, sid: int, capture_id: int):
        """Работает, пока идёт запись. Захват на additional — main проверяется в фоне, захват на main — ждёт, что главным
        сделают другой канал (BR-30). Возвращает (main, проверка), когда main открыт, None — каналов у стримера нет."""
        while True:
            chans = self.channels(sid)
            if not chans:
                return None
            main = chans[0]
            if main['id'] == capture_id:
                interval = None                    # сайт не спрашивается, только сигнал о смене main
            elif main['live_state'] == sites.PRIVATE:
                interval = self.cfg.main_private_check_interval
            else:
                interval = self.cfg.main_offline_check_interval
            signal = self.main_signal(sid)
            try:
                await asyncio.wait_for(signal.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            signal.clear()
            chans = self.channels(sid)             # за время ожидания главным могли сделать другой канал
            if not chans or chans[0]['id'] == capture_id:
                continue
            main = chans[0]
            check = await self.check(main)
            now_main = next(iter(self.channels(sid)), None)
            if is_open(check) and now_main and now_main['id'] == main['id']:
                return main, check                 # за время проверки главным не сделали другой канал

    async def display_checks(self, sid: int):
        """Пока идёт захват, каналы стримера проверяются по той же лесенке — для колонки «Стрим» на странице.
        На захват ответы не влияют (BR-04, BR-30)."""
        while True:
            await self.nap(self._next_check_interval(sid))
            for ch in self.channels(sid):
                await self.check(ch)
