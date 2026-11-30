"""События страницы на сервере (functions/events.md)."""
import asyncio
import copy
import json

import pytest

from app import disk
from app.events import Events, Feed
from helpers_recorder import GIB, UUID, add_channel, add_segment, add_streamer, make_cfg, run, set_disk, streamer_with_record

STREAMERS = [{
    'id': 3, 'name': 'test TestB', 'temp_path_id': UUID, 'record_enabled': True, 'sync_enabled': True, 'pinned': False,
    'last_live_at': '2026-11-19T18:30:12.000Z', 'pending_bytes': 1000,
    'channels': [{'id': 12, 'streamer_id': 3, 'role': 'main', 'site': 'Twitch', 'title': 'test', 'url': 'u',
                  'live_state': 'LIVE', 'auth_status': None, 'last_live_at': '2026-11-19T18:30:12.000Z',
                  'capture': {'record_id': 57, 'status': 'RECORDING', 'bytes': 1000}}]}]
DISK = {'total': 40 * GIB, 'used': 20 * GIB, 'free': 20 * GIB, 'min_free_gb': 2}


@pytest.fixture(autouse=True)
def space(monkeypatch):
    set_disk(monkeypatch)


@pytest.fixture
def feed():
    f = Feed()
    assert [n for n, _ in f.changes(STREAMERS, DISK)] == ['streamers', 'disk']
    return f


def changed(feed, edit=None, disk_edit=None) -> list[str]:
    streamers, d = copy.deepcopy(STREAMERS), dict(DISK)
    if edit:
        edit(streamers[0])
    if disk_edit:
        disk_edit(d)
    return [name for name, _ in feed.changes(streamers, d)]


# ------------------------------------------------------------------ пункт 3: сравнение с отправленным

def test_first_comparison_sends_everything():
    got = Feed().changes(STREAMERS, DISK)
    assert got == [('streamers', STREAMERS), ('disk', DISK)]


def test_nothing_changed(feed):
    assert changed(feed) == []


@pytest.mark.parametrize('edit', [
    lambda s: s.update(name='другое'), lambda s: s.update(record_enabled=False), lambda s: s.update(sync_enabled=False),
    lambda s: s.update(pinned=True), lambda s: s['channels'][0].update(live_state='PRIVATE'),
    lambda s: s['channels'][0].update(auth_status='EXPIRED'), lambda s: s['channels'][0].update(title='x'),
    lambda s: s['channels'][0].update(capture=None), lambda s: s['channels'][0]['capture'].update(status='PAUSED'),
    lambda s: s['channels'].append({**s['channels'][0], 'id': 13, 'role': 'additional'})])
def test_visible_change_sends_full_streamers(feed, edit):
    streamers = copy.deepcopy(STREAMERS)
    edit(streamers[0])
    assert feed.changes(streamers, DISK) == [('streamers', streamers)]
    assert feed.changes(streamers, DISK) == []               # запомнили как отправленные


def test_order_and_removal_are_changes():
    f = Feed()
    two = [STREAMERS[0], {**STREAMERS[0], 'id': 4}]
    f.changes(two, DISK)
    assert [n for n, _ in f.changes(two[::-1], DISK)] == ['streamers']
    assert [n for n, _ in f.changes(two[:1], DISK)] == ['streamers']


@pytest.mark.parametrize('where', ['pending', 'capture'])
def test_bytes_are_compared_with_accuracy_of_001_gb(feed, where):
    """capture.bytes вырос на 3 МБ: на странице число прежнее, события нет. Больше чем на 0,01 ГБ — событие есть."""
    def grow(by):
        def edit(s):
            if where == 'pending':
                s['pending_bytes'] += by
            else:
                s['channels'][0]['capture']['bytes'] += by
        return edit
    assert changed(feed, grow(3 * 1024 ** 2)) == []
    assert changed(feed, grow(int(0.011 * GIB))) == ['streamers']


def test_slow_growth_is_compared_with_sent_not_with_previous(feed):
    for step in range(1, 5):
        got = changed(feed, lambda s: s.update(pending_bytes=step * 1024 ** 2))
        assert got == []
    assert changed(feed, lambda s: s.update(pending_bytes=12 * 1024 ** 2)) == ['streamers']


def test_last_live_at_of_channel_on_air_is_ignored(feed):
    """Канал в эфире, меняется только его last_live_at. События нет."""
    def edit(s):
        s['last_live_at'] = s['channels'][0]['last_live_at'] = '2026-11-19T18:30:20.000Z'
    assert changed(feed, edit) == []


@pytest.mark.parametrize('state, capture, sent', [('LIVE', None, False), ('PRIVATE', None, False), ('OFFLINE', None, True),
                                                  ('UNKNOWN', None, True), (None, None, True)])
def test_last_live_at_is_compared_only_offline(state, capture, sent):
    def version(at):
        s = copy.deepcopy(STREAMERS)
        s[0]['channels'][0].update(live_state=state, capture=capture, last_live_at=at)
        s[0]['last_live_at'] = at
        return s
    f = Feed()
    f.changes(version('a'), DISK)
    assert bool(f.changes(version('b'), DISK)) is sent


