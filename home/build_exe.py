"""Сборка программы домашнего ПК (ADR-07, ADR-08): папка dist/cam-recorder-home/ со всем нужным.

python home/build_exe.py

В папке: cam-recorder-home.exe (вместе с Python), ffmpeg.exe, home.env. Туда же положить root.crt с сервера.
"""
import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
OUT = HERE / 'dist' / 'cam-recorder-home'


def git_revision() -> str:
    git = ['git', '--no-optional-locks', '-C', str(HERE)]
    try:
        commit = subprocess.check_output(
            [*git, 'rev-parse', 'HEAD'], text=True, stderr=subprocess.DEVNULL).strip()
        changes = subprocess.check_output(
            [*git, 'status', '--porcelain', '--untracked-files=normal'], stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        raise SystemExit('Для сборки из архива Git передайте хеш коммита через --revision.') from None
    return commit + ('-dirty' if changes else '')


def main():
    parser = argparse.ArgumentParser(description='Сборка cam-recorder-home.exe')
    parser.add_argument('--revision', help='хеш коммита для сборки из архива Git')
    args = parser.parse_args()
    source_revision = args.revision if args.revision is not None else git_revision()
    if not re.fullmatch(r'(?:[a-f0-9]{8}|[a-f0-9]{40}|[a-f0-9]{64})(?:-dirty)?', source_revision):
        parser.error('Укажите первые 8 символов или полный хеш Git-коммита.')

    revision = source_revision[:8] + ('-dirty' if source_revision.endswith('-dirty') else '')

    separator = ';' if sys.platform == 'win32' else ':'
    static = HERE / 'cam_recorder_home' / 'static'
    with TemporaryDirectory(prefix='cam-recorder-home-build-') as scratch:
        metadata = Path(scratch) / 'build_revision.txt'
        metadata.write_text(revision + '\n', encoding='ascii')
        subprocess.run([
            sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean', '--onefile', '--noconsole',
            '--name', 'cam-recorder-home',
            '--distpath', str(OUT), '--workpath', str(HERE / 'build'), '--specpath', str(HERE / 'build'),
            '--add-data', f'{static}{separator}cam_recorder_home/static',
            '--add-data', f'{metadata}{separator}cam_recorder_home',
            '--collect-submodules', 'uvicorn',
            '--hidden-import', 'pystray._win32',
            str(HERE / 'run_home.py'),
        ], check=True, cwd=HERE)

    import imageio_ffmpeg
    shutil.copy(imageio_ffmpeg.get_ffmpeg_exe(), OUT / 'ffmpeg.exe')
    env = OUT / 'home.env'
    if not env.exists():
        shutil.copy(HERE / 'home.env.example', env)
    print(f'Готово: {OUT}')
    print(f'Версия Home {revision}')
    print('Заполните home.env (SERVER_URL, API_TOKEN) и положите рядом root.crt с сервера.')


if __name__ == '__main__':
    main()
