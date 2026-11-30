"""Конфиг recorder.env: значения по умолчанию заданы в коде, строка в env их переопределяет (README, раздел «Конфиг»)."""
from pathlib import Path

import pytest

from app import config
from app.config import parse_duration, parse_durations

NAMES = ['CHANNEL_CHECK_INTERVALS', 'PRIVATE_CHECK_INTERVAL', 'SWITCH_DELAY', 'MAIN_PRIVATE_CHECK_INTERVAL',
         'MAIN_OFFLINE_CHECK_INTERVAL', 'RECORD_MAX_HEIGHT', 'BROADCAST_LOST_TIMEOUT', 'NO_SEGMENTS_TIMEOUT',
         'LOST_CHECK_INTERVAL', 'PLAYLIST_CONNECTIONS', 'PLAYLIST_TIMEOUT', 'SITE_CONNECTIONS', 'SITE_SEGMENT_TIMEOUT',
         'SITE_SEGMENT_ATTEMPTS', 'SITE_INIT_ATTEMPTS', 'SITE_TASK_MAX_AGE', 'CLEANUP_INTERVAL',
         'BUILD_TASKS_INTERVAL', 'RECORD_SETTLE_TIME', 'EVENTS_INTERVAL', 'EVENTS_PING_INTERVAL', 'PIECE_MAX',
         'ADAPTERS']


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)


def test_parse_duration():
    assert [parse_duration(v) for v in ('60s', '5m', '1h', '30')] == [60, 300, 3600, 30]
    with pytest.raises(ValueError):
        parse_duration('soon')


def test_parse_durations():
    assert parse_durations('1m,3m,5m,10m,15m') == [60, 180, 300, 600, 900]
    with pytest.raises(ValueError):
        parse_durations(' , ')


def test_defaults_match_analytics(tmp_path, monkeypatch):
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    c = config.load()
    assert c.channel_check_intervals == [60, 180, 300, 600, 900]
    assert (c.private_check_interval, c.switch_delay) == (60, 15)
    assert (c.main_private_check_interval, c.main_offline_check_interval) == (60, 300)
    assert (c.record_max_height, c.broadcast_lost_timeout, c.no_segments_timeout, c.lost_check_interval) == \
        (1080, 300, 15, 30)
    assert (c.playlist_connections, c.playlist_timeout) == (10, 5)
    assert (c.site_connections, c.site_segment_timeout, c.site_segment_attempts, c.site_init_attempts,
            c.site_task_max_age) == (60, 10, 3, 5, 120)
    assert (c.cleanup_interval, c.build_tasks_interval, c.record_settle_time, c.piece_max) == (120, 60, 180, 3600)
    assert (c.events_interval, c.events_ping_interval) == (1, 15)
    assert c.adapters == ['http://ms-adapter-ytdlp:8080']


def test_config_object_has_the_same_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    assert config.Config(data_dir=tmp_path) == config.load()


def test_env_overrides(tmp_path, monkeypatch):
    values = {'DATA_DIR': str(tmp_path), 'PLAYLIST_CONNECTIONS': '4', 'PLAYLIST_TIMEOUT': '2s',
              'SITE_CONNECTIONS': '7', 'SITE_SEGMENT_TIMEOUT': '3s', 'SITE_SEGMENT_ATTEMPTS': '2',
              'SITE_INIT_ATTEMPTS': '6', 'SITE_TASK_MAX_AGE': '1m', 'BUILD_TASKS_INTERVAL': '30s',
              'RECORD_SETTLE_TIME': '90s', 'PIECE_MAX': '30m', 'EVENTS_INTERVAL': '2s',
              'EVENTS_PING_INTERVAL': '20s', 'CLEANUP_INTERVAL': '1m'}
    for k, v in values.items():
        monkeypatch.setenv(k, v)
    c = config.load()
    assert (c.playlist_connections, c.playlist_timeout, c.site_connections, c.site_segment_timeout) == (4, 2, 7, 3)
    assert (c.site_segment_attempts, c.site_init_attempts, c.site_task_max_age) == (2, 6, 60)
    assert (c.build_tasks_interval, c.record_settle_time, c.piece_max) == (30, 90, 1800)
    assert (c.events_interval, c.events_ping_interval, c.cleanup_interval) == (2, 20, 60)


def test_settle_time_must_exceed_task_age(tmp_path, monkeypatch):
    """RECORD_SETTLE_TIME больше SITE_TASK_MAX_AGE, иначе кусок соберётся раньше, чем сегменты придут с сайта."""
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('SITE_TASK_MAX_AGE', '3m')
    with pytest.raises(ValueError, match='RECORD_SETTLE_TIME'):
        config.load()


def test_example_file_lists_every_setting():
    text = (Path(__file__).resolve().parents[2] / 'recorder.env.example').read_text(encoding='utf-8')
    values = dict(line.split('=', 1) for line in text.splitlines() if line and not line.startswith('#') and '=' in line)
    assert set(NAMES) | {'API_TOKEN', 'WEB_USER', 'WEB_PASSWORD_HASH'} == set(values)
