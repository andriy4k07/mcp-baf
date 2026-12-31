"""execute_query: пагинация, проверка «только SELECT» и маскирование ПДн."""

import asyncio
import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_baf_audit import AuditLog
from mcp_baf.client import OneCClient
from mcp_baf.config import Config
from mcp_baf.tools import query
from mcp_baf.tools.common import MAX_CELL_CHARS, MAX_TOOL_OUTPUT_CHARS, format_cell


def setup(tmp_path, result=None, mask_pii=False):
    requests = []
    payload = result or {"columns": ["A"], "rows": [[1]], "total": 1}

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=payload)

    audit = AuditLog(str(tmp_path))
    client = OneCClient(
        Config(base_url="http://test"), httpx.MockTransport(handler), audit=audit
    )
    tools = {}

    class FakeMCP:
        def tool(self, **kwargs):
            return lambda f: tools.setdefault(f.__name__, f)

    query.register(FakeMCP(), client, audit, mask_pii)
    return tools, client, requests


def call(tools, client, **kwargs):
    async def scenario():
        try:
            return await tools["execute_query"](**kwargs)
        finally:
            await client.aclose()

    return asyncio.run(scenario())


@pytest.mark.parametrize("text,expected", [
    ("ВЫБРАТЬ * ИЗ Справочник.Валюты", "ВЫБРАТЬ"),
    ("  select 1", "SELECT"),
    ("// комментарий\nВЫБРАТЬ 1", "ВЫБРАТЬ"),
    ("/* блок */\n\tSELECT 1", "SELECT"),
    ("ВЫБРАТЬСЯ ИЗ X", "ВЫБРАТЬСЯ"),
    ("SELECTED 1", "SELECTED"),
    ("SELECT1 1", "SELECT1"),
    ("УДАЛИТЬ ИЗ X", "УДАЛИТЬ"),
    ("", ""),
    ("-- 1", ""),
    ("// только комментарий", ""),
])
def test_query_keyword_normalizes_comments(text, expected):
    assert query.query_keyword(text) == expected


def test_comment_prefixed_select_reaches_extension(tmp_path):
    tools, client, requests = setup(tmp_path)
    text = call(tools, client, query="// только чтение\nВЫБРАТЬ 1")
    assert requests and requests[0]["query"].startswith("//")
    assert "Результат запроса" in text


@pytest.mark.parametrize("text", [
    "УДАЛИТЬ ИЗ Справочник.Валюты",
    "ВЫБРАТЬСЯ ИЗ X",
    "SELECTED 1",
    "/* c */ UPDATE X",
])
def test_non_select_rejected_without_http(tmp_path, text):
    tools, client, requests = setup(tmp_path)
    with pytest.raises(ToolError, match="SELECT"):
        call(tools, client, query=text)
    assert requests == []


def test_offset_passed_to_extension(tmp_path):
    tools, client, requests = setup(tmp_path)
    text = call(tools, client, query="ВЫБРАТЬ 1", limit=10, offset=40)
    assert requests[0]["offset"] == 40
    assert requests[0]["limit"] == 10
    assert "offset: 40" in text


def test_default_offset_not_sent(tmp_path):
    tools, client, requests = setup(tmp_path)
    call(tools, client, query="ВЫБРАТЬ 1")
    assert "offset" not in requests[0]


def test_truncated_result_points_to_next_page():
    out = query.format_query_result(
        {"columns": ["A"], "rows": [[1], [2]], "truncated": True}, offset=10
    )
    assert "усечён" in out
    assert "offset=12" in out


@pytest.mark.parametrize("rows", [[1, 2], ["ab"], [{"a": 1}], "not-a-list"])
def test_mask_pii_rejects_malformed_rows(rows):
    # Тихий пропуск маскирования — утечка ПДн: контракт должен падать явно.
    with pytest.raises(ValueError, match="rows"):
        query.mask_pii_result({"columns": ["A"], "rows": rows})


def test_mask_pii_tool_level_reports_contract_error(tmp_path):
    tools, client, _ = setup(tmp_path, {"columns": ["A"], "rows": [1, 2]}, mask_pii=True)
    with pytest.raises(ToolError, match="rows"):
        call(tools, client, query="ВЫБРАТЬ 1")


def test_format_cell_newlines_replaced():
    from mcp_baf.tools.common import format_cell
    assert format_cell("a\r\nb\rc\nd|e") == "a b c d\\|e"


def test_format_cell_floats():
    assert format_cell(float("nan")) == "nan"
    assert format_cell(float("inf")) == "inf"
    assert format_cell(float("-inf")) == "-inf"
    assert format_cell(5.0) == "5"
    assert format_cell(1.5) == "1.5"
    assert format_cell(1e-7) == "0.0000001"
    assert format_cell(0.0000001234567) == "0.0000001234567"
    assert format_cell(-0.1234567891) == "-0.1234567891"


def test_escape_pipe_escapes_backslash_first():
    from mcp_baf.tools.common import escape_pipe
    assert escape_pipe("a\\|b") == "a\\\\\\|b"
    assert escape_pipe("a\\b") == "a\\\\b"
    assert format_cell("x\\|y") == "x\\\\\\|y"


