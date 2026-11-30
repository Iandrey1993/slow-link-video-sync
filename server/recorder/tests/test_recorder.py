"""Слежение за стримером: проверка стрима, переходы между каналами, пауза, фоновая проверка main, запуск, очистка.

functions/check-stream.md, check-paused.md, watch-main.md, record-stream.md («Завершение и переход»), start-recorder.md,
cleanup-segments.md."""
import asyncio
import time

import pytest

from app import sites
from app.capture import EMPTY, ENDED, LOST, MAIN, PRIVATE as PRIVATE_END, STOP
from app.cleanup import clean_files
from app.downloads import Downloader, Task
from app.recorder import Recorder
from helpers_recorder import (LIVE_EMPTY, OFFLINE, PRIVATE, UNKNOWN, Clock, add_channel, add_record, add_segment,
                              add_streamer, live, make_cfg, put_file, run, set_disk, settle, streamer_with_record)


@pytest.fixture(autouse=True)
def space(monkeypatch):
    set_disk(monkeypatch)


class Stand:
    """Recorder с подставными ответами адаптера и записью видеопотока."""

    def __init__(self, cfg, db):
        self.db, self.cfg, self.clock = db, cfg, Clock()
        self.downloads = Downloader(cfg, db, None, self.clock)
        self.rec = Recorder(cfg, db, self.downloads, None, self.clock)
        self.answers: dict[int, object] = {}       # канал → ответ или список ответов
        self.asked: list[int] = []
        self.slept: list[float] = []
        self.captured: list[tuple] = []            # (канал, запись, after_pause, verify)
        self.ends: list = []                       # чем заканчивается каждый видеопоток
        real = self.rec.check

        async def check(channel):
            self.asked.append(channel['id'])
            return await real(channel)
        self.rec.check = check

        async def capture(sid, channel, rid, quality, after_pause, verify):
            self.captured.append((channel['id'], rid, after_pause, verify))
            end = self.ends.pop(0)
            if callable(end):
                end = end()
            return end if isinstance(end, tuple) else (end, None)
        self.rec.record_stream = capture

        async def sleep(sid, seconds):
            self.slept.append(seconds)
        self.rec.sleep = sleep

    def patch_adapter(self, monkeypatch):
        by_url = {c['url']: c['id'] for c in self.db.all('SELECT * FROM channel')}
        self.cookies = []

        def check_live(name, url, cookies=None):
            self.cookies.append(cookies)
            answer = self.answers.get(by_url[url], OFFLINE)
            if isinstance(answer, list):
                answer = answer.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        monkeypatch.setattr(sites, 'check_live', check_live)

    def turn(self, sid):
        return run(self.rec.turn(sid))

    def rows(self):
        return self.db.all('SELECT id, channel_id, status, finish_reason FROM record ORDER BY id')

    def states(self):
        return [c['live_state'] for c in self.db.all('SELECT live_state FROM channel ORDER BY position')]


@pytest.fixture
def stand(cfg, db):
    return Stand(cfg, db)


def two_channels(stand, monkeypatch, record=1):
    sid = add_streamer(stand.db, record=record)
    main = add_channel(stand.db, sid, position=0)
    extra = add_channel(stand.db, sid, position=1, site='YouTube', adapter='youtube', title='TestB')
    stand.patch_adapter(monkeypatch)
    return sid, main, extra


# ------------------------------------------------------------------ проверка стрима, пункты 1 и 2

def test_all_channels_are_checked_in_order(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch)
    stand.turn(sid)
    assert stand.asked == [main, extra] and stand.states() == ['OFFLINE', 'OFFLINE'] and stand.rows() == []


def test_capture_off_updates_states_without_record(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch, record=0)
    stand.answers = {main: live(), extra: PRIVATE}
    stand.turn(sid)
    assert stand.states() == ['LIVE', 'PRIVATE'] and stand.rows() == [] and stand.captured == []


def test_first_open_channel_is_captured(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch)
    stand.answers = {main: LIVE_EMPTY, extra: live()}
    stand.ends = [ENDED]
    stand.turn(sid)
    assert [c[0] for c in stand.captured] == [extra] and stand.captured[0][2:] == (False, False)


def test_quality_is_chosen_by_record_max_height(tmp_path, db, monkeypatch):
    stand = Stand(make_cfg(tmp_path, record_max_height=720), db)
    sid, main, _ = two_channels(stand, monkeypatch)
    check = sites.LiveCheck(sites.LIVE, [sites.Quality('a', 1080, 9), sites.Quality('b', 720, 5, 'sound'),
                                         sites.Quality('c', 480, 3)])
    stand.answers = {main: [check, OFFLINE]}
    chosen = []

    async def capture(sid, channel, rid, quality, after_pause, verify):
        chosen.append(quality)
        return ENDED, None
    stand.rec.record_stream = capture
    stand.turn(sid)
    assert [(q.url, q.audio_url) for q in chosen] == [('b', 'sound')]


def test_main_is_preferred(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch)
    stand.answers = {main: [live(), OFFLINE], extra: [live(), OFFLINE]}
    stand.ends = [ENDED]
    stand.turn(sid)
    assert [c[0] for c in stand.captured] == [main]


def test_no_space_no_capture(stand, monkeypatch):
    sid, main, _ = two_channels(stand, monkeypatch)
    stand.answers = {main: live()}
    set_disk(monkeypatch, free_gb=2)
    stand.turn(sid)
    assert stand.captured == [] and stand.rows() == []


