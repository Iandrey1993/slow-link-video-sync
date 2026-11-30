"""Разбор плейлистов и начальных файлов, выбор качества, куки, выбор адаптера."""
import time

import httpx
import pytest

from app import cookies, hls, mp4, sites
from helpers_recorder import box, init_bytes, playlist

COOKIES = (
    '# Netscape HTTP Cookie File\n'
    '.twitch.tv\tTRUE\t/\tTRUE\t{a}\tauth-token\tabc\n'
    '#HttpOnly_.twitch.tv\tTRUE\t/\tTRUE\t{b}\tsession\txyz\n'
    '.twitch.tv\tTRUE\t/\tFALSE\t0\tsession-only\t1\n'
)


# ------------------------------------------------------------------ куки

def test_latest_expiry_ignores_session_cookies():
    assert cookies.latest_expiry(COOKIES.format(a=1000, b=2000)) == 2000


def test_cookies_without_dates_never_expire(tmp_path):
    p = tmp_path / 'c.txt'
    p.write_text('.x.tv\tTRUE\t/\tTRUE\t0\ta\tb\n')
    assert cookies.latest_expiry(p.read_text()) is None and not cookies.is_expired(p)


def test_cookies_expired_by_latest_date(tmp_path):
    p, now = tmp_path / 'c.txt', int(time.time())
    p.write_text(COOKIES.format(a=now - 100, b=now + 3600))
    assert not cookies.is_expired(p)
    p.write_text(COOKIES.format(a=now - 100, b=now - 10))
    assert cookies.is_expired(p)


def test_cookies_garbage_rejected():
    with pytest.raises(cookies.CookiesFormatError):
        cookies.latest_expiry('hello world')


# ------------------------------------------------------------------ качество (BR-07)

def test_best_height_under_limit_then_bitrate():
    qs = [sites.Quality('a', 1080, 6000), sites.Quality('b', 720, 3000), sites.Quality('c', 1440, 9000),
          sites.Quality('d', 720, 4500)]
    assert sites.choose_quality(qs, 1080).url == 'a'
    assert sites.choose_quality(qs, 720).url == 'd'


def test_lowest_height_when_all_above_limit():
    qs = [sites.Quality('a', 1080, 6000), sites.Quality('b', 1440, 9000), sites.Quality('c', 1080, 4000)]
    assert sites.choose_quality(qs, 480).url == 'c'


def test_best_bitrate_when_heights_unknown():
    qs = [sites.Quality('a', None, 100), sites.Quality('b', None, 900), sites.Quality('c', None, None)]
    assert sites.choose_quality(qs, 1080).url == 'b'


# ------------------------------------------------------------------ плейлист

def test_media_playlist_numbers_and_relative_urls():
    text = ('#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:100\n'
            '#EXTINF:2.000,live\nseg100.ts\n#EXT-X-DISCONTINUITY\n'
            '#EXTINF:2.002,\nhttps://cdn.example/seg101.ts?token=1\n')
    pl = hls.parse_media_playlist(text, 'https://site.example/hls/index.m3u8')
    assert pl.target_duration == 2 and not pl.ended
    assert [s.media_seq for s in pl.segments] == [100, 101]
    assert pl.segments[0].url == 'https://site.example/hls/seg100.ts'
    assert pl.segments[1].url == 'https://cdn.example/seg101.ts?token=1' and pl.segments[1].duration == 2.002
    assert [s.init_url for s in pl.segments] == [None, None]


def test_target_duration_is_6_by_default_and_endlist():
    pl = hls.parse_media_playlist('#EXTM3U\n#EXTINF:4,\na.ts\n#EXT-X-ENDLIST\n', 'https://s/p.m3u8')
    assert pl.target_duration == 6 and pl.ended


def test_each_map_acts_until_the_next_one():
    """Каждый #EXT-X-MAP действует для сегментов после него, до следующего #EXT-X-MAP."""
    pl = hls.parse_media_playlist(playlist(10, 4, maps={11: 'a.mp4', 13: 'b.mp4'}, ext='m4s'), 'https://s/x/p.m3u8')
    assert [s.init_url for s in pl.segments] == [None, 'https://s/x/a.mp4', 'https://s/x/a.mp4', 'https://s/x/b.mp4']