def test_query_column_heading_stays_on_one_line():
    out = query.format_query_result(
        {"columns": ["a\r\nb\rc\nd|e"], "rows": [["value"]]},
    )
    assert "| a b c d\\|e |" in out.splitlines()


def test_long_cell_is_capped_with_marker():
    assert format_cell("б" * MAX_CELL_CHARS) == "б" * MAX_CELL_CHARS
    assert format_cell("б" * (MAX_CELL_CHARS + 500)) == "б" * MAX_CELL_CHARS + "…"


def test_query_output_is_limited_by_total_size(tmp_path):
    rows = [["я" * 3000] for _ in range(1000)]
    tools, client, _ = setup(tmp_path, {"columns": ["Текст"], "rows": rows})
    text = call(tools, client, query="ВЫБРАТЬ 1", limit=1000)
    assert len(text) <= MAX_TOOL_OUTPUT_CHARS + 400
    assert "усечён" in text


def test_budget_trimmed_markdown_keeps_next_offset_footer(tmp_path):
    rows = [["я" * 1500] for _ in range(200)]
    tools, client, _ = setup(tmp_path, {"columns": ["Текст"], "rows": rows, "truncated": True})
    text = call(tools, client, query="ВЫБРАТЬ 1", limit=200, offset=50)
    shown = text.count("| я")
    assert 0 < shown < 200
    assert len(text) <= MAX_TOOL_OUTPUT_CHARS
    assert text.rstrip().endswith(f"offset={50 + shown}.")


def test_json_format_shape(tmp_path):
    tools, client, _ = setup(tmp_path, {"columns": ["A", "B"], "rows": [[1, "x"], [2, None]], "total": 2})
    out = json.loads(call(tools, client, query="ВЫБРАТЬ 1", format="json"))
    assert out == {"columns": ["A", "B"], "rows": [[1, "x"], [2, None]],
                   "total": 2, "truncated": False, "next_offset": None}


def test_json_format_budget_truncation_is_valid_json(tmp_path):
    rows = [["я" * 3000] for _ in range(100)]
    tools, client, _ = setup(tmp_path, {"columns": ["Текст"], "rows": rows})
    text = call(tools, client, query="ВЫБРАТЬ 1", limit=100, offset=7, format="json")
    out = json.loads(text)
    assert out["truncated"] is True
    assert 0 < len(out["rows"]) < 100
    assert out["next_offset"] == 7 + len(out["rows"])
    assert len(text) <= MAX_TOOL_OUTPUT_CHARS


def test_json_format_passes_through_1c_truncated(tmp_path):
    tools, client, _ = setup(tmp_path, {"columns": ["A"], "rows": [[1], [2]], "truncated": True})
    out = json.loads(call(tools, client, query="ВЫБРАТЬ 1", offset=10, format="json"))
    assert out["truncated"] is True and out["next_offset"] == 12


@pytest.mark.parametrize("mask_pii", [False, True])
def test_parameter_type_error_explains_itself(tmp_path, mask_pii):
    audit = AuditLog(str(tmp_path))
    body = {"error": "&В: тип значения не подходит", "error_code": "parameter_type"}
    client = OneCClient(
        Config(base_url="http://test", mask_pii=mask_pii),
        httpx.MockTransport(lambda r: httpx.Response(400, json=body)), audit=audit,
    )
    tools = {}

    class FakeMCP:
        def tool(self, **kwargs):
            return lambda f: tools.setdefault(f.__name__, f)

    query.register(FakeMCP(), client, audit, mask_pii)
    with pytest.raises(ToolError) as exc:
        call(tools, client, query="ВЫБРАТЬ 1", parameters={"В": "x"})
    assert "тип параметра не совпадает" in str(exc.value)
    assert "validate_query" not in str(exc.value)  # он типов параметров не видит


@pytest.mark.parametrize("payload", [
    {"foo": 1}, [], {"columns": [], "rows": None}, {"columns": ["A"]}, "SECRET",
])
def test_wrong_envelope_is_an_error_not_no_data(tmp_path, payload):
    tools, client, _ = setup(tmp_path)
    client._http._transport = httpx.MockTransport(lambda r: httpx.Response(200, json=payload))
    with pytest.raises(ToolError) as exc:
        call(tools, client, query="ВЫБРАТЬ 1")
    assert "SECRET" not in str(exc.value) and "foo" not in str(exc.value)
    events = [json.loads(x) for x in (tmp_path / "audit.log").read_text("utf-8").splitlines()]
    http = [e for e in events if e["event"] == "one_c.http"]
    assert len(http) == 1 and http[0]["payload"]["error_kind"] == "envelope_error"


def test_empty_result_is_still_no_data(tmp_path):
    tools, client, _ = setup(tmp_path, {"columns": ["A"], "rows": [], "total": 0})
    assert "Нет данных." in call(tools, client, query="ВЫБРАТЬ 1")
