"""Скачивание на ПК: пополнение очереди, загрузчики, сбой сегмента, отметка, недоступный сервер.

functions/refill-queue.md, download-segments.md, segment-failed.md, send-downloaded.md, server-unavailable.md."""
import shutil
import threading
import time
from pathlib import Path

import httpx
import pytest

from cam_recorder_home.sync import Item
from helpers_home import UUID, Home, wait

QUEUE = 'POST /v1/segments/queue'
DOWNLOADED = 'POST /v1/segments/downloaded'
REMOVE = 'POST /v1/segment/remove'
DISK = 'GET /v1/disk'
DOWN = httpx.ConnectError('нет связи')
DISK_OK = (200, {'total': 1, 'used': 0, 'free': 1, 'min_free_gb': 2})


def rec(rid=57, streamer='test_twitch', uuid=UUID, tracks=('video', 'audio')):
    return {'id': rid, 'streamer_id': 3, 'streamer_temp_path_id': uuid, 'streamer': streamer, 'site': 'Twitch',
            'tracks': list(tracks), 'started_at': '2026-11-19T18:28:50.000Z'}


def seg(seq, rid=57, track='video', ext='m4s'):
    return {'record_id': rid, 'track': track, 'seq': seq, 'ext': ext, 'duration': 2.0, 'height': 1080,
            'after_pause': False, 'created_at': '2026-11-19T18:30:12.000Z'}


def answer(*segments, records=None):
    rids = dict.fromkeys(s['record_id'] for s in segments)
    return 200, {'records': records or [rec(r) for r in rids], 'segments': list(segments)}


def key(seq, rid=57, track='video'):
    return {'record_id': rid, 'track': track, 'seq': seq}


# ================================================================== пополнение очереди

def test_refill_request_and_items(home):
    home.fake.set(QUEUE, answer(seg(41), seg(41, track='audio'), seg(7, rid=58, track='av', ext='ts'),
                                records=[rec(57), rec(58, 'other', uuid=UUID.replace('e', 'a'))]))
    home.syncer.refill()
    assert home.fake.sent(QUEUE) == [{'exclude': [], 'limit': 300}]
    root = home.cfg.download_dir / '.temp'
    other = root / UUID.replace('e', 'a') / '58' / 'av'
    assert list(home.syncer.queue) == [
        Item(57, 'video', 41, 'm4s', '/v1/segments/57/video/41.m4s', root / UUID / '57' / 'video' / '41.m4s', 'test_twitch'),
        Item(57, 'audio', 41, 'm4s', '/v1/segments/57/audio/41.m4s', root / UUID / '57' / 'audio' / '41.m4s', 'test_twitch'),
        Item(58, 'av', 7, 'ts', '/v1/segments/58/av/7.ts', other / '7.ts', 'other')]
    assert (root / UUID / '57' / 'video').is_dir() and (root / UUID / '57' / 'audio').is_dir() and other.is_dir()


def test_batch_size_is_a_setting(tmp_path):
    home = Home(tmp_path, queue_batch=12)
    home.fake.set(QUEUE, answer())
    home.syncer.refill()
    assert home.fake.sent(QUEUE)[0]['limit'] == 12


def test_exclude_has_queue_processing_and_downloaded(home):
    home.syncer.queue.append(home.item(1))
    home.start(home.item(2))
    home.syncer.downloaded[(57, 'audio', 3)] = True
    home.fake.set(QUEUE, answer())
    home.syncer.refill()
    assert home.fake.sent(QUEUE)[0]['exclude'] == [key(1), key(2), key(3, track='audio')]


def test_new_items_go_to_the_end_in_server_order(home):
    first = home.item(1)
    home.syncer.queue.append(first)
    home.fake.set(QUEUE, answer(seg(9), seg(2, rid=58), seg(10)))
    home.syncer.refill()
    assert [(i.record_id, i.seq) for i in home.syncer.queue] == [(57, 1), (57, 9), (58, 2), (57, 10)]


@pytest.mark.parametrize('size, asked', [(49, 1), (50, 0), (51, 0)])
def test_refill_only_below_queue_min(home, size, asked):
    home.syncer.queue.extend(home.item(n, folder=False) for n in range(size))
    home.fake.set(QUEUE, answer())
    home.syncer.refill()
    assert home.fake.count(QUEUE) == asked


def test_no_refill_while_server_is_down(home):
    home.syncer.queue.append(home.item(1))
    home.server.down.set()
    home.syncer.refill()
    assert home.fake.calls == [] and len(home.syncer.queue) == 1


