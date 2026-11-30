"""Запись стрима: один проход за другим на подставленных плейлистах (functions/record-stream.md)."""
import asyncio

import httpx
import pytest

from app import disk, hls, sites
from app.capture import EMPTY, ENDED, LOST, MAIN, PRIVATE as PRIVATE_END, STOP, Capture
from app.downloads import Downloader
from app.playlists import Playlists
from app.recorder import Recorder
from helpers_recorder import (LIVE_EMPTY, OFFLINE, PRIVATE, UNKNOWN, Clock, add_channel, add_segment, live, make_cfg,
                              playlist, put_file, run, set_disk, streamer_with_record)

V, A = 'https://edge.test/v.m3u8', 'https://edge.test/a.m3u8'


class Stand:
    """Стенд записи: плейлисты и ответы адаптера задаёт тест, часы двигает тест, скачивания стоят в стеке."""

    def __init__(self, cfg, db, *, tracks='av', verify=False, after_pause=False, quality=None, record=None):
        self.cfg, self.db, self.clock = cfg, db, Clock()
        self.sid, self.cid, self.rid = record or streamer_with_record(db, tracks=tracks)
        self.downloads = Downloader(cfg, db, None, self.clock)
        self.texts: dict[str, str | None] = {}
        self.read: list[str] = []
        self.rec = Recorder(cfg, db, self.downloads, self, self.clock)
        self.answers: list[sites.LiveCheck] = []
        self.asked: list[float] = []
        self.rec.check = self._check
        quality = quality or sites.Quality(V, 1080, 5000, A if tracks == 'video,audio' else None)
        self.capture = self.start(quality, after_pause, verify)

    def start(self, quality, after_pause=False, verify=False) -> Capture:
        channel = self.db.one('SELECT * FROM channel WHERE id = ?', self.cid)
        self.capture = Capture(self.rec, self.sid, channel, self.rid, quality, after_pause, verify)
        return self.capture

    async def _check(self, channel):
        self.asked.append(self.clock())
        return self.answers.pop(0) if self.answers else UNKNOWN

    # подставной пул плейлистов
    async def read_playlist(self, url):
        self.read.append(url)
        text = self.texts.get(url)
        return hls.parse_media_playlist(text, url) if text else None

    def step(self, **texts):
        """Один проход. video=, audio= — тексты плейлистов, None — не прочитался."""
        names = {'av': V, 'video': V, 'audio': A}
        self.texts.update({names[k]: v for k, v in texts.items()})
        return run(self.capture.step())

    @property
    def stack(self):
        return self.downloads.records[self.rid].stack

    def numbers(self, track=None) -> list[int]:
        return [t.seq for t in self.stack if t.kind == 'segment' and track in (None, t.track)]

    def inits(self) -> list[tuple]:
        return [(t.track, t.init_file, t.url) for t in self.stack if t.kind == 'init']

    def load_all(self, track=None):
        """Сделать вид, что всё из стека скачалось сейчас."""
        memory = self.downloads.records[self.rid]
        for t in list(memory.stack):
            if track in (None, t.track):
                memory.stack.remove(t)
                if t.kind == 'segment':
                    add_segment(self.db, self.rid, t.seq, track=t.track, ext=t.ext, init=t.init_file, downloaded=0)
                    memory.last_new[t.track] = self.clock()
                else:
                    put_file(self.cfg, self.rid, t.track, t.init_file)

    def record(self):
        return self.db.one('SELECT * FROM record WHERE id = ?', self.rid)


@pytest.fixture(autouse=True)
def space(monkeypatch):
    set_disk(monkeypatch)


@pytest.fixture
def stand(cfg, db):
    return Stand(cfg, db)


@pytest.fixture
def split(cfg, db):
    return Stand(cfg, db, tracks='video,audio')


# ------------------------------------------------------------------ пункт 1: начало записи

def test_new_record_copies_owner_fields(cfg, db):
    """При начале записи record.streamer_temp_path_id совпадает с streamer.temp_path_id владельца канала."""
    sid, cid, _ = streamer_with_record(db)
    db.run('DELETE FROM record')
    rec = Recorder(cfg, db, Downloader(cfg, db, None, Clock()), None, Clock())
    rid = rec.begin_record(sid, cid)
    row = db.one('SELECT * FROM record WHERE id = ?', rid)
    owner = db.one('SELECT * FROM streamer WHERE id = ?', sid)
    assert (row['channel_id'], row['streamer_id'], row['site'], row['status']) == (cid, sid, 'Twitch', 'RECORDING')
    assert (row['streamer_name'], row['streamer_temp_path_id']) == (owner['name'], owner['temp_path_id'])
    assert row['started_at'] and row['finished_at'] is None and row['last_task_seq'] == 0
    assert rid in rec.downloads.records                      # стек создаётся при начале записи


