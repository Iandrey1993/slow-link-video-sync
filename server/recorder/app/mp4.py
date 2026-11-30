"""Сравнение начальных файлов fMP4 без учёта времени создания и изменения (BR-17)."""
from collections.abc import Iterator

_LAYOUT = {
    b'moov': (b'mvhd', b'trak'),
    b'trak': (b'tkhd', b'mdia'),
    b'mdia': (b'mdhd', None),
}


def _boxes(data: bytearray, at: int, end: int, *, allow_trailing: bool = False) -> Iterator[tuple[bytes, int, int]]:
    """Тип блока и границы его содержимого. При allow_trailing остановиться на лишних байтах."""
    while at + 8 <= end:
        size, kind, head = int.from_bytes(data[at:at + 4], 'big'), bytes(data[at + 4:at + 8]), 8
        if size == 1:
            if at + 16 > end:
                break
            size, head = int.from_bytes(data[at + 8:at + 16], 'big'), 16
        elif size == 0:
            size = end - at
        if size < head or at + size > end:
            break
        yield kind, at + head, at + size
        at += size
    if at < end and not allow_trailing:
        raise ValueError('повреждённый блок MP4')


def _zero_times(data: bytearray, container: bytes, start: int, end: int) -> None:
    header, child = _LAYOUT[container]
    for kind, body, box_end in _boxes(data, start, end):
        if kind == header:
            if body == box_end or data[body] not in (0, 1):
                raise ValueError('неизвестная версия заголовка MP4')
            times_start = body + 4
            times_size = 8 if data[body] == 0 else 16
            if times_start + times_size > box_end:
                raise ValueError('неполные поля времени в заголовке MP4')
            data[times_start:times_start + times_size] = bytes(times_size)
        elif kind == child:
            _zero_times(data, kind, body, box_end)


def comparable(data: bytes) -> bytes | None:
    """Копия файла с нулевыми временами в mvhd, tkhd и mdhd. Без читаемого moov вернуть None."""
    result = bytearray(data)
    found = False
    try:
        for kind, start, end in _boxes(result, 0, len(result), allow_trailing=True):
            if kind == b'moov':
                _zero_times(result, kind, start, end)
                found = True
    except ValueError:
        return None
    return bytes(result) if found else None
