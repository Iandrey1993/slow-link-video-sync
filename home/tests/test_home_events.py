"""События страницы на ПК (functions/page-events.md)."""
import asyncio
import json
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from cam_recorder_home import events as ev
from cam_recorder_home.events import PageEvents, parse_sse
from helpers_home import GIB, UUID, Home, wait

EVENTS = 'GET /v1/events'
DISK = {'total': 40 * GIB, 'used': 20 * GIB, 'free': 20 * GIB, 'min_free_gb': 2}


def streamer(sid=3, uuid=UUID):
    return {'id': sid, 'name': 'test', 'temp_path_id': uuid, 'record_enabled': True, 'sync_enabled': True, 'pinned': False,
            'last_live_at': None, 'pending_bytes': 0, 'channels': []}


def sse(name, data) -> bytes:
    return f'event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n'.encode()


FIRST = sse('streamers', [streamer()]) + sse('disk', DISK)


class Feed(httpx.SyncByteStream):
    """Поток Recorder: порции по команде теста; None — закрыть, исключение — оборвать."""

    def __init__(self, *parts):
        self.parts, self.lock, self.closed = list(parts), threading.Condition(), False

    def put(self, part):
        with self.lock:
            self.parts.append(part)
            self.lock.notify_all()

    def __iter__(self):
        while True:
            with self.lock:
                while not self.parts and not self.closed:
                    self.lock.wait(0.05)
                if not self.parts:
                    return
                part = self.parts.pop(0)
            if part is None:
                return
            if isinstance(part, Exception):
                raise part
            yield part

    def close(self):
        with self.lock:
            self.closed = True
            self.lock.notify_all()


class Page:
    """Открытая страница: копит присланные события."""

    def __init__(self):
        self.got: list[tuple] = []
        self.lock = threading.Lock()
        self.sent: dict = {}

    def send(self, name, data):
        with self.lock:
            self.got.append((name, json.loads(json.dumps(data))))

    def names(self):
        with self.lock:
            return [n for n, _ in self.got]

    def last(self, name):
        with self.lock:
            return [d for n, d in self.got if n == name][-1]

    def clear(self):
        with self.lock:
            self.got.clear()


class Stand(Home):
    def __init__(self, tmp_path, **kw):
        super().__init__(tmp_path, **{'events_interval': 100, 'server_probe_interval': 0.05, **kw})
        self.feeds: list[Feed] = []
        self.fake.set(EVENTS, self.connect)
        self.events = PageEvents(self.cfg, self.server, self.problems, self.syncer, 'a1b2c3d4')

    def connect(self, request):
        feed = Feed(FIRST)
        self.feeds.append(feed)
        return httpx.Response(200, stream=feed, headers={'Content-Type': 'text/event-stream'})

    def open(self) -> Page:
        page = Page()
        self.events.open(page)
        return page

    def open_ready(self) -> Page:
        page = self.open()
        assert wait(lambda: {'streamers', 'disk'} <= set(page.names()))
        return page


@pytest.fixture
def home(tmp_path):
    h = Stand(tmp_path)
    yield h
    h.events.stop()


# ================================================================== разбор потока

def test_parse_sse():
    got = list(parse_sse(iter(['event: streamers', 'data: [1]', '', ': комментарий', 'event: ping', 'data: {}', '',
                               'data: {"x": 1}', '', 'event: broken', 'data: {', ''])))
    assert got == [('streamers', [1]), ('ping', {})]


def test_parse_multiline_data():
    assert list(parse_sse(iter(['event: disk', 'data: {"a":', 'data: 1}', '']))) == [('disk', {'a': 1})]


# ================================================================== пункты 1 и 2: соединения

