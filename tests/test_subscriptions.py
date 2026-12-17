"""mode=subscriptions: подписки на события по источнику (issue #189), свои XML-фикстуры."""

import asyncio
import unicodedata
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_baf.dumpindex.subscriptions import find_subscriptions, format_subscriptions, parse_query
from mcp_baf.tools import search_code

NS = ('xmlns="http://v8.1c.ru/8.3/MDClasses" xmlns:cfg="http://v8.1c.ru/8.1/data/enterprise/current-config" '
      'xmlns:v8="http://v8.1c.ru/8.1/data/core"')


def sub(root: Path, name: str, sources: list[str], event="BeforeWrite", handler="CommonModule.М.Обр",
        sub_dir="EventSubscriptions", fname=None) -> Path:
    body = "".join(f"<v8:{s}</v8:{s.split('>')[0]}>" for s in sources)
    d = root / sub_dir
    d.mkdir(parents=True, exist_ok=True)
    p = d / (fname or f"{name}.xml")
    p.write_text(
        f'<?xml version="1.0" encoding="UTF-8"?><MetaDataObject {NS}><EventSubscription><Properties>'
        f"<Name>{name}</Name><Source>{body}</Source><Event>{event}</Event><Handler>{handler}</Handler>"
        "</Properties></EventSubscription></MetaDataObject>", encoding="utf-8")
    return p


def deftype(root: Path, name: str, members: list[str]) -> None:
    d = root / "DefinedTypes"
    d.mkdir(parents=True, exist_ok=True)
    inner = "".join(f"<v8:{m}</v8:{m.split('>')[0]}>" for m in members)
    (d / f"{name}.xml").write_text(
        f'<?xml version="1.0" encoding="UTF-8"?><MetaDataObject {NS}><DefinedType><Properties>'
        f"<Name>{name}</Name><Type>{inner}</Type></Properties></DefinedType></MetaDataObject>",
        encoding="utf-8")


def names(found):
    return [s.name for s in found.items]


def test_base_ru_en_plural_case_and_kinds(tmp_path):
    sub(tmp_path, "ПоОбъекту", ["Type>cfg:DocumentObject.Реализация"])
    sub(tmp_path, "ПоМенеджеру", ["Type>cfg:DocumentManager.Реализация"], event="Posting")
    sub(tmp_path, "Чужая", ["Type>cfg:DocumentObject.Другой"])
    for q in ("Документ.Реализация", "documents.реализация", "Document.РЕАЛИЗАЦИЯ", "Документы.Реализация"):
        assert names(find_subscriptions(str(tmp_path), q)) == ["ПоМенеджеру", "ПоОбъекту"]
    only = find_subscriptions(str(tmp_path), "DocumentManager.Реализация")
    assert names(only) == ["ПоМенеджеру"]
    assert only.items[0].hits == {("менеджер", "напрямую")}
    assert only.items[0].path == "EventSubscriptions/ПоМенеджеру.xml"


def test_record_set_constant_journal_and_sequence(tmp_path):
    sub(tmp_path, "РС", ["Type>cfg:InformationRegisterRecordSet.Курсы"])
    sub(tmp_path, "Конст", ["Type>cfg:ConstantValueManager.Флаг"])
    sub(tmp_path, "Журн", ["Type>cfg:DocumentJournalManager.Журнал1"])
    sub(tmp_path, "Посл", ["TypeSet>cfg:SequenceRecordSet"])
    p = str(tmp_path)
    assert names(find_subscriptions(p, "РегистрСведений.Курсы")) == ["РС"]
    assert find_subscriptions(p, "InformationRegisterRecordSet.Курсы").items[0].hits == {("набор записей", "напрямую")}
    assert find_subscriptions(p, "Константы.Флаг").items[0].hits == {("менеджер значения", "напрямую")}
    assert names(find_subscriptions(p, "ЖурналДокументов.Журнал1")) == ["Журн"]
    assert names(find_subscriptions(p, "DocumentJournals.Журнал1")) == ["Журн"]
    assert names(find_subscriptions(p, "Последовательность.Любая")) == ["Посл"]  # TypeSet вида


