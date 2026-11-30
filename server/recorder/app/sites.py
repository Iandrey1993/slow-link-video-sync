"""Адаптеры сайтов глазами recorder: выбор адаптера по ссылке и вызовы его API (ADR-05, BR-01).

Адаптеры — отдельные сервисы под конкретный сайт, их адреса в настройке ADAPTERS через запятую.
Вызовы блокирующие — recorder зовёт их через asyncio.to_thread.
"""
import logging
from dataclasses import dataclass, field

import httpx
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

LIVE, PRIVATE, OFFLINE, UNKNOWN = 'LIVE', 'PRIVATE', 'OFFLINE', 'UNKNOWN'


class ChannelNotFound(Exception):
    pass


class AdapterUnavailable(Exception):
    pass


class SiteNotSupported(Exception):
    pass


@dataclass
class ChannelInfo:
    site: str
    site_channel_id: str
    title: str


@dataclass
class Quality:
    url: str
    height: int | None
    bitrate: float | None = None
    audio_url: str | None = None        # звук отдельной дорожкой (BR-28)


@dataclass
class LiveCheck:
    state: str                          # LIVE, PRIVATE, OFFLINE или UNKNOWN
    qualities: list[Quality] = field(default_factory=list)
    error: str | None = None


def parse_adapters(value: str) -> list[str]:
    """'http://a:8080, http://b:8080/' → ['http://a:8080', 'http://b:8080']."""
    return [u.strip().rstrip('/') for u in value.split(',') if u.strip()]


_addresses: list[str] = []
_names: dict[str, str] = {}             # имя адаптера → адрес, из GET /v1/info


def configure(addresses: list[str]):
    _addresses[:] = addresses
    _names.clear()


def site_of(url: str) -> str:
    """Домен ссылки без www: 'https://www.twitch.tv/abc' → 'twitch.tv'. Сравнивается с domains адаптера по вхождению."""
    host = (urlsplit(url).hostname or '').lower()
    return host[4:] if host.startswith('www.') else host


def _serves(domains: list[str], host: str) -> bool:
    """Адаптер подходит, если домен ссылки содержит одну из его строк: 'youtu' — в 'm.youtube.com'."""
    return any(d.lower() in host for d in domains if d)


def _info(address: str) -> dict | None:
    try:
        info = httpx.get(address + '/v1/info', timeout=10).json()
    except (httpx.HTTPError, ValueError):
        return None
    _names[info['name']] = address
    return info


def _url(name: str) -> str:
    if name not in _names:
        for address in _addresses:
            _info(address)
    if name not in _names:
        raise AdapterUnavailable(f'адаптер {name} не отвечает или его нет в ADAPTERS')
    return _names[name]


def _post(name: str, path: str, url: str, cookies: str | None, timeout: float) -> httpx.Response:
    address = _url(name)
    try:
        return httpx.post(address + path, json={'url': url, 'cookies': cookies}, timeout=timeout)
    except httpx.HTTPError as e:
        raise AdapterUnavailable(f'{name}: {e}') from e


def choose(url: str) -> str:
    """Адаптер сайта из ссылки (BR-01). Адаптер делается под конкретный сайт, сайты он сообщает в GET /v1/info.

    Сайта нет ни у одного адаптера — SiteNotSupported. Подходящего нет, а кто-то не ответил, — AdapterUnavailable:
    возможно, сайт его.
    """
    host = site_of(url)
    found, unavailable = None, []
    for address in _addresses:
        info = _info(address)
        if info is None:
            unavailable.append(address)
            continue
        if _serves(info.get('domains') or [], host):
            if found:
                log.error('сайт %s есть у двух адаптеров: %s и %s, беру первый', host, found, info['name'])
                continue
            found = info['name']
    if found:
        return found
    if unavailable:
        raise AdapterUnavailable(', '.join(unavailable))
    raise SiteNotSupported(host)


def probe_channel(name: str, url: str, cookies: str | None = None) -> ChannelInfo:
    r = _post(name, '/v1/channel', url, cookies, timeout=90)
    if r.status_code == 404:
        raise ChannelNotFound(url)
    if r.status_code != 200:
        raise AdapterUnavailable(f'{name}: HTTP {r.status_code}')
    d = r.json()
    return ChannelInfo(d['site'], d['site_channel_id'], d['title'])


def check_live(name: str, url: str, cookies: str | None = None) -> LiveCheck:
    """Состояние стрима от адаптера канала. Адаптер не ответил — UNKNOWN: recorder ждёт и спросит снова."""
    try:
        r = _post(name, '/v1/live', url, cookies, timeout=90)
        r.raise_for_status()
        d = r.json()
    except (AdapterUnavailable, httpx.HTTPError, ValueError) as e:
        log.error('адаптер %s не ответил: %s', name, e)
        return LiveCheck(UNKNOWN, error=str(e))
    return LiveCheck(d['state'], [Quality(q['url'], q.get('height'), q.get('bitrate'), q.get('audio_url'))
                                  for q in d.get('qualities') or []], d.get('error'))


def choose_quality(qualities: list[Quality], max_height: int) -> Quality:
    """BR-07: лучшее с высотой кадра не больше max_height, иначе самое низкое из остальных."""
    fitting = [q for q in qualities if q.height is not None and q.height <= max_height]
    if fitting:
        return max(fitting, key=lambda q: (q.height, q.bitrate or 0))
    with_height = [q for q in qualities if q.height is not None]
    if with_height:
        return min(with_height, key=lambda q: (q.height, q.bitrate or 0))
    return max(qualities, key=lambda q: q.bitrate or 0)
