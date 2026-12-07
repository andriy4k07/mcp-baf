"""Поиск ссылок, навигация и права метаданных. Собственная реализация контрактов."""

from __future__ import annotations

import re
from typing import Annotated, Literal
from urllib.parse import unquote, urlsplit, parse_qs
from uuid import UUID

from mcp.types import ToolAnnotations
from pydantic import Field

from mcp_baf.dumpindex.modulenames import nfc
from mcp_baf.pii import mask_pii_text
from mcp_baf.tools.common import canonical_kind, escape_pipe, traced_text

Scope = Literal["catalogs", "documents", "information_registers", "accumulation_registers", "accounting_registers", "calculation_registers", "all"]
DEFAULT_SCOPE = ["catalogs", "documents", "information_registers", "accumulation_registers"]
REFERENCE_KINDS = {
    "Справочник", "Документ", "ПланСчетов",
    "ПланВидовХарактеристик", "ПланВидовРасчета", "ПланОбмена", "БизнесПроцесс", "Задача",
}
NAME = re.compile(r"^[^\W\d]\w*$", re.UNICODE)


def validate_kind(kind: str) -> str:
    """Проверяет Тип.Имя и возвращает его в NFC."""
    parts = nfc(kind).split(".")
    if len(parts) == 2:
        parts[0] = canonical_kind(parts[0], "ru")  # Catalog/Довідник -> Справочник
    kind = ".".join(parts)
    if len(parts) != 2 or parts[0] not in REFERENCE_KINDS or not NAME.fullmatch(parts[1]):
        raise ValueError("Ожидается тип из метаданных: " + ", ".join(sorted(REFERENCE_KINDS)) + ".ИмяОбъекта")
    return kind


def validate_ref(ref: str) -> str:
    try:
        result = UUID(ref)
    except ValueError as exc:
        raise ValueError("Ожидается GUID, например 12345678-1234-1234-1234-123456789abc") from exc
    if result.int == 0:
        raise ValueError("Пустая ссылка не поддерживается")
    return str(result)


def parse_link(link: str) -> tuple[str, str]:
    """Внутренняя ссылка или URL публикации с фрагментом e1cib/data/."""
    parsed = urlsplit(link)
    if parsed.scheme and parsed.scheme not in {"http", "https", "e1c"}:
        raise ValueError("Ожидается e1cib/data/Тип.Имя?ref=... или URL публикации с такой ссылкой")
    candidate = unquote(parsed.fragment or link)
    if not candidate.startswith("e1cib/data/"):
        raise ValueError("Ожидается e1cib/data/Тип.Имя?ref=... или URL публикации с такой ссылкой")
    path, _, query = candidate.partition("?")
    kind = path.removeprefix("e1cib/data/")
    kind = validate_kind(kind)
    only_ref = "Ссылка должна содержать ровно один параметр ref"
    if not query:
        raise ValueError(only_ref)
    try:
        params = parse_qs(query, strict_parsing=True)
    except ValueError as exc:
        raise ValueError(only_ref) from exc
    values = params.get("ref", [])
    if set(params) != {"ref"} or len(values) != 1:
        raise ValueError(only_ref)
    value = values[0]
    if re.fullmatch(r"[a-fA-F0-9]{32}", value):
        # Формат платформы: группы UUID 4+5+3+2+1.
        value = value[24:32] + "-" + value[20:24] + "-" + value[16:20] + "-" + value[:4] + "-" + value[4:16]
    return kind, validate_ref(value)


def _required_str(data: dict, key: str, tool: str) -> str:
    """Обязательное строковое поле ответа 1С: иначе явная ошибка контракта."""
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{tool}: ответ 1С без обязательного поля {key}")
    return value