def test_unknown_streamer_ends_task(stand):
    assert stand.turn(99) is False


# ------------------------------------------------------------------ пункт 3: лесенка

def test_ladder(stand, monkeypatch):
    """Серия OFFLINE и UNKNOWN увеличивает интервал до последнего, появление LIVE или PRIVATE сбрасывает его."""
    sid, main, extra = two_channels(stand, monkeypatch, record=0)
    stand.answers = {extra: UNKNOWN}
    for _ in range(7):
        stand.turn(sid)
    assert stand.slept == [60, 180, 300, 600, 900, 900, 900]
    stand.slept.clear()
    stand.answers = {main: PRIVATE}
    stand.turn(sid)
    stand.turn(sid)
    stand.answers = {}
    stand.turn(sid)
    stand.turn(sid)
    assert stand.slept == [60, 60, 60, 180]


def test_streamers_have_their_own_ladders(stand, monkeypatch):
    first, _, _ = two_channels(stand, monkeypatch, record=0)
    second = add_streamer(stand.db)
    add_channel(stand.db, second)
    stand.patch_adapter(monkeypatch)
    stand.turn(first)
    stand.turn(first)
    stand.turn(second)
    assert stand.slept == [60, 180, 60]


def test_private_with_capture_on_has_own_interval(stand, monkeypatch):
    sid, _, extra = two_channels(stand, monkeypatch)
    stand.cfg.__dict__['private_check_interval'] = 45
    stand.answers = {extra: PRIVATE}
    stand.turn(sid)
    assert stand.slept == [45]


def test_after_capture_next_check_is_by_schedule(stand, monkeypatch):
    sid, main, _ = two_channels(stand, monkeypatch)
    stand.answers = {main: live()}
    stand.ends = [ENDED]
    stand.turn(sid)
    assert len(stand.captured) == 1 and stand.slept == [60]


def test_paused_record_is_not_followed_by_sleep(stand, monkeypatch):
    sid, main, _ = two_channels(stand, monkeypatch)
    stand.answers = {main: live()}
    stand.ends = [PRIVATE_END]
    stand.turn(sid)
    assert stand.slept == [] and stand.rows()[0]['status'] == 'PAUSED'


# ------------------------------------------------------------------ пункт 4: проверки во время записи

def test_display_checks_update_states_only(stand, monkeypatch):
    """Ответ PRIVATE или OFFLINE меняет состояние в интерфейсе без переключения захвата."""
    sid, main, extra = two_channels(stand, monkeypatch)
    add_record(stand.db, main, sid)
    stand.answers = {main: PRIVATE, extra: live()}
    naps = []

    async def nap(seconds):
        naps.append(seconds)
        if len(naps) == 2:
            raise asyncio.CancelledError
    monkeypatch.setattr(stand.rec, 'nap', nap)
    with pytest.raises(asyncio.CancelledError):
        run(stand.rec.display_checks(sid))
    assert stand.states() == ['PRIVATE', 'LIVE'] and stand.rows()[0]['status'] == 'RECORDING'
    assert naps[0] == 60


# ------------------------------------------------------------------ пункт 5: аварийное завершение задачи

def test_crashed_task_restarts_in_a_minute(stand, monkeypatch):
    sid, _, _ = two_channels(stand, monkeypatch)
    naps, turns = [], []

    async def turn(_sid):
        turns.append(1)
        if len(turns) == 1:
            raise RuntimeError('сбой')
        return False

    async def nap(seconds):
        naps.append(seconds)
    monkeypatch.setattr(stand.rec, 'turn', turn)
    monkeypatch.setattr(stand.rec, 'nap', nap)

    async def go():
        stand.rec.ensure(sid)
        await asyncio.sleep(0.05)
    run(go())
    assert naps == [60] and len(turns) == 2


def test_recording_left_without_task_continues_with_gap_mark(stand, monkeypatch):
    sid, main, _ = two_channels(stand, monkeypatch)
    rid = add_record(stand.db, main, sid)
    stand.downloads.open(rid)
    stand.answers = {main: live()}
    stand.ends = [PRIVATE_END]
    stand.turn(sid)
    assert stand.captured == [(main, rid, True, False)]


@pytest.mark.parametrize('answer', [UNKNOWN, LIVE_EMPTY])
def test_unknown_after_crash_waits_lost_interval(stand, monkeypatch, answer):
    sid, main, _ = two_channels(stand, monkeypatch)
    add_record(stand.db, main, sid)
    stand.answers = {main: answer}
    naps = []

    async def nap(seconds):
        naps.append(seconds)
    monkeypatch.setattr(stand.rec, 'nap', nap)
    stand.turn(sid)
    assert naps == [30] and stand.captured == [] and stand.rows()[0]['status'] == 'RECORDING'


@pytest.mark.parametrize('answer, status, reason', [(PRIVATE, 'PAUSED', None), (OFFLINE, 'FINISHED', 'BROADCAST_ENDED')])
def test_private_or_offline_after_crash(stand, monkeypatch, answer, status, reason):
    sid, main, _ = two_channels(stand, monkeypatch)
    add_record(stand.db, main, sid)
    stand.answers = {main: answer}
    stand.turn(sid)
    assert (stand.rows()[0]['status'], stand.rows()[0]['finish_reason']) == (status, reason)


