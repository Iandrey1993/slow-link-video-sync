"""Выбор аудиодорожки: ms-adapter-ytdlp → «Выбор аудиодорожки», BR-28."""
import pytest

from adapter.models import parse_master_playlist
from adapter.ytdlp_impl import _qualities

BASE = 'https://edge.example/live/master.m3u8'


def media(group, uri=None, name='a', default=None) -> str:
    parts = ['TYPE=AUDIO', f'GROUP-ID="{group}"', f'NAME="{name}"']
    if default is not None:
        parts.append(f'DEFAULT={"YES" if default else "NO"}')
    if uri:
        parts.append(f'URI="{uri}"')
    return '#EXT-X-MEDIA:' + ','.join(parts)


def variant(uri, group=None, height=1080, bandwidth=6000000, extra='') -> str:
    attrs = f'BANDWIDTH={bandwidth}' + (f',RESOLUTION=1920x{height}' if height else '') + extra
    if group:
        attrs += f',AUDIO="{group}"'
    return f'#EXT-X-STREAM-INF:{attrs}\n{uri}'


def audio_only(uri, bandwidth) -> str:
    return variant(uri, height=None, bandwidth=bandwidth, extra=',CODECS="mp4a.40.2"')


def parse(*lines):
    return parse_master_playlist('#EXTM3U\n' + '\n'.join(lines), BASE)


def audio(*lines):
    qualities = parse(*lines)
    assert len(qualities) == 1
    return qualities[0].audio_url


def at(name):
    return f'https://edge.example/live/{name}'


def test_group_of_the_variant_is_used():
    qs = parse(media('hi', 'hi.m3u8'), media('lo', 'lo.m3u8'), variant('v1', 'lo', 360), variant('v2', 'hi', 1080))
    assert [q.audio_url for q in qs] == [at('lo.m3u8'), at('hi.m3u8')]


def test_no_group_means_embedded_audio():
    assert audio(media('hi', 'hi.m3u8'), variant('v')) is None


def test_group_without_tracks_means_embedded_audio():
    assert audio(media('other', 'x.m3u8'), variant('v', 'hi')) is None


def test_best_known_bitrate_wins():
    """Доступны совместимые дорожки 96 и 128 кбит/с — берётся 128. Битрейт — из варианта «только звук» с тем же URL."""
    assert audio(media('g', 'a96.m3u8', default=True), media('g', 'a128.m3u8'), variant('v', 'g'),
                 audio_only('a96.m3u8', 96000), audio_only('https://edge.example/live/a128.m3u8', 128000)) == at('a128.m3u8')


def test_known_bitrate_beats_unknown():
    assert audio(media('g', 'unknown.m3u8', default=True), media('g', 'known.m3u8'), variant('v', 'g'),
                 audio_only('known.m3u8', 64000)) == at('known.m3u8')


def test_default_among_equal_best():
    assert audio(media('g', 'a.m3u8'), media('g', 'b.m3u8', default=True), media('g', 'low.m3u8'), variant('v', 'g'),
                 audio_only('a.m3u8', 128000), audio_only('b.m3u8', 128000), audio_only('low.m3u8', 64000)) == at('b.m3u8')


def test_default_is_not_taken_from_lower_bitrate():
    assert audio(media('g', 'a.m3u8'), media('g', 'b.m3u8'), media('g', 'low.m3u8', default=True), variant('v', 'g'),
                 audio_only('a.m3u8', 128000), audio_only('b.m3u8', 128000), audio_only('low.m3u8', 64000)) == at('a.m3u8')


def test_default_when_all_unknown():
    assert audio(media('g', 'a.m3u8', default=False), media('g', 'b.m3u8', default=True), variant('v', 'g')) == at('b.m3u8')


def test_first_when_all_unknown_without_default():
    assert audio(media('g', 'a.m3u8', name='z9'), media('g', 'b.m3u8', name='a1'), variant('v', 'g')) == at('a.m3u8')


