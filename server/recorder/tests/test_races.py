"""Редкие исходы: всё, что может поменяться, пока запрос или проход ждёт."""
import asyncio
from types import SimpleNamespace

import pytest

from app import sites
from app.api import delete_channel
from app.build_tasks import BuildTasks
from app.capture import ENDED
from app.downloads import Downloader
from app.recorder import Recorder
from helpers_recorder import (GIB, Clock, add_channel, add_record, add_segment, add_streamer, ago, api, live, run,
                              set_disk, streamer_with_record)
from test_recorder import Stand, paused, two_channels


@pytest.fixture(autouse=True)
def space(monkeypatch):
    set_disk(monkeypatch)


@pytest.fixture
def stand(cfg, db):
    return Stand(cfg, db)


@pytest.fixture
def client(cfg, db):
    with api(cfg, raise_server_exceptions=False) as c:
        yield c


# ------------------------------------------------------------------ захват группы стримеров

def test_group_capture(client, db, monkeypatch):
    ensured = []
    monkeypatch.setattr(client.app.state.recorder, 'ensure', ensured.append)
    ids = [add_streamer(db), add_streamer(db)]
    other = add_streamer(db)
    r = client.patch('/v1/streamers/capture', json={'ids': ids, 'record_enabled': True})
    assert (r.status_code, r.json()) == (200, {'updated': 2}) and ensured == ids
    assert [s['record_enabled'] for s in db.all('SELECT record_enabled FROM streamer ORDER BY id')] == [1, 1, 0]
    r = client.patch('/v1/streamers/capture', json={'ids': [other, 999], 'record_enabled': True})
    assert (r.status_code, r.json()) == (404, {'code': 'STREAMER_NOT_FOUND'})


def test_group_capture_off(client, db, monkeypatch):
    """Выключили у двоих: запись и пауза завершены с RECORDING_DISABLED, сегменты на месте, повтор ID — один раз."""
    ensured = []
    monkeypatch.setattr(client.app.state.recorder, 'ensure', ensured.append)
    sid, _, rid = streamer_with_record(db)
    sid2, _, rid2 = streamer_with_record(db, status='PAUSED')
    db.run("UPDATE record SET media_url = 'u'")
    add_segment(db, rid, 1, downloaded=0)
    r = client.patch('/v1/streamers/capture', json={'ids': [sid, sid2, sid], 'record_enabled': False})
    assert (r.status_code, r.json()) == (200, {'updated': 2}) and ensured == [sid, sid2]
    for row in db.all('SELECT * FROM record'):
        assert (row['status'], row['finish_reason'], row['media_url']) == ('FINISHED', 'RECORDING_DISABLED', None)
        assert row['finished_at']
    assert db.one('SELECT COUNT(*) AS n FROM segment')['n'] == 1


@pytest.mark.parametrize('body', [{}, {'record_enabled': True}, {'ids': [1]}, {'ids': [], 'record_enabled': True},
                                  {'ids': ['1'], 'record_enabled': True}, {'ids': [1], 'record_enabled': 'true'},
                                  {'ids': [1], 'record_enabled': 1}, {'ids': [1], 'record_enabled': None}])
def test_group_capture_422(client, db, body):
    add_streamer(db)
    assert client.patch('/v1/streamers/capture', json=body).status_code == 422
    assert db.one('SELECT record_enabled FROM streamer')['record_enabled'] == 0


# ------------------------------------------------------------------ запросы страницы

def test_streamer_deleted_by_other_request_while_capture_stops(client, db, monkeypatch):
    """Все или ни один: один из выбранных исчез, пока останавливался захват. Оставшийся проверяется дальше."""
    sid, gone = streamer_with_record(db)[0], add_streamer(db)
    rec = client.app.state.recorder
    ensured = []
    monkeypatch.setattr(rec, 'ensure', ensured.append)

    async def stop(_sid, reason=None):
        db.run('DELETE FROM streamer WHERE id = ?', gone)
    monkeypatch.setattr(rec, 'stop', stop)
    r = client.post('/v1/streamers/remove', json={'ids': [sid, gone]})
    assert (r.status_code, r.json()) == (404, {'code': 'STREAMER_NOT_FOUND'})
    assert [s['id'] for s in db.all('SELECT id FROM streamer')] == [sid] and ensured == [sid]
    assert db.one('SELECT status FROM record')['status'] == 'RECORDING'


