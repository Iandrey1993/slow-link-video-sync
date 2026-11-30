"""Редкие сбои программы ПК: сертификат, токен, база, остановка посреди работы."""
import threading
import time
from pathlib import Path

import httpx
import pytest

from cam_recorder_home.build import Builder
from cam_recorder_home.server import CertMismatch, Server, ServerUnavailable
from helpers_home import Home, make_cfg, wait
from test_home_build import Stand, seg, task

CERT = httpx.ConnectError('[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed')
CERT_ROW = ['Сертификат сервера не подходит, скопируйте новый root.crt']


@pytest.fixture
def builder(tmp_path):
    h = Stand(tmp_path)
    yield h
    h.db.close()


# ------------------------------------------------------------------ сертификат и токен

def test_https_without_root_crt_sends_nothing(tmp_path):
    server = Server(make_cfg(tmp_path, server_url='https://203.0.113.10'))
    with pytest.raises(CertMismatch):
        server.client()


def test_wrong_certificate_is_not_server_down(home):
    home.fake.set('POST /v1/segments/queue', CERT)
    home.syncer.refill()
    assert home.problems.list() == CERT_ROW and not home.server.down.is_set()


def test_connections_are_reopened_after_wrong_certificate(home):
    """После замены root.crt программа соединяется заново без перезапуска."""
    first = home.server.client()
    home.server.files()
    home.fake.set('POST /v1/segments/queue', CERT)
    home.syncer.refill()
    assert first.is_closed and home.server.client() is not first


def test_wrong_certificate_while_downloading(home, monkeypatch):
    item = home.start(home.item())
    monkeypatch.setattr(home.server, 'files', lambda: (_ for _ in ()).throw(CertMismatch('x')))
    home.fake.set(f'HEAD {item.url}', CERT)
    home.syncer.download_item(item)
    assert CERT_ROW[0] in home.problems.list() and home.syncer.processing == {} and home.syncer.downloaded == {}


def test_wrong_token_while_downloading(home):
    item = home.start(home.item())
    home.fake.set(f'GET {item.url}', (401, b''))
    home.fake.set(f'HEAD {item.url}', (401, None))
    home.syncer.download_item(item)
    assert 'Сервер не принял токен: проверьте API_TOKEN в home.env' in home.problems.list()


# ------------------------------------------------------------------ сервер недоступен и остановка

def test_no_file_or_event_requests_while_down(home):
    home.server.mark_down()
    with pytest.raises(ServerUnavailable):
        home.server.stream('/v1/segments/1/av/1.ts', {}, timeout=1)
    with pytest.raises(ServerUnavailable):
        with home.server.events(1):
            pass
    assert home.fake.calls == []


def test_stop_while_server_is_down(home):
    item = home.start(home.item())
    home.server.mark_down()
    t = threading.Thread(target=home.syncer.download_item, args=(item,))
    t.start()
    time.sleep(0.05)
    home.syncer.stop()
    t.join(2)
    assert not t.is_alive() and home.fake.calls == []


def test_stop_between_attempts(home):
    item = home.start(home.item())
    home.fake.set(f'GET {item.url}', lambda r: home.syncer.stop_event.set() or httpx.Response(500))
    home.syncer.download_item(item)
    assert home.fake.count(f'GET {item.url}') == 1 and home.problems.list() == []


def test_ack_loop_survives_error(tmp_path, monkeypatch):
    home = Home(tmp_path, ack_interval=0.02)
    calls = []

    def send():
        calls.append(1)
        raise RuntimeError('сбой')
    monkeypatch.setattr(home.syncer, 'send_downloaded', send)
    t = threading.Thread(target=home.syncer._ack_loop, daemon=True)
    t.start()
    assert wait(lambda: len(calls) >= 2)
    home.syncer.stop()
    t.join(2)


def test_segment_of_unknown_record_is_skipped(home):
    home.fake.set('POST /v1/segments/queue', (200, {'records': [], 'segments': [
        {'record_id': 5, 'track': 'av', 'seq': 1, 'ext': 'ts'}]}))
    home.syncer.refill()
    assert not home.syncer.queue


def test_old_speed_samples_are_forgotten(home, monkeypatch):
    from cam_recorder_home import sync
    at = [10.0]
    monkeypatch.setattr(sync.time, 'monotonic', lambda: at[0])
    home.syncer._count(1000)
    at[0] += 10
    home.syncer._count(500)
    assert home.syncer.speed() == 100 and len(home.syncer._speed) == 1


