"""Свойства объектов метаданных из XML-выгрузки, которых не отдаёт HTTP-сервис.

Файлы читаются при вызове, FTS-индекс не нужен. Разбирается только XML-формат
выгрузки; EDT (.mdo) не поддерживается.
"""

from __future__ import annotations

import logging
import os
import time
import xml.etree.ElementTree as ET
from typing import Any

from mcp_baf.dumpindex.extroots import discover_extension_roots
from mcp_baf.dumpindex.modulenames import EXTENSION_DIR_NAME, METADATA_TYPES, nfc
from mcp_baf.dumpindex.xmlguard import guard, parse_file

logger = logging.getLogger(__name__)

# Типы, которые читаются только из dump: тип -> каталог выгрузки. Отдельно от
# OBJECT_TYPE_TO_DUMP_DIR: та таблица — белый список HTTP-путей.
DUMP_ONLY_DIRS = {
    "ScheduledJob": "ScheduledJobs",
    "CommonAttribute": "CommonAttributes",
    "Sequence": "Sequences",
    "FunctionalOption": "FunctionalOptions",
    "FunctionalOptionsParameter": "FunctionalOptionsParameters",
    "DocumentJournal": "DocumentJournals",
}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el: ET.Element | None, name: str) -> ET.Element | None:
    if el is None:
        return None
    return next((c for c in el if _local(c.tag) == name), None)


def _children(el: ET.Element | None, name: str) -> list[ET.Element]:
    return [] if el is None else [c for c in el if _local(c.tag) == name]


def _text(el: ET.Element | None, name: str) -> str:
    child = _child(el, name)
    return "" if child is None else nfc((child.text or "").strip())


def _leaves(el: ET.Element | None) -> list[str]:
    """Тексты всех листьев списка ссылок (<xr:Item>, <xr:Object>)."""
    if el is None:
        return []
    return [
        nfc(e.text.strip())
        for e in el.iter()
        if e is not el and not len(e) and (e.text or "").strip()
    ]


def _synonyms(el: ET.Element | None) -> dict[str, str]:
    return {
        _text(item, "lang"): _text(item, "content")
        for item in _children(el, "item")
    }


def pick_synonym(synonyms: dict[str, str]) -> str:
    return synonyms.get("ru") or next(iter(synonyms.values()), "")


def _roots(dump_dir: str) -> list[tuple[str, str]]:
    """(имя расширения или '', каталог): сначала основная выгрузка."""
    roots = [("", dump_dir)]
    ext_dir = os.path.join(dump_dir, EXTENSION_DIR_NAME)
    if os.path.isdir(ext_dir):
        roots += [(nfc(n), os.path.join(ext_dir, n)) for n in sorted(os.listdir(ext_dir))]
    roots += [
        (name, os.path.join(dump_dir, *rel.split("/")))
        for rel, name in sorted(discover_extension_roots(dump_dir).items())
        if name
    ]
    return roots


def _xml_files(dump_dir: str, root: str, directory: str) -> dict[str, str]:
    """NFC-имя объекта -> путь к XML (имена файлов на macOS бывают в NFD)."""
    base = os.path.join(root, directory)
    real = os.path.realpath(dump_dir) + os.sep
    try:
        entries = sorted(os.listdir(base))
    except OSError:
        return {}
    result = {}
    for entry in entries:
        path = os.path.join(base, entry)
        # Симлинки за пределы dump не читаются: выгрузку могли принести извне.
        if entry.endswith(".xml") and os.path.realpath(path).startswith(real):
            result[nfc(entry[:-4])] = path
    return result


def _parse(path: str) -> ET.Element:
    try:
        return parse_file(path)
    except (OSError, ET.ParseError) as exc:
        raise ValueError(f"файл выгрузки не читается: {os.path.basename(path)}: {exc}") from exc


