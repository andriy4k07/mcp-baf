"""Собственные базовые проверки и консервативный форматер BSL на Python.

Никаких внешних процессов, чтения исходников с диска или записи кода.
Проверки фрагмента не заменяют компилятор платформы и полный language server.
"""

from __future__ import annotations

import re

from mcp_baf.bsl_native.lexer import IDENTIFIER, Diagnostic, lex
from mcp_baf.bsl_native.global_context import GLOBAL_CALLS, METADATA_TYPE_PREFIXES
from mcp_baf.bsl_native.parser import ParseFailure, Parser
from mcp_baf.bsl_native.querytemp import unused_temp_table_fields

MAX_SOURCE_BYTES = 2 * 1024 * 1024
DIAGNOSTIC_CODES = frozenset({
    'ParseError', 'DuplicateParameter', 'DuplicateVariable',
    'UnusedLocalVariable', 'UnreachableCode', 'EmptyExcept',
    'TrailingWhitespace', 'LineLength',
    'ReservedDeclarationName', 'LatinAndCyrillicSymbolInWord',
    'UnknownGlobalCall', 'UnknownTypeName', 'YodaConditions',
    'ExtraActualParameters', 'IncorrectUseOfStrTemplate', 'StringIndexAccess',
    'UnusedTempTableField',
})

# Курований перелік імен, які лексер BSL приймає як ідентифікатор, але компілятор
# 1С 8.3.27 відхиляє в оголошенні Функция/Процедура («Ожидается имя функции»):
# лише імена, задокументовані як методи глобального контекста цільової версії
# платформи. Правило з опису 1c-syntax/bsl-language-server#4904 (поведінка, не
# код — LGPL): не чіпати всі підряд збіги з іменами вбудованих методів без
# перевірки правил компілятора — у переліку (рівень 'error') залишаються тільки
# імена, достовірно підтверджені компілятором/документацією платформи; все
# інше з переліку вибивається. Тому тут немає ЗакрытьФорму (форма закривається
# через Форма.Закрыть(), ім'я легітимне для власного коду), ЗакрытьЗначение,
# голого Представления (метод об'єкта метаданих, не глобальний), ШаблонСтроки
# (справжній глобальний метод — СтрШаблон/StrTemplate) і Evaluate (англійська
# назва глобального Вычислить — Eval).
RESERVED_DECLARATION_NAMES = frozenset({
    name.casefold() for name in (
        'Найти', 'Find', 'Вычислить', 'Eval',
        'СтрШаблон', 'StrTemplate',
        'ЗагрузитьЗначение', 'LoadValue', 'СохранитьЗначение', 'SaveValue',
        'ПоместитьВоВременноеХранилище', 'PutToTempStorage',
        'ПолучитьИзВременногоХранилища', 'GetFromTempStorage',
        'УдалитьИзВременногоХранилища', 'DeleteFromTempStorage',
        'ОткрытьФорму', 'OpenForm', 'ОткрытьЗначение', 'OpenValue',
        'Формат', 'Format',
        'Абс', 'Abs', 'Эксп', 'Exp', 'Лог', 'Log', 'Лог10', 'Log10',
        'Квадрат', 'Sqr', 'Корень', 'Sqrt', 'Степень', 'Pow',
        'Син', 'Sin', 'Кос', 'Cos', 'Тан', 'Tan',
    )
})

# Подтверждено компилятором (#54: «Ожидается имя функции») — уровень error.
# Остальные имена выше не проверены на платформе — уровень warning; их нужно
# подтвердить на живой платформе, прежде чем повышать до error.
CONFIRMED_RESERVED_NAMES = frozenset({'найти', 'find'})

# Аналог LatinAndCyrillicSymbolInWord з 1c-syntax/bsl-language-server#4900
# (поведінка, не код — LGPL). Звичайні змішані імена (ОтправитьВPDF, ЭтоLinuxКлиент)
# не є помилкою: ловимо лише омогліфи — послідовність літер одного алфавіту, що
# ПОВНІСТЮ складається з літер, візуально ідентичних літерам іншого алфавіту, і
# впритул межує з послідовністю іншого алфавіту (ПриCоздании з латинською C).
_LATIN_LOOKALIKES = frozenset('ABCEHKMOPTXaceopxyiI')
_CYRILLIC_LOOKALIKES = frozenset('АВСЕНКМОРТХасеорхуіІ')
_SCRIPT_RUN = re.compile(r'[A-Za-z]+|[\u0400-\u04FF]+')