def test_garbage_is_not_a_playlist():
    with pytest.raises(ValueError):
        hls.parse_media_playlist('<html>', 'https://s/p.m3u8')


# ------------------------------------------------------------------ сравнение начальных файлов

@pytest.mark.parametrize('version, stamp', [(0, 3_900_000_000), (1, 2**32 + 41)])
def test_creation_and_modification_times_are_ignored(version, stamp):
    first = init_bytes(audio_codec=b'aac', version=version, creation_time=stamp, modification_time=stamp + 1)
    second = init_bytes(audio_codec=b'aac', version=version, creation_time=stamp + 2, modification_time=stamp + 3)
    expected = init_bytes(audio_codec=b'aac', version=version, creation_time=0, modification_time=0)
    assert first != second
    assert mp4.comparable(first) == mp4.comparable(second) == expected


def test_media_timescale_is_compared():
    assert mp4.comparable(init_bytes(timescale=48_000)) != mp4.comparable(init_bytes(timescale=90_000))


def test_trex_is_compared():
    assert mp4.comparable(init_bytes(sample_duration=1000)) != mp4.comparable(init_bytes(sample_duration=2000))


@pytest.mark.parametrize('codec, audio_codec', [(b'hevc', b'aac'), (b'avc1', b'opus')])
def test_stsd_of_every_track_is_compared(codec, audio_codec):
    assert mp4.comparable(init_bytes(b'avc1', audio_codec=b'aac')) != mp4.comparable(init_bytes(codec, audio_codec=audio_codec))


def test_ftyp_is_compared():
    first = init_bytes()
    second = first.replace(b'isom', b'iso6', 1)
    assert mp4.comparable(first) != mp4.comparable(second)


@pytest.mark.parametrize('tail', [b'xyz', b'garbage after moov'])
def test_trailing_bytes_are_compared(tail):
    expected = init_bytes(creation_time=0, modification_time=0) + tail
    assert mp4.comparable(init_bytes() + tail) == expected


def test_64bit_box_sizes_are_supported():
    data = init_bytes(extended=True)
    expected = init_bytes(extended=True, creation_time=0, modification_time=0)
    assert mp4.comparable(data) == expected


@pytest.mark.parametrize('data', [b'', bytes(2), b'not an mp4 file at all', box(b'ftyp', b'isom'),
                                  b'\x00\x00\x00\x01moov', init_bytes()[:-1],
                                  box(b'moov', box(b'trak', b'mdia')),
                                  box(b'moov', box(b'mvhd', bytes(4)))])
def test_file_without_readable_moov(data):
    assert mp4.comparable(data) is None


# ------------------------------------------------------------------ выбор адаптера (BR-01)

def fake_adapters(monkeypatch, infos):
    def get(url, timeout=None):
        base = url.rsplit('/v1/info', 1)[0]
        if infos.get(base) is None:
            raise httpx.ConnectError('down')
        return httpx.Response(200, json=infos[base])
    monkeypatch.setattr(sites.httpx, 'get', get)
    sites.configure(list(infos))


def test_parse_adapters():
    assert sites.parse_adapters('http://a:8080, http://b:8080/') == ['http://a:8080', 'http://b:8080']


def test_choose_by_site(monkeypatch):
    fake_adapters(monkeypatch, {
        'http://a': {'name': 'alpha', 'domains': ['alpha.tv']},
        'http://b': {'name': 'beta', 'domains': ['beta']},
        'http://yt': {'name': 'ytdlp', 'domains': ['twitch.tv', 'youtube.com']},
    })
    assert sites.choose('https://ru.alpha.tv/abc/') == 'alpha'
    assert sites.choose('https://en.beta16.com/test') == 'beta'
    assert sites.choose('https://www.twitch.tv/abc') == 'ytdlp'
    assert sites._url('beta') == 'http://b'
    with pytest.raises(sites.SiteNotSupported):
        sites.choose('https://example.com/abc')