def test_streamer_deleted_while_capture_is_switched(client, db, monkeypatch):
    """Стримера удалили, пока останавливался его захват: проверка стрима снова не запускается."""
    sid = add_streamer(db, record=1)
    rec = client.app.state.recorder
    ensured = []
    monkeypatch.setattr(rec, 'ensure', ensured.append)

    async def stop(_sid):
        db.run('DELETE FROM streamer')
    monkeypatch.setattr(rec, 'stop', stop)
    r = client.patch('/v1/streamers/capture', json={'ids': [sid], 'record_enabled': False})
    assert (r.status_code, r.json()) == (200, {'updated': 1}) and ensured == []


def test_checks_do_not_start_while_channel_is_deleted(cfg, db, monkeypatch):
    """Пока останавливается захват удаляемого канала, стримеру добавили канал: захват на удаляемом не начался."""
    sid = add_streamer(db, record=1)
    add_channel(db, sid)
    extra = add_channel(db, sid, position=1)
    rid = add_record(db, extra, sid)
    log = []

    async def go():
        rec = Recorder(cfg, db, Downloader(cfg, db, None, Clock()), None, Clock())

        async def turn(_sid):
            log.append([c['id'] for c in rec.channels(_sid)])
            try:
                await asyncio.sleep(60)
            finally:
                if len(log) == 1:                            # захват ещё останавливается
                    rec.check_channel_now(add_channel(db, sid, position=2))
                    rec.ensure(sid)
                    log.append('захват остановлен')
        rec.turn = turn
        rec.ensure(sid)
        await asyncio.sleep(0.02)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=db, recorder=rec)))
        r = await delete_channel(extra, request)
        await asyncio.sleep(0.02)
        await rec.stop_all()
        return r.status_code
    assert run(go()) == 204
    assert log[1] == 'захват остановлен' and len(log) == 3 and extra in log[0] and extra not in log[2]
    assert db.one('SELECT status, finish_reason FROM record WHERE id = ?', rid) == {
        'status': 'FINISHED', 'finish_reason': 'RECORDING_DISABLED'}


def test_record_closed_while_queue_is_built(client, db, monkeypatch):
    """Запись закрыли между запросами: её сегменты в ответ не попадают."""
    _, cid, rid = streamer_with_record(db)
    other = add_record(db, cid, 1)
    add_segment(db, rid, 1, downloaded=0)
    add_segment(db, other, 1, downloaded=0)
    real_db = client.app.state.db
    real = real_db.one
    monkeypatch.setattr(real_db, 'one', lambda sql, *a: None if sql.startswith('SELECT * FROM record') and a == (rid,)
                        else real(sql, *a))
    got = client.post('/v1/segments/queue', json={'limit': 10}).json()
    assert [s['record_id'] for s in got['segments']] == [other] and [r['id'] for r in got['records']] == [other]


# ------------------------------------------------------------------ скачивание с сайта и задания

def test_record_deleted_during_pass(cfg, db, monkeypatch):
    rid = streamer_with_record(db, status='FINISHED', finished=ago(days=1))[2]
    rec = db.one('SELECT * FROM record WHERE id = ?', rid)
    db.run('DELETE FROM record')
    BuildTasks(cfg, db)._process(rec)
    assert db.all('SELECT * FROM build_task') == []


# ------------------------------------------------------------------ слежение за стримером