def test_streamer_with_capture_hides_its_time():
    """У стримера с capture время не сравнивается, у самого канала не в эфире — сравнивается."""
    def version(streamer_at, channel_at):
        s = copy.deepcopy(STREAMERS)
        s[0]['channels'][0].update(live_state='OFFLINE', last_live_at=channel_at)
        s[0]['last_live_at'] = streamer_at
        return s
    f = Feed()
    f.changes(version('a', 'a'), DISK)
    assert f.changes(version('b', 'a'), DISK) == []
    assert f.changes(version('b', 'b'), DISK) != []


def test_only_threshold_changed(feed):
    """Изменился только порог диска — приходит disk, streamers не приходит."""
    assert changed(feed, disk_edit=lambda d: d.update(min_free_gb=5)) == ['disk']


@pytest.mark.parametrize('field', ['total', 'used', 'free'])
def test_disk_accuracy(feed, field):
    assert changed(feed, disk_edit=lambda d: d.update({field: d[field] + 3 * 1024 ** 2})) == []
    assert changed(feed, disk_edit=lambda d: d.update({field: d[field] + int(0.011 * GIB)})) == ['disk']


def test_streamers_changed_without_disk(feed):
    assert changed(feed, edit=lambda s: s.update(pinned=True)) == ['streamers']


# ------------------------------------------------------------------ соединения

def parse(text: str) -> tuple[str, object]:
    lines = text.strip().split('\n')
    assert lines[0].startswith('event: ') and lines[1].startswith('data: ') and text.endswith('\n\n')
    return lines[0][7:], json.loads(lines[1][6:])


class Reader:
    """Открытое соединение: события по одному."""

    def __init__(self, events):
        self.stream = events.stream()

    async def next(self, timeout=2.0):
        return parse(await asyncio.wait_for(anext(self.stream), timeout))

    async def names(self, seconds) -> list[str]:
        got = []
        end = asyncio.get_running_loop().time() + seconds
        while (left := end - asyncio.get_running_loop().time()) > 0:
            try:
                got.append((await self.next(left))[0])
            except (asyncio.TimeoutError, StopAsyncIteration):
                break
        return got

    async def close(self):
        await self.stream.aclose()


def fast(tmp_path, **kw):
    return make_cfg(tmp_path, **{'events_interval': 0.02, 'events_ping_interval': 100, **kw})


def test_everything_is_sent_at_once(tmp_path, db):
    sid, cid, rid = streamer_with_record(db)

    async def go():
        r = Reader(Events(fast(tmp_path), db))
        streamers, disk_event = await r.next(), await r.next()
        await r.close()
        return streamers, disk_event
    streamers, disk_event = run(go())
    assert streamers[0] == 'streamers' and streamers[1][0]['id'] == sid and streamers[1][0]['temp_path_id'] == UUID
    assert disk_event == ('disk', {**disk.usage(None), 'min_free_gb': 2})


def test_change_comes_within_interval(tmp_path, db):
    """Стрим начался: не позже чем через EVENTS_INTERVAL приходит streamers со всеми стримерами."""
    sid, cid, _ = streamer_with_record(db)
    add_channel(db, add_streamer(db))

    async def go():
        r = Reader(Events(fast(tmp_path), db))
        await r.next(), await r.next()
        db.run("UPDATE channel SET live_state = 'LIVE' WHERE id = ?", cid)
        name, data = await r.next()
        await r.close()
        return name, data
    name, data = run(go())
    assert name == 'streamers' and len(data) == 2 and data[0]['channels'][0]['live_state'] == 'LIVE'


def test_small_growth_sends_nothing(tmp_path, db):
    _, _, rid = streamer_with_record(db)

    async def go():
        r = Reader(Events(fast(tmp_path), db))
        await r.next(), await r.next()
        add_segment(db, rid, 1, size=3 * 1024 ** 2, downloaded=0)
        quiet = await r.names(0.15)
        await r.close()
        return quiet
    assert run(go()) == []


def test_every_connection_gets_the_change(tmp_path, db):
    """«Захват» включили с телефона. Событие приходит и телефону, и Home."""
    sid, _, _ = streamer_with_record(db, record=0, status='FINISHED')

    async def go():
        events = Events(fast(tmp_path), db)
        phone, home = Reader(events), Reader(events)
        for r in (phone, home):
            await r.next(), await r.next()
        db.run('UPDATE streamer SET record_enabled = 1')
        got = [await phone.next(), await home.next()]
        await phone.close()
        await home.close()
        return got
    assert [(n, d[0]['record_enabled']) for n, d in run(go())] == [('streamers', True)] * 2


def test_data_is_collected_once_for_all(tmp_path, db, monkeypatch):
    async def go():
        events = Events(fast(tmp_path, events_interval=0.05), db)
        calls = []
        real = events.collect

        def collect():
            calls.append(1)
            return real()
        monkeypatch.setattr(events, 'collect', collect)
        readers = [Reader(events) for _ in range(3)]
        for r in readers:
            await r.next(), await r.next()
        before = len(calls)
        await asyncio.gather(*[r.names(0.28) for r in readers])
        after = len(calls)
        for r in readers:
            await r.close()
        return before, after - before
    before, ticks = run(go())
    assert before <= 4 and 3 <= ticks <= 7