def test_first_matching_adapter_wins(monkeypatch, caplog):
    fake_adapters(monkeypatch, {'http://a': {'name': 'one', 'domains': ['x.tv']},
                                'http://b': {'name': 'two', 'domains': ['x.tv']}})
    assert sites.choose('https://x.tv/a') == 'one'
    assert 'two' in caplog.text


def test_choose_when_adapter_down(monkeypatch):
    fake_adapters(monkeypatch, {'http://a': None, 'http://yt': {'name': 'ytdlp', 'domains': ['twitch.tv']}})
    with pytest.raises(sites.AdapterUnavailable):
        sites.choose('https://alpha.tv/abc/')
    assert sites.choose('https://twitch.tv/abc') == 'ytdlp'


def test_check_live_turns_failures_into_unknown(monkeypatch):
    """Недоступность, HTTP-ошибка и неразбираемый JSON — UNKNOWN. Другой адаптер не выбирается."""
    fake_adapters(monkeypatch, {'http://a': {'name': 'one', 'domains': ['x.tv']}})
    for status, body in ((500, b''), (200, 'не json'.encode())):
        monkeypatch.setattr(sites.httpx, 'post', lambda url, status=status, body=body, **kw: httpx.Response(
            status, content=body, request=httpx.Request('POST', url)))
        assert sites.check_live('one', 'https://x.tv/a').state == sites.UNKNOWN
    assert sites.check_live('нет такого', 'https://x.tv/a').state == sites.UNKNOWN


def test_check_live_passes_cookies_and_reads_qualities(monkeypatch):
    fake_adapters(monkeypatch, {'http://a': {'name': 'one', 'domains': ['x.tv']}})
    sent = []

    def post(url, json=None, timeout=None):
        sent.append((url, json))
        return httpx.Response(200, request=httpx.Request('POST', url), json={
            'state': 'LIVE', 'error': None,
            'qualities': [{'url': 'v', 'height': 1080, 'bitrate': 5000, 'audio_url': 'a'}]})
    monkeypatch.setattr(sites.httpx, 'post', post)
    check = sites.check_live('one', 'https://x.tv/a', 'куки')
    assert sent == [('http://a/v1/live', {'url': 'https://x.tv/a', 'cookies': 'куки'})]
    assert check.qualities == [sites.Quality('v', 1080, 5000, 'a')]


# ------------------------------------------------------------------ запрос канала у адаптера

def answer_channel(monkeypatch, answer):
    fake_adapters(monkeypatch, {'http://a': {'name': 'one', 'domains': ['x.tv']}})
    sent = []

    def post(url, json=None, timeout=None):
        sent.append((url, json))
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer[0], json=answer[1], request=httpx.Request('POST', url))
    monkeypatch.setattr(sites.httpx, 'post', post)
    return sent


def test_probe_channel(monkeypatch):
    sent = answer_channel(monkeypatch, (200, {'site': 'X', 'site_channel_id': 'id', 'title': 'Имя'}))
    assert sites.probe_channel('one', 'https://x.tv/a') == sites.ChannelInfo('X', 'id', 'Имя')
    assert sent == [('http://a/v1/channel', {'url': 'https://x.tv/a', 'cookies': None})]


@pytest.mark.parametrize('answer, error', [((404, {'code': 'CHANNEL_NOT_FOUND'}), sites.ChannelNotFound),
                                           ((500, {}), sites.AdapterUnavailable), ((401, {}), sites.AdapterUnavailable),
                                           (httpx.ConnectError('x'), sites.AdapterUnavailable),
                                           (httpx.ReadTimeout('x'), sites.AdapterUnavailable)])
def test_probe_channel_errors(monkeypatch, answer, error):
    answer_channel(monkeypatch, answer)
    with pytest.raises(error):
        sites.probe_channel('one', 'https://x.tv/a')
