"""search_code: фильтр path, продолжение offset (#197) и all_terms (#198)."""

import pytest

from mcp_baf.dumpindex import DumpIndex, SearchParams, Usage
from mcp_baf.tools.search_code import format_search_result, format_usages

ALL = "Процедура Все()\n    А = Альфа;\n    Б = Бета;\n    В = Гамма;\nКонецПроцедуры\n"
SCATTERED = (
    "Процедура Раз()\n    А = Альфа;\nКонецПроцедуры\n"
    "Процедура Два()\n    Б = Бета + БетаДоп;\nКонецПроцедуры\n"
)


@pytest.fixture
def idx(tmp_path):
    for rel, text in {
        "Documents/Заказ/Ext/ObjectModule.bsl": SCATTERED,
        "Documents/ЗаказПокупателя/Ext/ObjectModule.bsl": ALL,
        "CommonModules/Общий/Ext/Module.bsl": SCATTERED + ALL,
        "Reports/О/Templates/С/Ext/Template.xml":
            "<DataCompositionSchema><query>ВЫБРАТЬ Альфа ИЗ Справочник.Альфа</query></DataCompositionSchema>",
    }.items():
        file = tmp_path / rel
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
    index = DumpIndex(str(tmp_path), use_cache=False)
    assert index.wait_ready(30)
    yield index
    index.close()


def paths(matches):
    return {m.path.rsplit("/Ext/", 1)[0] for m in matches}


@pytest.mark.parametrize("mode", ["smart", "exact", "regex"])
def test_path_is_file_directory_or_glob(idx, mode):
    def find(path):
        return paths(idx.search(SearchParams("Альфа", mode=mode, path=path))[0])

    assert find("Documents/Заказ") == {"Documents/Заказ"}  # не ЗаказПокупателя
    assert find("Documents\\Заказ\\") == {"Documents/Заказ"}
    assert find("Documents/Заказ*") == {"Documents/Заказ", "Documents/ЗаказПокупателя"}
    assert find("CommonModules/Общий/Ext/Module.bsl") == {"CommonModules/Общий"}


@pytest.mark.parametrize("path,error", [
    ("Documents/Нет", "path не найден"), ("documents", "path не найден"),
    ("/etc", "относительно"), ("../x", "относительно"), ("C:\\dump", "относительно"),
])
def test_bad_path_is_not_an_empty_result(idx, path, error):
    with pytest.raises(ValueError, match=error):
        idx.search(SearchParams("Альфа", path=path))
    with pytest.raises(ValueError, match=error):
        idx.find_usages("Справочник.Альфа", path=path)


@pytest.mark.parametrize("params", [
    {"mode": "smart"}, {"mode": "exact"}, {"mode": "regex"}, {"all_terms": True},
])
def test_pages_cover_filtered_result_without_overlap(idx, params):
    def page(offset, limit):
        found, total = idx.search(
            SearchParams("Бета", path="Documents", limit=limit, offset=offset, **params))
        return [(m.path, m.line) for m in found], total

    everything, total = page(0, 50)
    assert total == len(everything) == len(set(everything)) >= 2
    assert [page(i, 1)[0][0] for i in range(total)] == everything
    assert page(total, 1) == ([], total)


def test_usages_path_and_offset(idx):
    found, modules, _ = idx.find_usages("Справочник.Альфа", path="Reports")
    assert (paths(found), modules) == ({"Reports/О/Templates/С"}, 1)
    assert idx.find_usages("Справочник.Альфа", offset=1)[:2] == ([], 1)


def test_all_terms_match_within_one_method(idx):
    found, total = idx.search(SearchParams("Бета альфа", all_terms=True))
    assert total == 2 and paths(found) == {"Documents/ЗаказПокупателя", "CommonModules/Общий"}
    assert idx.search(SearchParams("Альфа Бета Гамма", all_terms=True))[1] == 2
    # Слово целиком: БетаДоп не считается за «ДопБета» или «Доп».
    assert idx.search(SearchParams("Альфа Доп", all_terms=True))[1] == 0
    assert idx.search(SearchParams("Альфа Бета", all_terms=True, path="Documents/Заказ"))[1] == 0
    # Без флага — прежний поиск по модулю целиком.
    assert "Documents/Заказ" in paths(idx.search(SearchParams("Альфа Бета"))[0])


def test_all_terms_checks_every_candidate_module(idx):
    # limit не должен отсекать модули до проверки методов.
    assert idx.search(SearchParams("Альфа Бета", all_terms=True, limit=1))[1] == 2


def test_continuation_line_keeps_skd_remark_and_status(idx):
    found, total = idx.search(SearchParams("Альфа", mode="exact", path="Reports", limit=1))
    out = format_search_result(found, 3, "Альфа", "exact", status="Индекс проверен", offset=1)
    assert total == 1 and "в тексте запросов СКД" in out
    assert "Показано 2–2 из 3 совпадений. Продолжение: offset=2" in out
    assert out.rstrip().endswith("> Индекс проверен")
    beyond = format_search_result([], 3, "Альфа", "exact", offset=9)
    assert "за пределами выдачи: найдено 3" in beyond and "Ничего не найдено" not in beyond
    usages = format_usages([Usage("М", [1], "Т/Template.xml")], 3, 5, "Q.X", "Индекс проверен", 0)
    assert "Продолжение: offset=1" in usages and "СКД" in usages and "Индекс проверен" in usages
