"""Сервис адаптера сайта: uvicorn adapter.main:app. Какой адаптер — из переменной ADAPTER.

API одно у всех адаптеров: GET /v1/info, POST /v1/channel, POST /v1/live (ADR-05).
Адаптер делается под конкретный сайт: сайты зашиты в нём, поле domains.
"""
import asyncio
import logging
import logging.handlers
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .models import ChannelNotFound


def make_adapter(name: str):
    if name == 'ytdlp':
        from .ytdlp_impl import YtDlp
        return YtDlp()
    raise ValueError(f'неизвестный адаптер {name!r}')


def setup_logging(name: str):
    """Только ошибки, файл на сутки, хранится 14 дней."""
    logs = Path(os.environ.get('LOGS_DIR', '/data/logs'))
    try:
        logs.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.TimedRotatingFileHandler(
            logs / f'ms-adapter-{name}.log', when='midnight', backupCount=14, encoding='utf-8', utc=True)
    except OSError:
        handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
    root = logging.getLogger()
    root.setLevel(logging.ERROR)
    root.addHandler(handler)


class Request(BaseModel):
    url: str
    cookies: str | None = None


@contextmanager
def cookie_file(text: str | None):
    """Куки приходят текстом в запросе и живут только на время запроса (BR-24)."""
    if not text:
        yield None
        return
    fd, path = tempfile.mkstemp(suffix='.txt')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
        yield Path(path)
    finally:
        Path(path).unlink(missing_ok=True)


def create_app(adapter) -> FastAPI:
    app = FastAPI(title=f'ms-adapter-{adapter.name}', docs_url=None, redoc_url=None, openapi_url=None)

    @app.get('/v1/info')
    def info():
        return {'name': adapter.name, 'domains': adapter.domains}

    @app.post('/v1/channel')
    async def channel(body: Request):
        def run():
            with cookie_file(body.cookies) as c:
                return adapter.probe_channel(body.url, c)
        try:
            return (await asyncio.to_thread(run)).dto()
        except ChannelNotFound:
            return JSONResponse({'code': 'CHANNEL_NOT_FOUND'}, status_code=404)

    @app.post('/v1/live')
    async def live(body: Request):
        def run():
            with cookie_file(body.cookies) as c:
                return adapter.check_live(body.url, c)
        return (await asyncio.to_thread(run)).dto()

    return app


_name = os.environ.get('ADAPTER', 'ytdlp')
setup_logging(_name)
app = create_app(make_adapter(_name))
