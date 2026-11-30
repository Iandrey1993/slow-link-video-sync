"""API для домашнего ПК и страницы для телефона. Токен или логин с паролем проверяет Caddy, recorder их не видит (BR-13)."""
import asyncio
import json
import logging
import uuid
from contextlib import nullcontext
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, StrictBool, StrictInt

from . import cookies as cookies_mod
from . import disk, sites
from .db import now
from .events import disk_dto
from .recorder import PAUSED, RECORDING, RECORDING_DISABLED
from .streamers import list_streamers, streamer_dto

log = logging.getLogger(__name__)
router = APIRouter(prefix='/v1')


def error(status: int, code: str) -> JSONResponse:
    return JSONResponse({'code': code}, status_code=status)


def _state(request: Request):
    return request.app.state.db, request.app.state.recorder


# ------------------------------------------------------------------ события страницы

@router.get('/events')
async def events(request: Request):
    """Соединение остаётся открытым: события streamers, disk и ping (BR-33)."""
    return StreamingResponse(request.app.state.events.stream(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})


# ------------------------------------------------------------------ стримеры

async def _probe(db, url: str):
    """Ссылка → адаптер и канал. Возвращает (adapter, info) или JSONResponse с ошибкой."""
    if not url.startswith(('http://', 'https://')):
        return error(400, 'URL_INVALID')
    try:
        adapter = await asyncio.to_thread(sites.choose, url)
        info = await asyncio.to_thread(sites.probe_channel, adapter, url)
    except sites.ChannelNotFound:
        return error(404, 'CHANNEL_NOT_FOUND')
    except sites.SiteNotSupported:
        return error(400, 'SITE_NOT_SUPPORTED')
    except sites.AdapterUnavailable:
        return error(503, 'ADAPTER_UNAVAILABLE')
    if db.one('SELECT id FROM channel WHERE site = ? AND site_channel_id = ?', info.site, info.site_channel_id):
        return error(409, 'CHANNEL_EXISTS')
    return adapter, info


def _insert_channel(db, sid: int, position: int, url: str, adapter: str, info) -> int:
    return db.run('INSERT INTO channel (streamer_id, position, url, adapter, site, site_channel_id, title, created_at) '
                  'VALUES (?, ?, ?, ?, ?, ?, ?, ?)', sid, position, url, adapter, info.site,
                  info.site_channel_id, info.title, now())


class NewChannel(BaseModel):
    url: str


@router.post('/streamers', status_code=201)
async def add_streamer(body: NewChannel, request: Request):
    """Новый стример: канал из ссылки становится его main (BR-29)."""
    db, recorder = _state(request)
    url = body.url.strip()
    probed = await _probe(db, url)
    if isinstance(probed, JSONResponse):
        return probed
    adapter, info = probed
    # Новый стример — в конец незакреплённых (BR-32).
    sid = db.run('INSERT INTO streamer (position, record_enabled, sync_enabled, created_at, temp_path_id, name) '
                 'VALUES ((SELECT COALESCE(MAX(position), -1) + 1 FROM streamer WHERE pinned = 0), 0, 0, ?, ?, ?)',
                 now(), str(uuid.uuid4()), f'{info.title}_{adapter}')
    cid = _insert_channel(db, sid, 0, url, adapter, info)
    recorder.ensure(sid)                  # стрим проверяется сразу после добавления (BR-04)
    recorder.check_channel_now(cid)
    return streamer_dto(db, sid)


@router.post('/streamers/{sid}/channels', status_code=201)
async def add_channel(sid: int, body: NewChannel, request: Request):
    """Канал additional в конец списка, имя стримера дополняется (BR-29)."""
    db, recorder = _state(request)
    if not db.one('SELECT id FROM streamer WHERE id = ?', sid):
        return error(404, 'STREAMER_NOT_FOUND')
    url = body.url.strip()
    probed = await _probe(db, url)
    if isinstance(probed, JSONResponse):
        return probed
    adapter, info = probed
    with db.transaction():
        st = db.one('SELECT name FROM streamer WHERE id = ?', sid)
        if st is None:                    # удалили, пока проверялась ссылка
            return error(404, 'STREAMER_NOT_FOUND')
        last = db.one('SELECT COALESCE(MAX(position), -1) AS m FROM channel WHERE streamer_id = ?', sid)['m']
        name = f'{st["name"]} {info.title}_{adapter}'
        cid = _insert_channel(db, sid, last + 1, url, adapter, info)
        db.run('UPDATE streamer SET name = ? WHERE id = ?', name, sid)
        db.run('UPDATE record SET streamer_name = ? WHERE streamer_id = ?', name, sid)
    recorder.check_channel_now(cid)
    recorder.ensure(sid)
    return streamer_dto(db, sid)


