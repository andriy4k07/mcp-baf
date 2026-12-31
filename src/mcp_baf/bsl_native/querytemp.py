"""UnusedTempTableField: мини-разбор пакета запросов (спека bsl-language-server#5125, поведение, не код).

Не парсер языка запросов: всё непонятное означает молчание по пакету или таблице.
"""

from __future__ import annotations

import re

from mcp_baf.bsl_native.lexer import Diagnostic
from mcp_baf.bsl_native.parser import BARE_STOP

_TOKEN = re.compile(r'(?P<skip>\s+|//[^\n]*)|(?P<string>"(?:[^"]|"")*")|(?P<param>&\w+)'
                    r'|(?P<word>[^\W\d]\w*)|(?P<number>\d+(?:\.\d+)?)|(?P<punct><>|<=|>=|[;(),.*{}=<>+\-/])')


def _words(*pairs):
    """Русские и английские написания ключевых слов -> английское."""
    return {word: english for english, russian in pairs for word in (english, russian)}


KEYWORDS = _words(
    ('select', 'выбрать'), ('distinct', 'различные'), ('top', 'первые'), ('allowed', 'разрешенные'),
    ('into', 'поместить'), ('append', 'добавить'), ('from', 'из'), ('as', 'как'), ('where', 'где'),
    ('group', 'сгруппировать'), ('order', 'упорядочить'), ('having', 'имеющие'), ('union', 'объединить'),
    ('all', 'все'), ('totals', 'итоги'), ('index', 'индексировать'), ('left', 'левое'), ('right', 'правое'),
    ('full', 'полное'), ('inner', 'внутреннее'), ('join', 'соединение'), ('on', 'по'), ('for', 'для'),
    ('autoorder', 'автоупорядочивание'), ('drop', 'уничтожить'), ('end', 'конец'), ('null', 'null'),
    ('true', 'истина'), ('false', 'ложь'), ('undefined', 'неопределено'), ('not', 'не'),
)
_LITERALS = {'null', 'true', 'false', 'undefined', 'end'}
_LIST_END = {'into', 'from', 'where', 'group', 'order', 'having', 'union', 'totals', 'index', 'for', 'autoorder'}
# Эти идентификаторы делают чтения таблиц невидимыми из текста пакета.
_EXTERNAL = {'менеджервременныхтаблиц', 'temptablesmanager',
             'выполнитьпакетспромежуточнымиданными', 'executebatchwithintermediatedata'}


class _Word:
    def __init__(self, kind, text, position):
        self.kind, self.text, self.position = kind, text, position
        self.key = text.casefold()
        self.keyword = KEYWORDS.get(self.key) if kind == 'word' else None


def _unquote(parts):
    """Текст запроса из BSL-литералов и позиция (строка, колонка) каждого символа."""
    text, positions = [], []
    for token, newline_before in parts:
        line, column = token.line, token.column + 1
        if newline_before:
            text.append('\n')
            positions.append((line, column))
        for number, raw in enumerate(token.text[1:-1].split('\n')):
            if number:
                line, column = line + 1, 1
                stripped = raw.lstrip()
                if not stripped.startswith('|'):
                    continue
                text.append('\n')
                positions.append((line, column))
                column += len(raw) - len(stripped) + 1
                raw = stripped[1:]
            offset = 0
            while offset < len(raw):
                width = 2 if raw.startswith('""', offset) else 1
                text.append(raw[offset])
                positions.append((line, column + offset))
                offset += width
            column += len(raw)
    return ''.join(text), positions


