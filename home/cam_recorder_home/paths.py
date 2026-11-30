"""Рабочие папки на ПК: <DOWNLOAD_DIR>/.temp/<streamer_temp_path_id>/<record_id>/<дорожка>/ (BR-20)."""
import uuid
from pathlib import Path

TEMP = '.temp'


def work_dir(download_dir: Path, temp_path_id: str, record_id: int) -> Path:
    """Рабочая папка записи. Не UUID или не номер — ValueError: из чужих данных путь наружу не получится."""
    if not isinstance(record_id, int) or isinstance(record_id, bool):
        raise ValueError(f'номер записи: {record_id!r}')
    return Path(download_dir).absolute() / TEMP / str(uuid.UUID(temp_path_id)) / str(record_id)


def download_dir_of(folder: Path) -> Path:
    """Папка скачивания, внутри которой лежит рабочая папка записи."""
    return folder.parents[2]


def record_folders(download_dir: Path) -> list[Path]:
    """Папки записей в .temp. Недоступная папка скачивания — OSError."""
    if not download_dir.is_dir():
        raise FileNotFoundError(download_dir)
    root = download_dir / TEMP
    if not root.is_dir():
        return []
    return [r for s in root.iterdir() if s.is_dir() for r in s.iterdir() if r.name.isdigit() and r.is_dir()]
