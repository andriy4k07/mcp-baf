"""Сборка MCP-сервера: создание MCPServer и регистрация инструментов."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.caching import CacheHint
from mcp.server.mcpserver import MCPServer

from mcp_baf_audit import AuditLog, default_cache_dir
from mcp_baf import __version__, prompts
from mcp_baf.client import OneCClient
from mcp_baf.access import AccessMCP
from mcp_baf.helpindex import HelpIndex
from mcp_baf.config import Config
from mcp_baf.fileperm import ensure_private_file
from mcp_baf.dumpindex import DumpIndex
from mcp_baf.tools import (
    bsl_help,
    configuration_info,
    eventlog,
    form,
    metadata,
    object_structure,
    query,
    search_code,
    validate_query,
    objects,
    platform_help,
    bsl_analysis,
)

logger = logging.getLogger(__name__)

# Версия расширения 1С, с которой совместим этот сервер.
EXPECTED_EXTENSION_VERSION = "0.7.6"

_INSTRUCTIONS = (
    "MCP-сервер для ЧТЕНИЯ базы 1С:Предприятие (BAF) через HTTP-сервис: "
    "метаданные, запросы, полнотекстовый поиск по коду, журнал регистрации, "
    "справка платформы и локальный анализ BSL. Записи в базу нет. "
    "HTTP-инструменты доступны только в пределах прав пользователя; "
    "для проверки прав требуется расширение 0.7.6 с /capabilities.\n"
    "Порядок работы с незнакомой базой: get_configuration_info (что за "
    "конфигурация) -> get_metadata_tree (какие объекты есть) -> "
    "get_object_structure (точные имена реквизитов/табличных частей) -> "
    "validate_query -> execute_query. Имена объектов и полей бери из этих "
    "инструментов, не угадывай.\n"
    "Вопрос о данных, структуре или коде базы — сначала вызови инструмент, "
    "не отвечай по памяти. Каждый новый запрос проверь validate_query до "
    "execute_query. Ключевые слова запроса — русские: ГДЕ, ПО (в соединении), "
    "ПОДОБНО (не ПОДОБЕН, не НА) либо целиком английские, без смешения. "
    "Пустой результат перепроверь: тип параметра, период, фильтр.\n"
    "Код конфигурации ищи через search_code (требует запуска с --dump; "
    "mode=subscriptions — подписки на события по источнику Тип.Имя); "
    "синтаксис встроенных функций BSL — bsl_syntax_help; структура форм — "
    "get_form_structure (полная тоже требует --dump); ошибки и действия "
    "пользователей — get_event_log. Ссылки на объект ищи через "
    "find_object_references; навигация — get_object_link; права — "
    "get_metadata_rights (без анализа RLS). При --help-dir доступны "
    "search_platform_help и get_platform_element. bsl_analyze и bsl_format "
    "встроены в Python: базовые проверки фрагмента и отступы, без полного "
    "контекста конфигурации; src — текст кода, файлы не изменяются."
)


async def _check_extension_version(client: OneCClient, audit: AuditLog) -> None:
    """Сверяет версию расширения 1С с ожидаемой.

    Если /version недоступен (нет связи, старое расширение), проверка
    пропускается с предупреждением в лог и аудит.
    """
    try:
        # Первый запрос после простоя поднимает сеанс 1С (~15 с).
        info = await asyncio.wait_for(client.get("/version"), timeout=15)
    except Exception as exc:  # noqa: BLE001 — любая ошибка означает «пропустить»
        logger.warning("Extension version check skipped: %s: %s", type(exc).__name__, exc)
        audit.write(
            "server.version_check_skipped",
            level="warning", reason=type(exc).__name__, error=str(exc)[:300],
        )
        return
    version = info.get("version", "") if isinstance(info, dict) else ""
    if version != EXPECTED_EXTENSION_VERSION:
        logger.error(
            "Extension version mismatch: got %s, expected %s. "
            'Update: mcp-baf --install "path\\to\\db"',
            version, EXPECTED_EXTENSION_VERSION,
        )
        audit.write(
            "extension_version_mismatch",
            got=version, expected=EXPECTED_EXTENSION_VERSION,
        )


def create_server(config: Config) -> MCPServer:
    # audit.log библиотека создаёт лениво; заранее 0600 и chmod существующего файла.
    # mcp-baf-audit>=0.2.2 создаёт новые файлы (в т.ч. после ротации) с 0600 сам,
    # но существующий журнал с широкими правами не меняет.
    ensure_private_file(os.path.join(config.cache_dir or default_cache_dir("mcp-baf"), "audit.log"))
    audit = AuditLog(
        config.cache_dir, config.audit_max_size_mib, config.audit_archives,
        service="mcp-baf",
    )
    # Клиент получает audit → каждый вызов 1С оставляет событие one_c.http,
    # наследующее trace_id текущего инструмента (см. tools.common.traced_text).
    client = OneCClient(config, audit=audit)

    # Индекс строится в фоновом потоке — сервер стартует, не дожидаясь его.
    index = None
    help_index = HelpIndex(
        config.help_dir, config.cache_dir, config.reindex,
        embed_url=config.embed_url, rerank_url=config.rerank_url,
        embed_model=config.embed_model, rerank_model=config.rerank_model,
    ) if config.help_dir else None
    if config.dump_dir:
        index = DumpIndex(
            config.dump_dir,
            cache_dir=config.cache_dir,
            reindex=config.reindex,
            show_progress=config.show_progress,
            embed_url=config.embed_url,
            embed_model=config.embed_model,
            rerank_url=config.rerank_url,
            rerank_model=config.rerank_model,
        )

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[None]:
        # Пароль в аудит не попадает — только адрес и имя пользователя.
        audit.write(
            "server_start",
            version=__version__, base_url=config.base_url, user=config.user,
        )
        version_check = asyncio.create_task(
            _check_extension_version(client, audit)
        )
        try:
            yield
        finally:
            version_check.cancel()
            await client.aclose()
            if index is not None:
                # close() ждёт поток-строителя индекса (join с таймаутом),
                # чтобы не закрыть SQLite-соединение посреди sqlite3_step
                # (issue #56) — выносим из event loop, как и help_index.
                await asyncio.to_thread(index.close)
            if help_index is not None:
                await asyncio.to_thread(help_index.close)
            audit.write("server_stop")

    mcp = AccessMCP(
        name="mcp-baf",
        version=__version__,
        access_client=client,
        audit=audit,
        techlog_offline=bool(config.techlog_dir),
        instructions=_INSTRUCTIONS,
        lifespan=lifespan,
        # Подсказка клиентам (2026-07-28): список зависит от прав пользователя 1С
        # (private) и от кэша /capabilities на 30 с (см. access.py).
        cache_hints={"tools/list": CacheHint(ttl_ms=30_000, scope="private")},
    )

    # Стабильный порядок регистрации; локальные инструменты не требуют базы.
    metadata.register(mcp, client, audit, config.dump_dir)
    object_structure.register(mcp, client, audit, config.dump_dir)
    query.register(mcp, client, audit, config.mask_pii)
    if index is not None:
        search_code.register(mcp, index, audit, config.mask_pii)
    # dump-директория позволяет form-инструменту обогащать ответ из Form.xml.
    form.register(mcp, client, audit, config.dump_dir, config.mask_pii)
    validate_query.register(mcp, client, audit)
    eventlog.register(mcp, client, audit, config.mask_pii, config.techlog_dir)
    configuration_info.register(mcp, client, audit)
    bsl_help.register(mcp, audit)
    objects.register(mcp, client, audit, config.mask_pii)
    if help_index is not None:
        platform_help.register(mcp, help_index, audit)
    bsl_analysis.register(mcp, audit, help_index)
    prompts.register(mcp)

    # Схемы инструментов чистятся в AccessMCP.list_tools (публичный метод SDK,
    # источник payload tools/list); приватные атрибуты _tool_manager здесь
    # не трогаются.
    return mcp