def test_no_folder_chosen(tmp_path):
    home = Home(tmp_path, download_dir=None)
    home.syncer.refill()
    assert home.fake.calls == [] and home.problems.list() == ['Выберите папку для записей']
    home.cfg.download_dir = tmp_path
    home.fake.set(QUEUE, answer())
    home.syncer.refill()
    assert home.problems.list() == []


def test_refill_does_not_start_while_folder_is_being_saved(home):
    home.fake.set(QUEUE, answer())
    with home.syncer.refill_lock:
        home.syncer.refill()
    assert home.fake.calls == []
    home.syncer.refill()
    assert home.fake.count(QUEUE) == 1


@pytest.mark.parametrize('reply', [(200, {'records': [], 'segments': []}), (422, {'detail': 'x'}), (500, ''), (503, '')])
def test_empty_or_error_answer_ends_the_run(home, reply):
    home.fake.set(QUEUE, reply)
    home.syncer.refill()
    assert not home.syncer.queue and not home.server.down.is_set() and home.problems.list() == []


def test_no_answer_marks_server_down(home):
    home.fake.set(QUEUE, DOWN)
    home.syncer.refill()
    assert home.server.down.is_set() and home.problems.list() == ['Сервер недоступен']


def test_flag_is_up_only_while_keys_are_collected(home):
    """Флаг «пополнение ждёт доступа» выставлен до взятия Мьютекс1 и снят до отправки запроса."""
    seen = []
    real = home.syncer.mutex1

    class Spy:
        def acquire(self, *a, **kw):
            seen.append(('взять', home.syncer.refill_waiting.is_set()))
            return real.acquire(*a, **kw)

        def release(self):
            seen.append(('отпустить', home.syncer.refill_waiting.is_set()))
            real.release()

        def __enter__(self):
            self.acquire()

        def __exit__(self, *a):
            self.release()
    home.syncer.mutex1 = Spy()
    home.fake.set(QUEUE, lambda r: seen.append(('запрос', home.syncer.refill_waiting.is_set())) or httpx.Response(
        200, json={'records': [], 'segments': []}))
    home.syncer.refill()
    assert seen[:3] == [('взять', True), ('отпустить', False), ('запрос', False)]


def test_keys_are_collected_under_both_mutexes(home):
    held = []

    class Watched(dict):
        def __iter__(self):
            held.append((home.syncer.mutex1.locked(), home.syncer.mutex2.locked()))
            return super().__iter__()
    home.syncer.processing = Watched({(1, 'av', 1): None})
    home.syncer.downloaded = Watched({(1, 'av', 2): True})
    home.fake.set(QUEUE, answer())
    home.syncer.refill()
    assert held and all(h == (True, True) for h in held)


def test_flag_is_removed_after_failed_collection(home):
    """Сбор ключей завершился ошибкой — флаг снят, мьютексы свободны, загрузчики работают, запроса нет."""
    class Broken(dict):
        def __iter__(self):
            raise RuntimeError('сбой')
    home.syncer.processing = Broken()
    with pytest.raises(RuntimeError):
        home.syncer.refill()
    assert not home.syncer.refill_waiting.is_set() and home.fake.calls == []
    assert not home.syncer.mutex1.locked() and not home.syncer.mutex2.locked() and not home.syncer.refill_lock.locked()


def test_refill_waits_for_busy_mutex(home):
    """Мьютекс занят — пополнение ждёт его освобождения, а не пропускает запуск."""
    home.fake.set(QUEUE, answer())
    for mutex in (home.syncer.mutex1, home.syncer.mutex2):
        mutex.acquire()
        t = threading.Thread(target=home.syncer.refill)
        t.start()
        time.sleep(0.05)
        assert home.syncer.refill_waiting.is_set()
        before = home.fake.count(QUEUE)
        mutex.release()
        t.join(2)
        assert home.fake.count(QUEUE) == before + 1


def test_downloaders_work_while_answer_is_awaited(home):
    """После сбора exclude загрузчики снова могут брать задания, пока Home ждёт ответ Recorder."""
    home.syncer.queue.append(home.item(1))
    taken = []
    home.fake.set(QUEUE, lambda r: taken.append(home.syncer.take()) or httpx.Response(200, json={'records': [], 'segments': []}))
    home.syncer.refill()
    assert taken[0].seq == 1