def _is_mixed_script(name):
    runs = list(_SCRIPT_RUN.finditer(name))
    for i, run in enumerate(runs):
        text = run.group()
        latin = text[0] < '\u0400'
        if not set(text) <= (_LATIN_LOOKALIKES if latin else _CYRILLIC_LOOKALIKES):
            continue
        # Аббревиатуры (COM, HTTP, C14N) целиком из омоглифов — не ошибка.
        if (len(text) > 1 and text.isupper()) or name[run.end():run.end() + 1].isdigit() \
                or name[max(run.start() - 1, 0):run.start()].isdigit():
            continue
        # Соседняя последовательность другого алфавита должна примыкать вплотную.
        # Предлог В между аббревиатурами (XMLВXDTO) — не омоглиф.
        near = [other.group() for other in runs[max(i - 1, 0):i + 2]
                if other is not run and (other.end() == run.start() or other.start() == run.end())]
        if near and not (not latin and any(len(w) > 1 and w.isupper() for w in near)):
            return True
    return False


def _directives(tokens):
    """Проверяет пары директив, не пытаясь вычислять условия препроцессора."""
    diagnostics, stack = [], []
    names = {
        'если': 'if', 'if': 'if', 'иначеесли': 'elsif', 'elsif': 'elsif',
        'иначе': 'else', 'else': 'else', 'конецесли': 'endif', 'endif': 'endif',
        'область': 'region', 'region': 'region',
        'конецобласти': 'endregion', 'endregion': 'endregion',
    }
    for token in tokens:
        if token.kind != 'directive':
            continue
        word = re.match(r'#\s*(\w+)', token.text)
        kind = names.get(word[1].casefold()) if word else None
        if kind in {'if', 'region'}:
            stack.append([kind, token, False])
        elif kind in {'else', 'elsif'}:
            if not stack or stack[-1][0] != 'if' or stack[-1][2]:
                diagnostics.append(Diagnostic('ParseError', 'Директива ветви без соответствующего #Если', token.line, token.column, 'error'))
            elif kind == 'else':
                stack[-1][2] = True
        elif kind in {'endif', 'endregion'}:
            expected = 'if' if kind == 'endif' else 'region'
            if not stack or stack[-1][0] != expected:
                diagnostics.append(Diagnostic('ParseError', 'Несогласованная закрывающая директива', token.line, token.column, 'error'))
            else:
                stack.pop()
    for _, token, _ in stack:
        diagnostics.append(Diagnostic('ParseError', 'Незакрытая директива препроцессора', token.line, token.column, 'error'))
    return diagnostics


# Метод _semantic уже покладається на обчислений прапорець `conditional`
# (див. придушення DuplicateVariable): код у гілкових директивах може не
# компілюватися. Те саме правило застосовуємо до ReservedDeclarationName, але
# точніше — за рядками: компілятор 1С гарантовано не компілює гілки з хибним
# літеральним умовою, а непередбачувані умови (Сервер, Клиент...) можуть
# виключити код із збірки. Тож оголошення в таких рядках не чіпаємо, тоді як
# гілки з істинним літеральним умовою лишаються під перевіркою.
PREPROCESSOR_TRUE_WORDS = frozenset({'истина', 'true'})
PREPROCESSOR_FALSE_WORDS = frozenset({'ложь', 'false'})


def _branch_state(condition_text):
    condition = condition_text.strip().rstrip('.').casefold()
    condition = re.sub(r'\s+(?:тогда|then)$', '', condition).strip()
    if condition in PREPROCESSOR_TRUE_WORDS:
        return 'active'
    if condition in PREPROCESSOR_FALSE_WORDS:
        return 'dead'
    return 'unknown'


