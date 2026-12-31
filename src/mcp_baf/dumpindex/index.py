"""Полнотекстовый индекс BSL-модулей на SQLite FTS5.

Порт dump/index.go из Go-версии (bleve -> SQLite FTS5):
- рекурсивный обход директории --dump и параллельное чтение .bsl файлов
  (ThreadPoolExecutor, чтение ограничено диском, поэтому потоков достаточно);
- индекс строится в фоновом потоке: сервер стартует сразу, поиск до
  готовности возвращает понятную ошибку (как в Go-версии);
- дисковый кэш: база SQLite сохраняется в кэш-каталоге; при повторном
  старте кэш открывается и инкрементально обновляется по diff манифеста
  (mtime+size каждого файла хранятся прямо в таблице docs);
- режим smart: BM25-ранжирование FTS5, BSL-синонимы разворачиваются на
  этапе запроса — токен заменяется на (токен OR синоним), поэтому поиск
  по английским именам находит русские и наоборот;
- режимы regex/exact: построчный скан содержимого модулей.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import regex  # PyPI: поддерживает timeout= прямо внутри поиска (защита от ReDoS)

from mcp_baf.fileperm import restrict_file
from mcp_baf.dumpindex.cache import index_db_path, remove_stale, vectors_db_path
from mcp_baf.dumpindex.dcs import extract_dcs_text, is_dcs_candidate, ROOT_PROBE, usage_pattern
from mcp_baf.dumpindex.extroots import discover_extension_roots
from mcp_baf.dumpindex.modulenames import (
    nfc,
    parse_module_name,
    resolve_module_name,
)
from mcp_baf.dumpindex.synonyms import build_synonym_map
from mcp_baf.filelock import LockTimeout, file_lock

logger = logging.getLogger(__name__)

# Версия схемы кэша. Несовпадение -> кэш отбрасывается и строится заново.
# v2: имена модулей NFC-нормализованы — кэш, построенный до фикса на macOS,
# хранит NFD-ключи, которые NFC-запрос никогда не найдёт, поэтому он
# перестраивается (аналог bump dumpIndexSchemaVersion в Go-версии).
# v3: вложенные корни расширений (<обёртка>/<extension>/Configuration.xml)
# получают ext.<имя>-пространство (порт фикса feenlace/mcp-1c issue 46).
# Без подъёма версии тёплый кэш продолжал бы отдавать старые path-ключи.
# v4: категория модулей расширений (ext.<имя>.<Категория>...) берётся из
# части после префикса, иначе фильтр category их не находил.
# v5: HTTPServices/WebServices получают имена HTTPСервис/WebСервис.X.Модуль
# (раньше категория оставалась английской, а модуль был МодульФормы).
# v6: EDT-проект (корень или src/) даёт те же имена, что и src/.
# v7: EDT-проекты (Configuration.mdo) в обёртке — расширения получают ext.<имя>,
# основная конфигурация теряет src/ (ключи модулей меняются).
# v8: Template.xml схем компоновки данных индексируются как модули
# СхемаКомпоновкиДанных (имена Отчет.X.Макет.Y..., ОбщийМакет.Y...).
SCHEMA_VERSION = 8

# Сколько секунд close() ждёт завершения потока-строителя индекса перед
# закрытием соединения. close() обязана закрыть SQLite-соединение, только
# когда поток больше не внутри sqlite3_step: close во время активного шага
# (GIL отпущен) освобождает нативные структуры под работающим statement —
# use-after-free и SIGSEGV (issue #56, флатовый сбой CI).
# Замок берётся с тем же таймаутом: суммарное ожидание close() ограничено
# ~2×CLOSE_JOIN_TIMEOUT; если строитель держит _db_lock дольше — закрытие
# соединения откладывается на сам поток-строитель.
CLOSE_JOIN_TIMEOUT = 10.0

# Фоновая сверка с диском (issue #185): не чаще раза в REFRESH_TTL секунд
# (монотонные часы; неудачная попытка тоже считается — без долбёжки при ошибках);
# вызывающий ждёт её не дольше REFRESH_WAIT, дальше отвечает по прежнему индексу.
REFRESH_TTL = 15.0
REFRESH_WAIT = 3.0
# Короткий таймаут файлового лока в refresh: занято — неудачная попытка, а не зависание.
REFRESH_LOCK_TIMEOUT = 2.0
# Сколько раз поиск повторяется, если поколение индекса сменилось посреди него.
SNAPSHOT_ATTEMPTS = 3

# Окно контекста вокруг найденной строки, в строках с каждой стороны.
CONTEXT_WINDOW = 2
# Потолок видимой части одной строки контекста: в дампе бывают строки в сотни тысяч символов.
MAX_CONTEXT_LINE = 500

# Токены для FTS5-запроса: буквы и цифры без подчёркивания — так же
# сегментирует идентификаторы токенизатор unicode61 самого FTS5.
_TOKEN_RE = re.compile(r"[^\W_]+")

# ── Ограничения пользовательского regex (ReDoS) ──
# Регулярка приходит из запроса клиента и исполняется на произвольном коде
# модулей: без ограничений `(a+)+$` на длинной строке вешает поток на минуты.
MAX_REGEX_LENGTH = 400          # символов в шаблоне
REGEX_TIME_BUDGET = 5.0         # секунд на весь regex-поиск
MAX_REGEX_LINE = 20_000         # символов строки, отдаваемых regex (хвост режется)

# Вложенный квантор: группа, внутри которой есть +/*, а снаружи — ещё один
# квантор (catastrophic backtracking).
_NESTED_QUANTIFIER_RE = re.compile(
    r"\((?:[^()\\]|\\.|\([^()]*\))*[+*][^()]*\)\s*(?:[+*]|\{\d+,\})"
)

# Лок-файл рядом с index.db: межпроцессная сериализация open/build.
INDEX_LOCK_TIMEOUT = 180.0

# Сколько ждать снятия блокировки SQLite, прежде чем сообщить «database is locked».
SQLITE_TIMEOUT = 60.0
# Сколько раз повторять открытие кэша при «database is locked» (это не порча кэша).
LOCKED_RETRIES = 3
# Временные файлы сборки старше этого возраста — сироты после SIGKILL/OOM.
STALE_BUILD_AGE = 600.0
# Сколько модулей читается и вставляется за один проход полной сборки.
BUILD_BATCH = 500
_MAX_BSL_BYTES = 8 << 20
# hybrid: сколько кандидатов берётся из BM25 и из векторов, и сколько уходит в реранкер.
HYBRID_TOP = 50
RERANK_TOP = 30
HYBRID_CONTEXT = 5
# Сколько модулей regex/exact-скан забирает из SQLite за одно взятие _db_lock.
SCAN_BATCH = 100


class _Aborted(Exception):
    """Индекс закрыт во время сборки/refresh: транзакция откатывается."""


class _CacheStale(RuntimeError):
    """Кэш не подходит (схема/корни расширений): нужна полная пересборка."""


class Matches(list):
    """Список совпадений; `truncated` — скан прерван по бюджету времени."""

    truncated: bool = False
    note: str = ""  # пояснение для клиента (например, векторный индекс ещё строится)


@dataclass
class Match:
    """Одно совпадение поиска в BSL-модуле."""

    module: str   # человекочитаемое имя модуля
    line: int     # номер строки (с 1)
    context: str  # строки вокруг совпадения
    score: float = 0.0  # релевантность BM25 (только режим smart)
    path: str = ""  # rel_path файла относительно дампа ("/"), пусто — неизвестен


@dataclass
class Usage:
    """Ссылки на объект в одном модуле/СКД: номера строк (для СКД — в тексте запросов)."""

    module: str
    lines: list[int]
    path: str = ""  # rel_path файла относительно дампа ("/")


@dataclass
class SearchParams:
    query: str
    category: str = ""  # фильтр по типу метаданных, пусто = все
    module: str = ""    # фильтр по типу модуля, пусто = все
    mode: str = "smart"
    limit: int = 50
    path: str = ""      # файл, каталог или glob относительно дампа, пусто = все
    offset: int = 0     # сколько результатов пропустить (продолжение выдачи)
    all_terms: bool = False  # smart: все слова запроса в одном методе
    # Маскирование ПДн: применяется ДО обрезки строк, иначе разрезанное значение не узнает regex.
    redact: Callable[[str], str] | None = None


@dataclass
class _FileState:
    """Состояние одного .bsl файла на диске (для diff манифеста)."""

    abs_path: str
    mtime_ms: int
    size: int


class DumpIndex:
    """Индекс поиска по коду модулей из dump-выгрузки конфигурации.

    Строится асинхронно в фоновом потоке; до готовности search() бросает
    ошибку «индекс строится». Доступ к SQLite сериализуется блокировкой
    (sqlite3 не потокобезопасен по умолчанию).
    """

    def __init__(
        self,
        dump_dir: str,
        cache_dir: str = "",
        reindex: bool = False,
        use_cache: bool = True,
        show_progress: bool = False,
        embed_url: str = "",
        embed_model: str = "qwen3-embedding",
        rerank_url: str = "",
        rerank_model: str = "qwen3-reranker",
    ) -> None:
        self._dir = dump_dir
        self._db_path = index_db_path(dump_dir, cache_dir) if use_cache else ""
        self._reindex = reindex
        self._show_progress = show_progress
        self._db: sqlite3.Connection | None = None
        self._db_lock = threading.Lock()
        self._ready = threading.Event()
        # close() ставит флаг: поток-строитель обязан проверять его под
        # _db_lock перед любым обращением к self._db и не открывать новое
        # соединение после закрытия (issue #56).
        self._closed = False
        self._build_error: Exception | None = None
        self._module_count = 0
        # Сверка с диском (refresh): один фоновый поток, TTL по монотонным часам,
        # «проверено» — настенное время НАЧАЛА обхода (для status_note).
        self._refresh_lock = threading.Lock()
        self._refresh_thread: threading.Thread | None = None
        self._refresh_error: Exception | None = None
        self._attempt_mono: float | None = None
        self._verified_wall: float | None = None
        # rel_dir -> имя расширения из вложенного Configuration.xml;
        # заполняется в _build перед выводом ключей (см. dumpindex.extroots).
        self._ext_roots: dict[str, str] = {}
        self._rerank_url = rerank_url
        self._rerank_model = rerank_model
        self._vectors = None
        self._vector_thread: threading.Thread | None = None
        self._vector_args: tuple = ()
        if embed_url:
            self._vector_args = (
                embed_url, embed_model,
                vectors_db_path(dump_dir, cache_dir) if use_cache else "",
            )
            self._vectors = self._new_vectors()
            if use_cache:
                os.makedirs(os.path.dirname(self._vectors._db_path), exist_ok=True)
        self._thread = threading.Thread(
            target=self._build, name="dump-index-build", daemon=True
        )
        self._thread.start()

    # ── Построение индекса ──

    def _progress(self, message: str) -> None:
        if self._show_progress:
            print(f"[{time.strftime('%H:%M:%S')}] {message}", file=sys.stderr)

    def _build(self) -> None:
        try:
            if self._closed:
                return
            self._verified_wall = time.time()  # начало обхода диска
            # Карта вложенных корней расширений нужна до вывода любых
            # ключей (и на холодную сборку, и на diff кэша).
            self._ext_roots = discover_extension_roots(self._dir)

            if not self._db_path:
                self._full_build()
                self._finish_build(from_cache=False)
                return

            os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
            locked_attempts = 0
            while not self._closed:
                try:
                    self._build_under_lock()
                    return
                except LockTimeout:
                    # Лок держит другой процесс (холодная сборка на большом дампе):
                    # ждём дальше, а не превращаем таймаут в постоянную ошибку;
                    # когда он закончит, мы просто откроем готовый кэш.
                    logger.warning("Index lock is busy, still waiting")
                except sqlite3.OperationalError as exc:
                    # «database is locked» — не порча кэша: не удаляем и не
                    # перестраиваем, а повторяем открытие.
                    if "locked" not in str(exc) or locked_attempts >= LOCKED_RETRIES:
                        raise
                    locked_attempts += 1
                    logger.warning("Cache is locked, retrying: %s", exc)
                    self._close_db()
        except Exception as exc:  # noqa: BLE001 — ошибка отдаётся из search()
            logger.error("Index build failed: %r", exc)
            self._build_error = exc

    def _new_vectors(self):
        from mcp_baf.dumpindex.vectors import VectorIndex  # numpy нужен только здесь

        return VectorIndex(*self._vector_args)

    def _sync_vectors(self) -> None:
        """Запускает сборку векторов, если поколение индекса отличается от их поколения.

        Каждое поколение — новый VectorIndex (build одноразовый); кэш vectors.db
        по хэшу чанка, поэтому эмбеддятся только новые чанки. Без смены поколения
        ничего не запускается.
        """
        if self._vectors is None or self._closed:
            return
        with self._db_lock:
            if self._db is None:
                return
            gen = self._generation_locked()
        old = self._vectors
        if old.generation == gen:
            return
        new = old if old.generation is None else self._new_vectors()
        new.generation = gen
        self._vectors = new  # старый сборщик видит «вытеснен» и останавливается
        prev = self._vector_thread
        self._vector_thread = threading.Thread(
            target=self._build_vectors, args=(new, prev), name="dump-vector-build", daemon=True
        )
        self._vector_thread.start()

    def _build_vectors(self, vi, prev) -> None:
        """Векторный индекс строится после готовности FTS: читает модули пачками."""
        def should_stop() -> bool:
            return self._closed or self._vectors is not vi

        while prev is not None and prev.is_alive():  # предыдущая сборка должна уйти первой
            if should_stop():
                return
            prev.join(0.2)

        def batches():
            last = 0
            while not should_stop():
                with self._db_lock:
                    rows = self._require_db().execute(
                        "SELECT id, name, category, module, content FROM docs "
                        "WHERE id > ? ORDER BY id LIMIT ?", (last, SCAN_BATCH),
                    ).fetchall()
                if not rows:
                    return
                last = rows[-1][0]
                yield rows

        vi.build(batches(), should_stop)

    def wait_vectors(self, timeout: float | None = None) -> bool:
        """Ждёт готовности векторного индекса; False — не включён, ошибка или таймаут."""
        if self._vectors is None:
            return False
        deadline = None if timeout is None else time.monotonic() + timeout
        # ready ставится только при успехе: ошибку сборки ловим опросом, а не ждём таймаут.
        # Объект перечитывается: после refresh векторы могут быть пересозданы.
        while not self._vectors.ready.wait(1.0):
            if self._vectors.error is not None or (deadline is not None and time.monotonic() >= deadline):
                return False
        return True

    @property
    def dump_dir(self) -> str:
        return self._dir

    def has_vectors(self) -> bool:
        return self._vectors is not None

    def _build_under_lock(self) -> None:
        # Лок на весь цикл open/build: два процесса (сервер + дашборд)
        # не открывают и не перестраивают один index.db одновременно.
        # Без него один процесс мог удалить базу, пока другой её читал.
        with file_lock(self._db_path + ".lock", timeout=INDEX_LOCK_TIMEOUT):
            # Все сборки идут под этим локом, поэтому старые build-файлы
            # (возраст — запас на часы с неточным mtime) — сироты после SIGKILL.
            remove_stale(self._db_path + ".build-", STALE_BUILD_AGE)
            # Повторная проверка под локом: пока ждали, кэш мог быть
            # уже собран/обновлён другим процессом.
            if not self._reindex and os.path.exists(self._db_path):
                try:
                    self._open_cache_and_diff()
                    self._finish_build(from_cache=True)
                    return
                except _Aborted:
                    self._close_db()  # close() выставил флаг посреди diff
                    return
                except sqlite3.OperationalError as exc:
                    if "locked" in str(exc):
                        raise  # не корупция — см. _build
                    logger.warning("Cache load failed, rebuilding: %s", exc)
                    self._close_db()
                except Exception as exc:  # noqa: BLE001 — кэш битый, перестраиваем
                    logger.warning("Cache load failed, rebuilding: %s", exc)
                    self._close_db()

            self._full_build()
            self._finish_build(from_cache=False)

    def _finish_build(self, from_cache: bool) -> None:
        # Запрос идёт под _db_lock: close() закроет соединение только между
        # statement'ами, никогда — посреди sqlite3_step (issue #56).
        with self._db_lock:
            if self._closed:
                # close() не дождился потока и отложила освобождение соединения
                # на нас: закрываем здесь — замок наш, значит мы гарантированно
                # между statement'ами. Без этого sqlite-соединение утекало бы
                # при отложенном закрытии (issue #56).
                self._close_db_locked()
                return
            if self._db is None:
                return  # индекс закрыли во время сборки — трогать соединение нельзя
            self._module_count = self._db.execute(
                "SELECT count(*) FROM docs"
            ).fetchone()[0]
        if self._closed:
            # close() выставила флаг, пока выполнялся запрос выше (проверка
            # ниже замка уже не было): поток сейчас между statement'ами и
            # соединение ему больше не нужно — освобождаем сами (отложенное
            # закрытие). _close_db идемпотентен, если close() успела сама.
            self._close_db()
            return
        self._attempt_mono = time.monotonic()
        self._sync_vectors()
        self._ready.set()
        source = "из кэша" if from_cache else "построен"
        self._progress(f"Индекс {source}: {self._module_count} модулей")
        logger.info(
            "Index ready: %d modules (cache=%s)", self._module_count, from_cache
        )

    def _close_db(self) -> None:
        # Замок внутри: этот метод вызывают и поток-строитель (ошибка кэша),
        # и close() — двойной sqlite3_close двух потоков на одном соединении
        # был бы тем же use-after-free.
        with self._db_lock:
            self._close_db_locked()

    def _close_db_locked(self) -> None:
        # Предусловие: вызывающий держит _db_lock (значит ни один sqlite3_step
        # потока-строителя по self._db не выполняется). Идемпотентен: повторный
        # вызов на уже закрытом соединении — no-op.
        if self._db is not None:
            self._db.close()
            self._db = None

    def _create_schema(self, db: sqlite3.Connection) -> None:
        db.execute(
            "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)"
        )
        # mtime_ms и size образуют манифест для инкрементального diff
        # (аналог manifest.json в Go-версии).
        db.execute(
            "CREATE TABLE docs("
            "id INTEGER PRIMARY KEY, rel_path TEXT UNIQUE, name TEXT, "
            "category TEXT, module TEXT, mtime_ms INTEGER, size INTEGER, "
            "content TEXT)"
        )
        # Внешнее содержимое (content='docs') — FTS5 хранит только индекс,
        # текст модулей не дублируется.
        db.execute(
            "CREATE VIRTUAL TABLE fts USING fts5("
            "content, content='docs', content_rowid='id', "
            "tokenize='unicode61')"
        )
        db.execute(
            "INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
        )
        db.execute(
            "INSERT INTO meta VALUES ('ext_roots', ?)", (self._ext_roots_key(),)
        )
        self._set_generation(db)

    def _walk_files(self, strict: bool = False) -> dict[str, _FileState]:
        """Собирает состояние всех .bsl файлов: rel_path -> (путь, mtime, size).

        strict (refresh): отсутствующий dump или нечитаемый подкаталог — ошибка,
        иначе вместо диффа последовал бы ложный «все модули удалены».
        """
        files: dict[str, _FileState] = {}
        if strict and not os.path.isdir(self._dir):
            raise FileNotFoundError("dump directory is missing")

        def fail(exc: OSError) -> None:
            raise exc

        for root, _dirs, names in os.walk(self._dir, onerror=fail if strict else None):
            for file_name in names:
                abs_path = os.path.join(root, file_name)
                if not (file_name.lower().endswith(".bsl") or _is_template_xml(abs_path)):
                    continue
                if os.path.islink(abs_path):
                    continue  # симлинк может вести за пределы dump-корня
                try:
                    st = os.stat(abs_path)
                except OSError:
                    continue
                if st.st_size > _MAX_BSL_BYTES:
                    if file_name.lower().endswith(".xml"):
                        continue  # огромные макеты таблиц — не СКД, молча пропускаем
                    logger.warning("Пропущен BSL-файл больше 8 MiB: %s", abs_path)
                    continue
                rel = os.path.relpath(abs_path, self._dir).replace("\\", "/")
                files[rel] = _FileState(
                    abs_path=abs_path,
                    mtime_ms=st.st_mtime_ns // 1_000_000,
                    size=st.st_size,
                )
        return files

    @staticmethod
    def _read_content(abs_path: str) -> str | None:
        try:
            # Файл мог вырасти после _walk_files, поэтому ограничиваем само чтение.
            with open(abs_path, "rb") as f:
                is_xml = abs_path.endswith(".xml")
                # Template.xml: не-СКД (макеты таблиц, двоичные) отсекаются по началу файла.
                if is_xml and not is_dcs_candidate(f.read(ROOT_PROBE)):
                    return None
                f.seek(0)
                data = f.read(_MAX_BSL_BYTES + 1)
        except OSError:
            return None  # нечитаемые файлы пропускаются
        if len(data) > _MAX_BSL_BYTES:
            logger.warning("Пропущен BSL-файл больше 8 MiB: %s", abs_path)
            return None
        if is_xml:
            return extract_dcs_text(data)
        return data.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")

    def _populate(self, db: sqlite3.Connection, strict: bool = False) -> None:
        """Создаёт схему и наполняет базу пачками по BUILD_BATCH модулей.

        Содержимое держится в памяти только для текущей пачки, а не для
        всего дампа; FTS-строки вставляются из уже записанных docs.
        """
        files = self._walk_files(strict=True) if strict else self._walk_files()
        self._progress(f"Индексация: найдено {len(files)} модулей...")
        self._create_schema(db)
        names = {rel: resolve_module_name(rel, self._ext_roots) for rel in files}
        order = sorted(files, key=names.__getitem__)

        def read_one(rel: str) -> tuple[str, str] | None:
            content = self._read_content(files[rel].abs_path)
            return None if content is None else (rel, content)

        workers = min(32, (os.cpu_count() or 4) * 4)
        with ThreadPoolExecutor(max_workers=workers) as pool, db:
            for start in range(0, len(order), BUILD_BATCH):
                chunk = filter(None, pool.map(read_one, order[start:start + BUILD_BATCH]))
                first_id = (
                    db.execute("SELECT coalesce(max(id), 0) FROM docs").fetchone()[0]
                )
                rows = []
                for rel, content in chunk:
                    parts = parse_module_name(names[rel])
                    rows.append((
                        rel, names[rel], parts.category, parts.module,
                        files[rel].mtime_ms, files[rel].size, content,
                    ))
                db.executemany(
                    "INSERT INTO docs(rel_path, name, category, module, "
                    "mtime_ms, size, content) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
                del rows
                db.execute(
                    "INSERT INTO fts(rowid, content) "
                    "SELECT id, content FROM docs WHERE id > ?",
                    (first_id,),
                )

    def _swap_db(self, db: sqlite3.Connection) -> bool:
        """Подменяет self._db новым соединением, закрывая старое (под _db_lock).

        False — индекс закрыт, db закрыто здесь и не опубликовано.
        """
        count = db.execute("SELECT count(*) FROM docs").fetchone()[0]  # ошибка — до подмены
        with self._db_lock:
            if self._closed:
                db.close()  # close() уже отработал — не оставляем живое соединение
                return False
            old, self._db = self._db, db
            if old is not None:
                old.close()
            self._module_count = count
            return True

    def _full_build(self, strict: bool = False) -> None:
        if not self._db_path:
            db = sqlite3.connect(":memory:", check_same_thread=False)
            try:
                self._populate(db, strict)
            except BaseException:
                db.close()
                raise
            self._swap_db(db)
            return

        # Собираем во временный файл и подменяем им index.db атомарно:
        # читатель всегда видит либо старую целую базу, либо новую целую,
        # но не полузаписанную и не отсутствующую.
        # WAL намеренно не включён: -wal/-shm от старого index.db нельзя
        # безопасно оставить рядом с файлом, подменённым через os.replace.
        tmp_path = f"{self._db_path}.build-{os.getpid()}-{threading.get_ident()}"
        try:
            db = sqlite3.connect(tmp_path, check_same_thread=False, timeout=SQLITE_TIMEOUT)
            try:
                self._populate(db, strict)
            finally:
                db.close()
            restrict_file(tmp_path)  # до os.replace: итоговый index.db сразу 0600
            if self._closed:  # close() уже отработал — не подменяем index.db
                for suffix in ("", "-journal", "-wal", "-shm"):
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_path + suffix)
                return
            self._replace_db(tmp_path)
        except BaseException:
            for suffix in ("", "-journal", "-wal", "-shm"):
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path + suffix)
            raise

        self._swap_db(sqlite3.connect(
            self._db_path, check_same_thread=False, timeout=SQLITE_TIMEOUT
        ))

    def _replace_db(self, tmp_path: str) -> None:
        """Атомарно подменяет index.db собранным временным файлом.

        На POSIX os.replace атомарен даже при открытом читателе. На Windows
        открытый другим процессом файл заменить нельзя — тогда копируем
        содержимое через SQLite backup API (транзакционно, читатели видят
        старую версию до коммита). Если цель битая (backup не читается),
        повторяем os.replace: к этому моменту держателей файла обычно нет.
        """
        try:
            os.replace(tmp_path, self._db_path)
            return
        except PermissionError:  # Windows: файл держит другой процесс
            pass

        src = sqlite3.connect(tmp_path)
        try:
            dst = sqlite3.connect(self._db_path)
            try:
                src.backup(dst)
            except sqlite3.Error:
                dst.close()
                os.replace(tmp_path, self._db_path)
                return
            finally:
                with contextlib.suppress(sqlite3.Error):
                    dst.close()
        finally:
            src.close()
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)

    def _ext_roots_key(self) -> str:
        return json.dumps(self._ext_roots, sort_keys=True, ensure_ascii=False)

    # ── Поколение индекса ──

    @staticmethod
    def _set_generation(db: sqlite3.Connection) -> None:
        """Новое случайное поколение; пишется в той же транзакции, что и изменение."""
        db.execute(
            "INSERT OR REPLACE INTO meta VALUES ('generation', ?)", (secrets.token_hex(8),)
        )

    @staticmethod
    def _generation_of(db: sqlite3.Connection) -> str:
        row = db.execute("SELECT value FROM meta WHERE key = 'generation'").fetchone()
        return row[0] if row else ""  # старый кэш без ключа — тоже валиден

    def _generation_locked(self) -> str:
        # Предусловие: вызывающий держит _db_lock. Читает прямо из базы, поэтому
        # замечает и изменения, закоммиченные другим процессом на общем кэше.
        return self._generation_of(self._require_db())

    def _generation(self) -> str:
        with self._db_lock:
            return self._generation_locked()

    def _check_cache(self, db: sqlite3.Connection) -> None:
        version = db.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        if version is None or int(version[0]) != SCHEMA_VERSION:
            raise _CacheStale(f"cache schema version mismatch: {version}")
        # Имена модулей зависят от карты вложенных расширений: если манифест
        # добавили/убрали/переименовали, ключи в кэше устарели целиком.
        roots = db.execute(
            "SELECT value FROM meta WHERE key = 'ext_roots'"
        ).fetchone()
        if roots is None or roots[0] != self._ext_roots_key():
            raise _CacheStale("extension roots changed since cache was built")

    def _open_cache_and_diff(self) -> None:
        """Открывает кэш и инкрементально применяет изменения файлов."""
        # Всё, что трогает self._db, идёт под _db_lock: close() не закроет
        # соединение посреди statement потока-строителя (issue #56).
        # При исключении with отпускает замок до того, как _build вызовет
        # _close_db в своём except, — рекурсивной блокировки нет.
        with self._db_lock:
            if self._closed:
                return
            self._open_cache_and_diff_locked()

    def _open_cache_and_diff_locked(self) -> None:
        # Соединение сразу сохраняется в self._db: при любой ошибке ниже
        # вызывающий код закроет его через _close_db перед удалением файла
        # (Windows не даёт удалить файл с открытым дескриптором).
        db = self._db = sqlite3.connect(
            self._db_path, check_same_thread=False, timeout=SQLITE_TIMEOUT
        )
        self._check_cache(db)
        self._diff_apply(db, self._walk_files())

    def _diff_apply(self, db: sqlite3.Connection, on_disk: dict[str, _FileState]) -> bool:
        """Применяет diff манифеста к db одной транзакцией; True — что-то изменилось.

        Работает на заданном соединении (старт и refresh). Смена поколения пишется
        в той же транзакции. При закрытии индекса бросает _Aborted — откат.
        """
        manifest = {
            rel: (doc_id, mtime_ms, size)
            for doc_id, rel, mtime_ms, size in db.execute(
                "SELECT id, rel_path, mtime_ms, size FROM docs"
            )
        }

        added = [rel for rel in on_disk if rel not in manifest]
        deleted = [rel for rel in manifest if rel not in on_disk]
        modified = [
            rel
            for rel, (_, mtime_ms, size) in manifest.items()
            if rel in on_disk
            and (on_disk[rel].mtime_ms != mtime_ms or on_disk[rel].size != size)
        ]

        if not (added or deleted or modified):
            return False

        def alive() -> None:
            if self._closed:
                raise _Aborted

        changed = False
        with db:
            for rel in deleted:
                alive()
                doc_id, _, _ = manifest[rel]
                self._fts_delete(db, doc_id)
                db.execute("DELETE FROM docs WHERE id = ?", (doc_id,))
                changed = True

            for rel in modified:
                alive()
                content = self._read_content(on_disk[rel].abs_path)
                doc_id, _, _ = manifest[rel]
                self._fts_delete(db, doc_id)
                changed = True
                if content is None:
                    # Больше не СКД / нечитаем: старое содержимое не оставляем.
                    db.execute("DELETE FROM docs WHERE id = ?", (doc_id,))
                    continue
                db.execute(
                    "UPDATE docs SET mtime_ms = ?, size = ?, content = ? "
                    "WHERE id = ?",
                    (on_disk[rel].mtime_ms, on_disk[rel].size, content, doc_id),
                )
                db.execute(
                    "INSERT INTO fts(rowid, content) VALUES (?, ?)",
                    (doc_id, content),
                )

            for rel in added:
                alive()
                content = self._read_content(on_disk[rel].abs_path)
                if content is None:
                    continue
                name = resolve_module_name(rel, self._ext_roots)
                parts = parse_module_name(name)
                cur = db.execute(
                    "INSERT INTO docs(rel_path, name, category, module, "
                    "mtime_ms, size, content) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (rel, name, parts.category, parts.module,
                     on_disk[rel].mtime_ms, on_disk[rel].size, content),
                )
                db.execute(
                    "INSERT INTO fts(rowid, content) VALUES (?, ?)",
                    (cur.lastrowid, content),
                )
                changed = True

            if changed:
                self._set_generation(db)

        if changed:  # макеты не-СКД каждый раз выглядят «added», но ничего не меняют
            logger.info(
                "Incremental update: added=%d modified=%d deleted=%d",
                len(added), len(modified), len(deleted),
            )
        return changed

    # ── Сверка с диском без перезапуска (issue #185) ──

    def ensure_fresh(self, budget: float = REFRESH_WAIT) -> None:
        """Запускает сверку с диском (если пора) и ждёт её не дольше budget.

        Single-flight: параллельные вызовы присоединяются к одному refresh.
        Ошибки не бросаются — они видны в status_note().
        """
        if self._closed or not self._ready.is_set():
            return
        with self._refresh_lock:
            thread = self._refresh_thread
            if thread is None or not thread.is_alive():
                last = self._attempt_mono
                if last is not None and time.monotonic() - last < REFRESH_TTL:
                    return
                self._attempt_mono = time.monotonic()
                thread = self._refresh_thread = threading.Thread(
                    target=self._refresh, name="dump-index-refresh", daemon=True
                )
                thread.start()
        thread.join(budget)

    def status_note(self) -> str:
        """Одна фраза о свежести индекса для клиента (без ETA и без путей)."""
        if not self._ready.is_set():
            return ""
        if self._verified_wall is None:
            return "Актуальность индекса не проверялась."
        at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self._verified_wall))
        thread = self._refresh_thread
        if thread is not None and thread.is_alive():
            return f"Индекс сверяется с диском, результаты по состоянию на {at}."
        if self._refresh_error is not None:
            return (
                f"Проверка актуальности индекса не удалась ({type(self._refresh_error).__name__}), "
                f"результаты по состоянию на {at} и могут быть устаревшими."
            )
        return f"Индекс проверен {at}."

    def _refresh(self) -> None:
        started = time.time()
        try:
            if self._closed:
                return
            # Строгий обход: пропавший dump / нечитаемый каталог — ошибка, а не «всё удалено».
            roots = discover_extension_roots(self._dir)
            on_disk = self._walk_files(strict=True)
            if not on_disk and self._module_count > 0:
                raise RuntimeError("dump walk found no files")
            # До diff: имена новых файлов зависят от корней, а кэш под новые корни
            # мог уже перестроить другой процесс.
            self._ext_roots = roots
            if self._db_path:
                self._refresh_file(on_disk)
            else:
                self._refresh_memory(on_disk)
            self._sync_vectors()
            self._refresh_error = None
            self._verified_wall = started
        except _Aborted:
            pass
        except Exception as exc:  # noqa: BLE001 — остаётся последний валидный индекс
            logger.warning("Index refresh failed: %r", exc)
            self._refresh_error = exc
        finally:
            self._attempt_mono = time.monotonic()
            if self._closed:
                self._close_db()  # отложенное закрытие, см. close()

    def _refresh_file(self, on_disk: dict[str, _FileState]) -> None:
        with file_lock(self._db_path + ".lock", timeout=REFRESH_LOCK_TIMEOUT):
            # Новое соединение обязательно: другой процесс мог os.replace'нуть
            # index.db, а в перемещённый файл SQLite писать отказывается.
            db = sqlite3.connect(self._db_path, check_same_thread=False, timeout=SQLITE_TIMEOUT)
            try:
                # Не вытеснять грязные страницы до коммита: читатели старого
                # соединения не должны упираться в наш эксклюзивный лок.
                db.execute("PRAGMA cache_spill=OFF")
                try:
                    self._check_cache(db)
                except _CacheStale:
                    db.close()
                    self._full_build(strict=True)
                    return
                self._diff_apply(db, on_disk)
                if self._generation_of(db) == self._generation():
                    db.close()  # ничего не изменилось — старое соединение остаётся
                    with self._db_lock:  # число модулей могло измениться снаружи (другой процесс)
                        if self._db is not None:
                            self._module_count = self._db.execute(
                                "SELECT count(*) FROM docs").fetchone()[0]
                    return
                if self._swap_db(db):
                    db = None
            finally:
                if db is not None:
                    with contextlib.suppress(sqlite3.Error):
                        db.close()

    def _refresh_memory(self, on_disk: dict[str, _FileState]) -> None:
        stale = False
        with self._db_lock:
            db = self._require_db()
            try:
                self._check_cache(db)
            except _CacheStale:
                stale = True
            else:
                if self._diff_apply(db, on_disk):
                    self._module_count = db.execute("SELECT count(*) FROM docs").fetchone()[0]
        if stale:
            self._full_build(strict=True)

    @staticmethod
    def _fts_delete(db: sqlite3.Connection, doc_id: int) -> None:
        """Удаляет документ из FTS5 с внешним содержимым.

        Команде 'delete' нужно старое содержимое — читаем его из docs
        до изменения строки.
        """
        row = db.execute(
            "SELECT content FROM docs WHERE id = ?", (doc_id,)
        ).fetchone()
        if row is not None:
            db.execute(
                "INSERT INTO fts(fts, rowid, content) VALUES ('delete', ?, ?)",
                (doc_id, row[0]),
            )

    # ── Состояние ──

    def ready(self) -> bool:
        return self._ready.is_set()

    def wait_ready(self, timeout: float | None = None) -> bool:
        return self._ready.wait(timeout)

    def module_count(self) -> int:
        return self._module_count if self._ready.is_set() else 0

    def build_error(self) -> Exception | None:
        return self._build_error

    def close(self) -> None:
        # Порядок критичен (issue #56): сначала останавливаем поток-строитель,
        # потом закрываем соединение. sqlite3_step отпускает GIL, поэтому
        # close() без join мог освободить нативные структуры под активным
        # statement — SIGSEGV в CI (tests/test_protocol.py, run 43038902211).
        #
        # Все ожидания close() ограничены ~2×CLOSE_JOIN_TIMEOUT: поток-строитель
        # держит _db_lock на протяжении всего тёплого старта (обход дерева +
        # перечитывание файлов + diff-запросы), поэтому бесконечный acquire
        # замка после таймаута join подвешивал бы lifespan сервера
        # (await asyncio.to_thread(index.close)) на всю сборку.
        self._closed = True
        threads = [t for t in (self._thread, self._refresh_thread) if t is not None]
        for t in threads:  # строитель и refresh: у каждого свой ограниченный join
            if t.is_alive():
                t.join(timeout=CLOSE_JOIN_TIMEOUT)
        if any(t.is_alive() for t in threads):
            if self._db_lock.acquire(timeout=CLOSE_JOIN_TIMEOUT):
                try:
                    self._close_db_locked()
                finally:
                    self._db_lock.release()
                logger.warning(
                    "dump index build thread still running after %.0fs; "
                    "closing anyway (build statements are _db_lock-guarded)",
                    CLOSE_JOIN_TIMEOUT,
                )
            else:
                # Замок удерживает поток-строитель — sqlite3_close под ним
                # был бы тем же use-after-free. Освобождение соединения
                # откладывается на поток: точки с проверкой _closed под
                # _db_lock (_finish_build, _full_build, _open_cache_and_diff)
                # закроют его сами, между statement'ами.
                logger.warning(
                    "dump index build thread still running after %.0fs and "
                    "holds _db_lock; deferring connection close to the "
                    "builder thread",
                    CLOSE_JOIN_TIMEOUT,
                )
            return
        self._close_db()

    # ── Поиск ──

    def search(self, params: SearchParams) -> tuple[list[Match], int]:
        """Ищет совпадения в проиндексированных модулях. Диспетчер по mode."""
        self._check_ready()

        limit = params.limit
        if limit <= 0:
            limit = 50
        limit = min(limit, 500)
        # Аргументы поиска нормализуются в NFC, как и ключи индекса:
        # NFD-строка (например, скопированная из macOS-выгрузки) иначе
        # никогда не совпадёт с NFC-значениями в базе.
        params = SearchParams(
            query=nfc(params.query),
            category=nfc(params.category),
            module=nfc(params.module),
            mode=params.mode or "smart",
            limit=limit,
            path=_clean_path(params.path),
            offset=max(params.offset, 0),
            all_terms=params.all_terms,
            redact=params.redact,
        )

        return self._snapshot(lambda: self._search_mode(params))

    def _check_path(self, path: str) -> None:
        """Опечатка в path — явная ошибка, а не «ничего не найдено»."""
        if not path:
            return
        with self._db_lock:
            found = self._require_db().execute(
                f"SELECT 1 FROM docs d WHERE {_PATH_FILTER} LIMIT 1", {"path": path}
            ).fetchone()
        if found is None:
            raise ValueError(
                f"path не найден в индексе: {path!r}. Укажите файл, каталог или glob "
                "относительно --dump с учётом регистра, например CommonModules/Имя или Documents/Заказ*"
            )

    def filter_selects_nothing(self, category: str, module: str, path: str = "") -> bool:
        """Фильтр не отобрал ни одного модуля (один COUNT по docs, без поиска)."""
        with self._db_lock:
            return not self._require_db().execute(
                "SELECT count(*) FROM docs d WHERE (:c = '' OR d.category = :c) "
                f"AND (:m = '' OR d.module = :m) AND {_PATH_FILTER}",
                {"c": nfc(category), "m": nfc(module), "path": _clean_path(path)},
            ).fetchone()[0]

    def _check_ready(self) -> None:
        if not self._ready.is_set():
            if self._build_error is not None:
                # Без текста исключения: в нём может быть абсолютный путь к dump.
                raise RuntimeError(
                    f"index build failed ({type(self._build_error).__name__}); "
                    "details are in server.log"
                )
            raise RuntimeError("search index is building, please retry")

    def _snapshot(self, run):
        """Выполняет поиск на согласованном поколении индекса.

        Поиск берёт _db_lock несколько раз (id, потом пачки), а refresh может
        подменить поколение между ними. Оптимистично: поколение до и после; если
        сменилось — результат отбрасывается и поиск повторяется. Исключение при
        смене поколения (KeyError на пропавшем id, sqlite3.Error) — тоже повтор.
        """
        self._check_ready()
        for _ in range(SNAPSHOT_ATTEMPTS):
            before = self._generation()
            try:
                result = run()
            except (KeyError, sqlite3.Error):
                if self._generation() == before:
                    raise
                continue
            if self._generation() == before:
                return result
        raise RuntimeError("index was refreshed during the search, please retry")

    def _search_mode(self, params: SearchParams) -> tuple[list[Match], int]:
        self._check_path(params.path)
        if params.all_terms and params.mode != "smart":
            raise ValueError("all_terms применяется только в mode=smart")
        if params.mode == "smart":
            return self._search_all_terms(params) if params.all_terms else self._search_smart(params)
        if params.mode == "hybrid":
            if params.path or params.offset:
                raise ValueError("path и offset не применяются в mode=hybrid")
            if self._vectors is None:
                raise ValueError("hybrid mode is disabled: start with --embed-url")
            return self._search_hybrid(params)
        if params.mode == "regex":
            pattern = _compile_user_regex(params.query)
            return self._search_line_by_line(
                params,
                lambda line, timeout: pattern.search(line, timeout=timeout) is not None,
                deadline=time.monotonic() + REGEX_TIME_BUDGET,
                line_limit=MAX_REGEX_LINE,
                locate=lambda line: _regex_position(pattern, line),
            )
        if params.mode == "exact":
            needle = _fold(params.query)
            # «ё» в строке влияет на совпадение, только если в запросе есть «е»: не тратим replace зря.
            # Свёртка вписана в лямбду: лишний вызов на каждую строку дампа заметен.
            match = (
                (lambda line, timeout: needle in line.lower().replace("ё", "е")) if "е" in needle
                else (lambda line, timeout: needle in line.lower())
            )
            return self._search_line_by_line(
                params,
                match,
                deadline=time.monotonic() + REGEX_TIME_BUDGET,
                locate=lambda line: _fold(line).find(needle),
            )
        raise ValueError(f"unknown search mode: {params.mode!r}")

    def find_usages(
        self, query: str, limit: int = 50, category: str = "", module: str = "",
        path: str = "", offset: int = 0,
    ) -> tuple[list[Usage], int, int]:
        """Согласованный по поколению индекса вызов _find_usages_once."""
        path = _clean_path(path)
        return self._snapshot(
            lambda: self._find_usages_once(query, limit, category, module, path, max(offset, 0)))

    def _find_usages_once(
        self, query: str, limit: int, category: str, module: str, path: str, offset: int,
    ) -> tuple[list[Usage], int, int]:
        """Модули и СКД, ссылающиеся на объект `Тип.Имя` (ru/en, ед./мн.ч. типа).

        Возвращает (usages по убыванию числа ссылок, всего модулей, всего ссылок).
        """
        if not self._ready.is_set():
            if self._build_error is not None:
                raise RuntimeError(f"index build failed: {self._build_error}")
            raise RuntimeError("search index is building, please retry")
        self._check_path(path)
        limit = min(limit if limit > 0 else 50, 500)
        pattern, name = usage_pattern(_yo(nfc(query)))
        # FTS быстро отсекает модули без имени объекта; точное совпадение — regex ниже.
        fts = " AND ".join(_fts_group(_spellings(t)) for t in _TOKEN_RE.findall(name.lower()))
        with self._db_lock:
            ids = [r[0] for r in self._require_db().execute(
                "SELECT d.id FROM fts JOIN docs d ON d.id = fts.rowid WHERE fts MATCH :q "
                f"AND (:c = '' OR d.category = :c) AND (:m = '' OR d.module = :m) AND {_PATH_FILTER}",
                {"q": fts, "c": nfc(category), "m": nfc(module), "path": path},
            )]
        usages: list[Usage] = []
        for start in range(0, len(ids), SCAN_BATCH):
            batch = ids[start:start + SCAN_BATCH]
            with self._db_lock:
                rows = self._require_db().execute(
                    "SELECT name, content, rel_path FROM docs WHERE id IN (%s)" % ",".join("?" * len(batch)),
                    batch,
                ).fetchall()
            for doc_name, content, rel in rows:
                lines = [i + 1 for i, ln in enumerate(_yo(content).split("\n")) if pattern.search(ln)]
                if lines:
                    usages.append(Usage(doc_name, lines, rel))
        usages.sort(key=lambda u: (-len(u.lines), u.module, u.path))
        return usages[offset:offset + limit], len(usages), sum(len(u.lines) for u in usages)

    def _search_smart(self, params: SearchParams) -> tuple[list[Match], int]:
        """Полнотекстовый поиск с BM25-ранжированием через FTS5."""
        tokens = _TOKEN_RE.findall(params.query.lower())
        if not tokens:
            return [], 0

        synonyms = build_synonym_map()
        match_parts = []
        literal_parts = []  # слово запроса в любом написании е/ё, без синонимов
        found_synonyms: list[str] = []
        for tok in tokens:
            spellings = _spellings(tok)
            alts = dict.fromkeys(s for v in spellings for s in synonyms.get(v, ()))
            found_synonyms.extend(alts)
            literal_parts.append(_fts_group(spellings))
            match_parts.append(_fts_group(dict.fromkeys(
                [*spellings, *(v for a in alts for v in _spellings(a))])))
        match_expr = " AND ".join(match_parts)

        filters = (
            "(:category = '' OR d.category = :category) "
            f"AND (:module = '' OR d.module = :module) AND {_PATH_FILTER}"
        )
        args = {
            "q": match_expr,
            "category": params.category,
            "module": params.module,
            "path": params.path,
            "limit": params.limit,
            "offset": params.offset,
        }
        order = "bm25(fts)"
        if found_synonyms:
            # Документы с исходными токенами ранжируются выше найденных только через синоним.
            args["exact"] = " AND ".join(literal_parts)
            order = "(d.id IN (SELECT rowid FROM fts WHERE fts MATCH :exact)) DESC, bm25(fts)"

        with self._db_lock:
            db = self._require_db()
            total = db.execute(
                "SELECT count(*) FROM fts JOIN docs d ON d.id = fts.rowid "
                f"WHERE fts MATCH :q AND {filters}",
                args,
            ).fetchone()[0]
            hits = db.execute(
                "SELECT d.name, d.content, -bm25(fts) AS score, d.rel_path "
                "FROM fts JOIN docs d ON d.id = fts.rowid "
                f"WHERE fts MATCH :q AND {filters} "
                f"ORDER BY {order}, d.id LIMIT :limit OFFSET :offset",
                args,
            ).fetchall()

        # Расширенный набор токенов — запасной вариант, когда FTS5 нашёл
        # документ через синоним, а исходные токены в тексте не встречаются.
        expanded = [_fold(t) for t in (*tokens, *found_synonyms)]
        plain_tokens = _fold(params.query).split()
        words = _words(_fold(t) for t in tokens)
        synonym_words = _words(_fold(t) for t in found_synonyms)
        matches = []
        for name, content, score, rel in hits:
            lines = content.split("\n")
            # Целое слово (запроса, затем синонима) важнее вхождения подстрокой.
            line_num = (
                _best_word_line(lines, words)
                or _best_word_line(lines, synonym_words)
                or _best_line(lines, plain_tokens)
                or (found_synonyms and _first_line_with_any(lines, expanded))
                or 1
            )
            matches.append(
                Match(
                    module=name,
                    line=line_num,
                    context=_extract_context(
                        lines, line_num - 1,
                        locate=lambda line: _token_position(
                            line, (words, synonym_words), (plain_tokens, expanded)),
                        redact=params.redact,
                    ),
                    score=score,
                    path=rel,
                )
            )

        return matches, total

    def _search_all_terms(self, params: SearchParams) -> tuple[Matches, int]:
        """Методы, в теле которых есть все слова запроса (целиком, без синонимов).

        FTS лишь отбирает модули-кандидаты, без лимита: иначе подходящий метод из
        модуля с низким BM25 терялся бы до проверки. Порядок — BM25 модуля, затем строка.
        """
        from mcp_baf.dumpindex.vectors import chunk_module

        terms = [t for t in _fold(params.query).split() if _TOKEN_RE.search(t)]
        if not terms:
            return Matches(), 0
        words = _words(terms)
        fts = " AND ".join(
            _fts_group(_spellings(t)) for t in _TOKEN_RE.findall(params.query.lower()))
        with self._db_lock:
            hits = self._require_db().execute(
                "SELECT d.id, -bm25(fts) FROM fts JOIN docs d ON d.id = fts.rowid "
                "WHERE fts MATCH :q AND (:category = '' OR d.category = :category) "
                f"AND (:module = '' OR d.module = :module) AND {_PATH_FILTER} "
                "ORDER BY bm25(fts), d.id",
                {"q": fts, "category": params.category, "module": params.module, "path": params.path},
            ).fetchall()

        matches = Matches()
        total = 0
        deadline = time.monotonic() + REGEX_TIME_BUDGET
        for doc_id, score in hits:
            if time.monotonic() > deadline:
                matches.truncated = True
                break
            with self._db_lock:
                name, content, rel = self._require_db().execute(
                    "SELECT name, content, rel_path FROM docs WHERE id = ?", (doc_id,)
                ).fetchone() or (None, "", "")
            if name is None:
                raise KeyError(doc_id)  # refresh удалил модуль: _snapshot повторит поиск
            lines = content.split("\n")
            for start, end, _ in chunk_module(name, content):
                body = lines[start - 1:end]
                text = _fold("\n".join(body))
                if not all(p.search(text) for _, p in words):
                    continue
                total += 1
                if total <= params.offset or len(matches) >= params.limit:
                    continue
                # Показываем заголовок метода и самую насыщенную строку внутри него.
                head = next((i for i, ln in enumerate(body)
                             if ln.strip() and not ln.lstrip().startswith(("//", "&"))), 0)
                best = max((_best_word_line(body, words) or _best_line(body, terms)) - 1, 0)
                context = _extract_context(
                    body, best, locate=lambda line: _token_position(line, (words,), (terms,)),
                    redact=params.redact)
                if head < best - CONTEXT_WINDOW:
                    header = _extract_context(body, head, 0, redact=params.redact)
                    context = f"{header}\n    // …\n{context}"
                matches.append(Match(name, start + best, context, score, rel))
        return matches, total

    def _search_hybrid(self, params: SearchParams) -> tuple[list[Match], int]:
        """BM25 + векторы -> RRF по чанкам-методам -> (опционально) реранкер."""
        from mcp_baf.dumpindex import vectors as vx

        vi = self._vectors
        bm25 = self._search_smart(
            SearchParams(params.query, params.category, params.module, "smart", HYBRID_TOP,
                         redact=params.redact)
        )[0]
        if vi.generation != self._generation() or not vi.ready.is_set():
            out = Matches(bm25[:params.limit])
            if vi.generation != self._generation():
                out.note = "векторный индекс устарел после обновления дампа и перестраивается; показан только BM25"
            elif vi.error:
                out.note = f"векторный индекс недоступен: {vi.error}"
            else:
                out.note = f"векторный индекс строится: {vi.done}/{vi.total}; показан только BM25"
            return out, len(bm25)

        # Кандидат: ключ = (модуль, начало метода) либо (модуль, строка) вне методов.
        cands: dict[tuple, Match] = {}
        bm25_keys = []
        for m in bm25:
            ci = vi.chunk_at(m.module, m.line)
            key = (m.module, vi.chunks[ci].start) if ci is not None else (m.module, m.line)
            if key not in cands:
                bm25_keys.append(key)
                cands[key] = m
        vec_keys = []
        vec_hits = vi.search(params.query, HYBRID_TOP, params.category, params.module)
        # Путь для кандидатов, найденных только векторами (Chunk.doc_id = docs.id).
        doc_ids = sorted({vi.chunks[ci].doc_id for ci in vec_hits})
        vec_paths: dict[int, str] = {}
        if doc_ids:
            with self._db_lock:
                vec_paths = dict(self._require_db().execute(
                    "SELECT id, rel_path FROM docs WHERE id IN (%s)" % ",".join("?" * len(doc_ids)),
                    doc_ids,
                ))
        for ci in vec_hits:
            c = vi.chunks[ci]
            key = (c.module, c.start)
            vec_keys.append(key)
            if key not in cands:
                cands[key] = Match(c.module, c.start, "", 0.0, vec_paths.get(c.doc_id, ""))
        fused = vx.rrf_fuse([bm25_keys, vec_keys])

        top = fused[:RERANK_TOP if self._rerank_url else params.limit]
        content_cache: dict[str, str] = {}

        def source(module: str) -> str:
            if module not in content_cache:
                with self._db_lock:
                    row = self._require_db().execute(
                        "SELECT content FROM docs WHERE name = ?", (module,)
                    ).fetchone()
                content_cache[module] = row[0] if row else ""
            return content_cache[module]

        def text_of(key: tuple) -> str:
            m = cands[key]
            for start, _, text in vx.chunk_module(key[0], source(key[0])):
                if start == key[1]:
                    return text
            # Реранкеру — строки целиком, а не обрезанный для выдачи контекст.
            lines = source(key[0]).split("\n")[max(m.line - 1 - CONTEXT_WINDOW, 0):m.line + CONTEXT_WINDOW]
            return "\n".join(lines) or m.context or key[0]

        query_tokens = _fold(params.query).split()
        query_words = _words(_TOKEN_RE.findall(_fold(params.query)))
        for key, score in top:
            m = cands[key]
            if not m.context:
                m.context = _extract_context(
                    source(key[0]).split("\n"), m.line - 1, HYBRID_CONTEXT,
                    locate=lambda line: _token_position(line, (query_words,), (query_tokens,)),
                    redact=params.redact)
            m.score = score
        final = [cands[k] for k, _ in top]
        if self._rerank_url and final:
            try:
                scores = vx.rerank_scores(
                    self._rerank_url, self._rerank_model, params.query,
                    [text_of(k) for k, _ in top],
                )
                order = sorted(range(len(final)), key=lambda i: -scores[i])
                for i in order:
                    final[i].score = scores[i]
                final = [final[i] for i in order]
            except Exception as exc:  # noqa: BLE001 — реранкер необязателен, остаёмся на RRF
                logger.warning("Rerank failed, using RRF order: %s", exc)
        return Matches(final[:params.limit]), len(fused)

    def _search_line_by_line(
        self,
        params: SearchParams,
        match: "callable[[str, float | None], bool]",
        deadline: float | None = None,
        line_limit: int | None = None,
        locate: Callable[[str], int] | None = None,
    ) -> tuple[Matches, int]:
        """Построчный поиск (режимы regex и exact).

        Содержимое берётся пачками, весь код модулей в RAM не поднимается.
        `deadline`/`line_limit` ограничивают поиск по времени и длине строки
        (защита от ReDoS); по исчерпании бюджета возвращаются найденные
        совпадения с `Matches.truncated = True`.
        """
        sql = (
            "SELECT d.id FROM docs d WHERE (:category = '' OR d.category = :category) "
            f"AND (:module = '' OR d.module = :module) AND {_PATH_FILTER} ORDER BY d.name, d.id"
        )
        args = {"category": params.category, "module": params.module, "path": params.path}

        # Под _db_lock берутся только id и затем пачки содержимого; сам скан
        # (медленный regex) идёт вне замка и не блокирует другие поиски и
        # close(). refresh может сменить поколение между взятиями замка —
        # согласованность обеспечивает _snapshot (повтор поиска).
        with self._db_lock:
            ids = [row[0] for row in self._require_db().execute(sql, args)]

        matches = Matches()
        total = 0
        for start in range(0, len(ids), SCAN_BATCH):
            batch = ids[start:start + SCAN_BATCH]
            with self._db_lock:
                rows = {
                    doc_id: (name, content, rel)
                    for doc_id, name, content, rel in self._require_db().execute(
                        "SELECT id, name, content, rel_path FROM docs WHERE id IN (%s)"
                        % ",".join("?" * len(batch)),
                        batch,
                    )
                }
            for doc_id in batch:
                name, content, rel = rows[doc_id]
                lines = content.split("\n")
                for i, line in enumerate(lines):
                    if deadline is not None and time.monotonic() > deadline:
                        matches.truncated = True
                        return matches, total
                    if line_limit is not None and len(line) > line_limit:
                        line = line[:line_limit]
                    # Остаток бюджета как timeout: regex прерывается внутри одной строки.
                    remaining = None if deadline is None else deadline - time.monotonic()
                    try:
                        if remaining is not None and remaining <= 0:
                            raise TimeoutError
                        hit = match(line, remaining)
                    except TimeoutError:
                        matches.truncated = True
                        return matches, total
                    if hit:
                        total += 1
                        if total > params.offset and len(matches) < params.limit:
                            matches.append(
                                Match(
                                    module=name,
                                    line=i + 1,
                                    context=_extract_context(
                                        lines, i, locate=locate, redact=params.redact),
                                    path=rel,
                                )
                            )

        return matches, total

    def _require_db(self) -> sqlite3.Connection:
        # Предусловие: вызывающий держит _db_lock.
        if self._db is None:
            raise RuntimeError("index closed")
        return self._db


# Фильтр :path по docs d: точный файл, каталог целиком или glob (* ? [...], «*» берёт и «/»).
_PATH_FILTER = (
    "(:path = '' OR d.rel_path = :path OR substr(d.rel_path, 1, length(:path) + 1) = :path || '/' "
    "OR d.rel_path GLOB :path)"
)


def _clean_path(path: str) -> str:
    """Приводит path к виду rel_path; абсолютный путь и «..» — ошибка."""
    clean = path.strip().replace("\\", "/")
    if clean.startswith("/") or re.match(r"[A-Za-z]:", clean) or ".." in clean.split("/"):
        raise ValueError("path задаётся относительно каталога --dump, без ведущего «/» и «..»")
    return clean.removeprefix("./").rstrip("/")


def _is_template_xml(abs_path: str) -> bool:
    """`.../Templates/<Макет>/Ext/Template.xml` или `CommonTemplates/<Макет>/Ext/Template.xml`."""
    parts = abs_path.replace("\\", "/").split("/")
    return len(parts) >= 4 and parts[-1] == "Template.xml" and parts[-4] in ("Templates", "CommonTemplates")


def _compile_user_regex(pattern: str) -> regex.Pattern[str]:
    """Компилирует пользовательский regex с ограничениями против ReDoS.

    Отклоняет слишком длинные шаблоны и вложенные кванторы (`(a+)+`,
    `(\\w*)*`), на которых backtracking растёт экспоненциально. Остаточный
    риск закрывают timeout поиска (модуль regex) и ограничение длины строки в _search_line_by_line.
    """
    if len(pattern) > MAX_REGEX_LENGTH:
        raise ValueError(
            f"regex too long: {len(pattern)} chars (max {MAX_REGEX_LENGTH})"
        )
    if _NESTED_QUANTIFIER_RE.search(pattern):
        raise ValueError(
            "regex rejected: nested quantifier can cause catastrophic backtracking"
        )
    try:
        return regex.compile(pattern)
    except regex.error as exc:
        raise ValueError(f"invalid regex {pattern!r}: {exc}") from exc


def _yo(text: str) -> str:
    return text.replace("ё", "е").replace("Ё", "Е")


def _fold(text: str) -> str:
    """Единая свёртка для построчных сравнений: регистр и «ё» -> «е»."""
    return text.lower().replace("ё", "е")


def _spellings(token: str) -> list[str]:
    """Написания слова для FTS: unicode61 различает «е» и «ё», а индекс не перестраиваем.

    Само слово, вариант со всеми «е» и по одному варианту на каждую «ё».
    """
    if "е" not in token and "ё" not in token:
        return [token]
    base = token.replace("ё", "е")
    variants = [token, base]
    if len(base) <= 64:  # дальше вариантов было бы квадратично много текста
        variants += [base[:i] + "ё" + base[i + 1:] for i, ch in enumerate(base) if ch == "е"]
    return list(dict.fromkeys(variants))


def _fts_group(alternatives) -> str:
    quoted = [f'"{a}"' for a in alternatives]
    return quoted[0] if len(quoted) == 1 else "(" + " OR ".join(quoted) + ")"


def _words(tokens) -> list[tuple[str, re.Pattern[str]]]:
    """(слово, шаблон целого слова); границы — как у токенизатора FTS: «_» разделяет."""
    return [(t, re.compile(rf"(?<![^\W_]){re.escape(t)}(?![^\W_])")) for t in dict.fromkeys(tokens)]


def _token_position(line: str, word_groups: tuple, token_groups: tuple) -> int:
    """Позиция совпадения: сначала целые слова, потом подстроки; -1 — нет.

    Группы внутри каждого вида — по убыванию приоритета.
    """
    folded = _fold(line)
    for words in word_groups:
        found = [m.start() for _, p in words if (m := p.search(folded))]
        if found:
            return min(found)
    for tokens in token_groups:
        found = [p for p in (folded.find(t) for t in tokens) if p >= 0]
        if found:
            return min(found)
    return -1


def _regex_position(pattern: regex.Pattern[str], line: str) -> int:
    try:
        match = pattern.search(line[:MAX_REGEX_LINE], timeout=0.5)
    except TimeoutError:
        return -1
    return match.start() if match else -1


def _cap_line(line: str, position: int) -> str:
    """Окно MAX_CONTEXT_LINE символов, накрывающее position (-1 — с начала строки)."""
    if len(line) <= MAX_CONTEXT_LINE:
        return line
    start = max(0, min(position - MAX_CONTEXT_LINE // 5, len(line) - MAX_CONTEXT_LINE))
    end = start + MAX_CONTEXT_LINE
    head = f"…[обрезано {start} симв.]" if start else ""
    tail = f"…[обрезано {len(line) - end} симв.]" if end < len(line) else ""
    return head + line[start:end] + tail


def _extract_context(
    lines: list[str], idx: int, window: int = CONTEXT_WINDOW,
    locate: Callable[[str], int] | None = None,
    redact: Callable[[str], str] | None = None,
) -> str:
    """Строки вокруг idx; длинные обрезаются, locate даёт позицию совпадения в строке idx."""
    start = max(idx - window, 0)
    part = lines[start:idx + window + 1]
    if not any(len(line) > MAX_CONTEXT_LINE for line in part):
        return "\n".join(part)
    if redact is not None:
        part = redact("\n".join(part)).split("\n")
    return "\n".join(
        _cap_line(line, locate(line) if locate and start + i == idx else -1)
        for i, line in enumerate(part)
    )


def _best_word_line(lines: list[str], words: list[tuple[str, re.Pattern[str]]]) -> int:
    """Как _best_line, но считает только целые слова (0 — ни одного)."""
    best_line = 0
    best_score = 0
    for i, line in enumerate(lines if words else ()):
        ll = _fold(line)
        # Дешёвая проверка подстроки до regex: модули бывают на десятки тысяч строк.
        score = sum(1 for word, pattern in words if word in ll and pattern.search(ll))
        if score > best_score:
            best_score = score
            best_line = i + 1
    return best_line


def _best_line(lines: list[str], tokens: list[str]) -> int:
    """Строка с наибольшим числом различных токенов запроса (0 — нет совпадений).

    При равенстве выигрывает первое вхождение, как в Go-версии.
    """
    best_line = 0
    best_score = 0
    for i, line in enumerate(lines):
        ll = _fold(line)
        score = sum(1 for tok in tokens if tok in ll)
        if score > best_score:
            best_score = score
            best_line = i + 1
    return best_line


def _first_line_with_any(lines: list[str], tokens: list[str]) -> int:
    for i, line in enumerate(lines):
        ll = _fold(line)
        if any(tok in ll for tok in tokens):
            return i + 1
    return 0