def test_folder_is_checked_once_per_track(home, monkeypatch):
    made = []
    (home.cfg.download_dir / '.temp' / UUID / '57').mkdir(parents=True)
    real = Path.mkdir
    monkeypatch.setattr(Path, 'mkdir', lambda self, *a, **kw: made.append(self) or real(self, *a, **kw))
    home.fake.set(QUEUE, answer(seg(1), seg(2), seg(1, track='audio'), seg(3)))
    home.syncer.refill()
    root = home.cfg.download_dir / '.temp' / UUID / '57'
    assert made.count(root / 'video') == 1 and made.count(root / 'audio') == 1


def test_existing_folder_is_used(home):
    f = home.item(1).path
    f.write_bytes(b'x')
    home.fake.set(QUEUE, answer(seg(2)))
    home.syncer.refill()
    assert f.exists() and len(home.syncer.queue) == 1


def test_bad_folder_holds_only_its_track(home):
    """Папку создать не удалось: видна ошибка для записи, задания дорожки не выдаются, остальные обрабатываются.
    Следующее пополнение повторяет подготовку."""
    blocked = home.cfg.download_dir / '.temp' / UUID / '57' / 'video'
    blocked.parent.mkdir(parents=True)
    blocked.write_bytes('это файл, а не папка'.encode())
    home.fake.set(QUEUE, answer(seg(1), seg(1, track='audio'), seg(1, rid=58)))
    home.syncer.refill()
    assert [(i.record_id, i.track) for i in home.syncer.queue] == [(57, 'audio'), (58, 'video')]
    assert len(home.problems.list()) == 1 and 'test_twitch' in home.problems.list()[0]
    blocked.unlink()
    home.syncer.queue.clear()
    home.syncer.refill()
    assert len(home.syncer.queue) == 3 and home.problems.list() == []


def test_path_does_not_depend_on_streamer_name(home):
    """Добавление канала меняет имя, новые порции той же записи получают прежний путь."""
    home.fake.set(QUEUE, [answer(seg(1)), answer(seg(2), records=[rec(streamer='test_twitch TestB_youtube')])])
    home.syncer.refill()
    home.syncer.refill()
    first, second = home.syncer.queue
    assert first.path.parent == second.path.parent and second.streamer == 'test_twitch TestB_youtube'


@pytest.mark.parametrize('uuid', ['..', '', 'C:/Windows', 'не uuid'])
def test_wrong_uuid_never_becomes_a_path(home, uuid):
    home.fake.set(QUEUE, answer(seg(1), records=[rec(uuid=uuid)]))
    home.syncer.refill()
    assert not home.syncer.queue and len(home.problems.list()) == 1


def test_successful_refill_clears_server_problems(home):
    home.fake.set(QUEUE, [(401, {}), answer()])
    home.syncer.refill()
    assert home.problems.list() == ['Сервер не принял токен: проверьте API_TOKEN в home.env']
    home.syncer.refill()
    assert home.problems.list() == []


def test_not_configured(tmp_path):
    from cam_recorder_home.server import Server
    home = Home(tmp_path, server_url='')
    home.syncer.server = Server(home.cfg)
    home.syncer.refill()
    assert home.problems.list() == ['В home.env не задана настройка: SERVER_URL']


# ================================================================== загрузчики: взять задание

def test_take_moves_first_item_to_processing(home):
    a, b = home.item(1), home.item(2)
    home.syncer.queue.extend([a, b])
    assert home.syncer.take() is a
    assert list(home.syncer.queue) == [b] and home.syncer.processing == {a.key: a}


def taker(home):
    got = []
    t = threading.Thread(target=lambda: got.append(home.syncer.take()), daemon=True)
    t.start()
    return got, t


def test_take_waits_for_queue(home):
    got, t = taker(home)
    time.sleep(0.05)
    assert got == []
    with home.syncer.mutex1:
        home.syncer.queue.append(home.item(5))
        home.syncer.queue_ready.notify_all()
    t.join(2)
    assert got[0].seq == 5


def test_take_waits_for_flag_and_frees_mutex(home):
    """При установленном флаге загрузчик ждёт уведомления и освобождает Мьютекс1."""
    home.syncer.queue.append(home.item(1))
    home.syncer.refill_waiting.set()
    got, t = taker(home)
    time.sleep(0.05)
    assert got == [] and home.syncer.mutex1.acquire(timeout=1)
    home.syncer.refill_waiting.clear()
    home.syncer.queue_ready.notify_all()
    home.syncer.mutex1.release()
    t.join(2)
    assert got[0].seq == 1


def test_take_waits_while_server_is_down(home):
    home.syncer.queue.append(home.item(1))
    home.server.down.set()
    got, t = taker(home)
    time.sleep(0.05)
    assert got == [] and len(home.syncer.queue) == 1
    home.fake.set(DISK, DISK_OK)
    home.syncer.probe()
    t.join(2)
    assert got[0].seq == 1


