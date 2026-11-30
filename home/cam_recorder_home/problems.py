"""Проблемы для красной строки на странице: показываются, пока не исчезнут (BR-19)."""
import threading

SERVER = 'server'
CERT = 'cert'
TOKEN = 'token'
SEGMENT = 'segment'
DOWNLOAD = 'download'
ASSEMBLE = 'assemble'
FOLDER = 'folder'
SETTINGS = 'settings'

TEXTS = {
    SERVER: 'Сервер недоступен',
    CERT: 'Сертификат сервера не подходит, скопируйте новый root.crt',
    TOKEN: 'Сервер не принял токен: проверьте API_TOKEN в home.env',
    SEGMENT: 'Сегмент не скачался',
    DOWNLOAD: 'Ошибка скачивания',
    ASSEMBLE: 'Сборка не удалась',
    FOLDER: 'Выберите папку для записей',
    SETTINGS: 'В home.env не задана настройка',
}


class Problems:
    def __init__(self):
        self._lock = threading.Lock()
        self._items: dict[str, str] = {}

    def set(self, key: str, detail: str | None = None, of: object = None):
        """of — чья проблема, например id записи или задания: у каждой своя строка (BR-19)."""
        with self._lock:
            self._items[self._key(key, of)] = TEXTS[key] + (f': {detail}' if detail else '')

    @staticmethod
    def _key(key: str, of: object) -> str:
        return key if of is None else f'{key}:{of}'

    def clear_of(self, key: str, of: object):
        with self._lock:
            self._items.pop(self._key(key, of), None)

    def clear(self, *keys: str):
        with self._lock:
            for k in keys:
                self._items.pop(k, None)

    def clear_all(self):
        with self._lock:
            self._items.clear()

    def list(self) -> list[str]:
        with self._lock:
            return list(self._items.values())
