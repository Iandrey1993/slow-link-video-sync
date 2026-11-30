"""Хук Claude Code: после правки файла в папке docs запускает docs/tools/check.py.
Ошибки проверки уходят в stderr с кодом 2 — Claude Code показывает их Claude, и он обязан исправить."""
import json
import os
import subprocess
import sys

data = json.load(sys.stdin)
path = (data.get('tool_input') or {}).get('file_path', '').replace('\\', '/')
if '/docs/' not in path:
    sys.exit(0)

check = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'check.py')
env = dict(os.environ, PYTHONIOENCODING='utf-8')
r = subprocess.run([sys.executable, check], capture_output=True, text=True, encoding='utf-8', env=env)
if r.returncode != 0:
    sys.stderr.reconfigure(encoding='utf-8')
    sys.stderr.write('Проверка аналитики docs не прошла, исправь:\n' + r.stdout)
    sys.exit(2)