def test_take_returns_none_on_stop(home):
    got, t = taker(home)
    home.syncer.stop()
    t.join(2)
    assert got == [None]


def test_not_more_than_download_connections(tmp_path):
    """Одновременно качается не больше DOWNLOAD_CONNECTIONS сегментов, сколько бы записей ни было."""
    home = Home(tmp_path, download_connections=3, queue_min=1)
    active, peak, lock = 0, 0, threading.Lock()

    def serve(request):
        nonlocal active, peak
        with lock:
            active, peak = active + 1, max(peak, active + 1)
        time.sleep(0.02)
        with lock:
            active -= 1
        return httpx.Response(200, content=b'x')
    items = [home.item(n, rid=rid) for rid in (57, 58, 59, 60) for n in range(4)]
    for it in items:
        home.fake.set(f'GET {it.url}', serve)
    home.syncer.queue.extend(items)
    home.syncer.start()
    assert wait(lambda: len(home.syncer.downloaded) == 16)
    home.syncer.stop()
    home.syncer.join(5)
    assert 1 < peak <= 3 and not home.syncer.processing


def test_two_threads_write_to_one_folder(home, monkeypatch):
    """Два потока пишут разные сегменты одной дорожки: не вызывают mkdir и не ждут блокировки папки."""
    gate, both = threading.Event(), []

    def serve(request):
        both.append(1)
        assert gate.wait(5)
        return httpx.Response(200, content=b'x')
    items = [home.start(home.item(n)) for n in (1, 2)]
    for it in items:
        home.fake.set(f'GET {it.url}', serve)
    monkeypatch.setattr(Path, 'mkdir', lambda *a, **kw: pytest.fail('mkdir из загрузчика'))
    threads = [threading.Thread(target=home.syncer.download_item, args=(it,)) for it in items]
    for t in threads:
        t.start()
    assert wait(lambda: len(both) == 2)
    gate.set()
    for t in threads:
        t.join(5)
    assert all(it.path.read_bytes() == b'x' for it in items)


# ================================================================== скачивание сегмента

def get(home, item, *answers):
    home.fake.set(f'GET {item.url}', list(answers))


def gets(home, item):
    return home.fake.count(f'GET {item.url}')


def test_saved_segment(home):
    item = home.start(home.item())
    get(home, item, (200, b'12345'))
    home.syncer.download_item(item)
    assert item.path.read_bytes() == b'12345' and not item.path.with_name('42.m4s.part').exists()
    assert home.syncer.downloaded == {item.key: True} and home.syncer.processing == {}
    assert home.fake.calls[0][2].headers['Authorization'] == 'Bearer token'


def test_existing_file_is_not_downloaded(home):
    item = home.start(home.item())
    item.path.write_bytes('готово'.encode())
    home.syncer.download_item(item)
    assert home.fake.calls == [] and item.key in home.syncer.downloaded and home.syncer.processing == {}


def test_part_is_continued_with_range(home):
    item = home.start(home.item())
    item.path.with_name('42.m4s.part').write_bytes(b'123')
    get(home, item, (206, b'45'))
    home.syncer.download_item(item)
    assert home.fake.calls[0][2].headers['Range'] == 'bytes=3-' and item.path.read_bytes() == b'12345'


def test_200_to_range_rewrites_part(home):
    item = home.start(home.item())
    item.path.with_name('42.m4s.part').write_bytes(b'123')
    get(home, item, (200, b'abcde'))
    home.syncer.download_item(item)
    assert item.path.read_bytes() == b'abcde'


def test_416_means_complete(home):
    item = home.start(home.item())
    item.path.with_name('42.m4s.part').write_bytes(b'12345')
    get(home, item, (416, b''))
    home.syncer.download_item(item)
    assert item.path.read_bytes() == b'12345' and item.key in home.syncer.downloaded


class Broken(httpx.SyncByteStream):
    """Часть данных, потом обрыв."""

    def __init__(self, data, error):
        self.data, self.error = data, error

    def __iter__(self):
        if self.data:
            yield self.data
        raise self.error


@pytest.mark.parametrize('error', [httpx.ReadTimeout('тишина'), httpx.ReadError('обрыв'), httpx.RemoteProtocolError('x')])
def test_break_in_the_middle_continues_from_same_byte(home, error):
    item = home.start(home.item())
    get(home, item, httpx.Response(200, stream=Broken(b'123', error)), (206, b'45'))
    home.syncer.download_item(item)
    assert [c[2].headers.get('Range') for c in home.fake.calls] == [None, 'bytes=3-']
    assert item.path.read_bytes() == b'12345' and home.problems.list() == [] and not home.server.down.is_set()


