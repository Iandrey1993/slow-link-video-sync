"""Схема recorder.db (README, раздел «База»; «Запуск и перезапуск», пункт 1)."""
import sqlite3

import pytest

from helpers_recorder import add_channel, add_record, add_segment, add_streamer, streamer_with_record

COLUMNS = {
    'streamer': ['id', 'position', 'pinned', 'record_enabled', 'sync_enabled', 'created_at', 'temp_path_id', 'name'],
    'channel': ['id', 'streamer_id', 'position', 'url', 'adapter', 'site', 'site_channel_id', 'title', 'auth_status',
                'live_state', 'checked_at', 'last_live_at', 'created_at'],
    'record': ['id', 'channel_id', 'streamer_id', 'site', 'streamer_name', 'streamer_temp_path_id', 'status',
               'finish_reason', 'height', 'tracks', 'media_url', 'audio_url', 'started_at', 'finished_at',
               'last_task_seq'],
    'segment': ['record_id', 'track', 'seq', 'ext', 'duration', 'size', 'height', 'created_at', 'after_pause',
                'downloaded', 'init_file'],
    'build_task': ['id', 'record_id', 'type', 'streamer_name', 'site', 'streamer_temp_path_id', 'init', 'segments'],
    'setting': ['id', 'disk_min_free_gb'],
}


@pytest.mark.parametrize('table', COLUMNS)
def test_schema_columns(db, table):
    assert sorted(c['name'] for c in db.all(f'PRAGMA table_info({table})')) == sorted(COLUMNS[table])


def test_nullable_columns(db):
    required = {t: {c['name'] for c in db.all(f'PRAGMA table_info({t})') if c['notnull']} for t in COLUMNS}
    assert 'channel_id' not in required['record'] and {'streamer_id', 'site', 'streamer_name'} <= required['record']
    assert 'init_file' not in required['segment']
    assert not {'auth_status', 'live_state', 'checked_at', 'last_live_at'} & required['channel']


def test_first_start_creates_setting_with_2_gb(db):
    assert db.all('SELECT * FROM setting') == [{'id': 1, 'disk_min_free_gb': 2}]


def test_channel_is_unique_by_site_and_id(db):
    sid = add_streamer(db)
    cid = add_channel(db, sid)
    with pytest.raises(sqlite3.IntegrityError):
        db.run('INSERT INTO channel (streamer_id, position, url, adapter, site, site_channel_id, title, created_at) '
               'SELECT streamer_id, 1, url, adapter, site, site_channel_id, title, created_at FROM channel WHERE id = ?',
               cid)


def test_deleting_channel_clears_record_channel(db):
    """ON DELETE SET NULL: внешние ключи включены на соединении."""
    sid, cid, rid = streamer_with_record(db)
    db.run('DELETE FROM channel WHERE id = ?', cid)
    assert db.one('SELECT channel_id, streamer_id, site FROM record WHERE id = ?', rid) == {
        'channel_id': None, 'streamer_id': sid, 'site': 'Twitch'}


@pytest.mark.parametrize('table', ['streamer', 'record', 'build_task'])
def test_ids_are_never_reused(db, table):
    sid, cid, rid = streamer_with_record(db)

    def insert():
        if table == 'streamer':
            return add_streamer(db)
        if table == 'record':
            return add_record(db, cid, sid)
        return db.run("INSERT INTO build_task (record_id, type, streamer_name, site, streamer_temp_path_id, init, "
                      "segments) VALUES (1, 'build', 'n', 's', 'u', '{}', '[]')")
    last = insert()
    db.run(f'DELETE FROM {table} WHERE id = ?', last)
    assert insert() == last + 1


def test_transaction_rolls_back_everything(db):
    sid = add_streamer(db)
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.run('UPDATE streamer SET sync_enabled = 0 WHERE id = ?', sid)
            add_channel(db, sid)
            raise RuntimeError
    assert db.one('SELECT sync_enabled FROM streamer')['sync_enabled'] == 1
    assert db.all('SELECT * FROM channel') == []


def test_add_segment_helper_matches_schema(db):
    _, _, rid = streamer_with_record(db)
    add_segment(db, rid, 1, init='init_1.mp4', ext='m4s')
    assert db.one('SELECT downloaded, after_pause, init_file FROM segment') == {
        'downloaded': 1, 'after_pause': 0, 'init_file': 'init_1.mp4'}