# ------------------------------------------------------------------ сборка

def test_streamer_folders_cannot_be_read(builder, monkeypatch):
    """Текущая папка скачивания недоступна, хотя папка задания на месте: попытка не считается."""
    builder.load(task(1, seg(1)))
    builder.cfg.download_dir = builder.cfg.download_dir.parent / 'нет такой'
    builder.builder.run_pass()
    assert builder.row()['failed_attempts'] == 0 and builder.row()['build'] == 0
    assert 'нет такой' in builder.problems.list()[0]


def test_only_work_folders_are_removed(builder):
    """Путь в строке не похож на рабочую папку — ничего не удаляется."""
    precious = builder.cfg.download_dir / 'test_twitch' / 'a' / 'b'
    precious.mkdir(parents=True)
    builder.load(task(1, kind='clean'))
    builder.db.run('UPDATE build_task SET work_dir = ?', str(precious))
    builder.run()
    assert precious.exists() and len(builder.rows()) == 1


def test_error_that_cannot_be_saved_does_not_stop_others(builder, monkeypatch):
    builder.load(task(1, seg(1), rid=57), task(2, seg(2), rid=58))
    builder.ffmpeg.fail = lambda cmd: '57' in ' '.join(cmd)
    real = builder.db.run

    def run(sql, *args):
        if 'failed_attempts = ?' in sql:
            raise RuntimeError('база занята')
        return real(sql, *args)
    monkeypatch.setattr(builder.db, 'run', run)
    builder.run()
    assert len(builder.videos()) == 1


def test_attempts_that_cannot_be_reset_do_not_stop_builder(tmp_path, monkeypatch):
    home = Stand(tmp_path, build_interval=0.02)
    home.load(task(1, seg(1)))
    monkeypatch.setattr(home.builder, 'reset_attempts', lambda: (_ for _ in ()).throw(RuntimeError('база занята')))
    home.builder.start()
    assert wait(lambda: home.videos())
    home.builder.stop()
    home.builder.join(3)
    home.db.close()


def test_temporary_file_that_cannot_be_removed(builder, monkeypatch, caplog):
    builder.load(task(1, seg(1)))
    builder.ffmpeg.fail = lambda cmd: True
    real = Path.unlink

    def unlink(self, *a, **kw):
        if self.name.endswith('.part.mp4'):
            raise PermissionError('занят')
        return real(self, *a, **kw)
    monkeypatch.setattr(Path, 'unlink', unlink)
    builder.run()
    assert builder.row()['failed_attempts'] == 1 and 'занят' in caplog.text


def test_builder_does_not_build_after_stop(builder):
    builder.load(task(1, seg(1)), task(2, seg(2)))
    builder.ffmpeg.before = lambda cmd: builder.builder.stop()
    builder.run()
    assert len(builder.ffmpeg.commands) == 1 and isinstance(builder.builder, Builder)


# ------------------------------------------------------------------ события страницы

def test_events_without_settings(tmp_path):
    from cam_recorder_home.events import PageEvents
    from test_home_events import Page
    home = Home(tmp_path, server_url='', server_probe_interval=0.05)
    server = Server(home.cfg)
    events = PageEvents(home.cfg, server, home.problems, home.syncer, None)
    events.open(Page())
    assert wait(lambda: home.problems.list() == ['В home.env не задана настройка: SERVER_URL'])
    events.stop()


def test_events_with_wrong_certificate(tmp_path):
    from test_home_events import EVENTS, Stand as EventsStand
    home = EventsStand(tmp_path)
    home.fake.set(EVENTS, CERT)
    home.open()
    assert wait(lambda: home.problems.list() == CERT_ROW) and not home.server.down.is_set()
    home.events.stop()


def test_send_to_stopped_loop_is_safe():
    import asyncio

    from cam_recorder_home.events import Page
    loop = asyncio.new_event_loop()

    async def make():
        return Page(loop)
    page = loop.run_until_complete(make())
    loop.close()
    page.send('state', {})
    assert page.take() == [('state', {})]


def test_stray_file_in_temp_is_not_counted(tmp_path):
    from test_home_events import Stand as EventsStand
    home = EventsStand(tmp_path)
    (home.cfg.download_dir / '.temp').mkdir()
    (home.cfg.download_dir / '.temp' / 'x.ts').write_bytes(b'1')
    home.events.count()
    assert home.events.local('x.ts') == {'segments': 0, 'bytes': 0}
    home.events.stop()
