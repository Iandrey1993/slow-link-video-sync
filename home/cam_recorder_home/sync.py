"""Скачивание: общая очередь сегментов на постоянном пуле соединений (ADR-11).

Потоки:
- пополнение очереди — раз в QUEUE_REFILL_INTERVAL, когда в Очереди меньше QUEUE_MIN;
- скачивание — DOWNLOAD_CONNECTIONS потоков, по одному на соединение первого пула;
- отметка скачанных — когда в ЛистСкач ACK_BATCH сегментов и раз в ACK_INTERVAL;
- проверка сервера — пока сервер недоступен, раз в SERVER_PROBE_INTERVAL.

Папки дорожек создаёт пополнение. Загрузчики пишут по готовым путям и папки не блокируют: сборка (build.py) и скачивание
друг друга не ждут, общего у них только диск.
"""
import collections
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from . import problems as P
from .config import Config
from .paths import work_dir
from .server import ApiUnavailable, CertMismatch, NotConfigured, Server, ServerError, ServerUnavailable

log = logging.getLogger(__name__)

SERVER_ERRORS = (ServerUnavailable, CertMismatch, ServerError)
SPEED_WINDOW = 5            # скорость скачивания — средняя за последние 5 секунд


@dataclass(frozen=True)
class Item:
    """Сегмент из очереди сервера: адрес в Caddy и готовый путь на ПК."""
    record_id: int
    track: str
    seq: int
    ext: str
    url: str
    path: Path
    streamer: str

    @property
    def key(self) -> tuple:
        return self.record_id, self.track, self.seq


def key_dict(key: tuple) -> dict:
    return {'record_id': key[0], 'track': key[1], 'seq': key[2]}


def server_problem(problems: P.Problems, server: Server, e: Exception):
    """Красная строка о сбое запроса. Сервер в сети, но API временно не работает или ответил ошибкой — строки нет."""
    if isinstance(e, NotConfigured):
        problems.set(P.SETTINGS, str(e))
    elif isinstance(e, CertMismatch):
        problems.set(P.CERT)
        server.reset()
    elif isinstance(e, ServerError) and e.status == 401:
        problems.set(P.TOKEN)


def server_ok(problems: P.Problems):
    problems.clear(P.SERVER, P.CERT, P.TOKEN, P.SETTINGS)