def test_state_is_sent_at_once(home):
    """Открыли страницу — сразу пришёл state, после ответа Recorder — streamers с local и disk."""
    page = home.open()
    assert page.names()[0] == 'state'
    assert page.got[0][1] == {'problems': [], 'download_dir': str(home.cfg.download_dir), 'speed': 0,
                              'build_revision': 'a1b2c3d4'}
    assert wait(lambda: len(page.names()) >= 3)
    assert page.names()[:3] == ['state', 'streamers', 'disk'] and page.last('disk') == DISK
    assert page.last('streamers')[0]['local'] == {'segments': None, 'bytes': None} or \
        page.last('streamers')[0]['local'] == {'segments': 0, 'bytes': 0}


def test_state_without_folder_and_revision(tmp_path):
    home = Stand(tmp_path, download_dir=None)
    home.events = PageEvents(home.cfg, home.server, home.problems, home.syncer, None)
    page = home.open()
    assert page.got[0][1]['download_dir'] is None and page.got[0][1]['build_revision'] is None
    home.events.stop()


def test_request_goes_through_second_pool(home, monkeypatch):
    used = []
    real = home.server.client
    monkeypatch.setattr(home.server, 'client', lambda: used.append(1) or real())
    home.open_ready()
    assert used and home.fake.names() == [EVENTS]
    assert home.fake.calls[0][2].headers['Authorization'] == 'Bearer token'


def test_second_page_uses_same_connection(home):
    """Вторая страница сразу получила state, streamers и disk, соединение с Recorder прежнее, одно."""
    home.open_ready()
    second = home.open()
    assert second.names() == ['state', 'streamers', 'disk'] and home.fake.count(EVENTS) == 1


def test_second_page_before_data(tmp_path):
    """Соединение с Recorder открыто, но данные ещё не приходили — только state, данные придут потом."""
    home = Stand(tmp_path)
    feed = Feed()
    home.fake.set(EVENTS, lambda r: httpx.Response(200, stream=feed))
    home.open()
    second = home.open()
    assert second.names() == ['state']
    feed.put(FIRST)
    assert wait(lambda: second.names() == ['state', 'streamers', 'disk'])
    home.events.stop()


def test_last_page_closes_everything(home):
    """Закрыли обе — соединение с Recorder закрыто, подсчёт объёма остановлен, данные забыты."""
    a, b = home.open_ready(), home.open()
    home.events.close(a)
    assert not home.feeds[0].closed and home.events.session
    home.events.close(b)
    assert home.events.session is None and wait(lambda: home.feeds[0].closed)
    assert wait(lambda: not [t for t in threading.enumerate() if t.name.startswith('page-')])
    again = home.open()
    assert again.names() == ['state']
    assert wait(lambda: 'disk' in again.names()) and home.fake.count(EVENTS) == 2


def test_closed_page_gets_nothing(home):
    a, b = home.open_ready(), home.open()
    home.events.close(a)
    a.clear()
    home.feeds[0].put(sse('disk', {**DISK, 'free': 5}))
    assert wait(lambda: b.last('disk')['free'] == 5) and a.names() == []


def test_closing_twice_is_safe(home):
    page = home.open_ready()
    home.events.close(page)
    home.events.close(page)


@pytest.mark.parametrize('end', [None, httpx.ReadTimeout('30 секунд тишины'), httpx.ReadError('обрыв'),
                                 httpx.RemoteProtocolError('обрыв')])
def test_lost_connection_is_opened_again(home, end):
    """Соединение закрылось или за EVENTS_TIMEOUT не пришло даже ping — Home открыл его заново."""
    page = home.open_ready()
    page.clear()
    home.feeds[0].put(end)
    assert wait(lambda: len(home.feeds) == 2) and wait(lambda: set(page.names()) >= {'streamers', 'disk'})
    assert not home.server.down.is_set() and home.problems.list() == []


def test_events_timeout_is_a_setting(tmp_path, monkeypatch):
    home = Stand(tmp_path, events_timeout=17)
    seen = []
    real = home.server.events
    monkeypatch.setattr(home.server, 'events', lambda timeout: seen.append(timeout) or real(timeout))
    home.open_ready()
    assert seen == [17]
    home.events.stop()


