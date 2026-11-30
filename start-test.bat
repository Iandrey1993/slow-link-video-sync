@echo off
rem Проверка Slow-Link Video Sync на этом ПК без сервера и Docker:
rem recorder работает здесь же, вместо Caddy сегменты отдаёт он сам.
setlocal
cd /d "%~dp0"
set "ROOT=%cd%"
set "RUN=%ROOT%\test-run"
set "PY=%ROOT%\.venv\Scripts\python.exe"

if not exist "%PY%" (
  echo Создаю окружение Python в .venv ...
  python -m venv "%ROOT%\.venv"
)
if not exist "%PY%" (
  echo Нужен Python 3.12, скачайте его с python.org
  pause
  exit /b 1
)
echo Ставлю зависимости, при первом запуске это пара минут ...
"%PY%" -m pip install -q --disable-pip-version-check -r server\recorder\requirements.txt -r server\adapters\requirements.txt -r home\requirements.txt imageio-ffmpeg
if errorlevel 1 (
  pause
  exit /b 1
)

if not exist "%RUN%\server" mkdir "%RUN%\server"
if not exist "%RUN%\home" mkdir "%RUN%\home"
if not exist "%RUN%\home\home.env" (
  > "%RUN%\home\home.env" echo SERVER_URL=http://127.0.0.1:8090
  >> "%RUN%\home\home.env" echo API_TOKEN=local-test
  >> "%RUN%\home\home.env" echo WEB_PORT=8765
  >> "%RUN%\home\home.env" echo DOWNLOAD_DIR=
  >> "%RUN%\home\home.env" echo SYNC_INTERVAL=10s
  >> "%RUN%\home\home.env" echo ACK_INTERVAL=60s
)

"%PY%" -c "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())" > "%RUN%\ffmpeg-path.txt"
set /p CAMREC_FFMPEG=<"%RUN%\ffmpeg-path.txt"

echo Запускаю сервер: recorder и адаптер ytdlp в окне "cam-recorder server", не закрывайте его ...
start "cam-recorder server" /min "%PY%" "%ROOT%\server\run_local.py" "%RUN%\server"
echo Запускаю программу ПК: значок у часов, страница откроется в браузере ...
set "CAMREC_HOME_DIR=%RUN%\home"
cd /d "%ROOT%\home"
"%ROOT%\.venv\Scripts\pythonw.exe" -m cam_recorder_home
echo Программа закрыта. Закройте окно "cam-recorder server", чтобы остановить recorder.