def test_several_sources_typeset_and_defined_type(tmp_path):
    sub(tmp_path, "Много", ["Type>cfg:CatalogObject.А", "Type>cfg:DocumentObject.Б"])
    sub(tmp_path, "ВсеДоки", ["TypeSet>cfg:DocumentObject"])
    sub(tmp_path, "ЧерезТип", ["TypeSet>cfg:DefinedType.Группа"])
    sub(tmp_path, "Цикл", ["TypeSet>cfg:DefinedType.Петля"])
    deftype(tmp_path, "Группа", ["Type>cfg:DocumentObject.Б", "Type>cfg:DocumentRef.Б"])
    deftype(tmp_path, "Петля", ["TypeSet>cfg:DefinedType.Петля"])
    found = find_subscriptions(str(tmp_path), "Документ.Б")
    assert names(found) == ["ВсеДоки", "Много", "ЧерезТип"]
    by = {s.name: s.hits for s in found.items}
    assert by["ВсеДоки"] == {("объект", "все объекты вида")}
    assert by["ЧерезТип"] == {("объект", "напрямую, через DefinedType Группа")}
    assert names(find_subscriptions(str(tmp_path), "Справочник.А")) == ["Много"]
    assert found.problems == []  # рекурсивный DefinedType не зацикливает


def test_extension_layouts_and_defined_type_precedence(tmp_path):
    sub(tmp_path, "Осн", ["Type>cfg:DocumentObject.Х"])
    ext = tmp_path / "Расширения" / "Допы"
    sub(ext, "ВРасш", ["TypeSet>cfg:DefinedType.Т"])
    deftype(ext, "Т", ["Type>cfg:DocumentObject.Х"])
    nested = tmp_path / "Обёртка" / "extension"
    (nested).mkdir(parents=True)
    (nested / "Configuration.xml").write_text(
        f'<MetaDataObject {NS}><Configuration><Properties><Name>Вложенное</Name>'
        "<ConfigurationExtensionPurpose>Patch</ConfigurationExtensionPurpose></Properties>"
        "</Configuration></MetaDataObject>", encoding="utf-8")
    sub(nested, "Вложенная", ["Type>cfg:DocumentObject.Х"])
    found = find_subscriptions(str(tmp_path), "Document.Х")
    exts = {s.name: (s.extension, s.path) for s in found.items}
    assert exts == {
        "Осн": ("", "EventSubscriptions/Осн.xml"),
        "ВРасш": ("Допы", "Расширения/Допы/EventSubscriptions/ВРасш.xml"),
        "Вложенная": ("Вложенное", "Обёртка/extension/EventSubscriptions/Вложенная.xml"),
    }
    text = format_subscriptions(found, "Document.Х", 50)
    assert "расширение: Допы" in text and str(tmp_path) not in text


def test_partial_result_broken_dtd_adopted_and_edt(tmp_path):
    sub(tmp_path, "Ок", ["Type>cfg:DocumentObject.Х"])
    (tmp_path / "EventSubscriptions" / "Битый.xml").write_text("<a>", encoding="utf-8")
    (tmp_path / "EventSubscriptions" / "Опасный.xml").write_text(
        '<!DOCTYPE a [<!ENTITY x "y">]><a/>', encoding="utf-8")
    (tmp_path / "EventSubscriptions" / "Принятая.xml").write_text(
        f'<MetaDataObject {NS}><EventSubscription><Properties><Name>Принятая</Name>'
        "<ObjectBelonging>Adopted</ObjectBelonging></Properties></EventSubscription></MetaDataObject>",
        encoding="utf-8")
    sub(tmp_path, "Нет", ["TypeSet>cfg:DefinedType.Нету"])
    edt = tmp_path / "Расширения" / "Э" / "src" / "EventSubscriptions" / "А"
    edt.mkdir(parents=True)
    (edt / "А.mdo").write_text("<x/>", encoding="utf-8")
    found = find_subscriptions(str(tmp_path), "Документ.Х")
    assert names(found) == ["Ок"]
    assert found.edt == 1
    joined = "; ".join(found.problems)
    for needle in ("Битый.xml", "Опасный.xml", "Принятая.xml: нет Source", "DefinedType Нету: не найден"):
        assert needle in joined
    text = format_subscriptions(found, "Документ.Х", 50)
    assert "неполным" in text and ".mdo" in text and "только выгрузка конфигурации" in text