def test_read_timeout_of_request():
    """Срок ожидания данных — EVENTS_TIMEOUT, срок соединения короче."""
    from helpers_home import FakeServer, make_cfg, make_server
    import tempfile
    from pathlib import Path
    cfg = make_cfg(Path(tempfile.mkdtemp()))
    fake = FakeServer()
    server = make_server(cfg, fake)
    fake.set(EVENTS, (200, FIRST))
    with server.events(17) as r:
        assert r.status_code == 200
    timeout = fake.calls[0][2].extensions['timeout']
    assert timeout['read'] == 17 and timeout['connect'] <= 17


def test_closing_interrupts_reading_of_real_connection(tmp_path):
    """Закрыли последнюю страницу: соединение рвётся сразу, а не через EVENTS_TIMEOUT."""
    import socket

    from cam_recorder_home.server import Server
    listener = socket.create_server(('127.0.0.1', 0))
    closed = threading.Event()

    def serve():
        conn, _ = listener.accept()
        conn.recv(65536)
        conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n' + FIRST)
        conn.settimeout(10)
        try:
            if conn.recv(1) == b'':
                closed.set()
        except OSError:
            closed.set()
    threading.Thread(target=serve, daemon=True).start()
    home = Stand(tmp_path, server_url=f'http://127.0.0.1:{listener.getsockname()[1]}', events_timeout=60)
    home.server = Server(home.cfg)
    home.events = PageEvents(home.cfg, home.server, home.problems, home.syncer, None)
    page = home.open_ready()
    started = time.monotonic()
    home.events.close(page)
    assert closed.wait(3) and time.monotonic() - started < 3
    assert wait(lambda: not [t for t in threading.enumerate() if t.name == 'page-recorder'])
    listener.close()


def test_no_answer_means_server_unavailable(home):
    """Сервер недоступен — страница получила state с красной строкой. Вернулся — свежие streamers и disk."""
    home.fake.set(EVENTS, httpx.ConnectError('нет связи'))
    page = home.open()
    assert wait(home.server.down.is_set) and home.problems.list() == ['Сервер недоступен']
    home.events.tick()
    assert page.last('state')['problems'] == ['Сервер недоступен']
    calls = home.fake.count(EVENTS)
    time.sleep(0.2)
    assert home.fake.count(EVENTS) == calls                  # пока сервер недоступен, запросов нет
    home.fake.set(EVENTS, home.connect)
    home.fake.set('GET /v1/disk', (200, DISK))
    home.syncer.probe()
    assert wait(lambda: 'streamers' in page.names() and 'disk' in page.names())
    home.events.tick()
    assert page.last('state')['problems'] == []


def test_data_stays_while_server_is_down(home):
    """Сервер пропал: таблица на странице прежняя, новых streamers без данных нет."""
    page = home.open_ready()
    page.clear()
    home.fake.set(EVENTS, httpx.ConnectError('нет связи'))
    home.feeds[0].put(None)
    assert wait(home.server.down.is_set)
    assert 'streamers' not in page.names() and 'disk' not in page.names()


@pytest.mark.parametrize('status', [502, 503, 404])
def test_other_answer_is_repeated_by_interval(tmp_path, status):
    """Recorder перезапускается, Caddy отвечает 502 — Home повторяет раз в SERVER_PROBE_INTERVAL."""
    home = Stand(tmp_path, server_probe_interval=0.1)
    home.fake.set(EVENTS, (status, ''))
    home.open()
    time.sleep(0.35)
    assert 3 <= home.fake.count(EVENTS) <= 5 and not home.server.down.is_set() and home.problems.list() == []
    home.events.stop()


def test_wrong_token_is_shown(home):
    home.fake.set(EVENTS, (401, {}))
    home.open()
    assert wait(lambda: home.problems.list() == ['Сервер не принял токен: проверьте API_TOKEN в home.env'])