def test_open_other_channel_after_crash(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch)
    add_record(stand.db, main, sid)
    stand.answers = {main: OFFLINE, extra: live()}
    stand.ends = [PRIVATE_END]
    stand.turn(sid)
    assert stand.rows()[0]['finish_reason'] == 'SWITCHED'
    assert stand.captured[0][0] == extra and stand.captured[0][3] is True


# ------------------------------------------------------------------ запрос состояния канала

def test_check_saves_state_and_time(stand, monkeypatch):
    sid, main, _ = two_channels(stand, monkeypatch)
    for answer, seen in ((OFFLINE, False), (UNKNOWN, False), (PRIVATE, True), (live(), True)):
        stand.db.run('UPDATE channel SET last_live_at = NULL, checked_at = NULL')
        stand.answers = {main: answer}
        got = run(stand.rec.check(stand.db.one('SELECT * FROM channel WHERE id = ?', main)))
        row = stand.db.one('SELECT * FROM channel WHERE id = ?', main)
        assert got is answer and row['live_state'] == answer.state and row['checked_at']
        assert bool(row['last_live_at']) is seen


def cookie(expires: int) -> str:
    return f'.x.tv\tTRUE\t/\tTRUE\t{expires}\tname\tvalue\n'


def test_cookies_are_passed_until_they_expire(stand, monkeypatch):
    sid, main, _ = two_channels(stand, monkeypatch)
    channel = stand.db.one('SELECT * FROM channel WHERE id = ?', main)
    stand.db.run("UPDATE channel SET auth_status = 'AUTHORIZED'")
    path = stand.rec.cookie_path(main)
    path.parent.mkdir(parents=True, exist_ok=True)
    run(stand.rec.check(channel))                            # файла нет — null
    good = cookie(int(time.time()) + 1000)
    path.write_text(good)
    run(stand.rec.check(channel))
    path.write_text(cookie(int(time.time()) - 5))
    run(stand.rec.check(channel))
    assert stand.cookies == [None, good, None] and not path.exists()
    assert stand.db.one('SELECT auth_status FROM channel WHERE id = ?', main)['auth_status'] == 'EXPIRED'


def test_broken_cookie_file_is_removed(stand, monkeypatch):
    sid, main, _ = two_channels(stand, monkeypatch)
    path = stand.rec.cookie_path(main)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('мусор', encoding='utf-8')
    run(stand.rec.check(stand.db.one('SELECT * FROM channel WHERE id = ?', main)))
    assert stand.cookies == [None] and not path.exists()


def test_session_cookies_never_expire(stand, monkeypatch):
    sid, main, _ = two_channels(stand, monkeypatch)
    path = stand.rec.cookie_path(main)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(cookie(0))
    run(stand.rec.check(stand.db.one('SELECT * FROM channel WHERE id = ?', main)))
    assert stand.cookies == [cookie(0)]


# ------------------------------------------------------------------ завершение и переход

def capture_main(stand, monkeypatch, ends, answers):
    sid, main, extra = two_channels(stand, monkeypatch)
    stand.ends = ends
    stand.answers = {main: [live(), *answers.get('main', [])], extra: [OFFLINE, *answers.get('extra', [])]}
    stand.turn(sid)
    return sid, main, extra


def test_switch_to_other_open_channel(stand, monkeypatch):
    """Найден открытый канал: прежняя запись SWITCHED, новая проверяется."""
    sid, main, extra = capture_main(stand, monkeypatch, [ENDED, PRIVATE_END], {'extra': [live(), OFFLINE], 'main': [OFFLINE]})
    assert [(r['channel_id'], r['finish_reason']) for r in stand.rows()] == [(main, 'SWITCHED'), (extra, None)]
    assert [(c[0], c[3]) for c in stand.captured] == [(main, False), (extra, True)]


@pytest.mark.parametrize('end', [PRIVATE_END, ENDED, LOST])
def test_search_skips_current_channel(stand, monkeypatch, end):
    sid, main, extra = capture_main(stand, monkeypatch, [end, STOP], {'extra': [live()]})
    assert stand.asked == [main, extra, extra] and stand.captured[1][0] == extra


def test_private_without_replacement_pauses(stand, monkeypatch):
    sid, main, _ = capture_main(stand, monkeypatch, [PRIVATE_END], {'extra': [OFFLINE]})
    row = stand.db.one('SELECT * FROM record')
    assert (row['status'], row['finish_reason'], row['media_url'], row['finished_at']) == ('PAUSED', None, None, None)
    assert stand.states()[0] == 'PRIVATE' and row['id'] in stand.downloads.records       # стек сохраняется


@pytest.mark.parametrize('end', [ENDED, LOST])
def test_end_without_replacement_finishes(stand, monkeypatch, end):
    sid, main, _ = capture_main(stand, monkeypatch, [end], {'extra': [OFFLINE]})
    row = stand.db.one('SELECT * FROM record')
    assert (row['status'], row['finish_reason'], row['media_url']) == ('FINISHED', 'BROADCAST_ENDED', None)
    assert row['finished_at'] and stand.states()[0] == 'OFFLINE'
    assert row['id'] not in stand.downloads.records          # стек пуст, загрузок нет


