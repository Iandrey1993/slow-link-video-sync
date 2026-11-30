"""Адаптер ytdlp: любые сайты, с которыми работает yt-dlp (ms-adapter-ytdlp)."""
import logging
import re
from pathlib import Path

import yt_dlp

from .models import LIVE, OFFLINE, PRIVATE, UNKNOWN, ChannelInfo, ChannelNotFound, LiveCheck, Quality, choose_audio

log = logging.getLogger(__name__)

# Тексты ошибок yt-dlp, по которым видно, что канал есть, но стрима нет. Для каждого сайта свои.
_OFFLINE = re.compile(
    r'not currently live|is offline|is not live|not live|offline|will begin|premieres in|'
    r'has not started|no live stream|stream is over|has ended', re.I)
# Стрим идёт, но смотреть его нельзя без входа или подписки.
_PRIVATE = re.compile(
    r'private|subscriber|members[- ]only|premium|sign in|log ?in|login required|requires authentication|'
    r'join this channel', re.I)
_PUBLIC = {None, 'public', 'unlisted'}


class _QuietLogger:
    def debug(self, msg):
        pass

    info = warning = error = debug


def _opts(cookies: Path | None) -> dict:
    opts = {'quiet': True, 'no_warnings': True, 'skip_download': True, 'noplaylist': True,
            'playlist_items': '1', 'socket_timeout': 20, 'logger': _QuietLogger()}
    if cookies is not None:
        opts['cookiefile'] = str(cookies)
    return opts


def _site_name(extractor_key: str) -> str:
    """'TwitchStream' → 'Twitch', 'YoutubeTab' → 'Youtube'."""
    return re.sub(r'(Stream|Live|Tab|Channel|User|VOD)$', '', extractor_key) or extractor_key


def _extract(url: str, cookies: Path | None) -> dict:
    with yt_dlp.YoutubeDL(_opts(cookies)) as ydl:
        info = ydl.extract_info(url, download=False, process=True)
    if info and info.get('_type') == 'playlist':
        entries = [e for e in (info.get('entries') or []) if e]
        if entries:
            return entries[0]
    return info or {}


def _match_without_network(url: str) -> ChannelInfo | None:
    """Сайт и id канала по самой ссылке, когда стрима нет и yt-dlp ответил ошибкой."""
    for ie in yt_dlp.extractor.gen_extractor_classes():
        if ie.ie_key() == 'Generic' or not ie.suitable(url):
            continue
        try:
            channel_id = ie._match_id(url)
        except Exception:
            channel_id = None
        name = channel_id or url
        return ChannelInfo(site=_site_name(ie.ie_key()), site_channel_id=str(name).lower(), title=str(name))
    return None


def _qualities(info: dict) -> list[Quality]:
    hls = [f for f in info.get('formats') or [] if str(f.get('protocol', '')).startswith('m3u8') and f.get('url')]
    audio_only = [f for f in hls if f.get('vcodec') == 'none']
    best_audio = choose_audio([(f['url'], f.get('tbr') or f.get('abr'), False) for f in audio_only])
    result = []
    for f in hls:
        if f.get('vcodec') == 'none':
            continue
        # Видео без звука, а звук отдельным форматом — запись из двух дорожек (BR-28).
        audio = best_audio if f.get('acodec') == 'none' else None
        result.append(Quality(url=f['url'], height=f.get('height'), bitrate=f.get('tbr'), audio_url=audio))
    if (not result and info.get('url') and str(info.get('protocol', '')).startswith('m3u8')
            and info.get('vcodec') != 'none'):       # «только звук» видеовариантом не считается
        result.append(Quality(url=info['url'], height=info.get('height'), bitrate=info.get('tbr')))
    return result


class YtDlp:
    name = 'ytdlp'
    site = 'yt-dlp'
    domains = ['twitch.tv', 'youtube.com', 'youtu.be']   # другие сайты yt-dlp этот адаптер не берёт

    def probe_channel(self, url: str, cookies: Path | None = None) -> ChannelInfo:
        try:
            info = _extract(url, cookies)
        except yt_dlp.utils.DownloadError as e:
            msg = str(e)
            if _OFFLINE.search(msg) or _PRIVATE.search(msg):
                found = _match_without_network(url)
                if found:
                    return found
            raise ChannelNotFound(msg) from e
        site = _site_name(info.get('extractor_key') or info.get('ie_key') or 'site')
        channel_id = info.get('channel_id') or info.get('uploader_id') or info.get('channel') or info.get('id')
        title = info.get('channel') or info.get('uploader') or info.get('uploader_id') or str(channel_id)
        if not channel_id:
            raise ChannelNotFound('yt-dlp не вернул id канала')
        return ChannelInfo(site=site, site_channel_id=str(channel_id).lower(), title=str(title))

    def check_live(self, url: str, cookies: Path | None = None) -> LiveCheck:
        """Состояние стрима по порядку BR-08: закончился → непубличный → идёт → непонятно."""
        try:
            info = _extract(url, cookies)
        except yt_dlp.utils.DownloadError as e:
            msg = str(e)
            if _OFFLINE.search(msg):
                return LiveCheck(OFFLINE, error=msg)
            if _PRIVATE.search(msg):
                return LiveCheck(PRIVATE, error=msg)
            return LiveCheck(UNKNOWN, error=msg)
        except Exception as e:
            log.exception('yt-dlp упал на %s', url)
            return LiveCheck(UNKNOWN, error=str(e))
        live_status = info.get('live_status') or ('is_live' if info.get('is_live') else None)
        if live_status != 'is_live':
            return LiveCheck(OFFLINE)
        if info.get('availability') not in _PUBLIC:
            return LiveCheck(PRIVATE)
        qualities = _qualities(info)
        if not qualities:
            return LiveCheck(UNKNOWN, error='у стрима нет HLS-потока')
        return LiveCheck(LIVE, qualities=qualities)
