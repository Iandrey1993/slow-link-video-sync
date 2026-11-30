from fastapi.testclient import TestClient

from adapter.main import create_app
from adapter.models import LIVE, ChannelInfo, ChannelNotFound, LiveCheck, Quality, \
    parse_master_playlist

MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio_aac_128",NAME="a6",URI="/s/chunklist_6_audio.m3u8?session=x"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio_aac_96",NAME="a5",URI="/s/chunklist_5_audio.m3u8?session=x"
#EXT-X-STREAM-INF:BANDWIDTH=896000,RESOLUTION=640x360,AUDIO="audio_aac_96"
/s/chunklist_0_video.m3u8?session=x
#EXT-X-STREAM-INF:BANDWIDTH=6096000,RESOLUTION=1920x1080,AUDIO="audio_aac_128"
/s/chunklist_6_video.m3u8?session=x
"""


def test_master_with_separate_audio():
    qs = parse_master_playlist(MASTER, 'https://edge.example/v1/llhls.m3u8')
    assert [(q.height, q.bitrate) for q in qs] == [(360, 896), (1080, 6096)]
    assert qs[0].audio_url == 'https://edge.example/s/chunklist_5_audio.m3u8?session=x'
    assert qs[1].audio_url.endswith('chunklist_6_audio.m3u8?session=x')


def test_master_without_audio_groups():
    text = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=488000,RESOLUTION=426x240\npublic/240/chunks.m3u8\n'
    qs = parse_master_playlist(text, 'https://b.example/hls/stream_x/playlist.m3u8')
    assert qs[0].url == 'https://b.example/hls/stream_x/public/240/chunks.m3u8' and qs[0].audio_url is None


def test_domains():
    from adapter.ytdlp_impl import YtDlp
    assert YtDlp().domains == ['twitch.tv', 'youtube.com', 'youtu.be']


class FakeAdapter:
    name, site, domains = 'fake', 'Fake', ['fake.tv']
    seen_cookies = []

    def probe_channel(self, url, cookies=None):
        if url.endswith('missing'):
            raise ChannelNotFound(url)
        self.seen_cookies.append(cookies.read_text() if cookies else None)
        return ChannelInfo('Fake', 'abc', 'ABC')

    def check_live(self, url, cookies=None):
        self.seen_cookies.append(cookies)
        return LiveCheck(LIVE, [Quality('https://fake/v.m3u8', 720, 3000, 'https://fake/a.m3u8')])


def test_api_contract():
    adapter = FakeAdapter()
    c = TestClient(create_app(adapter))
    assert c.get('/v1/info').json() == {'name': 'fake', 'domains': ['fake.tv']}
    r = c.post('/v1/channel', json={'url': 'https://fake/abc', 'cookies': 'cookie-text'})
    assert r.json() == {'site': 'Fake', 'site_channel_id': 'abc', 'title': 'ABC'}
    assert adapter.seen_cookies[-1] == 'cookie-text'
    assert c.post('/v1/channel', json={'url': 'https://fake/missing'}).json() == {'code': 'CHANNEL_NOT_FOUND'}
    live = c.post('/v1/live', json={'url': 'https://fake/abc', 'cookies': 'x'}).json()
    assert live['state'] == 'LIVE'
    assert live['qualities'][0] == {'url': 'https://fake/v.m3u8', 'height': 720, 'bitrate': 3000,
                                    'audio_url': 'https://fake/a.m3u8'}
    assert not adapter.seen_cookies[-1].exists()      # файл кук удалён после запроса