def test_connection_that_closes_empty_is_not_a_busy_loop(home):
    home.fake.set(EVENTS, (200, b''))
    home.open()
    time.sleep(0.2)
    assert home.fake.count(EVENTS) <= 6


# ================================================================== пункт 3: пересылка

def test_ping_of_recorder_is_not_forwarded(home):
    page = home.open_ready()
    page.clear()
    home.feeds[0].put(sse('ping', {}))
    home.feeds[0].put(sse('disk', DISK))
    assert wait(lambda: 'disk' in page.names()) and 'ping' not in page.names()


def test_events_go_to_all_pages(home):
    pages = [home.open_ready(), home.open()]
    for p in pages:
        p.clear()
    home.feeds[0].put(sse('streamers', [streamer(), streamer(4)]))
    home.feeds[0].put(sse('disk', {**DISK, 'min_free_gb': 9}))
    for p in pages:
        assert wait(lambda: p.names() == ['streamers', 'disk'])
        assert len(p.last('streamers')) == 2 and p.last('disk')['min_free_gb'] == 9


def test_local_is_added_by_temp_path_id(home):
    put(home, UUID, 57, 'video', '1.m4s', 100)
    home.events.count()
    page = home.open_ready()
    home.feeds[0].put(sse('streamers', [streamer(), streamer(4, 'aaaaaaaa-1d2e-4a68-9842-f46965558969')]))
    assert wait(lambda: len(page.last('streamers')) == 2)
    assert [s['local'] for s in page.last('streamers')] == [{'segments': 1, 'bytes': 100}, {'segments': 0, 'bytes': 0}]


def test_local_is_null_before_first_count(tmp_path, monkeypatch):
    home = Stand(tmp_path)
    monkeypatch.setattr(home.events, 'count', lambda: None)
    page = home.open_ready()
    assert page.last('streamers')[0]['local'] == {'segments': None, 'bytes': None}
    home.events.stop()


def test_remembered_streamers_are_not_spoiled_by_local(home):
    home.open_ready()
    assert 'local' not in home.events.streamers[0]


# ================================================================== пункт 5: объём «на ПК»

def put(home, uuid, rid, track, name, size):
    p = home.cfg.download_dir / '.temp' / uuid / str(rid) / track / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b'x' * size)
    return p


def test_count_takes_only_segments(home):
    put(home, UUID, 57, 'video', '1.m4s', 10)
    put(home, UUID, 57, 'audio', '1.m4s', 5)
    put(home, UUID, 58, 'av', '7.ts', 7)
    put(home, UUID, 57, 'video', '2.m4s.part', 100)
    put(home, UUID, 57, 'video', 'init.mp4', 100)
    put(home, UUID, 57, 'video', 'build.m3u8', 100)
    home.events.count()
    assert home.events.local(UUID) == {'segments': 3, 'bytes': 22}
    assert home.events.local('нет такой') == {'segments': 0, 'bytes': 0}


def test_count_of_previous_folder_is_not_used(home, tmp_path):
    """Подсчёта для выбранной папки ещё не было — оба поля null."""
    put(home, UUID, 57, 'video', '1.m4s', 10)
    home.events.count()
    home.cfg.download_dir = tmp_path / 'другая'
    assert home.events.local(UUID) == {'segments': None, 'bytes': None}


def test_count_without_temp_folder(home):
    home.events.count()
    assert home.events.local(UUID) == {'segments': 0, 'bytes': 0}


def test_count_without_download_dir(home):
    home.cfg.download_dir = None
    home.events.count()
    assert home.events.local(UUID) == {'segments': 0, 'bytes': 0}


def test_files_that_vanish_while_counting(home, monkeypatch):
    put(home, UUID, 57, 'video', '1.m4s', 10)
    import os
    real = os.walk

    def walk(top, *a, **kw):
        for root, dirs, files in real(top, *a, **kw):
            yield root, dirs, files + ['99.m4s']
    monkeypatch.setattr(ev.os, 'walk', walk)
    home.events.count()
    assert home.events.local(UUID)['bytes'] == 10


