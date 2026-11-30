"""API страницы ПК, смена папки, конфиг, версия сборки (README программы ПК) и страница index.html."""
import re
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from cam_recorder_home import config, web
from cam_recorder_home.folders import change_folder
from cam_recorder_home.web import create_app
from helpers_home import UUID, Home

ROOT = Path(__file__).resolve().parents[2]
PAGE = (ROOT / 'home' / 'cam_recorder_home' / 'static' / 'index.html').read_text(encoding='utf-8')


@pytest.fixture
def client(home, monkeypatch):
    with TestClient(create_app(home.cfg, home.server, home.problems, home.syncer, None)) as c:
        yield c


# ================================================================== передача действий серверу

@pytest.mark.parametrize('method, path, body, target, sent', [
    ('POST', '/api/streamers', {'url': 'https://x'}, 'POST /v1/streamers', {'url': 'https://x'}),
    ('POST', '/api/streamers/3/channels', {'url': 'https://x'}, 'POST /v1/streamers/3/channels', {'url': 'https://x'}),
    ('PATCH', '/api/streamers/3', {'sync_enabled': False, 'pinned': True, 'record_enabled': True},
     'PATCH /v1/streamers/3', {'sync_enabled': False, 'pinned': True}),
    ('PATCH', '/api/streamers/capture', {'ids': [1, 2], 'record_enabled': False}, 'PATCH /v1/streamers/capture',
     {'ids': [1, 2], 'record_enabled': False}),
    ('POST', '/api/streamers/remove', {'ids': [3, 7]}, 'POST /v1/streamers/remove', {'ids': [3, 7]}),
    ('PUT', '/api/streamers/order', {'ids': [3, 1]}, 'PUT /v1/streamers/order', {'ids': [3, 1]}),
    ('POST', '/api/channels/5/main', None, 'POST /v1/channels/5/main', None),
    ('DELETE', '/api/channels/5', None, 'DELETE /v1/channels/5', None),
    ('DELETE', '/api/channels/5/cookies', None, 'DELETE /v1/channels/5/cookies', None),
    ('PUT', '/api/disk', {'min_free_gb': 4}, 'PUT /v1/disk', {'min_free_gb': 4})])
def test_forwarding(client, home, method, path, body, target, sent):
    home.fake.set(target, (200, {'ok': 1}))
    r = client.request(method, path, json=body)
    assert (r.status_code, r.json()) == (200, {'ok': 1}) and home.fake.names() == [target]
    assert home.fake.sent(target) == [sent]


def test_null_switches_are_kept(client, home):
    """null оставляет значение прежним: Home его не подменяет на false."""
    home.fake.set('PATCH /v1/streamers/3', (200, {}))
    client.patch('/api/streamers/3', json={'pinned': True, 'sync_enabled': None})
    assert home.fake.sent('PATCH /v1/streamers/3') == [{'pinned': True, 'sync_enabled': None}]


def test_cookies_are_forwarded_as_text(client, home):
    what, text = 'PUT /v1/channels/5/cookies', '.x	TRUE	/	TRUE	0	имя	значение'
    home.fake.set(what, (200, {'auth_status': 'AUTHORIZED'}))
    r = client.put('/api/channels/5/cookies', content=text.encode())
    assert r.json() == {'auth_status': 'AUTHORIZED'} and home.fake.sent(what) == [text]
    assert home.fake.calls[0][2].headers['content-type'] == 'text/plain'


def test_empty_answer_becomes_204(client, home):
    home.fake.set('POST /v1/streamers/remove', (204, None))
    r = client.post('/api/streamers/remove', json={'ids': [1]})
    assert r.status_code == 204 and r.content == b''


@pytest.mark.parametrize('status, code', [(404, 'STREAMER_NOT_FOUND'), (409, 'CHANNEL_EXISTS'), (400, 'ORDER_INVALID'),
                                          (503, 'ADAPTER_UNAVAILABLE')])
def test_server_errors_are_passed_as_is(client, home, status, code):
    home.fake.set('POST /v1/streamers/remove', (status, {'code': code}))
    r = client.post('/api/streamers/remove', json={'ids': [1]})
    assert (r.status_code, r.json()) == (status, {'code': code}) and home.problems.list() == []


def test_server_unavailable(client, home):
    home.fake.set('POST /v1/streamers/remove', httpx.ConnectError('нет связи'))
    for _ in range(2):
        r = client.post('/api/streamers/remove', json={'ids': [1]})
        assert (r.status_code, r.json()) == (502, {'code': 'SERVER_UNAVAILABLE'})
    assert home.fake.count('POST /v1/streamers/remove') == 1 and home.server.down.is_set()
    assert home.problems.list() == ['Сервер недоступен']


