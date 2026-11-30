"""Куки канала в формате Netscape cookies.txt (BR-24, BR-25)."""
import time
from pathlib import Path


class CookiesFormatError(ValueError):
    pass


def latest_expiry(text: str) -> int | None:
    """Самая поздняя дата окончания среди кук, Unix-время. Куки на время сеанса (0) не учитываются.

    None — дат нет совсем: такие куки не протухают.
    """
    latest = None
    rows = 0
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('#HttpOnly_'):
            line = line[len('#HttpOnly_'):]
        elif not line or line.startswith('#'):
            continue
        parts = line.split('\t')
        if len(parts) < 7:
            continue
        rows += 1
        try:
            expiry = int(float(parts[4]))
        except ValueError:
            continue
        if expiry > 0 and (latest is None or expiry > latest):
            latest = expiry
    if rows == 0:
        raise CookiesFormatError('в файле нет ни одной куки в формате cookies.txt')
    return latest


def is_expired(path: Path, at: float | None = None) -> bool:
    expiry = latest_expiry(path.read_text(encoding='utf-8', errors='replace'))
    return expiry is not None and expiry <= (at if at is not None else time.time())
