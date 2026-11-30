English | [Русский](README.ru.md)

# Slow-Link Video Sync

A server with a fast connection records live streams even while the home PC is off. Recordings stay on the server until the home PC downloads them. The home PC downloads at whatever speed it has, survives connection drops and assembles the video into `.mp4`. It is controlled from a web page on the home PC or on a phone.

Twitch and YouTube are supported today, via [yt-dlp](https://github.com/yt-dlp/yt-dlp). A new site is a new adapter with the same API.

**[Interactive system map](https://iandrey1993.github.io/slow-link-video-sync/docs/system/architecture.html?lang=en)**: diagram, step-by-step scenarios, business rules, data and settings. The map is in English and Russian (switch in the top left corner).

## How it was built

I wrote the requirements, architecture and specification: an [arc42](docs/system/README.md) description with ADRs, the system map, and a description of every service and every function with its algorithm, database schema and test cases. The code was generated from that specification by an AI coding agent (Claude Code). It was verified through tests and by running the system, not reviewed line by line.

The rules the agent follows when writing the specification are in [CLAUDE.md](CLAUDE.md). [docs/tools/check.py](docs/tools/check.py) automatically checks the structure and links of the specification; a hook in `.claude/settings.json` runs it after every edit. Each test file covers one function or group of functions of the specification and names them in its first lines.

The map is available in English; the detailed specification of services and functions is written in Russian.

## Layout

| Folder | What |
|---|---|
| `docs/` | specification: [arc42 description](docs/system/README.md), [map](docs/system/architecture.html) with `model.js` (Russian) and `model.en.js` (English), services and their functions |
| `server/` | server: `docker-compose.yml` with Caddy, `ms-cam-recorder` and the `ms-adapter-ytdlp` adapter |
| `server/recorder/` | recorder in Python: streamers and their channels, stream watching, capture, downloading from sites through per-record stacks, build tasks, page events, API |
| `server/adapters/` | site adapters: one Dockerfile, the adapter is chosen by the `ADAPTER` variable |
| `server/web/` | phone page: a copy of `home/cam_recorder_home/static/index.html`, served by Caddy |
| `server/run_local.py` | recorder and adapter on this PC, without Docker |
| `home/` | home PC program: web page, shared download queue, `.mp4` assembly from server build tasks |
| `start-test.bat` | local check on this PC without a server or Docker |

## Try it on this PC

Double-click `start-test.bat`. Python 3.12 is required.

1. On the first run dependencies are installed into `.venv`; this takes a couple of minutes.
2. A minimized window "cam-recorder server" opens: the recorder and the site adapter. Keep it open.
3. A tray icon appears and the page `http://127.0.0.1:8765` opens.
4. On the page click 📁 and choose a folder for videos.
5. Paste a channel link, for example `https://www.twitch.tv/<channel>`, and click «Добавить» (Add): a streamer with a `main` channel appears. The streamer's channels on other sites are added with «＋ сайт» under the streamer.
6. Turn on «Захват» (Capture) and «Синхронизация» (Sync) for the streamer. While the stream is open on `main`, it is recorded; if `main` is private or offline, the first `additional` channel with an open stream is recorded. Finished `.mp4` files appear in the streamer's folder after every hour of recording, and the rest when the stream ends or capture moves to another channel.

To stop: tray icon → «Выход» (Exit), then close the "cam-recorder server" window.

Test data is in `test-run/`: recorder database and segments in `test-run/server`, home program config in `test-run/home`.

## Sites

Sites are checked by adapters: one adapter per site or group of sites, separate services with one API (`GET /v1/info`, `POST /v1/channel`, `POST /v1/live`). The sites are built into the adapter and returned by `GET /v1/info` in the `domains` field. The recorder takes the site from the link and finds the adapter that has it; adapter addresses are in `ADAPTERS`.

- `ytdlp` — twitch.tv, youtube.com, youtu.be via yt-dlp.

If no adapter has the site, the link is rejected as "site not supported". A new site is a new adapter with the same API, with its address added to `ADAPTERS`.

## PC page and phone page

It is one file. On the home PC the program serves it, and the page calls `/api/...`: that includes the recordings folder, finished videos, size "on PC" and speed. On the server Caddy serves it at `https://<IP>/`, and the page calls the recorder directly, `/v1/...`, without the home PC parts. If you edit `home/cam_recorder_home/static/index.html`, copy it to `server/web/index.html`: the test `home/tests/test_home_web.py` checks that they are identical.

## Tests

```
.venv\Scripts\python -m pytest server/recorder/tests
.venv\Scripts\python -m pytest server/adapters/tests
.venv\Scripts\python -m pytest home/tests
```

These are unit tests: sites, adapters, server and FFmpeg are faked, no network or Docker needed. About 960 tests in total.

Specification check:

```
python docs/tools/check.py
```

## Home PC program

```
.venv\Scripts\python home/build_exe.py
```

This produces `home/dist/cam-recorder-home/`: `cam-recorder-home.exe` (Python inside, nothing to install), `ffmpeg.exe` and `home.env`. Fill in `SERVER_URL` and `API_TOKEN` in `home.env` and put the server's `root.crt` next to it. Start it with a double-click: the page opens and a tray icon appears.

## Server on a VPS

1. Copy `server/` to the server, copy `recorder.env.example` to `recorder.env` and fill in `API_TOKEN`. The phone page login and password are then set by `bash server/set-phone-login.sh root@<IP>` from this PC: it asks for them here, writes the login and password hash into `recorder.env` on the server and restarts Caddy. Replace `<IP>` in `Caddyfile` with the server IP address, in two places.
2. `docker compose up -d --build`.
3. Copy `data/caddy/pki/authorities/local/root.crt` to the home PC next to the program.

Building the Docker image has not been tested on this PC yet.

## License

[MIT](LICENSE). yt-dlp and FFmpeg are distributed under their own licenses.