def _preprocessor_dead_lines(tokens):
    """Рядки, які компілятор не компілює достовірно або ймовірно (dead/unknown)."""
    dead_lines, stack = set(), []
    for token in tokens:
        if token.kind == 'eof':
            continue
        if token.kind != 'directive':
            if any(block['state'] != 'active' for block in stack):
                dead_lines.add(token.line)
            continue
        match = re.match(r'#\s*(\w+)(.*)', token.text, re.I)
        if not match:
            continue
        word = match[1].casefold()
        if word in {'если', 'if'}:
            state = _branch_state(match[2])
            stack.append({'state': state, 'states': [state]})
        elif word in {'иначеесли', 'elsif'} and stack:
            # Перша достовірно істинна гілка робить наступні мертвими.
            state = 'dead' if 'active' in stack[-1]['states'] else _branch_state(match[2])
            stack[-1]['states'].append(state)
            stack[-1]['state'] = state
        elif word in {'иначе', 'else'} and stack:
            if 'active' in stack[-1]['states']:
                state = 'dead'
            elif 'unknown' in stack[-1]['states']:
                state = 'unknown'
            else:
                state = 'active'
            stack[-1]['states'].append(state)
            stack[-1]['state'] = state
        elif word in {'конецесли', 'endif'} and stack:
            stack.pop()
    return dead_lines


def _walk(nodes):
    for node in nodes:
        yield node
        yield from _walk(node.children)


def _semantic(nodes, conditional, dynamic_eval, dead_lines):
    diagnostics = []
    for method in (node for node in nodes if node.kind in {'procedure', 'function'}):
        # Виклики на кшталт Массив.Найти() — вузли member/call, сюди не доходять:
        # перевіряється лише іменник оголошення, а не будь-який токен імені.
        # Гілки препроцесора, які компілятор не компілює, придушаються за
        # рядками (той самий підхід, що й `conditional` нижче).
        if (method.name is not None and method.name.text.casefold() in RESERVED_DECLARATION_NAMES
                and method.name.line not in dead_lines):
            diagnostics.append(Diagnostic(
                'ReservedDeclarationName',
                'Имя объявления зарезервировано встроенным методом платформы и будет отклонено компилятором',
                method.name.line, method.name.column,
                'error' if method.name.text.casefold() in CONFIRMED_RESERVED_NAMES else 'warning'))
        if method.name is not None and _is_mixed_script(method.name.text):
            diagnostics.append(Diagnostic(
                'LatinAndCyrillicSymbolInWord',
                'Омоглиф: латинская и кириллическая буквы одинакового вида в одном слове',
                method.name.line, method.name.column))
        seen = {name.text.casefold() for name in method.declarations}
        local_names = []
        body = list(_walk(method.children))
        reads = {name.text.casefold() for node in body for name in node.reads}
        # Динамический код и невычисленные ветви делают анализ чтения ненадёжным.
        dynamic = conditional or dynamic_eval or any(node.kind == 'execute' for node in body)
        for node in body:
            for name in node.declarations:
                key = name.text.casefold()
                if key in seen and not conditional:
                    diagnostics.append(Diagnostic('DuplicateVariable', 'Повторное объявление локальной переменной', name.line, name.column, 'error'))
                seen.add(key)
                local_names.append(name)
        if not dynamic:
            for name in local_names:
                if name.text.casefold() not in reads:
                    diagnostics.append(Diagnostic('UnusedLocalVariable', 'Объявленная локальная переменная не читается', name.line, name.column))
    return diagnostics


def _unknown_calls(parser, dead_lines):
    """Порт 1c-syntax/bsl-language-server#4905 (поведение, не код — LGPL).

    Вызов Имя(...) без получателя должен быть методом этого же модуля или
    методом глобального контекста. Фрагмент без единого объявления — это кусок
    тела метода: методы остального модуля нам неизвестны, поэтому молчим.
    Уровень information: возможен экспортный метод глобального общего модуля.
    """
    if not parser.declared:
        return []
    return [
        Diagnostic(
            'UnknownGlobalCall',
            f'Метод «{token.text}» не найден в модуле и в глобальном контексте '
            '(возможно, это экспортный метод глобального общего модуля)',
            token.line, token.column, 'information')
        for token in parser.bare_calls
        if token.text.casefold() not in parser.declared
        and token.text.casefold() not in GLOBAL_CALLS
        and token.line not in dead_lines
    ]


_DOTTED_TYPE = re.compile(r'(\w+)\.\w+')