def test_group_name_digits_mean_nothing():
    """Цифры в имени группы — не битрейт."""
    assert audio(media('aac_128', 'a.m3u8'), media('aac_128', 'b.m3u8', default=True), variant('v', 'aac_128')) == at('b.m3u8')


def test_embedded_track_of_the_group_gives_null():
    """Дорожка без URI — встроенный звук: передаётся null."""
    assert audio(media('g', default=True), media('g', 'b.m3u8'), variant('v', 'g')) is None
    assert audio(media('g'), variant('v', 'g')) is None


def test_separate_track_with_known_bitrate_beats_embedded():
    assert audio(media('g', default=True), media('g', 'b.m3u8'), variant('v', 'g'), audio_only('b.m3u8', 96000)) == at('b.m3u8')


def test_media_after_variant_is_found():
    assert audio(variant('v', 'g'), media('g', 'a.m3u8')) == at('a.m3u8')


def test_audio_only_variant_is_not_a_quality():
    qs = parse(variant('v', None, 720), audio_only('a.m3u8', 128000))
    assert [q.url for q in qs] == [at('v')]


def test_variant_without_codecs_and_resolution_stays():
    qs = parse('#EXT-X-STREAM-INF:BANDWIDTH=800000\nv.m3u8')
    assert [(q.url, q.height, q.bitrate) for q in qs] == [(at('v.m3u8'), None, 800)]


def test_video_codecs_are_not_audio_only():
    qs = parse('#EXT-X-STREAM-INF:BANDWIDTH=800000,CODECS="avc1.4d401f,mp4a.40.2"\nv.m3u8')
    assert len(qs) == 1


def test_bandwidth_is_not_confused_with_average():
    qs = parse('#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=100,BANDWIDTH=900000,RESOLUTION=1280x720\nv.m3u8')
    assert (qs[0].bitrate, qs[0].height) == (900, 720)


def test_quoted_comma_does_not_break_attributes():
    qs = parse('#EXT-X-STREAM-INF:CODECS="avc1.4d401f,mp4a.40.2",RESOLUTION=1280x720,BANDWIDTH=5000\nv.m3u8')
    assert (qs[0].height, qs[0].bitrate) == (720, 5)


# ------------------------------------------------------------------ yt-dlp

def fmt(url, *, v='avc1', a='mp4a', height=1080, tbr=None, abr=None, protocol='m3u8_native'):
    return {'url': url, 'vcodec': v, 'acodec': a, 'height': height, 'tbr': tbr, 'abr': abr, 'protocol': protocol}


def sound(url, **kw):
    return fmt(url, v='none', height=None, **kw)


@pytest.mark.parametrize('tracks, expected', [
    ([sound('a', tbr=96), sound('b', tbr=128)], 'b'),
    ([sound('a', tbr=96), sound('b', abr=128)], 'b'),
    ([sound('a', tbr=90, abr=500), sound('b', tbr=128)], 'b'),
    ([sound('a', tbr=128), sound('b', tbr=128)], 'a'),
    ([sound('a'), sound('b')], 'a'),
    ([sound('a'), sound('b', tbr=10)], 'b'),
    ([sound('a', tbr=500, protocol='https'), sound('b', tbr=10)], 'b'),
    ([], None)])
def test_ytdlp_audio(tracks, expected):
    """Битрейт из tbr, при его отсутствии из abr; при равном или неизвестном — первая в порядке ответа."""
    qs = _qualities({'formats': [*tracks, fmt('v', a='none', tbr=5000)]})
    assert [(q.url, q.audio_url) for q in qs] == [('v', expected)]


def test_ytdlp_combined_variant_has_no_audio_url():
    qs = _qualities({'formats': [sound('a', tbr=128), fmt('v', tbr=5000)]})
    assert [(q.url, q.audio_url) for q in qs] == [('v', None)]


def test_ytdlp_audio_only_is_not_quality():
    """У стрима только звук: качеств нет, даже если yt-dlp выбрал звук сам."""
    only = sound('a', tbr=128)
    assert _qualities({'formats': [only], **only}) == []