def test_timeout_setting_is_used(tmp_path, monkeypatch):
    home = Home(tmp_path, segment_timeout=7)
    item = home.start(home.item())
    seen = []
    real = home.server.stream
    monkeypatch.setattr(home.server, 'stream', lambda path, headers, timeout=None: seen.append(timeout) or real(path, headers, timeout))
    get(home, item, (200, b'x'))
    home.syncer.download_item(item)
    assert seen == [7]
    # Срок — на ожидание очередной порции данных, а не на весь сегмент: медленная, но идущая загрузка не прерывается.
    assert home.fake.calls[0][2].extensions['timeout']['read'] == 7


@pytest.mark.parametrize('failure', [(500, b''), (502, b''), (403, b''), httpx.ReadTimeout('тишина')])
def test_failure_below_limit_is_repeated_at_once(home, failure):
    item = home.start(home.item())
    get(home, item, failure, failure, (200, b'ok'))
    home.syncer.download_item(item)
    assert gets(home, item) == 3 and item.path.read_bytes() == b'ok' and home.problems.list() == []


def test_attempts_setting(tmp_path):
    home = Home(tmp_path, segment_attempts=2)
    item = home.start(home.item())
    get(home, item, (500, b''))
    home.fake.set(f'HEAD {item.url}', (200, None))
    home.syncer.download_item(item)
    assert gets(home, item) == 2


def test_unsaved_segment_is_not_marked(home):
    """Сегмент не удалось сохранить на диск: не попадает в ЛистСкач, на странице красная строка."""
    item = home.start(home.item())
    shutil.rmtree(item.path.parent)
    get(home, item, (200, b'x'))
    home.fake.set(f'HEAD {item.url}', (200, None))
    home.syncer.download_item(item)
    assert home.syncer.downloaded == {} and home.syncer.processing == {}
    assert home.problems.list() == ['Сегмент не скачался: запись test_twitch, сегмент 42']


def test_server_down_keeps_item_and_continues(home):
    """Сервер недоступен: сегмент остаётся в Обработке, после восстановления продолжается с .part."""
    item = home.start(home.item())
    item.path.with_name('42.m4s.part').write_bytes(b'123')
    get(home, item, DOWN, (206, b'45'))
    home.fake.set(DISK, DISK_OK)
    t = threading.Thread(target=home.syncer.download_item, args=(item,))
    t.start()
    assert wait(home.server.down.is_set)
    assert item.key in home.syncer.processing and home.problems.list() == ['Сервер недоступен']
    assert home.syncer.probe()
    t.join(5)
    assert item.path.read_bytes() == b'12345' and home.problems.list() == []


def test_counter_starts_again_after_server_returns(home):
    """Возврат к пункту 4 обнуляет счётчик неудачных попыток."""
    item = home.start(home.item())
    get(home, item, (500, b''), (500, b''), DOWN, (500, b''), (500, b''), (200, b'ok'))
    home.fake.set(DISK, DISK_OK)
    t = threading.Thread(target=home.syncer.download_item, args=(item,))
    t.start()
    assert wait(home.server.down.is_set)
    home.syncer.probe()
    t.join(5)
    assert item.path.read_bytes() == b'ok' and home.problems.list() == []


def test_ack_signal_on_batch(tmp_path):
    home = Home(tmp_path, ack_batch=3)
    for n in (1, 2, 3):
        item = home.start(home.item(n))
        get(home, item, (200, b'x'))
        assert not home.syncer.ack_event.is_set()
        home.syncer.download_item(item)
    assert home.syncer.ack_event.is_set()


def test_speed_is_total_of_last_five_seconds(home, monkeypatch):
    from cam_recorder_home import sync
    at = [100.0]
    monkeypatch.setattr(sync.time, 'monotonic', lambda: at[0])
    assert home.syncer.speed() == 0
    for rid, size in ((57, 1000), (58, 500)):
        item = home.start(home.item(1, rid=rid))
        get(home, item, (200, b'x' * size))
        home.syncer.download_item(item)
    assert home.syncer.speed() == 300
    at[0] += 6
    assert home.syncer.speed() == 0


# ================================================================== сегмент не скачался

