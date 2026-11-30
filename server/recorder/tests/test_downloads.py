"""Скачивание сегментов с сайта: стеки записей, доли, повторы, срок задания (functions/download-site-segments.md)."""
import asyncio

import httpx
import pytest

from app.downloads import Downloader, Task
from helpers_recorder import (Clock, add_record, make_cfg, put_file, run, segments, settle, streamer_with_record)


def read_timeout(request: httpx.Request) -> float | None:
    """Таймаут порции, который Recorder передал httpx в запросе."""
    return request.extensions.get('timeout', {}).get('read')


async def wait(seconds: float, limit: float | None):
    """Пауза сайта. Длиннее таймаута порции — как httpx: ReadTimeout по истечении таймаута."""
    if limit is not None and seconds > limit:
        await asyncio.sleep(limit)
        raise httpx.ReadTimeout('нет порции дольше таймаута')
    await asyncio.sleep(seconds)


class Site:
    """Сайт: адрес → содержимое, код ошибки, исключение или список порций (число — пауза в секундах).
    Таймаут порции из запроса соблюдается так же, как его соблюдает httpx."""

    def __init__(self):
        self.answers: dict[str, list] = {}
        self.requests: list[str] = []
        self.active = 0
        self.peak = 0
        self.gate: dict[str, asyncio.Event] = {}
        self.delay = 0.0

    def set(self, url: str, *answers):
        """Ответы по порядку запросов, последний повторяется."""
        self.answers[url] = list(answers)

    async def handler(self, request: httpx.Request):
        url = str(request.url)
        self.requests.append(url)
        self.active += 1
        self.peak = max(self.peak, self.active)
        limit = read_timeout(request)
        try:
            if self.delay:
                await wait(self.delay, limit)
            if url in self.gate:
                try:
                    await asyncio.wait_for(self.gate[url].wait(), limit)
                except TimeoutError:
                    raise httpx.ReadTimeout('нет ответа дольше таймаута') from None
            queue = self.answers.get(url, [b'data'])
            answer = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(answer, Exception):
                raise answer
            if isinstance(answer, int):
                return httpx.Response(answer)
            if isinstance(answer, list):
                return httpx.Response(200, stream=Chunks(answer, limit))
            return httpx.Response(200, content=answer)
        finally:
            self.active -= 1


class Chunks(httpx.AsyncByteStream):
    def __init__(self, parts, limit: float | None = None):
        self.parts = parts
        self.limit = limit

    async def __aiter__(self):
        for part in self.parts:
            if callable(part):
                part()
            elif isinstance(part, float):
                await wait(part, self.limit)
            elif isinstance(part, Exception):
                raise part
            else:
                yield part


@pytest.fixture
def site():
    return Site()


@pytest.fixture
def clock():
    return Clock()


def downloader(cfg, db, site, clock) -> Downloader:
    return Downloader(cfg, db, httpx.AsyncClient(transport=httpx.MockTransport(site.handler)), clock)


def seg(clock, rid, seq, *, track='av', ext='ts', init=None, height=1080, after_pause=False, duration=2.0) -> Task:
    return Task(kind='segment', record_id=rid, track=track, url=f'https://s/{rid}/{track}/{seq}', added_at=clock(), seq=seq,
                ext=ext, duration=duration, height=height, init_file=init, after_pause=after_pause)


def init(clock, rid, name='init_1.mp4', track='video') -> Task:
    return Task(kind='init', record_id=rid, track=track, url=f'https://s/{rid}/{track}/{name}', added_at=clock(),
                init_file=name)


def path(cfg, rid, track, name):
    return cfg.segments_dir / str(rid) / track / name


async def work(d: Downloader):
    """Пул качает всё, что есть в стеках."""
    d.start()
    for _ in range(400):
        await asyncio.sleep(0.005)
        if not any(m.stack or m.loads for m in d.records.values()):
            break
    await d.stop()


# ------------------------------------------------------------------ пункт 1: стеки и доли