@pytest.mark.parametrize('status', [500, 502, 503])
def test_recorder_restart_is_not_server_down(client, home, status):
    """Caddy отвечает, а recorder нет: флага «сервер недоступен» и красной строки нет."""
    home.fake.set('POST /v1/streamers/remove', (status, ''))
    r = client.post('/api/streamers/remove', json={'ids': [1]})
    assert (r.status_code, r.json()) == (502, {'code': 'SERVER_UNAVAILABLE'})
    assert not home.server.down.is_set() and home.problems.list() == []


def test_cert_mismatch(client, home, monkeypatch):
    from cam_recorder_home.server import CertMismatch
    monkeypatch.setattr(home.server, 'client', lambda: (_ for _ in ()).throw(CertMismatch('x')))
    r = client.post('/api/channels/1/main')
    assert (r.status_code, r.json()) == (502, {'code': 'CERT_MISMATCH'})
    assert home.problems.list() == ['Сертификат сервера не подходит, скопируйте новый root.crt']


def test_wrong_token(client, home):
    home.fake.set('POST /v1/channels/1/main', (401, {}))
    client.post('/api/channels/1/main')
    assert home.problems.list() == ['Сервер не принял токен: проверьте API_TOKEN в home.env']


def test_not_configured(client, home, monkeypatch):
    from cam_recorder_home.server import NotConfigured
    monkeypatch.setattr(home.server, 'client', lambda: (_ for _ in ()).throw(NotConfigured('API_TOKEN')))
    assert client.post('/api/channels/1/main').json() == {'code': 'NOT_CONFIGURED'}
    assert home.problems.list() == ['В home.env не задана настройка: API_TOKEN']


def test_index_is_not_cached(client):
    r = client.get('/')
    assert r.status_code == 200 and r.headers['cache-control'] == 'no-store' and 'Cam Recorder' in r.text


@pytest.mark.parametrize('method, path', [('GET', '/api/streamers'), ('GET', '/api/disk'), ('GET', '/api/state'),
                                          ('DELETE', '/api/streamers/3')])
def test_removed_endpoints(client, home, method, path):
    assert client.request(method, path).status_code in (404, 405) and home.fake.calls == []


@pytest.mark.parametrize('revision', ['e5cd591c', 'e5cd591c-dirty'])
def test_build_revision_of_packaged_program(tmp_path, monkeypatch, revision):
    (tmp_path / 'build_revision.txt').write_text(revision + '\n', encoding='ascii')
    monkeypatch.setattr(web, 'STATIC', tmp_path / 'static')
    assert web.build_revision() == revision


def test_build_revision_of_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(web, 'STATIC', tmp_path / 'static')
    assert web.build_revision() is None


# ================================================================== смена папки

class Picker:
    def __init__(self, result, during=None):
        self.result, self.during, self.opened = result, during, []

    def __call__(self, initial):
        self.opened.append(initial)
        if self.during:
            self.during()
        return str(self.result) if self.result else None


def change(home, pick, confirm=False):
    return change_folder(home.cfg, home.syncer, confirm, pick)


def record_folder(home, rid=57, uuid=UUID):
    p = home.cfg.download_dir / '.temp' / uuid / str(rid)
    p.mkdir(parents=True)
    return p


def test_first_choice(tmp_path):
    home = Home(tmp_path, download_dir=None)
    pick = Picker(tmp_path / 'выбрана')
    assert change(home, pick) == (200, {'download_dir': str(tmp_path / 'выбрана')})
    assert home.cfg.download_dir == tmp_path / 'выбрана' and pick.opened == [None]
    assert f'DOWNLOAD_DIR={tmp_path / "выбрана"}' in home.cfg.env_path.read_text(encoding='utf-8')


def test_change_of_free_folder(home, tmp_path):
    (home.cfg.download_dir / '.temp' / UUID).mkdir(parents=True)      # папка стримера без записей
    (home.cfg.download_dir / 'test_twitch').mkdir()
    old = home.cfg.download_dir
    pick = Picker(tmp_path / 'новая')
    assert change(home, pick)[0] == 200 and home.cfg.download_dir == tmp_path / 'новая' and pick.opened == [old]


def test_cancelled_choice(home):
    old = home.cfg.download_dir
    assert change(home, Picker(None)) == (200, {'download_dir': str(old)}) and home.cfg.download_dir == old
    assert not home.cfg.env_path.exists()


@pytest.mark.parametrize('confirm', [False, True])
def test_busy_folder(home, confirm):
    """Есть хотя бы одна папка записи — 409 FOLDER_BUSY, окно не открывается, переключатели не важны."""
    record_folder(home)
    pick = Picker('x')
    assert change(home, pick, confirm) == (409, {'code': 'FOLDER_BUSY'}) and pick.opened == []