def _queries(tokens):
    """Литералы, присвоенные X.Текст или переданные в Новый Запрос(...)."""
    code = [t for t in tokens if t.kind not in {'comment', 'annotation', 'directive'}]

    def literal(i):
        parts, newline = [], False
        while code[i].kind == 'string':
            parts.append((code[i], newline))
            i += 1
            newline = code[i].kind != '+'
            if not newline:
                i += 1
                if code[i].kind != 'string':
                    return [], i
        return parts, i

    # Чужой объект Запрос (параметр, переменная модуля) может нести внешний менеджер таблиц.
    found, tainted, created, scope = [], set(), set(), 0
    for i, token in enumerate(code):
        if token.kind in {'procedure', 'function'}:
            scope += 1
        word = token.text.casefold()
        if word in {'текст', 'text'} and i > 1 and code[i - 1].kind == '.':
            receiver = (scope, code[i - 2].text.casefold())
            parts, end = literal(i + 2) if code[i + 1].kind == '=' else ([], i)
            if parts and code[end].kind in BARE_STOP:
                if receiver in created:
                    found.append((receiver, parts))
            else:
                # Текст дочитывается или собирается динамически: его читатели неизвестны.
                tainted.add(receiver)
        elif token.kind == 'new' and code[i + 1].text.casefold() in {'запрос', 'query'}:
            receiver = (scope, code[i - 2].text.casefold() if i > 1 and code[i - 1].kind == '=' else None)
            created.add(receiver)
            parts, end = literal(i + 3) if code[i + 2].kind == '(' else ([], i)
            if parts and code[end].kind == ')':
                found.append((receiver, parts))
    return [parts for receiver, parts in found if receiver not in tainted]


def _lex(text):
    words, offset = [], 0
    while offset < len(text):
        match = _TOKEN.match(text, offset)
        if not match or match.group() in {'{', '}'}:
            return None
        if match.lastgroup != 'skip':
            words.append(_Word(match.lastgroup, match.group(), offset))
        offset = match.end()
    return words


def _split(words):
    statements, current, depth = [], [], 0
    for word in words:
        depth += {'(': 1, ')': -1}.get(word.text, 0)
        if word.text == ';' and not depth:
            statements.append(current)
            current = []
        else:
            current.append(word)
    statements.append(current)
    return [s for s in statements if s]


def _depths(statement):
    depth = 0
    for word in statement:
        if word.text == ')':
            depth -= 1
        yield depth
        if word.text == '(':
            depth += 1


def _field_name(item):
    """Имя колонки элемента списка выборки; None — не определено."""
    if not item or item[-1].kind != 'word' or item[-1].keyword in _LITERALS:
        return None
    if len(item) > 1:
        previous = item[-2]
        if previous.keyword == 'as' or previous.text == ')' or previous.keyword == 'end':
            return item[-1]
        if previous.text != '.' and not (previous.kind == 'word' and previous.keyword is None):
            return None
    path = item[:-1] if len(item) > 1 and item[-2].kind == 'word' else item
    # Одиночный путь (с необязательным псевдонимом без КАК).
    if all(w.kind == 'word' if i % 2 == 0 else w.text == '.' for i, w in enumerate(path)) and len(path) % 2:
        return item[-1]
    return None


def _into(statement):
    """(имя, колонки, различные-или-объединение, ссылки из порядка/индекса/итогов) для ПОМЕСТИТЬ."""
    top = [(i, w) for i, (w, depth) in enumerate(zip(statement, _depths(statement))) if not depth]
    into = next((i for i, w in top if w.keyword == 'into'), None)
    if into is None or into + 1 >= len(statement):
        return None
    start = 1
    while start < len(statement) and statement[start].keyword in {'distinct', 'allowed', 'top'}:
        start += 2 if statement[start].keyword == 'top' else 1
    fields, item = [], []
    for word, depth in zip(statement[start:], list(_depths(statement))[start:]):
        if not depth and (word.text == ',' or word.keyword in _LIST_END):
            fields.append(_field_name(item))
            item = []
            if word.text != ',':
                break
        else:
            item.append(word)
    dedupe = any(w.keyword == 'distinct' for w in statement[:start]) or any(
        w.keyword == 'union' and (i + 1 >= len(statement) or statement[i + 1].keyword != 'all') for i, w in top)
    # Порядок, индекс и итоги ссылаются на колонки самой выборки: без них запрос сломается.
    tail = next((i for i, w in top if w.keyword in {'order', 'index', 'totals'}), len(statement))
    used = {w.key for w in statement[tail:] if w.kind == 'word'}
    return statement[into + 1], [f for f in fields if f], dedupe, used


