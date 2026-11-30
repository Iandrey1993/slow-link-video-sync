"""Запросы домашнего ПК: очередь сегментов, отметка скачанных, удаление строки, выдача заданий.

functions/segments-queue.md, mark-downloaded.md, mark-skipped.md, build-tasks.md."""
import json

import pytest

from app.db import Db
from helpers_recorder import (UUID, add_channel, add_record, add_segment, add_streamer, ago, api, segments,
                              streamer_with_record)


@pytest.fixture
def client(cfg, db):
    with api(cfg) as c:
        yield c


def queue(c, limit=300, exclude=()):
    r = c.post('/v1/segments/queue', json={'limit': limit, 'exclude': list(exclude)})
    assert r.status_code == 200
    return r.json()


def key(rid, seq, track='av'):
    return {'record_id': rid, 'track': track, 'seq': seq}


def keys(answer):
    return [(s['record_id'], s['track'], s['seq']) for s in answer['segments']]


# ------------------------------------------------------------------ очередь сегментов

def test_queue_answer(client, db):
    sid, _, rid = streamer_with_record(db, tracks='video,audio')
    created = ago(minutes=1)
    add_segment(db, rid, 41, track='video', ext='m4s', duration=2.5, height=720, after_pause=1, created=created,
                downloaded=0, init='init_41.mp4')
    started = db.one('SELECT started_at FROM record')['started_at']
    assert queue(client) == {
        'records': [{'id': rid, 'streamer_id': sid, 'streamer_temp_path_id': UUID, 'streamer': 'test_twitch',
                     'site': 'Twitch', 'tracks': ['video', 'audio'], 'started_at': started}],
        'segments': [{'record_id': rid, 'track': 'video', 'seq': 41, 'ext': 'm4s', 'duration': 2.5, 'height': 720,
                      'after_pause': True, 'created_at': created}]}


def test_nothing_to_download(client, db):
    streamer_with_record(db)
    assert queue(client) == {'records': [], 'segments': []}


def test_exclude_is_optional(client, db):
    _, _, rid = streamer_with_record(db)
    add_segment(db, rid, 1, downloaded=0)
    assert keys(client.post('/v1/segments/queue', json={'limit': 5}).json()) == [(rid, 'av', 1)]


def test_downloaded_and_excluded_are_not_given(client, db):
    _, _, rid = streamer_with_record(db)
    for seq in range(1, 5):
        add_segment(db, rid, seq, downloaded=int(seq == 1))
    assert keys(queue(client, exclude=[key(rid, 3), key(rid, 3, 'video'), key(999, 4)])) == [(rid, 'av', 2), (rid, 'av', 4)]


def test_fmp4_is_given_without_init_file(client, db):
    """Начального файла fMP4 ещё нет. Сегменты отдаются сразу."""
    _, _, rid = streamer_with_record(db)
    add_segment(db, rid, 1, ext='m4s', init='init_1.mp4', downloaded=0)
    assert keys(queue(client)) == [(rid, 'av', 1)]


def test_round_robin_by_records(client, db):
    """По кругу записей: первый ещё не скачанный сегмент каждой записи, потом второй."""
    _, cid, first = streamer_with_record(db)
    second = add_record(db, cid, db.one('SELECT id FROM streamer')['id'])
    for seq in (1, 2, 5):
        add_segment(db, first, seq, downloaded=0)
        add_segment(db, second, seq + 100, downloaded=0)
    assert keys(queue(client)) == [(first, 'av', 1), (second, 'av', 101), (first, 'av', 2), (second, 'av', 102),
                                   (first, 'av', 5), (second, 'av', 105)]
    assert keys(queue(client, limit=3)) == [(first, 'av', 1), (second, 'av', 101), (first, 'av', 2)]


def test_tracks_of_one_number_are_together(client, db):
    _, cid, rid = streamer_with_record(db, tracks='video,audio')
    for seq in (1, 2):
        for track in ('video', 'audio'):
            add_segment(db, rid, seq, track=track, downloaded=0)
    assert keys(queue(client)) == [(rid, 'audio', 1), (rid, 'video', 1), (rid, 'audio', 2), (rid, 'video', 2)]