def test_nothing_is_collected_without_connections(tmp_path, db, monkeypatch):
    async def go():
        events = Events(fast(tmp_path), db)
        r = Reader(events)
        await r.next()
        await r.close()
        calls = []
        monkeypatch.setattr(events, 'collect', lambda: calls.append(1))
        await asyncio.sleep(0.1)
        return calls, events.connections
    assert run(go()) == ([], 0)


def test_ping(tmp_path, db):
    """Ничего не меняется — приходит только ping."""
    async def go():
        r = Reader(Events(fast(tmp_path, events_ping_interval=0.05), db))
        await r.next(), await r.next()
        names = await r.names(0.23)
        await r.close()
        return names
    names = run(go())
    assert set(names) == {'ping'} and 3 <= len(names) <= 5


def test_ping_is_empty_object(tmp_path, db):
    async def go():
        r = Reader(Events(fast(tmp_path, events_ping_interval=0.01), db))
        await r.next(), await r.next()
        ping = await r.next()
        await r.close()
        return ping
    assert run(go()) == ('ping', {})


def test_ping_comes_even_with_steady_events(tmp_path, db):
    sid, _, _ = streamer_with_record(db)

    async def go():
        r = Reader(Events(fast(tmp_path, events_interval=0.01, events_ping_interval=0.1), db))
        await r.next(), await r.next()
        reading = asyncio.ensure_future(r.names(0.4))
        for n in range(30):
            db.run('UPDATE streamer SET pinned = ?', n % 2)
            await asyncio.sleep(0.012)
        return await reading
    got = run(go())
    assert 'streamers' in got and 'ping' in got


def test_failed_collection_is_logged_and_retried(tmp_path, db, monkeypatch, caplog):
    sid, _, _ = streamer_with_record(db)

    async def go():
        events = Events(fast(tmp_path), db)
        r = Reader(events)
        await r.next(), await r.next()
        real, calls = events.collect, []

        def collect():
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError('база занята')
            return real()
        monkeypatch.setattr(events, 'collect', collect)
        db.run('UPDATE streamer SET pinned = 1')
        got = await r.next()
        await r.close()
        return got
    assert run(go())[0] == 'streamers' and 'база занята' in caplog.text


def test_failed_first_collection_keeps_connection(tmp_path, db, monkeypatch):
    async def go():
        events = Events(fast(tmp_path), db)
        real, calls = events.collect, []

        def collect():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('сбой')
            return real()
        monkeypatch.setattr(events, 'collect', collect)
        r = Reader(events)
        got = [(await r.next())[0], (await r.next())[0]]
        await r.close()
        return got
    assert run(go()) == ['streamers', 'disk']


def test_reconnect_gets_everything_again(tmp_path, db):
    async def go():
        events = Events(fast(tmp_path), db)
        names = []
        for _ in range(2):
            r = Reader(events)
            names += [(await r.next())[0], (await r.next())[0]]
            await r.close()
        return names
    assert run(go()) == ['streamers', 'disk'] * 2


def test_slow_reader_gets_only_latest(tmp_path, db):
    """Получатель не читает: копится не очередь событий, а последнее состояние."""
    sid, _, _ = streamer_with_record(db)

    async def go():
        r = Reader(Events(fast(tmp_path, events_interval=0.01), db))
        await r.next(), await r.next()
        waiting = asyncio.ensure_future(r.next())
        await asyncio.sleep(0.02)
        db.run('UPDATE streamer SET pinned = 1')
        await waiting
        for n in range(5):
            db.run('UPDATE streamer SET record_enabled = ?', n % 2)
            await asyncio.sleep(0.03)
        got = [await r.next()]
        got += [(n, None) for n in await r.names(0.05)]
        await r.close()
        return got
    got = run(go())
    assert len(got) == 1 and got[0][1][0]['record_enabled'] is False


# ------------------------------------------------------------------ точка входа

def test_endpoint_answers_with_event_stream(cfg, db):
    """200, text/event-stream, соединение не закрывается. Прокси не должен копить ответ."""
    from types import SimpleNamespace

    from app.api import events as endpoint
    hub = Events(cfg, db)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(events=hub)))

    async def go():
        response = await endpoint(request)
        first = await anext(response.body_iterator)
        await response.body_iterator.aclose()
        return response, first
    response, first = run(go())
    assert response.status_code == 200 and response.media_type == 'text/event-stream'
    assert response.headers['cache-control'] == 'no-store' and parse(first)[0] == 'streamers'


def test_route_exists(cfg):
    from app.main import create_app
    paths = set()

    def walk(routes):
        for route in routes:
            if getattr(route, 'path', None):
                paths.add(route.path)
            walk(getattr(getattr(route, 'original_router', None), 'routes', []) or [])
    app = create_app(cfg, start_recorder=False)
    walk(app.routes)
    from app.api import router
    walk(router.routes)
    assert '/v1/events' in paths
