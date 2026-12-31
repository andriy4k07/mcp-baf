"""get_form_structure: отказ dump-обогащения виден в ответе, а не только в логе."""

import asyncio
from urllib.parse import parse_qs, unquote

import httpx
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from mcp_baf_audit import AuditLog
from mcp_baf.client import OneCClient
from mcp_baf.config import Config
from mcp_baf.tools import form


def test_unknown_form_name_is_reported_not_silently_replaced(tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(404, json={"error": "Form not found"})

    audit = AuditLog(str(tmp_path / "audit"))
    client = OneCClient(Config(base_url="http://test"), httpx.MockTransport(handler), audit=audit)
    mcp = MCPServer("test")
    form.register(mcp, client, audit)

    async def scenario():
        try:
            await mcp.call_tool("get_form_structure", {
                "object_type": "Document", "object_name": "Тест",
                "form_name": "НетТакойФормы",
            })
        finally:
            await client.aclose()

    # Без dump-выгрузки неизвестная форма — явная ошибка, а не основная форма.
    with pytest.raises(ToolError, match="форма «НетТакойФормы» не найдена у объекта"):
        asyncio.run(scenario())
    query = parse_qs(unquote(requests[0].url.query.decode("ascii")))
    assert query["form"] == ["НетТакойФормы"]


def test_dump_rejection_reported_in_output(tmp_path):
    dump = tmp_path / "dump"
    xml = dump / "Catalogs" / "Тест" / "Forms" / "ФормаЭлемента" / "Ext" / "Form.xml"
    xml.parent.mkdir(parents=True)
    xml.write_text('<!DOCTYPE Form [<!ENTITY a "x">]><Form/>', encoding="utf-8")

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"name": "ФормаЭлемента", "title": "Тест"})
    )
    audit = AuditLog(str(tmp_path / "audit"))
    client = OneCClient(Config(base_url="http://test"), transport, audit=audit)
    mcp = MCPServer("test")
    form.register(mcp, client, audit, dump_dir=str(dump))

    async def scenario():
        result = await mcp.call_tool("get_form_structure", {
            "object_type": "Catalog", "object_name": "Тест",
        })
        await client.aclose()
        return result

    text = asyncio.run(scenario()).content[0].text
    assert "ФормаЭлемента" in text
    assert "Структура из dump недоступна" in text and "DTD" in text


FORM_XML = """<Form xmlns="http://v8.1c.ru/8.3/xcf/logform" xmlns:v8="http://v8.1c.ru/8.1/data/core">
  <Title><v8:item><v8:lang>ru</v8:lang><v8:content>{title}</v8:content></v8:item></Title>
  <ChildItems><InputField name="{field}" id="1"><DataPath>Объект.{field}</DataPath></InputField></ChildItems>
</Form>"""


@pytest.mark.parametrize("form_name, http_name, header, field, other", [
    # Явно заданная форма: шапка и элементы из неё, а не из основной формы HTTP.
    ("ФормаСписку", "ФормаДокумента", "ФормаСписку", "ПолеСписка", "ПолеДокумента"),
    # Без form_name берётся первая по алфавиту форма dump — шапка должна совпасть с ней.
    ("", "ФормаСписку", "ФормаДокумента", "ПолеДокумента", "ПолеСписка"),
])
def test_header_and_elements_describe_the_same_form(tmp_path, form_name, http_name, header, field, other):
    dump = tmp_path / "dump"
    for name, title, field_name in (
        ("ФормаДокумента", "Документ", "ПолеДокумента"),
        ("ФормаСписку", "Список", "ПолеСписка"),
    ):
        xml = dump / "Documents" / "Тест" / "Forms" / name / "Ext" / "Form.xml"
        xml.parent.mkdir(parents=True)
        xml.write_text(FORM_XML.format(title=title, field=field_name), encoding="utf-8")

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"name": http_name, "title": "HTTP синоним"})
    )
    audit = AuditLog(str(tmp_path / "audit"))
    client = OneCClient(Config(base_url="http://test"), transport, audit=audit)
    mcp = MCPServer("test")
    form.register(mcp, client, audit, dump_dir=str(dump))

    async def scenario():
        args = {"object_type": "Document", "object_name": "Тест"}
        if form_name:
            args["form_name"] = form_name
        result = await mcp.call_tool("get_form_structure", args)
        await client.aclose()
        return result

    text = asyncio.run(scenario()).content[0].text
    assert f"# Форма: {header}\n" in text
    assert "**Заголовок:** " + ("Список" if header == "ФормаСписку" else "Документ") in text
    assert field in text and other not in text


def test_common_form_read_from_dump_without_http(tmp_path):
    dump = tmp_path / "dump"
    xml = dump / "CommonForms" / "Вопрос" / "Ext" / "Form.xml"
    xml.parent.mkdir(parents=True)
    xml.write_text("<Form><ChildItems/></Form>", encoding="utf-8")
    requests = []
    transport = httpx.MockTransport(lambda r: requests.append(r) or httpx.Response(500))
    audit = AuditLog(str(tmp_path / "audit"))
    client = OneCClient(Config(base_url="http://test"), transport, audit=audit)
    mcp = MCPServer("test")
    form.register(mcp, client, audit, dump_dir=str(dump))

    async def scenario():
        try:
            return await mcp.call_tool("get_form_structure", {"object_type": "CommonForm", "object_name": "Вопрос"})
        finally:
            await client.aclose()

    assert asyncio.run(scenario())
    assert requests == []  # общие формы в 1С не запрашиваются