def test_main_signal_switches_at_once(stand, monkeypatch):
    """Смена main создаёт новую запись."""
    sid, main, extra = two_channels(stand, monkeypatch)
    stand.answers = {main: [OFFLINE, OFFLINE], extra: [live(), OFFLINE]}
    channel = stand.db.one('SELECT * FROM channel WHERE id = ?', main)
    stand.ends = [(MAIN, (channel, live())), ENDED]
    stand.turn(sid)
    assert [(r['channel_id'], r['finish_reason']) for r in stand.rows()] == [(extra, 'SWITCHED'), (main, 'BROADCAST_ENDED')]
    assert stand.captured[1][0] == main and stand.captured[1][3] is True


def test_remaining_stack_of_finished_record_is_downloaded(stand, monkeypatch):
    """Захват переходит на другой канал, в стеке прежней записи пять заданий: прежняя сразу FINISHED, новая начата."""
    sid, main, extra = two_channels(stand, monkeypatch)
    stand.answers = {main: [live(), OFFLINE], extra: [OFFLINE, live(), OFFLINE]}

    def first_end():
        rid = stand.captured[0][1]
        stand.downloads.push(rid, [Task('segment', rid, 'av', 'u', stand.clock(), seq=n, ext='ts') for n in range(5)], [])
        return ENDED
    stand.ends = [first_end, ENDED]
    stand.turn(sid)
    first, second = stand.rows()
    assert first['status'] == 'FINISHED' and second['channel_id'] == extra
    assert len(stand.downloads.records[first['id']].stack) == 5


def test_failed_verification_deletes_empty_record(stand, monkeypatch):
    """За SWITCH_DELAY на новом канале не было ни одного сегмента — пустая запись удалена, ищется следующий,
    не прошедшие проверку исключаются."""
    sid, main, extra = two_channels(stand, monkeypatch)
    third = add_channel(stand.db, sid, position=2, title='t')
    stand.patch_adapter(monkeypatch)
    stand.answers = {main: [live(), OFFLINE, OFFLINE], extra: [OFFLINE, live(), OFFLINE], third: [OFFLINE, live()]}
    stand.ends = [ENDED, EMPTY, ENDED]
    stand.turn(sid)
    assert [c[0] for c in stand.captured] == [main, extra, third]
    assert [r['channel_id'] for r in stand.rows()] == [main, third]
    assert stand.captured[1][1] not in stand.downloads.records
    # После неудачной проверки extra спрашиваются main и third, сам extra — нет.
    assert stand.asked == [main, extra, third, extra, main, third, main, extra]


def test_all_candidates_failed_verification(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch)
    stand.answers = {main: [live(), OFFLINE], extra: [OFFLINE, live()]}
    stand.ends = [ENDED, EMPTY]
    stand.turn(sid)
    assert [(r['channel_id'], r['status']) for r in stand.rows()] == [(main, 'FINISHED')] and stand.slept


def test_no_search_when_capture_is_not_allowed(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch)
    stand.answers = {main: live(), extra: [OFFLINE]}

    def end():
        set_disk(monkeypatch, free_gb=1)
        return ENDED
    stand.ends = [end]
    stand.turn(sid)
    assert stand.rows()[0]['finish_reason'] == 'BROADCAST_ENDED' and stand.asked.count(extra) == 1


def test_disk_full_stop_starts_nothing(stand, monkeypatch):
    sid, main, extra = capture_main(stand, monkeypatch, [STOP], {})
    assert len(stand.captured) == 1


def test_remaining_stack_at_disk_full_is_dropped(stand, monkeypatch):
    sid, main, _ = two_channels(stand, monkeypatch)
    rid = add_record(stand.db, main, sid)
    stand.downloads.open(rid)
    stand.downloads.push(rid, [Task('segment', rid, 'av', 'u', stand.clock(), seq=1, ext='ts')], [])
    stand.rec.finish(rid, main, 'DISK_FULL')
    assert rid not in stand.downloads.records


def test_finish_is_not_repeated(stand, monkeypatch):
    sid, main, _ = two_channels(stand, monkeypatch)
    rid = add_record(stand.db, main, sid, status='FINISHED', finished='t')
    stand.db.run("UPDATE record SET finish_reason = 'SWITCHED'")
    stand.rec.finish(rid, main, 'BROADCAST_ENDED')
    assert stand.db.one('SELECT finish_reason, finished_at FROM record') == {'finish_reason': 'SWITCHED', 'finished_at': 't'}


# ------------------------------------------------------------------ проверка записи на паузе

def paused(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch)
    rid = add_record(stand.db, main, sid, status='PAUSED')
    stand.downloads.open(rid)
    return sid, main, extra, rid


def test_pause_waits_private_interval(stand, monkeypatch):
    sid, main, extra, rid = paused(stand, monkeypatch)
    stand.answers = {main: PRIVATE}
    stand.turn(sid)
    assert stand.slept[0] == 60 and stand.asked == [main, extra]


def test_same_channel_opens_continues_record(stand, monkeypatch):
    sid, main, extra, rid = paused(stand, monkeypatch)
    stand.answers = {main: live()}

    def end():
        assert stand.rows()[0]['status'] == 'RECORDING'
        return PRIVATE_END
    stand.ends = [end]
    stand.turn(sid)
    assert stand.captured == [(main, rid, True, False)] and len(stand.rows()) == 1


def test_other_channel_opens_first(stand, monkeypatch):
    sid, main, extra, rid = paused(stand, monkeypatch)
    stand.answers = {main: PRIVATE, extra: [live(), OFFLINE]}
    stand.ends = [PRIVATE_END]
    stand.turn(sid)
    assert stand.rows()[0]['finish_reason'] == 'SWITCHED'
    assert stand.captured[0][0] == extra and stand.captured[0][2:] == (False, True)


