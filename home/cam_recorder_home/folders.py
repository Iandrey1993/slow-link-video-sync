"""Смена папки для записей (README программы, «Смена папки»; BR-20)."""
from pathlib import Path

from .config import Config
from .paths import record_folders


def _refusal(cfg: Config, confirm: bool) -> tuple[int, dict] | None:
    """Почему прежнюю папку нельзя сменить, или None."""
    if cfg.download_dir is None:
        return None
    try:
        busy = bool(record_folders(cfg.download_dir))
    except OSError:
        return None if confirm else (409, {'code': 'FOLDER_UNAVAILABLE'})
    return (409, {'code': 'FOLDER_BUSY'}) if busy else None


def change_folder(cfg: Config, syncer, confirm: bool, pick) -> tuple[int, dict]:
    """Код и тело ответа. pick — окно «Выбор папки»: прежняя папка → выбранная или None."""
    def answer():
        return 200, {'download_dir': str(cfg.download_dir) if cfg.download_dir else None}

    refused = _refusal(cfg, confirm)
    if refused:
        return refused
    chosen = pick(cfg.download_dir)
    if not chosen:
        return answer()
    # Идущее пополнение заканчивается, новое до сохранения не начинается. Пока окно было открыто, могла начаться запись.
    with syncer.refill_lock:
        refused = _refusal(cfg, confirm)
        if refused:
            return refused
        cfg.set_download_dir(Path(chosen))
    return answer()
