"""Свойства объектов из dump (metaparser) и их вывод в инструментах."""

import asyncio

import httpx
import pytest

from mcp_baf_audit import AuditLog
from mcp_baf.client import OneCClient
from mcp_baf.config import Config
from mcp_baf.dumpindex import metaparser
from mcp_baf.tools import metadata, object_structure


def syn(text):
    return (
        "<Synonym><v8:item><v8:lang>ru</v8:lang>"
        f"<v8:content>{text}</v8:content></v8:item></Synonym>"
    )


def props(name, extra="", synonym=""):
    return f"<Properties><Name>{name}</Name>{syn(synonym or name)}{extra}</Properties>"


def items(tag, *refs):
    return f"<{tag}>" + "".join(f"<xr:Item>{r}</xr:Item>" for r in refs) + f"</{tag}>"


def write(dump, directory, name, extra="", children="", synonym=""):
    tag = directory[:-1]
    path = dump / directory / f"{name}.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses" '
        'xmlns:v8="http://v8.1c.ru/8.1/data/core" '
        'xmlns:xr="http://v8.1c.ru/8.3/xcf/readable">'
        f'<{tag}>{props(name, extra, synonym)}'
        f'<ChildObjects>{children}</ChildObjects></{tag}></MetaDataObject>',
        encoding="utf-8-sig",
    )


def run(tmp_path, module, tool, response=None, dump=True, **kwargs):
    """Возвращает (текст, пути HTTP-запросов)."""
    requests = []

    def handler(request):
        requests.append(request.url.path)
        return response or httpx.Response(500)

    audit = AuditLog(str(tmp_path / "audit"))
    client = OneCClient(
        Config(base_url="http://test"), httpx.MockTransport(handler), audit=audit
    )
    tools = {}

    class FakeMCP:
        def tool(self, **_kwargs):
            return lambda f: tools.setdefault(f.__name__, f)

    module.register(FakeMCP(), client, audit, str(tmp_path / "dump") if dump else "")

    async def scenario():
        try:
            return await tools[tool](**kwargs)
        finally:
            await client.aclose()

    return asyncio.run(scenario()), requests


def structure(tmp_path, kind, name, **kwargs):
    return run(
        tmp_path, object_structure, "get_object_structure",
        object_type=kind, object_name=name, **kwargs,
    )


# ── #213 ────────────────────────────────────────────────────


def test_scheduled_job_with_schedule(tmp_path):
    dump = tmp_path / "dump"
    write(dump, "ScheduledJobs", "НочнойОбмен", synonym="Ночной обмен", extra=(
        "<MethodName>CommonModule.Обмен.Выполнить</MethodName><Use>false</Use>"
        "<Predefined>true</Predefined><Key>k1</Key><Description/>"
        "<RestartCountOnFailure>3</RestartCountOnFailure>"
        "<RestartIntervalOnFailure>10</RestartIntervalOnFailure>"
    ))
    ext = dump / "ScheduledJobs" / "НочнойОбмен" / "Ext"
    ext.mkdir(parents=True)
    (ext / "Schedule.xml").write_text(
        '<JobSchedule xmlns="http://v8.1c.ru/8.3/xcf/extrnprops" '
        'xmlns:ent="http://v8.1c.ru/8.1/data/enterprise">'
        '<Schedule BeginDate="0001-01-01" BeginTime="01:00:00" EndTime="00:00:00" '
        'RepeatPeriodInDay="600" WeeksPeriod="1" DaysRepeatPeriod="1" DayInMonth="0">'
        "<ent:WeekDays>1 2 3 4 5</ent:WeekDays>"
        "<ent:Months>1 2 3 4 5 6 7 8 9 10 11 12</ent:Months>"
        '<ent:DetailedDailySchedules BeginTime="14:00:00"><ent:WeekDays/>'
        "</ent:DetailedDailySchedules></Schedule></JobSchedule>",
        encoding="utf-8-sig",
    )
    text, requests = structure(tmp_path, "РегламентноеЗадание", "НочнойОбмен")
    assert requests == []
    for expected in (
        "# НочнойОбмен (Ночной обмен)", "Метод: ОбщийМодуль.Обмен.Выполнить",
        "Использование: Нет", "Предопределенное: Да", "каждый день", "каждые 600 с",
        "начало 01:00:00", "дни недели: Пн, Вт, Ср, Чт, Пт", "интервал 1: начало 14:00:00",
        "файл от 20", "изменить администратор",
    ):
        assert expected in text
    assert "окончание" not in text and "месяцы" not in text and "0001-01-01" not in text