def test_records_only_for_given_segments(client, db):
    _, cid, first = streamer_with_record(db)
    second = add_record(db, cid, 1)
    add_segment(db, first, 1, downloaded=0)
    add_segment(db, second, 1, downloaded=0)
    assert [r['id'] for r in queue(client, limit=1)['records']] == [first]
    assert sorted(r['id'] for r in queue(client)['records']) == [first, second]


def test_sync_off_holds_records(client, db):
    sid, _, rid = streamer_with_record(db, sync=0)
    add_segment(db, rid, 1, downloaded=0)
    assert queue(client) == {'records': [], 'segments': []}
    db.run('UPDATE streamer SET sync_enabled = 1')
    assert keys(queue(client)) == [(rid, 'av', 1)]


def test_deleted_channel_is_given_with_sync_off(client, db):
    """При streamer.sync_enabled = 0 очередь выдаёт остаток удалённого канала, записи существующих ждут."""
    sid, cid, rid = streamer_with_record(db, sync=0)
    extra = add_channel(db, sid, position=1)
    removed = add_record(db, extra, sid)
    add_segment(db, rid, 1, downloaded=0)
    add_segment(db, removed, 1, downloaded=0)
    db.run('DELETE FROM channel WHERE id = ?', extra)
    assert keys(queue(client)) == [(removed, 'av', 1)]


def test_deleted_streamer_is_given_after_restart(cfg, db):
    """После удаления стримера очередь выдаёт остаток с сохранёнными именем, сайтом и UUID, в том числе после перезапуска."""
    sid, cid, rid = streamer_with_record(db, sync=0)
    add_segment(db, rid, 1, downloaded=0)
    db.run('DELETE FROM channel')
    db.run('DELETE FROM streamer')
    for _ in range(2):
        with api(cfg) as c:
            got = queue(c)
            assert keys(got) == [(rid, 'av', 1)]
            rec = got['records'][0]
            assert (rec['streamer_id'], rec['streamer'], rec['site'], rec['streamer_temp_path_id']) == (
                sid, 'test_twitch', 'Twitch', UUID)


@pytest.mark.parametrize('body', [
    {}, {'limit': 0}, {'limit': 1001}, {'limit': '5'}, {'limit': 1.5}, {'limit': None}, {'limit': 5, 'exclude': None},
    {'limit': 5, 'exclude': [{'record_id': 1, 'track': 'av'}]},
    {'limit': 5, 'exclude': [{'record_id': '1', 'track': 'av', 'seq': 1}]},
    {'limit': 5, 'exclude': [{'record_id': 1, 'track': 'data', 'seq': 1}]},
    {'limit': 5, 'exclude': [{'record_id': 1, 'track': 'av', 'seq': 'x'}]}])
def test_queue_422(client, body):
    assert client.post('/v1/segments/queue', json=body).status_code == 422


@pytest.mark.parametrize('limit', [1, 1000])
def test_queue_limit_edges(client, limit):
    assert client.post('/v1/segments/queue', json={'limit': limit}).status_code == 200


# ------------------------------------------------------------------ отметка скачанных

def mark(c, *items):
    return c.post('/v1/segments/downloaded', json={'segments': list(items)})


def test_mark_downloaded(client, db):
    _, _, rid = streamer_with_record(db)
    for seq in (1, 2, 3):
        add_segment(db, rid, seq, downloaded=0)
    r = mark(client, key(rid, 1), key(rid, 2))
    assert r.status_code == 200 and r.json() == {'updated': 2}
    assert keys(queue(client)) == [(rid, 'av', 3)]
    assert mark(client, key(rid, 2), key(rid, 3)).json() == {'updated': 1}         # повтор второй раз не считается


def test_unknown_keys_are_skipped(client, db):
    """Ключ удалённой записи пропускается, остальные отмечаются. Повтор после удаления записи — 200."""
    _, _, rid = streamer_with_record(db)
    add_segment(db, rid, 1, downloaded=0)
    assert mark(client, key(999, 1), key(rid, 77), key(rid, 1, 'video'), key(rid, 1)).json() == {'updated': 1}
    db.run('DELETE FROM segment')
    db.run('DELETE FROM record')
    r = mark(client, key(rid, 1))
    assert r.status_code == 200 and r.json() == {'updated': 0}