def test_unavailable_folder_needs_confirmation(home, tmp_path):
    home.cfg.download_dir.rmdir()
    old = home.cfg.download_dir
    pick = Picker(tmp_path / 'новая')
    assert change(home, pick) == (409, {'code': 'FOLDER_UNAVAILABLE'}) and pick.opened == []
    assert home.cfg.download_dir == old
    assert change(home, pick, True)[0] == 200 and home.cfg.download_dir == tmp_path / 'новая'


def test_record_started_while_window_was_open(home, tmp_path):
    """Проверки повторяются после выбора: пока окно было открыто, могла начаться новая запись."""
    old = home.cfg.download_dir
    pick = Picker(tmp_path / 'новая', during=lambda: record_folder(home))
    assert change(home, pick) == (409, {'code': 'FOLDER_BUSY'}) and home.cfg.download_dir == old


def test_folder_vanished_while_window_was_open(home, tmp_path):
    old = home.cfg.download_dir
    pick = Picker(tmp_path / 'новая', during=lambda: home.cfg.download_dir.rmdir())
    assert change(home, pick) == (409, {'code': 'FOLDER_UNAVAILABLE'}) and home.cfg.download_dir == old


def test_folder_returned_busy_while_window_was_open(home, tmp_path):
    """Папка недоступна и смена подтверждена, но за время выбора диск подключили, а в нём несобранное."""
    home.cfg.download_dir.rmdir()
    pick = Picker(tmp_path / 'новая', during=lambda: record_folder(home))
    assert change(home, pick, True) == (409, {'code': 'FOLDER_BUSY'})


def test_change_waits_for_running_refill_and_holds_new_ones(home, tmp_path, monkeypatch):
    """Дождаться конца идущего пополнения и до сохранения не начинать новое."""
    home.syncer.refill_lock.acquire()                        # идёт пополнение
    done = []
    t = threading.Thread(target=lambda: done.append(change(home, Picker(tmp_path / 'новая'))))
    t.start()
    time.sleep(0.05)
    assert done == [] and home.cfg.download_dir != tmp_path / 'новая'
    saved = []
    real = home.cfg.set_download_dir
    monkeypatch.setattr(home.cfg, 'set_download_dir', lambda p: (saved.append(home.syncer.refill_lock.locked()),
                                                                 home.syncer.refill(), real(p)))
    home.syncer.refill_lock.release()
    t.join(5)
    assert done[0][0] == 200 and saved == [True] and home.fake.calls == []


def test_refill_goes_on_after_refused_change(home):
    record_folder(home)
    change(home, Picker('x'))
    assert not home.syncer.refill_lock.locked()


def test_folder_endpoint(client, home, tmp_path, monkeypatch):
    monkeypatch.setattr(web, 'pick_folder', Picker(tmp_path / 'новая'))
    r = client.post('/api/folder')
    assert (r.status_code, r.json()) == (200, {'download_dir': str(tmp_path / 'новая')})
    home.cfg.download_dir.mkdir(parents=True, exist_ok=True)
    record_folder(home)
    r = client.post('/api/folder', json={'confirm': True})
    assert (r.status_code, r.json()) == (409, {'code': 'FOLDER_BUSY'})
    assert client.post('/api/folder', json={'confirm': 'да'}).status_code == 422


def test_folder_endpoint_confirm(client, home, tmp_path, monkeypatch):
    monkeypatch.setattr(web, 'pick_folder', Picker(tmp_path / 'новая'))
    home.cfg.download_dir.rmdir()
    assert client.post('/api/folder', json={}).json() == {'code': 'FOLDER_UNAVAILABLE'}
    assert client.post('/api/folder', json={'confirm': False}).json() == {'code': 'FOLDER_UNAVAILABLE'}
    assert client.post('/api/folder', json={'confirm': True}).status_code == 200


# ================================================================== конфиг home.env

DEFAULTS = {'WEB_PORT': ('web_port', 8765), 'DOWNLOAD_CONNECTIONS': ('download_connections', 20),
            'API_CONNECTIONS': ('api_connections', 10), 'QUEUE_REFILL_INTERVAL': ('queue_refill_interval', 5),
            'QUEUE_MIN': ('queue_min', 50), 'QUEUE_BATCH': ('queue_batch', 300), 'ACK_BATCH': ('ack_batch', 100),
            'ACK_INTERVAL': ('ack_interval', 60), 'BUILD_INTERVAL': ('build_interval', 60),
            'BUILD_TASKS_LIMIT': ('build_tasks_limit', 10), 'BUILD_ATTEMPTS': ('build_attempts', 3),
            'SERVER_PROBE_INTERVAL': ('server_probe_interval', 5), 'EVENTS_INTERVAL': ('events_interval', 1),
            'EVENTS_PING_INTERVAL': ('events_ping_interval', 15), 'EVENTS_TIMEOUT': ('events_timeout', 30),
            'SEGMENT_ATTEMPTS': ('segment_attempts', 3), 'SEGMENT_TIMEOUT': ('segment_timeout', 10)}


