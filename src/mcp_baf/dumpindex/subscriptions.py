"""Подписки на события (EventSubscriptions) по источнику: чтение XML-выгрузки на лету.

Независимая реализация: дерево метаданных показывает лишь категорию подписок,
а здесь отвечаем «какие обработчики срабатывают для Тип.Имя». XML читается
при вызове (в реальной выгрузке ~160 подписок), поэтому работает до готовности
FTS-индекса и всегда свежий. Формат EDT (.mdo) не разбирается, только считается.
"""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from mcp_baf.dumpindex.dcs import type_aliases
from mcp_baf.dumpindex.extroots import discover_extension_roots
from mcp_baf.dumpindex.modulenames import EXTENSION_DIR_NAME, OBJECT_TYPE_TO_DUMP_DIR, nfc
from mcp_baf.dumpindex.xmlguard import parse_file

MAX_PROBLEMS_SHOWN = 10
SUBS_DIR = "EventSubscriptions"
TYPES_DIR = "DefinedTypes"

# Типы вне METADATA_TYPES: (англ. ед., англ. мн., рус. ед., рус. мн.).
_EXTRA_FAMILIES = (
    ("DocumentJournal", "DocumentJournals", "ЖурналДокументов", "ЖурналыДокументов"),
    ("Sequence", "Sequences", "Последовательность", "Последовательности"),
)

# Вид источника в XML (суффикс типа) -> подпись.
_KIND_LABELS = {
    "Object": "объект", "Manager": "менеджер",
    "RecordSet": "набор записей", "ValueManager": "менеджер значения",
}
_TYPE_RE = re.compile(r"^(?P<fam>[A-Za-z]+?)(?P<kind>ValueManager|RecordSet|Manager|Object)$")
_NAME_RE = re.compile(r"\w+")

_EVENT_RU = {
    "BeforeWrite": "ПередЗаписью", "OnWrite": "ПриЗаписи",
    "BeforeDelete": "ПередУдалением", "Posting": "ОбработкаПроведения",
    "UndoPosting": "ОбработкаУдаленияПроведения", "Filling": "ОбработкаЗаполнения",
    "FillCheckProcessing": "ОбработкаПроверкиЗаполнения", "OnCopy": "ПриКопировании",
    "OnSetNewNumber": "ПриУстановкеНовогоНомера", "OnSetNewCode": "ПриУстановкеНовогоКода",
    "FormGetProcessing": "ОбработкаПолученияФормы",
    "PresentationGetProcessing": "ОбработкаПолученияПредставления",
    "PresentationFieldsGetProcessing": "ОбработкаПолученияПолейПредставления",
    "OnReceiveDataFromMaster": "ПриПолученииДанныхОтГлавного",
    "OnReceiveDataFromSlave": "ПриПолученииДанныхОтПодчиненного",
    "OnSendDataToMaster": "ПриОтправкеДанныхГлавному",
    "OnSendDataToSlave": "ПриОтправкеДанныхПодчиненному",
}

_USAGE = (
    "query для mode=subscriptions: Тип.Имя, например Документ.РеализацияТоваров, "
    "Documents.РеализацияТоваров, РегистрСведений.Курсы; можно указать вид источника "
    "как в XML: DocumentObject.Имя, DocumentManager.Имя, DocumentJournalManager.Имя, "
    "InformationRegisterRecordSet.Имя, ConstantValueManager.Имя"
)


@dataclass
class Subscription:
    name: str
    event: str
    handler: str
    extension: str
    path: str
    hits: set[tuple[str, str]] = field(default_factory=set)  # (вид, как найдено)


@dataclass
class Found:
    items: list[Subscription] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    edt: int = 0  # .mdo-подписок (формат не поддерживается)
    has_dir: bool = False  # найден хоть один каталог EventSubscriptions
    object_found: bool = True  # сам объект Тип.Имя есть в выгрузке


def _families() -> dict[str, str]:
    """Любое написание типа (lower) -> каноническое английское ед.ч."""
    out: dict[str, str] = {}
    for token in ("Catalog", "Document", "DataProcessor", "Report", "InformationRegister",
                  "AccumulationRegister", "AccountingRegister", "CalculationRegister",
                  "ChartOfAccounts", "ChartOfCharacteristicTypes", "ChartOfCalculationTypes",
                  "ExchangePlan", "BusinessProcess", "Task", "Enum", "Constant"):
        for n in type_aliases(token):
            out[n.lower()] = token
    for names in _EXTRA_FAMILIES:
        for n in names:
            out[n.lower()] = names[0]
    return out