# Примитивные типы в справке контекста отсутствуют: добавляются к списку из HBK.
PRIMITIVE_TYPES = frozenset(x.casefold() for x in (
    'Строка', 'String', 'Число', 'Number', 'Дата', 'Date', 'Булево', 'Boolean',
    'Неопределено', 'Undefined', 'Null', 'Тип', 'Type',
    # Типы без страниц в справке (проверено по рабочей конфигурации).
    'УправляемаяФорма', 'СтраницаФормы'))
# Меньший список — признак неполного --help-dir: простые имена не проверяем.
MIN_KNOWN_TYPES = 1000


def _unknown_types(tokens, dead_lines, known_types=None):
    """Проверка #131: префикс составного имени типа Префикс.Имя.

    Простые имена (`Тип("Имя")`, `Новый Имя`) проверяются только при наличии
    справки платформы (known_types = (множество имён типов в casefold)).
    Имя после точки — имя объекта конфигурации, его не проверяем никогда.
    """
    types = known_types | PRIMITIVE_TYPES if known_types and len(known_types) >= MIN_KNOWN_TYPES else None
    result = []
    code = [t for t in tokens if t.kind not in {'comment', 'eof'}]
    for i, token in enumerate(code):
        if token.line in dead_lines:
            continue
        if (token.kind == 'identifier' and token.text.casefold() in {'тип', 'type'}
              and (i == 0 or code[i - 1].text != '.')
              and i + 2 < len(code) and code[i + 1].text == '(' and code[i + 2].kind == 'string'
              and (i + 3 >= len(code) or code[i + 3].text == ')')):
            literal = code[i + 2].text
            inner = literal[1:-1] if literal[:1] == literal[-1:] == '"' and '\n' not in literal else ''
            match = _DOTTED_TYPE.fullmatch(inner)
            if not match:
                if types is not None and re.fullmatch(r'\w+', inner) and inner.casefold() not in types:
                    result.append(Diagnostic('UnknownTypeName', f'Тип «{inner}» не найден в справке платформы', code[i + 2].line, code[i + 2].column, 'information'))
                continue
            prefix, at = match[1], code[i + 2]
        elif (types is not None and token.kind == 'new' and i + 1 < len(code)
              and code[i + 1].kind == 'identifier' and (i + 2 >= len(code) or code[i + 2].text != '.')):
            name = code[i + 1]
            if name.text.casefold() not in types:
                result.append(Diagnostic('UnknownTypeName', f'Тип «{name.text}» не найден в справке платформы', name.line, name.column, 'information'))
            continue
        else:
            continue
        if not prefix.casefold().startswith(METADATA_TYPE_PREFIXES):
            result.append(Diagnostic(
                'UnknownTypeName',
                f'Префикс типа «{prefix}» не похож на тип метаданных платформы '
                '(СправочникСсылка, ДокументОбъект, РегистрСведенийМенеджер, ...)',
                at.line, at.column, 'information'))
    return result


def _extra_parameters(parser, dead_lines):
    """Спека bsl-language-server#5112: только однозначное объявление этого модуля."""
    result = []
    for token in parser.bare_calls:
        declarations = parser.signatures.get(token.text.casefold(), ())
        if len(declarations) != 1 or token.line in dead_lines or declarations[0][0].line in dead_lines:
            continue
        allowed, spans = declarations[0][1], parser.call_arguments[token.start]
        if len(spans) > allowed:
            extra = parser.tokens[spans[allowed][0]]
            result.append(Diagnostic(
                'ExtraActualParameters',
                f'Лишние фактические параметры в вызове «{token.text}»: допустимо {allowed}, передано {len(spans)}',
                extra.line, extra.column, 'error'))
    return result


# %% — экранированный процент; %(1) — маркер, за которым идёт цифра.
_PLACEHOLDER = re.compile(r'%(?:%|\((\d+)\)|(\d+))')


