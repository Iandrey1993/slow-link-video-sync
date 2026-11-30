"""Запросы страницы: стримеры, каналы, порядок, удаление, куки, диск.

functions/list-streamers.md, add-streamer.md, add-channel.md, order-streamers.md, update-streamer.md, delete-streamer.md,
delete-channel.md, make-main.md, put-cookies.md, delete-cookies.md, get-disk.md, put-disk.md."""
import asyncio
import time
import uuid
from datetime import datetime

import pytest

from app import sites
from app.streamers import list_streamers
from helpers_recorder import (GIB, UUID, add_channel, add_record, add_segment, add_streamer, ago, api, set_disk,
                              streamer_with_record)


class Calls:
    """Вместо фоновых задач recorder — запись того, что он запустил бы."""

    def __init__(self, rec, monkeypatch):
        self.ensured, self.checked, self.main, self.stopped = [], [], [], []
        monkeypatch.setattr(rec, 'ensure', self.ensured.append)
        monkeypatch.setattr(rec, 'check_channel_now', self.checked.append)
        monkeypatch.setattr(rec, 'check_main_now', self.main.append)


@pytest.fixture
def client(cfg, db):
    with api(cfg, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture
def calls(client, monkeypatch):
    return Calls(client.app.state.recorder, monkeypatch)


@pytest.fixture
def adapter(monkeypatch):
    """Адаптер, который знает любой канал: сайт и имя — из ссылки."""
    asked = []

    def choose(url):
        asked.append(('choose', url))
        for word, error in (('unsupported', sites.SiteNotSupported), ('down', sites.AdapterUnavailable)):
            if word in url:
                raise error(url)
        return 'youtube' if 'youtube' in url else 'twitch'

    def probe(name, url, cookies=None):
        asked.append(('probe', name, url, cookies))
        if 'missing' in url:
            raise sites.ChannelNotFound(url)
        if 'dead' in url:
            raise sites.AdapterUnavailable(url)
        nick = url.rstrip('/').rsplit('/', 1)[-1]
        return sites.ChannelInfo('YouTube' if name == 'youtube' else 'Twitch', nick.lower(), nick)
    monkeypatch.setattr(sites, 'choose', choose)
    monkeypatch.setattr(sites, 'probe_channel', probe)
    return asked


def add(c, url='https://twitch.tv/test/'):
    return c.post('/v1/streamers', json={'url': url})


URL_ERRORS = [('abc', 400, 'URL_INVALID'), ('ftp://twitch.tv/a', 400, 'URL_INVALID'),
              ('https://unsupported.tv/a', 400, 'SITE_NOT_SUPPORTED'), ('https://down.tv/a', 503, 'ADAPTER_UNAVAILABLE'),
              ('https://twitch.tv/dead', 503, 'ADAPTER_UNAVAILABLE'),
              ('https://twitch.tv/missing', 404, 'CHANNEL_NOT_FOUND')]


# ------------------------------------------------------------------ список стримеров

def test_empty_list(db):
    assert list_streamers(db) == []


def test_list_dto(db):
    sid, cid, rid = streamer_with_record(db, sync=1)
    db.run("UPDATE channel SET live_state = 'LIVE', last_live_at = ?, auth_status = 'EXPIRED'", ago(minutes=1))
    add_segment(db, rid, 1, size=70, downloaded=0)
    add_segment(db, rid, 2, size=30, downloaded=1)
    url = db.one('SELECT url FROM channel')['url']
    assert list_streamers(db) == [{
        'id': sid, 'name': 'test', 'temp_path_id': UUID, 'record_enabled': True, 'sync_enabled': True, 'pinned': False,
        'last_live_at': ago(minutes=1), 'pending_bytes': 70,
        'channels': [{'id': cid, 'streamer_id': sid, 'role': 'main', 'site': 'Twitch', 'title': 'test', 'url': url,
                      'live_state': 'LIVE', 'auth_status': 'EXPIRED', 'last_live_at': ago(minutes=1),
                      'capture': {'record_id': rid, 'status': 'RECORDING', 'bytes': 100}}]}]


def test_list_defaults(db):
    add_channel(db, add_streamer(db))
    got = list_streamers(db)[0]
    assert (got['last_live_at'], got['pending_bytes'], got['channels'][0]['capture']) == (None, 0, None)


def test_pinned_first_then_position_then_id(db):
    a, b = add_streamer(db, position=5), add_streamer(db, position=1)
    c, d = add_streamer(db, pinned=1, position=9), add_streamer(db, pinned=1, position=2)
    e = add_streamer(db, position=1)
    assert [s['id'] for s in list_streamers(db)] == [d, c, b, e, a]


def test_name_and_channel_order(db):
    """Имя — из channel.title: main, затем additional, слово с учётом регистра не повторяется."""
    sid = add_streamer(db)
    add_channel(db, sid, position=2, title='Test')
    add_channel(db, sid, position=1, title='foxy')
    add_channel(db, sid, position=0, title='test')
    add_channel(db, sid, position=3, title='foxy')
    got = list_streamers(db)[0]
    assert got['name'] == 'test foxy Test'
    assert [(c['role'], c['title']) for c in got['channels']] == [
        ('main', 'test'), ('additional', 'foxy'), ('additional', 'Test'), ('additional', 'foxy')]


def test_latest_last_live_at(db):
    sid = add_streamer(db)
    add_channel(db, sid, last_live_at=ago(hours=2))
    add_channel(db, sid, position=1, last_live_at=ago(hours=1))
    add_channel(db, sid, position=2)
    assert list_streamers(db)[0]['last_live_at'] == ago(hours=1)


def test_pending_counts_records_of_deleted_channels(db):
    sid, cid, rid = streamer_with_record(db, status='FINISHED')
    extra = add_channel(db, sid, position=1)
    add_segment(db, rid, 1, size=5, downloaded=0)
    add_segment(db, add_record(db, extra, sid), 1, size=7, downloaded=0)
    db.run('DELETE FROM channel WHERE id = ?', extra)
    assert list_streamers(db)[0]['pending_bytes'] == 12


def test_paused_record_is_shown(db):
    sid, cid, rid = streamer_with_record(db, status='PAUSED')
    assert list_streamers(db)[0]['channels'][0]['capture'] == {'record_id': rid, 'status': 'PAUSED', 'bytes': 0}


def test_finished_record_is_not_a_capture(db):
    streamer_with_record(db, status='FINISHED')
    assert list_streamers(db)[0]['channels'][0]['capture'] is None


# ------------------------------------------------------------------ добавление стримера

def test_add_streamer(client, calls, adapter, db):
    r = add(client, '  https://twitch.tv/test/ ')
    assert r.status_code == 201
    st, ch = db.one('SELECT * FROM streamer'), db.one('SELECT * FROM channel')
    assert (st['position'], st['pinned'], st['record_enabled'], st['sync_enabled']) == (0, 0, 0, 0)
    assert st['name'] == 'test_twitch' and uuid.UUID(st['temp_path_id']).version == 4
    assert datetime.fromisoformat(st['created_at']).utcoffset().total_seconds() == 0
    assert (ch['streamer_id'], ch['position'], ch['url'], ch['adapter'], ch['site'], ch['site_channel_id'], ch['title']) == (
        st['id'], 0, 'https://twitch.tv/test/', 'twitch', 'Twitch', 'test', 'test')
    assert (ch['auth_status'], ch['live_state'], ch['checked_at'], ch['last_live_at']) == (None,) * 4 and ch['created_at']
    assert r.json() == {
        'id': st['id'], 'name': 'test', 'temp_path_id': st['temp_path_id'], 'record_enabled': False, 'sync_enabled': False,
        'pinned': False, 'last_live_at': None, 'pending_bytes': 0,
        'channels': [{'id': ch['id'], 'streamer_id': st['id'], 'role': 'main', 'site': 'Twitch', 'title': 'test',
                      'url': 'https://twitch.tv/test/', 'live_state': None, 'auth_status': None,
                      'last_live_at': None, 'capture': None}]}
    assert calls.ensured == [st['id']] and calls.checked == [ch['id']]
    assert adapter[-1] == ('probe', 'twitch', 'https://twitch.tv/test/', None)


def test_streamers_have_different_uuid(client, calls, adapter, db):
    add(client)
    add(client, 'https://twitch.tv/other')
    assert len({s['temp_path_id'] for s in db.all('SELECT temp_path_id FROM streamer')}) == 2


def test_position_of_new_streamer(client, calls, adapter, db):
    add_streamer(db, position=4)
    add_streamer(db, position=50, pinned=1)
    add(client)
    assert db.one('SELECT position FROM streamer ORDER BY id DESC LIMIT 1')['position'] == 5


def test_position_when_only_pinned(client, calls, adapter, db):
    add_streamer(db, position=50, pinned=1)
    add(client)
    assert db.one('SELECT position FROM streamer ORDER BY id DESC LIMIT 1')['position'] == 0


@pytest.mark.parametrize('url, status, code', URL_ERRORS)
def test_add_streamer_errors(client, calls, adapter, db, url, status, code):
    r = add(client, url)
    assert (r.status_code, r.json()) == (status, {'code': code})
    assert db.all('SELECT * FROM streamer') == [] and calls.ensured == []


def test_channel_of_any_streamer_exists(client, calls, adapter, db):
    add(client)
    r = add(client, 'https://twitch.tv/TEST')
    assert (r.status_code, r.json()) == (409, {'code': 'CHANNEL_EXISTS'}) and len(db.all('SELECT * FROM streamer')) == 1


@pytest.mark.parametrize('body', [{}, {'url': None}, {'url': 5}, {'url': ['https://x']}])
def test_add_streamer_422(client, body):
    assert client.post('/v1/streamers', json=body).status_code == 422


def test_failed_channel_insert_leaves_streamer(client, calls, adapter, db, monkeypatch):
    """Вставка канала завершилась ошибкой БД: строка streamer остаётся, её вставили отдельным запросом."""
    real_db = client.app.state.db
    real = real_db.run

    def run(sql, *args):
        if sql.startswith('INSERT INTO channel'):
            raise RuntimeError('база')
        return real(sql, *args)
    monkeypatch.setattr(real_db, 'run', run)
    assert add(client).status_code == 500
    assert len(db.all('SELECT * FROM streamer')) == 1 and calls.ensured == []


# ------------------------------------------------------------------ добавление канала

def add_site(c, sid, url='https://youtube.com/TestB'):
    return c.post(f'/v1/streamers/{sid}/channels', json={'url': url})


def test_add_channel(client, calls, adapter, db):
    sid = add(client).json()['id']
    rid = add_record(db, db.one('SELECT id FROM channel')['id'], sid)
    orphan = add_record(db, None, sid)
    other = add_record(db, None, 99, name='чужой')
    r = add_site(client, sid, ' https://youtube.com/TestB ')
    assert r.status_code == 201
    new = db.one('SELECT * FROM channel ORDER BY id DESC LIMIT 1')
    assert (new['streamer_id'], new['position'], new['title'], new['adapter'], new['site'], new['url']) == (
        sid, 1, 'TestB', 'youtube', 'YouTube', 'https://youtube.com/TestB')
    assert (new['auth_status'], new['live_state'], new['checked_at'], new['last_live_at']) == (None,) * 4
    full = 'test_twitch TestB_youtube'
    assert db.one('SELECT name FROM streamer')['name'] == full
    names = {r['id']: r['streamer_name'] for r in db.all('SELECT id, streamer_name FROM record')}
    assert names == {rid: full, orphan: full, other: 'чужой'}
    assert r.json()['name'] == 'test TestB' and [c['role'] for c in r.json()['channels']] == ['main', 'additional']
    assert calls.checked[-1] == new['id'] and calls.ensured[-1] == sid


def test_temp_path_does_not_change_with_name(client, calls, adapter, db):
    sid = add(client).json()['id']
    rid = add_record(db, db.one('SELECT id FROM channel')['id'], sid)
    before = db.one('SELECT streamer_temp_path_id FROM record WHERE id = ?', rid)
    add_site(client, sid)
    assert db.one('SELECT streamer_temp_path_id FROM record WHERE id = ?', rid) == before


def test_new_channel_goes_to_the_end(client, calls, adapter, db):
    sid = add_streamer(db)
    add_channel(db, sid, position=0)
    add_channel(db, sid, position=7)
    add_site(client, sid)
    assert db.one('SELECT position FROM channel ORDER BY id DESC LIMIT 1')['position'] == 8


@pytest.mark.parametrize('url, status, code', URL_ERRORS + [('https://twitch.tv/test', 409, 'CHANNEL_EXISTS')])
def test_add_channel_errors(client, calls, adapter, db, url, status, code):
    sid = add(client).json()['id']
    r = add_site(client, sid, url)
    assert (r.status_code, r.json()) == (status, {'code': code})
    assert len(db.all('SELECT * FROM channel')) == 1 and db.one('SELECT name FROM streamer')['name'] == 'test_twitch'


def test_add_channel_unknown_streamer(client, calls, adapter):
    r = add_site(client, 99)
    assert (r.status_code, r.json()) == (404, {'code': 'STREAMER_NOT_FOUND'}) and adapter == []


@pytest.mark.parametrize('path, body', [('/v1/streamers/x/channels', {'url': 'https://x'}), ('/v1/streamers/1/channels', {}),
                                        ('/v1/streamers/1/channels', {'url': 5})])
def test_add_channel_422(client, path, body):
    assert client.post(path, json=body).status_code == 422


def test_streamer_deleted_during_link_check(client, calls, adapter, db, monkeypatch):
    sid = add(client).json()['id']

    def probe(name, url, cookies=None):
        db.run('DELETE FROM channel')
        db.run('DELETE FROM streamer')
        return sites.ChannelInfo('YouTube', 'x', 'x')
    monkeypatch.setattr(sites, 'probe_channel', probe)
    r = add_site(client, sid)
    assert (r.status_code, r.json()) == (404, {'code': 'STREAMER_NOT_FOUND'}) and db.all('SELECT * FROM channel') == []


@pytest.mark.parametrize('broken', ['INSERT INTO channel', 'UPDATE streamer', 'UPDATE record'])
def test_add_channel_rolls_back(client, calls, adapter, db, monkeypatch, broken):
    """Запись канала или имени завершилась ошибкой БД — остаются прежние streamer.name и список каналов."""
    sid = add(client).json()['id']
    real_db = client.app.state.db
    real = real_db.run

    def run(sql, *args):
        if sql.startswith(broken):
            raise RuntimeError('база')
        return real(sql, *args)
    monkeypatch.setattr(real_db, 'run', run)
    assert add_site(client, sid).status_code == 500
    assert len(db.all('SELECT * FROM channel')) == 1 and db.one('SELECT name FROM streamer')['name'] == 'test_twitch'


# ------------------------------------------------------------------ порядок

def order(c, ids):
    return c.put('/v1/streamers/order', json={'ids': ids})


def test_order(client, db):
    a, b, c = add_streamer(db), add_streamer(db), add_streamer(db)
    r = order(client, [c, a, b])
    assert r.status_code == 200 and [s['id'] for s in r.json()] == [c, a, b]
    assert [s['position'] for s in db.all('SELECT position FROM streamer ORDER BY id')] == [1, 2, 0]
    assert r.json()[0]['temp_path_id'] == UUID


def test_order_of_mixed_groups(client, db):
    a, b = add_streamer(db), add_streamer(db, pinned=1)
    c, d = add_streamer(db), add_streamer(db, pinned=1)
    assert [s['id'] for s in order(client, [c, d, a, b]).json()] == [d, b, c, a]


def test_empty_order_of_empty_base(client):
    r = order(client, [])
    assert r.status_code == 200 and r.json() == []


@pytest.mark.parametrize('spoil', [lambda ids: ids[:-1], lambda ids: ids + [999], lambda ids: ids + ids[:1], lambda ids: []])
def test_order_invalid(client, db, spoil):
    ids = [add_streamer(db, position=n) for n in range(3)]
    r = order(client, spoil(list(reversed(ids))))
    assert (r.status_code, r.json()) == (400, {'code': 'ORDER_INVALID'})
    assert [s['id'] for s in list_streamers(db)] == ids


@pytest.mark.parametrize('body', [{}, {'ids': None}, {'ids': 5}, {'ids': ['x']}])
def test_order_422(client, body):
    assert client.put('/v1/streamers/order', json=body).status_code == 422


# ------------------------------------------------------------------ переключатели

def patch(c, sid, **body):
    return c.patch(f'/v1/streamers/{sid}', json=body)


def test_patch_sync_keeps_recording(client, calls, db):
    sid, _, rid = streamer_with_record(db)
    r = patch(client, sid, sync_enabled=False)
    assert r.status_code == 200 and r.json()['sync_enabled'] is False and r.json()['record_enabled'] is True
    assert db.one('SELECT status FROM record')['status'] == 'RECORDING' and calls.ensured == []


@pytest.mark.parametrize('body', [{}, {'sync_enabled': None, 'pinned': None}])
def test_patch_null_changes_nothing(client, calls, db, body):
    sid, _, _ = streamer_with_record(db)
    before = db.all('SELECT * FROM streamer')
    assert patch(client, sid, **body).status_code == 200 and db.all('SELECT * FROM streamer') == before


def test_patch_does_not_change_capture(client, calls, db):
    """Захват меняет только PATCH /v1/streamers/capture."""
    sid, _, _ = streamer_with_record(db)
    assert patch(client, sid, record_enabled=False, pinned=True).json()['record_enabled'] is True
    assert db.one('SELECT status FROM record')['status'] == 'RECORDING' and calls.ensured == []


def test_pin_goes_to_the_end_of_pinned(client, calls, db):
    first, second = add_streamer(db, position=0), add_streamer(db, position=1)
    pinned = add_streamer(db, pinned=1, position=6)
    patch(client, first, pinned=True)
    patch(client, second, pinned=True)
    assert [s['id'] for s in list_streamers(db)] == [pinned, first, second]
    position = db.one('SELECT position FROM streamer WHERE id = ?', first)
    patch(client, first, pinned=True)                        # повтор сохраняет позицию
    assert db.one('SELECT position FROM streamer WHERE id = ?', first) == position


def test_unpin_goes_first_among_regular(client, calls, db):
    a, b = add_streamer(db, position=0), add_streamer(db, position=1)
    p = add_streamer(db, pinned=1, position=0)
    patch(client, p, pinned=False)
    assert [s['id'] for s in list_streamers(db)] == [p, a, b]


def test_patch_unknown_streamer(client):
    r = patch(client, 99, sync_enabled=True)
    assert (r.status_code, r.json()) == (404, {'code': 'STREAMER_NOT_FOUND'})


@pytest.mark.parametrize('body', [{'sync_enabled': 'x'}, {'sync_enabled': 5}, {'pinned': []}, {'pinned': 'true'}])
def test_patch_422(client, db, body):
    assert patch(client, add_streamer(db), **body).status_code == 422
    assert client.patch('/v1/streamers/x', json={}).status_code == 422


# ------------------------------------------------------------------ удаление стримеров

def remove(c, ids):
    return c.post('/v1/streamers/remove', json={'ids': ids})


def test_remove_streamers(client, calls, db, cfg):
    sid, cid, rid = streamer_with_record(db)
    sid2, cid2, rid2 = streamer_with_record(db, status='PAUSED')
    done = add_record(db, cid, sid, status='FINISHED', finished='earlier')
    kept, kept_channel, kept_record = streamer_with_record(db)
    add_segment(db, rid, 1, downloaded=0)
    cookies = []
    for channel in (cid, kept_channel):
        path = cfg.cookies_dir / f'{channel}.txt'
        path.parent.mkdir(exist_ok=True)
        path.write_text('куки', encoding='utf-8')
        cookies.append(path)
    r = remove(client, [sid, sid2])
    assert r.status_code == 204 and r.content == b''
    assert [s['id'] for s in db.all('SELECT id FROM streamer')] == [kept]
    assert [c['id'] for c in db.all('SELECT id FROM channel')] == [kept_channel]
    rows = {x['id']: x for x in db.all('SELECT * FROM record')}
    assert [(rows[i]['status'], rows[i]['channel_id']) for i in (rid, rid2, done)] == [('FINISHED', None)] * 3
    assert rows[rid]['finished_at'] and rows[rid]['media_url'] is None and rows[done]['finished_at'] == 'earlier'
    assert (rows[rid]['streamer_id'], rows[rid]['site'], rows[rid]['streamer_name']) == (sid, 'Twitch', 'test_twitch')
    assert (rows[kept_record]['status'], rows[kept_record]['channel_id']) == ('RECORDING', kept_channel)
    assert db.one('SELECT COUNT(*) AS n FROM segment')['n'] == 1      # строки сегментов остаются для докачки
    assert not cookies[0].exists() and cookies[1].exists() and calls.ensured == []


def test_removed_rest_is_still_downloaded(client, calls, db):
    sid, cid, rid = streamer_with_record(db, sync=0)
    add_segment(db, rid, 1, downloaded=0)
    remove(client, [sid])
    got = client.post('/v1/segments/queue', json={'limit': 5}).json()
    assert [s['seq'] for s in got['segments']] == [1]


def test_remove_all_or_nobody(client, calls, db):
    """Выбраны стримеры 3 и 7, стримера 7 в базе уже нет. Ответ 404, стример 3 на месте, его запись идёт."""
    sid, _, rid = streamer_with_record(db)
    r = remove(client, [sid, 999])
    assert (r.status_code, r.json()) == (404, {'code': 'STREAMER_NOT_FOUND'})
    assert len(db.all('SELECT * FROM streamer')) == 1 and db.one('SELECT status FROM record')['status'] == 'RECORDING'


@pytest.mark.parametrize('body', [{}, {'ids': []}, {'ids': None}, {'ids': ['3']}, {'ids': [3, 'x']}, {'ids': [1.5]},
                                  {'ids': 3}])
def test_remove_422(client, db, body):
    add_streamer(db)
    assert client.post('/v1/streamers/remove', json=body).status_code == 422
    assert len(db.all('SELECT * FROM streamer')) == 1


def test_remove_same_id_twice_in_request(client, calls, db):
    sid, _, _ = streamer_with_record(db)
    assert remove(client, [sid, sid]).status_code == 204


def test_failed_transaction_keeps_everything(client, calls, db, monkeypatch, caplog):
    """Транзакция не прошла — 500, на месте оба стримера, их проверки идут дальше."""
    sid, _, _ = streamer_with_record(db)
    sid2, _, _ = streamer_with_record(db)
    real_db = client.app.state.db
    real = real_db.run

    def run(sql, *args):
        if sql.startswith('DELETE FROM streamer'):
            raise RuntimeError('база занята')
        return real(sql, *args)
    monkeypatch.setattr(real_db, 'run', run)
    assert remove(client, [sid, sid2]).status_code == 500
    assert len(db.all('SELECT * FROM streamer')) == 2 and len(db.all('SELECT * FROM channel')) == 2
    assert all(r['channel_id'] for r in db.all('SELECT channel_id FROM record'))
    assert sorted(calls.ensured) == [sid, sid2] and 'база занята' in caplog.text


def test_cookie_that_cannot_be_deleted_is_logged(client, calls, db, cfg, caplog, monkeypatch):
    from pathlib import Path
    sid, cid, _ = streamer_with_record(db)
    path = cfg.cookies_dir / f'{cid}.txt'
    path.parent.mkdir(exist_ok=True)
    path.write_text('x')
    monkeypatch.setattr(Path, 'unlink', lambda self, missing_ok=False: (_ for _ in ()).throw(PermissionError('занят')))
    assert remove(client, [sid]).status_code == 204
    assert 'занят' in caplog.text and db.all('SELECT * FROM streamer') == []


def test_remove_waits_for_tasks_and_blocks_new_ones(cfg, db, monkeypatch):
    """Захват и проверки каналов остановлены до удаления, новые до конца удаления не запускаются."""
    from app.downloads import Downloader
    from app.recorder import Recorder
    from helpers_recorder import Clock, run
    sid, cid, _ = streamer_with_record(db)
    rec = Recorder(cfg, db, Downloader(cfg, db, None, Clock()), None, Clock())
    log = []

    async def turn(_sid):
        try:
            await asyncio.sleep(60)
        finally:
            log.append('захват остановлен')

    async def check(channel):
        try:
            await asyncio.sleep(60)
        finally:
            log.append('проверка остановлена')
    monkeypatch.setattr(rec, 'turn', turn)
    monkeypatch.setattr(rec, 'check', check)

    async def go():
        rec.ensure(sid)
        rec.check_channel_now(cid)
        await asyncio.sleep(0.02)
        async with rec.stopped([sid]):
            assert sorted(log) == ['захват остановлен', 'проверка остановлена']
            rec.ensure(sid)
            rec.check_channel_now(cid)
            rec.check_main_now(sid)
            await asyncio.sleep(0.02)
            assert sid not in rec.tasks and len(log) == 2
        rec.ensure(sid)
        assert sid in rec.tasks
        await rec.stop_all()
    run(go())


# ------------------------------------------------------------------ удаление канала

def test_delete_additional(client, calls, db, cfg):
    sid, cid, _ = streamer_with_record(db, status='FINISHED')
    extra = add_channel(db, sid, position=1)
    rid = add_record(db, extra, sid, status='FINISHED')
    add_segment(db, rid, 1, downloaded=0)
    path = cfg.cookies_dir / f'{extra}.txt'
    path.parent.mkdir(exist_ok=True)
    path.write_text('x')
    assert client.delete(f'/v1/channels/{extra}').status_code == 204
    assert [c['id'] for c in db.all('SELECT id FROM channel')] == [cid] and not path.exists()
    assert db.one('SELECT channel_id, streamer_id FROM record WHERE id = ?', rid) == {'channel_id': None, 'streamer_id': sid}
    assert db.one('SELECT name FROM streamer')['name'] == 'test_twitch'
    assert db.one('SELECT COUNT(*) AS n FROM segment')['n'] == 1 and calls.ensured == []


@pytest.mark.parametrize('status', ['RECORDING', 'PAUSED'])
def test_delete_captured_additional(client, calls, db, status):
    """Захват шёл на этом канале: запись завершается, проверка остальных каналов продолжается."""
    sid = add_streamer(db, record=1)
    add_channel(db, sid)
    extra = add_channel(db, sid, position=1)
    rid = add_record(db, extra, sid, status=status)
    assert client.delete(f'/v1/channels/{extra}').status_code == 204
    row = db.one('SELECT status, finish_reason, finished_at, channel_id FROM record WHERE id = ?', rid)
    assert (row['status'], row['finish_reason'], row['channel_id']) == ('FINISHED', 'RECORDING_DISABLED', None)
    assert row['finished_at'] and calls.ensured == [sid]


def test_delete_other_channel_keeps_capture(client, calls, db):
    sid, cid, rid = streamer_with_record(db)
    extra = add_channel(db, sid, position=1)
    client.delete(f'/v1/channels/{extra}')
    assert db.one('SELECT status FROM record')['status'] == 'RECORDING' and calls.ensured == []


def test_delete_main_is_refused(client, calls, db):
    sid, cid, _ = streamer_with_record(db)
    r = client.delete(f'/v1/channels/{cid}')
    assert (r.status_code, r.json()) == (409, {'code': 'CHANNEL_IS_MAIN'}) and len(db.all('SELECT * FROM channel')) == 1


def test_channel_became_main_while_capture_stopped(client, calls, db, monkeypatch):
    """В транзакции повторно проверяется, что канал ещё существует и относится к additional."""
    sid = add_streamer(db, record=1)
    main, extra = add_channel(db, sid), add_channel(db, sid, position=1)
    add_record(db, extra, sid)

    async def stop(_sid, reason=None):
        db.run('UPDATE channel SET position = 1 - position')
    monkeypatch.setattr(client.app.state.recorder, 'stop', stop)
    r = client.delete(f'/v1/channels/{extra}')
    assert (r.status_code, r.json()) == (409, {'code': 'CHANNEL_IS_MAIN'})
    assert len(db.all('SELECT * FROM channel')) == 2 and db.one('SELECT status FROM record')['status'] == 'RECORDING'
    assert calls.ensured == [sid]


def test_delete_channel_errors(client):
    r = client.delete('/v1/channels/99')
    assert (r.status_code, r.json()) == (404, {'code': 'CHANNEL_NOT_FOUND'})
    assert client.delete('/v1/channels/x').status_code == 422


def test_capture_does_not_start_on_deleted_channel(cfg, db):
    """Согласование удаления с началом захвата: запись на удалённом канале не начинается."""
    from app.downloads import Downloader
    from app.recorder import Recorder
    from helpers_recorder import Clock
    sid = add_streamer(db, record=1)
    add_channel(db, sid)
    extra = add_channel(db, sid, position=1)
    rec = Recorder(cfg, db, Downloader(cfg, db, None, Clock()), None, Clock())
    db.run('DELETE FROM channel WHERE id = ?', extra)
    assert rec.begin_record(sid, extra) is None


# ------------------------------------------------------------------ главный канал

def test_make_main(client, calls, db):
    sid = add_streamer(db)
    a = add_channel(db, sid, title='test')
    add_channel(db, sid, position=1, title='mid')
    c = add_channel(db, sid, position=2, title='foxy')
    r = client.post(f'/v1/channels/{c}/main')
    assert r.status_code == 200 and [x['title'] for x in r.json()['channels']] == ['foxy', 'mid', 'test']
    assert r.json()['name'] == 'foxy mid test' and calls.ensured == [sid] and calls.main == []
    assert db.one('SELECT position FROM channel WHERE id = ?', a)['position'] == 2


def test_make_main_again_changes_nothing(client, calls, db):
    sid, cid, _ = streamer_with_record(db)
    add_channel(db, sid, position=1, title='foxy')
    assert [c['title'] for c in client.post(f'/v1/channels/{cid}/main').json()['channels']] == ['test', 'foxy']
    assert calls.ensured == [] and calls.main == []


def test_make_main_while_other_channel_is_captured(client, calls, db):
    """Запись идёт с другого канала — проверка нового main запускается сразу."""
    sid, cid, _ = streamer_with_record(db)
    extra = add_channel(db, sid, position=1)
    client.post(f'/v1/channels/{extra}/main')
    assert calls.main == [sid] and calls.ensured == []


def test_make_main_of_captured_channel(client, calls, db):
    sid = add_streamer(db)
    add_channel(db, sid)
    extra = add_channel(db, sid, position=1)
    add_record(db, extra, sid)
    client.post(f'/v1/channels/{extra}/main')
    assert calls.ensured == [sid] and calls.main == []


def test_make_main_errors(client):
    r = client.post('/v1/channels/99/main')
    assert (r.status_code, r.json()) == (404, {'code': 'CHANNEL_NOT_FOUND'})
    assert client.post('/v1/channels/x/main').status_code == 422


# ------------------------------------------------------------------ куки

def put_cookies(c, cid, text):
    return c.put(f'/v1/channels/{cid}/cookies', content=text.encode(), headers={'Content-Type': 'text/plain'})


def cookie(expires):
    return f'# Netscape HTTP Cookie File\n\n#HttpOnly_.x.tv\tTRUE\t/\tTRUE\t{expires}\tname\tvalue\n'


def test_put_and_replace_cookies(client, db, cfg):
    cid = add_channel(db, add_streamer(db))
    later = int(time.time()) + 1000
    for text in (cookie(later), cookie(0)):                  # сеансовые куки без дат — тоже AUTHORIZED
        r = put_cookies(client, cid, text)
        assert r.status_code == 200 and r.json() == {'auth_status': 'AUTHORIZED'}
        assert (cfg.cookies_dir / f'{cid}.txt').read_text(encoding='utf-8') == text
    assert db.one('SELECT auth_status FROM channel')['auth_status'] == 'AUTHORIZED'


def test_expired_cookies(client, db, cfg):
    cid = add_channel(db, add_streamer(db))
    assert put_cookies(client, cid, cookie(int(time.time()) - 5)).json() == {'auth_status': 'EXPIRED'}
    assert not (cfg.cookies_dir / f'{cid}.txt').exists()
    assert db.one('SELECT auth_status FROM channel')['auth_status'] == 'EXPIRED'


def test_invalid_cookies_keep_the_old_file(client, db, cfg):
    cid = add_channel(db, add_streamer(db))
    good = cookie(int(time.time()) + 1000)
    put_cookies(client, cid, good)
    r = put_cookies(client, cid, 'мусор')
    assert (r.status_code, r.json()) == (400, {'code': 'COOKIES_INVALID'})
    assert (cfg.cookies_dir / f'{cid}.txt').read_text(encoding='utf-8') == good


def test_cookies_errors(client, db):
    cid = add_channel(db, add_streamer(db))
    assert put_cookies(client, 99, cookie(0)).json() == {'code': 'CHANNEL_NOT_FOUND'}
    assert client.put(f'/v1/channels/{cid}/cookies').status_code == 422
    assert put_cookies(client, 'x', cookie(0)).status_code == 422


def test_delete_cookies(client, db, cfg):
    cid = add_channel(db, add_streamer(db))
    put_cookies(client, cid, cookie(0))
    for _ in range(2):
        assert client.delete(f'/v1/channels/{cid}/cookies').status_code == 204
    assert not (cfg.cookies_dir / f'{cid}.txt').exists()
    assert db.one('SELECT auth_status FROM channel')['auth_status'] is None
    assert client.delete('/v1/channels/99/cookies').json() == {'code': 'CHANNEL_NOT_FOUND'}
    assert client.delete('/v1/channels/x/cookies').status_code == 422


# ------------------------------------------------------------------ диск

def test_disk(client, monkeypatch):
    set_disk(monkeypatch, free_gb=10, total_gb=40)
    assert client.get('/v1/disk').json() == {'total': 40 * GIB, 'used': 30 * GIB, 'free': 10 * GIB, 'min_free_gb': 2}


def test_disk_usage_is_total_minus_free(cfg):
    from app import disk
    got = disk.usage(cfg.segments_dir)
    assert got['used'] == got['total'] - got['free'] and all(isinstance(v, int) for v in got.values())


@pytest.mark.parametrize('value', [1, 40, 15])
def test_put_disk(client, monkeypatch, value):
    """Порог в диапазоне, в том числе выше свободного места, сохраняется и возвращается в ответе."""
    set_disk(monkeypatch, free_gb=10, total_gb=40.9)
    r = client.put('/v1/disk', json={'min_free_gb': value})
    assert r.status_code == 200 and r.json()['min_free_gb'] == value
    assert client.get('/v1/disk').json()['min_free_gb'] == value


@pytest.mark.parametrize('value', [0, -1, 41])
def test_put_disk_out_of_range(client, monkeypatch, value):
    set_disk(monkeypatch, free_gb=10, total_gb=40.9)
    r = client.put('/v1/disk', json={'min_free_gb': value})
    assert (r.status_code, r.json()) == (400, {'code': 'MIN_FREE_OUT_OF_RANGE'})
    assert client.get('/v1/disk').json()['min_free_gb'] == 2


@pytest.mark.parametrize('body', [{}, {'min_free_gb': None}, {'min_free_gb': 'x'}, {'min_free_gb': 1.5}])
def test_put_disk_422(client, body):
    assert client.put('/v1/disk', json=body).status_code == 422
