"""Относительные пути в результатах search_code (#187)."""

import pytest

from mcp_baf.dumpindex import DumpIndex, SearchParams
from mcp_baf.tools.search_code import format_search_result, format_usages

MANIFEST = (
    '<MetaDataObject><Configuration><Properties><Name>{n}</Name>'
    '<ConfigurationExtensionPurpose>AddOn</ConfigurationExtensionPurpose>'
    '</Properties></Configuration></MetaDataObject>'
)
CODE = "Процедура Расчёт()\n    Х = Справочники.Товары.НайтиПоКоду(1);\nКонецПроцедуры\n"


def write(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def idx(tmp_path):
    dump = tmp_path / "dump"
    write(dump, "Configuration.xml", MANIFEST.format(n="Основа"))
    write(dump, "CommonModules/Расчёты/Ext/Module.bsl", CODE)
    write(dump, "Расширения/Доп/Configuration.xml", MANIFEST.format(n="Доп"))
    write(dump, "Расширения/Доп/CommonModules/Расчёты/Ext/Module.bsl", CODE)
    write(dump, "Nested/Ext2/Configuration.xml", MANIFEST.format(n="Ext2"))
    write(dump, "Nested/Ext2/CommonModules/Расчёты/Ext/Module.bsl", CODE)
    write(dump, "Reports/Отчёт/Templates/Макет/Ext/Template.xml",
          "<DataCompositionSchema><query>ВЫБРАТЬ Товары.Ссылка ИЗ Справочник.Товары</query></DataCompositionSchema>")
    ix = DumpIndex(str(dump), use_cache=False)
    assert ix.wait_ready(30)
    yield ix, str(dump)
    ix.close()


@pytest.mark.parametrize("mode,q", [("smart", "НайтиПоКоду"), ("exact", "найтипокоду"), ("regex", "НайтиПо.оду")])
def test_paths_all_modes(idx, mode, q):
    ix, dump = idx
    ms, _ = ix.search(SearchParams(query=q, mode=mode))
    paths = {m.path for m in ms}
    assert paths == {
        "CommonModules/Расчёты/Ext/Module.bsl",
        "Расширения/Доп/CommonModules/Расчёты/Ext/Module.bsl",
        "Nested/Ext2/CommonModules/Расчёты/Ext/Module.bsl",
    }
    assert len({m.module for m in ms}) == 3  # имена модулей различаются и не изменились
    assert all(dump not in m.path and not m.path.startswith("/") for m in ms)
    out = format_search_result(ms, len(ms), q, mode)
    assert dump not in out and "Файл: `Nested/Ext2/CommonModules/Расчёты/Ext/Module.bsl`, строка 2" in out


def test_usages_and_skd(idx):
    ix, dump = idx
    usages, _, _ = ix.find_usages("Справочник.Товары")
    by_path = {u.path for u in usages}
    assert "Reports/Отчёт/Templates/Макет/Ext/Template.xml" in by_path
    assert "Расширения/Доп/CommonModules/Расчёты/Ext/Module.bsl" in by_path
    out = format_usages(usages, len(usages), 1, "Справочник.Товары")
    assert dump not in out
    assert "не в XML" in out
    skd_line = next(ln for ln in out.splitlines() if "Template.xml" in ln)
    assert "не в XML" in skd_line
    ms, _ = ix.search(SearchParams(query="Товары.Ссылка", mode="exact"))
    assert "строка 2 — в тексте запросов СКД, не в XML" in format_search_result(ms, len(ms), "q", "exact")


def test_empty_path_prints_nothing():
    from mcp_baf.dumpindex import Match
    assert "Файл:" not in format_search_result([Match("М", 3, "x")], 1, "q", "exact")


def test_hybrid_vector_only_candidate_has_path(tmp_path, monkeypatch):
    pytest.importorskip("numpy")
    from mcp_baf.dumpindex import vectors as vx

    def post(url, payload, timeout):
        return {"data": [{"index": i, "embedding": [1.0, 0.0]} for i, _ in enumerate(payload["input"])]}

    monkeypatch.setattr(vx, "_post", post)
    dump = tmp_path / "d"
    write(dump, "CommonModules/М/Ext/Module.bsl", "Функция Ф()\n    Возврат 1;\nКонецФункции\n")
    ix = DumpIndex(str(dump), cache_dir=str(tmp_path / "c"), embed_url="http://x/v1/embeddings")
    assert ix.wait_ready(30) and ix.wait_vectors(30)
    ms, _ = ix.search(SearchParams(query="совсемдругое", mode="hybrid"))
    assert ms and ms[0].path == "CommonModules/М/Ext/Module.bsl"
    ix.close()
