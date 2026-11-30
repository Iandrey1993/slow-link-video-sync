"""Общее для юнит-тестов программы ПК: настройки, подставной сервер."""
import json
import threading
import time
from pathlib import Path

import httpx

from cam_recorder_home.config import Config
from cam_recorder_home.problems import Problems
from cam_recorder_home.server import Server
from cam_recorder_home.sync import Item, Syncer

UUID = 'eecfa14e-1d2e-4a68-9842-f46965558969'
GIB = 1024 ** 3


def make_cfg(tmp_path: Path, **kw) -> Config:
    base = dict(dir=tmp_path / 'app', server_url='http://server.test', api_token='token', web_port=8765,
                download_dir=tmp_path / 'video')
    base.update(kw)
    base['dir'].mkdir(parents=True, exist_ok=True)
    if base['download_dir']:
        base['download_dir'].mkdir(parents=True, exist_ok=True)
    return Config(**base)


class FakeServer:
    """Сервер за httpx: ответы по «МЕТОД путь». Ответ — (код, тело), исключение, функция от запроса или список по порядку."""

    def __init__(self):
        self.answers: dict[str, object] = {}
        self.calls: list[tuple] = []
        self.lock = threading.Lock()

    def set(self, what: str, answer):
        self.answers[what] = answer

    def handler(self, request: httpx.Request) -> httpx.Response:
        what = f'{request.method} {request.url.path}'
        try:
            body = json.loads(request.content) if request.content else None
        except ValueError:
            body = request.content.decode('utf-8')
        with self.lock:
            self.calls.append((what, body, request))
            answer = self.answers.get(what, (404, {'code': 'NO_ANSWER'}))
            if isinstance(answer, list):
                answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if callable(answer) and not isinstance(answer, Exception):
            answer = answer(request)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        status, data = answer
        if isinstance(data, (bytes, str)):
            return httpx.Response(status, content=data)
        return httpx.Response(status, json=data) if data is not None else httpx.Response(status)

    def sent(self, what: str) -> list:
        return [body for w, body, _ in self.calls if w == what]

    def count(self, what: str) -> int:
        return sum(w == what for w, _, _ in self.calls)

    def names(self) -> list[str]:
        return [w for w, _, _ in self.calls]


def make_server(cfg: Config, fake: FakeServer) -> Server:
    server = Server(cfg)
    server._make = lambda connections: httpx.Client(
        transport=httpx.MockTransport(fake.handler), base_url=cfg.server_url,
        headers={'Authorization': f'Bearer {cfg.api_token}'}, timeout=5)
    return server


class Home:
    """Программа ПК без потоков и сети."""

    def __init__(self, tmp_path, **kw):
        self.cfg = make_cfg(tmp_path, **kw)
        self.fake = FakeServer()
        self.server = make_server(self.cfg, self.fake)
        self.problems = Problems()
        self.syncer = Syncer(self.cfg, self.server, self.problems)

    def item(self, seq=42, *, rid=57, track='video', ext='m4s', streamer='test_twitch', folder=True) -> Item:
        path = self.cfg.download_dir / '.temp' / UUID / str(rid) / track / f'{seq}.{ext}'
        if folder:
            path.parent.mkdir(parents=True, exist_ok=True)
        return Item(rid, track, seq, ext, f'/v1/segments/{rid}/{track}/{seq}.{ext}', path, streamer)

    def start(self, item: Item) -> Item:
        """Сегмент взят загрузчиком: лежит в Обработке."""
        self.syncer.processing[item.key] = item
        return item


def wait(predicate, timeout=5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.005)
    return False
