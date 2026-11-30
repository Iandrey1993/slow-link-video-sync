# Выдача заданий на сборку

`GET /v1/build/tasks`. Отдаёт Home новые задания. Номер `after` заодно сообщает, что всё до него Home уже сохранил у себя.

Сценарии [S-04](../../../system/architecture.html#S-04), [S-06](../../../system/architecture.html#S-06), [S-08](../../../system/architecture.html#S-08). Правила [BR-17](../../../system/architecture.html#BR-17), [BR-20](../../../system/architecture.html#BR-20), [BR-21](../../../system/architecture.html#BR-21), [ADR-13](../../../system/README.md#adr-13-сервер-складывает-задания-на-сборку-home-забирает-их-раз-в-минуту).

**Где используется.**

- [Сборка видео → Алгоритм, пункт 2](../../cam-recorder-home/functions/build-videos.md)

## Вход

`GET /v1/build/tasks?after=14&limit=10`

Тела нет. Доступ через Caddy с токеном Home.

### Используемые таблицы

Таблица `build_task` в `recorder.db`. [Схема Recorder](../README.md#база-recorderdb)

<table class="tables-row" role="presentation">
  <tbody><tr>
    <td valign="top">
      <table>
        <caption><code>build_task</code></caption>
        <thead><tr><th>Колонка</th><th>Краткое описание</th></tr></thead>
        <tbody>
          <tr><td><code>id</code></td><td>Номер задания</td></tr>
          <tr><td><code>record_id</code></td><td>Запись задания</td></tr>
          <tr><td><code>type</code></td><td><code>build</code>, <code>last</code> или <code>clean</code></td></tr>
          <tr><td><code>streamer_name</code></td><td>Имя для папки готовых MP4</td></tr>
          <tr><td><code>site</code></td><td>Сайт в имени MP4</td></tr>
          <tr><td><code>streamer_temp_path_id</code></td><td>UUID рабочей папки Home</td></tr>
          <tr><td><code>init</code></td><td>JSON: начальные файлы дорожек</td></tr>
          <tr><td><code>segments</code></td><td>JSON: состав куска</td></tr>
        </tbody>
      </table>
    </td>
  </tr></tbody>
</table>

## Алгоритм

1. **Проверить параметры.**
   - Оба — из строки запроса, обязательные целые. `after` — не меньше 0, номер последнего задания, которое Home сохранил у себя, для первого запроса 0 ([Сборка видео → Алгоритм, пункт 2](../../cam-recorder-home/functions/build-videos.md)). `limit` — от 1 до 100, сколько заданий вернуть, настройка Home `BUILD_TASKS_LIMIT`. Если параметра нет или значение не подходит, вернуть `422` и закончить.
   - Если `after` больше последнего номера, который Recorder когда-либо выдал в `build_task.id`, вернуть `409 TASKS_RESET` и закончить. Так бывает, если базу Recorder создали заново: нумерация началась с 1, а Home помнит старый номер.
   - Иначе перейти к пункту 2.
2. **Удалить подтверждённые.** Удалить строки `build_task` с `build_task.id` не больше `after`: Home их уже сохранил. Отданные в этом же ответе не удалять: ответ может не дойти. Перейти к пункту 3.
3. **Выбрать задания.** Взять `build_task` с `build_task.id` больше `after` в порядке `build_task.id`, первые `limit`. Перейти к пункту 4.
4. Вернуть `200` с объектом `{tasks}`: поля каждого задания — из одноимённых колонок `build_task`, `init` и `segments` — их JSON как есть. Заданий нет — `tasks` пустой.

## Выход

`200 OK`

```json
{
  "tasks": [
    {
      "id": 15,
      "record_id": 57,
      "type": "build",
      "streamer_name": "test_ytdlp",
      "site": "Twitch",
      "streamer_temp_path_id": "eecfa14e-1d2e-4a68-9842-f46965558969",
      "init": {
        "video": "AAAAHGZ0eXA…",
        "audio": "AAAAHGZ0eXA…"
      },
      "segments": [
        {
          "track": "video",
          "seq": 1,
          "ext": "m4s",
          "duration": 2.0,
          "created_at": "2026-11-19T18:30:12.000Z",
          "after_pause": false
        }
      ]
    }
  ]
}
```

Ошибки:

- `422`
- `409` `{"code": "TASKS_RESET"}`

## Изменения в базе

| Таблица | Изменение |
|---|---|
| `build_task` | удаляются строки с номером не больше `after` |

## Проверки

- В базе задания 13, 14, 15. При `after=13` возвращаются 14 и 15 по порядку, при `after=15` — пустой `tasks`.
- Ответ с заданиями 14 и 15 потерялся. Home повторяет `after=13` и получает их снова.
- Задание 15 — `last` записи 57. Ответ с ним ещё не подтверждён: Home спрашивает `after=14` и получает его снова. Запрос с `after=15` удаляет его строку.
- Записи 57 и её файлов на сервере уже нет. Задание отдаётся целиком из строки.
- `limit=10`, заданий 25. Возвращаются первые 10, остальные — в следующих запросах.
- `after` отсутствует или отрицательный, `limit` равен 0 или больше 100 — `422`.
- База создана заново, последний выданный номер 2, `after=500` — `409 TASKS_RESET`, ничего не удаляется.
- В `build_task.init` нет дорожки `audio` — в ответе её тоже нет.