def test_other_channel_waits_when_capture_is_forbidden(stand, monkeypatch):
    sid, main, extra, rid = paused(stand, monkeypatch)
    set_disk(monkeypatch, free_gb=1)
    stand.answers = {main: PRIVATE, extra: live()}
    stand.turn(sid)
    assert stand.rows()[0]['status'] == 'PAUSED' and stand.captured == []


def test_pause_channel_offline_finishes(stand, monkeypatch):
    sid, main, extra, rid = paused(stand, monkeypatch)
    stand.answers = {main: OFFLINE, extra: PRIVATE}
    stand.turn(sid)
    assert stand.rows()[0]['finish_reason'] == 'BROADCAST_ENDED' and stand.states()[0] == 'OFFLINE'
    assert rid not in stand.downloads.records


@pytest.mark.parametrize('answer', [PRIVATE, UNKNOWN, LIVE_EMPTY])
def test_pause_continues(stand, monkeypatch, answer):
    sid, main, extra, rid = paused(stand, monkeypatch)
    stand.answers = {main: answer, extra: OFFLINE}
    for _ in range(3):
        stand.turn(sid)
    assert stand.rows()[0]['status'] == 'PAUSED'


# ------------------------------------------------------------------ фоновая проверка main

def watch(stand, sid, channel_id):
    return run(stand.rec.watch_main(sid, channel_id))


def swap_main(stand, sid):
    """Главным сделали другой канал: то же, что POST /v1/channels/{id}/main."""
    stand.db.run('UPDATE channel SET position = 1 - position WHERE streamer_id = ?', sid)
    stand.rec.main_signal(sid).set()


def test_watch_on_main_only_waits(tmp_path, db, monkeypatch):
    """Запись идёт на main: проверка ждёт сигнала, запросов к сайту нет, сколько бы запись ни шла."""
    stand = Stand(make_cfg(tmp_path, main_private_check_interval=0.01, main_offline_check_interval=0.01), db)
    sid, main, _ = two_channels(stand, monkeypatch)
    stand.answers = {main: live()}

    async def go():
        task = asyncio.create_task(stand.rec.watch_main(sid, main))
        await asyncio.sleep(0.1)
        done = task.done()
        task.cancel()
        return done
    assert run(go()) is False and stand.asked == []


def test_new_main_is_checked_when_capture_is_on_former_main(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch)
    stand.answers = {extra: live()}

    async def go():
        task = asyncio.create_task(stand.rec.watch_main(sid, main))
        await settle()
        swap_main(stand, sid)
        return await task
    assert run(go())[0]['id'] == extra and stand.asked == [extra]


def test_closed_new_main_is_checked_by_interval(tmp_path, db, monkeypatch):
    """Новый main не в сети: захват остаётся на прежнем, новый проверяется по интервалу, пока не откроется."""
    stand = Stand(make_cfg(tmp_path, main_offline_check_interval=0.01), db)
    sid, main, extra = two_channels(stand, monkeypatch)
    stand.answers = {extra: [OFFLINE, OFFLINE, live()]}

    async def go():
        task = asyncio.create_task(stand.rec.watch_main(sid, main))
        await settle()
        swap_main(stand, sid)
        return await task
    assert run(go())[0]['id'] == extra and stand.asked == [extra] * 3


def test_main_returned_during_its_check(stand, monkeypatch):
    """Главным сделали B и, пока он проверялся, снова A: захват остаётся на A, проверка ждёт следующего сигнала."""
    sid, main, extra = two_channels(stand, monkeypatch)

    async def check(channel):
        stand.asked.append(channel['id'])
        stand.db.run('UPDATE channel SET position = 1 - position')
        return live()
    monkeypatch.setattr(stand.rec, 'check', check)

    async def go():
        task = asyncio.create_task(stand.rec.watch_main(sid, main))
        await settle()
        swap_main(stand, sid)
        await settle()
        done = task.done()
        task.cancel()
        return done
    assert run(go()) is False and stand.asked == [extra]


def test_signal_before_watch_is_not_lost(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch)
    stand.answers = {extra: live()}

    async def go():
        swap_main(stand, sid)
        return await stand.rec.watch_main(sid, main)
    assert run(go())[0]['id'] == extra


def test_watch_ends_without_channels(stand):
    assert watch(stand, 99, 1) is None


@pytest.mark.parametrize('state, interval', [('PRIVATE', 0.02), ('OFFLINE', 0.05), (None, 0.05), ('UNKNOWN', 0.05),
                                             ('LIVE', 0.05)])
def test_watch_interval_depends_on_main_state(tmp_path, db, monkeypatch, state, interval):
    cfg = make_cfg(tmp_path, main_private_check_interval=0.02, main_offline_check_interval=0.05)
    stand = Stand(cfg, db)
    sid, main, extra = two_channels(stand, monkeypatch)
    db.run('UPDATE channel SET live_state = ? WHERE id = ?', state, main)
    stand.answers = {main: live()}
    waited = []
    real = asyncio.wait_for

    async def wait_for(aw, timeout):
        waited.append(timeout)
        return await real(aw, timeout)
    monkeypatch.setattr('app.recorder.asyncio.wait_for', wait_for)
    channel, check = asyncio.run(stand.rec.watch_main(sid, extra))
    assert channel['id'] == main and check.qualities and waited == [interval]
    assert stand.asked == [main]                             # другие additional не проверяются