class Syncer(threading.Thread):
    def __init__(self, cfg: Config, server: Server, problems: P.Problems):
        super().__init__(name='sync', daemon=True)
        self.cfg = cfg
        self.server = server
        self.problems = problems
        self.stop_event = threading.Event()
        self.ack_event = threading.Event()
        # Общие данные (README программы, «Синхронизация»)
        self.queue: collections.deque[Item] = collections.deque()      # Очередь
        self.processing: dict[tuple, Item] = {}                         # Обработка
        self.downloaded: dict[tuple, bool] = {}                         # ЛистСкач
        self.mutex1 = threading.Lock()
        self.mutex2 = threading.Lock()
        self.queue_ready = threading.Condition(self.mutex1)
        self.refill_waiting = threading.Event()     # флаг «пополнение ждёт доступа»
        self.refill_lock = threading.Lock()         # идёт пополнение или сохраняется новая папка
        self.failed_segment: dict[int, tuple] = {}  # запись → сегмент, о котором красная строка
        self._ack_lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._speed_lock = threading.Lock()
        self._speed: collections.deque = collections.deque()
        server.on_down = lambda: problems.set(P.SERVER)

    # ------------------------------------------------------------------ запуск и остановка

    def run(self):
        self._spawn('refill', self._refill_loop)
        for n in range(max(1, self.cfg.download_connections)):
            self._spawn(f'download-{n + 1}', self._download_loop)
        self._spawn('ack', self._ack_loop)
        self._spawn('probe', self._probe_loop)
        self.stop_event.wait()
        for t in self._threads:
            t.join(timeout=10)

    def _spawn(self, name: str, target):
        t = threading.Thread(target=target, name=name, daemon=True)
        self._threads.append(t)
        t.start()

    def stop(self):
        self.stop_event.set()
        self.ack_event.set()
        self._wake_downloaders()

    def _wake_downloaders(self):
        with self.mutex1:
            self.queue_ready.notify_all()

    def _problem(self, e: Exception):
        server_problem(self.problems, self.server, e)

    # ------------------------------------------------------------------ сервер недоступен

    def _probe_loop(self):
        """Пока стоит флаг «сервер недоступен» — один проверочный запрос раз в SERVER_PROBE_INTERVAL."""
        while not self.stop_event.wait(self.cfg.server_probe_interval):
            if self.server.down.is_set():
                try:
                    self.probe()
                except Exception:
                    log.exception('проверка сервера упала')

    def probe(self) -> bool:
        """Проверочный запрос. Сервер ответил — флаг снят, работа продолжается."""
        try:
            self.server.json('GET', '/v1/disk', probe=True)
        except SERVER_ERRORS as e:
            if isinstance(e, ServerUnavailable) and not isinstance(e, ApiUnavailable):
                return False
            self.server.down.clear()
            server_ok(self.problems)
            self._problem(e)
        else:
            self.server.down.clear()
            server_ok(self.problems)
        self._wake_downloaders()
        return True

    def _wait_server(self):
        while self.server.down.is_set() and not self.stop_event.is_set():
            self.stop_event.wait(0.1)

    # ------------------------------------------------------------------ пополнение очереди

    def _refill_loop(self):
        while not self.stop_event.is_set():
            try:
                self.refill()
            except Exception:
                log.exception('пополнение очереди упало')
            self.stop_event.wait(self.cfg.queue_refill_interval)

    def refill(self):
        """Один запуск пополнения. Пока сохраняется новая папка скачивания, запуск не начинается."""
        if not self.refill_lock.acquire(blocking=False):
            return
        try:
            self._refill()
        finally:
            self.refill_lock.release()

    def _refill(self):
        download_dir = self.cfg.download_dir
        if not download_dir:
            self.problems.set(P.FOLDER)
            return
        self.problems.clear(P.FOLDER)
        if self.server.down.is_set() or len(self.queue) >= self.cfg.queue_min:
            return
        exclude = self._taken_keys()
        try:
            data = self.server.json('POST', '/v1/segments/queue',
                                    json={'exclude': [key_dict(k) for k in exclude], 'limit': self.cfg.queue_batch})
        except SERVER_ERRORS as e:
            self._problem(e)
            return
        server_ok(self.problems)
        items = self._items(download_dir, data)
        if items:
            with self.mutex1:
                self.queue.extend(items)
                self.queue_ready.notify_all()

    def _taken_keys(self) -> list[tuple]:
        """Ключи из Очереди, Обработки и ЛистСкач. Пока флаг стоит, загрузчики новых заданий не берут."""
        self.refill_waiting.set()
        with self.mutex1:
            try:
                with self.mutex2:
                    return [it.key for it in self.queue] + list(self.processing) + list(self.downloaded)
            finally:
                self.refill_waiting.clear()
                self.queue_ready.notify_all()

    def _items(self, download_dir: Path, data: dict) -> list[Item]:
        """Элементы Очереди по ответу Recorder. Папка дорожки проверяется один раз на порцию."""
        records = {r['id']: r for r in data.get('records', [])}
        folders: dict[tuple, Path | None] = {}
        items = []
        for s in data.get('segments', []):
            rec, track = records.get(s['record_id']), s['track']
            if rec is None:
                continue
            if (rec['id'], track) not in folders:
                folders[rec['id'], track] = self._track_folder(download_dir, rec, track)
            folder = folders[rec['id'], track]
            if folder is None:
                continue
            name = f'{s["seq"]}.{s["ext"]}'
            items.append(Item(rec['id'], track, s['seq'], s['ext'], f'/v1/segments/{rec["id"]}/{track}/{name}',
                              folder / name, rec['streamer']))
        return items

    def _track_folder(self, download_dir: Path, rec: dict, track: str) -> Path | None:
        """Папка дорожки, созданная при необходимости. None — не открылась: задания дорожки ждут следующего пополнения."""
        of = (rec['id'], track)
        try:
            folder = work_dir(download_dir, rec['streamer_temp_path_id'], rec['id']) / track
            if not folder.is_dir():
                folder.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError) as e:
            log.error('папка дорожки %s записи %s: %s', track, rec['id'], e)
            self.problems.set(P.DOWNLOAD, f'запись {rec["streamer"]}, папка дорожки {track} недоступна', of=of)
            return None
        self.problems.clear_of(P.DOWNLOAD, of)
        return folder

    # ------------------------------------------------------------------ скачивание сегментов

    def take(self) -> Item | None:
        """Первое задание Очереди — в Обработку. Ждёт, пока пополнение собирает ключи, Очередь пуста или сервер
        недоступен. None — программа останавливается."""
        with self.mutex1:
            while not self.stop_event.is_set():
                if self.queue and not self.refill_waiting.is_set() and not self.server.down.is_set():
                    item = self.queue.popleft()
                    self.processing[item.key] = item
                    return item
                self.queue_ready.wait(1)
        return None

    def _download_loop(self):
        while (item := self.take()) is not None:
            try:
                self.download_item(item)
            except Exception:
                log.exception('скачивание сегмента %s упало', item.url)
                self._release(item)

    def download_item(self, item: Item):
        """Один сегмент, уже взятый в Обработку (functions/download-segments.md)."""
        while not self.stop_event.is_set():
            self._wait_server()
            if self.stop_event.is_set():
                return
            if item.path.exists():
                self._saved(item)
                return
            result = self._attempts(item)
            if result == 'ok':
                self._saved(item)
                return
            if result in ('missing', 'error') and self.segment_failed(item, not_found=result == 'missing'):
                return
            # Сервер недоступен: сегмент остаётся в Обработке, после восстановления — снова с проверки файла.

    def _attempts(self, item: Item) -> str:
        """До SEGMENT_ATTEMPTS неудач подряд: 'ok', 'missing' (404), 'offline' или 'error' — попытки закончились."""
        failures = 0
        while not self.stop_event.is_set():
            result = self._download(item)
            if result != 'error':
                return result
            failures += 1
            if failures >= self.cfg.segment_attempts:
                return 'error'
        return 'offline'

    def _download(self, item: Item) -> str:
        """Одна попытка, с докачкой `.part`. Прерывается, если за SEGMENT_TIMEOUT не пришло ни одной порции данных."""
        part = item.path.with_name(item.path.name + '.part')
        try:
            offset = part.stat().st_size if part.exists() else 0
            headers = {'Range': f'bytes={offset}-'} if offset else {}
            with self.server.stream(item.url, headers, timeout=self.cfg.segment_timeout) as r:
                if r.status_code == 404:
                    part.unlink(missing_ok=True)
                    return 'missing'
                if r.status_code == 416 and offset:         # докачивать нечего — сегмент целый
                    part.replace(item.path)
                    return 'ok'
                if r.status_code not in (200, 206):
                    if r.status_code == 401:
                        self.problems.set(P.TOKEN)
                    return 'error'
                with open(part, 'ab' if r.status_code == 206 else 'wb') as f:
                    # Порции пишутся сразу, как пришли: при обрыве на диске остаётся всё полученное.
                    for chunk in r.iter_bytes():
                        f.write(chunk)
                        self._count(len(chunk))
            part.replace(item.path)
            return 'ok'
        except (CertMismatch, NotConfigured) as e:
            self._problem(e)
            return 'error'
        except ServerUnavailable:
            return 'offline'
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            log.error('сервер не отвечает %s: %s', item.url, e)
            self.server.mark_down()
            return 'offline'
        except OSError as e:
            log.error('не удалось сохранить %s: %s', item.path, e)
            return 'error'
        except Exception as e:
            log.error('попытка скачать сегмент не удалась %s: %s', item.url, e)
            return 'error'

    def _saved(self, item: Item):
        """Готовый файл лежит на ПК: ключ — в ЛистСкач и из Обработки."""
        with self.mutex2:
            self.downloaded[item.key] = True
            self.processing.pop(item.key, None)
            count = len(self.downloaded)
        self._clear_failed(item)
        if count >= self.cfg.ack_batch:
            self.ack_event.set()

    # ------------------------------------------------------------------ сегмент не скачался

    def segment_failed(self, item: Item, not_found: bool) -> bool:
        """functions/segment-failed.md. True — с сегментом решено, False — сервер не ответил, повторить после связи."""
        if not not_found:
            self.failed_segment[item.record_id] = item.key
            self.problems.set(P.SEGMENT, f'запись {item.streamer}, сегмент {item.seq}', of=item.record_id)
        try:
            status = self.server.head_status(item.url)
        except SERVER_ERRORS as e:
            self._problem(e)
            if isinstance(e, ServerUnavailable) and not isinstance(e, (ApiUnavailable, NotConfigured)):
                return False
            return self._release(item)
        if status != 404:
            return self._release(item)          # файл есть: сегмент вернётся со следующим пополнением
        try:
            self.server.json('POST', '/v1/segment/remove', json=key_dict(item.key))
        except SERVER_ERRORS as e:
            self._problem(e)
            return self._release(item)          # сегмент снова придёт при пополнении, обработка повторится
        self._release(item)
        self._clear_failed(item)
        return True

    def _release(self, item: Item) -> bool:
        with self.mutex2:
            self.processing.pop(item.key, None)
        return True

    def _clear_failed(self, item: Item):
        """Гаснет строка именно этого сегмента."""
        if self.failed_segment.get(item.record_id) == item.key:
            self.failed_segment.pop(item.record_id, None)
            self.problems.clear_of(P.SEGMENT, item.record_id)

    # ------------------------------------------------------------------ отметка скачанных

    def _ack_loop(self):
        while not self.stop_event.is_set():
            self.ack_event.wait(self.cfg.ack_interval)
            self.ack_event.clear()
            try:
                self.send_downloaded()
            except Exception:
                log.exception('отметка скачанных упала')

    def send_downloaded(self) -> int:
        """Отправляет всё из ЛистСкач, после ответа удаляет отправленное. Возвращает число отмеченных ключей."""
        if not self._ack_lock.acquire(blocking=False):
            return 0
        try:
            with self.mutex2:
                keys = list(self.downloaded)
            if not keys or self.server.down.is_set():
                return 0
            try:
                self.server.json('POST', '/v1/segments/downloaded', json={'segments': [key_dict(k) for k in keys]})
            except SERVER_ERRORS as e:
                self._problem(e)
                return 0
            with self.mutex2:
                for k in keys:
                    self.downloaded.pop(k, None)
            return len(keys)
        finally:
            self._ack_lock.release()

    # ------------------------------------------------------------------ скорость для страницы

    def _count(self, n: int):
        now = time.monotonic()
        with self._speed_lock:
            self._speed.append((now, n))
            while self._speed and self._speed[0][0] < now - SPEED_WINDOW:
                self._speed.popleft()

    def speed(self) -> int:
        """Скорость скачивания всех записей вместе, байт в секунду, средняя за последние 5 секунд."""
        now = time.monotonic()
        with self._speed_lock:
            return int(sum(n for t, n in self._speed if t >= now - SPEED_WINDOW) / SPEED_WINDOW)