class StreamerOrder(BaseModel):
    ids: list[int]


@router.put('/streamers/order')
def order_streamers(body: StreamerOrder, request: Request):
    """Все стримеры сверху вниз; каждому — его место в списке (BR-32)."""
    db, _ = _state(request)
    have = {r['id'] for r in db.all('SELECT id FROM streamer')}
    if len(body.ids) != len(set(body.ids)) or set(body.ids) != have:
        return error(400, 'ORDER_INVALID')
    db.run_many('UPDATE streamer SET position = ? WHERE id = ?', list(enumerate(body.ids)))
    return list_streamers(db)


class StreamerCapturePatch(BaseModel):
    ids: list[StrictInt] = Field(min_length=1)
    record_enabled: StrictBool


@router.patch('/streamers/capture')
async def patch_streamer_capture(body: StreamerCapturePatch, request: Request):
    """Захват сразу у группы стримеров."""
    _, recorder = _state(request)
    updated = await recorder.set_capture(body.ids, body.record_enabled)
    if updated is None:
        return error(404, 'STREAMER_NOT_FOUND')
    return {'updated': updated}


class StreamerPatch(BaseModel):
    sync_enabled: StrictBool | None = None
    pinned: StrictBool | None = None


@router.patch('/streamers/{sid}')
def patch_streamer(sid: int, body: StreamerPatch, request: Request):
    """Синхронизация и закрепление. Захват меняет PATCH /v1/streamers/capture."""
    db, _ = _state(request)
    if not db.one('SELECT id FROM streamer WHERE id = ?', sid):
        return error(404, 'STREAMER_NOT_FOUND')
    if body.sync_enabled is not None:
        db.run('UPDATE streamer SET sync_enabled = ? WHERE id = ?', int(body.sync_enabled), sid)
    if body.pinned is not None:
        pinned = int(body.pinned)
        edge = 'COALESCE(MAX(position), -1) + 1' if pinned else 'COALESCE(MIN(position), 1) - 1'
        db.run(f'UPDATE streamer SET pinned = ?, position = (SELECT {edge} FROM streamer WHERE pinned = ?) '
               'WHERE id = ? AND pinned != ?', pinned, pinned, sid, pinned)
    found = list_streamers(db, sid)
    return found[0] if found else error(404, 'STREAMER_NOT_FOUND')


class StreamersRemove(BaseModel):
    ids: list[StrictInt] = Field(min_length=1)


@router.post('/streamers/remove', status_code=204)
async def remove_streamers(body: StreamersRemove, request: Request):
    """BR-23: все выбранные стримеры или ни один. Сохранённые записи докачиваются и собираются."""
    db, recorder = _state(request)
    ids = list(dict.fromkeys(body.ids))
    marks = ','.join('?' * len(ids))

    def all_exist() -> bool:
        return len(db.all(f'SELECT id FROM streamer WHERE id IN ({marks})', *ids)) == len(ids)

    if not all_exist():
        return error(404, 'STREAMER_NOT_FOUND')
    try:
        async with recorder.stopped(ids):
            with db.transaction():
                if not all_exist():       # удалили другим запросом, пока останавливался захват
                    raise LookupError
                active = [r['id'] for r in db.all(
                    f'SELECT id FROM record WHERE streamer_id IN ({marks}) AND status IN (?, ?)', *ids, RECORDING, PAUSED)]
                for rid in active:
                    recorder.finish_row(rid, RECORDING_DISABLED)
                channels = [c['id'] for c in db.all(f'SELECT id FROM channel WHERE streamer_id IN ({marks})', *ids)]
                db.run(f'DELETE FROM channel WHERE streamer_id IN ({marks})', *ids)
                db.run(f'DELETE FROM streamer WHERE id IN ({marks})', *ids)
    except LookupError:
        _restart(db, recorder, ids)
        return error(404, 'STREAMER_NOT_FOUND')
    except Exception:
        log.exception('стримеры %s не удалены', ids)
        _restart(db, recorder, ids)
        return Response(status_code=500)
    for rid in active:
        recorder.downloads.settle(rid)
    for cid in channels:
        try:
            recorder.cookie_path(cid).unlink(missing_ok=True)
        except OSError as e:
            log.error('куки канала %s не удалены: %s', cid, e)
    return Response(status_code=204)


def _restart(db, recorder, ids: list[int]):
    """Удаление не прошло: проверки оставшихся стримеров идут дальше."""
    for sid in ids:
        if db.one('SELECT id FROM streamer WHERE id = ?', sid):
            recorder.ensure(sid)