def test_watch_repeats_until_main_opens(tmp_path, db, monkeypatch):
    stand = Stand(make_cfg(tmp_path, main_private_check_interval=0.01, main_offline_check_interval=0.01), db)
    sid, main, extra = two_channels(stand, monkeypatch)
    stand.answers = {main: [OFFLINE, PRIVATE, LIVE_EMPTY, live()]}
    assert watch(stand, sid, extra)[0]['id'] == main and len(stand.asked) == 4


def test_new_main_is_checked_without_waiting(stand, monkeypatch):
    """Назначение нового главного даёт сигнал без ожидания таймера."""
    sid, main, extra = two_channels(stand, monkeypatch)
    stand.answers = {main: live()}

    async def go():
        task = asyncio.create_task(stand.rec.watch_main(sid, extra))
        await settle()
        stand.rec.main_signal(sid).set()
        return await task
    assert run(go())[0]['id'] == main


# ------------------------------------------------------------------ захват включён и выключен

def test_turning_capture_off_finishes_records(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch)
    rid = add_record(stand.db, main, sid)
    add_segment(stand.db, rid, 1)
    stand.downloads.open(rid)
    ensured = []
    monkeypatch.setattr(stand.rec, 'ensure', ensured.append)
    assert run(stand.rec.set_capture([sid], False)) == 1
    row = stand.db.one('SELECT * FROM record')
    assert (row['status'], row['finish_reason'], row['media_url']) == ('FINISHED', 'RECORDING_DISABLED', None)
    assert row['finished_at'] and stand.db.one('SELECT record_enabled FROM streamer')['record_enabled'] == 0
    assert ensured == [sid] and stand.db.one('SELECT COUNT(*) AS n FROM segment')['n'] == 1


def test_turning_capture_on_wakes_check(stand, monkeypatch):
    sid, _, _ = two_channels(stand, monkeypatch, record=0)
    ensured = []
    monkeypatch.setattr(stand.rec, 'ensure', ensured.append)
    run(stand.rec.set_capture([sid], True))
    assert ensured == [sid] and stand.db.one('SELECT record_enabled FROM streamer')['record_enabled'] == 1


def test_already_enabled_streamer_is_left_alone(stand, monkeypatch):
    """У одного «Захват» уже включён и запись идёт, у другого выключен. Включили у обоих: первого не трогаем."""
    sid, main, _ = two_channels(stand, monkeypatch)
    rid = add_record(stand.db, main, sid)
    other, _, _ = two_channels(stand, monkeypatch, record=0)
    ensured = []
    monkeypatch.setattr(stand.rec, 'ensure', ensured.append)
    assert run(stand.rec.set_capture([sid, other], True)) == 1
    assert ensured == [other] and [r['status'] for r in stand.rows() if r['id'] == rid] == ['RECORDING']
    assert [s['record_enabled'] for s in stand.db.all('SELECT record_enabled FROM streamer')] == [1, 1]
    assert run(stand.rec.set_capture([sid, other], True)) == 0 and ensured == [other]


def test_enabling_again_does_not_shorten_the_wait_after_record(cfg, db, monkeypatch):
    """«Захват» включили ещё раз во время записи: после её конца каналы проверяются по расписанию, а не сразу."""
    stand = Stand(cfg, db)
    sid, main, _ = two_channels(stand, monkeypatch)
    stand.answers = {main: live()}
    del stand.rec.sleep                                      # настоящее ожидание

    async def go():
        gate = asyncio.Event()

        async def record(*a):
            await gate.wait()
            return ENDED, None
        stand.rec.record_stream = record
        stand.rec.ensure(sid)
        await asyncio.sleep(0.1)
        await stand.rec.set_capture([sid], True)
        stand.answers = {}
        gate.set()
        await asyncio.sleep(0.2)
        asked = list(stand.asked)
        await stand.rec.stop_all()
        return asked
    asked = run(go())
    assert asked.count(main) == 1                            # только перед записью


def ask_for_check(stand, sid, kind):
    """Что нажали во время записи: каждое просит проверить каналы стримера сейчас."""
    if kind == 'сменили main':
        stand.db.run('UPDATE channel SET position = 1 - position WHERE streamer_id = ?', sid)
        stand.rec.check_main_now(sid)
    if kind == 'добавили сайт':
        stand.rec.check_channel_now(add_channel(stand.db, sid, position=2, url='https://site.test/new'))
        stand.rec.ensure(sid)


def turns_after_record(stand, sid, monkeypatch, kind, records):
    """Сколько раз слежение проверило каналы за время сразу после конца записи. records — чем кончаются записи подряд:
    (чем, номер записи, во время которой нажали кнопку)."""
    del stand.rec.sleep                                      # настоящее ожидание
    turns = []
    real = stand.rec.turn

    async def turn(s):
        turns.append(s)
        return await real(s)
    stand.rec.turn = turn
    ends = list(records)

    async def record(*a):
        await asyncio.sleep(0.05)
        end, pressed = ends.pop(0)
        if pressed:
            ask_for_check(stand, sid, kind)
        await asyncio.sleep(0.05)
        return end, None
    stand.rec.record_stream = record

    async def go():
        stand.rec.ensure(sid)
        await asyncio.sleep(0.5)
        await stand.rec.stop_all()
    run(go())
    assert ends == []
    return len(turns)


