"""Общее для юнит-тестов recorder: настройки, строки базы, часы, файлы, запросы к API без фоновых задач."""
import asyncio
import json
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from struct import pack

from fastapi.testclient import TestClient

from app import disk, sites
from app.config import Config
from app.db import Db

UUID = 'eecfa14e-1d2e-4a68-9842-f46965558969'
NOW = datetime(2026, 11, 25, 12, 0, 0, tzinfo=timezone.utc)
GIB = 1024 ** 3


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def ago(**kw) -> str:
    """Время в UTC за столько-то до NOW."""
    return iso(NOW - timedelta(**kw))


class Clock:
    """Монотонные часы, которые двигает тест."""

    def __init__(self, at: float = 1000.0):
        self.at = at

    def __call__(self) -> float:
        return self.at

    def advance(self, seconds: float):
        self.at += seconds


def make_cfg(tmp_path, **kw) -> Config:
    return Config(data_dir=tmp_path, **kw)


def run(coro):
    async def limited():
        return await asyncio.wait_for(coro, 20)
    return asyncio.run(limited())


async def settle(times: int = 20):
    """Дать поработать задачам, которые ничего не ждут."""
    for _ in range(times):
        await asyncio.sleep(0)


def set_disk(monkeypatch, free_gb: float = 20, total_gb: float = 40):
    monkeypatch.setattr(disk, 'usage', lambda path: {
        'total': int(total_gb * GIB), 'used': int((total_gb - free_gb) * GIB), 'free': int(free_gb * GIB)})


# ------------------------------------------------------------------ строки базы

def add_streamer(db: Db, *, record=0, sync=1, pinned=0, position=0, name='test_twitch', uuid=UUID) -> int:
    return db.run('INSERT INTO streamer (position, pinned, record_enabled, sync_enabled, created_at, temp_path_id, name) '
                  'VALUES (?, ?, ?, ?, ?, ?, ?)', position, pinned, record, sync, ago(days=2), uuid, name)


_channel_number = 0


def add_channel(db: Db, sid: int, *, position=0, site='Twitch', adapter='twitch', title='test', url=None,
                live_state=None, last_live_at=None) -> int:
    global _channel_number
    _channel_number += 1
    return db.run('INSERT INTO channel (streamer_id, position, url, adapter, site, site_channel_id, title, live_state, '
                  'last_live_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                  sid, position, url or f'https://site.test/{title}{_channel_number}', adapter, site,
                  f'id{_channel_number}', title, live_state, last_live_at, ago(days=2))


