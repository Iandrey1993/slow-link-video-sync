"""Пул чтения плейлистов: PLAYLIST_CONNECTIONS соединений на все записи, сегменты его не занимают (ADR-14)."""
import asyncio

import httpx

from . import hls
from .config import Config


class Playlists:
    def __init__(self, cfg: Config, http: httpx.AsyncClient):
        self.cfg = cfg
        self.http = http
        self._slots = asyncio.Semaphore(cfg.playlist_connections)

    async def read_playlist(self, url: str) -> hls.MediaPlaylist | None:
        """Плейлист или None: не прочитался или не разобрался. Время ограничивает только httpx: соединение, отправка
        запроса и каждая порция ответа — не дольше PLAYLIST_TIMEOUT. Снаружи запрос не обрывается: оборванный посреди
        закрытия, он оставляет соединение занятым в пуле навсегда (ADR-14)."""
        async with self._slots:
            try:
                r = await self.http.get(url, timeout=self.cfg.playlist_timeout)
                r.raise_for_status()
                return hls.parse_media_playlist(r.text, str(r.url))
            except Exception:
                return None
