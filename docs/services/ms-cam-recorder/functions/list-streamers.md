# Список стримеров

Внутренняя функция Recorder. Собирает стримеров с каналами для страниц.

Сценарии [S-17](../../../system/architecture.html#S-17), [S-18](../../../system/architecture.html#S-18), [S-19](../../../system/architecture.html#S-19). Правила [BR-33](../../../system/architecture.html#BR-33), [BR-29](../../../system/architecture.html#BR-29), [BR-30](../../../system/architecture.html#BR-30), [BR-32](../../../system/architecture.html#BR-32).

**Где используется.**

- [События страницы на сервере → Алгоритм, пункты 1 и 2](events.md)
- [Изменение порядка стримеров → Алгоритм, пункт 3](order-streamers.md)
- [Добавление стримера → Алгоритм, пункт 6](add-streamer.md)
- [Добавление канала стримеру → Алгоритм, пункт 6](add-channel.md)
- [Переключатели стримера → Алгоритм, пункт 4](update-streamer.md)
- [Назначение главного канала → Алгоритм, пункт 4](make-main.md)

## Вход

`list_streamers()`

Входных параметров нет.

### Используемые таблицы

Таблицы `streamer`, `channel`, `record` и `segment` в `recorder.db`. [Схема Recorder](../README.md#база-recorderdb)

<table class="tables-row" role="presentation">
  <tbody><tr>
    <td valign="top">
      <table>
        <caption><code>streamer</code></caption>
        <thead><tr><th>Колонка</th><th>Краткое описание</th></tr></thead>
        <tbody>
          <tr><td><code>id</code></td><td>ID стримера</td></tr>
          <tr><td><code>position</code></td><td>Место внутри группы</td></tr>
          <tr><td><code>pinned</code></td><td>1 — закреплён</td></tr>
          <tr><td><code>record_enabled</code></td><td>1 — «Захват» включён</td></tr>
          <tr><td><code>sync_enabled</code></td><td>1 — синхронизация включена</td></tr>
          <tr><td><code>created_at</code></td><td>Когда добавлен</td></tr>
          <tr><td><code>temp_path_id</code></td><td>UUID рабочей папки Home</td></tr>
          <tr><td><code>name</code></td><td>Имя для папки готовых MP4</td></tr>
        </tbody>
      </table>
    </td>
    <td valign="top">
      <table>
        <caption><code>channel</code></caption>
        <thead><tr><th>Колонка</th><th>Краткое описание</th></tr></thead>
        <tbody>
          <tr><td><code>id</code></td><td>ID канала</td></tr>
          <tr><td><code>streamer_id</code></td><td>Стример канала</td></tr>
          <tr><td><code>position</code></td><td>Порядок у стримера</td></tr>
          <tr><td><code>url</code></td><td>Ссылка на канал</td></tr>
          <tr><td><code>adapter</code></td><td>Имя адаптера</td></tr>
          <tr><td><code>site</code></td><td>Сайт</td></tr>
          <tr><td><code>site_channel_id</code></td><td>ID канала на сайте</td></tr>
          <tr><td><code>title</code></td><td>Имя канала</td></tr>
          <tr><td><code>auth_status</code></td><td>Состояние кук</td></tr>
          <tr><td><code>live_state</code></td><td>Состояние стрима</td></tr>
          <tr><td><code>checked_at</code></td><td>Последняя проверка</td></tr>
          <tr><td><code>last_live_at</code></td><td>Последний раз в сети</td></tr>
          <tr><td><code>created_at</code></td><td>Когда добавлен</td></tr>
        </tbody>
      </table>
    </td>
    <td valign="top">
      <table>
        <caption><code>record</code></caption>
        <thead><tr><th>Колонка</th><th>Краткое описание</th></tr></thead>
        <tbody>
          <tr><td><code>id</code></td><td>ID записи</td></tr>
          <tr><td><code>channel_id</code></td><td>ID канала или <code>NULL</code> после удаления</td></tr>
          <tr><td><code>streamer_id</code></td><td>ID стримера записи</td></tr>
          <tr><td><code>site</code></td><td>Сайт записи</td></tr>
          <tr><td><code>streamer_name</code></td><td>Имя для папки готовых MP4</td></tr>
          <tr><td><code>streamer_temp_path_id</code></td><td>UUID рабочей папки Home</td></tr>
          <tr><td><code>status</code></td><td>Состояние записи</td></tr>
          <tr><td><code>finish_reason</code></td><td>Причина остановки</td></tr>
          <tr><td><code>height</code></td><td>Высота кадра</td></tr>
          <tr><td><code>tracks</code></td><td>Дорожки записи</td></tr>
          <tr><td><code>media_url</code></td><td>URL основного плейлиста</td></tr>
          <tr><td><code>audio_url</code></td><td>URL плейлиста звука</td></tr>
          <tr><td><code>started_at</code></td><td>Начало записи, UTC</td></tr>
          <tr><td><code>finished_at</code></td><td>Окончание записи, UTC</td></tr>
          <tr><td><code>last_task_seq</code></td><td>Последний номер, вошедший в задания</td></tr>
        </tbody>
      </table>
    </td>
    <td valign="top">
      <table>
        <caption><code>segment</code></caption>
        <thead><tr><th>Колонка</th><th>Краткое описание</th></tr></thead>
        <tbody>
          <tr><td><code>record_id</code></td><td>ID записи</td></tr>
          <tr><td><code>track</code></td><td>Дорожка файла</td></tr>
          <tr><td><code>seq</code></td><td>Номер файла в дорожке</td></tr>
          <tr><td><code>ext</code></td><td>Расширение файла</td></tr>
          <tr><td><code>duration</code></td><td>Длительность, секунды</td></tr>
          <tr><td><code>size</code></td><td>Размер, байты</td></tr>
          <tr><td><code>height</code></td><td>Высота кадра</td></tr>
          <tr><td><code>created_at</code></td><td>Время сохранения, UTC</td></tr>
          <tr><td><code>after_pause</code></td><td>Первый сегмент после паузы</td></tr>
          <tr><td><code>init_file</code></td><td>Имя начального файла fMP4</td></tr>
          <tr><td><code>downloaded</code></td><td>Скачан на ПК</td></tr>
        </tbody>
      </table>
    </td>
  </tr></tbody>
</table>

## Алгоритм

1. Прочитать сначала закреплённых стримеров, затем незакреплённых. Внутри каждой группы сортировать по `streamer.position`, при равенстве по `streamer.id`. Каналы каждого стримера прочитать по `channel.position`, при равенстве по `channel.id`.
2. Составить имя из `channel.title`: сначала имя `main`, затем через пробел имена `additional` в порядке каналов, если очередное имя ещё не встречается среди слов составленного имени с учётом регистра.
3. Найти самое позднее непустое `channel.last_live_at`. Для остатка на сервере выбрать из `recorder.db.record` все записи по `record.streamer_id = streamer.id` и посчитать сумму `segment.size` по `segment.record_id = record.id` при `segment.downloaded = 0`. Учитывать записи удалённых каналов стримера.
4. Для каждого канала найти запись со статусом `RECORDING` или `PAUSED` и посчитать объём её сегментов на сервере. Данные о состоянии канала записывает [Проверка стрима](check-stream.md), а сегменты создаёт [Скачивание сегментов с сайта](download-site-segments.md).
5. Собрать и вернуть массив стримеров.
   - Стример: `id`, `temp_path_id`, `record_enabled`, `sync_enabled` и `pinned` — из одноимённых колонок `streamer`, `name` — из пункта 2, `last_live_at` и `pending_bytes` — из пункта 3. Канал ещё не был в сети — `last_live_at` равен `null`, нечего скачивать — `pending_bytes` равен 0. По `temp_path_id` Home находит рабочую папку стримера и показывает объём «на ПК».
   - Канал в `channels[]`: `id`, `streamer_id`, `site`, `title`, `url`, `live_state`, `auth_status` и `last_live_at` — из одноимённых колонок `channel`, последние три могут быть `null`. `role` — `main` при `channel.position` = 0, иначе `additional`.
   - `capture` — запись из пункта 4: `record_id` из `record.id`, `status` из `record.status`, `bytes` — сумма `segment.size` по записи или 0. Записи нет — `null`.

## Выход

```json
[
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
]
```

## Изменения в базе

Запрос только читает данные.

## Проверки

- Пустая база — пустой массив.
- `temp_path_id` стримера совпадает с `records[].streamer_temp_path_id` его записей в [Очереди сегментов](segments-queue.md).
- Закреплённые идут первыми. После [смены порядка](order-streamers.md) новая позиция действует внутри группы.
- У канала без записи `capture: null`. Запись на паузе отображается с объёмом её сегментов.