def test_stack_gives_newest_first_and_init_on_top(cfg, db, site, clock):
    _, _, rid = streamer_with_record(db)
    d = downloader(cfg, db, site, clock)
    d.open(rid)
    d.push(rid, [seg(clock, rid, 1), seg(clock, rid, 2)], [])
    d.push(rid, [seg(clock, rid, 3)], [init(clock, rid, 'init_3.mp4')])
    assert [(t.kind, t.seq) for t in (d.take(), d.take(), d.take(), d.take())] == [
        ('init', None), ('segment', 3), ('segment', 2), ('segment', 1)]
    assert d.take() is None


def test_taken_task_moves_to_loads(cfg, db, site, clock):
    _, _, rid = streamer_with_record(db)
    d = downloader(cfg, db, site, clock)
    d.open(rid)
    d.push(rid, [seg(clock, rid, 1)], [])
    task = d.take()
    assert d.records[rid].stack == [] and d.records[rid].loads == {task}


@pytest.mark.parametrize('records, connections, share', [(1, 60, 60), (10, 60, 6), (11, 60, 5), (7, 60, 8), (61, 60, 1),
                                                         (5, 3, 1)])
def test_share(cfg, db, site, clock, tmp_path, records, connections, share):
    """SITE_CONNECTIONS, делённое на число стеков, с округлением вниз, не меньше 1."""
    d = downloader(make_cfg(tmp_path, site_connections=connections), db, site, clock)
    for rid in range(records):
        d.open(rid)
    assert d.share() == share


def test_record_cannot_take_more_than_its_share(tmp_path, db, site, clock):
    """У одного стримера зависло всё. Он занимает не больше своей доли, остальные качаются."""
    sid, cid, stuck = streamer_with_record(db)
    other = add_record(db, cid, sid)
    d = downloader(make_cfg(tmp_path, site_connections=6), db, site, clock)
    d.open(stuck)
    d.open(other)
    d.push(stuck, [seg(clock, stuck, n) for n in range(1, 10)], [])
    d.push(other, [seg(clock, other, n) for n in range(1, 10)], [])
    taken = [d.take() for _ in range(6)]
    assert d.take() is None
    assert sorted(t.record_id for t in taken) == [stuck] * 3 + [other] * 3


def test_paused_record_without_tasks_still_counts_in_share(tmp_path, db, site, clock):
    """Стек есть у записи от начала до пункта 6, в том числе на паузе."""
    sid, cid, rid = streamer_with_record(db)
    paused = add_record(db, cid, sid, status='PAUSED')
    d = downloader(make_cfg(tmp_path, site_connections=4), db, site, clock)
    d.open(rid)
    d.open(paused)
    d.push(rid, [seg(clock, rid, n) for n in range(1, 5)], [])
    assert d.share() == 2 and [d.take() is not None for _ in range(3)] == [True, True, False]


def test_new_record_lowers_share_but_keeps_started_loads(tmp_path, db, site, clock):
    sid, cid, rid = streamer_with_record(db)
    d = downloader(make_cfg(tmp_path, site_connections=4), db, site, clock)
    d.open(rid)
    d.push(rid, [seg(clock, rid, n) for n in range(1, 9)], [])
    started = [d.take() for _ in range(4)]
    second = add_record(db, cid, sid)
    d.open(second)
    d.push(second, [seg(clock, second, 1)], [])
    assert d.records[rid].loads == set(started) and d.share() == 2
    assert d.take() is None                                  # свободных загрузчиков нет, начатое не обрывается
    d.records[rid].loads.remove(started[0])
    assert d.take().record_id == second                      # место достаётся новой записи: у первой больше доли
    d.records[rid].loads.remove(started[1])
    assert d.take() is None                                  # у первой ровно её доля, у второй стек пуст


def test_share_grows_when_stack_is_removed(tmp_path, db, site, clock):
    sid, cid, rid = streamer_with_record(db)
    d = downloader(make_cfg(tmp_path, site_connections=4), db, site, clock)
    d.open(rid)
    d.open(add_record(db, cid, sid, status='FINISHED'))
    assert d.share() == 2
    d.settle(rid + 1)
    assert d.share() == 4


def test_pool_never_exceeds_connections(tmp_path, db, site, clock):
    sid, cid, _ = streamer_with_record(db)
    cfg = make_cfg(tmp_path, site_connections=3)
    site.delay = 0.01

    async def go():
        d = downloader(cfg, db, site, clock)
        for _ in range(5):
            rid = add_record(db, cid, sid)
            d.open(rid)
            d.push(rid, [seg(clock, rid, n) for n in (1, 2, 3)], [])
        await work(d)
    run(go())
    assert 1 < site.peak <= 3 and len(db.all('SELECT * FROM segment')) == 15


