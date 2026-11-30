"""Список стримеров для страниц: стримеры с каналами, захватом и остатком на сервере (BR-29, BR-30, BR-32)."""
from .db import Db


def streamer_name(channels: list[dict]) -> str:
    """Имя стримера: имя main, через пробел — имена additional по порядку, если точно такого слова, с учётом регистра,
    в имени ещё нет (BR-29)."""
    name = ''
    for ch in channels:
        title = ch['title']
        if not name:
            name = title
        elif title not in name.split(' '):
            name += ' ' + title
    return name


def _captures(db: Db) -> dict[int, dict]:
    """Захват по каналам: идущая запись или запись на паузе и сколько в ней записано на сервере."""
    rows = db.all("SELECT r.id, r.channel_id, r.status, COALESCE(SUM(s.size), 0) AS bytes "
                  "FROM record r LEFT JOIN segment s ON s.record_id = r.id "
                  "WHERE r.status IN ('RECORDING', 'PAUSED') GROUP BY r.id ORDER BY r.id")
    return {r['channel_id']: {'record_id': r['id'], 'status': r['status'], 'bytes': r['bytes']} for r in rows}


def _pending(db: Db) -> dict[int, int]:
    """Сколько байт записей стримера ещё не скачано, вместе с записями удалённых каналов."""
    rows = db.all('SELECT r.streamer_id, SUM(s.size) AS bytes FROM segment s JOIN record r ON r.id = s.record_id '
                  'WHERE s.downloaded = 0 GROUP BY r.streamer_id')
    return {r['streamer_id']: r['bytes'] for r in rows}


def list_streamers(db: Db, only: int | None = None) -> list[dict]:
    with db.transaction():
        captures, pending = _captures(db), _pending(db)
        rows = db.all('SELECT * FROM streamer WHERE ? IS NULL OR id = ? ORDER BY pinned DESC, position, id', only, only)
        channels: dict[int, list[dict]] = {}
        for ch in db.all('SELECT * FROM channel WHERE ? IS NULL OR streamer_id = ? ORDER BY position, id', only, only):
            channels.setdefault(ch['streamer_id'], []).append(ch)
    result = []
    for st in rows:
        own = channels.get(st['id'], [])
        result.append({
            'id': st['id'],
            'name': streamer_name(own),
            'temp_path_id': st['temp_path_id'],
            'record_enabled': bool(st['record_enabled']),
            'sync_enabled': bool(st['sync_enabled']),
            'pinned': bool(st['pinned']),
            'last_live_at': max((c['last_live_at'] for c in own if c['last_live_at']), default=None),
            'pending_bytes': pending.get(st['id'], 0),
            'channels': [{
                'id': ch['id'],
                'streamer_id': ch['streamer_id'],
                'role': 'main' if ch['position'] == 0 else 'additional',
                'site': ch['site'],
                'title': ch['title'],
                'url': ch['url'],
                'live_state': ch['live_state'],
                'auth_status': ch['auth_status'],
                'last_live_at': ch['last_live_at'],
                'capture': captures.get(ch['id']),
            } for ch in own],
        })
    return result


def streamer_dto(db: Db, sid: int) -> dict:
    return list_streamers(db, sid)[0]