def test_scheduled_job_without_schedule_file(tmp_path):
    write(tmp_path / "dump", "ScheduledJobs", "Пустое")
    text, _ = structure(tmp_path, "ScheduledJobs", "Пустое")
    assert "нет Ext/Schedule.xml" in text


@pytest.mark.parametrize("kind", [
    "ScheduledJob", "РегламентнеЗавдання", "ОбщиеРеквизиты", "Последовательность",
    "ФункціональнаОпція", "FunctionalOptionsParameters", "ЖурналДокументов",
])
def test_dump_only_types_need_dump(tmp_path, kind):
    with pytest.raises(Exception, match="только при запуске с --dump"):
        structure(tmp_path, kind, "Имя", dump=False)


def test_dump_only_missing_object_and_unsafe_name(tmp_path):
    write(tmp_path / "dump", "ScheduledJobs", "Есть")
    with pytest.raises(Exception, match="не найден в dump"):
        structure(tmp_path, "ScheduledJob", "Нет")
    with pytest.raises(Exception, match="object_name"):
        structure(tmp_path, "ScheduledJob", "../Есть")


def test_symlink_outside_dump_is_not_read(tmp_path):
    write(tmp_path / "outside", "Sequences", "Чужая")
    (tmp_path / "dump" / "Sequences").mkdir(parents=True)
    (tmp_path / "dump" / "Sequences" / "Чужая.xml").symlink_to(
        tmp_path / "outside" / "Sequences" / "Чужая.xml"
    )
    with pytest.raises(Exception, match="не найден"):
        structure(tmp_path, "Sequence", "Чужая")


def test_object_from_extension(tmp_path):
    write(tmp_path / "dump" / "Расширения" / "Доп", "FunctionalOptions", "Своя",
          extra="<Location>Constant.Своя</Location>")
    text, _ = structure(tmp_path, "FunctionalOption", "Своя")
    assert "расширение Доп" in text and "Константа.Своя" in text


# ── #219 ────────────────────────────────────────────────────


def register_response():
    return httpx.Response(200, json={
        "name": "Учетный", "synonym": "Учетный",
        "dimensions": [{"name": "Валюта", "synonym": "Валюта", "type": "x"}],
        "resources": [{"name": "Сумма", "synonym": "Сумма", "type": "Число"}],
    })


def test_accounting_flags_are_added_to_http_answer(tmp_path):
    def child(tag, name, balance, flag, extra=""):
        return f"<{tag}>" + props(
            name, f"<Balance>{balance}</Balance><AccountingFlag>{flag}</AccountingFlag>{extra}"
        ) + f"</{tag}>"

    write(tmp_path / "dump", "AccountingRegisters", "Учетный", children=(
        child("Dimension", "Валюта", "false", "ChartOfAccounts.П.AccountingFlag.Валютный")
        + child("Resource", "Сумма", "true", "",
                "<ExtDimensionAccountingFlag>ChartOfAccounts.П."
                "ExtDimensionAccountingFlag.Суммовой</ExtDimensionAccountingFlag>")
    ))
    text, requests = structure(
        tmp_path, "AccountingRegister", "Учетный", response=register_response()
    )
    assert requests == ["/object/AccountingRegister/Учетный"]
    assert "x, небалансовый, признак учета: Валютный" in text
    assert "Число, балансовый, признак учета субконто: Суммовой" in text


@pytest.mark.parametrize("dump", [True, False])
def test_accounting_dump_failure_keeps_http_answer(tmp_path, dump):
    text, _ = structure(
        tmp_path, "AccountingRegister", "Учетный", response=register_response(), dump=dump
    )
    assert "**Сумма**" in text and "балансовый" not in text
    assert ("Флаги учёта из dump недоступны" in text) is dump


def test_document_journal(tmp_path):
    column = "<Column>" + props(
        "Склад", items("References", "Document.Приход.Attribute.Склад")
    ) + "</Column>"
    write(tmp_path / "dump", "DocumentJournals", "Складские",
          extra=items("RegisteredDocuments", "Document.Приход"), children=column)
    text, _ = structure(tmp_path, "ЖурналДокументів", "Складские")
    assert "**Склад** (Склад) — Документ.Приход.Реквизит.Склад" in text
    assert "## Регистрируемые документы (1)\n- Документ.Приход" in text


# ── #220 ────────────────────────────────────────────────────