# ------------------------------------------------------------------ пункт 2: проверка задания

def test_old_task_is_dropped_without_request(cfg, db, site, clock):
    _, _, rid = streamer_with_record(db)

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        clock.advance(121)
        await d.process(d.take())
        assert d.records[rid].loads == set()
    run(go())
    assert site.requests == [] and segments(db, rid) == []


def test_task_younger_than_max_age_is_downloaded(cfg, db, site, clock):
    _, _, rid = streamer_with_record(db)

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        clock.advance(119)
        await d.process(d.take())
    run(go())
    assert segments(db, rid) == [1]


def test_task_of_deleted_record_is_dropped(cfg, db, site, clock):
    _, _, rid = streamer_with_record(db)

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        db.run('DELETE FROM record')
        await d.process(d.take())
        assert rid not in d.records                          # стек удалён вместе с записью
    run(go())
    assert site.requests == []


# ------------------------------------------------------------------ пункты 3 и 4: файл и результат

def test_segment_is_saved_with_all_fields(cfg, db, site, clock):
    _, cid, rid = streamer_with_record(db)
    site.set(f'https://s/{rid}/video/9744', b'12345')

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 9744, track='video', ext='m4s', init='init_9744.mp4', height=720, after_pause=True,
                         duration=1.5)], [])
        await d.process(d.take())
        assert d.records[rid].last_new == {'video': clock()}
    run(go())
    assert path(cfg, rid, 'video', '9744.m4s').read_bytes() == b'12345'
    assert list(path(cfg, rid, 'video', '').glob('*.part')) == []
    row = db.one('SELECT * FROM segment')
    created = row.pop('created_at')
    assert row == {'record_id': rid, 'track': 'video', 'seq': 9744, 'ext': 'm4s', 'duration': 1.5, 'size': 5,
                   'height': 720, 'after_pause': 1, 'downloaded': 0, 'init_file': 'init_9744.mp4'}
    assert db.one('SELECT last_live_at FROM channel WHERE id = ?', cid)['last_live_at'] == created


def test_unknown_height_is_stored_as_zero(cfg, db, site, clock):
    _, _, rid = streamer_with_record(db)

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1, height=None)], [])
        await d.process(d.take())
    run(go())
    assert db.one('SELECT height FROM segment')['height'] == 0


def test_init_file_changes_nothing_in_base(cfg, db, site, clock):
    _, cid, rid = streamer_with_record(db)
    site.set(f'https://s/{rid}/video/init_1.mp4', b'moov')

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [], [init(clock, rid)])
        await d.process(d.take())
        assert d.records[rid].last_new == {}
    run(go())
    assert path(cfg, rid, 'video', 'init_1.mp4').read_bytes() == b'moov'
    assert segments(db, rid) == []
    assert db.one('SELECT last_live_at FROM channel WHERE id = ?', cid)['last_live_at'] is None


def test_segments_are_saved_in_any_order(cfg, db, site, clock):
    """№41 завис, №42 скачался. В базе строка №42. Позже скачался №41 — его строка вставляется с номером 41."""
    _, _, rid = streamer_with_record(db)

    async def go():
        d = downloader(cfg, db, site, clock)
        site.gate[f'https://s/{rid}/av/41'] = asyncio.Event()
        d.open(rid)
        d.push(rid, [seg(clock, rid, 41), seg(clock, rid, 42)], [])
        d.start()
        await asyncio.sleep(0.05)
        assert segments(db, rid) == [42]
        site.gate[f'https://s/{rid}/av/41'].set()
        await asyncio.sleep(0.05)
        assert segments(db, rid) == [41, 42]
        await d.stop()
    run(go())


def test_number_comes_from_playlist_not_from_order(cfg, db, site, clock):
    """№9800 скачан раньше №9790. Номера в базе — из плейлиста."""
    _, _, rid = streamer_with_record(db)
    site.set(f'https://s/{rid}/av/9790', [0.02, b'late'])

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 9790), seg(clock, rid, 9800)], [])
        await work(d)
    run(go())
    assert path(cfg, rid, 'av', '9790.ts').read_bytes() == b'late' and segments(db, rid) == [9790, 9800]


