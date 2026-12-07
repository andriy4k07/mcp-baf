"""Контракты read-only инструментов: валидация, форматирование, аудит."""

import asyncio
import json

import httpx
import pytest
from mcp.server.mcpserver import MCPServer

from mcp_baf_audit import AuditLog, set_trace_id
from mcp_baf.client import OneCClient
from mcp_baf.config import Config
from mcp_baf.tools import objects

GUID = '12345678-1234-5678-9abc-123456789abc'
KIND = 'Справочник.Контрагенты'
LINK = 'e1cib/data/' + KIND + '?ref=9abc123456789abc5678123412345678'


def setup_tools(tmp_path, result, status=200):
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(status, json=result)
    audit = AuditLog(str(tmp_path))
    client = OneCClient(Config(base_url='http://test'), httpx.MockTransport(handler), audit=audit)
    server = MCPServer('test')
    objects.register(server, client, audit)
    return server, client, requests


def call(server, name, **arguments):
    return asyncio.run(server.call_tool(name, arguments)).content[0].text


def events(tmp_path):
    return [json.loads(line) for line in (tmp_path / 'audit.log').read_text().splitlines()]


def test_references_body_grouping_and_privacy(tmp_path):
    set_trace_id(None)
    server, client, requests = setup_tools(tmp_path, dict(
        hits=[dict(found_in_meta='Документ.Продажа', found_in_object='PRIVATE_RESULT', path='Товары.Контрагент', match_kind='tabular_section')],
        timeout_exceeded=True, truncated=False, skipped_names=[dict(name='Справочник.X', reason='Нет прав')],
    ))
    text = call(server, 'find_object_references', ref=GUID, ref_kind=KIND)
    assert 'Документ.Продажа (1)' in text
    assert 'Поиск неполный' in text and 'Нет прав' in text
    assert requests[0].url.path == '/refs'
    body = json.loads(requests[0].content)
    assert body == dict(ref=GUID, ref_kind=KIND, scope=objects.DEFAULT_SCOPE, limit_hits=200, limit_per_meta=20, timeout_budget_sec=30)
    audit = events(tmp_path)
    assert 'PRIVATE_RESULT' not in json.dumps(audit)
    assert len([e for e in audit if e['event'] == 'one_c.http']) == 1
    http = next(e for e in audit if e['event'] == 'one_c.http')
    tool = next(e for e in audit if e['event'] == 'tool.call')
    assert http['trace_id'] == tool['trace_id']
    asyncio.run(client.aclose())


@pytest.mark.parametrize('arguments', [
    dict(ref='not-a-guid', ref_kind=KIND),
    dict(ref=GUID, ref_kind='Документ.X;УДАЛИТЬ'),
    dict(ref=GUID, ref_kind='РегистрСведений.X'),
    dict(ref=GUID, ref_kind='Перечисление.X'),
    dict(ref=GUID, ref_kind=KIND, scope=[]),
    dict(ref=GUID, ref_kind=KIND, scope=['unknown']),
    dict(ref=GUID, ref_kind=KIND, limit_hits=1001),
    dict(ref=GUID, ref_kind=KIND, limit_per_meta=0),
    dict(ref=GUID, ref_kind=KIND, timeout_budget_sec=121),
])
def test_references_invalid_input_no_http(tmp_path, arguments):
    server, client, requests = setup_tools(tmp_path, {})
    with pytest.raises(Exception):
        call(server, 'find_object_references', **arguments)
    assert requests == []
    asyncio.run(client.aclose())


def test_link_roundtrip_and_escaped_presentation(tmp_path):
    server, client, requests = setup_tools(tmp_path, dict(found=True, kind=KIND, ref=GUID, presentation='[PRIVATE_NAME]', link=LINK))
    text = call(server, 'get_object_link', mode='make', ref=GUID, kind=KIND)
    assert '[\\[PRIVATE_NAME\\]](' in text and GUID in text
    assert objects.parse_link(LINK) == (KIND, GUID)
    assert objects.parse_link('https://host/base/#' + LINK) == (KIND, GUID)
    call(server, 'get_object_link', mode='resolve', link=LINK)
    assert json.loads(requests[-1].content) == dict(mode='resolve', ref=GUID, kind=KIND)
    assert 'PRIVATE_NAME' not in json.dumps(events(tmp_path))
    asyncio.run(client.aclose())


@pytest.mark.parametrize('link', [
    'javascript:alert(1)', 'https://host/path', LINK + '&ref=other',
    LINK + '&index=1', LINK.replace('Контрагенты', 'X;DELETE'),
    'e1cib/data/Документ.X?ref=00000000000000000000000000000000',
])
def test_bogus_link_rejected(link):
    with pytest.raises(ValueError):
        objects.parse_link(link)