def add_record(db: Db, cid: int | None, sid: int, *, status='RECORDING', tracks='av', finished=None,
               name='test_twitch', site='Twitch', uuid=UUID, last_task_seq=0) -> int:
    return db.run('INSERT INTO record (channel_id, streamer_id, site, streamer_name, streamer_temp_path_id, status, '
                  'tracks, started_at, finished_at, last_task_seq) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                  cid, sid, site, name, uuid, status, tracks, ago(hours=3), finished, last_task_seq)


def add_segment(db: Db, rid: int, seq: int, *, track='av', ext='ts', duration=2.0, size=100, height=1080, created=None,
                after_pause=0, downloaded=1, init=None):
    db.run('INSERT INTO segment (record_id, track, seq, ext, duration, size, height, created_at, after_pause, '
           'downloaded, init_file) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
           rid, track, seq, ext, duration, size, height, created or ago(hours=1), after_pause, downloaded, init)


def streamer_with_record(db: Db, *, sync=1, record=1, status='RECORDING', tracks='av', finished=None):
    sid = add_streamer(db, sync=sync, record=record)
    cid = add_channel(db, sid)
    return sid, cid, add_record(db, cid, sid, status=status, tracks=tracks, finished=finished)


def segments(db: Db, rid: int, track: str | None = None) -> list[int]:
    rows = db.all('SELECT seq FROM segment WHERE record_id = ? AND (? IS NULL OR track = ?) ORDER BY track, seq',
                  rid, track, track)
    return [r['seq'] for r in rows]


def tasks(db: Db) -> list[dict]:
    return [{**t, 'init': json.loads(t['init']), 'segments': json.loads(t['segments'])}
            for t in db.all('SELECT * FROM build_task ORDER BY id')]


# ------------------------------------------------------------------ файлы

def box(kind: bytes, payload: bytes, *, extended: bool = False) -> bytes:
    if extended:
        return pack('>I4sQ', 1, kind, len(payload) + 16) + payload
    return (len(payload) + 8).to_bytes(4, 'big') + kind + payload


def init_bytes(codec: bytes = b'codec-A', *, audio_codec: bytes | None = None, version: int = 0,
               creation_time: int = 3_800_000_000, modification_time: int = 3_800_000_001,
               timescale: int = 90_000, sample_duration: int = 0, extended: bool = False) -> bytes:
    """Начальный файл fMP4 с заголовками и тестовым содержимым stsd каждой дорожки."""
    time_size = 4 if version == 0 else 8
    times = creation_time.to_bytes(time_size, 'big') + modification_time.to_bytes(time_size, 'big')
    header = bytes([version, 0, 0, 0]) + times
    duration = bytes(time_size)
    matrix = pack('>9I', 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)

    def mp4_box(kind, payload):
        return box(kind, payload, extended=extended)

    def track(track_codec, track_id):
        tkhd = mp4_box(b'tkhd', bytes([version, 0, 0, 3]) + times + pack('>I4x', track_id) + duration
                       + bytes(16) + matrix + pack('>2I', 1920 << 16, 1080 << 16))
        mdhd = mp4_box(b'mdhd', header + pack('>I', timescale) + duration + pack('>H2x', 0x55c4))
        stbl = mp4_box(b'stbl', mp4_box(b'stsd', track_codec) + mp4_box(b'stts', bytes(8)))
        return mp4_box(b'trak', tkhd + mp4_box(b'mdia', mdhd + mp4_box(b'minf', stbl)))

    codecs = (codec,) if audio_codec is None else (codec, audio_codec)
    tracks = b''.join(track(track_codec, track_id) for track_id, track_codec in enumerate(codecs, 1))
    defaults = b''.join(mp4_box(b'trex', pack('>6I', 0, track_id, 1, sample_duration, 0, 0))
                        for track_id in range(1, len(codecs) + 1))
    mvhd = mp4_box(b'mvhd', header + pack('>I', 1000) + duration
                   + pack('>IH10x', 0x10000, 0x100) + matrix + pack('>24xI', len(codecs) + 1))
    return mp4_box(b'ftyp', b'isom\x00\x00\x02\x00isomiso6') + mp4_box(b'moov', mvhd + tracks + mp4_box(b'mvex', defaults))


def put_file(cfg: Config, rid: int, track: str, name: str, data: bytes = b'x') -> Path:
    path = cfg.segments_dir / str(rid) / track / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# ------------------------------------------------------------------ плейлисты и адаптер

def playlist(first: int, count: int, *, target: float = 6, ext: str = 'ts', maps: dict[int, str] | None = None,
             ended: bool = False, duration: float = 2.0) -> str:
    """Медиа-плейлист сайта. maps — номер на сайте → адрес начального файла перед ним."""
    lines = ['#EXTM3U', f'#EXT-X-TARGETDURATION:{target}', f'#EXT-X-MEDIA-SEQUENCE:{first}']
    for n in range(first, first + count):
        if maps and n in maps:
            lines.append(f'#EXT-X-MAP:URI="{maps[n]}"')
        lines += [f'#EXTINF:{duration},', f'seg_{n}.{ext}']
    if ended:
        lines.append('#EXT-X-ENDLIST')
    return '\n'.join(lines)


def live(url='https://edge.test/v.m3u8', audio=None, height=1080, bitrate=5000) -> sites.LiveCheck:
    return sites.LiveCheck(sites.LIVE, [sites.Quality(url, height, bitrate, audio)])


OFFLINE = sites.LiveCheck(sites.OFFLINE)
PRIVATE = sites.LiveCheck(sites.PRIVATE)
UNKNOWN = sites.LiveCheck(sites.UNKNOWN, error='не ответил')
LIVE_EMPTY = sites.LiveCheck(sites.LIVE, [])


# ------------------------------------------------------------------ API без фоновых задач

@contextmanager
def api(cfg: Config, **kw):
    from app.main import create_app
    with TestClient(create_app(cfg, start_recorder=False), **kw) as client:
        yield client