def test_pool_takes_fresh_numbers_first_after_stall(tmp_path, db, site, clock):
    """Загрузчики освободились — берут сверху свежие номера."""
    _, _, rid = streamer_with_record(db)
    cfg = make_cfg(tmp_path, site_connections=1)

    async def go():
        d = downloader(cfg, db, site, clock)
        site.gate[f'https://s/{rid}/av/1'] = asyncio.Event()
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        d.start()
        await settle()
        d.push(rid, [seg(clock, rid, 2), seg(clock, rid, 3)], [])
        site.gate[f'https://s/{rid}/av/1'].set()
        await asyncio.sleep(0.05)
        await d.stop()
    run(go())
    assert [u.rsplit('/', 1)[1] for u in site.requests] == ['1', '3', '2']


# ------------------------------------------------------------------ повторы

@pytest.mark.parametrize('failure', [404, 500, httpx.ConnectError('x'), httpx.ReadTimeout('x'),
                                     ['часть'.encode().ljust(4, b'x'), httpx.RemoteProtocolError('оборвалось')]])
def test_failed_attempt_is_repeated(cfg, db, site, clock, failure):
    _, _, rid = streamer_with_record(db)
    site.set(f'https://s/{rid}/av/1', failure, failure, b'ok')

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        await d.process(d.take())
    run(go())
    assert len(site.requests) == 3 and path(cfg, rid, 'av', '1.ts').read_bytes() == b'ok'
    assert segments(db, rid) == [1]


def test_three_failures_leave_a_gap_and_others_do_not_wait(cfg, db, site, clock, caplog):
    _, _, rid = streamer_with_record(db)
    site.set(f'https://s/{rid}/av/2', 500)

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, n) for n in (1, 2, 3)], [])
        await work(d)
    run(go())
    assert site.requests.count(f'https://s/{rid}/av/2') == 3
    assert segments(db, rid) == [1, 3]
    assert list(path(cfg, rid, 'av', '').glob('2.*')) == []
    assert caplog.text.count('2.ts') >= 1                    # причина в логе


def test_init_has_its_own_attempts(cfg, db, site, clock):
    """Начальный файл не скачался за пять попыток. Сегменты сохраняются с его именем."""
    _, _, rid = streamer_with_record(db)
    site.set(f'https://s/{rid}/video/init_1.mp4', 500)

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1, track='video', ext='m4s', init='init_1.mp4')], [init(clock, rid)])
        await work(d)
        assert not d.queued(rid, 'video', 'init_1.mp4')      # следующий проход поставит его снова
    run(go())
    assert site.requests.count(f'https://s/{rid}/video/init_1.mp4') == 5
    assert db.one('SELECT seq, init_file FROM segment') == {'seq': 1, 'init_file': 'init_1.mp4'}


def test_attempts_settings(tmp_path, db, site, clock):
    _, _, rid = streamer_with_record(db)
    cfg = make_cfg(tmp_path, site_segment_attempts=1, site_init_attempts=2)
    site.set(f'https://s/{rid}/av/1', 500)
    site.set(f'https://s/{rid}/video/init_1.mp4', 500)

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [init(clock, rid)])
        await work(d)
    run(go())
    assert len(site.requests) == 3