@pytest.mark.parametrize('link', ['e1cib/data/' + KIND, 'e1cib/data/' + KIND + '?', 'e1cib/data/' + KIND + '?ref'])
def test_link_without_ref_gives_friendly_error(link):
    with pytest.raises(ValueError, match='ровно один параметр ref'):
        objects.parse_link(link)


def test_object_link_tolerates_null_link(tmp_path):
    server, client, _ = setup_tools(tmp_path, dict(found=True, kind=KIND, ref=GUID, presentation=None, link=None))
    with pytest.raises(Exception, match='неподдерживаемую'):
        call(server, 'get_object_link', mode='make', ref=GUID, kind=KIND)
    asyncio.run(client.aclose())


def test_missing_object_and_service_error(tmp_path):
    server, client, _ = setup_tools(tmp_path, dict(found=False))
    assert 'не найден' in call(server, 'get_object_link', mode='make', ref=GUID, kind=KIND)
    asyncio.run(client.aclose())
    server, client, _ = setup_tools(tmp_path, dict(error='Нет прав'), status=403)
    with pytest.raises(Exception, match='Нет прав'):
        call(server, 'get_object_link', mode='make', ref=GUID, kind=KIND)
    asyncio.run(client.aclose())


def test_rights_unavailable_is_not_false(tmp_path):
    server, client, requests = setup_tools(tmp_path, dict(
        rights=[dict(right='Чтение', subject='Test', allowed=None)],
        notes=['Проверка за ролью недоступна'],
    ))
    text = call(server, 'get_metadata_rights', metadata_object='Документ.Продажа', roles=['Test'])
    assert 'проверка недоступна' in text and 'RLS' in text
    assert '| нет |' not in text
    assert json.loads(requests[0].content)['roles'] == ['Test']
    asyncio.run(client.aclose())


def test_rights_admin_refusal_no_false_table(tmp_path):
    server, client, _ = setup_tools(tmp_path, dict(error='Требует административных прав'), status=403)
    with pytest.raises(Exception, match='административных'):
        call(server, 'get_metadata_rights', metadata_object='Документ.Продажа', user_name='Other')
    asyncio.run(client.aclose())


@pytest.mark.parametrize('kind', ['Catalog', 'Справочник'])
def test_rights_accept_english_and_russian_type_names(tmp_path, kind):
    # /object и /form принимают английский тип, /metadata-rights раньше — только
    # русский. Теперь оба семейства говорят на одном языке.
    server, client, requests = setup_tools(tmp_path, dict(rights=[], notes=[]))
    text = call(server, 'get_metadata_rights', metadata_object=f'{kind}.Номенклатура')
    assert 'Права метаданных' in text
    assert json.loads(requests[0].content)['metadata_object'] == f'{kind}.Номенклатура'
    asyncio.run(client.aclose())


def test_rights_reject_unknown_type_before_http(tmp_path):
    server, client, requests = setup_tools(tmp_path, {})
    with pytest.raises(Exception, match='неизвестный тип'):
        call(server, 'get_metadata_rights', metadata_object='Foo.Номенклатура')
    assert requests == []
    asyncio.run(client.aclose())


def test_mask_pii_in_references_and_link(tmp_path):
    hit = dict(found_in_meta='Документ.Продажа', found_in_object='Иванов +380501234567', path='П', match_kind='k')
    assert '+380501234567' in objects.format_references(dict(hits=[hit]))
    text = objects.format_references(dict(hits=[hit]), mask_pii=True)
    assert '380501234567' not in text and 'PII:' in text
    server, client, _ = setup_tools(tmp_path, dict(found=True, kind=KIND, ref=GUID, presentation='Иванов a@ex.com', link=LINK))
    objects.register(server := MCPServer('t'), client, AuditLog(str(tmp_path)), True)
    out = call(server, 'get_object_link', mode='make', ref=GUID, kind=KIND)
    assert 'a@ex.com' not in out and 'PII:' in out
    asyncio.run(client.aclose())


def test_rights_kinds_match_bsl_metadata_map():
    # Английские ключи BSL-мапы НайтиМетаданныеПоТипуИИмени = английская часть
    # Python-набора; иначе тип проходит клиент и падает в 1С (или наоборот).
    import re
    from pathlib import Path
    module = (Path(objects.__file__).parents[1] / "extension_src/HTTPServices/MCPService/Ext/Module.bsl")
    source = module.read_text(encoding="utf-8-sig")
    body = re.search(r"Функция НайтиМетаданныеПоТипуИИмени\(.*?КонецФункции", source, re.S).group(0)
    bsl_keys = set(re.findall(r'Соответствие\.Вставить\("([A-Za-z]+)"', body))
    aliases = re.search(r"Функция КаноническийТипМетаданных\(.*?КонецФункции", source, re.S).group(0)
    ru = set(re.findall(r'Псевдонимы\.Вставить\("([^"]+)"', aliases))
    english = {k for k in objects.METADATA_RIGHTS_KINDS if k.isascii()}
    assert english == bsl_keys
    assert objects.METADATA_RIGHTS_KINDS - english == ru


