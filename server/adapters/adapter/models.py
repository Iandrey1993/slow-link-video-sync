"""Общее для всех адаптеров: ответы API и разбор главного плейлиста HLS."""
import re
from dataclasses import asdict, dataclass, field
from urllib.parse import urljoin

LIVE, PRIVATE, OFFLINE, UNKNOWN = 'LIVE', 'PRIVATE', 'OFFLINE', 'UNKNOWN'


class ChannelNotFound(Exception):
    pass


@dataclass
class ChannelInfo:
    site: str
    site_channel_id: str
    title: str

    def dto(self) -> dict:
        return asdict(self)


@dataclass
class Quality:
    url: str
    height: int | None
    bitrate: float | None = None          # кбит/с
    audio_url: str | None = None          # звук отдельной дорожкой (BR-28)


@dataclass
class LiveCheck:
    state: str                            # LIVE, PRIVATE, OFFLINE или UNKNOWN
    qualities: list[Quality] = field(default_factory=list)
    error: str | None = None

    def dto(self) -> dict:
        return asdict(self)


_ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_AUDIO_CODECS = ('mp4a', 'ac-3', 'ec-3', 'ac-4', 'opus', 'flac', 'alac', 'mp3')


def _attrs(line: str) -> dict[str, str]:
    """Атрибуты тега HLS: запятая внутри кавычек атрибут не заканчивает."""
    return {m[1]: m[2].strip('"') for m in _ATTR.finditer(line.split(':', 1)[1])}


def _audio_only(variant: dict[str, str]) -> bool:
    """Вариант «только звук»: кадра нет и все кодеки звуковые."""
    codecs = [c.strip().lower() for c in variant.get('CODECS', '').split(',') if c.strip()]
    return 'RESOLUTION' not in variant and bool(codecs) and all(c.startswith(_AUDIO_CODECS) for c in codecs)


def choose_audio(tracks: list[tuple[str | None, float | None, bool]]) -> str | None:
    """Звук для видеоварианта (BR-28): наибольший известный битрейт; при равном или неизвестном у всех — DEFAULT=YES,
    затем порядок плейлиста. Дорожки — (URL, битрейт, DEFAULT), URL встроенного звука — None."""
    if not tracks:
        return None
    best = max((bitrate for _, bitrate, _ in tracks if bitrate is not None), default=None)
    equal = [t for t in tracks if t[1] == best] if best is not None else tracks
    return next((t for t in equal if t[2]), equal[0])[0]


def parse_master_playlist(text: str, base_url: str) -> list[Quality]:
    """Видеоварианты главного плейлиста, к каждому — звук его группы AUDIO. Битрейт звука известен, если в плейлисте есть
    вариант «только звук» с тем же адресом."""
    media, variants, pending = [], [], None
    for line in (l.strip() for l in text.splitlines()):
        if line.startswith('#EXT-X-MEDIA:'):
            attrs = _attrs(line)
            if attrs.get('TYPE') == 'AUDIO':
                uri = attrs.get('URI')
                media.append((attrs.get('GROUP-ID'), urljoin(base_url, uri) if uri else None, attrs.get('DEFAULT') == 'YES'))
        elif line.startswith('#EXT-X-STREAM-INF:'):
            pending = _attrs(line)
        elif pending is not None and line and not line.startswith('#'):
            variants.append((pending, urljoin(base_url, line)))
            pending = None
    bitrates = {url: int(v['BANDWIDTH']) for v, url in variants if _audio_only(v) and v.get('BANDWIDTH', '').isdigit()}
    result = []
    for v, url in variants:
        if _audio_only(v):
            continue
        tracks = [(uri, bitrates.get(uri), default) for group, uri, default in media if group and group == v.get('AUDIO')]
        size, bandwidth = v.get('RESOLUTION', ''), v.get('BANDWIDTH', '')
        result.append(Quality(url, int(size.split('x')[1]) if 'x' in size else None,
                              int(bandwidth) / 1000 if bandwidth.isdigit() else None, choose_audio(tracks)))
    return result
