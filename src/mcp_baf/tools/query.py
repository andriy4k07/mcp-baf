"""Инструмент execute_query: выполнение запроса 1С (только чтение)."""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from mcp_baf_audit import AuditWriter
from mcp_baf.client import PARAMETER_TYPE_HINT, OneCClient, OneCError
from mcp_baf.pii import MASKING_NOTE, audit_text, mask_pii_result
from mcp_baf.tools.common import (
    MAX_TOOL_OUTPUT_CHARS, clamp_limit, escape_pipe, format_cell, traced_text,
)

DEFAULT_QUERY_LIMIT = 100
MAX_QUERY_LIMIT = 1000
# Глубокий offset стоит полного прохода результата: расширение 1С отдаёт 400
# выше этого потолка (Module.bsl: «offset: не более 10000»).
MAX_QUERY_OFFSET = 10000
# Запас бюджета под шапку и хвост (сноски о курсоре/маскировании), которые
# добавляются после строк и не должны быть обрезаны.
_FOOTER_RESERVE = 800

# Комментарии языка запросов 1С: // до конца строки и /* ... */.
_QUERY_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)
_FIRST_WORD_RE = re.compile(r"[^\W\d]\w*", re.UNICODE)


def query_keyword(query: str) -> str:
    """Первое ключевое слово запроса — без комментариев и ведущих пробелов.

    Проверка «только SELECT» по префиксу ломалась на комментариях перед
    запросом и на словах, начинающихся с SELECT (SELECTED, ВЫБРАТЬСЯ).
    """
    text = _QUERY_COMMENT_RE.sub(" ", query)
    match = _FIRST_WORD_RE.match(text.lstrip())
    return match.group(0).upper() if match else ""


def _is_query_envelope(result: Any) -> bool:
    """Расширение всегда отдаёт columns и rows списками, даже для пустой выборки."""
    return (
        isinstance(result, dict)
        and isinstance(result.get("columns"), list)
        and isinstance(result.get("rows"), list)
    )


