# Добавление стримера

`POST /v1/streamers`.

Сценарии [S-01](../../../system/architecture.html#S-01). Правила [BR-01](../../../system/architecture.html#BR-01), [BR-02](../../../system/architecture.html#BR-02), [BR-04](../../../system/architecture.html#BR-04), [BR-29](../../../system/architecture.html#BR-29), [BR-32](../../../system/architecture.html#BR-32).

### Таблицы `recorder.db`

#### `streamer`

Одна строка на стримера. Здесь хранятся порядок, закрепление, общие переключатели для его каналов, `streamer.temp_path_id` и `streamer.name`. Поле `name` в ответе API содержит отображаемое имя из названий каналов. [Формат ответа API](list-streamers.md#выход)

| Поле | Тип | Значение при добавлении |
|---|---|---|
| `streamer.id` | INTEGER, первичный ключ | SQLite выдаёт ID. Recorder использует его при создании канала |
| `streamer.position` | INTEGER | следующая позиция среди незакреплённых, либо 0, если их нет |
| `streamer.pinned` | INTEGER | 0 по умолчанию |
| `streamer.record_enabled` | INTEGER | 0. Захват выключен |
| `streamer.sync_enabled` | INTEGER | 0. Синхронизация выключена |
| `streamer.created_at` | TEXT | время создания в UTC |
| `streamer.temp_path_id` | TEXT (UUID) | новый случайный UUIDv4 |
| `streamer.name` | TEXT | `channel.title + '_' + channel.adapter` для создаваемого `main`, например `test_ytdlp` для `channel.title = test` и `channel.adapter = ytdlp` |

#### `channel`

Одна строка на канал стримера на конкретном сайте. `channel.streamer_id` связывает её со строкой `streamer.id`. Роль канала вычисляется по `channel.position`.

| Поле | Тип | Значение при добавлении |
|---|---|---|
| `channel.id` | INTEGER, первичный ключ | SQLite выдаёт ID канала |
| `channel.streamer_id` | INTEGER | ID созданного стримера из `streamer.id` |
| `channel.position` | INTEGER | 0. Канал получает роль `main` |
| `channel.url` | TEXT | `url` из запроса без пробелов по краям |
| `channel.adapter` | TEXT | `name` из ответа выбранного адаптера на `GET /v1/info` |
| `channel.site` | TEXT | `site` из ответа адаптера на `POST /v1/channel` |
| `channel.site_channel_id` | TEXT | `site_channel_id` из того же ответа |
| `channel.title` | TEXT | `title` из того же ответа |
| `channel.auth_status` | TEXT или `NULL` | `NULL`. Канал добавлен без кук |
| `channel.live_state` | TEXT или `NULL` | `NULL` до первой фоновой проверки |
| `channel.checked_at` | TEXT или `NULL` | `NULL` до первой фоновой проверки |
| `channel.last_live_at` | TEXT или `NULL` | `NULL` до первого результата `LIVE` или `PRIVATE` |
| `channel.created_at` | TEXT | время создания в UTC |

Уникальный индекс по `(channel.site, channel.site_channel_id)` действует на все каналы всех стримеров. [Схема базы Recorder](../README.md#база-recorderdb)

## Вход

`POST /v1/streamers`

body

```json
{
  "url": "https://www.twitch.tv/test"
}
```

## Алгоритм

1. **Принять `POST /v1/streamers` и проверить его тело.**
   - Если тело не соответствует схеме или в нём нет строкового `url`, вернуть `422` и закончить обработку.
   - Если обязательный `url` принят, перейти к пункту 2.

### Проверка ссылки на канал

Эту же проверку вызывает [Добавление канала стримеру](add-channel.md). Все запросы к адаптерам в пункте 2 выполняются до вставок в `recorder.db`.

2. **Проверить ссылку и получить данные канала.**
   - **2.1. Подготовить URL.** Удалить пробелы по краям `url` из тела `POST /v1/streamers`. При добавлении отдельного канала взять `url` из тела `POST /v1/streamers/{id}/channels`.
     - Если строка начинается с `http://` или `https://`, взять домен в нижнем регистре, убрать начальное `www.` и перейти к подпункту 2.2.
     - Иначе вернуть `400 URL_INVALID` и закончить обработку.
   - **2.2. Опросить адаптеры.** Отправить `GET /v1/info` по каждому адресу из `ADAPTERS` в порядке конфигурации. Прочитать из ответа `name` и `domains`. Адаптер подходит, если домен ссылки содержит хотя бы одну непустую строку из `domains` без учёта регистра.
     - Если есть совпадение, взять `name` первого подходящего адаптера и перейти к подпункту 2.3. Если подходящих адаптеров несколько, записать это в лог.
     - Если совпадений нет и все адаптеры вернули сведения, вернуть `400 SITE_NOT_SUPPORTED` и закончить обработку.
     - Если совпадений нет и хотя бы один адаптер недоступен, вернуть `503 ADAPTER_UNAVAILABLE` и закончить обработку.
   - **2.3. Запросить канал у выбранного адаптера.** После выбора по `GET /v1/info` отправить этому адаптеру `POST /v1/channel` с телом `{url, cookies: null}`. В `url` передать ссылку из подпункта 2.1.
     - Если адаптер вернул `200`, взять из ответа `site`, `site_channel_id` и `title`. Перейти к подпункту 2.4.
     - Если адаптер вернул `404`, вернуть клиенту `404 CHANNEL_NOT_FOUND` и закончить обработку.
     - Если произошла сетевая ошибка или адаптер вернул код, отличный от `200` и `404`, вернуть `503 ADAPTER_UNAVAILABLE` и закончить обработку.
   - **2.4. Проверить уникальность канала.** В `recorder.db` найти строку по `channel.site = site` и `channel.site_channel_id = site_channel_id` из ответа адаптера.
     - Если строка найдена, вернуть `409 CHANNEL_EXISTS` и закончить обработку.
     - Если строки нет, передать дальше очищенный `url`, имя адаптера `name` из подпункта 2.2 и `site`, `site_channel_id`, `title` из подпункта 2.3. При создании стримера перейти к пункту 3. При добавлении канала существующему стримеру продолжить по его алгоритму.

### Создание стримера и канала

3. **Добавить строку в `streamer`.**
   - В запросе `INSERT INTO streamer` вычислить `streamer.position` по строкам с `streamer.pinned = 0`.
     - Если такие строки есть, взять максимум `streamer.position` и прибавить 1.
     - Если таких строк нет, взять 0.
   - Сгенерировать случайный UUIDv4 и сохранить его строковое представление в `streamer.temp_path_id` при вставке.
   - В том же `INSERT INTO streamer` записать в `streamer.name` значение `title + '_' + name`. Использовать `title`, полученный в подпункте 2.3, и `name` выбранного адаптера из подпункта 2.2. В пункте 4 эти значения сохраняются в `channel.title` и `channel.adapter`.
   - В том же запросе сохранить `streamer.record_enabled = 0`, `streamer.sync_enabled = 0` и текущее время в UTC в `streamer.created_at`. `streamer.pinned = 0` по умолчанию схемы.
   - После успешной вставки взять выданный SQLite `streamer.id` и перейти к пункту 4.

4. **Добавить строку в `channel`.**
   - Выполнить отдельный `INSERT INTO channel`. Присвоить `channel.streamer_id = streamer.id` и `channel.position = 0`.
   - Записать очищенный `url` из подпункта 2.1 в `channel.url`. Записать `name` из подпункта 2.2 в `channel.adapter`, а `site`, `site_channel_id` и `title` из подпункта 2.3 — в `channel.site`, `channel.site_channel_id` и `channel.title`. Записать текущее время в UTC в `channel.created_at`. Поля `channel.auth_status`, `channel.live_state`, `channel.checked_at` и `channel.last_live_at` при вставке получают `NULL`.
   - Если вставка прошла, взять выданный SQLite `channel.id` и перейти к пункту 5.
   - Если вставка завершилась ошибкой БД, обработка прерывается. Уже созданная строка `streamer` остаётся в базе, поскольку Recorder выполнил её вставку отдельным запросом.

5. **Запланировать проверку стрима.** После вставки канала запустить фоновую задачу стримера по `streamer.id` и отдельно поставить немедленную проверку по `channel.id`. Сразу перейти к пункту 6. Когда запустится фоновая проверка, она отправит адаптеру из `channel.adapter` запрос `POST /v1/live` с `url` из `channel.url` и `cookies: null` для только что созданного канала. Результат проверки появится в следующих ответах API. [Проверка стрима](check-stream.md#запрос-состояния-канала)

6. **Вернуть созданного стримера.** Прочитать строку по `streamer.id` и связанный канал по `channel.streamer_id = streamer.id`. Вернуть `201 Created` с объектом стримера. В ответе `name` берётся из `channel.title`, а `channels[0].role = main` определяется по `channel.position = 0`. Закончить обработку.

## Выход

`201 Created`

```json
{
  "id": 3,
  "name": "test",
  "temp_path_id": "eecfa14e-1d2e-4a68-9842-f46965558969",
  "record_enabled": false,
  "sync_enabled": false,
  "pinned": false,
  "last_live_at": null,
  "pending_bytes": 0,
  "channels": [
    {
      "id": 12,
      "streamer_id": 3,
      "role": "main",
      "site": "Twitch",
      "title": "test",
      "url": "https://www.twitch.tv/test",
      "live_state": null,
      "auth_status": null,
      "last_live_at": null,
      "capture": null
    }
  ]
}
```

Ошибки:

- `422`
- `400` `{"code": "URL_INVALID"}`
- `400` `{"code": "SITE_NOT_SUPPORTED"}`
- `404` `{"code": "CHANNEL_NOT_FOUND"}`
- `409` `{"code": "CHANNEL_EXISTS"}`
- `503` `{"code": "ADAPTER_UNAVAILABLE"}`

## Вызовы других сервисов

Методы `GET /v1/info` и `POST /v1/channel` описаны в таблице точек входа адаптера [Twitch и YouTube](../../ms-adapter-ytdlp/README.md#точки-входа). Первый вызов даёт имя и домены адаптера. Второй даёт сайт, постоянный ID и название канала для сохранения.

## Изменения в базе

| Таблица | Изменение |
|---|---|
| `streamer` | создаётся строка с `streamer.pinned = 0`, выключенными `streamer.record_enabled` и `streamer.sync_enabled`, позицией, временем создания, `streamer.temp_path_id` и `streamer.name` |
| `channel` | создаётся строка с `channel.streamer_id = streamer.id` и `channel.position = 0`. Сохраняются URL, данные адаптера и время создания |

## Настройки

[`ADAPTERS`](../../../system/architecture.html#ADAPTERS) в `recorder.env` задаёт адреса и порядок опроса.

## Проверки

- Существующий новый канал — `201`. Созданы две строки с `channel.streamer_id = streamer.id`. В ответе один канал с ролью `main` и имя стримера из `channel.title`.
- При создании `streamer.temp_path_id` содержит случайный UUIDv4, а `streamer.name` равен `channel.title + '_' + channel.adapter` для первого канала.
- При пустой группе незакреплённых `streamer.position = 0`. Если максимум в группе равен 4, новый стример получает `streamer.position = 5`.
- Нет строкового `url` — `422`. Строка с неподдерживаемой схемой — `400 URL_INVALID`. Пробелы по краям корректного URL удаляются перед проверкой и сохранением в `channel.url`.
- Все адаптеры доступны, ни один не обслуживает домен — `400 SITE_NOT_SUPPORTED`.
- Нет совпадения и один адаптер недоступен либо выбранный адаптер не отвечает — `503 ADAPTER_UNAVAILABLE`.
- Сайт не знает канал — `404 CHANNEL_NOT_FOUND`. Канал уже добавлен любому стримеру — `409 CHANNEL_EXISTS`. Обе ошибки возвращаются до вставки строк.
- `201` возвращается сразу после постановки фоновой проверки. Сразу после добавления в ответе у канала `live_state = null`.
