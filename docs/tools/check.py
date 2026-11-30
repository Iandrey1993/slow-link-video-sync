"""Проверка структуры аналитики в docs.

Запуск из корня репозитория: python docs/tools/check.py
Код выхода 1, если есть ошибки. Проверяет:
- README системы: ровно 12 разделов arc42 по порядку, ADR в разделе 9 по формату;
- функции сервисов: обязательные разделы по порядку и ссылка на сценарий;
- README сервисов: ссылка на элемент карты;
- model.js: все id, на которые ссылаются, существуют; правила и связи где-то используются;
- model.en.js: та же структура, что у model.js, отличаются только тексты;
- ссылки в .md: файлы и разделы существуют, ссылки на карту ведут на существующие id.
"""
import os
import re
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
SYSTEM = os.path.join(ROOT, 'system')
SERVICES = os.path.join(ROOT, 'services')

ARC42 = [
    '1. Введение и цели', '2. Ограничения', '3. Контекст и границы', '4. Стратегия решения',
    '5. Строительные блоки', '6. Сценарии работы', '7. Развёртывание', '8. Сквозные концепции',
    '9. Архитектурные решения', '10. Требования к качеству', '11. Риски и технический долг', '12. Глоссарий',
]
ARC42_PREFIX = ['Как читать']          # разрешено перед разделом 1
# разделы функции по порядку; False — необязательный
FUNCTION_SECTIONS = [('Вход', True), ('Алгоритм', True), ('Выход', True), ('Вызовы других сервисов', False),
                     ('Изменения в базе', True), ('Настройки', False), ('Проверки', True)]


SCREEN_SECTIONS = ['Что показывает', 'Действия', 'Состояния', 'Проверки']


def function_sections_ok(got):
    i = 0
    for name, required in FUNCTION_SECTIONS:
        if i < len(got) and got[i] == name:
            i += 1
        elif required:
            return False
    return i == len(got)

errors, warnings = [], []


def rel(p):
    return os.path.relpath(p, ROOT).replace('\\', '/')


def read(p):
    with open(p, encoding='utf-8') as f:
        return f.read()


def strip_code(text):
    """Убирает блоки ``` из текста, чтобы не путать их содержимое с заголовками и ссылками."""
    return re.sub(r'```.*?```', '', text, flags=re.S)


def headings(text, level):
    return re.findall(r'^' + '#' * level + r' (.+?)\s*$', strip_code(text), re.M)


def slug(h):
    h = h.strip().lower()
    h = re.sub(r'[^\w\- ]', '', h)
    return h.replace(' ', '-')


# ---------------------------------------------------------------- model.js
model_path = os.path.join(SYSTEM, 'model.js')
model = read(model_path)
defined = set(re.findall(r"\bid: '([^']+)'", model))
refs = []
for key in ('from', 'to', 'group', 'fn'):
    refs += [(key, x) for x in re.findall(r"\b" + key + r": '([^']+)'", model)]
for key in ('links', 'rules', 'elements', 'stores', 'related'):
    for body in re.findall(r"\b" + key + r": \[((?:\s*'[^']*',?\s*)*)\]", model):
        refs += [(key, x) for x in re.findall(r"'([^']+)'", body)]
for key, x in refs:
    if x not in defined:
        errors.append(f'model.js: {key} ссылается на несуществующий id «{x}»')

used_rules = set()
for body in re.findall(r"\brules: \[((?:\s*'[^']*',?\s*)*)\]", model):
    used_rules |= set(re.findall(r"'([^']+)'", body))
for rid in re.findall(r"\{ id: '(BR-\d+)'", model):
    if rid not in used_rules:
        warnings.append(f'model.js: правило {rid} нигде не применяется')
used_links = set()
for body in re.findall(r"\blinks: \[((?:\s*'[^']*',?\s*)*)\]", model):
    used_links |= set(re.findall(r"'([^']+)'", body))
for lid in re.findall(r"id: '([^']+)', from:", model):
    if lid not in used_links:
        warnings.append(f'model.js: связь {lid} не участвует ни в одном сценарии')
for doc in re.findall(r"\bdoc: '([^']+)'", model):
    target = os.path.normpath(os.path.join(SYSTEM, doc.split('#')[0]))
    if not os.path.exists(target):
        errors.append(f'model.js: doc ведёт на несуществующий файл {doc}')

