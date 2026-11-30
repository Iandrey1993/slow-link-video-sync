"""Клиент сервера: HTTPS с проверкой только по root.crt (ADR-09) и токеном API_TOKEN (BR-13)."""
import socket
import ssl
import threading
from contextlib import contextmanager
from pathlib import Path

import httpx

from .config import Config


class ServerUnavailable(Exception):
    pass


class ApiUnavailable(ServerUnavailable):
    """Caddy отвечает, а recorder — 502 или 503: сервер в сети, API временно не работает. Флаг «сервер
    недоступен» не ставится."""


class NotConfigured(ServerUnavailable):
    """В home.env нет адреса сервера или токена: на сервер не идём, на странице — красная строка."""


class CertMismatch(Exception):
    pass


class ServerError(Exception):
    def __init__(self, status: int, body: dict):
        super().__init__(f'{status} {body}')
        self.status = status
        self.body = body


class NotFound(ServerError):
    pass


def _ssl_context(root_crt: Path) -> ssl.SSLContext:
    """Доверяем только своему корневому сертификату Caddy. Без root.crt — только http:// для отладки."""
    return ssl.create_default_context(cafile=str(root_crt))


class Server:
    """Два пула соединений с сервером (ADR-11): первый — только файлы сегментов, `DOWNLOAD_CONNECTIONS`;
    второй — все остальные запросы, события и кнопки страницы, `API_CONNECTIONS`. Скачивание второй пул не занимает.

    Запрос не дошёл до сервера — ставится флаг `down`: новые запросы сразу получают ServerUnavailable, кроме
    проверочного `probe`, пока сервер не ответит (функция «Сервер недоступен»)."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._api: httpx.Client | None = None
        self._files: httpx.Client | None = None
        self.down = threading.Event()
        self.on_down = lambda: None             # показать красную строку «Сервер недоступен»

    def _make(self, connections: int) -> httpx.Client:
        # Адрес сервера и токен — исключения: значения по умолчанию в коде у них нет (раздел 8 аналитики).
        for name, value in (('SERVER_URL', self.cfg.server_url), ('API_TOKEN', self.cfg.api_token)):
            if not value:
                raise NotConfigured(name)
        if self.cfg.server_url.startswith('https://') and not self.cfg.root_crt.exists():
            raise CertMismatch('нет root.crt рядом с программой')
        return httpx.Client(
            base_url=self.cfg.server_url,
            verify=_ssl_context(self.cfg.root_crt) if self.cfg.server_url.startswith('https') else True,
            headers={'Authorization': f'Bearer {self.cfg.api_token}'},
            timeout=httpx.Timeout(30, connect=10),
            limits=httpx.Limits(max_connections=connections, max_keepalive_connections=connections),
        )

    def client(self) -> httpx.Client:
        """Второй пул: запросы к API, проверки и кнопки страницы."""
        with self._lock:
            if self._api is None:
                self._api = self._make(self.cfg.api_connections)
            return self._api

    def files(self) -> httpx.Client:
        """Первый пул: файлы сегментов."""
        with self._lock:
            if self._files is None:
                self._files = self._make(self.cfg.download_connections)
            return self._files

    def reset(self):
        """Пересоздать соединения: например, после замены root.crt."""
        with self._lock:
            for c in (self._api, self._files):
                if c:
                    c.close()
            self._api = self._files = None

    def mark_down(self):
        self.down.set()
        self.on_down()

    def request(self, method: str, path: str, probe: bool = False, **kw) -> httpx.Response:
        if self.down.is_set() and not probe:
            raise ServerUnavailable('сервер недоступен')
        try:
            r = self.client().request(method, path, **kw)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as e:
            raise self._no_answer(e) from e
        if r.status_code >= 500 and not _has_code(r):
            # Ответ с кодом ошибки — от recorder, например 503 ADAPTER_UNAVAILABLE: его страница показывает как есть.
            raise ApiUnavailable(f'сервер ответил {r.status_code}')
        if r.status_code == 401:
            raise ServerError(401, {'code': 'TOKEN_INVALID'})
        return r

    def _no_answer(self, e: Exception) -> Exception:
        """Запрос не дошёл до сервера: сертификат не подходит или сервер недоступен."""
        if isinstance(e.__context__, ssl.SSLCertVerificationError) or 'CERTIFICATE_VERIFY_FAILED' in str(e):
            return CertMismatch(str(e))
        self.mark_down()
        return ServerUnavailable(str(e))

    def json(self, method: str, path: str, **kw):
        r = self.request(method, path, **kw)
        if r.status_code == 404:
            raise NotFound(404, _body(r))
        if r.status_code >= 400:
            raise ServerError(r.status_code, _body(r))
        return r.json() if r.content else None

    def head_status(self, path: str) -> int:
        """Есть ли файл на сервере: код ответа HEAD через второй пул."""
        return self.request('HEAD', path).status_code

    @contextmanager
    def events(self, timeout: float):
        """Поток событий Recorder через второй пул. timeout — сколько ждать данных, прежде чем считать поток потерянным."""
        if self.down.is_set():
            raise ServerUnavailable('сервер недоступен')
        client = self.client()
        request = client.build_request('GET', '/v1/events', timeout=httpx.Timeout(timeout, connect=min(timeout, 10)))
        try:
            response = client.send(request, stream=True)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as e:
            raise self._no_answer(e) from e
        try:
            yield response
        finally:
            response.close()

    @staticmethod
    def abort(response: httpx.Response):
        """Прервать чтение потока из другого потока программы: закрыть соединение под ним."""
        stream = response.extensions.get('network_stream')
        sock = stream.get_extra_info('socket') if stream is not None else None
        try:
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)
            else:
                response.close()
        except (OSError, RuntimeError, httpx.HTTPError):
            pass                # соединение уже закрыто

    def stream(self, path: str, headers: dict, timeout: float):
        """Файл через первый пул. timeout — сколько ждать очередной порции данных."""
        if self.down.is_set():
            raise ServerUnavailable('сервер недоступен')
        return self.files().stream('GET', path, headers=headers, timeout=httpx.Timeout(timeout, connect=min(timeout, 10)))


def _has_code(r: httpx.Response) -> bool:
    try:
        return isinstance(r.json().get('code'), str)
    except Exception:
        return False


def _body(r: httpx.Response) -> dict:
    try:
        return r.json()
    except Exception:
        return {'code': f'HTTP_{r.status_code}'}
