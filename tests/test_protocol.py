"""Контракты SDK 2: схемы, все prompts, ошибки и реальный stdio-процесс."""

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from mcp import Client, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

import mcp_baf
from mcp_baf import __version__
from mcp_baf.access import TOOL_METHODS
from mcp_baf.client import OneCClient
from mcp_baf.config import Config
from mcp_baf.server import EXPECTED_EXTENSION_VERSION, create_server


@pytest.fixture(autouse=True)
def _join_background_threads():
    """Не пропускаем фоновые daemon-потоки за границу теста (issue #56).

    create_server поднимает потоки-строители DumpIndex/HelpIndex, которые
    держат нативные SQLite-объекты; пережив teardown asyncio.run, они
    могли дотронуться до уже уничтоженного состояния на следующем тесте —
    ровно так выглядел сегфолт в CI. Ждём их завершения явно, а поток,
    который не завершился за общий дедлайн, — это настоящий leak: он
    обязан уронить тест, а не пройти молча.
    """
    before = set(threading.enumerate())
    yield
    deadline = time.monotonic() + 15  # общий дедлайн на все потоки теста
    for t in threading.enumerate():
        if t in before or t is threading.current_thread():
            continue
        t.join(timeout=max(deadline - time.monotonic(), 0.1))
    wedged = sorted(
        t.name
        for t in threading.enumerate()
        if t not in before
        and t is not threading.current_thread()
        and t.is_alive()
    )
    if wedged:
        pytest.fail(
            "background threads outlived the test after the 15s join "
            "deadline (leaked builders can segfault later tests, issue #56): "
            + ", ".join(wedged)
        )


@pytest.mark.parametrize('mode', ['auto', 'legacy'])
@pytest.mark.parametrize('local_options', [False, True])
def test_tool_schemas_prompts_and_expected_errors(tmp_path, monkeypatch, mode, local_options, caplog):
    def handler(request):
        if request.url.path == '/version':
            return httpx.Response(200, json={'version': EXPECTED_EXTENSION_VERSION})
        if request.url.path == '/capabilities':
            return httpx.Response(200, json={'methods': list(TOOL_METHODS.values())})
        return httpx.Response(403, json={'error': 'Нет прав на чтение объекта'})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr('mcp_baf.server.OneCClient', lambda config, **kw: OneCClient(config, transport, **kw))
    config = Config(base_url='http://test', cache_dir=str(tmp_path))
    if local_options:
        dump = tmp_path / 'dump'
        dump.mkdir()
        (dump / 'Module.bsl').write_text('Сообщить(1);', encoding='utf-8')
        config.dump_dir = str(dump)
        config.help_dir = str(Path(__file__).parent / 'testdata')
    server = create_server(config)

    async def scenario():
        async with Client(server, mode=mode) as client:
            tools = (await client.list_tools()).tools
            assert len(tools) == (16 if local_options else 13)
            for tool in tools:
                assert tool.input_schema['type'] == 'object'
                assert tool.annotations.read_only_hint
                # Имена Python snake_case, wire-формат MCP остаётся camelCase.
                wire = tool.model_dump(by_alias=True, exclude_none=True)
                assert wire['inputSchema']['type'] == 'object'
                assert wire['annotations']['readOnlyHint'] is True
                assert 'title' not in tool.input_schema

            prompts = (await client.list_prompts()).prompts
            assert len(prompts) == 13
            for prompt in prompts:
                args = {arg.name: 'ТЕСТ' for arg in prompt.arguments or []}
                result = await client.get_prompt(prompt.name, args)
                assert len(result.messages) == 1
                assert result.messages[0].role == 'user'
                assert result.messages[0].content.text

            result = await client.call_tool('get_object_link', {'mode': 'make', 'ref': 'invalid', 'kind': 'Справочник.X'})
            assert result.is_error and 'GUID' in result.content[0].text
            result = await client.call_tool('get_object_link', {
                'mode': 'make', 'ref': '12345678-1234-5678-9abc-123456789abc', 'kind': 'Справочник.X',
            })
            assert result.is_error and 'Нет прав на чтение объекта' in result.content[0].text
            result = await client.call_tool('bsl_format', {'src': 'Если Истина Тогда'})
            assert result.is_error and 'Форматирование недоступно' in result.content[0].text

    asyncio.run(scenario())
    assert not [record for record in caplog.records if record.levelname == 'ERROR']


