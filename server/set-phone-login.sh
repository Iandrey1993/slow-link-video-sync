#!/usr/bin/env bash
# Логин и пароль страницы для телефона (BR-13, BR-31): спрашивает их здесь и ставит на сервер.
# Пароль никуда не записывается открытым текстом: на сервере из него делается хеш bcrypt,
# в recorder.env попадают логин и хеш, затем Caddy перезапускается.
#
#   bash server/set-phone-login.sh root@<адрес-сервера>
set -euo pipefail
HOST="${1:?укажите сервер: bash server/set-phone-login.sh root@<адрес-сервера>}"

read -rp "Логин для телефона: " LOGIN
if [[ -z "$LOGIN" || "$LOGIN" =~ [[:space:]:] ]]; then
  echo "Логин не должен быть пустым и не должен содержать пробелы и двоеточие."; exit 1
fi
read -rsp "Пароль: " PASS; echo
read -rsp "Пароль ещё раз: " PASS2; echo
if [[ -z "$PASS" || "$PASS" != "$PASS2" ]]; then
  echo "Пароли пустые или не совпали."; exit 1
fi

# Логин и пароль идут на сервер через stdin зашифрованного SSH, не в командной строке.
printf '%s\n%s\n' "$LOGIN" "$PASS" | ssh "$HOST" 'set -euo pipefail
cd /opt/camrec
IFS= read -r LOGIN
IFS= read -r PASS
HASH=$(docker run --rm caddy:2.10.2 caddy hash-password --plaintext "$PASS")
unset PASS
python3 - "$LOGIN" "$HASH" <<EOF
import sys, re
login, h = sys.argv[1], sys.argv[2].strip()
assert h.startswith("\$2"), "caddy не выдал хеш"
p = "recorder.env"
s = open(p, encoding="utf-8").read()
# docker compose подставляет свои переменные вместо \$: каждый \$ хеша пишется дважды.
s = re.sub(r"(?m)^WEB_USER=.*\$", lambda m: "WEB_USER=" + login, s)
s = re.sub(r"(?m)^WEB_PASSWORD_HASH=.*\$", lambda m: "WEB_PASSWORD_HASH=" + h.replace("\$", "\$\$"), s)
open(p, "w", encoding="utf-8").write(s)
EOF
docker compose up -d --force-recreate caddy >/dev/null 2>&1
sleep 4
IP=$(grep -m1 -oE "^https://[0-9.]+" Caddyfile | cut -d/ -f3)
CODE=$(curl -sk -o /dev/null -w "%{http_code}" "https://$IP/" || true)
echo "Caddy перезапущен. Без пароля страница отвечает: $CODE (должно быть 401)."
'
echo "Готово. Откройте на телефоне https://${HOST#*@}/ и войдите с этим логином и паролем."