def _str_template(parser, dead_lines):
    """Базовая часть bsl-language-server#5126: только шаблон-литерал прямо в вызове."""
    result = []
    for token in parser.bare_calls:
        name = token.text.casefold()
        if name not in {'стршаблон', 'strtemplate'} or name in parser.declared or token.line in dead_lines:
            continue
        spans = parser.call_arguments[token.start]
        if not spans or spans[0][1] - spans[0][0] != 1 or parser.tokens[spans[0][0]].kind != 'string':
            continue
        first, *rest = parser.tokens[spans[0][0]].text[1:-1].split('\n')
        template = '\n'.join([first] + [x.lstrip()[1:] for x in rest if x.lstrip().startswith('|')])
        numbers = [int(m[1] or m[2]) for m in _PLACEHOLDER.finditer(template) if m[1] or m[2]]
        if any(not 1 <= n <= 10 for n in numbers):
            continue
        expected, passed = max(numbers, default=0), len(spans) - 1
        # Пустые хвостовые аргументы лишними не считаем.
        filled = max((i for i, (a, b) in enumerate(spans) if a != b), default=0)
        if passed < expected or filled > expected:
            result.append(Diagnostic(
                'IncorrectUseOfStrTemplate',
                f'СтрШаблон: шаблон ожидает параметров: {expected}, передано: {passed}',
                token.line, token.column))
    return result


_FORM_COLLECTION = frozenset({'элементы', 'items'})
_THIS_FORM = frozenset({'этаформа', 'этотобъект', 'thisform', 'thisobject'})


def _string_index(tokens, dead_lines, form_elements):
    """Подмножество bsl-language-server#5121: Элементы["ИзвестныйЭлемент"]."""
    known = {name.casefold() for name in form_elements}
    code = [t for t in tokens if t.kind not in {'comment', 'annotation', 'directive'}]
    # Параметр или переменная с именем коллекции перекрывает элементы формы.
    shadowed, hits, scope, methods, declaring = set(), [], 0, 0, None
    for i, token in enumerate(code):
        if token.kind in {'procedure', 'function'}:
            methods += 1
            scope, declaring = methods, ')'
        elif token.kind in {'endprocedure', 'endfunction'}:
            scope = 0
        elif token.kind == 'var':
            declaring = ';'
        elif token.kind == declaring:
            declaring = None
        word = token.text.casefold()
        if token.kind != 'identifier' or word not in _FORM_COLLECTION:
            continue
        previous = code[i - 1].kind if i else None
        if previous != '.':
            if declaring or previous in {'each', 'for'} or code[i + 1].kind == '=':
                shadowed.add((scope, word))
        elif code[i - 2].text.casefold() not in _THIS_FORM or (i > 2 and code[i - 3].kind == '.'):
            continue
        if (code[i + 1].kind == '[' and code[i + 2].kind == 'string' and code[i + 3].kind == ']'
                and token.line not in dead_lines):
            hits.append((scope, None if previous == '.' else word, code[i + 2]))
    result = []
    for scope, word, literal in hits:
        name = literal.text[1:-1]
        if ({(scope, word), (0, word)} & shadowed
                or not IDENTIFIER.fullmatch(name) or name.casefold() not in known):
            continue
        result.append(Diagnostic(
            'StringIndexAccess', f'Обращайтесь к элементу формы через точку: Элементы.{name}',
            literal.line, literal.column, 'information'))
    return result


