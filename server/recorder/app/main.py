"""Точка входа recorder: uvicorn app.main:app."""
import logging
import logging.handlers
import os
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from . import config
from .api import router
from . import sites
from .db import Db
from .downloads import Downloader
from .events import Events
from .playlists import Playlists
from .recorder import Recorder


def setup_logging(cfg: config.Config):
    """Только ошибки, файл на сутки, хранится 14 дней."""
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.TimedRotatingFileHandler(
        cfg.logs_dir / 'recorder.log', when='midnight', backupCount=14, encoding='utf-8', utc=True)
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
    root = logging.getLogger()
    root.setLevel(logging.ERROR)
    root.addHandler(handler)


def _client(connections: int) -> httpx.AsyncClient:
    return httpx.AsyncClient(follow_redirects=True, headers={'User-Agent': 'Mozilla/5.0'},
                             limits=httpx.Limits(max_connections=connections, max_keepalive_connections=connections))


def create_app(cfg: config.Config | None = None, start_recorder: bool = True) -> FastAPI:
    cfg = cfg or config.load()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging(cfg)
        sites.configure(cfg.adapters or [])
        for d in (cfg.segments_dir, cfg.cookies_dir):
            d.mkdir(parents=True, exist_ok=True)
        db = Db(cfg.db_path)
        # Плейлисты и сегменты — через разные пулы соединений, чтобы не мешали друг другу (ADR-14).
        playlists_http, files_http = (_client(cfg.playlist_connections), _client(cfg.site_connections))
        recorder = Recorder(cfg, db, Downloader(cfg, db, files_http), Playlists(cfg, playlists_http))
        app.state.cfg, app.state.db, app.state.recorder = cfg, db, recorder
        app.state.events = Events(cfg, db)
        if start_recorder:
            await recorder.start()
        try:
            yield
        finally:
            await recorder.stop_all()
            await playlists_http.aclose()
            await files_http.aclose()
            db.close()

    app = FastAPI(title='ms-cam-recorder', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(router)
    if os.environ.get('SERVE_SEGMENTS') == '1':
        # Только для локального запуска без Caddy: сегменты отдаёт сам recorder.
        from fastapi.staticfiles import StaticFiles
        cfg.segments_dir.mkdir(parents=True, exist_ok=True)
        app.mount('/v1/segments', StaticFiles(directory=cfg.segments_dir), name='segments')
    return app


app = create_app()