# ------------------------------------------------------------------ каналы

def _channel(db, cid: int) -> dict | None:
    return db.one('SELECT * FROM channel WHERE id = ?', cid)


@router.post('/channels/{cid}/main')
async def make_main(cid: int, request: Request):
    """Канал и прежний main меняются местами, захват выбирается заново (BR-29, BR-30)."""
    db, recorder = _state(request)
    ch = _channel(db, cid)
    if not ch:
        return error(404, 'CHANNEL_NOT_FOUND')
    sid = ch['streamer_id']
    if ch['position'] != 0:
        with db.transaction():
            db.run('UPDATE channel SET position = ? WHERE streamer_id = ? AND position = 0', ch['position'], sid)
            db.run('UPDATE channel SET position = 0 WHERE id = ?', cid)
        if recorder.capture_channel_id(sid) not in (None, cid):
            recorder.check_main_now(sid)
        else:
            recorder.ensure(sid)
    return streamer_dto(db, sid)


@router.put('/channels/{cid}/cookies')
def put_cookies(cid: int, request: Request, text: str = Body(..., media_type='text/plain')):
    db, recorder = _state(request)
    if not _channel(db, cid):
        return error(404, 'CHANNEL_NOT_FOUND')
    try:
        cookies_mod.latest_expiry(text)
    except cookies_mod.CookiesFormatError:
        return error(400, 'COOKIES_INVALID')
    path = recorder.cookie_path(cid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    status = 'EXPIRED' if cookies_mod.is_expired(path) else 'AUTHORIZED'
    if status == 'EXPIRED':
        path.unlink(missing_ok=True)
    db.run('UPDATE channel SET auth_status = ? WHERE id = ?', status, cid)
    return {'auth_status': status}


@router.delete('/channels/{cid}/cookies', status_code=204)
def delete_cookies(cid: int, request: Request):
    db, recorder = _state(request)
    if not _channel(db, cid):
        return error(404, 'CHANNEL_NOT_FOUND')
    recorder.cookie_path(cid).unlink(missing_ok=True)
    db.run('UPDATE channel SET auth_status = NULL WHERE id = ?', cid)
    return Response(status_code=204)


def _refuse_delete(ch: dict | None) -> JSONResponse | None:
    if not ch:
        return error(404, 'CHANNEL_NOT_FOUND')
    if ch['position'] == 0:
        return error(409, 'CHANNEL_IS_MAIN')
    return None


@router.delete('/channels/{cid}', status_code=204)
async def delete_channel(cid: int, request: Request):
    """BR-23: канал additional. Его записи докачиваются и собираются. Захват шёл на нём — ищется заново.
    main удаляется только вместе со стримером."""
    db, recorder = _state(request)
    ch = _channel(db, cid)
    refused = _refuse_delete(ch)
    if refused:
        return refused
    sid = ch['streamer_id']
    capturing = recorder.capture_channel_id(sid) == cid
    try:
        # Пока канал удаляется, новые проверки не запускаются: захват не начнётся на нём снова.
        async with recorder.stopped([sid]) if capturing else nullcontext():
            with db.transaction():
                refused = _refuse_delete(_channel(db, cid))      # за время остановки захвата всё могло поменяться
                if refused:
                    return refused
                active = [r['id'] for r in db.all('SELECT id FROM record WHERE channel_id = ? AND status IN (?, ?)',
                                                  cid, RECORDING, PAUSED)]
                for rid in active:
                    recorder.finish_row(rid, RECORDING_DISABLED)
                recorder.cookie_path(cid).unlink(missing_ok=True)
                db.run('DELETE FROM channel WHERE id = ?', cid)
        for rid in active:
            recorder.downloads.settle(rid)
    finally:
        if capturing:
            recorder.ensure(sid)
    return Response(status_code=204)


# ------------------------------------------------------------------ сегменты для домашнего ПК (ADR-11)

class SegmentKey(BaseModel):
    record_id: StrictInt
    track: Literal['av', 'video', 'audio']
    seq: StrictInt


class QueueRequest(BaseModel):
    exclude: list[SegmentKey] = []
    limit: StrictInt = Field(ge=1, le=1000)


class SegmentKeys(BaseModel):
    segments: list[SegmentKey] = Field(min_length=1)


@router.post('/segments/queue')
def segments_queue(body: QueueRequest, request: Request):
    """Не скачанные сегменты по кругу записей, без переданных ключей: первый номер каждой записи, потом второй и дальше;
    дорожки одного номера рядом. Записи удалённых каналов отдаются и при выключенной синхронизации (BR-18, BR-23)."""
    db, _ = _state(request)
    exclude = {(k.record_id, k.track, k.seq) for k in body.exclude}
    rows = db.all(
        'SELECT s.record_id, s.track, s.seq, s.ext, s.duration, s.height, s.after_pause, s.created_at '
        'FROM segment s JOIN record r ON r.id = s.record_id LEFT JOIN streamer st ON st.id = r.streamer_id '
        'WHERE s.downloaded = 0 AND (st.sync_enabled = 1 OR r.channel_id IS NULL) '
        'ORDER BY s.record_id, s.seq, s.track')
    per_record: dict[int, list[list[dict]]] = {}
    for r in rows:
        if (r['record_id'], r['track'], r['seq']) in exclude:
            continue
        groups = per_record.setdefault(r['record_id'], [])
        if groups and groups[-1][0]['seq'] == r['seq']:
            groups[-1].append(r)
        else:
            groups.append([r])
    segments: list[dict] = []
    turn = 0
    while len(segments) < body.limit and any(turn < len(g) for g in per_record.values()):
        for groups in per_record.values():
            if turn < len(groups):
                segments.extend(groups[turn])
        turn += 1
    segments = segments[:body.limit]
    records = []
    for rid in dict.fromkeys(s['record_id'] for s in segments):
        r = db.one('SELECT * FROM record WHERE id = ?', rid)
        if r is None:                     # запись закрыли между запросами
            segments = [s for s in segments if s['record_id'] != rid]
            continue
        records.append({'id': rid, 'streamer_id': r['streamer_id'], 'streamer_temp_path_id': r['streamer_temp_path_id'],
                        'streamer': r['streamer_name'], 'site': r['site'], 'tracks': r['tracks'].split(','),
                        'started_at': r['started_at']})
    return {
        'records': records,
        'segments': [{'record_id': s['record_id'], 'track': s['track'], 'seq': s['seq'], 'ext': s['ext'],
                      'duration': s['duration'], 'height': s['height'], 'after_pause': bool(s['after_pause']),
                      'created_at': s['created_at']} for s in segments],
    }


@router.post('/segments/downloaded')
def mark_downloaded(body: SegmentKeys, request: Request):
    """Домашний ПК сохранил сегменты (BR-12). Файлы удалит очистка, задание создаст проход по записям."""
    db, _ = _state(request)
    n = db.run_many('UPDATE segment SET downloaded = 1 WHERE record_id = ? AND track = ? AND seq = ? '
                    'AND downloaded = 0', [(k.record_id, k.track, k.seq) for k in body.segments])
    return {'updated': n}


@router.post('/segment/remove')
def remove_segment(body: SegmentKey, request: Request):
    """Файла сегмента на сервере нет: строка не скачанного сегмента удаляется (BR-16)."""
    db, _ = _state(request)
    n = db.run('DELETE FROM segment WHERE record_id = ? AND track = ? AND seq = ? AND downloaded = 0',
               body.record_id, body.track, body.seq)
    return JSONResponse(n > 0)


# ------------------------------------------------------------------ задания на сборку (ADR-13)

@router.get('/build/tasks')
def build_tasks(request: Request, after: Annotated[int, Query(ge=0)], limit: Annotated[int, Query(ge=1, le=100)]):
    """Задания с номером больше after. Задания до after Home уже сохранил: их строки удаляются."""
    db, _ = _state(request)
    with db.transaction():
        issued = db.one("SELECT seq FROM sqlite_sequence WHERE name = 'build_task'")
        if after > (issued['seq'] if issued else 0):
            return error(409, 'TASKS_RESET')
        db.run('DELETE FROM build_task WHERE id <= ?', after)
        rows = db.all('SELECT * FROM build_task WHERE id > ? ORDER BY id LIMIT ?', after, limit)
    return {'tasks': [{**r, 'init': json.loads(r['init']), 'segments': json.loads(r['segments'])} for r in rows]}


# ------------------------------------------------------------------ диск

@router.get('/disk')
def get_disk(request: Request):
    db, _ = _state(request)
    return disk_dto(request.app.state.cfg, db)


class DiskPatch(BaseModel):
    min_free_gb: int


@router.put('/disk')
def put_disk(body: DiskPatch, request: Request):
    """BR-27: порог от 1 ГБ до размера диска в целых ГБ."""
    db, _ = _state(request)
    cfg = request.app.state.cfg
    total_gb = disk.usage(cfg.segments_dir)['total'] // disk.GIB
    if not 1 <= body.min_free_gb <= total_gb:
        return error(400, 'MIN_FREE_OUT_OF_RANGE')
    db.run('UPDATE setting SET disk_min_free_gb = ? WHERE id = 1', body.min_free_gb)
    return disk_dto(cfg, db)