def _inspect(source, known_types=None, form_elements=None, diagnostic_codes=None):
    if not source.strip():
        raise ValueError('src должен содержать текст BSL, а не пустую строку')
    if len(source.encode('utf-8')) > MAX_SOURCE_BYTES:
        raise ValueError('src превышает лимит 2 MiB')
    tokens, diagnostics = lex(source)
    diagnostics.extend(_directives(tokens))
    parser = Parser(tokens)
    if not any(d.level == 'error' for d in diagnostics):
        try:
            nodes = parser.parse()
        except ParseFailure as exc:
            diagnostics.append(exc.diagnostic)
        except RecursionError:
            token = parser.current
            diagnostics.append(Diagnostic('ParseError', 'Превышена допустимая вложенность BSL', token.line, token.column, 'error'))
        else:
            conditional = any(t.kind == 'directive' and re.match(r'#\s*(если|if)\b', t.text, re.I) for t in tokens)
            dynamic_eval = any(t.kind == 'identifier' and t.text.casefold() in {'вычислить', 'eval'} for t in tokens)
            dead_lines = _preprocessor_dead_lines(tokens)
            diagnostics.extend(_semantic(nodes, conditional, dynamic_eval, dead_lines))
            diagnostics.extend(_unknown_calls(parser, dead_lines))
            diagnostics.extend(_unknown_types(tokens, dead_lines, known_types))
            diagnostics.extend(_extra_parameters(parser, dead_lines))
            diagnostics.extend(_str_template(parser, dead_lines))
            if form_elements:
                diagnostics.extend(_string_index(tokens, dead_lines, form_elements))
            # Выключена по умолчанию: только по явному запросу кода.
            if diagnostic_codes and 'UnusedTempTableField' in diagnostic_codes:
                diagnostics.extend(d for d in unused_temp_table_fields(tokens) if d.line not in dead_lines)
        diagnostics.extend(parser.diagnostics)
    # Строковые литералы, включая продолжения, должны сохраняться побайтно.
    protected = set()
    for token in tokens:
        if token.kind == 'string':
            protected.update(range(token.line, token.line + token.text.count('\n') + 1))
    # Строки считаем как лексер — только по LF; splitlines режет ещё и по \f, \x85.
    for number, line in enumerate(source.split('\n'), 1):
        line = line.removesuffix('\r')
        if number not in protected and line.rstrip(' \t') != line:
            diagnostics.append(Diagnostic('TrailingWhitespace', 'Пробелы в конце строки', number, len(line.rstrip(' \t')) + 1, 'information'))
        if len(line) > 120:
            diagnostics.append(Diagnostic('LineLength', 'Длина строки превышает 120 символов', number, 121, 'information'))
    diagnostics.sort(key=lambda d: (d.line, d.column, d.code))
    return tokens, parser, diagnostics


def analyze(source: str, known_types=None, form_elements=None, diagnostic_codes=None) -> list[dict]:
    diagnostics = _inspect(source, known_types, form_elements, diagnostic_codes)[2]
    return [diagnostic.as_dict() for diagnostic in diagnostics]


def format_source(source: str) -> str:
    tokens, parser, diagnostics = _inspect(source)
    # Отказываем только при ошибках синтаксиса: дубли имён отступам не мешают.
    if errors := [d for d in diagnostics if d.code == 'ParseError']:
        first = errors[0]
        raise ValueError(f'Форматирование недоступно: {first.code} в {first.line}:{first.column}. Проверьте синтаксис и поддерживаемые конструкции')
    # Форматируем только отступы/концевые пробелы. Не меняем регистр,
    # расстояния между токенами, комментарии и содержимое литералов.
    preserved_lines, continuation_lines = set(), set()
    first_tokens = {}
    for token in tokens:
        if token.kind == 'eof':
            continue
        first_tokens.setdefault(token.line, token)
        if token.kind == 'string' and '\n' in token.text:
            continuation_lines.update(range(token.line + 1, token.line + token.text.count('\n') + 1))
            preserved_lines.update(range(token.line, token.line + token.text.count('\n') + 1))
        if token.kind in {'comment', 'directive', 'annotation'}:
            preserved_lines.add(token.line)
    events = {}
    for line, change in parser.indent_events:
        events[line] = events.get(line, 0) + change
    closers = {'endprocedure', 'endfunction', 'endif', 'elsif', 'else', 'enddo', 'except', 'endtry'}
    result, depth = [], 0
    for number, raw in enumerate(re.findall(r'[^\n]*\n|[^\n]+', source), 1):
        # Сохраняем исходный стиль LF/CRLF и отсутствие финального LF.
        ending = '\r\n' if raw.endswith('\r\n') else '\n' if raw.endswith('\n') else ''
        line = raw[:-len(ending)] if ending else raw
        first = first_tokens.get(number)
        indent = max(0, depth - (1 if first and first.kind in closers else 0))
        # Продолжение многострочного оператора — на уровень глубже его начала.
        if first and first.kind not in closers | {'comment', 'directive', 'annotation'} and number not in parser.statement_lines:
            indent = depth + 1
        if number not in continuation_lines:
            line = line.lstrip(' \t')
            if number not in preserved_lines:
                line = line.rstrip(' \t')
            if line:
                line = '    ' * indent + line
        result.append(line + ending)
        depth = max(0, depth + events.get(number, 0))
    formatted = ''.join(result)
    updated, errors = lex(formatted)
    signature = lambda values: [(t.kind, t.text) for t in values if t.kind != 'eof']
    if errors or signature(updated) != signature(tokens):
        raise RuntimeError('Форматер не смог сохранить токены исходного текста')
    return formatted

