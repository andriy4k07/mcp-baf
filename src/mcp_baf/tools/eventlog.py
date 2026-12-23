"""Инструмент get_event_log: чтение журнала регистрации 1С."""

from __future__ import annotations

import asyncio
import re
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from mcp_baf_audit import AuditWriter
from mcp_baf.client import OneCClient
from mcp_baf import techlog
from mcp_baf.pii import MASKING_NOTE, mask_pii_text
from mcp_baf.tools.common import clamp_limit, escape_pipe, traced_text, truncate_output

DEFAULT_EVENT_LOG_LIMIT = 50
MAX_EVENT_LOG_LIMIT = 500

EventLogLevel = Literal["Ошибка", "Предупреждение", "Информация", "Примечание"]


TechlogEvent = Literal["", "TLOCK", "TTIMEOUT", "TDEADLOCK", "EXCP"]


def register(mcp: MCPServer, client: OneCClient, audit: AuditWriter,
             mask_pii: bool = False, techlog_dir: str = "") -> None:
    @mcp.tool(
        name="get_event_log",
        title="Журнал регистрации",
        description=(
            "Прочитать журнал регистрации 1С — лог ошибок, действий пользователей "
            "и системных событий. Фильтрация по дате, уровню важности "
            "(Ошибка/Предупреждение/Информация) и пользователю. "
            "source=techlog — сводка технологического журнала (блокировки, "
            "таймауты, дедлоки, исключения) с локального диска; только при "
            "запуске с --techlog-dir, окно по умолчанию — последний час. "
            + MASKING_NOTE
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def get_event_log(
        start_date: Annotated[str, Field(description=(
            "Начало периода в формате ISO 8601 (например 2026-03-01T00:00:00). "
            "Без него — 7 дней до end_date (или до текущего момента)"
        ))] = "",
        end_date: Annotated[str, Field(
            description="Конец периода в формате ISO 8601"
        )] = "",
        level: Annotated[EventLogLevel | None, Field(description=(
            "Уровень важности: Ошибка, Предупреждение, Информация, Примечание"
        ))] = None,
        user: Annotated[str, Field(
            description="Имя пользователя 1С для фильтрации"
        )] = "",
        limit: Annotated[int, Field(description=(
            "Максимальное количество записей "
            f"(по умолчанию {DEFAULT_EVENT_LOG_LIMIT}, максимум {MAX_EVENT_LOG_LIMIT})"
        ))] = 0,
        exclude_system: Annotated[bool, Field(description=(
            "Скрыть шум платформы (транзакции, фоновые задания, сеансы); "
            "по умолчанию true"
        ))] = True,
        source: Annotated[Literal["eventlog", "techlog"], Field(description=(
            "eventlog — журнал регистрации (по умолчанию); techlog — "
            "технологический журнал (нужен --techlog-dir; level/user/"
            "exclude_system игнорируются)"
        ))] = "eventlog",
        event: Annotated[TechlogEvent, Field(description=(
            "Только для source=techlog: ограничить одним событием "
            "(TLOCK, TTIMEOUT, TDEADLOCK, EXCP); пусто — все"
        ))] = "",
    ) -> str:
        effective_limit = clamp_limit(
            limit, DEFAULT_EVENT_LOG_LIMIT, MAX_EVENT_LOG_LIMIT
        )

        async def run_techlog() -> str:
            if not techlog_dir:
                raise ValueError(
                    "технологический журнал не настроен: запустите mcp-baf с --techlog-dir"
                )
            window = techlog.parse_window(start_date, end_date)
            res = await asyncio.to_thread(techlog.scan, techlog_dir, *window, event)
            return truncate_output(techlog.format_techlog(
                res, effective_limit, mask_pii_text if mask_pii else None))

        async def run() -> str:
            body: dict[str, Any] = {"limit": effective_limit, "exclude_system": exclude_system}
            if start_date:
                body["start_date"] = start_date
            if end_date:
                body["end_date"] = end_date
            if level:
                body["level"] = level
            if user:
                body["user"] = user

            result = await client.post("/eventlog", body)
            return truncate_output(format_event_log(result, mask_pii=mask_pii))

        return await traced_text(
            audit, "get_event_log", run_techlog if source == "techlog" else run,
            args={
                "source": source,
                "event": event,
                "start_date": start_date,
                "end_date": end_date,
                "level": level,
                "user": user,
                "limit": effective_limit,
                "exclude_system": exclude_system,
            },
        )


# Даты из ответа уходят агенту как инструкция: принимаем только дату, не произвольный текст.
_DATE_RE = re.compile(r"[\dT:.\-]{8,32}")


def _period_line(r: dict[str, Any]) -> str:
    """Фактическое окно выборки (расширение 0.7.5+); пусто, если 1С его не сообщила."""
    start, end = r.get("period_start"), r.get("period_end")
    if not (isinstance(start, str) and _DATE_RE.fullmatch(start)):
        return ""
    line = f"Период: с {start} по "
    line += end if isinstance(end, str) and _DATE_RE.fullmatch(end) else "текущий момент"
    if r.get("default_period"):
        line += (
            " (start_date не задан — по умолчанию 7 дней до конца периода; "
            f"для более старых записей задайте start_date или end_date=\"{start}\")"
        )
    return line


def format_event_log(r: dict[str, Any], mask_pii: bool = False) -> str:
    """Форматирует журнал; при mask_pii телефон/email в полях скрываются.

    Журнал регистрации — канал утечки ПДн: в «Данные» и «Комментарий»
    попадают телефоны клиентов, email и адреса из сообщений платформы.
    Маскирование идёт по значению (regex), имена полей не трогаются —
    иначе агент потеряет возможность фильтровать по пользователю.
    """
    def cell(value: Any) -> str:
        # Поля пишут пользователи 1С: переводы строк и «|» — вектор prompt injection.
        return escape_pipe(mask_pii_text(value) if mask_pii else str(value or ""))

    lines = ["## Журнал регистрации", ""]
    if period := _period_line(r):
        lines.extend([period, ""])

    events = r.get("events") or []
    if not events:
        found = r.get("found")
        if r.get("filtered_empty"):
            # Журнал непустой, но всё окно отфильтровано как системный шум —
            # «записей не найдено» здесь было бы ложным выводом.
            lines.append(
                f"Записей не найдено: все {found if isinstance(found, int) else 'найденные'} "
                "записи окна отфильтрованы как системный шум (exclude_system=true). "
                "Укажите exclude_system=false или сузьте период/уровень."
            )
        else:
            lines.append("Записей не найдено.")
        return "\n".join(lines) + "\n"

    for i, e in enumerate(events):
        if i > 0:
            lines.extend(["", "---", ""])
        lines.append(
            f"**{cell(e.get('date'))}** | {cell(e.get('level'))} | {cell(e.get('event'))}"
        )
        lines.append(f"- Пользователь: {cell(e.get('user'))}")
        for key, label in (
            ("computer", "Компьютер"),
            ("metadata", "Метаданные"),
            ("data", "Данные"),
            ("comment", "Комментарий"),
            ("transaction", "Транзакция"),
        ):
            if e.get(key):
                lines.append(f"- {label}: {cell(e[key])}")

    lines.append("")
    events_count = len(events)
    found = r.get("found")
    if r.get("truncated"):
        shown = f"Показано: {events_count}"
        if isinstance(found, int) and found >= events_count:
            shown += f" из {found}"
        nxt = r.get("next_end_date")
        if isinstance(nxt, str) and _DATE_RE.fullmatch(nxt):
            # 1С отдаёт последние записи периода: продолжение — более старые, через end_date.
            lines.append(
                f"{shown}. Это не все записи: есть более ранние. Для продолжения вызовите "
                f"get_event_log с end_date=\"{nxt}\" (остальные фильтры те же; "
                "записи этой секунды могут повториться)."
            )
        else:
            lines.append(
                f"{shown}. Список неполный; сузьте период (start_date/end_date) "
                "или уровень, чтобы получить остальное."
            )
    else:
        total = found if isinstance(found, int) else r.get("total", events_count)
        lines.append(f"Всего: {total}")
    return "\n".join(lines) + "\n"