# ---------------------------------------------------------------- model.en.js
# Английская карта — полная копия model.js с переведёнными текстами. Всё, кроме текстов, должно совпадать:
# id, координаты, связи, шаги, ссылки на правила, значения настроек, пути к описаниям.
TEXT_KEYS = {'title', 'sub', 'subtitle', 'note', 'purpose', 'text', 'trigger', 'result', 'label', 'protocol',
             'auth', 'where', 'call'}
TEXT_CONTAINERS = {'types', 'linkKinds', 'duties', 'notes', 'fields'}
JS_TOKEN = re.compile(r"""//[^\n]*|'(?:\\.|[^'\\])*'|[A-Za-z_$][\w$]*|-?\d+(?:\.\d+)?|[{}\[\]:,=;.]|\s+""")


def model_skeleton(text):
    """Токены модели, где каждая строка-текст заменена на <T>. Возвращает [(токен, номер строки)]."""
    out, stack, key, pos, line = [], [], None, 0, 1
    while pos < len(text):
        m = JS_TOKEN.match(text, pos)
        if not m:
            raise ValueError(f'нераспознанный символ в строке {line}: {text[pos:pos + 20]!r}')
        tok = m.group(0)
        pos = m.end()
        at = line
        line += tok.count('\n')
        if tok.isspace() or tok.startswith('//'):
            continue
        if tok in '{[':
            stack.append(key)
            key = None
        elif tok in '}]':
            if stack:
                stack.pop()
            key = None
        elif tok == ',':
            key = None
        elif tok.startswith("'"):
            if key in TEXT_KEYS or TEXT_CONTAINERS & set(stack):
                out.append(('<T>', at))
                continue
        elif re.match(r'[A-Za-z_$]', tok) and JS_TOKEN.match(text, pos) and text[pos:pos + 1] == ':':
            key = tok
        out.append((tok, at))
    return out


en_path = os.path.join(SYSTEM, 'model.en.js')
if not os.path.exists(en_path):
    errors.append('model.en.js: файла нет, английская карта не откроется')
else:
    en = read(en_path)
    try:
        ru_skel, en_skel = model_skeleton(model), model_skeleton(en)
    except ValueError as e:
        errors.append(f'model.js / model.en.js: {e}')
    else:
        for i, (a, b) in enumerate(zip(ru_skel, en_skel)):
            if a[0] != b[0]:
                errors.append(f'model.en.js: структура расходится с model.js — строка {b[1]} «{b[0]}», '
                              f'в model.js строка {a[1]} «{a[0]}»')
                break
        else:
            if len(ru_skel) != len(en_skel):
                errors.append('model.en.js: структура расходится с model.js — разная длина')
        for s in re.findall(r"'(?:\\.|[^'\\])*'", re.sub(r'//[^\n]*', '', en)):
            if re.search('[А-Яа-яЁё]', s):
                warnings.append(f'model.en.js: русский текст в переводе: {s[:60]}')

# ---------------------------------------------------------------- README системы
readme_path = os.path.join(SYSTEM, 'README.md')
readme = read(readme_path)
h2 = headings(readme, 2)
body_h2 = [h for h in h2 if h not in ARC42_PREFIX]
if body_h2 != ARC42:
    errors.append('system/README.md: разделы второго уровня должны быть ровно разделами arc42 по порядку.\n'
                  f'    Есть:    {body_h2}\n    Ожидаю: {ARC42}')
prefix = h2[:len(h2) - len(body_h2)] if body_h2 == h2[-len(body_h2):] else None
if prefix is None or any(h not in ARC42_PREFIX for h in prefix):
    errors.append('system/README.md: перед разделом 1 разрешён только раздел «Как читать»')

part9 = re.search(r'^## 9\. .*?(?=^## 10\.)', strip_code(readme), re.S | re.M)
if part9:
    for block in re.split(r'^### ', part9.group(0), flags=re.M)[1:]:
        title = block.splitlines()[0]
        if not re.match(r'ADR-\d{2}\. ', title):
            errors.append(f'system/README.md: в разделе 9 заголовок не по формату «ADR-NN. Название»: {title}')
        if '**Решение.**' not in block:
            errors.append(f'system/README.md: в {title.split(".")[0]} нет строки «**Решение.**»')