def patch_any(stand, monkeypatch):
    """Адаптер отвечает по каналу, в том числе по добавленному позже."""
    stand.cookies = []

    def check_live(name, url, cookies=None):
        row = stand.db.one('SELECT id FROM channel WHERE url = ?', url)
        answer = stand.answers.get(row['id'], OFFLINE)
        return answer.pop(0) if isinstance(answer, list) else answer
    monkeypatch.setattr(sites, 'check_live', check_live)


@pytest.mark.parametrize('kind', ['ничего', 'сменили main', 'добавили сайт'])
def test_wait_after_record_is_by_schedule(cfg, db, monkeypatch, kind):
    """Кнопку нажали во время записи: после её конца каналы проверяются по расписанию, а не сразу."""
    stand = Stand(cfg, db)
    sid, main, _ = two_channels(stand, monkeypatch)
    patch_any(stand, monkeypatch)
    stand.answers = {main: [live(), OFFLINE, OFFLINE, OFFLINE]}
    assert turns_after_record(stand, sid, monkeypatch, kind, [(ENDED, True)]) == 1
    assert [r['finish_reason'] for r in stand.rows()] == ['BROADCAST_ENDED']


@pytest.mark.parametrize('kind', ['сменили main', 'добавили сайт'])
def test_wait_is_by_schedule_after_transition_too(cfg, db, monkeypatch, kind):
    """Нажали во время первой записи, захват перешёл на другой канал: расписание действует после конца последней."""
    stand = Stand(cfg, db)
    sid, main, extra = two_channels(stand, monkeypatch)
    patch_any(stand, monkeypatch)
    stand.answers = {main: [live(), OFFLINE, OFFLINE], extra: [OFFLINE, live(), OFFLINE, OFFLINE]}
    assert turns_after_record(stand, sid, monkeypatch, kind, [(ENDED, True), (ENDED, False)]) == 1
    assert len(stand.rows()) == 2


@pytest.mark.parametrize('kind', ['ничего', 'сменили main', 'добавили сайт'])
def test_pause_after_record_waits_its_interval(cfg, db, monkeypatch, kind):
    """Запись встала на паузу: первая проверка — через PRIVATE_CHECK_INTERVAL."""
    stand = Stand(cfg, db)
    sid, main, _ = two_channels(stand, monkeypatch)
    patch_any(stand, monkeypatch)
    stand.answers = {main: [live(), PRIVATE, PRIVATE, PRIVATE]}
    checks = []
    real = stand.rec._paused

    async def on_pause(s, rec):
        await real(s, rec)
        checks.append(s)
    stand.rec._paused = on_pause
    assert turns_after_record(stand, sid, monkeypatch, kind, [(PRIVATE_END, True)]) == 2
    assert checks == [] and stand.rows()[0]['status'] == 'PAUSED'


@pytest.mark.parametrize('kind', ['сменили main', 'добавили сайт'])
def test_button_on_pause_checks_at_once(cfg, db, monkeypatch, kind):
    """Запись на паузе: слежение ждёт, и нажатие проверяет каналы сразу."""
    stand = Stand(cfg, db)
    sid, main, extra, rid = paused(stand, monkeypatch)
    patch_any(stand, monkeypatch)
    stand.answers = {main: PRIVATE}
    del stand.rec.sleep

    async def go():
        stand.rec.ensure(sid)
        await asyncio.sleep(0.1)
        before = list(stand.asked)
        ask_for_check(stand, sid, kind)
        await asyncio.sleep(0.2)
        await stand.rec.stop_all()
        return before
    assert run(go()) == [] and {main, extra} <= set(stand.asked)


def test_request_is_kept_when_record_did_not_start(cfg, db, monkeypatch):
    """Каналы проверялись, но запись не началась: просьба, пришедшая во время проверки, выполняется сразу."""
    stand = Stand(cfg, db)
    sid, main, _ = two_channels(stand, monkeypatch)
    stand.answers = {main: live()}
    del stand.rec.sleep
    starts = []

    def begin(*a):
        starts.append(1)
        if len(starts) == 1:
            stand.rec.ensure(sid)
        return None
    monkeypatch.setattr(stand.rec, 'begin_record', begin)

    async def go():
        stand.rec.ensure(sid)
        await asyncio.sleep(0.3)
        await stand.rec.stop_all()
    run(go())
    assert len(starts) == 2


def test_group_capture_is_all_or_nothing(stand, monkeypatch):
    sid, _, _ = two_channels(stand, monkeypatch, record=0)
    assert run(stand.rec.set_capture([sid, 99], True)) is None
    assert stand.db.one('SELECT record_enabled FROM streamer')['record_enabled'] == 0


def test_ensure_wakes_running_task(cfg, db, monkeypatch):
    stand = Stand(cfg, db)
    sid, main, _ = two_channels(stand, monkeypatch, record=0)
    rec = stand.rec
    del rec.sleep                                            # настоящее ожидание

    async def go():
        rec.ensure(sid)
        await asyncio.sleep(0.1)
        first = len(stand.asked)
        rec.ensure(sid)
        await asyncio.sleep(0.1)
        await rec.stop_all()
        return first
    assert run(go()) == 2 and len(stand.asked) == 4