@pytest.mark.parametrize('mode', ['auto', 'legacy'])
def test_stdio_process_without_database(tmp_path, mode):
    # Закрытый loopback-порт: тест не требует базы, сети или учётных данных.
    # stdio_client отдаёт дочернему процессу урезанное окружение
    # (get_default_environment) без PYTHONPATH, поэтому без явного пина он
    # импортирует пакет, установленный в venv, а не дерево под тестом —
    # и server_info.version расходится с __version__ этого checkout.
    # Наследуем только безопасный whitelist: mcp_baf_* из окружения оболочки
    # (например DUMP_DIR) включили бы лишние инструменты и сломали бы изоляцию.
    src = str(Path(mcp_baf.__file__).resolve().parents[1])
    params = StdioServerParameters(
        command=sys.executable,
        args=['-m', 'mcp_baf', '--base', 'http://127.0.0.1:1', '--user', '', '--pass', '', '--cache-dir', str(tmp_path)],
        env={**get_default_environment(), 'PYTHONPATH': src},
    )

    async def scenario():
        with (tmp_path / 'stderr.log').open('w+', encoding='utf-8') as stderr:
            async with Client(stdio_client(params, errlog=stderr), mode=mode, read_timeout_seconds=10) as client:
                assert client.server_info.name == 'mcp-baf'
                assert client.server_info.version == __version__
                assert {t.name for t in (await client.list_tools()).tools} == {'bsl_syntax_help', 'bsl_analyze', 'bsl_format'}
                assert len((await client.list_prompts()).prompts) == 13
                result = await client.call_tool('bsl_format', {'src': 'Процедура Тест()\nСообщить(1);\nКонецПроцедуры'})
                assert not result.is_error and '    Сообщить(1);' in result.content[0].text
                result = await client.call_tool('execute_query', {'query': 'PRIVATE_QUERY'})
                assert result.is_error and 'capabilities' in result.content[0].text
            stderr.seek(0)
            assert stderr.read() == ''

    asyncio.run(scenario())
    events = [json.loads(line) for line in (tmp_path / 'audit.log').read_text().splitlines()]
    assert {'server.start', 'server.stop', 'tool.call', 'tool.error'} <= {event['event'] for event in events}
    assert 'PRIVATE_QUERY' not in json.dumps(events)

def _server(tmp_path, monkeypatch, methods):
    def handler(request):
        if request.url.path == '/version':
            return httpx.Response(200, json={'version': EXPECTED_EXTENSION_VERSION})
        if request.url.path == '/capabilities':
            return httpx.Response(200, json={'methods': methods})
        return httpx.Response(403, json={'error': 'x'})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr('mcp_baf.server.OneCClient', lambda config, **kw: OneCClient(config, transport, **kw))
    return create_server(Config(base_url='http://test', cache_dir=str(tmp_path)))


def test_discover_cache_hint_and_no_logging_capability(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch, list(TOOL_METHODS.values()))

    async def scenario():
        async with Client(server, mode='auto') as client:
            caps = client.server_capabilities.model_dump(by_alias=True, exclude_none=True)
            assert 'logging' not in caps
            result = await client.list_tools()
            wire = result.model_dump(by_alias=True, exclude_none=True)
            assert wire['ttlMs'] == 30_000 and wire['cacheScope'] == 'private'

    asyncio.run(scenario())


def test_tools_list_order_is_deterministic_and_filtered_stably(tmp_path, monkeypatch):
    async def names(methods):
        server = _server(tmp_path, monkeypatch, methods)
        async with Client(server) as client:
            first = [t.name for t in (await client.list_tools()).tools]
            assert first == [t.name for t in (await client.list_tools()).tools]
            return first

    full = asyncio.run(names(list(TOOL_METHODS.values())))
    part = asyncio.run(names(['query.POST', 'metadata.GET']))
    # Фильтр по правам сохраняет относительный порядок регистрации.
    assert part == [n for n in full if n in part]
    assert {'execute_query', 'get_metadata_tree'} <= set(part)


def test_discover_over_streamable_http(tmp_path, monkeypatch):
    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    server = _server(tmp_path, monkeypatch, list(TOOL_METHODS.values()))
    app = server.streamable_http_app(host='127.0.0.1')

    async def scenario():
        async with app.router.lifespan_context(app):
            http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url='http://127.0.0.1:8000')
            async with http, Client(streamable_http_client('http://127.0.0.1:8000/mcp', http_client=http), mode='auto') as client:
                assert client.server_info.name == 'mcp-baf'
                wire = (await client.list_tools()).model_dump(by_alias=True, exclude_none=True)
                assert wire['ttlMs'] == 30_000 and len(wire['tools']) == 13

    asyncio.run(scenario())


@pytest.mark.parametrize('mode', ['auto', 'legacy'])
def test_unknown_argument_is_an_error_over_protocol(tmp_path, monkeypatch, mode):
    server = _server(tmp_path, monkeypatch, list(TOOL_METHODS.values()))

    async def scenario():
        async with Client(server, mode=mode) as client:
            result = await client.call_tool('bsl_format', {'src': 'Сообщить(1);', 'scr': 'x'})
            assert result.is_error and "'scr' (возможно: src)" in result.content[0].text
            result = await client.call_tool('bsl_format', {'src': 'Сообщить(1);'})
            assert not result.is_error

    asyncio.run(scenario())


def test_search_code_typo_category_is_rejected(tmp_path, monkeypatch):
    dump = tmp_path / 'dump'
    dump.mkdir()
    (dump / 'Module.bsl').write_text('Сообщить(1);', encoding='utf-8')
    monkeypatch.setattr('mcp_baf.server.OneCClient', lambda config, **kw: OneCClient(
        config, httpx.MockTransport(lambda r: httpx.Response(200, json={'version': EXPECTED_EXTENSION_VERSION})), **kw))
    server = create_server(Config(base_url='http://test', cache_dir=str(tmp_path), dump_dir=str(dump)))

    async def scenario():
        async with Client(server) as client:
            result = await client.call_tool('search_code', {'query': 'x', 'typo_category': 'Документ'})
            text = result.content[0].text
            assert result.is_error and "'typo_category' (возможно: category" in text
            assert 'Документ' not in text

    asyncio.run(scenario())
