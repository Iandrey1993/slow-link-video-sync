"""Сервер целиком на этом ПК, без Docker и Caddy: адаптер ytdlp и recorder.

python server/run_local.py <папка данных>

Адаптер слушает 127.0.0.1:8091, recorder — 127.0.0.1:8090 и сам отдаёт сегменты (SERVE_SEGMENTS=1).
Закрыть окно или Ctrl+C — останавливаются все.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ADAPTERS = [('ytdlp', 8091)]


def main():
    data = Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent / 'test-run' / 'server').resolve()
    (data / 'logs').mkdir(parents=True, exist_ok=True)
    py = sys.executable
    procs = []
    for name, port in ADAPTERS:
        env = {**os.environ, 'ADAPTER': name, 'LOGS_DIR': str(data / 'logs')}
        procs.append(subprocess.Popen([py, '-m', 'uvicorn', 'adapter.main:app', '--host', '127.0.0.1',
                                       '--port', str(port), '--log-level', 'warning'],
                                      cwd=HERE / 'adapters', env=env))
    env = {**os.environ, 'DATA_DIR': str(data), 'SERVE_SEGMENTS': '1',
           'ADAPTERS': ','.join(f'http://127.0.0.1:{p}' for _, p in ADAPTERS)}
    procs.append(subprocess.Popen([py, '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '8090',
                                   '--log-level', 'warning'], cwd=HERE / 'recorder', env=env))
    print('Сервер запущен: recorder 127.0.0.1:8090, адаптеры', ', '.join(f'{n} :{p}' for n, p in ADAPTERS))
    print('Не закрывайте это окно, пока проверяете. Закрыть окно — остановить сервер.')
    try:
        while all(p.poll() is None for p in procs):
            time.sleep(1)
        print('Один из процессов остановился, останавливаю остальные.')
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == '__main__':
    main()