def format_references(result: dict, mask_pii: bool = False) -> str:
    lines = ["## Ссылки на объект", "", "В пределах прав и RLS HTTP-пользователя.", ""]
    groups: dict[str, list] = {}
    for hit in result.get("hits", []):
        # Группа — отображаемый ярлык: отсутствие поля не должно ронять инструмент.
        groups.setdefault(str(hit.get("found_in_meta") or "(без метаданных)"), []).append(hit)
    for meta, hits in groups.items():
        lines += [f"### {escape_pipe(meta)} ({len(hits)})", "", "| Объект / ключ | Поле | Вид |", "|---|---|---|"]
        for h in hits:
            # found_in_object — представление объекта, может содержать ПДн (ФИО, телефон).
            cells = [str(h.get(k, "")) for k in ("found_in_object", "path", "match_kind")]
            if mask_pii:
                cells[0] = mask_pii_text(cells[0])
            lines.append("| " + " | ".join(escape_pipe(c) for c in cells) + " |")
    if not groups:
        lines.append("Совпадений в проверенных областях не найдено.")
    if result.get("timeout_exceeded") or result.get("truncated") or result.get("skipped_names"):
        hints = {
            "limit_hits": "общий лимит limit_hits (увеличьте limit_hits, максимум 1000)",
            "limit_per_meta": "лимит на объект метаданных limit_per_meta (увеличьте limit_per_meta, максимум 100)",
            "timeout_budget_sec": "бюджет времени timeout_budget_sec (увеличьте timeout_budget_sec, максимум 120, или сузьте scope)",
        }
        reasons = [hints.get(str(x), str(x)) for x in result.get("limit_reasons") or []]
        if result.get("skipped_names"):
            reasons.append("часть полей/объектов пропущена (см. список ниже; проблема прав или запроса, лимиты не помогут)")
        lines += ["", "> Поиск неполный: " + ("; ".join(reasons) if reasons else "достигнут лимит или бюджет (причина не указана расширением)") + "."]
    for s in result.get("skipped_names", []):
        lines.append(f"- {escape_pipe(str(s.get('name', '')))}: {escape_pipe(str(s.get('reason', '')))}")
    return "\n".join(lines)


# Типы метаданных для /metadata-rights: английские имена контракта (/object,
# /form) и русские имена платформы принимаются наравне — тот же словарь,
# что в BSL-функции КаноническийТипМетаданных.
METADATA_RIGHTS_KINDS = frozenset({
    "Catalog", "Справочник", "Document", "Документ", "Enum", "Перечисление",
    "DataProcessor", "Обработка", "Report", "Отчет",
    "InformationRegister", "РегистрСведений",
    "AccumulationRegister", "РегистрНакопления",
    "AccountingRegister", "РегистрБухгалтерии",
    "CalculationRegister", "РегистрРасчета",
    "ChartOfAccounts", "ПланСчетов",
    "ChartOfCharacteristicTypes", "ПланВидовХарактеристик",
    "ChartOfCalculationTypes", "ПланВидовРасчета",
    "ExchangePlan", "ПланОбмена", "BusinessProcess", "БизнесПроцесс",
    "Task", "Задача",
    "Constant", "Константа",
})