def test_common_form_requires_dump(tmp_path):
    audit = AuditLog(str(tmp_path / "audit"))
    client = OneCClient(Config(base_url="http://test"), httpx.MockTransport(lambda r: httpx.Response(500)), audit=audit)
    mcp = MCPServer("test")
    form.register(mcp, client, audit)

    async def scenario():
        try:
            await mcp.call_tool("get_form_structure", {"object_type": "CommonForm", "object_name": "Вопрос"})
        finally:
            await client.aclose()

    with pytest.raises(ToolError, match="--dump"):
        asyncio.run(scenario())


def test_markdown_shows_all_actions_and_table_columns():
    from mcp_baf.dumpindex import formparser

    xml = (
        '<Form xmlns="http://v8.1c.ru/8.3/xcf/logform">'
        '<ChildItems><Table name="Список" id="1"><DataPath>Список</DataPath>'
        '<ChildItems><LabelField name="Номер" id="2"><DataPath>Список.Номер</DataPath>'
        '</LabelField></ChildItems></Table></ChildItems>'
        '<Commands><Command name="Провести" id="3">'
        '<Action callType="Before">ПровестиДо</Action>'
        '<Action callType="After">ПровестиПосле</Action>'
        '</Command></Commands></Form>'
    )
    text = form.format_form_structure(form.convert_dump_form("Тест", formparser.parse_form_xml_data(xml)))
    assert "| Номер | ПолеНадписи |  | Список.Номер | Список |" in text
    assert "- **Провести** → ПровестиДо (Before); ПровестиПосле (After)" in text


def test_single_action_markdown_unchanged_without_tables():
    from mcp_baf.dumpindex import formparser

    xml = (
        '<Form xmlns="http://v8.1c.ru/8.3/xcf/logform">'
        '<Commands><Command name="Обновить" id="1"><Action callType="Before">Обновить</Action>'
        '</Command></Commands></Form>'
    )
    text = form.format_form_structure(form.convert_dump_form("Тест", formparser.parse_form_xml_data(xml)))
    # Один Action: вывод прежний, callType не показываем.
    assert "- **Обновить** → Обновить\n" in text
    assert "Таблица" not in text


def _form_error(tmp_path, status, body, args, dump_dir=None):
    """Вызывает get_form_structure с ответом 1С и возвращает текст ошибки."""
    transport = httpx.MockTransport(lambda r: httpx.Response(status, json=body))
    audit = AuditLog(str(tmp_path / "audit"))
    client = OneCClient(Config(base_url="http://test"), transport, audit=audit)
    mcp = MCPServer("test")
    form.register(mcp, client, audit, dump_dir=dump_dir or "")

    async def scenario():
        try:
            await mcp.call_tool("get_form_structure", args)
        finally:
            await client.aclose()

    with pytest.raises(ToolError) as info:
        asyncio.run(scenario())
    return str(info.value)


_DOC = {"object_type": "Document", "object_name": "Тест"}


def test_404_object_not_found_explained_in_russian(tmp_path):
    msg = _form_error(tmp_path, 404, {"error": "Object not found"}, _DOC)
    assert "объект не найден в 1С: проверьте object_type и object_name" in msg
    assert "Object not found" in msg  # исходный ответ 1С виден
    assert "Form not found" not in msg and "--dump" not in msg


def test_404_form_not_found_with_form_name(tmp_path):
    msg = _form_error(tmp_path, 404, {"error": "Form not found"}, {**_DOC, "form_name": "Ф"}, )
    assert "форма «Ф» не найдена у объекта: проверьте form_name" in msg
    assert "--dump" in msg  # без dump подсказываем, что форму можно взять из выгрузки


def test_404_form_not_found_without_form_name_means_no_main_form(tmp_path):
    msg = _form_error(tmp_path, 404, {"error": "Form not found"}, _DOC)
    assert "у объекта нет основной формы: укажите form_name одной из его форм" in msg
    assert "--dump" in msg


def test_403_keeps_original_text(tmp_path):
    msg = _form_error(tmp_path, 403, {"error": "Access denied"}, _DOC)
    assert "не удалось получить структуру формы из 1С: 1C returned status 403: " in msg
    assert "нет прав у HTTP-пользователя" in msg
    assert "объект не найден" not in msg and "не найдена" not in msg


def test_http_and_dump_both_failed_both_reasons_visible(tmp_path):
    empty_dump = tmp_path / "dump"  # без форм объекта: dump тоже не даёт структуру
    empty_dump.mkdir()
    msg = _form_error(
        tmp_path, 404, {"error": "Object not found"}, _DOC, dump_dir=str(empty_dump),
    )
    assert "объект не найден в 1С" in msg
    assert "из dump — в dump нет форм для Document.Тест" in msg
