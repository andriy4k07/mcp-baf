"""Справочник встроенных функций языка 1С (BSL).

Порт пакета bsl из Go-версии. Данные генерируются из bsl/functions.go
скриптом scripts/gen_bsl_data.py.
"""

from __future__ import annotations

from mcp_baf.bsl._functions_data import BUILTIN_FUNCTIONS

__all__ = ["BUILTIN_FUNCTIONS", "search"]

# Индекс для регистронезависимого поиска: (имя в н.р., англ. имя в н.р., запись).
_SEARCH_INDEX = [
    (fn["name"].lower(), fn["name_en"].lower(), fn) for fn in BUILTIN_FUNCTIONS
]


def search(query: str) -> list[dict[str, str]]:
    """Ищет функции по имени (русскому или английскому), без учёта регистра.

    Точные совпадения (полное имя или часть после последней точки, например «Найти»
    для «Массив.Найти») идут первыми; остальные сохраняют порядок таблицы.
    """
    q = query.lower()
    hits = [(name, name_en, fn) for name, name_en, fn in _SEARCH_INDEX if q in name or q in name_en]
    # sorted стабилен: порядок внутри групп сохраняется, ни один результат не теряется.
    return [fn for _, _, fn in sorted(hits, key=lambda h: not _is_exact(q, h[0], h[1]))]


def _is_exact(q: str, name: str, name_en: str) -> bool:
    """Совпадает ли запрос с полным именем или с сегментом после последней точки."""
    return q in (name, name_en, name.rsplit(".", 1)[-1], name_en.rsplit(".", 1)[-1])