def test_counting_runs_in_background_one_at_a_time(tmp_path, monkeypatch):
    """Одновременно идёт один подсчёт, следующий начинается через 5 секунд после предыдущего результата."""
    home = Stand(tmp_path)
    monkeypatch.setattr(ev, 'COUNT_INTERVAL', 0.05)
    active, peak, calls = [], [], []

    def count():
        active.append(1)
        peak.append(len(active))
        calls.append(time.monotonic())
        time.sleep(0.05)
        active.pop()
    monkeypatch.setattr(home.events, 'count', count)
    home.open_ready()
    home.open()
    assert wait(lambda: len(calls) >= 3)
    home.events.stop()
    assert set(peak) == {1} and all(b - a >= 0.09 for a, b in zip(calls, calls[1:]))
    assert ev.COUNT_INTERVAL == 0.05


def test_default_count_interval():
    assert ev.COUNT_INTERVAL == 5


def test_failed_count_does_not_stop_counting(tmp_path, monkeypatch):
    home = Stand(tmp_path)
    monkeypatch.setattr(ev, 'COUNT_INTERVAL', 0.02)
    calls = []

    def count():
        calls.append(1)
        if len(calls) == 1:
            raise OSError('диск')
    monkeypatch.setattr(home.events, 'count', count)
    home.open_ready()
    assert wait(lambda: len(calls) >= 2)
    home.events.stop()


# ================================================================== пункт 4: изменения Home

def quiet(home) -> Page:
    """Страница, которой уже всё отправлено, без фоновых подсчётов."""
    page = home.open_ready()
    wait(lambda: home.events.local(UUID)['bytes'] is not None)
    home.events.tick()
    page.clear()
    return page


def test_nothing_changed_nothing_sent(home):
    page = quiet(home)
    home.events.tick()
    assert page.names() == []


def test_new_page_is_not_sent_state_twice(home):
    quiet(home)
    page = home.open()
    page.clear()
    home.events.tick()
    assert page.names() == []


def test_problem_is_sent(home):
    page = quiet(home)
    home.problems.set('token')
    home.events.tick()
    assert page.names() == ['state'] and page.last('state')['problems']
    home.problems.clear('token')
    home.events.tick()
    assert page.last('state')['problems'] == []


def test_speed_sends_only_state(home, monkeypatch):
    """Идёт скачивание — state приходит из-за speed, streamers при этом не приходит."""
    page = quiet(home)
    for speed in (1000, 2000):
        monkeypatch.setattr(home.syncer, 'speed', lambda speed=speed: speed)
        put(home, UUID, 57, 'video', f'{speed}.m4s', 10)
        home.events.count()
        home.events.tick()
    assert page.names() == ['state', 'state'] and page.last('state')['speed'] == 2000


def test_folder_change_is_sent(home, tmp_path):
    page = quiet(home)
    home.cfg.download_dir = tmp_path / 'новая'
    home.cfg.download_dir.mkdir()
    home.events.tick()
    assert page.last('state')['download_dir'] == str(home.cfg.download_dir)


def test_small_local_growth_sends_nothing(home):
    page = quiet(home)
    put(home, UUID, 57, 'video', '1.m4s', 3 * 1024 ** 2)
    home.events.count()
    home.events.tick()
    assert page.names() == []


def test_big_local_growth_sends_streamers(home, monkeypatch):
    """У хотя бы одного стримера байты изменились больше чем на 0,01 ГБ — запомненный streamers с новым local."""
    page = quiet(home)
    big = {'segments': 9, 'bytes': int(0.011 * GIB)}
    monkeypatch.setattr(home.events, 'local', lambda uuid: big)
    home.events.tick()
    assert page.names() == ['streamers'] and page.last('streamers')[0]['local'] == big
    home.events.tick()
    assert page.names() == ['streamers']