def test_silence_longer_than_timeout_fails_attempt(tmp_path, db, site, clock):
    """За SITE_SEGMENT_TIMEOUT не пришло ни одной порции — попытка не удалась."""
    _, _, rid = streamer_with_record(db)
    site.set(f'https://s/{rid}/av/1', [b'one', 1.0, b'two'], b'ok')

    async def go():
        d = downloader(make_cfg(tmp_path, site_segment_timeout=0.05), db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        await d.process(d.take())
    run(go())
    assert len(site.requests) == 2 and db.one('SELECT size FROM segment')['size'] == 2


def test_silence_before_answer_fails_attempt(tmp_path, db, site, clock):
    _, _, rid = streamer_with_record(db)

    async def go():
        site.gate[f'https://s/{rid}/av/1'] = asyncio.Event()
        d = downloader(make_cfg(tmp_path, site_segment_timeout=0.02), db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        await d.process(d.take())
    run(go())
    assert len(site.requests) == 3 and segments(db, rid) == []


def test_slow_but_steady_download_is_not_interrupted(tmp_path, db, site, clock):
    _, _, rid = streamer_with_record(db)
    site.set(f'https://s/{rid}/av/1', [0.06, b'a', 0.06, b'b', 0.06, b'c', 0.06, b'd', 0.06, b'e', 0.06, b'f'])

    async def go():
        d = downloader(make_cfg(tmp_path, site_segment_timeout=0.25), db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        await d.process(d.take())
    run(go())
    assert len(site.requests) == 1 and db.one('SELECT size FROM segment')['size'] == 6


def test_dripping_download_is_cut_by_task_age(cfg, db, site, clock):
    """Данные идут по капле больше двух минут — загрузка обрывается, номер остаётся пропуском."""
    _, _, rid = streamer_with_record(db)
    site.set(f'https://s/{rid}/av/1', [b'a', lambda: clock.advance(121), b'b', b'c'])

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        await d.process(d.take())
    run(go())
    assert len(site.requests) == 1 and segments(db, rid) == []
    assert list(path(cfg, rid, 'av', '').glob('*')) == []


def test_silent_site_is_cut_by_segment_timeout_then_task_age(tmp_path, db, site, caplog):
    """Сайт замолчал: попытку заканчивает таймаут порции httpx, а не срок задания. Следующая попытка не начинается,
    если срок задания вышел."""
    import time
    _, _, rid = streamer_with_record(db)
    site.set(f'https://s/{rid}/av/1', [b'a', 15.0, b'b'])

    async def go():
        d = downloader(make_cfg(tmp_path, site_task_max_age=0.3, site_segment_timeout=0.2), db, site, time.monotonic)
        d.open(rid)
        d.push(rid, [seg(time.monotonic, rid, 1)], [])
        started = time.monotonic()
        await d.process(d.take())
        return time.monotonic() - started
    assert run(go()) < 2
    assert len(site.requests) == 2 and segments(db, rid) == []
    assert 'вышел срок задания' in caplog.text


def test_request_is_not_cut_from_outside(tmp_path, db, clock):
    """Время запроса ограничивает только httpx: Recorder сам запрос не обрывает, даже если порция идёт дольше
    SITE_SEGMENT_TIMEOUT. Оборванный снаружи запрос оставлял соединение занятым в пуле."""
    _, _, rid = streamer_with_record(db)
    cancelled = []

    async def handler(request):
        try:
            await asyncio.sleep(0.3)                    # транспорт без таймаутов: ответ позже SITE_SEGMENT_TIMEOUT
        except asyncio.CancelledError:
            cancelled.append(1)
            raise
        return httpx.Response(200, stream=Chunks([b'a', 0.3, b'b']))

    async def go():
        d = Downloader(make_cfg(tmp_path, site_segment_timeout=0.1), db,
                       httpx.AsyncClient(transport=httpx.MockTransport(handler)), clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        await d.process(d.take())
    run(go())
    assert cancelled == [] and db.one('SELECT size FROM segment')['size'] == 2


def test_segment_timeout_is_given_to_httpx(tmp_path, db, clock):
    _, _, rid = streamer_with_record(db)
    timeouts = []

    async def handler(request):
        timeouts.append(request.extensions['timeout'])
        return httpx.Response(200, content=b'a')

    async def go():
        d = Downloader(make_cfg(tmp_path, site_segment_timeout=7), db,
                       httpx.AsyncClient(transport=httpx.MockTransport(handler)), clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        await d.process(d.take())
    run(go())
    assert timeouts == [{'connect': 7, 'read': 7, 'write': 7, 'pool': 7}]


def test_age_is_checked_between_attempts(cfg, db, site, clock):
    _, _, rid = streamer_with_record(db)
    site.set(f'https://s/{rid}/av/1', [lambda: clock.advance(121), httpx.ReadError('x')], b'ok')

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        await d.process(d.take())
    run(go())
    assert len(site.requests) == 1 and segments(db, rid) == []


# ------------------------------------------------------------------ пункт 6: стек завершённой записи

def test_last_segment_of_finished_record_removes_stack(tmp_path, db, site, clock):
    """Запись завершена, скачан последний сегмент её стека. Стек удалён, доля остальных выросла."""
    sid, cid, rid = streamer_with_record(db)
    other = add_record(db, cid, sid)

    async def go():
        d = downloader(make_cfg(tmp_path, site_connections=4), db, site, clock)
        d.open(rid)
        d.open(other)
        d.push(rid, [seg(clock, rid, 1), seg(clock, rid, 2)], [])
        db.run("UPDATE record SET status = 'FINISHED' WHERE id = ?", rid)
        d.settle(rid)
        assert rid in d.records                              # остаток докачивается в фоне
        await d.process(d.take())
        assert rid in d.records
        await d.process(d.take())
        assert rid not in d.records and d.share() == 4
    run(go())
    assert segments(db, rid) == [1, 2]


def test_stack_of_finished_record_lives_while_loads_remain(cfg, db, site, clock):
    _, _, rid = streamer_with_record(db, status='FINISHED')
    d = downloader(cfg, db, site, clock)
    d.open(rid)
    d.push(rid, [seg(clock, rid, 1)], [])
    d.take()
    d.settle(rid)
    assert rid in d.records


@pytest.mark.parametrize('status', ['RECORDING', 'PAUSED'])
def test_empty_stack_of_active_record_stays(cfg, db, site, clock, status):
    _, _, rid = streamer_with_record(db, status=status)

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        await d.process(d.take())
        d.settle(rid)
        assert rid in d.records
    run(go())


def test_failed_task_frees_place_too(cfg, db, site, clock):
    _, _, rid = streamer_with_record(db, status='FINISHED')
    site.set(f'https://s/{rid}/av/1', 500)

    async def go():
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        await d.process(d.take())
        assert rid not in d.records
    run(go())


def test_discard_drops_stack_but_keeps_started_loads(cfg, db, site, clock):
    """При заполненном диске стек выбрасывается, скачанное остаётся."""
    _, _, rid = streamer_with_record(db)
    put_file(cfg, rid, 'av', '1.ts')
    d = downloader(cfg, db, site, clock)
    d.open(rid)
    d.push(rid, [seg(clock, rid, n) for n in (2, 3, 4)], [])
    loading = d.take()
    d.discard(rid)
    assert d.records[rid].stack == [] and d.records[rid].loads == {loading}
    assert path(cfg, rid, 'av', '1.ts').exists()


def test_queued_looks_in_stack_and_loads(cfg, db, site, clock):
    _, _, rid = streamer_with_record(db)
    d = downloader(cfg, db, site, clock)
    d.open(rid)
    assert not d.queued(rid, 'video', 'init_1.mp4')
    d.push(rid, [seg(clock, rid, 1, track='video', init='init_1.mp4')], [])
    assert not d.queued(rid, 'video', 'init_1.mp4')          # сегмент с этим именем — не сам файл
    d.push(rid, [], [init(clock, rid)])
    assert d.queued(rid, 'video', 'init_1.mp4') and not d.queued(rid, 'audio', 'init_1.mp4')
    d.take()
    assert d.queued(rid, 'video', 'init_1.mp4')


def test_stop_cancels_downloads(cfg, db, site, clock):
    """При остановке процесса стеки пропадают вместе с памятью."""
    _, _, rid = streamer_with_record(db)

    async def go():
        site.gate[f'https://s/{rid}/av/1'] = asyncio.Event()
        d = downloader(cfg, db, site, clock)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1)], [])
        d.start()
        await settle()
        await d.stop()
    run(go())
    assert segments(db, rid) == []


def test_unexpected_error_does_not_lose_the_loader(tmp_path, db, site, clock, monkeypatch):
    _, _, rid = streamer_with_record(db)
    cfg = make_cfg(tmp_path, site_connections=1)

    async def go():
        d = downloader(cfg, db, site, clock)
        saved, calls = d._save, []

        def save(task, size):
            calls.append(task.seq)
            if task.seq == 2:
                raise RuntimeError('база занята')
            saved(task, size)
        monkeypatch.setattr(d, '_save', save)
        d.open(rid)
        d.push(rid, [seg(clock, rid, 1), seg(clock, rid, 2)], [])
        await work(d)
        assert calls == [2, 1]
    run(go())
    assert segments(db, rid) == [1]
