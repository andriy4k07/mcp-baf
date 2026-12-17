"""Тесты сверки индекса с диском без перезапуска (issue #184, #185): синтетические дампы."""

import asyncio
import threading
import time

import pytest

from mcp_baf_audit import AuditLog
from mcp_baf.dumpindex import DumpIndex, SearchParams, vectors as vx
from mcp_baf.dumpindex import index as idxmod
from mcp_baf.tools.search_code import format_search_result, format_usages, register

T = 30


def write(dump, name, content):
    path = dump / "CommonModules" / name / "Ext" / "Module.bsl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@pytest.fixture(autouse=True)
def no_ttl(monkeypatch):
    monkeypatch.setattr(idxmod, "REFRESH_TTL", 0.0)


@pytest.fixture
def env(tmp_path):
    dump, cache = tmp_path / "dump", tmp_path / "cache"
    write(dump, "Старый", "Процедура П()\n    СтароеСлово = 1;\nКонецПроцедуры\n")
    write(dump, "Меняется", "Процедура Р()\n    ДоИзменения = 1;\nКонецПроцедуры\n")
    return dump, cache


def open_index(env, **kw):
    dump, cache = env
    idx = DumpIndex(str(dump), cache_dir=str(cache), **kw)
    assert idx.wait_ready(T), idx.build_error()
    return idx


def total(idx, query, mode="exact"):
    return idx.search(SearchParams(query=query, mode=mode))[1]


def test_add_modify_delete_seen_without_restart(env):
    dump, cache = env
    idx = open_index(env)
    gen = idx._generation()
    write(dump, "Новый", "Процедура Н()\n    НовоеСлово = 3;\nКонецПроцедуры\n")
    write(dump, "Меняется", "Процедура Р()\n    ПослеИзменения = 22;\nКонецПроцедуры\n")
    (dump / "CommonModules" / "Старый" / "Ext" / "Module.bsl").unlink()
    idx.ensure_fresh()
    assert idx._generation() != gen
    assert idx.module_count() == 2
    for mode in ("exact", "smart", "regex"):
        q = {"exact": "НовоеСлово", "smart": "НовоеСлово", "regex": "Новое\\w+"}[mode]
        assert total(idx, q, mode) == 1, mode
        assert total(idx, "ДоИзменения", mode) == 0, mode
    assert total(idx, "ПослеИзменения") == 1
    assert total(idx, "СтароеСлово") == 0
    assert total(idx, "СтароеСлово", "smart") == 0
    # usages видят свежие данные
    write(dump, "Новый", "Процедура Н()\n    Х = Справочники.Товары;\nКонецПроцедуры\n")
    idx.ensure_fresh()
    assert idx.find_usages("Справочник.Товары")[1] == 1
    assert "проверен" in idx.status_note()
    idx.close()
    # тёплый старт видит то же состояние
    again = open_index(env)
    assert total(again, "ПослеИзменения") == 1 and total(again, "СтароеСлово") == 0
    again.close()


def test_unchanged_refresh_keeps_generation_and_connection(env):
    idx = open_index(env)
    gen, conn = idx._generation(), idx._db
    idx.ensure_fresh()
    assert idx._generation() == gen and idx._db is conn
    idx.close()


def test_template_no_longer_dcs_is_deleted(env):
    dump, _ = env
    tpl = dump / "CommonTemplates" / "Макет" / "Ext" / "Template.xml"
    tpl.parent.mkdir(parents=True)
    tpl.write_text(
        '<DataCompositionSchema xmlns="http://v8.1c.ru/8.1/data-composition-system/schema">'
        "<dataSet><query>ВЫБРАТЬ СкдУникальноеСлово ИЗ Справочник.Х</query></dataSet>"
        "</DataCompositionSchema>", encoding="utf-8",
    )
    idx = open_index(env)
    assert total(idx, "СкдУникальноеСлово") == 1
    tpl.write_text("<Other>больше не схема, но другой размер</Other>", encoding="utf-8")
    idx.ensure_fresh()
    assert total(idx, "СкдУникальноеСлово") == 0
    assert total(idx, "СкдУникальноеСлово", "smart") == 0
    idx.close()