def test_404_is_checked_without_red_row(home):
    """HEAD вернул 404 → Recorder удаляет строку, ключ уходит из Обработки. Красной строки нет."""
    item = home.start(home.item())
    get(home, item, (404, b''))
    home.fake.set(f'HEAD {item.url}', (404, None))
    seen = []
    home.fake.set(REMOVE, lambda r: seen.append(home.problems.list()) or httpx.Response(200, json=True))
    home.syncer.download_item(item)
    assert home.fake.names() == [f'GET {item.url}', f'HEAD {item.url}', REMOVE]
    assert home.fake.sent(REMOVE) == [key(42)] and seen == [[]]
    assert home.syncer.processing == {} and home.syncer.downloaded == {} and home.problems.list() == []


def test_exhausted_attempts_show_red_row(home):
    """Файл доступен: ключ уходит из Обработки, строка остаётся до успешного скачивания."""
    item = home.start(home.item())
    get(home, item, (500, b''))
    home.fake.set(f'HEAD {item.url}', (200, None))
    home.syncer.download_item(item)
    assert home.problems.list() == ['Сегмент не скачался: запись test_twitch, сегмент 42']
    assert home.syncer.processing == {} and home.fake.count(REMOVE) == 0
    home.start(item)
    get(home, item, (200, b'x'))
    home.syncer.download_item(item)
    assert home.problems.list() == []


def test_other_segment_does_not_clear_red_row(home):
    """Строка своя у каждой записи; удачи других сегментов её не гасят."""
    bad = home.start(home.item(42))
    get(home, bad, (500, b''))
    home.fake.set(f'HEAD {bad.url}', (200, None))
    home.syncer.download_item(bad)
    for other in (home.item(43), home.item(42, rid=58), home.item(42, track='audio')):
        home.start(other)
        get(home, other, (200, b'x'))
        home.syncer.download_item(other)
    assert len(home.problems.list()) == 1


def test_red_rows_of_different_records(home):
    for rid in (57, 58):
        item = home.start(home.item(rid=rid, streamer=f'стример {rid}'))
        get(home, item, (500, b''))
        home.fake.set(f'HEAD {item.url}', (200, None))
        home.syncer.download_item(item)
    assert sorted(home.problems.list()) == [f'Сегмент не скачался: запись стример {r}, сегмент 42' for r in (57, 58)]


@pytest.mark.parametrize('body', [True, False])
def test_removed_row_clears_red_row(home, body):
    """Повторный 200 с телом false тоже завершает обработку ключа. Красная строка сегмента гаснет."""
    item = home.start(home.item())
    get(home, item, (500, b''))
    home.fake.set(f'HEAD {item.url}', (404, None))
    home.fake.set(REMOVE, (200, body))
    home.syncer.download_item(item)
    assert home.syncer.processing == {} and home.problems.list() == []


def test_removed_row_keeps_red_row_of_another_segment(home):
    bad = home.start(home.item(1))
    get(home, bad, (500, b''))
    home.fake.set(f'HEAD {bad.url}', (200, None))
    home.syncer.download_item(bad)
    gone = home.start(home.item(2))
    get(home, gone, (404, b''))
    home.fake.set(f'HEAD {gone.url}', (404, None))
    home.fake.set(REMOVE, (200, True))
    home.syncer.download_item(gone)
    assert home.problems.list() == ['Сегмент не скачался: запись test_twitch, сегмент 1']


@pytest.mark.parametrize('reply', [(422, {'detail': 'x'}), (500, ''), (503, ''), DOWN])
def test_lost_or_other_answer_releases_the_key(home, reply):
    """Ответ потерялся или пришёл другой: ключ уходит из Обработки, сегмент снова придёт при пополнении."""
    item = home.start(home.item())
    get(home, item, (404, b''))
    home.fake.set(f'HEAD {item.url}', (404, None))
    home.fake.set(REMOVE, reply)
    home.syncer.download_item(item)
    assert home.syncer.processing == {} and home.syncer.downloaded == {}


def test_head_without_answer_keeps_key_until_server_returns(home):
    """Caddy не ответил на HEAD. Ключ остаётся в Обработке до восстановления связи, потом скачивание с пункта 4."""
    item = home.start(home.item())
    get(home, item, (404, b''), (200, b'x'))
    home.fake.set(f'HEAD {item.url}', DOWN)
    home.fake.set(DISK, DISK_OK)
    t = threading.Thread(target=home.syncer.download_item, args=(item,))
    t.start()
    assert wait(home.server.down.is_set)
    assert item.key in home.syncer.processing
    home.syncer.probe()
    t.join(5)
    assert item.path.read_bytes() == b'x' and home.syncer.processing == {}


@pytest.mark.parametrize('status', [502, 503, 401])
def test_strange_head_answer_releases_the_key(home, status):
    item = home.start(home.item())
    get(home, item, (404, b''))
    home.fake.set(f'HEAD {item.url}', (status, None))
    home.syncer.download_item(item)
    assert home.syncer.processing == {} and home.fake.count(REMOVE) == 0 and not home.server.down.is_set()