def test_no_matches_no_dir_and_limit(tmp_path):
    assert "Каталог EventSubscriptions" in format_subscriptions(
        find_subscriptions(str(tmp_path), "Документ.Х"), "Документ.Х", 5)
    for i in range(5):
        sub(tmp_path, f"П{i}", ["Type>cfg:DocumentObject.Х"])
    assert "не найдено" in format_subscriptions(find_subscriptions(str(tmp_path), "Документ.Y"), "Документ.Y", 5)
    text = format_subscriptions(find_subscriptions(str(tmp_path), "Документ.Х"), "Документ.Х", 2)
    assert text.count("- **") == 2 and "Показано 2 из 5" in text


def test_nfd_file_name_gives_nfc_path(tmp_path):
    nfd = unicodedata.normalize("NFD", "Йод")
    sub(tmp_path, "Йод", ["Type>cfg:DocumentObject.Х"], fname=nfd + ".xml")
    item = find_subscriptions(str(tmp_path), "Документ.Х").items[0]
    assert item.path == unicodedata.normalize("NFC", f"EventSubscriptions/{nfd}.xml")


@pytest.mark.parametrize("q", ["", "Документ", "Документ.", "Неизвестно.Х", "Документ.Х Y", "FooObject.Х"])
def test_invalid_query(q):
    with pytest.raises(ValueError, match="Тип.Имя"):
        parse_query(q)


def _tool(index):
    tools = {}

    class FakeMCP:
        def tool(self, **kw):
            return lambda f: tools.setdefault(kw["name"], f)

    class Audit:
        def write(self, *a, **k):
            pass

    search_code.register(FakeMCP(), index, Audit())
    return tools["search_code"]


def test_registered_tool(tmp_path):
    class Idx:
        dump_dir = str(tmp_path)

        def has_vectors(self):
            return False

    sub(tmp_path, "Ок", ["Type>cfg:DocumentObject.Х"], event="Posting")
    fn = _tool(Idx())
    out = asyncio.run(fn(query="Документ.Х", mode="subscriptions"))
    assert "Posting (ОбработкаПроведения)" in out and "Ок" in out
    with pytest.raises(ToolError, match="category"):
        asyncio.run(fn(query="Документ.Х", mode="subscriptions", category="Документ"))
    with pytest.raises(ToolError, match="Тип.Имя"):
        asyncio.run(fn(query="мусор", mode="subscriptions"))


def test_missing_object_is_reported(tmp_path):
    sub(tmp_path, "Все", ["TypeSet>cfg:DocumentObject"])
    (tmp_path / "Documents").mkdir()
    (tmp_path / "Documents" / (unicodedata.normalize("NFD", "Мой") + ".xml")).write_text("<x/>", encoding="utf-8")
    ok = find_subscriptions(str(tmp_path), "Документ.мой")
    assert ok.object_found and "не найден в выгрузке" not in format_subscriptions(ok, "q", 5)
    typo = find_subscriptions(str(tmp_path), "Документ.Опечатка")
    assert names(typo) == ["Все"]  # подписка на все объекты вида остаётся, но с предупреждением
    assert "Объект не найден в выгрузке" in format_subscriptions(typo, "q", 5)
