"""search_code: ё/NFD в запросе (#211), обрезка длинных строк (#212), пустой фильтр (#217)."""

import asyncio
import unicodedata

import pytest
from mcp.server.mcpserver import MCPServer
from mcp_baf_audit import AuditWriter

from mcp_baf.dumpindex import DumpIndex, SearchParams
from mcp_baf.dumpindex.index import MAX_CONTEXT_LINE, _best_line, _best_word_line, _words
from mcp_baf.pii import mask_pii_text
from mcp_baf.tools import search_code

PHONE = "+380671234567"
LONG = "x " * 5_000 + "Иголка " + "y " * 50_000


@pytest.fixture
def idx(tmp_path):
    for rel, text in {
        "CommonModules/СЁ/Ext/Module.bsl":
            "Процедура А()\n    // учёт наиболее йод\n    Х = Справочники.Счётчики;\nКонецПроцедуры\n",
        "CommonModules/СЕ/Ext/Module.bsl": "Процедура Б()\n    // учет\nКонецПроцедуры\n",
        "CommonModules/Длинный/Ext/Module.bsl": f'Процедура В()\n    С = "{LONG}";\nКонецПроцедуры\n',
        "CommonModules/Пдн/Ext/Module.bsl": "// Жук " + "z" * 480 + " " + PHONE + " " + "w" * 100 + "\n",
    }.items():
        file = tmp_path / rel
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
    index = DumpIndex(str(tmp_path), use_cache=False)
    assert index.wait_ready(30)
    yield index
    index.close()


@pytest.mark.parametrize("query", ["учет", "учёт", "УЧЁТ"])
@pytest.mark.parametrize("params", [{"mode": "smart"}, {"mode": "exact"}, {"all_terms": True}])
def test_yo_and_ye_find_each_other(idx, query, params):
    found, total = idx.search(SearchParams(query, **params))
    assert total == 2
    assert all("уч" in m.context for m in found)


@pytest.mark.parametrize("mode", ["smart", "exact", "regex"])
def test_nfd_query_finds_nfc_text(idx, mode):
    for word in ("йод", "учёт"):
        assert idx.search(SearchParams(unicodedata.normalize("NFD", word), mode=mode))[1] >= 1


def test_regex_does_not_fold_yo_but_usages_do(idx):
    assert idx.search(SearchParams("учет", mode="regex"))[1] == 1
    for name in ("Счетчики", "Счётчики"):
        assert idx.find_usages(f"Справочник.{name}")[1] == 1


@pytest.mark.parametrize("params", [{"mode": "smart"}, {"mode": "exact"}, {"mode": "regex"}, {"all_terms": True}])
def test_long_line_is_cut_around_match(idx, params):
    found, total = idx.search(SearchParams("Иголка", **params))
    assert total == 1
    lines = found[0].context.split("\n")
    long = next(line for line in lines if "обрезано" in line)
    assert "Иголка" in long and len(long) < MAX_CONTEXT_LINE + 60
    assert long.startswith("…[обрезано ") and long.endswith(" симв.]")


def test_masking_happens_before_cut(idx):
    found, _ = idx.search(SearchParams("Жук", mode="exact", redact=mask_pii_text))
    assert "38067" not in found[0].context and "PII:" in found[0].context


def test_empty_filter_is_reported(idx, tmp_path):
    mcp = MCPServer("t")
    search_code.register(mcp, idx, AuditWriter("mcp-baf", tmp_path / "audit.log"))

    def call(**args):
        return asyncio.run(mcp.call_tool("search_code", args)).content[0].text

    for mode, query in [("smart", "учет"), ("exact", "учет"), ("regex", "учет"), ("usages", "Справочник.Х")]:
        assert "не отобрал ни одного модуля (без фильтра — 4 модулей)" in call(
            query=query, mode=mode, category="Документ")
        out = call(query="Нетакого" if mode != "usages" else query, mode=mode, category="ОбщийМодуль")
        assert "не отобрал" not in out and "найдено" in out


@pytest.mark.parametrize("params", [{"mode": "smart"}, {"all_terms": True}])
def test_whole_word_line_wins_over_substring(tmp_path, params):
    """#225: «Код» не должен показывать «Кодировка», если ниже есть целое слово."""
    long = "Кодировка = 1; " + "x " * 1000 + "Код = 3;"
    for name, body in {
        "Ниже": 'Кодировка = "UTF-8";\n\n\n\n\n    Код = 2;',
        "Длинный": long,
    }.items():
        file = tmp_path / f"CommonModules/{name}/Ext/Module.bsl"
        file.parent.mkdir(parents=True)
        file.write_text(f"Процедура А()\n    {body}\nКонецПроцедуры\n", encoding="utf-8")
    index = DumpIndex(str(tmp_path), use_cache=False)
    assert index.wait_ready(30)
    found = {m.module.split(".")[1]: m for m in index.search(SearchParams("Код", **params))[0]}
    index.close()
    assert found["Ниже"].line == 7
    assert "Код = 3;" in found["Длинный"].context


def test_substring_line_is_the_fallback():
    lines = ["Процедура", "Кодировка = 1;"]
    assert _best_word_line(lines, _words(["код"])) == 0
    assert _best_line(lines, ["код"]) == 2