def test_capture_forbidden_between_check_and_start(stand, monkeypatch):
    sid, main, _ = two_channels(stand, monkeypatch)
    stand.answers = {main: live()}
    monkeypatch.setattr(stand.rec, 'begin_record', lambda *a: None)
    stand.turn(sid)
    assert stand.captured == [] and stand.slept == [60]


def test_schedule_after_resumed_record_ends(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch)
    add_record(stand.db, main, sid)
    stand.answers = {main: live()}
    stand.ends = [ENDED]
    stand.turn(sid)
    assert stand.rows()[0]['finish_reason'] == 'BROADCAST_ENDED' and len(stand.slept) == 1


def test_schedule_after_paused_record_ends(stand, monkeypatch):
    sid, main, extra, rid = paused(stand, monkeypatch)
    stand.answers = {main: live()}
    stand.ends = [ENDED]
    stand.turn(sid)
    assert stand.rows()[0]['status'] == 'FINISHED' and len(stand.slept) == 2


def test_main_became_the_captured_channel_while_watching(stand, monkeypatch):
    """Пока фоновая проверка ждала, главным сделали канал захвата: проверять нечего, проверка ждёт дальше."""
    sid, main, extra = two_channels(stand, monkeypatch)

    async def go():
        task = asyncio.create_task(stand.rec.watch_main(sid, extra))
        await asyncio.sleep(0)
        stand.db.run('UPDATE channel SET position = 1 - position')
        stand.rec.main_signal(sid).set()
        await asyncio.sleep(0.02)
        done = task.done()
        task.cancel()
        return done
    assert run(go()) is False and stand.asked == []


def test_other_channel_became_main_while_watching(stand, monkeypatch):
    sid, main, extra = two_channels(stand, monkeypatch)
    third = add_channel(stand.db, sid, position=2)
    stand.patch_adapter(monkeypatch)
    stand.answers = {third: live()}

    async def go():
        task = asyncio.create_task(stand.rec.watch_main(sid, extra))
        await asyncio.sleep(0)
        stand.db.run('UPDATE channel SET position = 5 WHERE id = ?', main)
        stand.db.run('UPDATE channel SET position = 0 WHERE id = ?', third)
        stand.rec.main_signal(sid).set()
        return await task
    assert run(go())[0]['id'] == third and stand.asked == [third]


def test_check_main_now_wakes_the_watcher(cfg, db, monkeypatch):
    stand = Stand(cfg, db)
    sid, _, _ = two_channels(stand, monkeypatch, record=0)

    async def turn(_sid):
        await asyncio.sleep(60)
    monkeypatch.setattr(stand.rec, 'turn', turn)

    async def go():
        stand.rec.ensure(sid)
        stand.rec.check_main_now(sid)
        woken = stand.rec.main_signal(sid).is_set()
        await stand.rec.stop_all()
        return woken
    assert run(go())


def test_failed_side_check_is_logged(stand, monkeypatch, caplog):
    sid, main, _ = two_channels(stand, monkeypatch)
    stand.answers = {main: RuntimeError('сбой адаптера')}

    async def go():
        stand.rec.check_channel_now(main)
        await asyncio.sleep(0.1)
    run(go())
    assert 'сбой адаптера' in caplog.text


def test_wait_ends_by_timer(cfg, db):
    stand = Stand(cfg, db)
    del stand.rec.sleep

    async def go():
        await stand.rec.sleep(1, 0.02)
        return True
    assert run(go())


def test_recording_is_done_by_capture(cfg, db, monkeypatch):
    stand = Stand(cfg, db)
    sid, cid, rid = streamer_with_record(db)
    del stand.rec.record_stream

    async def finished(self):
        return self.sid, self.rid, self.verifying
    monkeypatch.setattr('app.recorder.Capture.run', finished)
    channel = db.one('SELECT * FROM channel WHERE id = ?', cid)
    quality = sites.Quality('u', 720)
    assert run(stand.rec.record_stream(sid, channel, rid, quality, False, True)) == (sid, rid, True)


def test_disk_constant():
    assert GIB == 1024 ** 3
