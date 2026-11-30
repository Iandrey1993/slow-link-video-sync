"""Разбор медиа-плейлиста HLS с сайта."""
from dataclasses import dataclass, field
from urllib.parse import urljoin


@dataclass
class SiteSegment:
    media_seq: int
    url: str
    duration: float
    init_url: str | None = None         # начальный файл fMP4, который действует для сегмента


@dataclass
class MediaPlaylist:
    target_duration: float
    segments: list[SiteSegment] = field(default_factory=list)
    ended: bool = False


def _attr(line: str, name: str) -> str | None:
    """Значение атрибута вида NAME="..." или NAME=... из строки тега."""
    key = name + '='
    i = line.find(key)
    if i < 0:
        return None
    rest = line[i + len(key):]
    if rest.startswith('"'):
        return rest[1:rest.find('"', 1)]
    return rest.split(',', 1)[0]


def parse_media_playlist(text: str, base_url: str) -> MediaPlaylist:
    """Каждый #EXT-X-MAP действует для сегментов после него, до следующего #EXT-X-MAP."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not lines or not lines[0].startswith('#EXTM3U'):
        raise ValueError('это не плейлист HLS')
    pl = MediaPlaylist(target_duration=6.0)
    seq = 0
    duration = None
    init_url = None
    for line in lines[1:]:
        if line.startswith('#EXT-X-TARGETDURATION:'):
            pl.target_duration = float(line.split(':', 1)[1])
        elif line.startswith('#EXT-X-MEDIA-SEQUENCE:'):
            seq = int(line.split(':', 1)[1])
        elif line.startswith('#EXT-X-MAP:'):
            uri = _attr(line, 'URI')
            if uri:
                init_url = urljoin(base_url, uri)
        elif line.startswith('#EXTINF:'):
            duration = float(line.split(':', 1)[1].split(',', 1)[0])
        elif line.startswith('#EXT-X-ENDLIST'):
            pl.ended = True
        elif line.startswith('#'):
            continue
        else:
            pl.segments.append(SiteSegment(seq, urljoin(base_url, line), duration or pl.target_duration, init_url))
            seq += 1
            duration = None
    return pl