def test_config_defaults(tmp_path):
    cfg = config.load(tmp_path)
    assert {k: getattr(cfg, f) for k, (f, _) in DEFAULTS.items()} == {k: v for k, (_, v) in DEFAULTS.items()}
    assert (cfg.server_url, cfg.api_token, cfg.download_dir) == ('', '', None) and cfg.home_db == tmp_path / 'home.db'


def test_config_object_has_the_same_defaults(tmp_path):
    loaded = config.load(tmp_path)
    made = config.Config(dir=tmp_path, server_url='', api_token='', web_port=8765, download_dir=None)
    assert all(getattr(made, f) == getattr(loaded, f) for f, _ in DEFAULTS.values())


def test_config_overrides(tmp_path):
    (tmp_path / 'home.env').write_text('SERVER_URL=https://1.2.3.4/\nAPI_TOKEN=t\nBUILD_TASKS_LIMIT=25\nBUILD_ATTEMPTS=5\n'
                                       'EVENTS_INTERVAL=2s\nEVENTS_PING_INTERVAL=20s\nEVENTS_TIMEOUT=1m\nDOWNLOAD_DIR=D:\\Видео\n',
                                       encoding='utf-8')
    cfg = config.load(tmp_path)
    assert (cfg.server_url, cfg.api_token, cfg.build_tasks_limit, cfg.build_attempts) == ('https://1.2.3.4', 't', 25, 5)
    assert (cfg.events_interval, cfg.events_ping_interval, cfg.events_timeout) == (2, 20, 60)
    assert cfg.download_dir == Path('D:\\Видео')


@pytest.mark.parametrize('value, expected', [('0', 1), ('500', 100), ('100', 100), ('1', 1)])
def test_build_tasks_limit_is_from_1_to_100(tmp_path, value, expected):
    (tmp_path / 'home.env').write_text(f'BUILD_TASKS_LIMIT={value}\n', encoding='utf-8')
    assert config.load(tmp_path).build_tasks_limit == expected


def test_example_file_lists_every_setting():
    text = (ROOT / 'home' / 'home.env.example').read_text(encoding='utf-8')
    names = {line.split('=', 1)[0] for line in text.splitlines() if line and not line.startswith('#') and '=' in line}
    assert names == set(DEFAULTS) | {'SERVER_URL', 'API_TOKEN', 'DOWNLOAD_DIR'}


def test_set_download_dir_keeps_other_lines(tmp_path):
    (tmp_path / 'home.env').write_text('# комментарий\nSERVER_URL=x\nDOWNLOAD_DIR=\n', encoding='utf-8')
    config.load(tmp_path).set_download_dir(Path('D:/new'))
    assert (tmp_path / 'home.env').read_text(encoding='utf-8') == f'# комментарий\nSERVER_URL=x\nDOWNLOAD_DIR={Path("D:/new")}\n'


# ================================================================== страница: что из аналитики видно по тексту

def test_phone_page_is_the_same_file():
    assert (ROOT / 'server' / 'web' / 'index.html').read_text(encoding='utf-8') == PAGE


def test_page_has_no_polling():
    """Обычного опроса нет: данные приходят событиями (BR-33)."""
    assert 'setInterval(refresh' not in PAGE and "api('GET'" not in PAGE
    assert 'new EventSource(' in PAGE and "url('/events')" in PAGE


@pytest.mark.parametrize('name', ['streamers', 'disk', 'state', 'ping'])
def test_page_listens_to_events(name):
    assert re.search(rf"on\('{name}'|addEventListener\('{name}'", PAGE)


def test_page_reconnects():
    """Браузер перестал пробовать — через 5 секунд; 30 секунд тишины — новое соединение."""
    assert re.search(r'RECONNECT\w*\s*=\s*5000', PAGE) and re.search(r'SILENCE\w*\s*=\s*30000', PAGE)
    assert 'Программа на ПК не отвечает' in PAGE and 'Сервер недоступен' in PAGE


def test_page_removes_streamers_together():
    assert "api('POST', url('/streamers/remove')" in PAGE and 'Снять выбор' in PAGE and 'Удалить: ' in PAGE
    assert 'delete-streamer' not in PAGE and "confirm(`Удалить стримера" not in PAGE


def test_page_shows_total_speed():
    assert 'Скорость ' in PAGE and 'local.speed' not in PAGE


def test_page_folder_messages():
    assert 'Папку нельзя сменить: не собраны записи. Выключите захват и дождитесь сборки' in PAGE
    assert 'Прежняя папка недоступна. Несобранное в ней останется там. Сменить?' in PAGE


def test_page_confirms_channel_deletion():
    assert ('Home докачает оставшиеся сегменты и соберёт видео, даже если синхронизация выключена. '
            'Потом Recorder удалит записи') in PAGE
