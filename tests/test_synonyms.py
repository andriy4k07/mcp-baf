"""Двунаправленные BSL-синонимы (#186): карта, BSL-поиск, helpindex."""

import pytest

from mcp_baf.dumpindex import DumpIndex, SearchParams
from mcp_baf.dumpindex.synonyms import build_synonym_map
from mcp_baf.helpindex import HelpIndex
from test_helpindex import create_index  # noqa: F401  (пересекается только по фикстурам)


def test_map_keeps_direct_adjacency_both_ways():
    m = build_synonym_map()
    assert set(m["max"]) >= {"максимум", "макс"} and m["max"][0] == "максимум"
    assert m["макс"] == ("max",) and m["максимум"] == ("max",)
    assert set(m["min"]) >= {"минимум", "мин"}
    assert set(m["left"]) >= {"левое", "лев"}
    assert "strfind" in m["стрнайти"] and "стрнайти" in m["strfind"]
    assert len(m["max"]) == len(set(m["max"]))  # без повторов


def write(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def idx(tmp_path):
    for name, code in {
        "А": "Результат = Макс(1, 2);",
        "Б": "Результат = Максимум(ЗначениеПоля);",
        "В": "Результат = Max(1, 2);",
        "Г": "Результат = Мин(1, 2);",
        "Д": "Результат = Min(1, 2);",
        "Е": "Результат = Лев(Строка, 2);",
        "Ж": "Результат = Left(Строка, 2);",
        "З": "Результат = СтрНайти(Строка, \"х\");",
        "И": "Результат = StrFind(Строка, \"х\");",
    }.items():
        write(tmp_path, f"CommonModules/{name}/Ext/Module.bsl", code)
    ix = DumpIndex(str(tmp_path), use_cache=False)
    assert ix.wait_ready(30)
    yield ix
    ix.close()


def found(ix, q):
    return {m.module for m in ix.search(SearchParams(query=q))[0]}


@pytest.mark.parametrize("q,expected", [
    ("Max", {"А", "Б", "В"}),
    ("Макс", {"А", "В"}),
    ("Максимум", {"Б", "В"}),
    ("Min", {"Г", "Д"}),
    ("Мин", {"Г", "Д"}),
    ("Left", {"Е", "Ж"}),
    ("Лев", {"Е", "Ж"}),
    ("StrFind", {"З", "И"}),
    ("СтрНайти", {"З", "И"}),
])
def test_bsl_search_both_directions(idx, q, expected):
    assert {n.split(".")[1] for n in found(idx, q)} >= expected


def test_exact_term_ranks_first(idx):
    names = [m.module.split(".")[1] for m in idx.search(SearchParams(query="Макс"))[0]]
    assert names[0] == "А"
    names = [m.module.split(".")[1] for m in idx.search(SearchParams(query="Max"))[0]]
    assert names[0] == "В"


def test_helpindex_uses_all_alternatives(tmp_path, monkeypatch):
    index, _ = create_index(tmp_path)
    calls = []
    real = index._connection

    class Spy:
        def execute(self, sql, params=()):
            calls.append(params)
            return real.execute(sql, params)

    monkeypatch.setattr(index, "_connection", Spy())
    index._search_bm25("Max")
    assert '("max"* OR "максимум"* OR "макс"*)' in calls[0][0]
