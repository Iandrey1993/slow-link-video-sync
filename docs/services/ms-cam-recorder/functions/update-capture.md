# Захват группы стримеров

`PATCH /v1/streamers/capture`.

Сценарии [S-02](../../../system/architecture.html#S-02), [S-17](../../../system/architecture.html#S-17). Правила [BR-03](../../../system/architecture.html#BR-03), [BR-04](../../../system/architecture.html#BR-04), [BR-05](../../../system/architecture.html#BR-05).

**Где используется.**

- [Home → Захват группы](../../cam-recorder-home/README.md#захват-группы)
- [Home → Таблица стримеров](../../cam-recorder-home/README.md#таблица-стримеров)
- [Caddy → Страница для телефона](../../caddy/README.md#страница-для-телефона)

## Вход

`PATCH /v1/streamers/capture`

body

```json
{
  "ids": [
    3,
    7
  ],
  "record_enabled": true
}
```

### Используемые таблицы

Таблицы `streamer` и `record` в `recorder.db`. [Схема Recorder](../README.md#база-recorderdb)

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

1. **Проверить тело запроса.** `ids` — обязательный непустой массив целых, ID стримеров, повтор считается одним. `record_enabled` — обязательное логическое, включить или выключить «Захват».
   - Поля нет, массив пустой или тип не тот — вернуть `422` и закончить.
   - Иначе перейти к пункту 2.
2. **Найти стримеров.** Если ещё выполняется прежний запрос, который меняет «Захват», дождаться его конца. Прочитать строки `recorder.db.streamer` с `streamer.id` из `ids`.
   - Хотя бы одного стримера из `ids` в базе нет — вернуть `404 STREAMER_NOT_FOUND` и закончить. «Захват» ни у кого не меняется.
   - Все стримеры найдены — перейти к пункту 3.
3. **Сохранить.** Если `record_enabled` равен `true`, стримеров с `streamer.record_enabled = 1` дальше не учитывать: «Захват» у них уже включён, ничего с ними не делать. У остальных одной транзакцией `recorder.db` записать `streamer.record_enabled`: 1 — включить, 0 — выключить. Перейти к пункту 4.
4. **Применить.** Пройти по стримерам, у которых пункт 3 записал `streamer.record_enabled`, в порядке `ids`.
   - `record_enabled` равен `true` — запустить или разбудить [Проверку стрима](check-stream.md) стримера.
   - `record_enabled` равен `false` — остановить задачу стримера, дождаться её конца и завершить его записи с `record.status` `RECORDING` и `PAUSED` с причиной `RECORDING_DISABLED` по [обычному правилу `FINISHED`](record-stream.md#завершение-и-переход). Затем, если стримера за это время не удалили, снова запустить Проверку стрима: состояние каналов нужно и без захвата.
   - Стримеров больше нет — перейти к пункту 5.
5. Вернуть `200`, в `updated` — сколько строк `streamer` записано в пункте 3, целое.

## Выход

`200 OK`

```json
{
  "updated": 2
}
```

Ошибки:

- `422`
- `404` `{"code": "STREAMER_NOT_FOUND"}`

## Изменения в базе

| Таблица | Изменение |
|---|---|
| `streamer` | `record_enabled` у стримеров из `ids`, кроме тех, у кого при включении «Захват» уже включён |
| `record` | при выключении записи `RECORDING` и `PAUSED` получают `FINISHED`, причину `RECORDING_DISABLED` и время завершения. Recorder очищает `media_url` |

## Проверки

- `ids` нет, он пустой или в нём строка — `422`. `record_enabled` нет или это не логическое значение — `422`. Ничего не изменилось.
- `ids` равен `[3, 7]`, стримера 7 нет. Ответ `404 STREAMER_NOT_FOUND`, у стримера 3 «Захват» прежний.
- Включили у 3 и 7. Ответ `updated` равен 2, каналы обоих проверяются сразу.
- У 3 «Захват» уже включён и запись идёт, у 7 выключен. Включили у обоих. Ответ `updated` равен 1. Каналы 7 проверяются. С 3 ничего не происходит: запись продолжается, после её конца каналы проверяются по расписанию, а не сразу.
- «Захват» уже включён у всех из `ids`. Ответ `200`, `updated` равен 0.
- Выключили у 3 и 7, у 3 идёт запись, у 7 пауза. Обе записи `FINISHED` с `RECORDING_DISABLED`, скачанные сегменты остаются, состояние каналов проверяется дальше.
- `ids` равен `[3, 3]` — стример меняется один раз.