def test_mark_creates_no_task_and_keeps_files(client, db, cfg):
    """Отметка отвечает сразу: задание создаёт проход, файл удаляет очистка."""
    from helpers_recorder import put_file
    _, _, rid = streamer_with_record(db, status='FINISHED', finished=ago(hours=1))
    add_segment(db, rid, 1, downloaded=0)
    f = put_file(cfg, rid, 'av', '1.ts')
    mark(client, key(rid, 1))
    assert f.exists() and db.all('SELECT * FROM build_task') == []


def test_mark_is_one_transaction(client, db, monkeypatch):
    _, _, rid = streamer_with_record(db)
    add_segment(db, rid, 1, downloaded=0)
    add_segment(db, rid, 2, downloaded=0)
    calls = []
    real = Db.run_many

    def run_many(self, sql, rows):
        calls.append(list(rows))
        return real(self, sql, rows)
    monkeypatch.setattr(Db, 'run_many', run_many)
    mark(client, key(rid, 1), key(rid, 2))
    assert len(calls) == 1 and len(calls[0]) == 2


@pytest.mark.parametrize('body', [{}, {'segments': []}, {'segments': None}, {'segments': [{'record_id': 1, 'track': 'av'}]},
                                  {'segments': [{'record_id': 1, 'track': 'x', 'seq': 1}]},
                                  {'segments': [{'record_id': '1', 'track': 'av', 'seq': 1}]}])
def test_mark_422(client, body):
    assert client.post('/v1/segments/downloaded', json=body).status_code == 422


# ------------------------------------------------------------------ удаление строки отсутствующего сегмента

def remove(c, body):
    return c.post('/v1/segment/remove', json=body)


def test_remove_segment_row(client, db):
    _, _, rid = streamer_with_record(db, tracks='video,audio')
    for track in ('video', 'audio'):
        add_segment(db, rid, 41, track=track, downloaded=0)
    r = remove(client, key(rid, 41, 'video'))
    assert r.status_code == 200 and r.json() is True
    assert keys(queue(client)) == [(rid, 'audio', 41)] and segments(db, rid, 'video') == []


def test_remove_returns_false(client, db):
    """Повтор, удалённая запись и строка с downloaded = 1 — 200 с телом false."""
    _, _, rid = streamer_with_record(db)
    add_segment(db, rid, 1, downloaded=0)
    add_segment(db, rid, 2, downloaded=1)
    assert remove(client, key(rid, 1)).json() is True
    for body in (key(rid, 1), key(rid, 2), key(999, 1)):
        r = remove(client, body)
        assert r.status_code == 200 and r.json() is False
    assert segments(db, rid) == [2]


@pytest.mark.parametrize('body', [
    {}, {'track': 'av', 'seq': 1}, {'record_id': 1, 'seq': 1}, {'record_id': 1, 'track': 'av'},
    {'record_id': '1', 'track': 'av', 'seq': 1}, {'record_id': 1, 'track': 'av', 'seq': '1'},
    {'record_id': 1, 'track': 'other', 'seq': 1}, {'record_id': 1, 'track': 'av', 'seq': 1.5},
    {'record_id': None, 'track': 'av', 'seq': 1}, {'record_id': True, 'track': 'av', 'seq': 1}])
def test_remove_422(client, body):
    assert remove(client, body).status_code == 422


# ------------------------------------------------------------------ выдача заданий на сборку

def add_task(db, rid=57, kind='build', init=None, segs=None):
    return db.run('INSERT INTO build_task (record_id, type, streamer_name, site, streamer_temp_path_id, init, segments) '
                  "VALUES (?, ?, 'test_twitch', 'Twitch', ?, ?, ?)", rid, kind, UUID, json.dumps(init or {}),
                  json.dumps(segs or []))


def ask(c, after=0, limit=10):
    return c.get('/v1/build/tasks', params={'after': after, 'limit': limit})