def test_single_flight_under_parallel_ensure_fresh(env, monkeypatch):
    idx = open_index(env)
    gate, started, calls = threading.Event(), threading.Event(), []
    real = idx._refresh_file

    def slow(on_disk):
        calls.append(1)
        started.set()
        assert gate.wait(T)
        real(on_disk)

    monkeypatch.setattr(idx, "_refresh_file", slow)
    workers = [threading.Thread(target=idx.ensure_fresh, args=(T,)) for _ in range(6)]
    for w in workers:
        w.start()
    assert started.wait(T)
    assert "сверяется" in idx.status_note()
    gate.set()
    for w in workers:
        w.join(T)
    assert len(calls) == 1
    idx.close()


def test_ensure_fresh_budget_does_not_block_and_ttl_applies(env, monkeypatch):
    idx = open_index(env)
    gate = threading.Event()
    real = idx._refresh_file
    monkeypatch.setattr(idx, "_refresh_file", lambda d: (gate.wait(T), real(d)))
    start = time.monotonic()
    idx.ensure_fresh(budget=0.05)
    assert time.monotonic() - start < 5
    gate.set()
    idx._refresh_thread.join(T)
    # TTL: сразу после попытки новая не стартует
    monkeypatch.setattr(idxmod, "REFRESH_TTL", 1000.0)
    thread = idx._refresh_thread
    idx.ensure_fresh()
    assert idx._refresh_thread is thread
    idx.close()


def test_parallel_searches_during_refreshes_never_mix(env):
    dump, _ = env
    idx = open_index(env)
    stop, errors = threading.Event(), []

    def searcher(mode):
        while not stop.is_set():
            try:
                if mode == "usages":
                    idx.find_usages("Справочник.Товары")
                else:
                    idx.search(SearchParams(query="Процедура", mode=mode))
            except RuntimeError as exc:
                if "refreshed" not in str(exc):
                    errors.append(exc)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

    workers = [threading.Thread(target=searcher, args=(m,)) for m in ("exact", "regex", "smart", "usages")]
    for w in workers:
        w.start()
    for i in range(15):
        write(dump, f"Мод{i}", f"Процедура П{i}()\n    Х = Справочники.Товары; // {i}\nКонецПроцедуры\n")
        if i % 3 == 0:
            (dump / "CommonModules" / f"Мод{i - 3 if i else 0}" / "Ext" / "Module.bsl").unlink(missing_ok=True)
        idx.ensure_fresh(T)
    stop.set()
    for w in workers:
        w.join(T)
    assert not errors, errors
    assert idx._refresh_error is None
    idx.close()


def test_retry_when_generation_changes_mid_search(env):
    idx = open_index(env)
    gens = iter(["a", "b", "b", "b"])  # до/после первой попытки различаются, вторая согласована
    idx._generation = lambda: next(gens)
    runs = []
    assert idx._snapshot(lambda: runs.append(1) or "ok") == "ok"
    assert len(runs) == 2

    idx._generation = lambda: str(time.monotonic_ns())  # поколение меняется всегда
    with pytest.raises(RuntimeError, match="retry"):
        idx._snapshot(lambda: "x")
    # KeyError при неизменном поколении — не прячется
    idx._generation = lambda: "same"
    with pytest.raises(KeyError):
        idx._snapshot(lambda: {}["x"])
    idx.close()