# ---------------------------------------------------------------- сервисы и функции
for svc in sorted(os.listdir(SERVICES)):
    svc_dir = os.path.join(SERVICES, svc)
    if not os.path.isdir(svc_dir):
        continue
    svc_readme = os.path.join(svc_dir, 'README.md')
    if not os.path.exists(svc_readme):
        errors.append(f'{rel(svc_dir)}: нет README.md')
    elif 'architecture.html#' not in read(svc_readme):
        errors.append(f'{rel(svc_readme)}: нет ссылки на элемент карты (architecture.html#...)')
    fn_dir = os.path.join(svc_dir, 'functions')
    if not os.path.isdir(fn_dir):
        continue
    for fn in sorted(os.listdir(fn_dir)):
        if not fn.endswith('.md'):
            continue
        p = os.path.join(fn_dir, fn)
        text = read(p)
        got = headings(text, 2)
        if not function_sections_ok(got):
            want = ', '.join(n if r else f'[{n}]' for n, r in FUNCTION_SECTIONS)
            errors.append(f'{rel(p)}: разделы функции по порядку: {want} (в скобках необязательные), есть {got}')
        intro = strip_code(text).split('\n## ')[0]
        if not re.search(r'architecture\.html#S-\d+', intro):
            errors.append(f'{rel(p)}: в шапке нет ссылки на сценарий (architecture.html#S-NN)')
        if fn[:-3] not in read(svc_readme):
            warnings.append(f'{rel(p)}: функция не указана в README сервиса')
        if f'services/{svc}/functions/{fn}' not in model:
            warnings.append(f'{rel(p)}: функции нет в functions элемента на карте (model.js)')
    scr_dir = os.path.join(svc_dir, 'screens')
    if os.path.isdir(scr_dir):
        for fn in sorted(os.listdir(scr_dir)):
            if not fn.endswith('.md'):
                continue
            p = os.path.join(scr_dir, fn)
            text = read(p)
            got = headings(text, 2)
            if got != SCREEN_SECTIONS:
                errors.append(f'{rel(p)}: разделы экрана должны быть {SCREEN_SECTIONS}, есть {got}')
            if 'architecture.html#' not in strip_code(text).split(chr(10) + '## ')[0]:
                errors.append(f'{rel(p)}: в шапке нет ссылки на карту (architecture.html#...)')
            if fn[:-3] not in read(svc_readme):
                warnings.append(f'{rel(p)}: экран не указан в README приложения')

# ---------------------------------------------------------------- ссылки в .md
for d, _, files in os.walk(ROOT):
    for name in files:
        if not name.endswith('.md'):
            continue
        p = os.path.join(d, name)
        for m in re.finditer(r'\]\(([^)\s]+)\)', strip_code(read(p))):
            link = m.group(1)
            if re.match(r'[a-z]+:', link):
                continue
            file, _, anchor = link.partition('#')
            target = os.path.normpath(os.path.join(d, file)) if file else p
            if not os.path.exists(target):
                errors.append(f'{rel(p)}: ссылка на несуществующий файл {link}')
                continue
            if not anchor:
                continue
            if target.endswith('.md'):
                anchors = {slug(h) for lv in range(1, 7) for h in headings(read(target), lv)}
                if anchor not in anchors:
                    errors.append(f'{rel(p)}: нет раздела #{anchor} в {rel(target)}')
            elif target.endswith('architecture.html'):
                item = anchor.split('/')[0]
                if item not in defined:
                    errors.append(f'{rel(p)}: на карте нет пункта #{item}')

# ---------------------------------------------------------------- согласованность данных
def section(text, title_re):
    """Текст раздела второго уровня, заголовок которого подходит под title_re."""
    m = re.search(r'^## ' + title_re + r'.*?(?=^## |\Z)', text, re.S | re.M)
    return m.group(0) if m else ''


def md_tables(text):
    """Таблицы Markdown: список (заголовки, строки), ячейки без обрамляющих пробелов."""
    out, lines = [], text.splitlines()
    i = 0
    while i < len(lines) - 1:
        if lines[i].lstrip().startswith('|') and re.match(r'^\s*\|?\s*:?-{2,}', lines[i + 1]):
            row = lambda l: [c.strip() for c in l.strip().strip('|').split('|')]
            head, rows = row(lines[i]), []
            i += 2
            while i < len(lines) and lines[i].lstrip().startswith('|'):
                rows.append(row(lines[i]))
                i += 1
            out.append((head, rows))
        else:
            i += 1
    return out


