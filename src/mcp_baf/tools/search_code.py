"""Инструмент search_code: полнотекстовый поиск по коду модулей конфигурации."""

import asyncio
import re
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from mcp_baf_audit import AuditWriter
from mcp_baf.dumpindex import DumpIndex, Match, SearchParams, Usage
from mcp_baf.dumpindex.subscriptions import find_subscriptions, format_subscriptions
from mcp_baf.pii import MASKING_NOTE, audit_text, mask_pii_text
from mcp_baf.tools.common import clamp_limit, traced_text

DEFAULT_SEARCH_LIMIT = 50
MAX_SEARCH_LIMIT = 500
MAX_USAGE_LINES = 10  # номеров строк на модуль в режиме usages


def register(mcp: MCPServer, index: DumpIndex, audit: AuditWriter,
             mask_pii: bool = False) -> None:
    # hybrid появляется в схеме только при включённых эмбеддингах (--embed-url).
    has_vectors = index is not None and index.has_vectors()
    modes = Literal["smart", "regex", "exact", "usages", "subscriptions", "hybrid"] if has_vectors \
        else Literal["smart", "regex", "exact", "usages", "subscriptions"]
    hybrid_help = (
        " hybrid — BM25 + векторный поиск по смыслу (RRF, при --rerank-url с реранкером): "
        "запрос можно формулировать естественным языком; результаты — методы."
    ) if has_vectors else ""

    @mcp.tool(
        name="search_code",
        title="Поиск по коду модулей",
        description=(
            "Полнотекстовый поиск по коду всех модулей конфигурации 1С. "
            "Поддерживает три режима: smart (полнотекстовый с ранжированием BM25, "
            "по умолчанию), regex (регулярные выражения), exact (точная подстрока). "
            "Фильтрация по типу метаданных (category) и типу модуля (module). "
            "BSL-синонимы: поиск по английским именам находит русские и наоборот "
            "(StrFind -> СтрНайти, Procedure -> Процедура). "
            "Режим usages — обратные зависимости: query вида Тип.Имя "
            "(РегистрНакопления.ТоварыНаСкладах, AccumulationRegisters.Имя) возвращает "
            "модули и схемы компоновки данных (СКД, модуль СхемаКомпоновкиДанных; строки "
            "считаются в тексте запросов схемы), ссылающиеся на объект, со строками и числом ссылок. "
            "Режим subscriptions — подписки на события с источником Тип.Имя (объект, менеджер, "
            "набор записей, журнал документов; в т.ч. через все объекты вида и DefinedType): "
            "событие, обработчик, вид источника, расширение, путь; читает XML выгрузки, "
            "category/module не применяются. "
            "Работает по локальной выгрузке конфигурации (DumpConfigToFiles). "
            "Фильтруй по category и module для сужения результатов." + hybrid_help + " " + MASKING_NOTE
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def search_code(
        query: Annotated[str, Field(description=(
            "Поисковый запрос. В режиме smart — слова для полнотекстового поиска. "
            "В режиме regex — регулярное выражение (Python re). "
            "В режиме exact — точная подстрока (регистронезависимо). "
            "В режимах usages и subscriptions — Тип.Имя (ru/en); для subscriptions можно "
            "указать вид источника как в XML: DocumentObject.Имя, DocumentJournalManager.Имя."
        ))],
        limit: Annotated[int, Field(description=(
            "Максимальное количество результатов "
            f"(по умолчанию {DEFAULT_SEARCH_LIMIT}, максимум {MAX_SEARCH_LIMIT})"
        ))] = 0,
        category: Annotated[str, Field(description=(
            "Фильтр по типу метаданных: Документ, Справочник, ОбщийМодуль, Обработка, "
            "Отчет, РегистрСведений, РегистрНакопления, HTTPСервис, WebСервис и т.д. Значение чувствительно "
            "к регистру (например, 'Документ', не 'документ')."
        ))] = "",
        module: Annotated[str, Field(description=(
            "Фильтр по типу модуля: МодульОбъекта, МодульМенеджера, МодульФормы, "
            "МодульНабораЗаписей, МодульКоманды, Модуль. Значение чувствительно "
            "к регистру (например, 'МодульОбъекта', не 'модульобъекта')."
        ))] = "",
        mode: Annotated[modes, Field(description=(
            "Режим поиска. smart — полнотекстовый с BM25-ранжированием и поддержкой "
            "BSL-синонимов (по умолчанию). regex — регулярное выражение. "
            "exact — точная подстрока. usages — кто ссылается на объект Тип.Имя "
            "(модули и СКД; ru/en, ед./мн.ч. типа). subscriptions — какие подписки на события "
            "срабатывают для Тип.Имя (без category/module)." + hybrid_help
        ))] = "smart",
        path: Annotated[str, Field(description=(
            "Фильтр по пути относительно --dump (как в строке «Файл:» результата, с учётом "
            "регистра): файл, каталог (Documents/ЗаказПокупателя) или glob (Documents/Заказ*). "
            "Для smart, regex, exact, usages. Несуществующий путь — ошибка"
        ))] = "",
        offset: Annotated[int, Field(ge=0, description=(
            "Сколько результатов пропустить — продолжение усечённой выдачи "
            "(значение указано в конце ответа). Для smart, regex, exact, usages"
        ))] = 0,
        all_terms: Annotated[bool, Field(description=(
            "Только для smart: вернуть методы, в теле которых есть все слова запроса "
            "(целиком, без синонимов). Без него все слова ищутся в пределах модуля"
        ))] = False,
    ) -> str:
        effective_limit = clamp_limit(
            limit, DEFAULT_SEARCH_LIMIT, MAX_SEARCH_LIMIT
        )

        async def run() -> str:
            if not query:
                raise ValueError("query is required")
            if all_terms and mode != "smart":
                raise ValueError("all_terms применяется только в mode=smart")
            if (path or offset) and mode in ("subscriptions", "hybrid"):
                raise ValueError(f"path и offset не применяются в mode={mode}")
            if mode == "subscriptions":
                if category or module:
                    raise ValueError("category и module не применяются в mode=subscriptions")
                found = await asyncio.to_thread(find_subscriptions, index.dump_dir, query)
                return format_subscriptions(found, query, effective_limit)
            # Сверка с диском в пределах бюджета: дальше ответ по последнему валидному индексу.
            await asyncio.to_thread(index.ensure_fresh)
            # Статус снимаем ДО поиска: сверка, завершившаяся позже, не должна «освежить» старую выдачу.
            status = index.status_note()
            if mode == "usages":
                found, modules, hits = await asyncio.to_thread(
                    index.find_usages, query, effective_limit, category, module, path, offset
                )
                return format_usages(
                    found, modules, hits, query, status=status, offset=offset,
                    empty_filter="" if modules else await empty_filter_note())
            params = SearchParams(
                query=query,
                category=category,
                module=module,
                mode=mode,
                limit=effective_limit,
                path=path,
                offset=offset,
                all_terms=all_terms,
                redact=mask_pii_text if mask_pii else None,
            )
            # Поиск ходит в SQLite и сканирует строки — уводим из event loop.
            matches, total = await asyncio.to_thread(index.search, params)

            if total == 0 and index.module_count() == 0:
                return (
                    "Индекс пуст: в директории --dump не найдено .bsl файлов. "
                    "Проверьте путь к выгрузке конфигурации."
                    + "\n" + _status_line(status)
                )

            return format_search_result(
                matches, total, query, mode, mask_pii=mask_pii,
                truncated=getattr(matches, "truncated", False),
                note=getattr(matches, "note", ""),
                status=status,
                offset=offset,
                empty_filter="" if total else await empty_filter_note(),
            )

        async def empty_filter_note() -> str:
            if not (category or module or path):
                return ""
            count = index.module_count()
            if not count or not await asyncio.to_thread(
                    index.filter_selects_nothing, category, module, path):
                return ""
            used = ", ".join(
                f"{k}={v!r}" for k, v in (("category", category), ("module", module), ("path", path)) if v)
            return f"Фильтр {used} не отобрал ни одного модуля (без фильтра — {count} модулей)."

        return await traced_text(
            audit, "search_code", run,
            args={
                "query": audit_text(query),
                "mode": mode,
                "category": category,
                "module": module,
                "limit": effective_limit,
                "path": audit_text(path),
                "offset": offset,
                "all_terms": all_terms,
            },
        )


_SKD_REMARK = " (строки — в тексте запросов СКД, не в XML)"


def _is_skd(path: str) -> bool:
    return path.endswith("Template.xml")


def _status_line(status: str) -> str:
    return f"\n> {status}\n" if status else ""


def _continuation(shown: int, total: int, offset: int, what: str) -> str:
    """Подсказка продолжения; пусто, если показано всё."""
    if offset and not shown:
        return f"> offset={offset} за пределами выдачи: найдено {total} {what}."
    if total <= offset + shown:
        return ""
    return (
        f"> Показано {offset + 1}–{offset + shown} из {total} {what}. "
        f"Продолжение: offset={offset + shown} (остальные параметры те же)."
    )


def format_usages(
    usages: list[Usage], modules: int, hits: int, query: str, status: str = "", offset: int = 0,
    empty_filter: str = "",
) -> str:
    """Сгруппированный список модулей/СКД со строками и числом ссылок."""
    lines = [f'## Использования "{query}": {modules} модулей, {hits} ссылок', ""]
    if not modules:
        lines.append(empty_filter or "Ссылок не найдено.")
    for u in usages:
        shown = ", ".join(map(str, u.lines[:MAX_USAGE_LINES]))
        more = f" и ещё {len(u.lines) - MAX_USAGE_LINES}" if len(u.lines) > MAX_USAGE_LINES else ""
        where = f" — файл `{u.path}`{_SKD_REMARK if _is_skd(u.path) else ''}" if u.path else ""
        lines.append(f"- {u.module} — {len(u.lines)} (строки {shown}{more}){where}")
    if more_line := _continuation(len(usages), modules, offset, "модулей"):
        lines.append("\n" + more_line)
    return "\n".join(lines) + "\n" + _status_line(status)


def format_search_result(
    matches: list[Match], total: int, query: str, mode: str,
    mask_pii: bool = False, truncated: bool = False, note: str = "", status: str = "",
    offset: int = 0, empty_filter: str = "",
) -> str:
    """Форматирует результаты поиска; при mask_pii код маскируется по regex.

    В коде модулей встречаются литералы с телефонами и email (шаблоны писем,
    реквизиты контрагентов), поэтому при --mask-pii они заменяются токенами.
    """
    def text(value: str) -> str:
        return mask_pii_text(value) if mask_pii else value

    lines = [f'## Результаты поиска "{text(query)}" ({total} совпадений)', ""]

    hybrid_note, note = note, (
        "> Поиск прерван по бюджету времени: результаты неполные, "
        "уточните запрос (path/category/module) или шаблон."
    )
    if not total:
        lines.append(empty_filter or "Ничего не найдено.")

    for m in matches:
        if mode in ("smart", "hybrid") and m.score > 0:
            lines.append(f"### {m.module} (строка {m.line}, score: {m.score:.3f})")
        else:
            lines.append(f"### {m.module} (строка {m.line})")
        if m.path:
            if _is_skd(m.path):
                lines.append(f"Файл: `{m.path}` (строка {m.line} — в тексте запросов СКД, не в XML)")
            else:
                lines.append(f"Файл: `{m.path}`, строка {m.line}")
        context = text(m.context)
        longest_run = max((run.end() - run.start() for run in re.finditer(r"`+", context)), default=0)
        fence = "`" * max(3, longest_run + 1)
        lines.extend((f"{fence}bsl", context, fence))
        lines.append("")

    if truncated:
        lines.append(note)
    if hybrid_note:
        lines.append(f"> {hybrid_note}")
    if mode == "hybrid":
        if matches and total > len(matches):
            lines.append(f"> Показано {len(matches)} из {total} совпадений. Увеличьте limit.")
    elif more_line := _continuation(len(matches), total, offset, "совпадений"):
        lines.append(more_line)
    if status:
        lines.append(f"> {status}")

    return "\n".join(lines) + "\n"