def read_object(dump_dir: str, object_type: str, name: str) -> dict[str, Any]:
    """Объект метаданных из выгрузки. name уже проверено validate_metadata_name."""
    directory = DUMP_ONLY_DIRS.get(object_type, object_type + "s")
    # shortcut: берётся первое найденное определение (основная выгрузка раньше
    # расширений), дополнения заимствованного объекта из расширений не сливаются.
    for extension, root in _roots(dump_dir):
        path = _xml_files(dump_dir, root, directory).get(name)
        if path:
            break
    else:
        raise ValueError(f"объект {object_type}.{name} не найден в dump-выгрузке")

    obj = next(iter(_parse(path)), None)
    props = _child(obj, "Properties")
    if props is None:
        raise ValueError(f"в файле выгрузки {object_type}.{name} нет свойств объекта")
    result: dict[str, Any] = {
        "name": _text(props, "Name") or name,
        "synonym": pick_synonym(_synonyms(_child(props, "Synonym"))),
        "comment": _text(props, "Comment"),
        "extension": extension,
    }
    children = _child(obj, "ChildObjects")
    reader = _READERS.get(object_type)
    if reader:
        result.update(reader(props, children, path))
    if object_type == "FunctionalOptionsParameter":
        result["options"] = _linked_options(dump_dir, result["use"])
    return result


def _named(el: ET.Element) -> tuple[ET.Element | None, dict[str, Any]]:
    props = _child(el, "Properties")
    return props, {
        "name": _text(props, "Name"),
        "synonym": pick_synonym(_synonyms(_child(props, "Synonym"))),
    }


def _type_info(type_el: ET.Element | None) -> dict[str, Any]:
    info: dict[str, Any] = {"types": [], "qualifiers": {}}
    if type_el is None:
        return info
    for child in type_el:
        if _local(child.tag) in ("Type", "TypeSet"):
            info["types"].append(nfc((child.text or "").strip()))
        else:  # StringQualifiers / NumberQualifiers / DateQualifiers
            info["qualifiers"].update(
                (_local(q.tag), (q.text or "").strip()) for q in child
            )
    return info


_SCHEDULE_ATTRS = (
    "BeginDate", "EndDate", "BeginTime", "EndTime", "CompletionTime",
    "CompletionInterval", "RepeatPeriodInDay", "RepeatPause", "WeekDayInMonth",
    "DayInMonth", "WeeksPeriod", "DaysRepeatPeriod",
)


def _schedule(el: ET.Element) -> dict[str, Any]:
    return {
        **{a: el.get(a, "") for a in _SCHEDULE_ATTRS},
        "WeekDays": [int(x) for x in _text(el, "WeekDays").split()],
        "Months": [int(x) for x in _text(el, "Months").split()],
        "detailed": [_schedule(d) for d in _children(el, "DetailedDailySchedules")],
    }


def _scheduled_job(props, _children_el, path) -> dict[str, Any]:
    result: dict[str, Any] = {
        key: _text(props, key)
        for key in (
            "MethodName", "Use", "Predefined", "Key", "Description",
            "RestartCountOnFailure", "RestartIntervalOnFailure",
        )
    }
    result["schedule"] = None
    schedule_path = os.path.join(path[:-4], "Ext", "Schedule.xml")
    if os.path.isfile(schedule_path):
        element = _child(_parse(schedule_path), "Schedule")
        if element is not None:
            result["schedule"] = _schedule(element)
            path = schedule_path
    result["file_date"] = time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(path)))
    return result


def _common_attribute(props, _children_el, _path) -> dict[str, Any]:
    return {
        **_type_info(_child(props, "Type")),
        "autoUse": _text(props, "AutoUse"),
        "separation": {
            key: _text(props, key)
            for key in (
                "DataSeparation", "SeparatedDataUse", "DataSeparationValue",
                "DataSeparationUse", "ConditionalSeparation", "UsersSeparation",
                "AuthenticationSeparation", "ConfigurationExtensionsSeparation",
            )
            if _text(props, key)
        },
        "content": [
            (_text(item, "Metadata"), _text(item, "Use"))
            for item in _children(_child(props, "Content"), "Item")
        ],
    }


def _sequence(props, children_el, _path) -> dict[str, Any]:
    dimensions = []
    for el in _children(children_el, "Dimension"):
        dim_props, dim = _named(el)
        dim.update(_type_info(_child(dim_props, "Type")))
        dim["documentMap"] = _leaves(_child(dim_props, "DocumentMap"))
        dim["registerRecordsMap"] = _leaves(_child(dim_props, "RegisterRecordsMap"))
        dimensions.append(dim)
    return {
        "moveBoundaryOnPosting": _text(props, "MoveBoundaryOnPosting"),
        "documents": _leaves(_child(props, "Documents")),
        "registerRecords": _leaves(_child(props, "RegisterRecords")),
        "dimensions": dimensions,
    }