def parse_query(query: str) -> tuple[str, str, str | None]:
    """query -> (семейство, имя без регистра, вид источника или None)."""
    token, _, name = nfc(query).strip().partition(".")
    name = name.strip()
    token = token.strip()
    fams = _families()
    kind = None
    fam = fams.get(token.lower())
    if fam is None:  # явный вид как в XML: DocumentObject, ConstantValueManager
        m = _TYPE_RE.match(token)
        if m and m["fam"].lower() in fams:
            fam = fams[m["fam"].lower()]
            kind = m["kind"]
    if fam is None or not _NAME_RE.fullmatch(name):
        raise ValueError(_USAGE)
    return fam, name.casefold(), kind


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _types_of(parent: ET.Element | None) -> list[str]:
    """Тексты Type/TypeSet дочерних элементов без префикса пространства (cfg:)."""
    out = []
    for e in parent if parent is not None else ():
        if _local(e.tag) in ("Type", "TypeSet") and (e.text or "").strip():
            out.append((_local(e.tag), e.text.strip().split(":", 1)[-1]))
    return out


def _safe(path: str, root_real: str) -> bool:
    return os.path.realpath(path).startswith(root_real + os.sep)


def _xml_files(directory: str, root_real: str, rel_of, problems: list[str]) -> list[str]:
    try:
        names = sorted(n for n in os.listdir(directory) if n.lower().endswith(".xml"))
    except OSError as exc:
        problems.append(f"{rel_of(directory)}: каталог не прочитан ({exc.__class__.__name__})")
        return []
    out = []
    for n in names:
        p = os.path.join(directory, n)
        if not os.path.isfile(p):
            continue
        if not _safe(p, root_real):
            problems.append(f"{rel_of(p)}: путь ведёт за пределы дампа")
            continue
        out.append(p)
    return out


def _object_exists(roots: list[tuple[str, str]], fam: str, name: str) -> bool:
    """Есть ли <Каталог вида>/<Имя>.xml в одном из корней (имя — casefold, NFC)."""
    plural = OBJECT_TYPE_TO_DUMP_DIR.get(fam) or next(f[1] for f in _EXTRA_FAMILIES if f[0] == fam)
    for root, _ in roots:
        try:
            names = os.listdir(os.path.join(root, plural))
        except OSError:
            continue
        if any(nfc(n).casefold() == name + ".xml" for n in names):
            return True
    return False