@pytest.mark.parametrize('spoil', ['channel', 'streamer', 'disabled', 'disk'])
def test_record_is_not_started(cfg, db, monkeypatch, spoil):
    """Канал или стример уже удалён, захват выключен или места недостаточно — запись не начинается."""
    sid, cid, _ = streamer_with_record(db)
    db.run('DELETE FROM record')
    if spoil == 'channel':
        db.run('DELETE FROM channel')
    if spoil == 'streamer':
        db.run('DELETE FROM streamer')
    if spoil == 'disabled':
        db.run('UPDATE streamer SET record_enabled = 0')
    if spoil == 'disk':
        set_disk(monkeypatch, free_gb=2)
    rec = Recorder(cfg, db, Downloader(cfg, db, None, Clock()), None, Clock())
    assert rec.begin_record(sid, cid) is None
    assert db.all('SELECT * FROM record') == [] and rec.downloads.records == {}


def test_quality_and_addresses_are_saved(cfg, db):
    s = Stand(cfg, db, quality=sites.Quality(V, 720, 3000, A))
    row = s.record()
    assert (row['tracks'], row['media_url'], row['audio_url'], row['height']) == ('video,audio', V, A, 720)
    assert db.one('SELECT live_state FROM channel')['live_state'] == 'LIVE'


def test_embedded_audio_is_one_track(cfg, db):
    row = Stand(cfg, db, quality=sites.Quality(V, 1080, 5000, None)).record()
    assert (row['tracks'], row['audio_url']) == ('av', None)


# ------------------------------------------------------------------ пункт 2: место на диске

def test_disk_full_finishes_and_drops_stack(stand, db, monkeypatch):
    stand.step(av=playlist(100, 3))
    stand.load_all()
    stand.step(av=playlist(100, 6))
    assert stand.numbers() == [4, 5, 6]
    set_disk(monkeypatch, free_gb=2)                         # порог 2 ГБ: свободно не больше порога
    assert stand.step() == (STOP, None)
    row = stand.record()
    assert (row['status'], row['finish_reason']) == ('FINISHED', 'DISK_FULL')
    assert stand.rid not in stand.downloads.records
    assert [r['seq'] for r in db.all('SELECT seq FROM segment')] == [1, 2, 3]      # скачанное остаётся


def test_enough_space_continues(stand, monkeypatch):
    set_disk(monkeypatch, free_gb=2.01)
    assert stand.step(av=playlist(1, 1)) is None


# ------------------------------------------------------------------ пункт 3: плейлисты

def test_playlists_of_all_tracks_are_read_each_pass(split):
    split.step(video=playlist(1, 1), audio=playlist(1, 1))
    split.step()
    assert sorted(split.read) == sorted([V, A, V, A])


def test_hung_video_playlist_does_not_hold_audio(split):
    """Плейлист видео завис, звука пришёл сразу: сегменты звука обработаны, следующий проход читает оба."""
    split.step(video=playlist(10, 2), audio=playlist(10, 2))
    split.step(video=None, audio=playlist(10, 4))
    assert split.numbers('video') == [1, 2] and split.numbers('audio') == [1, 2, 3, 4]
    split.step(video=playlist(10, 4), audio=playlist(10, 4))
    assert split.numbers('video') == [1, 2, 3, 4]


