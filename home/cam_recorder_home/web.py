"""Веб-страница на 127.0.0.1 (BR-14): отдаёт index.html, события и передаёт действия серверу."""
import threading
from pathlib import Path

from fastapi import Body, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, StrictBool

from . import problems as P
from .config import Config
from .events import PageEvents
from .folders import change_folder
from .server import CertMismatch, NotConfigured, Server, ServerError, ServerUnavailable
from .sync import Syncer, server_ok, server_problem

STATIC = Path(__file__).parent / 'static'


def build_revision() -> str | None:
    """Версия сборки из build_revision.txt, None — программа запущена из исходников."""
    try:
        return (STATIC.parent / 'build_revision.txt').read_text(encoding='ascii').strip()
    except FileNotFoundError:
        return None


class DiskBody(BaseModel):
    min_free_gb: int


class FolderBody(BaseModel):
    confirm: StrictBool = False


def create_app(cfg: Config, server: Server, problems: P.Problems, syncer: Syncer, page_events: PageEvents | None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def call(method: str, path: str, **kw):
        try:
            data = server.json(method, path, **kw)
        except (CertMismatch, NotConfigured, ServerUnavailable, ServerError) as e:
            server_problem(problems, server, e)
            if isinstance(e, ServerError):
                return JSONResponse(e.body, status_code=e.status)
            code = ('CERT_MISMATCH' if isinstance(e, CertMismatch) else
                    'NOT_CONFIGURED' if isinstance(e, NotConfigured) else 'SERVER_UNAVAILABLE')
            return JSONResponse({'code': code}, status_code=502)
        server_ok(problems)
        return data if data is not None else Response(status_code=204)

    @app.get('/')
    def index():
        return FileResponse(STATIC / 'index.html', headers={'Cache-Control': 'no-store'})

    @app.get('/api/events')
    async def events():
        """Соединение остаётся открытым: события streamers, disk, state и ping (BR-33)."""
        return StreamingResponse(page_events.stream(), media_type='text/event-stream', headers={'Cache-Control': 'no-store'})

    @app.post('/api/streamers')
    def add_streamer(body: dict = Body(...)):
        return call('POST', '/v1/streamers', json={'url': str(body.get('url', ''))}, timeout=120)

    @app.post('/api/streamers/remove')
    def remove_streamers(body: dict = Body(...)):
        return call('POST', '/v1/streamers/remove', json={'ids': body.get('ids')})

    @app.post('/api/streamers/{sid}/channels')
    def add_channel(sid: int, body: dict = Body(...)):
        return call('POST', f'/v1/streamers/{sid}/channels', json={'url': str(body.get('url', ''))}, timeout=120)

    @app.patch('/api/streamers/capture')
    def patch_streamer_capture(body: dict = Body(...)):
        return call('PATCH', '/v1/streamers/capture',
                    json={'ids': body.get('ids'), 'record_enabled': body.get('record_enabled')})

    @app.patch('/api/streamers/{sid}')
    def patch_streamer(sid: int, body: dict = Body(...)):
        allowed = {k: v for k, v in body.items() if k in ('sync_enabled', 'pinned')}
        return call('PATCH', f'/v1/streamers/{sid}', json=allowed)

    @app.put('/api/streamers/order')
    def order_streamers(body: dict = Body(...)):
        return call('PUT', '/v1/streamers/order', json={'ids': body.get('ids')})

    @app.post('/api/channels/{cid}/main')
    def make_main(cid: int):
        return call('POST', f'/v1/channels/{cid}/main')

    @app.delete('/api/channels/{cid}')
    def delete_channel(cid: int):
        return call('DELETE', f'/v1/channels/{cid}')

    @app.put('/api/channels/{cid}/cookies')
    async def put_cookies(cid: int, request: Request):
        # Файл кук страница передаёт серверу и у себя не хранит (BR-24).
        text = (await request.body()).decode('utf-8', errors='replace')
        return call('PUT', f'/v1/channels/{cid}/cookies', content=text, headers={'Content-Type': 'text/plain'})

    @app.delete('/api/channels/{cid}/cookies')
    def delete_cookies(cid: int):
        return call('DELETE', f'/v1/channels/{cid}/cookies')

    @app.put('/api/disk')
    def put_disk(body: DiskBody):
        return call('PUT', '/v1/disk', json={'min_free_gb': body.min_free_gb})

    @app.post('/api/folder')
    def choose_folder(body: FolderBody | None = None):
        """Выбор папки для записей (BR-20): окно Windows «Выбор папки», путь сохраняется в home.env."""
        status, data = change_folder(cfg, syncer, body.confirm if body else False, pick_folder)
        return JSONResponse(data, status_code=status)

    return app


def pick_folder(initial: Path | None) -> str | None:
    result: list[str] = []

    def run():
        import tkinter
        from tkinter import filedialog
        root = tkinter.Tk()
        root.withdraw()
        root.attributes('-topmost', True)
        chosen = filedialog.askdirectory(initialdir=str(initial) if initial else None,
                                         title='Папка для записей', mustexist=False)
        root.destroy()
        if chosen:
            result.append(chosen)

    t = threading.Thread(target=run)
    t.start()
    t.join()
    return result[0] if result else None
