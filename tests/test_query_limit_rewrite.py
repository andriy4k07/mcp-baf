"""Ограничение выборки на стороне 1С (#195): функция из Module.bsl исполняется, а не ищется в тексте.

1С в CI нет, поэтому ЗапросСОграничением построчно переводится в Python. Переводчик
понимает только конструкции этой функции и падает на незнакомых.
"""

import re

import pytest

from test_bsl_contracts import MODULE, body_of


def _translate(source: str) -> str:
    out, depth = ["def f(ТекстЗапроса, МаксимумСтрок):"], 1
    source = re.sub(r"^\s*//.*\n", "", source, flags=re.M)
    # Операторы, перенесённые на следующую строку, склеиваются; литералы не трогаем.
    source = re.sub(r"\n\s*(\+|ИЛИ|И)\s", r" \1 ", source)
    for raw in source.splitlines():
        parts = re.split(r'("(?:[^"]|"")*")', raw)
        for i, part in enumerate(parts):
            if i % 2:
                parts[i] = repr(part[1:-1].replace('""', '"'))
                continue
            part = part.split("//")[0]
            for a, b in ((r"<>", "!="), (r"(?<![<>!=])=(?!=)", "=="), (r"\bНЕ\b", "not"),
                         (r"\bИЛИ\b", "or"), (r"\bИ\b", "and"), (r"\bИстина\b", "True"),
                         (r"\bЛожь\b", "False"), (r"Символы\.ПС", "'\\\\n'"),
                         (r"НаправлениеПоиска\.СНачала", "None")):
                part = re.sub(a, b, part)
            parts[i] = part
        line = "".join(parts).strip().rstrip(";").strip()
        if not line:
            continue
        if line in ("КонецЕсли", "КонецЦикла"):
            depth -= 1
            continue
        if m := re.fullmatch(r"(Если|Пока|ИначеЕсли) (.*) (?:Тогда|Цикл)", line):
            word = {"Если": "if", "Пока": "while", "ИначеЕсли": "elif"}[m[1]]
            depth -= word == "elif"
            out.append("    " * depth + f"{word} {m[2]}:")
            depth += 1
        elif line == "Иначе":
            out.append("    " * (depth - 1) + "else:")
        elif line == "Прервать":
            out.append("    " * depth + "break")
        elif line.startswith("Возврат "):
            out.append("    " * depth + "return " + line[8:])
        else:
            name, value = re.fullmatch(r"(\w+) == (.*)", line).groups()
            out.append("    " * depth + f"{name} = {value}")
    assert depth == 1
    return "\n".join(out)


@pytest.fixture(scope="module")
def limited():
    module = MODULE.read_text(encoding="utf-8-sig")
    body = re.search(
        r"Функция ЗапросСОграничением\(ТекстЗапроса, МаксимумСтрок\)\n(.*?)КонецФункции", module, re.S)[1]
    env = {
        "СтрДлина": len, "ВРег": str.upper, "НРег": str.lower,
        "Сред": lambda s, start, n=None: s[start - 1:] if n is None else s[start - 1:start - 1 + n],
        "Лев": lambda s, n: s[:n],
        "СтрНайти": lambda s, sub, _d=None, start=1: s.find(sub, start - 1) + 1,
        "ПустаяСтрока": lambda s: not s.strip(),
        "Формат": lambda n, _f: str(n),
    }
    exec(_translate(body), env)
    return lambda text: env["f"](text, 102)


@pytest.mark.parametrize("text,expected", [
    ("ВЫБРАТЬ Код ИЗ Т", "ВЫБРАТЬ ПЕРВЫЕ 102  Код ИЗ Т"),
    ("select distinct Код from Т", "select distinct ПЕРВЫЕ 102  Код from Т"),
    ("ВЫБРАТЬ РАЗРЕШЕННЫЕ РАЗЛИЧНЫЕ\nКод ИЗ Т;\n", "ВЫБРАТЬ РАЗРЕШЕННЫЕ РАЗЛИЧНЫЕ ПЕРВЫЕ 102 \nКод ИЗ Т;\n"),
    ("// ПЕРВЫЕ\nВЫБРАТЬ/*x*/Т.Код ИЗ Т", "// ПЕРВЫЕ\nВЫБРАТЬ ПЕРВЫЕ 102 /*x*/Т.Код ИЗ Т"),
    ('ВЫБРАТЬ "ИТОГИ ""; {" КАК А ИЗ Т // UNION', 'ВЫБРАТЬ ПЕРВЫЕ 102  "ИТОГИ ""; {" КАК А ИЗ Т // UNION'),
    # Объединение внутри вложенного запроса внешнюю выборку ограничить не мешает.
    ("ВЫБРАТЬ А ИЗ (ВЫБРАТЬ А ИЗ Т ОБЪЕДИНИТЬ ВСЕ ВЫБРАТЬ А ИЗ Р) КАК В УПОРЯДОЧИТЬ ПО А",
     "ВЫБРАТЬ ПЕРВЫЕ 102  А ИЗ (ВЫБРАТЬ А ИЗ Т ОБЪЕДИНИТЬ ВСЕ ВЫБРАТЬ А ИЗ Р) КАК В УПОРЯДОЧИТЬ ПО А"),
])
def test_simple_select_is_bounded(limited, text, expected):
    assert limited(text) == expected


@pytest.mark.parametrize("text", [
    "ВЫБРАТЬ ПЕРВЫЕ 5 Код ИЗ Т",
    "SELECT TOP 5 Код FROM Т",
    "ВЫБРАТЬ Код ПОМЕСТИТЬ ВТ ИЗ Т; ВЫБРАТЬ Код ИЗ ВТ",
    "ВЫБРАТЬ А ИЗ Т ОБЪЕДИНИТЬ ВСЕ ВЫБРАТЬ А ИЗ Р",
    "ВЫБРАТЬ А, Б ИЗ Т ИТОГИ СУММА(Б) ПО А",
    "ВЫБРАТЬ А ИЗ Т АВТОУПОРЯДОЧИВАНИЕ",
    "ВЫБРАТЬ Ссылка ИЗ Т УПОРЯДОЧИТЬ ПО Ссылка ИЕРАРХИЯ",
    "ВЫБРАТЬ А ИЗ Т {ГДЕ А}",
    'ВЫБРАТЬ "незакрытая ИЗ Т',
    "ВЫБРАТЬ А /* незакрытый",
])
def test_other_queries_stay_untouched(limited, text):
    assert limited(text) == text


def test_handler_keeps_offset_and_falls_back():
    body = body_of(MODULE.read_text(encoding="utf-8-sig"), "ЗапросPOST")
    # Граница покрывает пропускаемые строки страницы и строку сверх неё (truncated).
    assert "ЗапросСОграничением(ТекстЗапроса, Цел(Смещение + Лимит) + 2)" in body
    saved = body.index("ОшибкаОграничения = ИнформацияОбОшибке();")
    restore = body.index("Запрос1С.Текст = ТекстЗапроса;", saved)
    original = body.index("РезультатЗапроса = Запрос1С.Выполнить();", restore)
    # Запись — после исходного запроса: невалидный запрос даёт одну запись invalid_query, не две.
    assert body.index('"limit_rewrite_failed"') > original
