# Очередь сегментов

`POST /v1/segments/queue`.

Сценарии [S-04](../../../system/architecture.html#S-04) и [S-08](../../../system/architecture.html#S-08). Правила [BR-12](../../../system/architecture.html#BR-12), [BR-17](../../../system/architecture.html#BR-17), [BR-23](../../../system/architecture.html#BR-23), [BR-28](../../../system/architecture.html#BR-28), [ADR-11](../../../system/README.md#adr-11-сегменты-качаются-общей-очередью-на-постоянном-пуле-соединений).

Отдаёт домашнему ПК следующую порцию сегментов для скачивания. Вызывает [Пополнение очереди](../../cam-recorder-home/functions/refill-queue.md) программы ПК.

## Вход

`POST /v1/segments/queue`

body

```json
{
  "exclude": [
    {
      "record_id": 12,
      "track": "video",
      "seq": 41
    }
  ],
  "limit": 300
}
```

## Алгоритм

1. `exclude` необязателен, по умолчанию пустой массив. У каждого элемента обязательны `record_id` — целое, `track` — `av`, `video` или `audio`, `seq` — целое. `limit` — обязательное целое от 1 до 1000. Тело не проходит эту проверку — `422`.
2. Выбрать из `recorder.db.segment` сегменты с `segment.downloaded = 0`, их записи взять из `recorder.db.record` по `record.id = segment.record_id`.
   - Включить сегмент, если `record.channel_id IS NULL` или у стримера `streamer.sync_enabled = 1`. Стримера найти по `record.streamer_id = streamer.id`. Значение `NULL` появляется у записей после удаления канала, в том числе при удалении всего стримера.
   - Сегменты fMP4 включать сразу, не дожидаясь начального файла: он нужен только сборке. Иначе, пока он висит, файлы копились бы на сервере.
   - Убрать ключи из `exclude`: эти сегменты у ПК уже стоят в очереди, качаются или скачаны, но ещё не отмечены ([Отметка скачанных](mark-downloaded.md)). Перейти к пункту 3.
3. Упорядочить по кругу записей: первый ещё не скачанный сегмент каждой записи, потом второй и так дальше. Внутри записи — по `segment.seq`, внутри номера — по дорожке. Взять первые `limit`.

```sql
SELECT s.record_id, s.track, s.seq, s.ext, s.duration, s.height, s.after_pause, s.created_at
FROM segment s
JOIN record r ON r.id = s.record_id
LEFT JOIN streamer st ON st.id = r.streamer_id
WHERE s.downloaded = 0
  AND (st.sync_enabled = 1 OR r.channel_id IS NULL)
ORDER BY s.record_id, s.seq, s.track
```

4. Собрать ответ и вернуть `200` с объектом `{records, segments}`.
   - `segments[]` — сегменты из пункта 3: `record_id`, `track`, `seq`, `ext`, `duration`, `height`, `after_pause` и `created_at` из одноимённых колонок `segment`.
   - `records[]` — по одной на каждый `segment.record_id` из выдачи, из `recorder.db.record` по `record.id = segment.record_id`: `id`, `streamer_id`, `streamer_temp_path_id`, `site` и `started_at` из одноимённых колонок `record`, `streamer` — из `record.streamer_name` для сообщения об ошибке на Home, `tracks` — массив дорожек из `record.tracks`.
   - Скачивать нечего — оба массива пустые.

Файл сегмента загрузчик Home получает с Caddy по адресу `/v1/segments/{record_id}/{track}/{seq}.{ext}`. Начальный файл fMP4 приходит в задании на сборку. [Выдача заданий на сборку → Выход](build-tasks.md) Если выданный файл исчез с диска до скачивания, Home обрабатывает ответ Caddy через [Сегмент не скачался](../../cam-recorder-home/functions/segment-failed.md).

## Выход

`200 OK`

```json
{
  "records": [
    {
      "id": 12,
      "streamer_id": 3,
      "streamer_temp_path_id": "eecfa14e-1d2e-4a68-9842-f46965558969",
      "streamer": "test_ytdlp",
      "site": "Twitch",
      "tracks": [
        "video",
        "audio"
      ],
      "started_at": "2026-11-19T18:28:50.000Z"
    }
  ],
  "segments": [
    {
      "record_id": 12,
      "track": "video",
      "seq": 41,
      "ext": "m4s",
      "duration": 2.0,
      "height": 1080,
      "after_pause": false,
      "created_at": "2026-11-19T18:30:12.000Z"
    }
  ]
}
```

Ошибки:

- `422`

## Изменения в базе

Запрос только читает данные.

## Проверки

- Recorder выдаёт сегменты с `downloaded = 0` при обычном скачивании для стримеров с включённой синхронизацией. После выключения Home докачивает уже выданные задания. Оставшиеся сегменты снова доступны в очереди после включения.
- Ключи из `exclude` не отдаются.
- Начального файла fMP4 ещё нет. Сегменты отдаются сразу.
- У записи создано `clean`, её строк сегментов уже нет. В ответе их нет, для уже выданных Home получает `404` от Caddy.
- После удаления стримера очередь выдаёт остаток его записей с сохранёнными именем, сайтом и UUID, в том числе после перезапуска Recorder или Home.
- После удаления одного канала и при `streamer.sync_enabled = 0` очередь выдаёт его остаток по `record.channel_id IS NULL`. Записи существующих каналов этого стримера ждут включения синхронизации.
- Номер, для которого Recorder не сохранил файл с сайта, в ответе отсутствует.
- Порядок — по кругу записей: при двух записях `12.1, 15.1, 12.2, 15.2, …`. Дорожки одного номера идут рядом.
- Больше `limit` сегментов не отдаётся. `limit` 0 или больше 1000 — `422`.
- Скачивать нечего — пустые `records` и `segments`.
- После добавления канала в следующих порциях той же записи `records[].streamer_temp_path_id` остаётся прежним.