def _functional_option(props, _children_el, _path) -> dict[str, Any]:
    return {
        "location": _text(props, "Location"),
        "privilegedGetMode": _text(props, "PrivilegedGetMode"),
        "content": _leaves(_child(props, "Content")),
    }


def _functional_options_parameter(props, _children_el, _path) -> dict[str, Any]:
    return {"use": _leaves(_child(props, "Use"))}


def _document_journal(props, children_el, _path) -> dict[str, Any]:
    columns = []
    for el in _children(children_el, "Column"):
        col_props, column = _named(el)
        column["references"] = _leaves(_child(col_props, "References"))
        columns.append(column)
    return {
        "documents": _leaves(_child(props, "RegisteredDocuments")),
        "columns": columns,
    }


def _accounting_register(_props, children_el, _path) -> dict[str, Any]:
    result = {}
    for tag, key in (("Dimension", "dimensions"), ("Resource", "resources")):
        flags = {}
        for el in _children(children_el, tag):
            props = _child(el, "Properties")
            flags[_text(props, "Name")] = {
                "balance": _text(props, "Balance"),
                "accountingFlag": _text(props, "AccountingFlag"),
                "extDimensionAccountingFlag": _text(props, "ExtDimensionAccountingFlag"),
            }
        result[key] = flags
    return result


_READERS = {
    "ScheduledJob": _scheduled_job,
    "CommonAttribute": _common_attribute,
    "Sequence": _sequence,
    "FunctionalOption": _functional_option,
    "FunctionalOptionsParameter": _functional_options_parameter,
    "DocumentJournal": _document_journal,
    "AccountingRegister": _accounting_register,
}


def _linked_options(dump_dir: str, use: list[str]) -> list[tuple[str, str]]:
    """Опции, чьё Location лежит в объекте из Use параметра (так их связывает платформа)."""
    owners = {".".join(ref.split(".")[:2]) for ref in use}
    found: dict[str, str] = {}
    for _extension, root in _roots(dump_dir):
        for name, path in _xml_files(dump_dir, root, "FunctionalOptions").items():
            try:
                props = _child(next(iter(_parse(path)), None), "Properties")
            except ValueError as exc:
                logger.warning("metaparser: %s", exc)
                continue
            location = _text(props, "Location")
            if ".".join(location.split(".")[:2]) in owners:
                found.setdefault(name, location)
    return sorted(found.items())


def _head_names(path: str) -> tuple[str, dict[str, str]]:
    """(Name, синонимы) без разбора всего файла: оба стоят в начале Properties."""
    parser = ET.XMLPullParser(("end",))
    name = ""
    with open(path, "rb") as f:
        # DTD возможна только перед корнем, т.е. в первом куске, который видит guard.
        while chunk := f.read(8192):
            parser.feed(guard(chunk))
            for _event, el in parser.read_events():
                tag = _local(el.tag)
                if tag == "Name" and not name:
                    name = nfc((el.text or "").strip())
                elif tag == "Synonym":
                    return name, _synonyms(el)
    return name, {}


def _fold(text: str) -> str:
    return nfc(text).casefold().replace("ё", "е")


def suggest_objects(
    dump_dir: str, term: str, skip_suffixes: tuple[str, ...] = (), limit: int = 3
) -> list[str]:
    """До limit объектов «Тип.Имя (синоним)», где term — часть имени или синонима."""
    needle = _fold(term.strip())
    if not needle:
        return []
    found: dict[str, tuple[tuple, str]] = {}
    for _extension, root in _roots(dump_dir):
        for _singular, directory, russian in METADATA_TYPES:
            for file_name, path in _xml_files(dump_dir, root, directory).items():
                if file_name.endswith(skip_suffixes):
                    continue
                try:
                    name, synonyms = _head_names(path)
                except (OSError, ValueError, ET.ParseError) as exc:
                    logger.warning("metaparser: %s: %s", path, exc)
                    continue
                name = name or file_name
                folded = [_fold(s) for s in synonyms.values()]
                if not any(needle in s for s in [_fold(name), *folded]):
                    continue
                shown = pick_synonym(synonyms)
                full = f"{russian}.{name}"
                rank = (needle not in folded, len(shown or name), full)
                found.setdefault(full, (rank, f"{full} ({shown})" if shown else full))
    return [text for _rank, text in sorted(found.values())[:limit]]