def register(mcp, client, audit, mask_pii: bool = False):
    @mcp.tool(description="Найти ссылки на объект по GUID и полному имени типа. Области: catalogs, documents, information_registers, accumulation_registers, accounting_registers, calculation_registers, all. Поиск в пределах прав/RLS. Бюджет проверяется между запросами, текущий запрос не прерывается.", annotations=ToolAnnotations(read_only_hint=True))
    async def find_object_references(
        ref: str, ref_kind: str, scope: list[Scope] | None = None,
        limit_hits: Annotated[int, Field(ge=1, le=1000)] = 200,
        limit_per_meta: Annotated[int, Field(ge=1, le=100)] = 20,
        timeout_budget_sec: Annotated[int, Field(ge=1, le=120)] = 30,
    ) -> str:
        async def run():
            nonlocal ref_kind
            ref_kind = validate_kind(ref_kind)
            areas = DEFAULT_SCOPE if scope is None else scope
            if not areas:
                raise ValueError("scope не может быть пустым; используйте catalogs, documents, information_registers, accumulation_registers, accounting_registers, calculation_registers, all")
            body = dict(ref=validate_ref(ref), ref_kind=ref_kind, scope=areas, limit_hits=limit_hits, limit_per_meta=limit_per_meta, timeout_budget_sec=timeout_budget_sec)
            return format_references(await client.post("/refs", body), mask_pii)
        return await traced_text(audit, "find_object_references", run, args=dict(ref=ref, ref_kind=ref_kind, scope=scope, limit_hits=limit_hits, limit_per_meta=limit_per_meta, timeout_budget_sec=timeout_budget_sec))

    @mcp.tool(description="Навигация: mode=make формирует внутреннюю ссылку по ref (GUID) и kind (Тип.Имя); mode=resolve принимает link e1cib/data/... или URL публикации с таким фрагментом. URL другого сервера не загружается. Внутренняя ссылка открывается в клиенте текущей базы.", annotations=ToolAnnotations(read_only_hint=True))
    async def get_object_link(mode: Literal["make", "resolve"], ref: str = "", kind: str = "", link: str = "") -> str:
        async def run():
            target_kind, target_ref = parse_link(link) if mode == "resolve" else (kind, validate_ref(ref))
            target_kind = validate_kind(target_kind)
            r = await client.post("/object-link", dict(mode=mode, ref=target_ref, kind=target_kind))
            if not r.get("found"):
                return "Объект не найден или недоступен в пределах прав пользователя."
            presentation = str(r.get("presentation") or target_ref)
            label = (mask_pii_text(presentation) if mask_pii else presentation).replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]").replace("\n", " ")
            # Ссылка формируется платформой; запрещаем произвольные схемы в Markdown.
            output_link = r.get("link") or ""
            if not output_link.startswith("e1cib/data/") or any(c in output_link for c in "\r\n<>"):
                raise ValueError("Платформа вернула неподдерживаемую навигационную ссылку")
            output_link = output_link.replace("(", "%28").replace(")", "%29")
            return f"## Объект\n\n[{label}]({output_link})\n\nТип: `{_required_str(r, 'kind', 'get_object_link')}`\nGUID: `{_required_str(r, 'ref', 'get_object_link')}`"
        return await traced_text(audit, "get_object_link", run, args={"mode": mode, "ref": ref, "kind": kind})

    @mcp.tool(description="Права объекта метаданных для текущего HTTP-пользователя; user_name — предпросмотр эффективных прав и наличия RLS для пользователя ИБ (плюс имена его ролей) по API прав платформы, без выполнения запросов от его имени; user_name и roles требуют административных прав. metadata_object — Тип.Имя, тип принимается в английской (Catalog, Document), русской (Справочник, Документ) или украинской (Довідник) форме. rights — имена прав платформы, пустой список использует типовые права объекта. Проверка RLS не выполняется. Недоступная проверка не означает отсутствие права.", annotations=ToolAnnotations(read_only_hint=True))
    async def get_metadata_rights(metadata_object: str, user_name: str = "", rights: list[str] | None = None, roles: list[str] | None = None) -> str:
        async def run():
            nonlocal metadata_object
            parts = nfc(metadata_object).split(".")
            if len(parts) == 2:
                if parts[0] not in METADATA_RIGHTS_KINDS:  # en/ru уходят как есть
                    parts[0] = canonical_kind(parts[0], "en")  # Довідник -> Catalog
            metadata_object = ".".join(parts)
            if len(parts) != 2 or not all(NAME.fullmatch(p) for p in parts):
                raise ValueError("metadata_object: ожидается Тип.Имя из метаданных")
            if parts[0] not in METADATA_RIGHTS_KINDS:
                raise ValueError("metadata_object: неизвестный тип; принимаются английские (Catalog, Document), русские (Справочник, Документ) и украинские (Довідник, Документ) имена")
            r = await client.post("/metadata-rights", dict(metadata_object=metadata_object, user_name=user_name, rights=rights or [], roles=roles or []))
            # Колонка RLS появляется только в предпросмотре «от имени user_name».
            preview = any("rls" in row for row in r.get("rights", []))
            lines = ["## Права метаданных", "", "RLS-ограничения не анализируются.", "", "| Право | Пользователь / роль | Доступ |" + (" RLS |" if preview else ""), "|---|---|---|" + ("---|" if preview else "")]
            for row in r.get("rights", []):
                allowed = row.get("allowed")
                value = "да" if allowed is True else "нет" if allowed is False else "проверка недоступна"
                rls = ""
                if preview:
                    flag = row.get("rls")
                    rls = " " + ("есть ограничение" if flag is True else "нет" if flag is False else "неизвестно") + " |"
                lines.append(f"| {escape_pipe(str(row.get('right', '')))} | {escape_pipe(str(row.get('subject', '')))} | {value} |{rls}")
            if r.get("user_roles"):
                lines.append("\nРоли пользователя: " + ", ".join(f"`{escape_pipe(str(x))}`" for x in r["user_roles"]))
            lines += [f"\n> {escape_pipe(n)}" for n in r.get("notes", [])]
            return "\n".join(lines)
        return await traced_text(audit, "get_metadata_rights", run, args={"metadata_object": metadata_object, "user_name": user_name, "rights": rights, "roles": roles})