def test_crash_in_downloader_releases_the_key(tmp_path, monkeypatch):
    home = Home(tmp_path, download_connections=1)
    monkeypatch.setattr(home.syncer, 'download_item', lambda item: (_ for _ in ()).throw(RuntimeError('сбой')))
    home.syncer.queue.append(home.item(1))
    home.fake.set(QUEUE, answer())
    home.syncer.start()
    assert wait(lambda: not home.syncer.queue and not home.syncer.processing)
    home.syncer.stop()
    home.syncer.join(5)


# ================================================================== отметка скачанных

def test_ack_sends_all_and_removes_only_sent(home):
    home.syncer.downloaded = {(57, 'video', 1): True, (57, 'audio', 1): True}

    def reply(request):
        home.syncer.downloaded[(57, 'video', 2)] = True      # скачался, пока шёл запрос
        return httpx.Response(200, json={'updated': 2})
    home.fake.set(DOWNLOADED, reply)
    home.syncer.send_downloaded()
    assert home.fake.sent(DOWNLOADED) == [{'segments': [key(1), key(1, track='audio')]}]
    assert home.syncer.downloaded == {(57, 'video', 2): True}


def test_nothing_to_ack(home):
    home.syncer.send_downloaded()
    assert home.fake.calls == []


@pytest.mark.parametrize('reply', [(500, ''), (502, ''), (503, '')])
def test_server_errors_keep_keys(home, reply):
    home.syncer.downloaded = {(57, 'video', 1): True}
    home.fake.set(DOWNLOADED, reply)
    home.syncer.send_downloaded()
    assert len(home.syncer.downloaded) == 1 and not home.server.down.is_set()


def test_no_answer_keeps_keys_and_marks_down(home):
    home.syncer.downloaded = {(57, 'video', 1): True}
    home.fake.set(DOWNLOADED, [DOWN, (200, {'updated': 1})])
    home.fake.set(DISK, DISK_OK)
    home.syncer.send_downloaded()
    assert len(home.syncer.downloaded) == 1 and home.server.down.is_set()
    home.syncer.send_downloaded()                            # на паузе
    assert home.fake.count(DOWNLOADED) == 1
    home.syncer.probe()
    home.syncer.send_downloaded()
    assert home.syncer.downloaded == {}


def test_two_acks_never_run_together(home):
    home.syncer.downloaded = {(57, 'video', 1): True}
    inner = []
    home.fake.set(DOWNLOADED, lambda r: inner.append(home.syncer.send_downloaded()) or httpx.Response(200, json={'updated': 1}))
    home.syncer.send_downloaded()
    assert home.fake.count(DOWNLOADED) == 1 and inner == [0]


def test_ack_keys_are_taken_under_mutex2(home):
    held = []

    class Watched(dict):
        def __iter__(self):
            held.append(home.syncer.mutex2.locked())
            return super().__iter__()
    home.syncer.downloaded = Watched({(57, 'video', 1): True})
    home.fake.set(DOWNLOADED, (200, {'updated': 1}))
    home.syncer.send_downloaded()
    assert held and all(held)


def run_ack_loop(home, seconds=None, until=None):
    t = threading.Thread(target=home.syncer._ack_loop, daemon=True)
    t.start()
    if until:
        assert wait(until)
    if seconds:
        time.sleep(seconds)
    home.syncer.stop()
    t.join(3)


def test_ack_goes_at_once_by_signal(tmp_path):
    home = Home(tmp_path, ack_interval=100)
    home.fake.set(DOWNLOADED, (200, {'updated': 1}))
    home.syncer.downloaded = {(57, 'video', 1): True}
    home.syncer.ack_event.set()
    run_ack_loop(home, until=lambda: home.fake.count(DOWNLOADED) == 1)


def test_ack_goes_by_timer(tmp_path):
    home = Home(tmp_path, ack_interval=0.05)
    home.fake.set(DOWNLOADED, (200, {'updated': 1}))
    home.syncer.downloaded = {(57, 'video', 1): True}
    run_ack_loop(home, until=lambda: home.fake.count(DOWNLOADED) == 1)


# ================================================================== сервер недоступен

def test_one_red_row_and_no_requests_while_down(home):
    home.server.mark_down()
    home.server.mark_down()
    home.syncer.refill()
    home.syncer.downloaded = {(57, 'video', 1): True}
    home.syncer.send_downloaded()
    assert home.problems.list() == ['Сервер недоступен'] and home.fake.calls == []


