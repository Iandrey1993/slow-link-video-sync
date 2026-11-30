"""Файлы развёртывания: Caddyfile и запуск контейнера (services/caddy/README.md)."""
import json
import re
from pathlib import Path

SERVER = Path(__file__).resolve().parents[2]
CADDY = (SERVER / 'Caddyfile').read_text(encoding='utf-8')


def test_caddy_serves_only_ts_and_m4s():
    """Начальный файл приходит в задании на сборку, с диска его Caddy больше не отдаёт."""
    pattern = re.search(r'path_regexp segmentFiles (\S+)', CADDY).group(1)
    ok = ['/v1/segments/57/video/42.m4s', '/v1/segments/57/av/1.ts']
    no = ['/v1/segments/57/video/init_1.mp4', '/v1/segments/queue', '/v1/segments/downloaded', '/v1/build/tasks',
          '/v1/events', '/v1/segment/remove']
    assert [bool(re.search(pattern, p)) for p in ok + no] == [True] * len(ok) + [False] * len(no)


def test_caddy_checks_access_before_everything():
    route = CADDY[CADDY.index('route {'):]
    assert route.index('basic_auth @noauth') < route.index('handle @segmentFiles') < route.index('handle /v1/*')
    assert 'reverse_proxy ms-cam-recorder:8080' in route


def test_recorder_does_not_wait_for_open_pages_on_stop():
    """Соединения событий не закрываются сами: остановка контейнера не должна их ждать."""
    assert command('recorder')[-2:] == ['--timeout-graceful-shutdown', '3']


def command(service: str) -> list[str]:
    """Команда запуска контейнера: список в JSON, иначе Docker выполнит её как строку оболочки."""
    text = (SERVER / service / 'Dockerfile').read_text(encoding='utf-8')
    return json.loads(re.search(r'^CMD (.*)\Z', text.strip(), re.M | re.S).group(1))


def test_containers_start_with_exec_command():
    assert command('recorder')[:2] == ['uvicorn', 'app.main:app'] and command('adapters')[:2] == ['uvicorn', 'adapter.main:app']


def test_deploy_files_have_no_stray_escapes():
    for name in ('Caddyfile', 'docker-compose.yml', 'recorder.env.example', 'recorder/Dockerfile', 'adapters/Dockerfile'):
        assert '\\n' not in (SERVER / name).read_text(encoding='utf-8'), name