def register(mcp: MCPServer, client: OneCClient, audit: AuditWriter,
             mask_pii: bool = False) -> None:
    @mcp.tool(
        name="execute_query",
        title="Выполнить запрос к данным",
        description=(
            "Выполнить запрос на языке 1С (ВЫБРАТЬ/SELECT) и получить данные из базы: "
            "список элементов справочника, документы за период, остатки, обороты, сведения из регистров. "
            "Используй когда нужно найти, посчитать или вывести конкретные данные. Поддерживает параметры через &Имя. "
            "Имена таблиц: Справочник.X, Документ.X, РегистрНакопления.X, РегистрСведений.X (единственное число, НЕ Справочники/Документы). "
            "Перечисление.X — таблица только с полями Ссылка и Порядок; конкретное значение — ЗНАЧЕНИЕ(Перечисление.Имя.Значение) в WHERE/CASE. "
            "Виртуальные таблицы регистров: РегистрНакопления.X.Остатки(&Период), .Обороты(&НачалоПериода, &КонецПериода), "
            "РегистрСведений.X.СрезПоследних(&Период). "
            "Имена полей бери из get_object_structure. "
            "Вывод ограничен по размеру: если строки не поместились, в конце указан "
            "точный offset следующей страницы. format=json отдаёт компактный JSON "
            "(columns, rows, truncated, next_offset) вместо markdown-таблицы. " + MASKING_NOTE
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def execute_query(
        query: Annotated[str, Field(description=(
            "Текст запроса на языке запросов 1С. Только ВЫБРАТЬ/SELECT. "
            "Параметры указывай через &ИмяПараметра."
        ))],
        limit: Annotated[int, Field(description=(
            "Максимальное количество строк результата "
            f"(по умолчанию {DEFAULT_QUERY_LIMIT}, максимум {MAX_QUERY_LIMIT})"
        ))] = 0,
        offset: Annotated[int, Field(ge=0, le=MAX_QUERY_OFFSET, description=(
            "Сколько строк результата пропустить (пагинация). "
            "Используй вместе с limit, чтобы читать результат порциями: "
            "следующая страница — offset + limit. Это не серверная пагинация: "
            "1С заново читает и пропускает первые строки, "
            f"поэтому offset ограничен {MAX_QUERY_OFFSET}. "
            "Без УПОРЯДОЧИТЬ ПО порядок строк не гарантирован — для "
            "стабильных страниц в запросе нужен УПОРЯДОЧИТЬ ПО"
        ))] = 0,
        parameters: Annotated[dict[str, Any] | None, Field(description=(
            "Параметры запроса в виде пар ключ-значение. Ключ — имя параметра без амперсанда. "
            "Тип значения должен совпадать с типом поля: число — JSON-число, дата — ISO 8601; "
            "ссылку передать нельзя, сравнивай её реквизит (Контрагент.Наименование = &Контрагент). "
            'Пример: {"Контрагент": "ООО Ромашка", "ДатаНачала": "2026-01-01"}'
        ))] = None,
        format: Annotated[Literal["markdown", "json"], Field(description=(
            "Формат ответа: markdown (таблица, по умолчанию) или json "
            "(columns, rows, truncated, next_offset; total — если известен)"
        ))] = "markdown",
    ) -> str:
        effective_limit = clamp_limit(limit, DEFAULT_QUERY_LIMIT, MAX_QUERY_LIMIT)

        async def run() -> str:
            if not query:
                raise ValueError("query is required")

            # Клиентская проверка «только чтение» (подсказка для LLM).
            # Серверное расширение 1С само гарантирует read-only выполнение.
            if query_keyword(query) not in {"ВЫБРАТЬ", "SELECT"}:
                raise ValueError("только SELECT/ВЫБРАТЬ запросы разрешены")

            body: dict[str, Any] = {"query": query, "limit": effective_limit}
            if offset:
                body["offset"] = offset
            if parameters:
                body["parameters"] = parameters

            try:
                result = await client.post("/query", body, check=_is_query_envelope)
            except OneCError as exc:
                # Расширение отдаёт обобщённый query_error без имени таблицы/поля;
                # при --mask-pii код ошибки скрыт, остаётся только статус 400.
                # Несовпадение типа параметра validate_query не видит.
                if PARAMETER_TYPE_HINT not in str(exc) and (
                    "query_error" in str(exc) or "status 400" in str(exc)
                ):
                    raise OneCError(
                        f"{exc}\nВызовите validate_query — он покажет, какая "
                        "таблица/поле не найдены, с подсказками."
                    ) from exc
                raise
            result = mask_pii_result(result, query) if mask_pii else result
            if format == "json":
                return format_query_result_json(result, offset)
            return format_query_result(result, offset)

        return await traced_text(
            audit, "execute_query", run,
            args={
                "query": audit_text(query),
                "limit": effective_limit,
                "offset": offset,
                "format": format,
                "parameters": sorted(parameters) if parameters else [],
            },
        )


def _fit_rows(costs: list[int], budget: int) -> int:
    """Сколько первых строк влезает в бюджет (минимум одна, чтобы курсор двигался)."""
    used = 0
    for i, cost in enumerate(costs):
        if used + cost > budget and i > 0:
            return i
        used += cost
    return len(costs)


def format_query_result_json(
    r: dict[str, Any], offset: int = 0, budget: int = MAX_TOOL_OUTPUT_CHARS
) -> str:
    """Компактный JSON: columns, rows, truncated, next_offset (+ total, masked_columns).

    Строки обрезаются целиком по бюджету символов, JSON не режется посреди значения.
    """
    columns = r.get("columns") or []
    rows = r.get("rows") or []

    def dump(v: Any) -> str:
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"), default=str)

    shown = _fit_rows([len(dump(row)) + 1 for row in rows], budget - _FOOTER_RESERVE)
    truncated = bool(r.get("truncated")) or shown < len(rows)
    out: dict[str, Any] = {"columns": columns, "rows": rows[:shown]}
    if isinstance(r.get("total"), int):
        out["total"] = r["total"]
    out["truncated"] = truncated
    out["next_offset"] = offset + shown if truncated else None
    if r.get("masked_columns"):
        out["masked_columns"] = r["masked_columns"]
    return dump(out)


def format_query_result(
    r: dict[str, Any], offset: int = 0, budget: int = MAX_TOOL_OUTPUT_CHARS
) -> str:
    """Форматирует результат запроса как markdown-таблицу.

    Ключи ответа 1С: `count` — размер этой страницы, `total` — сколько строк
    всего (расширение отдаёт его только когда результат прочитан до конца).
    `truncated` значит «в результате есть ещё строки»; при нём `total`
    отсутствует, и это честно показывается как «всего: неизвестно».
    """
    columns = r.get("columns") or []
    rows = r.get("rows") or []
    count = r.get("count")
    count = count if isinstance(count, int) else len(rows)
    total = r.get("total")
    header = f"## Результат запроса (записей: {count}, offset: {offset}"
    if isinstance(total, int):
        header += f", всего: {total}"
    elif r.get("truncated"):
        header += ", всего: неизвестно"
    header += ")"
    lines = [header, ""]

    if not columns or not rows:
        lines.append("Нет данных.")
        return "\n".join(lines) + "\n"

    lines.append("| " + " | ".join(escape_pipe(c) for c in columns) + " |")
    lines.append("|" + "---|" * len(columns))
    cells = ["| " + " | ".join(format_cell(cell) for cell in row) + " |" for row in rows]
    used = sum(len(x) + 1 for x in lines)
    shown = _fit_rows([len(x) + 1 for x in cells], budget - _FOOTER_RESERVE - used)
    lines.extend(cells[:shown])

    if shown < len(rows):
        # Хвост после обрезки строк: курсор следующей страницы не должен теряться.
        lines.append("")
        lines.append(
            f"> Результат усечён: превышен лимит вывода ({budget} символов). "
            f"Показано строк: {shown} из {len(rows)}. "
            f"Следующая страница: offset={offset + shown}."
        )
    elif r.get("truncated"):
        lines.append("")
        lines.append(
            "> Результат усечён. Показаны записи начиная с offset "
            f"{offset}. Увеличьте `limit` или сдвиньте `offset` "
            f"(следующая страница: offset={offset + len(rows)})."
        )

    masked_columns = r.get("masked_columns")
    if masked_columns:
        # Агенту видно, каким столбцам не доверять: там стоят PII-токены,
        # равные токены = равные исходные значения (сеанговые join возможны).
        lines.append("")
        lines.append(
            "> --mask-pii: заменены токенами PII столбцы: "
            + ", ".join(escape_pipe(str(c)) for c in masked_columns)
        )

    return "\n".join(lines) + "\n"
