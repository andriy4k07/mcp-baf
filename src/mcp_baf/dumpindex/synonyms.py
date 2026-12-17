"""Двуязычные BSL-синонимы для полнотекстового поиска.

Порт dump/analyzer.go (buildSynonymMap) из Go-версии: ~50 пар ключевых слов
языка + пары имён встроенных функций платформы (из пакета mcp_baf.bsl).
"""

from __future__ import annotations

from functools import lru_cache

from mcp_baf.bsl import BUILTIN_FUNCTIONS

# Ключевые слова языка BSL (рус. <-> англ.), в нижнем регистре.
KEYWORD_PAIRS = {
    "процедура": "procedure",
    "конецпроцедуры": "endprocedure",
    "функция": "function",
    "конецфункции": "endfunction",
    "если": "if",
    "тогда": "then",
    "иначе": "else",
    "иначеесли": "elsif",
    "конецесли": "endif",
    "для": "for",
    "каждого": "each",
    "из": "in",
    "по": "to",
    "цикл": "do",
    "пока": "while",
    "конеццикла": "enddo",
    "возврат": "return",
    "попытка": "try",
    "исключение": "except",
    "конецпопытки": "endtry",
    "новый": "new",
    "перем": "var",
    "экспорт": "export",
    "знач": "val",
    "не": "not",
    "и": "and",
    "или": "or",
    "истина": "true",
    "ложь": "false",
    "неопределено": "undefined",
    "выбрать": "select",
    "где": "where",
    "как": "as",
    "левое": "left",
    "внутреннее": "inner",
    "соединение": "join",
    "сгруппировать": "group",
    "упорядочить": "order",
    "имеющие": "having",
    "различные": "distinct",
    "объединить": "union",
    "выразить": "cast",
    "количество": "count",
    "сумма": "sum",
    "максимум": "max",
    "минимум": "min",
    "среднее": "avg",
    "добавитьобработчик": "addhandler",
    "вызватьисключение": "raise",
    "выполнить": "execute",
    "перейти": "goto",
    "продолжить": "continue",
    "прервать": "break",
}


@lru_cache(maxsize=1)
def build_synonym_map() -> dict[str, tuple[str, ...]]:
    """Карта прямых синонимов BSL (в нижнем регистре), без транзитивного замыкания.

    Сначала пары ключевых слов, затем пары встроенных функций; повторы убираются,
    порядок сохраняется. Так `max` -> (максимум, макс), а `макс` -> (max,).
    """
    m: dict[str, list[str]] = {}

    def add(a: str, b: str) -> None:
        for k, v in ((a, b), (b, a)):
            alts = m.setdefault(k, [])
            if v not in alts:
                alts.append(v)

    for ru, en in KEYWORD_PAIRS.items():
        if ru != en:
            add(ru, en)

    for fn in BUILTIN_FUNCTIONS:
        ru = fn["name"].lower()
        en = fn["name_en"].lower()
        if ru and en and ru != en:
            add(ru, en)

    return {k: tuple(v) for k, v in m.items()}
