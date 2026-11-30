# Удаление кук канала

`DELETE /v1/channels/{id}/cookies`.

Сценарии [S-09](../../../system/architecture.html#S-09), [S-10](../../../system/architecture.html#S-10). Правила [BR-24](../../../system/architecture.html#BR-24), [BR-25](../../../system/architecture.html#BR-25).

## Вход

`DELETE /v1/channels/{id}/cookies`

Тела нет.

## Алгоритм

1. `id` — целое из пути, ID канала. Неверный тип — `422`. Если канала нет, вернуть `404 CHANNEL_NOT_FOUND`.
2. Удалить `data/cookies/<channel_id>.txt`, если файл есть. Очистить статус авторизации.
3. При следующей [проверке стрима](check-stream.md) адаптер получит `cookies: null`.

## Выход

`204 No Content`

Ошибки:

- `422`
- `404` `{"code": "CHANNEL_NOT_FOUND"}`

## Изменения в базе

| Таблица | Изменение |
|---|---|
| `channel` | `auth_status` получает `NULL` |

## Проверки

- Некорректный тип ID — `422`, неизвестный канал — `404 CHANNEL_NOT_FOUND`.
- У существующего канала файл и статус очищаются. Повторное удаление даёт `204`.