def parse_schema(readme):
    """Схема из раздела «База»: {таблица: {колонка: тип или None}}; None вместо словаря — колонки не описаны."""
    base = strip_code(section(readme, r'База'))
    tables, lines = {}, base.splitlines()
    for i, line in enumerate(lines):
        if not line.startswith('**'):
            continue
        names = re.findall(r'\*\*(\w+)\*\*', line)
        head = line.split('—')[0]
        names = re.findall(r'\*\*(\w+)\*\*', head) or names
        inline = re.findall(r'`(\w+)`', line.split(':', 1)[1]) if ':' in line else []
        cols = None
        j = i + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j < len(lines) and lines[j].lstrip().startswith('| Колонка'):
            cols = {}
            for _, rows in md_tables('\n'.join(lines[j:])):
                for r in rows:
                    if len(r) < 2:
                        continue
                    for c in re.findall(r'`(\w+)`', r[0]):
                        cols[c] = r[1].split(',')[0].strip().upper()
                break
        elif inline:
            cols = {c: None for c in inline}
        for n in names:
            tables[n] = cols
    return tables


def endpoint_key(s):
    s = re.sub(r'\?.*$', '', s.strip('` '))
    return re.sub(r'/(\d+|\{\w+\})', '/{id}', s)


calls = {}   # запрос → [(файл, тело, ответ)]
all_schemas = {}
for svc in sorted(os.listdir(SERVICES)):
    pth = os.path.join(SERVICES, svc, 'README.md')
    if os.path.exists(pth):
        all_schemas[svc] = parse_schema(read(pth))


def find_table(own, t):
    """Таблица t: сначала в своей схеме, потом в схемах других сервисов."""
    if t in own:
        return own[t], True
    for sch in all_schemas.values():
        if t in sch:
            return sch[t], True
    return None, False