def test_references_incomplete_names_the_limit():
    text = objects.format_references(dict(hits=[], truncated=True, limit_reasons=["limit_per_meta", "timeout_budget_sec"]))
    assert "limit_per_meta" in text and "timeout_budget_sec" in text and "limit_hits" not in text


def test_rights_as_user_preview_shows_rls_and_roles(tmp_path):
    server, client, requests = setup_tools(tmp_path, dict(
        rights=[dict(right='Чтение', subject='Ivanov', allowed=True, rls=True),
                dict(right='Проведение', subject='Ivanov', allowed=False, rls=None)],
        notes=['Предпросмотр по API прав платформы'], user_roles=['Продавець', 'Менеджер'],
    ))
    text = call(server, 'get_metadata_rights', metadata_object='Документ.Продажа', user_name='Ivanov')
    assert '| Право | Пользователь / роль | Доступ | RLS |' in text
    assert '| Чтение | Ivanov | да | есть ограничение |' in text
    assert '| Проведение | Ivanov | нет | неизвестно |' in text
    assert '`Продавець`, `Менеджер`' in text and 'Предпросмотр' in text
    assert json.loads(requests[0].content)['user_name'] == 'Ivanov'
    asyncio.run(client.aclose())


def test_rights_without_user_has_no_rls_column(tmp_path):
    server, client, _ = setup_tools(tmp_path, dict(rights=[dict(right='Чтение', subject='Текущий', allowed=True)], notes=[]))
    text = call(server, 'get_metadata_rights', metadata_object='Документ.Продажа')
    assert 'RLS |' not in text and 'Роли пользователя' not in text
    asyncio.run(client.aclose())


def test_rights_unknown_user_404_no_table(tmp_path):
    server, client, _ = setup_tools(tmp_path, dict(error='Пользователь информационной базы не найден', code='user_not_found'), status=404)
    with pytest.raises(Exception, match='не найден'):
        call(server, 'get_metadata_rights', metadata_object='Документ.Продажа', user_name='Nobody')
    asyncio.run(client.aclose())


def test_rights_user_name_must_be_string(tmp_path):
    server, client, requests = setup_tools(tmp_path, dict(rights=[], notes=[]))
    with pytest.raises(Exception):
        call(server, 'get_metadata_rights', metadata_object='Документ.Продажа', user_name=5)
    assert not requests
    asyncio.run(client.aclose())


NFD_NAME = 'Майстерня'.replace('й', 'й')


def test_nfd_kind_is_normalized_and_sent_as_nfc(tmp_path):
    import unicodedata
    from mcp_baf.tools.common import validate_metadata_name, validate_metadata_type
    assert NFD_NAME != 'Майстерня'
    assert validate_metadata_name(NFD_NAME, 'name') == 'Майстерня'
    assert validate_metadata_type('Справочник', {'Справочник'}) == 'Справочник'
    assert objects.validate_kind('Справочник.' + NFD_NAME) == 'Справочник.Майстерня'
    server, client, requests = setup_tools(tmp_path, dict(hits=[], timeout_exceeded=False, truncated=False, skipped_names=[]))
    call(server, 'find_object_references', ref=GUID, ref_kind='Справочник.' + NFD_NAME)
    sent = json.loads(requests[0].content)['ref_kind']
    assert sent == unicodedata.normalize('NFC', sent) == 'Справочник.Майстерня'


@pytest.mark.parametrize("name", ["Catalog", "Довідник", "Справочник"])
def test_kind_aliases_canonicalize_per_validator(name):
    from mcp_baf.dumpindex.modulenames import OBJECT_TYPE_TO_DUMP_DIR
    from mcp_baf.tools.common import validate_metadata_type
    assert validate_metadata_type(name, OBJECT_TYPE_TO_DUMP_DIR) == "Catalog"
    assert objects.validate_kind(f"{name}.Товары") == "Справочник.Товары"


@pytest.mark.parametrize("name,expected", [
    ("Довідники", "Справочники"), ("Catalogs", "Справочники"), ("Отчёты", "Отчеты"),
    ("Звіти", "Отчеты"), ("РегістриВідомостей", "РегистрыСведений"), ("Foo", "Foo"),
])
def test_tree_filter_aliases(name, expected):
    from mcp_baf.tools.common import canonical_kind
    assert canonical_kind(name, "ru_pl") == expected


def test_unknown_kind_still_rejected():
    from mcp_baf.dumpindex.modulenames import OBJECT_TYPE_TO_DUMP_DIR
    from mcp_baf.tools.common import validate_metadata_type
    with pytest.raises(ValueError):
        objects.validate_kind("Foo.Товары")
    with pytest.raises(ValueError):
        objects.validate_kind("Довідники.Товары")
    with pytest.raises(ValueError):
        validate_metadata_type("Catalogs", OBJECT_TYPE_TO_DUMP_DIR)
