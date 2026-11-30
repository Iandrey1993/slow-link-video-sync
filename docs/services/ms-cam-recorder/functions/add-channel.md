# Добавление канала стримеру

`POST /v1/streamers/{id}/channels`.

Сценарии [S-13](../../../system/architecture.html#S-13). Правила [BR-01](../../../system/architecture.html#BR-01), [BR-02](../../../system/architecture.html#BR-02), [BR-04](../../../system/architecture.html#BR-04), [BR-29](../../../system/architecture.html#BR-29).

### Таблицы `recorder.db`

| Таблица | Что использует операция |
|---|---|
| `streamer` | Находит существующую строку по `streamer.id` и дополняет её `streamer.name` |
| `channel` | Создаёт канал с `channel.streamer_id = streamer.id` и следующей позицией после существующих каналов |
| `record` | Обновляет `record.streamer_name` для записей с `record.streamer_id = streamer.id` |

[Схема базы Recorder](../README.md#база-recorderdb)

## Вход

`POST /v1/streamers/{id}/channels`

body

```json
{
  "url": "https://www.youtube.com/@TestB"
}
```

## Алгоритм

1. **Принять `POST /v1/streamers/{id}/channels` и проверить входные данные.**
   - `id` — из пути, `url` — из тела запроса. Если `id` не целое число или тело запроса не содержит строковый `url`, вернуть `422` и закончить обработку.
   - Если в `recorder.db` нет строки с `streamer.id = id`, вернуть `404 STREAMER_NOT_FOUND` и закончить обработку. Если строка найдена, перейти к пункту 2.

2. **Выполнить общую проверку ссылки.** Передать `url` из тела запроса в [«Добавление стримера → Проверка ссылки на канал»](add-streamer.md#проверка-ссылки-на-канал).
   - Если проверка вернула ошибку, вернуть её клиенту и закончить обработку.
   - Если проверка прошла, взять очищенный `url` из подпункта 2.1, `name` выбранного адаптера из ответа на `GET /v1/info` в подпункте 2.2 и `site`, `site_channel_id`, `title` из ответа на `POST /v1/channel` в подпункте 2.3. Перейти к пункту 3.

3. **Подготовить позицию канала и имя стримера.**
   - Начать транзакцию в `recorder.db`. Прочитать текущее `streamer.name` по `streamer.id = id`. Если стример был удалён во время проверки ссылки, завершить транзакцию и вернуть `404 STREAMER_NOT_FOUND`.
   - Для каналов с `channel.streamer_id = streamer.id` взять максимум `channel.position` и прибавить 1.
   - Составить имя по формуле `streamer.name + ' ' + title + '_' + name`. Здесь `title` получен в подпункте 2.3, а `name` выбранного адаптера — в подпункте 2.2 раздела [«Добавление стримера → Проверка ссылки на канал»](add-streamer.md#проверка-ссылки-на-канал). Перейти к пункту 4 в той же транзакции.

4. **Создать канал и сохранить дополненное имя.**
   - Вставить строку `channel` с `channel.streamer_id = streamer.id` и рассчитанной `channel.position`. Сохранить очищенный `url` в `channel.url`, `name` адаптера в `channel.adapter`, а `site`, `site_channel_id` и `title` в `channel.site`, `channel.site_channel_id` и `channel.title`. Записать текущее время в UTC в `channel.created_at`.
   - При вставке `channel.auth_status`, `channel.live_state`, `channel.checked_at` и `channel.last_live_at` получают `NULL`.
   - Если вставка прошла, записать имя из пункта 3 в `streamer.name` у строки с `streamer.id = id`. В той же транзакции записать это имя в `record.streamer_name` для всех строк `recorder.db.record` с `record.streamer_id = streamer.id`. Зафиксировать транзакцию, взять `channel.id` созданного канала и перейти к пункту 5.
   - Если вставка канала или обновление имени завершилось ошибкой БД, откатить транзакцию и закончить обработку с ошибкой.

5. **Запланировать проверку стрима.** Поставить немедленную [проверку стрима](check-stream.md#запрос-состояния-канала) по новому `channel.id` и запустить задачу стримера по `streamer.id`, а если она ждёт следующей проверки, разбудить её. Во время записи новый канал только проверяется, захват на него не переходит. [Проверка стрима → Алгоритм, пункт 3](check-stream.md) Сразу перейти к пункту 6.

6. **Вернуть обновлённого стримера.** Прочитать строку по `streamer.id` и её каналы по `channel.streamer_id = streamer.id`. Вернуть `201 Created` с объектом стримера. Отображаемое поле `name` в ответе собирается по [правилам списка стримеров](list-streamers.md#алгоритм). Закончить обработку.

## Выход

`201 Created`

```json
{
  "id": 3,
  "name": "test TestB",
  "temp_path_id": "eecfa14e-1d2e-4a68-9842-f46965558969",
  "record_enabled": true,
  "sync_enabled": true,
  "pinned": false,
  "last_live_at": "2026-11-19T18:30:12.000Z",
  "pending_bytes": 73400320,
  "channels": [
    {
      "id": 12,
      "streamer_id": 3,
      "role": "main",
      "site": "Twitch",
      "title": "test",
      "url": "https://www.twitch.tv/test",
      "live_state": "LIVE",
      "auth_status": null,
      "last_live_at": "2026-11-19T18:30:12.000Z",
      "capture": {
        "record_id": 57,
        "status": "RECORDING",
        "bytes": 73400320
      }
    }
  ]
}
```

Ошибки:

- `422`
- `404` `{"code": "STREAMER_NOT_FOUND"}`
- `400` `{"code": "URL_INVALID"}`
- `400` `{"code": "SITE_NOT_SUPPORTED"}`
- `404` `{"code": "CHANNEL_NOT_FOUND"}`
- `409` `{"code": "CHANNEL_EXISTS"}`
- `503` `{"code": "ADAPTER_UNAVAILABLE"}`

## Вызовы других сервисов

Выполняются [при проверке ссылки](add-streamer.md#вызовы-других-сервисов).

## Изменения в базе

| Таблица | Изменение |
|---|---|
| `channel` | новый канал для указанного стримера с позицией после последнего |
| `streamer` | к `streamer.name` через пробел добавляется `channel.title + '_' + channel.adapter` нового канала |
| `record` | обновляется `record.streamer_name` у записей стримера, включая записи удалённых каналов |

## Проверки

- Неверный тип ID или тела — `422`. Неизвестный стример — `404 STREAMER_NOT_FOUND`.
- Повторный канал, неизвестный сайт, неверный URL, отсутствие канала и недоступность адаптера возвращают ошибки [проверки ссылки](add-streamer.md#проверки).
- При `streamer.name = test_ytdlp`, `title = TestB` и `name = ytdlp` создаётся `additional` с `channel.title = TestB` и `channel.adapter = ytdlp`. В `streamer.name` сохраняется `test_ytdlp TestB_ytdlp`.
- Если запись канала или имени завершилась ошибкой БД, транзакция откатывается. В базе остаются прежние `streamer.name` и список каналов.
- Новый канал появляется в конце списка. Recorder ставит его немедленную проверку и возвращает `201`.
