# Удаление стримеров

`POST /v1/streamers/remove`.

Сценарии [S-08](../../../system/architecture.html#S-08). Правила [BR-23](../../../system/architecture.html#BR-23).

**Где используется.**

- [Home → Таблица стримеров](../../cam-recorder-home/README.md#таблица-стримеров)
- [Caddy → Страница для телефона](../../caddy/README.md#страница-для-телефона)

## Вход

`POST /v1/streamers/remove`

body

```json
{
  "ids": [
    3,
    7
  ]
}
```

### Используемые таблицы

Таблицы `streamer`, `channel` и `record` в `recorder.db`. [Схема Recorder](../README.md#база-recorderdb)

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
  </tr></tbody>
</table>

## Алгоритм

1. **Проверить тело запроса.** `ids` — обязательный непустой массив целых, ID стримеров, которых выбрали на странице.
   - Поля нет, массив пустой или в нём не целое — вернуть `422` и закончить.
   - Массив подходит — перейти к пункту 2.
2. **Найти стримеров.** Прочитать строки `recorder.db.streamer` с `streamer.id` из `ids`.
   - Хотя бы одного стримера из `ids` в базе нет, например его уже удалили с телефона — вернуть `404 STREAMER_NOT_FOUND` и закончить. Никого не удалять.
   - Все стримеры найдены — перейти к пункту 3.
3. **Остановить захват.** Остановить задачи всех найденных стримеров и дождаться окончания захвата и проверок их каналов. Новые проверки этих стримеров не запускать до конца пункта 4. Перейти к пункту 4.
4. **Удалить.** Выполнить одной транзакцией `recorder.db` для всех найденных стримеров:
   - завершить их записи с `record.status` `RECORDING` и `PAUSED` с причиной `RECORDING_DISABLED` по [обычному правилу `FINISHED`](record-stream.md#завершение-и-переход);
   - удалить строки `recorder.db.channel` с `channel.streamer_id` этих стримеров. Внешний ключ `ON DELETE SET NULL` очищает `record.channel_id` у оставшихся записей;
   - удалить строки этих стримеров из `recorder.db.streamer`.

   Исход транзакции:
   - прошла — перейти к пункту 5;
   - не прошла — база остаётся прежней. Снова запустить [Проверку стрима](check-stream.md) найденных стримеров, записать причину в лог, вернуть `500` и закончить.
5. **Удалить куки.** Удалить файлы `/data/cookies/<channel.id>.txt` удалённых каналов. Если файл не удалился, записать причину в лог. Вернуть `204` и закончить.

## Выход

`204 No Content`

Ошибки:

- `422`
- `404` `{"code": "STREAMER_NOT_FOUND"}`
- `500`

## Изменения в базе

| Таблица | Изменение |
|---|---|
| `record` | записи `RECORDING` и `PAUSED` переходят в `FINISHED` с причиной `RECORDING_DISABLED`. У записей всех удалённых каналов `channel_id` становится `NULL` |
| `channel` | удаляются каналы всех выбранных стримеров |
| `streamer` | удаляются строки всех выбранных стримеров |

Строки сегментов остаются для докачки. Задания создаёт [Создание заданий на сборку](create-build-tasks.md).

## Проверки

- `ids` нет, он пустой или в нём строка — `422`, никто не удалён.
- Выбраны стримеры 3 и 7, стримера 7 в базе уже нет. Ответ `404 STREAMER_NOT_FOUND`, стример 3 на месте, его запись идёт.
- Выбраны стримеры 3 и 7. После `204` обоих и их каналов в базе нет, остальные стримеры и их записи на месте.
- У стримера 3 идёт запись, у 7 — пауза. Обе записи переходят в `FINISHED` с причиной `RECORDING_DISABLED`.
- Транзакция не прошла — `500`, на месте оба стримера, их проверки идут дальше.
- Стримера удалили до первого задания на сборку. Home докачивает его сегменты, получает задания и собирает видео. Recorder удаляет запись, когда создал её последнее задание.
- После `204` синхронизация была выключена или Home перезапустили. Home докачивает оставшиеся записи: имя для MP4, сайт и UUID сохранены в `record`.
