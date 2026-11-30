FROM python:3.12-slim

# Один образ на все адаптеры; какой запустить — переменная ADAPTER в docker-compose.
# Адаптеру ytdlp для YouTube нужен движок JavaScript: ставим deno.
COPY --from=denoland/deno:bin-2.5.6 /deno /usr/local/bin/deno

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY adapter ./adapter

ENV PYTHONUNBUFFERED=1 LOGS_DIR=/data/logs
EXPOSE 8080
CMD ["uvicorn", "adapter.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log", "--log-level", "error"]