def test_pool_limits_parallel_reads_and_survives_hang(tmp_path):
    """Плейлист не ответил за PLAYLIST_TIMEOUT — httpx заканчивает запрос, остальные читаются. Одновременно читается
    не больше PLAYLIST_CONNECTIONS."""
    cfg = make_cfg(tmp_path, playlist_connections=2, playlist_timeout=0.2)
    active, peak = 0, 0

    async def handler(request):
        nonlocal active, peak
        active, peak = active + 1, max(peak, active + 1)
        try:
            assert request.extensions['timeout'] == {'connect': 0.2, 'read': 0.2, 'write': 0.2, 'pool': 0.2}
            if 'hung' in str(request.url):
                await asyncio.sleep(0.2)               # как httpx: ответа нет дольше таймаута
                raise httpx.ReadTimeout('нет ответа')
            await asyncio.sleep(0.1)
            return httpx.Response(200, text=playlist(1, 1))
        finally:
            active -= 1

    async def go():
        pool = Playlists(cfg, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        urls = ['https://s/hung', *[f'https://s/{n}' for n in range(5)]]
        return await asyncio.gather(*[pool.read_playlist(u) for u in urls])
    got = run(go())
    assert got[0] is None and all(pl.segments for pl in got[1:]) and peak == 2


def test_playlist_request_is_not_cut_from_outside(tmp_path):
    """Время запроса ограничивает только httpx: Recorder сам запрос плейлиста не обрывает. Оборванный снаружи
    запрос оставлял соединение занятым в пуле, и через несколько часов плейлисты переставали читаться."""
    cancelled = []

    async def handler(request):
        try:
            await asyncio.sleep(0.3)                    # транспорт без таймаутов: ответ позже PLAYLIST_TIMEOUT
        except asyncio.CancelledError:
            cancelled.append(1)
            raise
        return httpx.Response(200, text=playlist(1, 1))

    async def go():
        return await Playlists(make_cfg(tmp_path, playlist_timeout=0.1), httpx.AsyncClient(
            transport=httpx.MockTransport(handler))).read_playlist('https://s/p')
    assert run(go()).segments and cancelled == []


@pytest.mark.parametrize('response', [httpx.Response(404), httpx.Response(200, text='<html>'), httpx.ConnectError('x')])
def test_unreadable_playlist_is_none(tmp_path, response):
    async def handler(request):
        if isinstance(response, Exception):
            raise response
        return httpx.Response(response.status_code, text=response.text)

    async def go():
        return await Playlists(make_cfg(tmp_path), httpx.AsyncClient(
            transport=httpx.MockTransport(handler))).read_playlist('https://s/p')
    assert run(go()) is None


def test_playlist_urls_resolve_against_final_address(tmp_path):
    """Относительные адреса разрешаются по адресу полученного плейлиста, в том числе после переадресации."""
    async def handler(request):
        if request.url.path == '/start':
            return httpx.Response(302, headers={'Location': 'https://cdn.test/x/p.m3u8'})
        return httpx.Response(200, text=playlist(5, 1))

    async def go():
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
        return await Playlists(make_cfg(tmp_path), http).read_playlist('https://s/start')
    assert run(go()).segments[0].url == 'https://cdn.test/x/seg_5.ts'


# ------------------------------------------------------------------ пункт 4: номера

def test_numbers_start_from_one(stand):
    stand.step(av=playlist(500, 3))
    assert stand.numbers() == [1, 2, 3]


def test_seen_numbers_are_not_repeated(stand):
    stand.step(av=playlist(500, 3))
    stand.step(av=playlist(501, 3))
    stand.step()
    assert stand.numbers() == [1, 2, 3, 4]


def test_shift_is_common_for_both_tracks(split):
    split.step(video=playlist(500, 3), audio=playlist(499, 4))
    assert split.numbers('video') == [1, 2, 3]
    assert split.numbers('audio') == [1, 2, 3]               # №499 раньше начала захвата
    split.step(video=playlist(500, 3), audio=playlist(499, 6))
    assert split.numbers('audio') == [1, 2, 3, 4, 5]


def test_audio_waits_for_the_shift(split):
    """Пока основной плейлист не прочитан, сдвига нет и звук не ставится."""
    split.step(video=None, audio=playlist(499, 4))
    assert split.numbers() == []
    split.step(video=playlist(500, 2), audio=playlist(499, 4))
    assert split.numbers('audio') == [1, 2, 3]


def test_gap_in_video_window_does_not_shift_audio(split, db):
    """После №47 окно видео начинается с №53. Звук №48–52 остаётся в записи и своих номеров не меняет."""
    split.step(video=playlist(1, 47), audio=playlist(1, 47))
    split.step(video=playlist(53, 2), audio=playlist(48, 7))
    assert split.numbers('video')[-2:] == [53, 54] and split.numbers('audio')[-7:] == [48, 49, 50, 51, 52, 53, 54]
    split.load_all()
    assert db.one("SELECT COUNT(*) AS n FROM segment WHERE track = 'video' AND seq BETWEEN 48 AND 52")['n'] == 0


def test_rows_exist_only_for_received_files(split, db):
    """Для видео №1–5 и звука №2–4 в базе соответственно пять и три строки."""
    split.step(video=playlist(1, 5), audio=playlist(2, 3))
    split.load_all()
    assert db.all('SELECT track, COUNT(*) AS n FROM segment GROUP BY track ORDER BY track') == [
        {'track': 'audio', 'n': 3}, {'track': 'video', 'n': 5}]


def test_site_numbering_rollback_continues_after_issued(stand):
    """Сайт начал нумерацию заново: номера идут после наибольшего выданного, хотя строк в базе ещё нет."""
    stand.step(av=playlist(500, 4))
    stand.step(av=playlist(0, 2))
    assert stand.numbers() == [1, 2, 3, 4, 5, 6]


def test_numbers_continue_after_saved_rows(cfg, db):
    """Даже после задания на сборку и удаления файлов первых 50 сегментов строки остаются. Продолжение — с №51."""
    record = streamer_with_record(db)
    for n in range(1, 51):
        add_segment(db, record[2], n)
    s = Stand(cfg, db, record=record, after_pause=True)
    s.step(av=playlist(900, 2))
    assert s.numbers() == [51, 52]


def test_max_of_all_tracks_is_used(cfg, db):
    record = streamer_with_record(db, tracks='video,audio')
    add_segment(db, record[2], 5, track='video')
    add_segment(db, record[2], 8, track='audio')
    s = Stand(cfg, db, record=record, tracks='video,audio')
    s.step(video=playlist(100, 1), audio=playlist(100, 1))
    assert s.numbers() == [9, 9]


def test_removed_row_does_not_free_its_number(stand, db):
    """Удаление строки по 404 не освобождает номер для повторной выдачи, счётчик живёт и на паузе."""
    stand.step(av=playlist(100, 3))
    stand.load_all()
    db.run('DELETE FROM segment WHERE seq >= 2')
    stand.start(sites.Quality(V, 1080), after_pause=True)    # продолжение той же записи после паузы
    stand.step(av=playlist(700, 1))
    assert stand.numbers() == [4]


def test_first_number_after_pause_is_marked_on_each_track(cfg, db):
    s = Stand(cfg, db, tracks='video,audio', after_pause=True)
    s.step(video=playlist(1, 2), audio=playlist(1, 2))
    assert [(t.track, t.seq, t.after_pause) for t in sorted(s.stack, key=lambda t: (t.track, t.seq))] == [
        ('audio', 1, True), ('audio', 2, False), ('video', 1, True), ('video', 2, False)]


def test_without_pause_nothing_is_marked(stand):
    stand.step(av=playlist(1, 2))
    assert not any(t.after_pause for t in stand.stack)


# ------------------------------------------------------------------ пункт 5: начальный файл

def test_ts_needs_no_init(stand):
    stand.step(av=playlist(1, 2))
    assert stand.inits() == [] and {(t.ext, t.init_file) for t in stand.stack} == {('ts', None)}


def test_init_name_uses_first_segment_number(stand):
    stand.step(av=playlist(700, 2, ext='m4s', maps={700: 'i.mp4'}))
    assert stand.inits() == [('av', 'init_1.mp4', 'https://edge.test/i.mp4')]
    assert stand.stack[-1].kind == 'init'                    # на самом верху
    assert {(t.ext, t.init_file) for t in stand.stack if t.kind == 'segment'} == {('m4s', 'init_1.mp4')}


def test_same_address_keeps_the_name(stand):
    stand.step(av=playlist(700, 2, ext='m4s', maps={700: 'i.mp4'}))
    stand.load_all()
    stand.step(av=playlist(701, 4, ext='m4s', maps={701: 'i.mp4'}))
    assert stand.inits() == [] and {t.init_file for t in stand.stack} == {'init_1.mp4'}


def test_new_address_gives_new_name(stand):
    """С №4 в плейлисте другой адрес. У №3 имя прежнее, у №4 — init_4.mp4, файл поставлен на верх стека."""
    stand.step(av=playlist(700, 3, ext='m4s', maps={700: 'i.mp4'}))
    stand.load_all()
    stand.step(av=playlist(702, 3, ext='m4s', maps={702: 'i.mp4', 703: 'other.mp4'}))
    assert stand.inits() == [('av', 'init_4.mp4', 'https://edge.test/other.mp4')] and stand.stack[-1].kind == 'init'
    assert [(t.seq, t.init_file) for t in stand.stack if t.kind == 'segment'] == [(4, 'init_4.mp4'), (5, 'init_4.mp4')]


def test_two_maps_in_one_playlist(stand):
    stand.step(av=playlist(10, 4, ext='m4s', maps={10: 'a.mp4', 12: 'b.mp4'}))
    assert [(t.seq, t.init_file) for t in stand.stack if t.kind == 'segment'] == [
        (1, 'init_1.mp4'), (2, 'init_1.mp4'), (3, 'init_3.mp4'), (4, 'init_3.mp4')]
    assert sorted(stand.inits()) == [('av', 'init_1.mp4', 'https://edge.test/a.mp4'),
                                     ('av', 'init_3.mp4', 'https://edge.test/b.mp4')]


def test_tracks_have_their_own_inits(split):
    split.step(video=playlist(1, 1, ext='m4s', maps={1: 'v.mp4'}), audio=playlist(1, 1, ext='m4s', maps={1: 'a.mp4'}))
    assert sorted(split.inits()) == [('audio', 'init_1.mp4', 'https://edge.test/a.mp4'),
                                     ('video', 'init_1.mp4', 'https://edge.test/v.mp4')]


def test_missing_init_is_queued_again_under_same_name(stand):
    """Начальный файл не скачался, адрес прежний: следующий проход ставит его снова, даже без новых сегментов."""
    text = playlist(700, 2, ext='m4s', maps={700: 'i.mp4'})
    stand.step(av=text)
    stand.downloads.records[stand.rid].stack.clear()         # попытки закончились
    stand.step(av=text)
    assert stand.inits() == [('av', 'init_1.mp4', 'https://edge.test/i.mp4')]


def test_init_is_not_queued_twice(stand):
    text = playlist(700, 2, ext='m4s', maps={700: 'i.mp4'})
    stand.step(av=text)
    stand.step(av=text)
    assert len(stand.inits()) == 1
    memory = stand.downloads.records[stand.rid]
    memory.loads.add(memory.stack.pop())                     # уже качается
    stand.step(av=text)
    assert stand.inits() == []


def test_init_on_disk_is_not_queued(stand, cfg):
    text = playlist(700, 2, ext='m4s', maps={700: 'i.mp4'})
    stand.step(av=text)
    stand.load_all()
    stand.step(av=text)
    assert stand.inits() == []


def test_previous_init_is_queued_while_its_address_is_in_playlist(stand):
    """Пока прежний адрес остаётся в плейлисте, его файл тоже ставится снова."""
    text = playlist(10, 4, ext='m4s', maps={10: 'a.mp4', 12: 'b.mp4'})
    stand.step(av=text)
    stand.downloads.records[stand.rid].stack.clear()
    stand.step(av=text)
    assert sorted(i[1] for i in stand.inits()) == ['init_1.mp4', 'init_3.mp4']
    stand.downloads.records[stand.rid].stack.clear()
    stand.step(av=playlist(12, 3, ext='m4s', maps={12: 'b.mp4'}))
    assert [i[1] for i in stand.inits()] == ['init_3.mp4']


def test_same_address_after_another_is_a_new_file(stand):
    stand.step(av=playlist(10, 3, ext='m4s', maps={10: 'a.mp4', 11: 'b.mp4', 12: 'a.mp4'}))
    assert [(t.seq, t.init_file) for t in stand.stack if t.kind == 'segment'] == [
        (1, 'init_1.mp4'), (2, 'init_2.mp4'), (3, 'init_3.mp4')]


def test_init_address_is_remembered_over_pause(stand):
    stand.step(av=playlist(700, 2, ext='m4s', maps={700: 'i.mp4'}))
    stand.load_all()
    stand.start(sites.Quality(V, 1080), after_pause=True)
    stand.step(av=playlist(800, 1, ext='m4s', maps={800: 'i.mp4'}))
    assert stand.inits() == [] and [(t.seq, t.init_file) for t in stand.stack] == [(3, 'init_1.mp4')]


# ------------------------------------------------------------------ пункт 6: задания

def test_task_fields(cfg, db):
    s = Stand(cfg, db, tracks='video,audio')
    s.step(video=playlist(700, 1, ext='m4s', maps={700: 'i.mp4'}, duration=1.5), audio=None)
    segment = next(t for t in s.stack if t.kind == 'segment')
    assert (segment.record_id, segment.track, segment.seq, segment.url, segment.ext, segment.duration, segment.height,
            segment.init_file, segment.after_pause, segment.added_at) == (
        s.rid, 'video', 1, 'https://edge.test/seg_700.m4s', 'm4s', 1.5, 1080, 'init_1.mp4', False, s.clock())
    init = next(t for t in s.stack if t.kind == 'init')
    assert (init.record_id, init.track, init.url, init.init_file, init.added_at) == (
        s.rid, 'video', 'https://edge.test/i.mp4', 'init_1.mp4', s.clock())


def test_new_numbers_lie_on_top(stand):
    """Сегменты зависли. Плейлист читается дальше, новые номера ложатся в стек сверху."""
    stand.step(av=playlist(1, 3))
    stand.step(av=playlist(2, 4))
    assert stand.numbers() == [1, 2, 3, 4, 5]
    assert stand.downloads.take().seq == 5


def test_pass_does_not_wait_for_downloads(stand):
    for n in range(1, 30):
        assert stand.step(av=playlist(n, 1)) is None
        stand.clock.advance(0.4)
    assert len(stand.numbers()) == 29


# ------------------------------------------------------------------ пункт 7: паузы между проходами

@pytest.mark.parametrize('target, pause', [(6, 3), (1, 1), (0.5, 1), (4, 2), (30, 10)])
def test_pause_is_half_of_target_duration(stand, target, pause):
    stand.step(av=playlist(1, 1, target=target))
    assert stand.capture.pause == pause


def test_pause_before_first_playlist_is_3_seconds(stand):
    stand.step(av=None)
    assert stand.capture.pause == 3


def test_pause_uses_main_playlist_with_segments(split):
    split.step(video=playlist(1, 1, target=8), audio=playlist(1, 1, target=2))
    assert split.capture.pause == 4
    split.step(video=playlist(1, 0, target=20), audio=playlist(1, 2, target=2))
    assert split.capture.pause == 4


# ------------------------------------------------------------------ проверка нового канала

def test_verify_passes_as_soon_as_segment_appears(cfg, db):
    """Сегменты есть в плейлисте, но 20 секунд качаются медленно. Канал не бросается."""
    s = Stand(cfg, db, verify=True)
    s.step(av=playlist(1, 0))
    assert s.capture.verifying and s.capture.pause == 1
    s.clock.advance(5)
    assert s.step(av=playlist(1, 2)) is None
    assert not s.capture.verifying and s.capture.pause == 3
    s.clock.advance(9)
    assert s.step() is None
    assert s.record()['status'] == 'RECORDING'


def test_segment_in_any_playlist_passes_verification(cfg, db):
    s = Stand(cfg, db, tracks='video,audio', verify=True)
    s.step(video=None, audio=playlist(1, 1))
    assert not s.capture.verifying


def test_verify_fails_after_switch_delay(cfg, db):
    s = Stand(cfg, db, verify=True)
    assert s.step(av=playlist(1, 0)) is None
    s.clock.advance(14.9)
    assert s.step() is None
    s.clock.advance(0.1)
    assert s.step() == (EMPTY, None)


def test_segment_at_the_deadline_still_passes(cfg, db):
    s = Stand(cfg, db, verify=True)
    s.step(av=None)
    s.clock.advance(15)
    assert s.step(av=playlist(1, 1)) is None and not s.capture.verifying


def test_verify_ignores_endlist_status_and_main(cfg, db):
    """Пока длится проверка, изменение статуса потока и сигнал от main не обрабатываются."""
    s = Stand(cfg, db, verify=True)

    async def go():
        async def found():
            return 'main'
        s.capture.watcher = asyncio.ensure_future(found())
        await asyncio.sleep(0)
        s.texts[V] = playlist(1, 0, ended=True)
        return await s.capture.step()
    assert run(go()) is None and s.asked == []


def test_wait_is_one_second_only_without_segments(cfg, db):
    s = Stand(cfg, db, verify=True)
    s.step(av=playlist(1, 0, target=20))
    assert s.capture.pause == 1
    s.step(av=playlist(1, 1, target=20))
    assert s.capture.pause == 10


def test_channel_became_private_after_verification(cfg, db):
    """Перешли на канал, через 5 секунд он стал непубличным. Дальше обычные правила пропажи видеопотока."""
    s = Stand(cfg, db, verify=True)
    s.step(av=playlist(1, 2))
    s.load_all()
    s.clock.advance(15.1)
    s.answers = [PRIVATE]
    assert s.step(av=None) == (PRIVATE_END, None)
    assert db.one('SELECT COUNT(*) AS n FROM segment')['n'] == 2


# ------------------------------------------------------------------ сигнал от main и конец плейлиста

def test_main_opened(stand):
    async def go():
        async def found():
            return 'канал', 'проверка'
        stand.capture.watcher = asyncio.ensure_future(found())
        await asyncio.sleep(0)
        stand.texts[V] = playlist(1, 1)
        return await stand.capture.step()
    assert run(go()) == (MAIN, ('канал', 'проверка'))


@pytest.mark.parametrize('kind', ['none', 'error', 'cancelled'])
def test_watcher_without_result_changes_nothing(stand, kind):
    async def go():
        async def watch():
            if kind == 'error':
                raise RuntimeError
            if kind == 'cancelled':
                raise asyncio.CancelledError
            return None
        stand.capture.watcher = asyncio.ensure_future(watch())
        await asyncio.sleep(0.01)
        stand.texts[V] = playlist(1, 1)
        return await stand.capture.step()
    assert run(go()) is None


def test_endlist_in_main_playlist_ends_stream(stand):
    """Последние номера плейлиста с ENDLIST всё равно ставятся в стек."""
    assert stand.step(av=playlist(1, 2, ended=True)) == (ENDED, None)
    assert stand.numbers() == [1, 2]


def test_endlist_of_audio_does_not_end_stream(split):
    assert split.step(video=playlist(1, 2), audio=playlist(1, 2, ended=True)) is None


# ------------------------------------------------------------------ пропажа видеопотока

def fed(s: Stand, **texts):
    s.step(**(texts or {'av': playlist(1, 2)}))
    s.load_all()


def test_single_failure_does_not_ask_adapter(stand):
    fed(stand)
    stand.clock.advance(15)
    assert stand.step(av=None) is None and stand.asked == []


def test_silence_asks_adapter(stand):
    fed(stand)
    stand.clock.advance(15.1)
    stand.answers = [OFFLINE]
    assert stand.step() == (ENDED, None)


def test_growing_playlist_without_downloads_is_silence_too(stand):
    """Плейлист растёт, но не скачивается ничего. Через NO_SEGMENTS_TIMEOUT с начала захвата спрашивается адаптер."""
    start = stand.clock()
    for n in range(1, 8):
        stand.step(av=playlist(n, 2))
        stand.clock.advance(3)
    assert stand.asked == [start + 18]


def test_one_silent_track_is_enough(split):
    fed(split, video=playlist(1, 2), audio=playlist(1, 2))
    split.clock.advance(10)
    split.step(video=playlist(1, 5), audio=None)
    split.load_all()                                         # видео качается, звук молчит
    split.clock.advance(5.1)
    split.answers = [PRIVATE]
    assert split.step() == (PRIVATE_END, None)


def test_private_and_offline_answers(stand):
    fed(stand)
    stand.clock.advance(16)
    stand.answers = [PRIVATE]
    assert stand.step() == (PRIVATE_END, None)


def test_live_answer_gives_fresh_addresses_and_restarts_timer(stand, db):
    """LIVE со ссылками, а сегментов всё нет. Следующий вопрос — через NO_SEGMENTS_TIMEOUT после ответа."""
    fed(stand)
    stand.clock.advance(16)
    stand.answers = [live('https://edge.test/new.m3u8', height=720), live(V)]
    assert stand.step() is None
    asked = stand.clock()
    row = stand.record()
    assert (row['media_url'], row['height'], row['status']) == ('https://edge.test/new.m3u8', 720, 'RECORDING')
    stand.read.clear()
    stand.clock.advance(3)
    stand.step()
    assert stand.read == ['https://edge.test/new.m3u8'] and stand.asked == [asked]
    stand.clock.advance(12)                                  # ровно 15 секунд после ответа
    stand.step()
    assert stand.asked == [asked]
    stand.clock.advance(0.1)
    stand.step()
    assert len(stand.asked) == 2


def test_new_segments_use_new_height(stand):
    fed(stand)
    stand.clock.advance(16)
    stand.answers = [live('https://edge.test/new.m3u8', height=720)]
    stand.step()
    stand.texts['https://edge.test/new.m3u8'] = playlist(1, 3)
    run(stand.capture.step())
    assert [(t.seq, t.height) for t in stand.stack] == [(3, 720)]


@pytest.mark.parametrize('answer', [UNKNOWN, LIVE_EMPTY])
def test_unknown_keeps_addresses_and_repeats_after_interval(stand, answer):
    """UNKNOWN и LIVE с пустым qualities — одно и то же: прежние ссылки, следующий вопрос через LOST_CHECK_INTERVAL."""
    fed(stand)
    stand.clock.advance(16)
    stand.answers = [answer, answer, OFFLINE]
    assert stand.step() is None
    first = stand.clock()
    assert stand.record()['media_url'] == V
    stand.clock.advance(29.9)
    assert stand.step() is None and stand.asked == [first]
    stand.clock.advance(0.1)
    assert stand.step() is None and len(stand.asked) == 2
    stand.clock.advance(30)
    assert stand.step() == (ENDED, None)


def test_playlists_are_read_while_adapter_is_silent(stand):
    fed(stand)
    stand.clock.advance(16)
    stand.step()
    stand.read.clear()
    stand.clock.advance(3)
    stand.step()
    assert stand.read == [V]


def test_segment_after_silence_resets_everything(stand):
    fed(stand)
    stand.clock.advance(16)
    stand.step()
    stand.step(av=playlist(1, 4))
    stand.load_all()
    stand.clock.advance(15)
    stand.step()
    assert len(stand.asked) == 1
    stand.clock.advance(0.1)
    stand.step()
    assert len(stand.asked) == 2                             # вопрос сразу, не через LOST_CHECK_INTERVAL от прошлого


@pytest.mark.parametrize('answer', [UNKNOWN, LIVE_EMPTY, live()])
def test_broadcast_lost_after_timeout(stand, answer):
    """При любом ответе, в том числе LIVE: нет новых сегментов дольше BROADCAST_LOST_TIMEOUT — поиск другого канала."""
    fed(stand)
    stand.answers = [answer] * 50
    result = None
    for _ in range(60):
        stand.clock.advance(5)
        result = stand.step()
        if result or stand.clock() >= 1000 + 300:
            break
    assert result is None
    stand.clock.advance(0.1)
    assert stand.step() == (LOST, None)


def test_lost_counts_from_capture_start_without_segments(stand):
    stand.answers = [UNKNOWN] * 50
    stand.step(av=playlist(1, 2))
    stand.clock.advance(300)
    assert stand.step() is None
    stand.clock.advance(1)
    assert stand.step() == (LOST, None)


def test_lost_counts_any_track(split):
    """Отсчёт — с последнего успешного сегмента любой дорожки."""
    split.answers = [UNKNOWN] * 50
    fed(split, video=playlist(1, 2), audio=playlist(1, 2))
    split.clock.advance(200)
    split.step(video=playlist(1, 4), audio=None)
    split.load_all('video')
    split.clock.advance(150)
    assert split.step() is None
    split.clock.advance(151)
    assert split.step() == (LOST, None)


def test_resume_counts_from_its_own_start(stand):
    """Продолжение после паузы: время до паузы в пропажу не идёт."""
    fed(stand)
    stand.clock.advance(1000)
    stand.start(sites.Quality(V, 1080), after_pause=True)
    stand.clock.advance(14)
    assert stand.step(av=None) is None and stand.asked == []


def test_deleted_record_stops_capture(stand, db):
    db.run('DELETE FROM record')
    assert stand.step(av=playlist(1, 1)) == (STOP, None)


# ------------------------------------------------------------------ цикл записи

def test_run_stops_side_tasks(stand, monkeypatch):
    """Проверки для интерфейса и фоновая проверка main идут параллельно и останавливаются вместе с записью."""
    started, stopped = [], []

    def side(name):
        async def work(*a):
            started.append(name)
            try:
                await asyncio.sleep(100)
            finally:
                stopped.append(name)
        return work
    monkeypatch.setattr(stand.rec, 'display_checks', side('display'))
    monkeypatch.setattr(stand.rec, 'watch_main', side('watch'))
    slept = []

    async def nap(seconds):
        slept.append(seconds)
        stand.texts[V] = playlist(1, 2, ended=True)
        await asyncio.sleep(0)
    monkeypatch.setattr(stand.capture, 'sleep', nap)
    stand.texts[V] = playlist(1, 1)

    async def go():
        result = await stand.capture.run()
        await asyncio.sleep(0.01)
        return result
    assert run(go()) == (ENDED, None)
    assert sorted(started) == sorted(stopped) == ['display', 'watch'] and slept == [3]


def test_watcher_is_restarted_if_it_found_main_during_verification(cfg, db, monkeypatch):
    """Фоновая проверка сработала во время проверки нового канала: сигнал отложен, не потерян."""
    s = Stand(cfg, db, verify=True)

    async def go():
        async def found():
            return 'main', 'check'
        s.capture.watcher = asyncio.ensure_future(found())
        await asyncio.sleep(0)
        s.texts[V] = playlist(1, 0)
        assert await s.capture.step() is None
        s.texts[V] = playlist(1, 1)
        return await s.capture.step()
    assert run(go()) == (MAIN, ('main', 'check'))


def test_disk_module_is_used_with_threshold(db, cfg, monkeypatch):
    set_disk(monkeypatch, free_gb=5)
    assert not disk.is_full(db, cfg.segments_dir)
    db.run('UPDATE setting SET disk_min_free_gb = 5')
    assert disk.is_full(db, cfg.segments_dir)


def test_fixture_channel_helper(db):
    sid, cid, _ = streamer_with_record(db)
    assert add_channel(db, sid, position=1) != cid