def test_common_attribute(tmp_path):
    content = "".join(
        f"<xr:Item><xr:Metadata>Catalog.{n}</xr:Metadata><xr:Use>{u}</xr:Use></xr:Item>"
        for n, u in (("Ящики", "Use"), ("Полки", "Auto"))
    )
    write(tmp_path / "dump", "CommonAttributes", "Метка", extra=(
        "<Type><v8:Type>xs:string</v8:Type><v8:Type>cfg:CatalogRef.Цвета</v8:Type>"
        "<v8:StringQualifiers><v8:Length>20</v8:Length></v8:StringQualifiers></Type>"
        f"<Content>{content}</Content><AutoUse>DontUse</AutoUse>"
        "<DataSeparation>Separate</DataSeparation>"
        "<DataSeparationValue>SessionParameter.Область</DataSeparationValue>"
    ))
    text, _ = structure(tmp_path, "CommonAttribute", "Метка")
    assert "Тип: Строка, Справочник.Цвета (длина 20)" in text
    assert "DataSeparationValue: ПараметрСеанса.Область" in text
    assert "### Использование: Use\n- Справочник.Ящики" in text
    assert "### Использование: Auto (по автоиспользованию: DontUse)\n- Справочник.Полки" in text


# ── #221 ────────────────────────────────────────────────────


def test_sequence(tmp_path):
    dimension = "<Dimension>" + props("Склад", (
        "<Type><v8:Type>cfg:CatalogRef.Склады</v8:Type></Type>"
        + items("DocumentMap", "Document.Приход.Attribute.Склад")
        + items("RegisterRecordsMap", "AccumulationRegister.Остатки.Dimension.Склад")
    )) + "</Dimension>"
    write(tmp_path / "dump", "Sequences", "Партии", extra=(
        items("Documents", "Document.Приход")
        + items("RegisterRecords", "AccumulationRegister.Остатки")
    ), children=dimension)
    text, _ = structure(tmp_path, "Sequences", "Партии")
    for expected in (
        "- Документ.Приход", "- РегистрНакопления.Остатки", "Справочник.Склады",
        "документы: Документ.Приход.Реквизит.Склад",
        "движения: РегистрНакопления.Остатки.Измерение.Склад",
    ):
        assert expected in text


def test_functional_option_and_parameter(tmp_path):
    dump = tmp_path / "dump"
    write(dump, "FunctionalOptions", "УчетПоСкладам", extra=(
        "<Location>InformationRegister.Настройки.Resource.Склады</Location>"
        "<Content><xr:Object>Subsystem.Склад</xr:Object></Content>"
    ))
    write(dump, "FunctionalOptions", "Другая", extra="<Location>Constant.Другая</Location>")
    write(dump, "FunctionalOptionsParameters", "Организация",
          extra=items("Use", "InformationRegister.Настройки.Dimension.Организация"))
    text, _ = structure(tmp_path, "FunctionalOption", "УчетПоСкладам")
    assert "РегистрСведений.Настройки.Ресурс.Склады" in text and "- Подсистема.Склад" in text
    text, _ = structure(tmp_path, "FunctionalOptionsParameter", "Организация")
    assert "РегистрСведений.Настройки.Измерение.Организация" in text
    assert "- УчетПоСкладам — РегистрСведений.Настройки.Ресурс.Склады" in text
    assert "Другая" not in text


# ── #214 ────────────────────────────────────────────────────


def bad_filter(tmp_path, dump):
    with pytest.raises(Exception) as error:
        run(
            tmp_path, metadata, "get_metadata_tree", dump=dump, filter="Учёт",
            response=httpx.Response(400, json={"error": "unknown filter"}),
        )
    return str(error.value)


def test_filter_suggests_objects_by_synonym(tmp_path):
    dump = tmp_path / "dump"
    write(dump, "Catalogs", "Длинный", synonym="Учет чего-то очень длинного")
    write(dump, "Documents", "Короткий", synonym="Учет тары")
    write(dump, "Catalogs", "Точный", synonym="УЧЕТ")
    write(dump, "Reports", "Третий", synonym="Отчет по учету очень-очень подробный")
    write(dump, "Catalogs", "УчетПрисоединенныеФайлы", synonym="Учет")
    plain = bad_filter(tmp_path, dump=False)
    assert "имели в виду" not in plain
    assert bad_filter(tmp_path, dump=True) == plain + (
        "\nВозможно, вы имели в виду: Справочник.Точный (УЧЕТ); "
        "Документ.Короткий (Учет тары); Справочник.Длинный (Учет чего-то очень длинного)"
    )


def test_suggest_nothing_and_broken_file(tmp_path):
    (tmp_path / "Catalogs").mkdir()
    (tmp_path / "Catalogs" / "Битый.xml").write_text("<a><b></a>", encoding="utf-8")
    assert metaparser.suggest_objects(str(tmp_path), "товар") == []
