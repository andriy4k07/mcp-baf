"""Инструмент get_object_structure: реквизиты и структура объекта метаданных."""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from mcp_baf_audit import AuditWriter
from mcp_baf.client import OneCClient
from mcp_baf.dumpindex.metaparser import DUMP_ONLY_DIRS, read_object
from mcp_baf.dumpindex.modulenames import OBJECT_TYPE_TO_DUMP_DIR, nfc
from mcp_baf.tools.common import (
    canonical_kind, object_path_segments, traced_text, truncate_output,
    validate_metadata_name,
)

logger = logging.getLogger(__name__)


def register(
    mcp: MCPServer, client: OneCClient, audit: AuditWriter, dump_dir: str = ""
) -> None:
    @mcp.tool(
        name="get_object_structure",
        title="Реквизиты и структура объекта",
        description=(
            "Получить реквизиты (включая стандартные: Ссылка, Код, Номер, Дата, Период), табличные части, измерения, ресурсы, значения перечисления "
            "и типы полей объекта метаданных 1С. "
            "Покажет из чего состоит справочник, документ, регистр, перечисление: "
            "какие поля, колонки, свойства, значения. "
            "Используй когда спрашивают про реквизиты, состав или структуру конкретного объекта "
            "(например «какие реквизиты у справочника Валюты» или «какие значения у перечисления СтатусыЗаказов»). "
            "Результат содержит точные имена реквизитов, табличных частей и значений перечислений "
            "для запросов и кода. "
            "Вызывай перед написанием запросов или кода, работающего с объектом. "
            "Только при запуске с --dump (читаются из выгрузки): расписание регламентного "
            "задания, состав общего реквизита, последовательности, функциональные опции и их "
            "параметры, колонки журнала документов, флаги учёта регистра бухгалтерии."
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def get_object_structure(
        object_type: Annotated[str, Field(description=(
            "Тип объекта метаданных: Catalog, Document, Enum, InformationRegister, "
            "AccumulationRegister, AccountingRegister, CalculationRegister, ChartOfAccounts, "
            "ChartOfCharacteristicTypes, ChartOfCalculationTypes, ExchangePlan, BusinessProcess, "
            "Task, DataProcessor, Report (принимаются и русские/украинские имена: Справочник, Довідник). Для Enum дополнительно возвращается поле values "
            "со списком значений перечисления. "
            "Из dump (нужен --dump): ScheduledJob, CommonAttribute, Sequence, FunctionalOption, "
            "FunctionalOptionsParameter, DocumentJournal."
        ))],
        object_name: Annotated[str, Field(
            description="Имя объекта метаданных, например РеализацияТоваровУслуг"
        )],
    ) -> str:
        async def run() -> str:
            if not object_type or not object_name:
                raise ValueError("object_type and object_name are required")
            kind = dump_only_kind(object_type)
            if kind:
                name = validate_metadata_name(object_name, "object_name")
                if not dump_dir:
                    raise ValueError(f"object_type={kind} доступен только при запуске с --dump")
                info = await asyncio.to_thread(read_object, dump_dir, kind, name)
                return truncate_output(format_dump_object(kind, info))
            # Оба сегмента подставляются в URL: белый список типов + имя по регексу.
            url_type, url_name = object_path_segments(
                object_type, object_name, OBJECT_TYPE_TO_DUMP_DIR
            )
            obj = await client.get(f"/object/{url_type}/{url_name}")
            note = ""
            if dump_dir and url_type == "AccountingRegister":
                try:
                    info = await asyncio.to_thread(
                        read_object, dump_dir, url_type, nfc(object_name)
                    )
                    merge_accounting_flags(obj, info)
                except Exception as exc:  # noqa: BLE001 — HTTP-ответ важнее обогащения
                    logger.warning(
                        "accounting flags from dump failed: %s: %s", object_name, exc
                    )
                    note = f"\n> Флаги учёта из dump недоступны: {exc}\n"
            return truncate_output(format_object_structure(obj) + note)

        return await traced_text(
            audit, "get_object_structure", run,
            args={"object_type": object_type, "object_name": object_name},
        )


def dump_only_kind(object_type: str) -> str:
    """Тип, читаемый только из dump (en/ru/ua, ед. и мн. число), или ''."""
    kind = canonical_kind(object_type, "en")
    if kind in DUMP_ONLY_DIRS:
        return kind
    plural = canonical_kind(object_type, "ru_pl")
    return next(
        (k for k in DUMP_ONLY_DIRS if canonical_kind(DUMP_ONLY_DIRS[k], "ru_pl") == plural), ""
    )


def merge_accounting_flags(obj: dict[str, Any], info: dict[str, Any]) -> None:
    for section in ("dimensions", "resources"):
        for item in obj.get(section) or []:
            item.update(info[section].get(nfc(item.get("name", "")), {}))


# Сегменты ссылок XML, которых нет в общей таблице видов метаданных.
_REF_SEGMENTS = {
    "Attribute": "Реквизит", "StandardAttribute": "СтандартныйРеквизит",
    "Dimension": "Измерение", "Resource": "Ресурс", "TabularSection": "ТабличнаяЧасть",
    "Command": "Команда", "Form": "Форма", "Subsystem": "Подсистема", "Role": "Роль",
    "CommonModule": "ОбщийМодуль", "CommonForm": "ОбщаяФорма",
    "CommonCommand": "ОбщаяКоманда", "SessionParameter": "ПараметрСеанса",
    "AccountingFlag": "ПризнакУчета",
    "ExtDimensionAccountingFlag": "ПризнакУчетаСубконто",
}


def _ref(ref: str) -> str:
    """Document.X.Attribute.Y -> Документ.X.Реквизит.Y (как ПолноеИмя() в 1С)."""
    parts = ref.split(".")
    for i in range(0, len(parts), 2):  # на нечётных местах — имена объектов
        parts[i] = _REF_SEGMENTS.get(parts[i]) or canonical_kind(parts[i], "ru")
    return ".".join(parts)


_PRIMITIVES = {"string": "Строка", "decimal": "Число", "boolean": "Булево", "dateTime": "Дата"}


def _type_text(info: dict[str, Any]) -> str:
    names = []
    for raw in info["types"]:
        prefix, _, value = raw.rpartition(":")
        if prefix == "xs":
            names.append(_PRIMITIVES.get(value, value))
        else:  # cfg:CatalogRef.X, cfg:DefinedType.X
            kind, dot, name = value.partition(".")
            names.append(canonical_kind(kind.removesuffix("Ref"), "ru") + dot + name)
    q = info["qualifiers"]
    details = []
    if q.get("Length") not in (None, "0"):
        details.append(f"длина {q['Length']}")
    if "Digits" in q:
        details.append(f"точность {q['Digits']}, масштаб {q.get('FractionDigits', '0')}")
    if q.get("DateFractions"):
        details.append(q["DateFractions"])
    text = ", ".join(names) or "не задан"
    return f"{text} ({', '.join(details)})" if details else text


_WEEK_DAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


def _schedule_facts(s: dict[str, Any]) -> list[str]:
    """Только заданные параметры расписания: нули и значения по умолчанию опущены."""
    def given(key: str, empty: tuple[str, ...] = ("", "0")) -> str:
        return "" if s[key] in empty else s[key]

    facts = []
    if days := given("DaysRepeatPeriod"):
        facts.append("каждый день" if days == "1" else f"каждые {days} дн.")
    if weeks := given("WeeksPeriod", ("", "0", "1")):
        facts.append(f"раз в {weeks} нед.")
    if period := given("RepeatPeriodInDay"):
        facts.append(f"повтор в течение дня каждые {period} с")
    if pause := given("RepeatPause"):
        facts.append(f"пауза между повторами {pause} с")
    for key, label in (
        ("BeginDate", "с даты"), ("EndDate", "по дату"),
        ("BeginTime", "начало"), ("EndTime", "окончание"),
        ("CompletionTime", "завершить после"),
    ):
        if value := given(key, ("", "0001-01-01", "00:00:00")):
            facts.append(f"{label} {value}")
    if interval := given("CompletionInterval"):
        facts.append(f"завершить через {interval} с")
    if s["WeekDays"] and len(s["WeekDays"]) < 7:
        facts.append(
            "дни недели: " + ", ".join(_WEEK_DAYS[d - 1] for d in s["WeekDays"] if 0 < d <= 7)
        )
    if s["Months"] and len(s["Months"]) < 12:
        facts.append("месяцы: " + ", ".join(map(str, s["Months"])))
    if day := given("DayInMonth"):
        facts.append(f"день месяца {day}")
    if week_day := given("WeekDayInMonth"):
        facts.append(f"неделя месяца для дня недели: {week_day}")
    return facts


def _list_section(lines: list[str], title: str, refs: list[str]) -> None:
    lines.append(f"## {title} ({len(refs)})")
    lines.extend(f"- {_ref(ref)}" for ref in refs)
    lines.append("")


def _format_scheduled_job(info: dict[str, Any], lines: list[str]) -> None:
    for key, label in (
        ("MethodName", "Метод"), ("Use", "Использование"), ("Predefined", "Предопределенное"),
        ("Key", "Ключ"), ("Description", "Наименование"),
        ("RestartCountOnFailure", "Повторов при аварийном завершении"),
        ("RestartIntervalOnFailure", "Интервал повтора при аварии, с"),
    ):
        value = info[key]
        if value:
            value = {"true": "Да", "false": "Нет"}.get(value, value)
            lines.append(f"- {label}: {_ref(value) if key == 'MethodName' else value}")
    lines.extend(["", "## Расписание"])
    schedule = info["schedule"]
    if schedule is None:
        lines.append("В выгрузке не задано (нет Ext/Schedule.xml).")
    else:
        facts = _schedule_facts(schedule)
        lines.extend(f"- {fact}" for fact in facts or ["повторы и ограничения не заданы"])
        for number, day in enumerate(schedule["detailed"], 1):
            lines.append(f"- интервал {number}: " + "; ".join(_schedule_facts(day)))
    lines.extend([
        "",
        f"> Расписание конфигуратора из dump (файл от {info['file_date']}). В живой базе "
        "расписание и признак использования мог изменить администратор.",
    ])


def _format_common_attribute(info: dict[str, Any], lines: list[str]) -> None:
    lines.append(f"- Тип: {_type_text(info)}")
    lines.append(f"- Автоиспользование: {info['autoUse']}")
    separation = info["separation"]
    if separation.get("DataSeparation", "DontUse") == "DontUse":
        lines.append("- Разделение данных: DontUse")
    else:
        lines.extend(["", "## Разделение данных"])
        lines.extend(f"- {key}: {_ref(value)}" for key, value in separation.items())
    lines.extend(["", f"## Состав ({len(info['content'])})"])
    for use in sorted({use for _, use in info["content"]}):
        note = f" (по автоиспользованию: {info['autoUse']})" if use == "Auto" else ""
        lines.extend(["", f"### Использование: {use}{note}"])
        lines.extend(f"- {_ref(ref)}" for ref, u in info["content"] if u == use)


def _format_sequence(info: dict[str, Any], lines: list[str]) -> None:
    lines.extend([f"- Перемещение границы при проведении: {info['moveBoundaryOnPosting']}", ""])
    _list_section(lines, "Документы", info["documents"])
    _list_section(lines, "Движения регистров", info["registerRecords"])
    lines.append("## Измерения")
    for dim in info["dimensions"]:
        lines.append(f"- **{dim['name']}** ({dim['synonym']}) — {_type_text(dim)}")
        for key, label in (("documentMap", "документы"), ("registerRecordsMap", "движения")):
            if dim[key]:
                lines.append(f"  - {label}: " + ", ".join(map(_ref, dim[key])))


def _format_functional_option(info: dict[str, Any], lines: list[str]) -> None:
    lines.append(f"- Хранение значения: {_ref(info['location'])}")
    lines.extend([f"- Привилегированный режим получения: {info['privilegedGetMode']}", ""])
    _list_section(lines, "Состав", info["content"])


def _format_functional_options_parameter(info: dict[str, Any], lines: list[str]) -> None:
    _list_section(lines, "Использование", info["use"])
    lines.append(f"## Связанные функциональные опции ({len(info['options'])})")
    if info["options"]:
        lines.append("Хранятся в объектах из «Использования»:")
    lines.extend(f"- {name} — {_ref(location)}" for name, location in info["options"])


def _format_document_journal(info: dict[str, Any], lines: list[str]) -> None:
    lines.append("## Графы")
    for column in info["columns"]:
        refs = ", ".join(map(_ref, column["references"])) or "нет ссылок"
        lines.append(f"- **{column['name']}** ({column['synonym']}) — {refs}")
    lines.append("")
    _list_section(lines, "Регистрируемые документы", info["documents"])


_DUMP_FORMATTERS = {
    "ScheduledJob": _format_scheduled_job,
    "CommonAttribute": _format_common_attribute,
    "Sequence": _format_sequence,
    "FunctionalOption": _format_functional_option,
    "FunctionalOptionsParameter": _format_functional_options_parameter,
    "DocumentJournal": _format_document_journal,
}


def format_dump_object(kind: str, info: dict[str, Any]) -> str:
    lines = [f"# {info['name']} ({info['synonym']})", ""]
    source = "> Источник: dump-выгрузка конфигурации"
    if info["extension"]:
        source += f", расширение {info['extension']}"
    lines.extend([source, ""])
    if info["comment"]:
        lines.extend([info["comment"], ""])
    _DUMP_FORMATTERS[kind](info, lines)
    return "\n".join(lines) + "\n"


def format_object_structure(obj: dict[str, Any]) -> str:
    lines = [f"# {obj.get('name', '')} ({obj.get('synonym', '')})", ""]

    if obj.get("type") or obj.get("type_names"):  # константа: тип на верхнем уровне
        lines.extend(["## Тип константы", _attr_line(obj), ""])

    attr_sections = [
        ("Измерения", obj.get("dimensions")),
        ("Ресурсы", obj.get("resources")),
        ("Стандартные реквизиты", obj.get("standardAttributes")),
        ("Реквизиты", obj.get("attributes")),
    ]
    for title, items in attr_sections:
        if not items:
            continue
        lines.append(f"## {title}")
        lines.extend(_attr_line(attr) for attr in items)
        lines.append("")

    tabular_parts = obj.get("tabularParts") or []
    if tabular_parts:
        lines.append("## Табличные части")
        for tp in tabular_parts:
            lines.append("")
            lines.append(f"### {tp.get('name', '')}")
            lines.extend(_attr_line(attr) for attr in tp.get("attributes") or [])

    values = obj.get("values") or []
    if values:
        lines.append("## Значения")
        for v in values:
            line = f"- **{v.get('name', '')}** ({v.get('synonym', '')})"
            if v.get("comment"):
                line += f" — {v['comment']}"
            lines.append(line)
        lines.append("")

    return "\n".join(lines) + "\n"


def _attr_line(attr: dict[str, Any]) -> str:
    type_text = attr.get("type", "")
    type_names = attr.get("type_names") or []
    if type_names:
        # type_names — полные имена типов (Справочник.Номенклатура), их
        # Строка(Тип) не содержит; без них агент не видит связи объектов.
        type_text = ", ".join(str(name) for name in type_names)
    details = []
    if attr.get("length"):
        details.append(f"длина {attr['length']}")
    if attr.get("precision") is not None:
        details.append(f"точность {attr['precision']}, масштаб {attr.get('scale', 0)}")
    if details:
        type_text += " (" + ", ".join(details) + ")"
    # Флаги учёта регистра бухгалтерии (из dump).
    if attr.get("balance"):
        type_text += ", балансовый" if attr["balance"] == "true" else ", небалансовый"
    for key, label in (
        ("accountingFlag", "признак учета"),
        ("extDimensionAccountingFlag", "признак учета субконто"),
    ):
        if attr.get(key):
            type_text += f", {label}: {attr[key].rsplit('.', 1)[-1]}"
    return (
        f"- **{attr.get('name', '')}** ({attr.get('synonym', '')}) "
        f"— {type_text}"
    )
