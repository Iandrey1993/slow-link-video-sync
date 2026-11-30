"""Запись стрима на одном канале: читает плейлисты и ставит новые номера в стек записи (BR-08, BR-09, BR-28, BR-30).

Сегменты качает пул загрузчиков (downloads.py), проход его не ждёт."""
import asyncio
import math

from . import disk, sites
from .downloads import INIT, SEGMENT, Task

# Чем закончилась запись видеопотока одного канала.
STOP = 'stop'          # запись завершилась сама: диск заполнился или запись удалили
PRIVATE = 'private'    # видеопоток пропал, адаптер: непубличный
ENDED = 'ended'        # видеопоток пропал, адаптер: стрима нет, или в плейлисте #EXT-X-ENDLIST
LOST = 'lost'          # новых сегментов нет дольше BROADCAST_LOST_TIMEOUT
MAIN = 'main'          # захват на additional, фоновая проверка: main открылся
EMPTY = 'empty'        # проверка нового канала: за SWITCH_DELAY в плейлистах ни одного сегмента


def is_open(check: sites.LiveCheck) -> bool:
    return check.state == sites.LIVE and bool(check.qualities)


def tracks_of(q: sites.Quality) -> dict[str, str]:
    """Дорожки записи: видео и звук отдельно, если адаптер передал ссылку на звук, иначе одна av (BR-28)."""
    return {'video': q.url, 'audio': q.audio_url} if q.audio_url else {'av': q.url}