@pytest.mark.parametrize('error', [httpx.ConnectError('x'), httpx.ConnectTimeout('x'), httpx.ReadTimeout('x'), httpx.ReadError('x')])
def test_any_request_without_answer_marks_down(home, error):
    home.fake.set(QUEUE, error)
    home.syncer.refill()
    assert home.server.down.is_set() and home.problems.list() == ['Сервер недоступен']


def test_probe_is_one_request_per_interval(tmp_path):
    home = Home(tmp_path, server_probe_interval=0.05)
    home.fake.set(DISK, DOWN)
    home.server.mark_down()
    t = threading.Thread(target=home.syncer._probe_loop, daemon=True)
    t.start()
    time.sleep(0.23)
    home.syncer.stop()
    t.join(2)
    assert set(home.fake.names()) == {DISK} and 3 <= home.fake.count(DISK) <= 6 and home.server.down.is_set()


def test_no_probe_while_server_is_fine(tmp_path):
    home = Home(tmp_path, server_probe_interval=0.02)
    t = threading.Thread(target=home.syncer._probe_loop, daemon=True)
    t.start()
    time.sleep(0.1)
    home.syncer.stop()
    t.join(2)
    assert home.fake.calls == []


def test_server_returned(home):
    """Строка гаснет, скачивание продолжается без потери Очереди и ЛистСкач."""
    home.syncer.queue.append(home.item(1))
    home.syncer.downloaded = {(57, 'video', 9): True}
    home.server.mark_down()
    home.fake.set(DISK, DISK_OK)
    assert home.syncer.probe()
    assert not home.server.down.is_set() and home.problems.list() == []
    assert len(home.syncer.queue) == 1 and len(home.syncer.downloaded) == 1


def test_answer_with_error_means_server_is_reachable(home):
    home.server.mark_down()
    home.fake.set(DISK, (502, ''))
    home.syncer.probe()
    assert not home.server.down.is_set() and home.problems.list() == []


def test_wrong_token_after_return(home):
    home.server.mark_down()
    home.fake.set(DISK, (401, {}))
    home.syncer.probe()
    assert not home.server.down.is_set()
    assert home.problems.list() == ['Сервер не принял токен: проверьте API_TOKEN в home.env']


def test_404_of_segment_and_503_of_recorder_do_not_mark_down(home):
    item = home.start(home.item())
    get(home, item, (404, b''))
    home.fake.set(f'HEAD {item.url}', (404, None))
    home.fake.set(REMOVE, (200, True))
    home.syncer.download_item(item)
    home.fake.set(QUEUE, (503, ''))
    home.syncer.refill()
    assert not home.server.down.is_set() and home.problems.list() == []


def test_files_and_api_use_different_pools(home):
    """Первый пул — только файлы сегментов, второй — всё остальное."""
    sizes = []
    real = home.server._make
    home.server._make = lambda connections: sizes.append(connections) or real(connections)
    item = home.start(home.item())
    get(home, item, (200, b'x'))
    home.syncer.download_item(item)
    home.fake.set(QUEUE, answer())
    home.syncer.refill()
    assert sizes == [20, 10] and home.server.files() is not home.server.client()


def test_timers(tmp_path, monkeypatch):
    """Проверка пополнения — раз в QUEUE_REFILL_INTERVAL, сбой запуска не останавливает поток."""
    home = Home(tmp_path, queue_refill_interval=0.03)
    runs = []

    def refill():
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError('сбой')
    monkeypatch.setattr(home.syncer, 'refill', refill)
    t = threading.Thread(target=home.syncer._refill_loop, daemon=True)
    t.start()
    time.sleep(0.2)
    home.syncer.stop()
    t.join(2)
    assert 3 <= len(runs) <= 8


def test_cert_mismatch_is_shown(home, monkeypatch):
    from cam_recorder_home.server import CertMismatch
    monkeypatch.setattr(home.server, 'client', lambda: (_ for _ in ()).throw(CertMismatch('x')))
    home.syncer.refill()
    assert home.problems.list() == ['Сертификат сервера не подходит, скопируйте новый root.crt']
    assert not home.server.down.is_set()


def test_ssl_context_trusts_only_root_crt(tmp_path, monkeypatch):
    import ssl

    from cam_recorder_home.server import _ssl_context
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    def create(*, cafile):
        assert cafile == str(tmp_path / 'root.crt')
        return context
    monkeypatch.setattr(ssl, 'create_default_context', create)
    assert _ssl_context(tmp_path / 'root.crt') is context