def test_refresh_error_keeps_old_results_and_recovers(env, tmp_path):
    dump, _ = env
    idx = open_index(env)
    moved = tmp_path / "moved"
    dump.rename(moved)
    idx.ensure_fresh()
    note = idx.status_note()
    assert "не удалась" in note and "FileNotFoundError" in note and "устаревш" in note
    assert str(tmp_path) not in note
    assert total(idx, "СтароеСлово") == 1  # последний валидный индекс обслуживает поиск
    assert idx.module_count() == 2
    moved.rename(dump)
    idx.ensure_fresh()
    assert "проверен" in idx.status_note()
    idx.close()


def test_empty_walk_of_nonempty_index_is_error(env):
    dump, _ = env
    idx = open_index(env)
    for f in dump.rglob("Module.bsl"):
        f.unlink()
    idx.ensure_fresh()
    assert "не удалась" in idx.status_note()
    assert total(idx, "СтароеСлово") == 1
    idx.close()


def test_walk_exception_is_reported_by_type_only(env, monkeypatch):
    idx = open_index(env)

    def boom(strict=False):
        raise PermissionError("/secret/abs/path")

    monkeypatch.setattr(idx, "_walk_files", boom)
    idx.ensure_fresh()
    note = idx.status_note()
    assert "PermissionError" in note and "/secret" not in note
    idx.close()


def test_close_during_refresh_aborts_without_swap(env, monkeypatch):
    dump, _ = env
    idx = open_index(env)
    write(dump, "Новый", "Процедура Н()\n    Х = 1;\nКонецПроцедуры\n")
    gate, entered = threading.Event(), threading.Event()
    real = idx._diff_apply

    def gated(db, on_disk):
        entered.set()
        assert gate.wait(T)
        return real(db, on_disk)

    monkeypatch.setattr(idx, "_diff_apply", gated)
    idx.ensure_fresh(budget=0)
    assert entered.wait(T)
    closer = threading.Thread(target=idx.close)
    closer.start()
    while not idx._closed:  # close() ставит флаг первым делом
        time.sleep(0.001)
    gate.set()
    closer.join(T)
    idx._refresh_thread.join(T)
    assert not closer.is_alive() and not idx._refresh_thread.is_alive()
    assert idx._db is None
    idx.close()  # идемпотентно


def test_other_process_change_is_noticed_and_adopted(env):
    dump, _ = env
    first = open_index(env)
    gen = first._generation()
    write(dump, "Чужой", "Процедура Ч()\n    ЧужоеСлово = 1;\nКонецПроцедуры\n")
    second = open_index(env)  # другой экземпляр на том же кэше применяет diff
    second.close()
    assert first._generation() != gen  # видно сразу, до собственного refresh
    first.ensure_fresh()
    assert total(first, "ЧужоеСлово") == 1 and first.module_count() == 3
    first.close()


def test_replaced_index_file_is_adopted(env):
    dump, cache = env
    first = open_index(env)
    gen = first._generation()
    old_conn = first._db
    other = DumpIndex(str(dump), cache_dir=str(cache), reindex=True)  # os.replace index.db
    assert other.wait_ready(T)
    other.close()
    first.ensure_fresh()
    assert first._generation() != gen and first._db is not old_conn
    assert total(first, "СтароеСлово") == 1
    first.close()


def test_changed_extension_roots_trigger_rebuild(env, monkeypatch):
    idx = open_index(env)
    gen = idx._generation()
    monkeypatch.setattr(idxmod, "discover_extension_roots", lambda d: {"Расширения/Х": "Х"})
    idx.ensure_fresh()
    assert idx._generation() != gen
    assert idx._ext_roots == {"Расширения/Х": "Х"}
    assert total(idx, "СтароеСлово") == 1
    idx.close()


def test_in_memory_index_refreshes(env):
    dump, _ = env
    idx = DumpIndex(str(dump), use_cache=False)
    assert idx.wait_ready(T)
    write(dump, "Новый", "Процедура Н()\n    НовоеСлово = 1;\nКонецПроцедуры\n")
    idx.ensure_fresh()
    assert total(idx, "НовоеСлово") == 1 and idx.module_count() == 3
    gen = idx._generation()
    idx.ensure_fresh()
    assert idx._generation() == gen
    idx.close()