class Capture:
    def __init__(self, rec, sid: int, channel: dict, rid: int, quality: sites.Quality, after_pause: bool, verify: bool):
        self.rec, self.cfg, self.db = rec, rec.cfg, rec.db
        self.downloads, self.clock = rec.downloads, rec.clock
        self.sid, self.channel, self.rid = sid, channel, rid
        self.verifying = verify
        self.memory = self.downloads.open(rid)
        self.memory.read.clear()
        self.offset: int | None = None                  # номер на сайте − номер в записи, общий для дорожек
        self.first = 1                                  # первый номер этого захвата
        self.started = self.clock()
        self.target = 6.0
        self.pause = 3.0
        self.answered_live = -math.inf                  # когда адаптер последний раз ответил LIVE со ссылками
        self.ask_after = -math.inf                      # раньше этого времени адаптер не переспрашивается
        self.watcher: asyncio.Task | None = None
        self.sleep = asyncio.sleep
        self.urls: dict[str, str] = {}
        self._use(quality)
        self.after_pause = {t: after_pause for t in self.urls}
        self.db.run("UPDATE channel SET live_state = 'LIVE' WHERE id = ?", channel['id'])

    def _use(self, q: sites.Quality):
        self.urls, self.height = tracks_of(q), q.height
        self.db.run('UPDATE record SET tracks = ?, media_url = ?, audio_url = ?, height = ? WHERE id = ?',
                    ','.join(self.urls), q.url, q.audio_url, q.height, self.rid)

    @property
    def primary(self) -> str:
        return 'av' if 'av' in self.urls else 'video'

    async def run(self):
        """Проходы, пока видеопоток не кончится. Возвращает (чем закончилось, данные)."""
        display = asyncio.create_task(self.rec.display_checks(self.sid))
        self.watcher = asyncio.create_task(self.rec.watch_main(self.sid, self.channel['id']))
        side = (display, self.watcher)
        try:
            while True:
                result = await self.step()
                if result is not None:
                    return result
                await self.sleep(self.pause)
        finally:
            for t in side:
                t.cancel()
            await asyncio.gather(*side, return_exceptions=True)

    # ------------------------------------------------------------------ один проход

    async def step(self):
        """Проход: пункты 2–7. None — запись продолжается, иначе (чем закончилось, данные)."""
        if disk.is_full(self.db, self.cfg.segments_dir):
            self.rec.finish(self.rid, self.channel['id'], 'DISK_FULL')
            return STOP, None
        tracks = list(self.urls)
        read = await asyncio.gather(*[self.rec.playlists.read_playlist(self.urls[t]) for t in tracks])
        playlists = {t: pl for t, pl in zip(tracks, read) if pl is not None}
        if not self.db.one('SELECT id FROM record WHERE id = ?', self.rid):
            return STOP, None
        main = playlists.get(self.primary)
        if main and main.segments:
            self.target = main.target_duration
            self._shift(main)
        if self.offset is not None:
            self._push(playlists)
        self.pause = min(max(self.target / 2, 1), 10)
        seen = any(pl.segments for pl in playlists.values())

        if self.verifying:
            # Проверка нового канала: решает только она, остальное ждёт (BR-30).
            if seen:
                self.verifying = False
            elif self.clock() - self.started >= self.cfg.switch_delay:
                return EMPTY, None
            else:
                self.pause = 1
                return None
        found = self._main_found()
        if found:
            return MAIN, found
        if main and main.ended:
            return ENDED, None
        return await self._check_stream()

    def _shift(self, main):
        """Начало захвата, продолжение после паузы или сайт начал нумерацию заново: первый номер основного плейлиста
        становится следующим после наибольшего выданного и сохранённого."""
        last = self.memory.read.get(self.primary)
        if self.offset is not None and (last is None or main.segments[-1].media_seq >= last):
            return
        saved = self.db.one('SELECT MAX(seq) AS m FROM segment WHERE record_id = ?', self.rid)['m'] or 0
        base = max(self.memory.issued, saved)
        self.offset = main.segments[0].media_seq - 1 - base
        self.first = base + 1
        self.memory.read.clear()

    def _push(self, playlists: dict):
        """Пункты 5 и 6: начальные файлы и новые номера всех дорожек — в стек записи."""
        segments: list[Task] = []
        inits: list[Task] = []
        for track, pl in playlists.items():
            inits += self._missing_inits(track, pl)
            for s in pl.segments:
                seq = s.media_seq - self.offset
                last = self.memory.read.get(track)
                if last is not None and s.media_seq <= last:
                    continue
                self.memory.read[track] = s.media_seq
                if seq < self.first:
                    continue                            # раньше начала захвата: пары в видео у него нет
                name = None
                if s.init_url:
                    name, task = self._init(track, s.init_url, seq)
                    if task:
                        inits.append(task)
                segments.append(Task(SEGMENT, self.rid, track, s.url, self.clock(), seq=seq,
                                     ext='m4s' if s.init_url else 'ts', duration=s.duration, height=self.height,
                                     init_file=name, after_pause=self.after_pause.get(track, False)))
                self.after_pause[track] = False
        if segments or inits:
            self.downloads.push(self.rid, sorted(segments, key=lambda t: (t.seq, t.track)), inits)

    def _init(self, track: str, url: str, seq: int) -> tuple[str, Task | None]:
        """Имя начального файла сегмента. Адрес другой, чем у предыдущего, — новое имя и задание на скачивание."""
        known = self.memory.inits.setdefault(track, [])
        if known and known[-1][0] == url:
            return known[-1][1], None
        name = f'init_{seq}.mp4'
        known.append((url, name))
        return name, Task(INIT, self.rid, track, url, self.clock(), init_file=name)

    def _missing_inits(self, track: str, pl) -> list[Task]:
        """Уже названные файлы, адрес которых ещё в плейлисте, а самого файла нет ни на диске, ни в стеке, ни в
        загрузках, — ставятся снова под теми же именами."""
        known = self.memory.inits.get(track, [])
        shown = {s.init_url for s in pl.segments}
        self.memory.inits[track] = [k for k in known if k is known[-1] or k[0] in shown]
        folder = self.cfg.segments_dir / str(self.rid) / track
        return [Task(INIT, self.rid, track, url, self.clock(), init_file=name)
                for url, name in self.memory.inits[track]
                if url in shown and not self.downloads.queued(self.rid, track, name) and not (folder / name).exists()]

    def _main_found(self):
        """Сигнал фоновой проверки: main открылся. Во время проверки нового канала он ждёт её конца."""
        w = self.watcher
        if w is None or not w.done() or w.cancelled() or w.exception():
            return None
        return w.result()

    async def _check_stream(self):
        """Видеопоток пропал, если в любой дорожке нет успешного сегмента дольше NO_SEGMENTS_TIMEOUT (BR-08)."""
        now = self.clock()
        last = {t: max(self.started, self.memory.last_new.get(t, -math.inf)) for t in self.urls}
        silent = any(now - max(at, self.answered_live) > self.cfg.no_segments_timeout for at in last.values())
        if not silent:
            self.ask_after = -math.inf
        elif now >= self.ask_after:
            check = await self.rec.check(self.channel)
            if check.state == sites.OFFLINE:
                return ENDED, None
            if check.state == sites.PRIVATE:
                return PRIVATE, None
            if is_open(check):
                self._use(sites.choose_quality(check.qualities, self.cfg.record_max_height))
                self.answered_live = self.clock()
            else:
                self.ask_after = self.clock() + self.cfg.lost_check_interval
        newest = max([self.started, *(at for at in self.memory.last_new.values())])
        if self.clock() - newest > self.cfg.broadcast_lost_timeout:
            return LOST, None
        return None
