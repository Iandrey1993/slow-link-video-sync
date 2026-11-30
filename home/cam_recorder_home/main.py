"""cam-recorder-home.exe: значок у часов, веб-страница на 127.0.0.1, скачивание и сборка (ADR-08)."""
import argparse
import logging
import logging.handlers
import threading
import webbrowser

import uvicorn

from . import config
from .build import Builder
from .db import HomeDb
from .events import PageEvents
from .problems import Problems
from .server import Server
from .sync import Syncer
from .web import build_revision, create_app


def setup_logging(cfg: config.Config):
    """В logs/home.log только ошибки, файл на сутки, хранится 14 дней."""
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.TimedRotatingFileHandler(
        cfg.logs_dir / 'home.log', when='midnight', backupCount=14, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
    root = logging.getLogger()
    root.setLevel(logging.ERROR)
    root.addHandler(handler)


def tray_image():
    from PIL import Image, ImageDraw
    img = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=(211, 60, 60, 255))
    d.ellipse((22, 22, 42, 42), fill=(255, 255, 255, 255))
    return img


def main():
    parser = argparse.ArgumentParser(description='Cam Recorder для домашнего ПК')
    parser.add_argument('--no-tray', action='store_true', help='без значка у часов и без открытия браузера')
    args = parser.parse_args()

    cfg = config.load()
    setup_logging(cfg)
    problems = Problems()
    server = Server(cfg)
    syncer = Syncer(cfg, server, problems)
    builder = Builder(cfg, HomeDb(cfg.home_db), server, problems)
    events = PageEvents(cfg, server, problems, syncer, build_revision())
    app = create_app(cfg, server, problems, syncer, events)
    # Соединения событий страниц сами не закрываются: при выходе их долго не ждём.
    web = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=cfg.web_port, log_level='error',
                                        access_log=False, log_config=None, timeout_graceful_shutdown=2))
    web_thread = threading.Thread(target=web.run, name='web', daemon=True)
    web_thread.start()
    syncer.start()
    builder.start()
    url = f'http://127.0.0.1:{cfg.web_port}/'

    def shutdown():
        syncer.stop()
        builder.stop()
        events.stop()
        web.should_exit = True

    if args.no_tray:
        try:
            web_thread.join()
        except KeyboardInterrupt:
            shutdown()
        return

    import pystray
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    def on_exit(icon, _item):
        shutdown()
        icon.stop()

    icon = pystray.Icon('cam-recorder-home', tray_image(), 'Cam Recorder', menu=pystray.Menu(
        pystray.MenuItem('Открыть страницу', lambda icon, item: webbrowser.open(url), default=True),
        pystray.MenuItem('Выход', on_exit),
    ))
    icon.run()
    syncer.join(timeout=10)


if __name__ == '__main__':
    main()