# ── hybrid ──

MODULE = (
    "Функция Себестоимость()\n    Возврат 1;\nКонецФункции\n"
    "Процедура ПередЗаписью()\n    Проверка = 2;\nКонецПроцедуры\n"
)


@pytest.fixture
def embeds(monkeypatch):
    log = {"texts": [], "gate": threading.Event()}
    log["gate"].set()

    def post(url, payload, timeout):
        assert log["gate"].wait(T)
        log["texts"].extend(payload["input"])
        return {"data": [{"index": i, "embedding": [1.0, 0.0] if "ебестоимость" in t else [0.0, 1.0]}
                         for i, t in enumerate(payload["input"])]}

    monkeypatch.setattr(vx, "_post", post)
    return log


def test_hybrid_falls_back_while_vectors_outdated_and_embeds_only_new(env, embeds):
    pytest.importorskip("numpy")
    dump, _ = env
    write(dump, "Расчёты", MODULE)
    idx = open_index(env, embed_url="http://x/v1/embeddings")
    assert idx.wait_vectors(T)
    first = idx._vectors
    done = len(embeds["texts"])
    # без изменений: ни нового объекта, ни эмбеддинга
    idx.ensure_fresh()
    assert idx._vectors is first and len(embeds["texts"]) == done

    embeds["gate"].clear()
    write(dump, "Расчёты", MODULE + "Процедура Новая()\n    Х = 3;\nКонецПроцедуры\n")
    idx.ensure_fresh()
    assert idx._vectors is not first
    ms, _ = idx.search(SearchParams("Себестоимость", mode="hybrid", limit=5))
    assert ms and ms.note.startswith("векторный индекс")
    embeds["gate"].set()
    assert idx.wait_vectors(T)
    ms, _ = idx.search(SearchParams("Себестоимость", mode="hybrid", limit=5))
    assert ms and not ms.note
    new_texts = [t for t in embeds["texts"][done:] if "\n" in t]  # без эмбеддингов запросов
    assert len(new_texts) == 1 and "Новая" in new_texts[0]
    idx.close()


# ── формат ответа и tool ──


def test_note_survives_zero_matches_and_status_is_last():
    out = format_search_result([], 0, "q", "hybrid", note="векторный индекс строится: 0/5", status="Индекс проверен T.")
    assert "Ничего не найдено." in out and "> векторный индекс строится" in out
    assert out.rstrip().splitlines()[-1] == "> Индекс проверен T."
    trunc = format_search_result([], 0, "q", "regex", truncated=True)
    assert "прерван по бюджету" in trunc and "Ничего не найдено." in trunc
    plain = format_search_result([], 0, "q", "exact")
    assert plain.rstrip().endswith("Ничего не найдено.") and ">" not in plain
    assert format_usages([], 0, 0, "A.B", status="S").rstrip().endswith("> S")


def test_unavailable_index_messages(env, monkeypatch):
    gate = threading.Event()
    real = DumpIndex._full_build

    def slow(self, strict=False):
        assert gate.wait(T)
        real(self, strict)

    monkeypatch.setattr(DumpIndex, "_full_build", slow)
    dump, cache = env
    idx = DumpIndex(str(dump), cache_dir=str(cache))
    idx.ensure_fresh()  # не готов — молча возвращается
    assert idx.status_note() == ""
    for call in (lambda: idx.search(SearchParams("x")), lambda: idx.find_usages("A.B")):
        with pytest.raises(RuntimeError, match="building"):
            call()
    gate.set()
    assert idx.wait_ready(T)
    idx.close()

    def fail(self, strict=False):
        raise OSError("/secret/abs/dump/path")

    monkeypatch.setattr(DumpIndex, "_full_build", fail)
    bad = DumpIndex(str(dump), cache_dir=str(cache) + "2")
    bad._thread.join(T)
    for call in (lambda: bad.search(SearchParams("x")), lambda: bad.find_usages("A.B")):
        with pytest.raises(RuntimeError) as exc:
            call()
        assert "OSError" in str(exc.value) and "/secret" not in str(exc.value)
    bad.close()