def ids(r):
    assert r.status_code == 200
    return [t['id'] for t in r.json()['tasks']]


def test_task_is_given_from_its_row(client, db):
    """Записи и её файлов на сервере уже нет. Задание отдаётся целиком из строки, без дорожек, которых нет в init."""
    seg = {'track': 'video', 'seq': 1, 'ext': 'm4s', 'duration': 2.0, 'created_at': ago(hours=1), 'after_pause': False}
    tid = add_task(db, init={'video': 'AAAA'}, segs=[seg], kind='last')
    assert ask(client).json() == {'tasks': [{
        'id': tid, 'record_id': 57, 'type': 'last', 'streamer_name': 'test_twitch', 'site': 'Twitch',
        'streamer_temp_path_id': UUID, 'init': {'video': 'AAAA'}, 'segments': [seg]}]}


def test_no_tasks(client):
    assert ask(client).json() == {'tasks': []}


def test_after_returns_newer_in_order(client, db):
    for _ in range(15):
        add_task(db)
    assert ids(ask(client, after=13)) == [14, 15]
    assert ids(ask(client, after=15)) == []


def test_lost_answer_is_repeated(client, db):
    """Ответ с заданиями потерялся. Home повторяет after и получает их снова."""
    for _ in range(3):
        add_task(db)
    assert ids(ask(client, after=1)) == [2, 3] == ids(ask(client, after=1))


def test_confirmed_tasks_are_deleted(client, db):
    for _ in range(3):
        add_task(db, kind='last')
    ask(client, after=2)
    assert [t['id'] for t in db.all('SELECT id FROM build_task')] == [3]
    ask(client, after=3)
    assert db.all('SELECT id FROM build_task') == []


def test_limit(client, db):
    for _ in range(25):
        add_task(db)
    assert ids(ask(client, limit=10)) == list(range(1, 11))
    assert ids(ask(client, after=10, limit=100)) == list(range(11, 26))


@pytest.mark.parametrize('params', [{}, {'after': 0}, {'limit': 10}, {'after': -1, 'limit': 10}, {'after': 0, 'limit': 0},
                                    {'after': 0, 'limit': 101}, {'after': 'x', 'limit': 10}, {'after': 0, 'limit': 'x'},
                                    {'after': 1.5, 'limit': 10}])
def test_tasks_422(client, db, params):
    add_task(db)
    assert client.get('/v1/build/tasks', params=params).status_code == 422
    assert len(db.all('SELECT id FROM build_task')) == 1


@pytest.mark.parametrize('limit', [1, 100])
def test_tasks_limit_edges(client, limit):
    assert ask(client, limit=limit).status_code == 200


def test_tasks_reset(client, db):
    """База создана заново, последний выданный номер 2, after=500 — 409 TASKS_RESET, ничего не удаляется."""
    add_task(db)
    add_task(db)
    r = ask(client, after=500)
    assert r.status_code == 409 and r.json() == {'code': 'TASKS_RESET'}
    assert len(db.all('SELECT id FROM build_task')) == 2


def test_tasks_reset_on_empty_base(client):
    assert ask(client, after=0).status_code == 200
    assert ask(client, after=1).json() == {'code': 'TASKS_RESET'}


def test_last_issued_number_survives_deletion(client, db):
    """Сравнивается с последним номером, который когда-либо выдан, а не с оставшимися строками."""
    for _ in range(3):
        add_task(db)
    ask(client, after=3)
    assert ask(client, after=3).json() == {'tasks': []}
    assert ask(client, after=4).status_code == 409
    assert add_task(db) == 4


def test_removed_endpoints(client):
    """Прежних точек входа больше нет: список, записи и отметки сборки."""
    for method, path in (('GET', '/v1/streamers'), ('GET', '/v1/records'), ('POST', '/v1/segments/built'),
                         ('POST', '/v1/segments/skipped'), ('DELETE', '/v1/streamers/1')):
        assert client.request(method, path, json={}).status_code in (404, 405), path


def test_helper_streamer(db):
    assert add_streamer(db) == 1