def test_first_count_sends_streamers(home, monkeypatch):
    page = quiet(home)
    for local in ({'segments': None, 'bytes': None}, {'segments': 0, 'bytes': 0}):
        page.clear()
        monkeypatch.setattr(home.events, 'local', lambda uuid: local)
        home.events.tick()
        assert page.names() == ['streamers']


def test_tick_without_data_from_recorder(home):
    home.fake.set(EVENTS, (502, ''))
    page = home.open()
    page.clear()
    home.events.tick()
    assert page.names() == []


def test_ticks_run_by_interval(tmp_path):
    """Собралось видео — state с ним приходит не позже чем через EVENTS_INTERVAL."""
    home = Stand(tmp_path, events_interval=0.03)
    page = home.open_ready()
    home.problems.set('folder')
    assert wait(lambda: page.last('state')['problems'] != [], 1)
    home.events.stop()


def test_failed_tick_does_not_stop_ticks(tmp_path, monkeypatch):
    home = Stand(tmp_path, events_interval=0.02)
    calls = []

    def tick():
        calls.append(1)
        if len(calls) == 1:
            raise OSError('диск')
    monkeypatch.setattr(home.events, 'tick', tick)
    home.open_ready()
    assert wait(lambda: len(calls) >= 3)
    home.events.stop()


# ================================================================== пункт 6: соединение страницы

def run(coro):
    async def limited():
        return await asyncio.wait_for(coro, 10)
    return asyncio.run(limited())


def parse(text):
    lines = text.strip().split('\n')
    return lines[0][7:], json.loads(lines[1][6:])


def test_page_stream_and_ping(tmp_path):
    home = Stand(tmp_path, events_ping_interval=0.05)

    async def go():
        stream = home.events.stream()
        got = []
        while 'ping' not in [n for n, _ in got]:
            got.append(parse(await anext(stream)))
        await stream.aclose()
        return got
    got = run(go())
    assert [n for n, _ in got][:3] == ['state', 'streamers', 'disk'] and got[-1] == ('ping', {})
    assert home.events.session is None                       # закрыта последняя страница
    home.events.stop()


def test_page_gets_events_from_threads(tmp_path):
    home = Stand(tmp_path)

    async def go():
        stream = home.events.stream()
        for _ in range(3):
            await anext(stream)
        home.problems.set('token')
        threading.Thread(target=home.events.tick).start()
        while True:
            name, data = parse(await anext(stream))
            if name == 'state':
                break
        await stream.aclose()
        return data
    assert run(go())['problems']
    home.events.stop()


def test_slow_page_gets_only_latest(tmp_path):
    home = Stand(tmp_path)

    async def go():
        stream = home.events.stream()
        for _ in range(3):
            await anext(stream)
        for speed in (1, 2, 3):
            home.syncer.speed = lambda speed=speed: speed
            home.events.tick()
        await asyncio.sleep(0.05)
        name, data = parse(await anext(stream))
        await stream.aclose()
        return name, data['speed']
    assert run(go()) == ('state', 3)
    home.events.stop()


def test_endpoint(tmp_path):
    from cam_recorder_home.web import create_app
    home = Stand(tmp_path)
    app = create_app(home.cfg, home.server, home.problems, home.syncer, home.events)
    paths = {getattr(r, 'path', None): r for r in app.routes}
    assert '/api/events' in paths

    async def go():
        response = await paths['/api/events'].endpoint()
        first = await anext(response.body_iterator)
        await response.body_iterator.aclose()
        return response, first
    response, first = run(go())
    assert response.media_type == 'text/event-stream' and response.headers['cache-control'] == 'no-store'
    assert parse(first)[0] == 'state'
    home.events.stop()


def test_namespace_helper():
    assert SimpleNamespace(a=1).a == 1