def test_tool_reports_status_for_empty_and_nonempty(env, tmp_path):
    captured = []

    class Stub:
        def tool(self, **kw):
            return lambda f: captured.append(f) or f

    dump, _ = env
    idx = open_index(env)
    register(Stub(), idx, AuditLog(str(tmp_path / "audit")))
    tool = captured[0]

    def call(**kw):
        return asyncio.run(tool(**kw))

    for mode, query in (("exact", "СтароеСлово"), ("exact", "НетТакого"), ("usages", "Справочник.Нет"),
                        ("smart", "СтароеСлово"), ("regex", "Нет\\w+Такого")):
        out = call(query=query, mode=mode)
        assert out.rstrip().splitlines()[-1].startswith("> Индекс проверен"), (mode, out)

    # новый файл подхватывается самим вызовом инструмента
    write(dump, "Новый", "Процедура Н()\n    СвежееСлово = 1;\nКонецПроцедуры\n")
    assert "СвежееСлово" in call(query="СвежееСлово", mode="exact")
    idx.close()

    empty = tmp_path / "empty"
    empty.mkdir()
    idx = DumpIndex(str(empty), cache_dir=str(tmp_path / "c3"))
    assert idx.wait_ready(T)
    captured.clear()
    register(Stub(), idx, AuditLog(str(tmp_path / "audit")))
    out = asyncio.run(captured[0](query="x", mode="smart"))
    assert "Индекс пуст" in out and out.rstrip().splitlines()[-1].startswith("> Индекс проверен")
    idx.close()


def test_generation_helpers_tolerate_cache_without_key(env):
    idx = open_index(env)
    with idx._db_lock:
        idx._db.execute("DELETE FROM meta WHERE key = 'generation'")
        idx._db.commit()
    assert idx._generation() == ""
    idx.close()


def test_status_is_taken_before_search(tmp_path):
    """Сверка, завершившаяся во время поиска, не должна выдать старый результат за свежий."""
    captured = []

    class Stub:
        def tool(self, **kw):
            return lambda f: captured.append(f) or f

    class Index:
        note = "СТАРЫЙ"
        has_vectors = staticmethod(lambda: False)
        ensure_fresh = staticmethod(lambda: None)
        module_count = staticmethod(lambda: 1)

        def status_note(self):
            return self.note

        def search(self, params):
            self.note = "НОВЫЙ"
            return [], 0

    register(Stub(), Index(), AuditLog(str(tmp_path / "audit")))
    out = asyncio.run(captured[0](query="x", mode="exact"))
    assert "СТАРЫЙ" in out and "НОВЫЙ" not in out


def test_new_file_name_uses_roots_rebuilt_by_other_process(env):
    dump, _ = env
    first = open_index(env)
    ext = dump / "Обёртка" / "extension"
    ext.mkdir(parents=True)
    (ext / "Configuration.xml").write_text(
        "<MetaDataObject><Configuration><Properties><Name>Доп</Name>"
        "<ConfigurationExtensionPurpose>Customization</ConfigurationExtensionPurpose>"
        "</Properties></Configuration></MetaDataObject>", encoding="utf-8")
    write(ext, "Один", "ПервоеСлово = 1;")
    open_index(env).close()  # другой экземпляр перестроил кэш под новые корни
    write(ext, "Два", "ВтороеСлово = 1;")
    first.ensure_fresh(T)
    ms, _ = first.search(SearchParams(query="ВтороеСлово", mode="exact"))
    assert [m.module for m in ms] == ["ext.Доп.ОбщийМодуль.Два.Модуль"]
    first.close()