def test_new_channel_is_checked_at_once(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch)
    stand.answers = {extra: live()}

    async def go():
        stand.rec.check_channel_now(extra)
        stand.rec.check_channel_now(999)                     # канал уже удалили
        await asyncio.sleep(0.1)
    run(go())
    assert stand.asked == [extra] and stand.states() == [None, 'LIVE']


# ------------------------------------------------------------------ запуск рекордера

def test_restart_closes_active_records(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch)
    for status in ('RECORDING', 'PAUSED'):
        rid = add_record(stand.db, main, sid, status=status)
        add_segment(stand.db, rid, 1)
    stand.db.run("UPDATE record SET media_url = 'u'")
    done = add_record(stand.db, main, sid, status='FINISHED', finished='earlier')
    ensured, loops = [], []
    monkeypatch.setattr(stand.rec, 'ensure', ensured.append)
    for name in ('cleanup_loop', 'build_loop'):
        async def loop(name=name):
            loops.append(name)
        monkeypatch.setattr(stand.rec, name, loop)

    async def go():
        await stand.rec.start()
        await settle()
        assert stand.downloads.started
        await stand.rec.stop_all()
    run(go())
    rows = stand.db.all('SELECT * FROM record ORDER BY id')
    assert [(r['status'], r['finish_reason'], r['media_url']) for r in rows[:2]] == [('FINISHED', 'SERVICE_RESTARTED', None)] * 2
    assert all(r['finished_at'] for r in rows) and rows[2]['id'] == done and rows[2]['finished_at'] == 'earlier'
    assert stand.db.one('SELECT COUNT(*) AS n FROM segment')['n'] == 2
    assert ensured == [sid] and sorted(loops) == ['build_loop', 'cleanup_loop']


def test_start_with_empty_base(stand):
    async def go():
        await stand.rec.start()
        tasks = len(stand.rec.tasks)
        await stand.rec.stop_all()
        return tasks
    assert run(go()) == 0


def test_new_record_after_restart_has_other_id(stand, monkeypatch):
    sid, main, _ = two_channels(stand, monkeypatch)
    old = add_record(stand.db, main, sid, status='FINISHED')
    stand.db.run('DELETE FROM record')
    assert stand.rec.begin_record(sid, main) > old


def test_loops_run_at_once_and_by_interval(tmp_path, db, monkeypatch):
    """Очистка и создание заданий — сразу после запуска и по своим интервалам; сбой прохода не останавливает цикл."""
    stand = Stand(make_cfg(tmp_path, cleanup_interval=120, build_tasks_interval=60), db)
    calls, naps = {'clean': 0, 'build': 0}, []

    def job(name):
        def work(*a):
            calls[name] += 1
            if calls[name] == 1:
                raise RuntimeError('сбой')
        return work
    monkeypatch.setattr('app.recorder.clean_files', job('clean'))
    monkeypatch.setattr(stand.rec.build_tasks, 'run_pass', job('build'))

    async def nap(seconds):
        naps.append(seconds)
        if naps.count(seconds) == 2:
            raise asyncio.CancelledError
    monkeypatch.setattr(stand.rec, 'nap', nap)
    for loop in (stand.rec.cleanup_loop, stand.rec.build_loop):
        with pytest.raises(asyncio.CancelledError):
            run(loop())
    assert calls == {'clean': 2, 'build': 2} and naps == [120, 120, 60, 60]


# ------------------------------------------------------------------ очистка сегментов

def test_cleanup_removes_only_downloaded_files(cfg, db):
    _, _, rid = streamer_with_record(db, tracks='video')
    for seq, done in ((1, 1), (2, 0)):
        add_segment(db, rid, seq, track='video', ext='m4s', downloaded=done, init='init_1.mp4')
        put_file(cfg, rid, 'video', f'{seq}.m4s')
    init = put_file(cfg, rid, 'video', 'init_1.mp4')
    clean_files(cfg, db)
    folder = cfg.segments_dir / str(rid) / 'video'
    assert sorted(p.name for p in folder.iterdir()) == ['2.m4s', 'init_1.mp4'] and init.exists()
    assert db.one('SELECT COUNT(*) AS n FROM segment')['n'] == 2


def test_cleanup_is_repeatable(cfg, db):
    _, _, rid = streamer_with_record(db)
    add_segment(db, rid, 1)
    clean_files(cfg, db)
    clean_files(cfg, db)
    assert db.one('SELECT COUNT(*) AS n FROM segment')['n'] == 1


def test_cleanup_handles_records_of_deleted_channels(cfg, db):
    _, cid, rid = streamer_with_record(db, status='FINISHED')
    add_segment(db, rid, 1)
    f = put_file(cfg, rid, 'av', '1.ts')
    db.run('DELETE FROM channel WHERE id = ?', cid)
    clean_files(cfg, db)
    assert not f.exists()


def test_cleanup_error_on_one_file_does_not_stop_others(cfg, db, monkeypatch, caplog):
    from pathlib import Path
    _, _, rid = streamer_with_record(db)
    files = []
    for seq in (1, 2):
        add_segment(db, rid, seq)
        files.append(put_file(cfg, rid, 'av', f'{seq}.ts'))
    real = Path.unlink

    def unlink(self, *a, **kw):
        if self.name == '1.ts':
            raise PermissionError('занят')
        return real(self, *a, **kw)
    monkeypatch.setattr(Path, 'unlink', unlink)
    clean_files(cfg, db)
    assert files[0].exists() and not files[1].exists() and '1.ts' in caplog.text