def _sources(statement):
    """(индекс имени, имя, псевдоним) источников вида <Имя> после ИЗ/СОЕДИНЕНИЕ."""
    for start, keyword in enumerate(statement):
        if keyword.keyword not in {'from', 'join'}:
            continue
        i = start + 1
        while i < len(statement):
            first, segments = i, 0
            if statement[i].kind == 'word':
                segments = 1
                i += 1
                while i + 1 < len(statement) and statement[i].text == '.':
                    i += 2
                    segments += 1
            if i < len(statement) and statement[i].text == '(':
                segments += 1
                depth = 0
                while i < len(statement):
                    depth += {'(': 1, ')': -1}.get(statement[i].text, 0)
                    i += 1
                    if not depth:
                        break
            if i < len(statement) and statement[i].keyword == 'as':
                i += 1
            alias = None
            if i < len(statement) and statement[i].kind == 'word' and statement[i].keyword is None:
                alias = statement[i].key
                i += 1
            if segments == 1 and statement[first].kind == 'word':
                yield first, statement[first].key, alias or statement[first].key
            if i < len(statement) and statement[i].text == ',':
                i += 1
                continue
            break


def _reads_star(statement):
    for i, word in enumerate(statement):
        if word.text == '*':
            previous = statement[i - 1]
            if previous.text == '.' or previous.keyword in {'select', 'distinct', 'allowed'} \
                    or previous.text in {',', '('} or (i > 1 and statement[i - 2].keyword == 'top'):
                return True
    return False


def _check_packet(text, positions):
    words = _lex(text)
    if not words:
        return
    statements = _split(words)
    if any(s[0].keyword not in {'select', 'drop'} or any(w.keyword == 'append' for w in s) for s in statements):
        return
    selects = [s for s in statements if s[0].keyword == 'select']
    produced = [p for p in map(_into, selects) if p]
    names = [name.key for name, *_ in produced]
    for name, fields, dedupe, used in produced:
        table = name.key
        if dedupe or names.count(table) > 1:
            continue
        readers, unclear = [], False
        for statement in selects:
            sources = list(_sources(statement))
            found = [(i, alias) for i, source, alias in sources if source == table]
            aliases = {alias for _, alias in found}
            for i, word in enumerate(statement):
                # Имя таблицы вне известных позиций — конструкция непонятна.
                if (word.kind == 'word' and word.key == table and i not in {index for index, _ in found}
                        and word is not name and (i == 0 or statement[i - 1].text != '.' and statement[i - 1].keyword != 'as')
                        and (i + 1 >= len(statement) or statement[i + 1].text != '.')
                        and not (i and statement[i - 1].kind == 'word' and statement[i - 1].keyword is None)):
                    unclear = True
            if found:
                readers.append((statement, aliases | {table}, statement[found[0][0]]))
        if unclear or not readers or any(_reads_star(statement) for statement, _, _ in readers):
            continue
        read = set(used)
        for statement, aliases, _ in readers:
            for i, word in enumerate(statement):
                if word.kind != 'word':
                    continue
                before = statement[i - 1] if i else None
                after = statement[i + 1].text if i + 1 < len(statement) else ''
                if before is not None and before.text == '.':
                    if i > 1 and statement[i - 2].key in aliases and (i < 3 or statement[i - 3].text != '.'):
                        read.add(word.key)
                elif after not in {'.', '('} and (before is None or before.keyword != 'as'):
                    read.add(word.key)
        line = positions[readers[0][2].position][0]
        for field in fields:
            if field.key not in read:
                row, column = positions[field.position]
                yield Diagnostic('UnusedTempTableField',
                                 f'Поле «{field.text}» временной таблицы «{name.text}» не читается '
                                 f'(таблица читается в строке {line})', row, column)


def unused_temp_table_fields(tokens):
    if any(t.kind == 'identifier' and t.text.casefold() in _EXTERNAL for t in tokens):
        return []
    return [d for parts in _queries(tokens) for d in _check_packet(*_unquote(parts))]