for svc in sorted(os.listdir(SERVICES)):
    svc_readme = os.path.join(SERVICES, svc, 'README.md')
    if not os.path.exists(svc_readme):
        continue
    readme_text = read(svc_readme)
    schema = parse_schema(readme_text)

    # схема: колонки связи и одинаковые колонки
    same_name = {}
    for t, cols in schema.items():
        for c, typ in (cols or {}).items():
            if typ:
                same_name.setdefault(c, set()).add(typ)
            parts = c.split('_')
            for k in range(1, len(parts)):
                ref_t, ref_c = '_'.join(parts[:k]), '_'.join(parts[k:])
                ref_cols, found = find_table(schema, ref_t)
                if ref_t == t or not found:
                    continue
                if ref_cols is None:
                    break
                if ref_c not in ref_cols:
                    if c.endswith('_id') and '_' not in c[:-3]:
                        errors.append(f'{rel(svc_readme)}: {t}.{c} ссылается на {ref_t}.{ref_c}, а такой колонки нет')
                    break
                if typ and ref_cols[ref_c] and typ != ref_cols[ref_c]:
                    errors.append(f'{rel(svc_readme)}: тип {t}.{c} ({typ}) не совпадает с {ref_t}.{ref_c} ({ref_cols[ref_c]})')
                break
            else:
                if c.endswith('_id') and '_' not in c[:-3] and not find_table(schema, c[:-3])[1]:
                    errors.append(f'{rel(svc_readme)}: {t}.{c} — колонка связи, но таблицы {c[:-3]} нет в схеме')
    for c, types in same_name.items():
        if len(types) > 1:
            errors.append(f'{rel(svc_readme)}: колонка {c} в разных таблицах разного типа: {sorted(types)}')

    def check_col(where, t, c):
        if t in schema and schema[t] is not None and c not in schema[t]:
            errors.append(f'{where}: в таблице {t} нет колонки {c}')

    # вызовы, описанные в README сервиса
    for head, rows in md_tables(strip_code(readme_text)):
        if 'Запрос' in head and 'Тело' in head:
            qi, bi = head.index('Запрос'), head.index('Тело')
            ai = head.index('Ответ') if 'Ответ' in head else None
            for r in rows:
                if len(r) > max(qi, bi):
                    calls.setdefault(endpoint_key(r[qi]), []).append((rel(svc_readme), r[bi], r[ai] if ai is not None else None))

    fn_dir = os.path.join(SERVICES, svc, 'functions')
    if not os.path.isdir(fn_dir):
        continue
    for fn in sorted(os.listdir(fn_dir)):
        if not fn.endswith('.md'):
            continue
        p = os.path.join(fn_dir, fn)
        text = read(p)
        where = rel(p)
        # SQL
        for sql in re.findall(r'```sql\n(.*?)```', text, re.S):
            alias = {}
            for t, a in re.findall(r'\b(?:FROM|JOIN|INTO|UPDATE)\s+(\w+)(?:\s+(?!ON\b|WHERE\b|JOIN\b|LEFT\b|SET\b|USING\b)(\w+))?', sql, re.I):
                if t not in schema:
                    errors.append(f'{where}: в SQL таблица {t}, а её нет в схеме базы')
                alias[t] = t
                if a:
                    alias[a] = t
            for a, c in re.findall(r'\b(\w+)\.(\w+)\b', sql):
                if a in alias:
                    check_col(where + ' (SQL)', alias[a], c)
        # «Алгоритм»: таблица.колонка в коде
        algo = strip_code(section(text, r'Алгоритм'))
        for span in re.findall(r'`([^`]+)`', algo):
            for t, c in re.findall(r'\b(\w+)\.(\w+)\b(?!\()', span):
                check_col(where + ' (Алгоритм)', t, c)
        # колонка «Откуда» и «Изменения в базе»
        for head, rows in md_tables(strip_code(text)):
            if 'Откуда' in head:
                k = head.index('Откуда')
                for r in rows:
                    for t, c in re.findall(r'`(\w+)\.(\w+)`', r[k] if k < len(r) else ''):
                        check_col(where + ' (Откуда)', t, c)
        for head, rows in md_tables(strip_code(section(text, r'Изменения в базе'))):
            for r in rows:
                for t in re.findall(r'`(\w+)`', r[0]):
                    if t not in schema:
                        errors.append(f'{where}: в «Изменениях в базе» таблица {t}, а её нет в схеме базы')
        # вызовы других сервисов
        for head, rows in md_tables(strip_code(text)):
            if 'Запрос' in head and 'Тело' in head:
                qi, bi = head.index('Запрос'), head.index('Тело')
                ai = head.index('Ответ') if 'Ответ' in head else None
                for r in rows:
                    if len(r) > max(qi, bi):
                        calls.setdefault(endpoint_key(r[qi]), []).append((where, r[bi], r[ai] if ai is not None else None))

    # настройки: конфиг сервиса и вкладка «Настройки» карты
    model_settings = dict(re.findall(r"\{ id: '([A-Z_]+)', value: '([^']*)'", model))
    for head, rows in md_tables(strip_code(section(readme_text, r'Конфиг'))):
        for r in rows:
            for name in re.findall(r'`([A-Z_]+)`', r[0]):
                if name not in model_settings:
                    errors.append(f'{rel(svc_readme)}: настройки {name} нет во вкладке «Настройки» model.js')
                elif len(r) > 1 and r[1].strip('`') != model_settings[name]:
                    errors.append(f'{rel(svc_readme)}: значение {name} по умолчанию {r[1]}, а в model.js {model_settings[name]}')

norm = lambda s: re.sub(r'\s+', '', s or '')
for key, uses in calls.items():
    bodies = {norm(b) for _, b, _ in uses}
    answers = {norm(a) for _, _, a in uses if a is not None}
    if len(bodies) > 1 or len(answers) > 1:
        errors.append(f'запрос {key} описан по-разному: ' + '; '.join(f'{w}: тело {b}, ответ {a}' for w, b, a in uses))

# ---------------------------------------------------------------- вопросы в ожидании решения
part11 = section(readme, r'11\. ')
defined_q = {}
for m in re.finditer(r'^- \*\*(Q-\d{2})\. (.*)$', part11, re.M):
    defined_q[m.group(1)] = m.group(2)
    if '*Ждёт решения.*' not in m.group(2):
        errors.append(f'system/README.md: вопрос {m.group(1)} без пометки «*Ждёт решения.*»')
for d, _, files in os.walk(ROOT):
    for name in files:
        if not name.endswith(('.md', '.js')):
            continue
        p = os.path.join(d, name)
        for q in set(re.findall(r'Q-\d{2}', read(p))):
            if q not in defined_q:
                errors.append(f'{rel(p)}: ссылка на вопрос {q}, а в разделе 11 README системы его нет')
if defined_q:
    print(f'Вопросов в ожидании решения: {len(defined_q)}')

# ---------------------------------------------------------------- итог
for w in warnings:
    print('предупреждение:', w)
for e in errors:
    print('ОШИБКА:', e)
print(f'Итого: ошибок {len(errors)}, предупреждений {len(warnings)}')
sys.exit(1 if errors else 0)