def find_subscriptions(dump_dir: str, query: str) -> Found:
    """Подписки, чей источник совпал с query; неполнота — в Found.problems."""
    fam, name, want_kind = parse_query(query)
    root_real = os.path.realpath(dump_dir)
    found = Found()

    def rel_of(p: str) -> str:
        return nfc(os.path.relpath(p, dump_dir).replace(os.sep, "/"))

    # Корни: (каталог, имя расширения). "" — основная конфигурация.
    roots: list[tuple[str, str]] = [(dump_dir, "")]
    ext_parent = os.path.join(dump_dir, EXTENSION_DIR_NAME)
    if os.path.isdir(ext_parent) and _safe(ext_parent, root_real):
        for n in sorted(os.listdir(ext_parent)):
            p = os.path.join(ext_parent, n)
            if os.path.isdir(p) and _safe(p, root_real):
                roots.append((p, nfc(n)))
    nested = discover_extension_roots(dump_dir)
    for rel, ext in sorted(nested.items()):
        p = os.path.join(dump_dir, *rel.split("/"))
        if _safe(p, root_real):
            roots.append((p, ext))

    found.object_found = _object_exists(roots, fam, name)

    fams = _families()
    cache: dict[tuple[str, str], list[tuple[str, str]] | None] = {}

    def defined_type(root: str, ext_root: str, dt: str):
        """Состав DefinedType: корень расширения, затем основной; None — не найден."""
        for r in dict.fromkeys((ext_root, root)):
            path = os.path.join(r, TYPES_DIR, dt + ".xml")
            if (r, dt) in cache:
                if cache[(r, dt)] is not None:
                    return cache[(r, dt)]
                continue
            res = None
            if os.path.isfile(path) and _safe(path, root_real):
                tree = parse_file(path)  # ошибка разбора — наверх, к подписке
                props = next((e for e in tree.iter() if _local(e.tag) == "Properties"), None)
                typ = next((e for e in props if _local(e.tag) == "Type"), None) if props is not None else None
                res = _types_of(typ)
            cache[(r, dt)] = res
            if res is not None:
                return res
        return None

    def match(entries, base: str, ext_root: str, seen: frozenset, hits, issues) -> None:
        for tag, text in entries:
            head, _, tail = text.partition(".")
            if head == "DefinedType" and tail:
                if tail in seen:
                    continue
                try:
                    inner = defined_type(base, ext_root, tail)
                except Exception as exc:  # noqa: BLE001 — битый DefinedType не отменяет остальное
                    issues.append(f"DefinedType {tail}: не разобран ({exc.__class__.__name__})")
                    continue
                if inner is None:
                    issues.append(f"DefinedType {tail}: не найден")
                    continue
                sub: set = set()
                match(inner, base, ext_root, seen | {tail}, sub, issues)
                hits.update((k, f"{via}, через DefinedType {tail}") for k, via in sub)
                continue
            m = _TYPE_RE.match(head)
            if not m:
                if not head.endswith("Ref"):
                    issues.append(f"неизвестный тип источника {text}")
                continue
            if fams.get(m["fam"].lower()) != fam or (want_kind and m["kind"] != want_kind):
                continue
            label = _KIND_LABELS[m["kind"]]
            if tag == "TypeSet" and not tail:
                hits.add((label, "все объекты вида"))
            elif tail and nfc(tail).casefold() == name:
                hits.add((label, "напрямую"))

    for root, ext in roots:
        subs_dir = os.path.join(root, SUBS_DIR)
        for edt_dir in (os.path.join(root, "src", SUBS_DIR),):
            if os.path.isdir(edt_dir):
                found.has_dir = True
                found.edt += sum(f.endswith(".mdo") for _, _, fs in os.walk(edt_dir) for f in fs)
        if not os.path.isdir(subs_dir) or not _safe(subs_dir, root_real):
            continue
        found.has_dir = True
        # Главный корень — тоже base для поиска DefinedType.
        for path in _xml_files(subs_dir, root_real, rel_of, found.problems):
            rel = rel_of(path)
            try:
                tree = parse_file(path)
                props = next((e for e in tree.iter() if _local(e.tag) == "Properties"), None)
                kids = {_local(e.tag): e for e in props} if props is not None else {}
                event = (kids["Event"].text or "").strip() if "Event" in kids else ""
                handler = (kids["Handler"].text or "").strip() if "Handler" in kids else ""
                if "Source" not in kids or not event or not handler:
                    found.problems.append(f"{rel}: нет Source/Event/Handler")
                    continue
                entries = _types_of(kids["Source"])
                hits: set[tuple[str, str]] = set()
                issues: list[str] = []
                match(entries, dump_dir, root, frozenset(), hits, issues)
            except Exception as exc:  # noqa: BLE001 — один файл не отменяет остальные
                found.problems.append(f"{rel}: не разобран ({exc.__class__.__name__})")
                continue
            if hits:
                sub_name = nfc((kids["Name"].text or "").strip()) if "Name" in kids else ""
                found.items.append(Subscription(
                    sub_name or nfc(os.path.splitext(os.path.basename(path))[0]),
                    event, handler, ext, rel, hits))
            else:
                found.problems.extend(f"{rel}: {i}" for i in dict.fromkeys(issues))
    found.items.sort(key=lambda s: (s.name.casefold(), s.extension, s.path))
    return found


def format_subscriptions(found: Found, query: str, limit: int) -> str:
    n = len(found.items)
    lines = [f'## Подписки на события для "{query}": {n}', ""]
    if not found.has_dir and not found.edt:
        lines.append("Каталог EventSubscriptions в выгрузке не найден.")
    elif not n:
        lines.append("Подписок с таким источником не найдено.")
    for s in found.items[:limit]:
        ev = f"{s.event} ({_EVENT_RU[s.event]})" if s.event in _EVENT_RU else s.event
        how = "; ".join(f"{k} — {v}" for k, v in sorted(s.hits))
        ext = f"; расширение: {s.extension}" if s.extension else ""
        lines.append(f"- **{s.name}** — {ev}; обработчик: {s.handler}; источник: {how}{ext}; файл: {s.path}")
    if n > limit:
        lines.append(f"\n> Показано {limit} из {n}. Увеличьте limit.")
    notes = []
    if not found.object_found:
        notes.append(
            "Объект не найден в выгрузке, проверьте имя"
            + (": подписки «все объекты вида» показаны только по типу" if n else "")
        )
    if found.problems:
        shown = found.problems[:MAX_PROBLEMS_SHOWN]
        more = len(found.problems) - len(shown)
        notes.append(
            f"Результат может быть неполным: {len(found.problems)} проблем при разборе: "
            + "; ".join(shown) + (f"; и ещё {more}" if more > 0 else "")
        )
    if found.edt:
        notes.append(f"подписки в формате EDT (.mdo) не поддерживаются, пропущено: {found.edt}")
    if notes:
        lines.append("\n> " + ". ".join(notes) + ".")
    lines.append(
        "\n> Анализируется только выгрузка конфигурации: перехватчики расширений и "
        "обработчики в модулях (например, ОбработкаПроведения) не включены."
    )
    return "\n".join(lines) + "\n"
