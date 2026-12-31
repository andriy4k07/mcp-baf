"""ExtraActualParameters, IncorrectUseOfStrTemplate, StringIndexAccess, UnusedTempTableField."""

import asyncio

import pytest
from mcp.server.mcpserver import MCPServer

from mcp_baf_audit import AuditLog
from mcp_baf.bsl_native import analyze
from mcp_baf.tools import bsl_analysis


def hits(src, code, **kwargs):
    return [(d['line'], d['column']) for d in analyze(src, **kwargs) if d['code'] == code]


PAIR = 'Процедура ПоказатьПару(Первый, Второй = 0)\nКонецПроцедуры\n'


def extra(call, prefix=PAIR):
    return hits(prefix + call, 'ExtraActualParameters')


def test_extra_parameters_issue_example():
    src = ('Процедура Проверить()\n    ПоказатьПару(1);\n    ПоказатьПару(1, 2);\n    ПоказатьПару(1, 2, 3);\n'
           'КонецПроцедуры\n\nПроцедура ПоказатьПару(Первый, Второй)\n    Сообщить(Первый + Второй);\nКонецПроцедуры')
    found = [d for d in analyze(src) if d['code'] == 'ExtraActualParameters']
    assert [(d['line'], d['column'], d['level']) for d in found] == [(4, 24, 'error')]
    assert 'допустимо 2, передано 3' in found[0]['message']


@pytest.mark.parametrize('call, column', [
    ('ПоказатьПару(,,);', 16),
    ('ПоказатьПару(1, 2,);', 19),
    ('А = ПоказатьПару(1, "а,б", "в");', 28),
])
def test_extra_parameters_positions(call, column):
    assert extra(call) == [(3, column)]


@pytest.mark.parametrize('call', [
    'ПоказатьПару();',
    'ПоказатьПару(,);',
    'ПоказатьПару(1,);',
    'ПоказатьПару(Макс(1, 2, 3), "а,б,в");',
    'Объект.ПоказатьПару(1, 2, 3);',
    'Неизвестный(1, 2, 3);',
    '#Если Сервер Тогда\nПоказатьПару(1, 2, 3);\n#КонецЕсли',
    '#Если Ложь Тогда\nПоказатьПару(1, 2, 3);\n#КонецЕсли',
])
def test_extra_parameters_silent_calls(call):
    assert extra(call) == []


def test_extra_parameters_counts_arguments_of_zero_parameter_method():
    declaration = 'Процедура Ф()\nКонецПроцедуры\n'
    assert extra('Ф();', declaration) == []
    assert extra('Ф(,);', declaration) == [(3, 3)]


def test_extra_parameters_silent_for_ambiguous_declaration():
    assert extra('Ф(1, 2);', 'Процедура Ф()\nКонецПроцедуры\nПроцедура Ф(А)\nКонецПроцедуры\n') == []
    assert extra('Ф(1);', '#Если Сервер Тогда\nПроцедура Ф()\nКонецПроцедуры\n#КонецЕсли\n') == []


def template(call):
    return len(hits(call, 'IncorrectUseOfStrTemplate'))


@pytest.mark.parametrize('call', [
    'А = СтрШаблон("%1 и %2", 1);',
    'А = СтрШаблон("%1", 1, 2);',
    'А = StrTemplate("%2", 1);',
    'А = СтрШаблон("%(1)0 %10", 1);',
    'А = СтрШаблон("100%%1", 1);',
    'А = СтрШаблон("а\n|%1 ""%2""", 1);',
    'А = СтрШаблон("без маркеров", 1);',
])
def test_str_template_reports(call):
    assert template(call) == 1


@pytest.mark.parametrize('call', [
    'А = СтрШаблон("%1 %3", 1, 2, 3);',
    'А = СтрШаблон("%1 100% %%", 1);',
    'А = СтрШаблон("%1%2%3%4%5%6%7%8%9%10", 1, 2, 3, 4, 5, 6, 7, 8, 9, 10);',
    'А = СтрШаблон("%1", 1, );',
    'А = СтрШаблон("%1 %2", , 2);',
    'А = СтрШаблон("%1" + "%2", 1);',
    'А = СтрШаблон(Шаблон, 1);',
    'А = СтрШаблон(НСтр("ru = \'%1\'"));',
    'А = СтрШаблон("а\n// %2\n|%1", 1);',
    'А = Объект.СтрШаблон("%1");',
    'Функция СтрШаблон(А)\nВозврат А;\nКонецФункции\nА = СтрШаблон("%1");',
])
def test_str_template_silent(call):
    assert template(call) == 0


def index(src, elements=('Номер', 'Имя с пробелом')):
    return hits(src, 'StringIndexAccess', form_elements=list(elements))


@pytest.mark.parametrize('src', [
    'Элементы["Номер"].Видимость = Ложь;',
    'Items["номер"].Visible = False;',
    'ЭтаФорма.Элементы["Номер"].Видимость = Ложь;',
    'ThisObject.Items["Номер"].Visible = False;',
    'А = Элементы["Номер"];',
    'Процедура А(Элементы)\nКонецПроцедуры\nПроцедура Б()\nЭлементы["Номер"].Видимость = Ложь;\nКонецПроцедуры',
])
def test_string_index_reports(src):
    assert len(index(src)) == 1


@pytest.mark.parametrize('src', [
    'Элементы.Номер.Видимость = Ложь;',
    'Элементы[ИмяЭлемента].Видимость = Ложь;',
    'Элементы["Номер" + "1"].Видимость = Ложь;',
    'Элементы[0].Видимость = Ложь;',
    'Элементы["Дата"].Видимость = Ложь;',
    'Элементы["Имя с пробелом"].Видимость = Ложь;',
    'Объект.Элементы["Номер"] = 1;',
    'Форма.ЭтаФорма.Элементы["Номер"] = 1;',
    'Процедура А(Элементы)\nЭлементы["Номер"] = 1;\nКонецПроцедуры',
    'Процедура А()\nПерем Б, Элементы;\nЭлементы["Номер"] = 1;\nКонецПроцедуры',
    'Процедура А()\nЭлементы = Новый Соответствие;\nЭлементы["Номер"] = 1;\nКонецПроцедуры',
    '#Если Ложь Тогда\nЭлементы["Номер"].Видимость = Ложь;\n#КонецЕсли',
])
def test_string_index_silent(src):
    assert index(src) == []


def test_string_index_silent_without_context():
    assert hits('Элементы["Номер"].Видимость = Ложь;', 'StringIndexAccess') == []


def temp(src):
    return hits(src, 'UnusedTempTableField', diagnostic_codes=['UnusedTempTableField'])


NEW = 'Запрос = Новый Запрос;\n'


def query(text):
    return NEW + 'Запрос.Текст =\n"' + text.replace('"', '""').replace('\n', '\n|') + '";\nЗапрос.Выполнить();'


ISSUE = ('Запрос = Новый Запрос;\nЗапрос.Текст =\n"ВЫБРАТЬ Н.Ссылка КАК Ключ, Н.Код КАК Код\n'
         '|ПОМЕСТИТЬ Т ИЗ Справочник.Номенклатура КАК Н;\n|ВЫБРАТЬ Т.Ключ ИЗ Т КАК Т";\nЗапрос.Выполнить();')
HEAD = 'ВЫБРАТЬ Н.Ссылка КАК Ключ, Н.Код\nПОМЕСТИТЬ Т ИЗ Справочник.Номенклатура КАК Н;\n'


def test_temp_field_issue_example_is_off_by_default():
    assert temp(ISSUE) == [(3, 39)]
    assert hits(ISSUE, 'UnusedTempTableField') == []
    assert temp(ISSUE.replace('КАК Т"', 'КАК Т ГДЕ Т.Код = &Код"')) == []


@pytest.mark.parametrize('src', [
    query(HEAD + 'ВЫБРАТЬ Т.Ключ ИЗ Т КАК Т'),
    query(HEAD + 'ВЫБРАТЬ Д.Ключ ИЗ Т КАК Д // Д.Код'),
    query(HEAD + 'ВЫБРАТЬ Т.Ключ КАК Код ИЗ Т;\nУНИЧТОЖИТЬ Т'),
    query(HEAD + 'ВЫБРАТЬ С.Ссылка ИЗ Справочник.С КАК С ГДЕ С.Ссылка В (ВЫБРАТЬ Д.Ключ ИЗ Т КАК Д)'),
    query(HEAD.replace('Н;', 'Н\nОБЪЕДИНИТЬ ВСЕ ВЫБРАТЬ М.Ссылка, М.Артикул ИЗ Справочник.М КАК М;')
          + 'ВЫБРАТЬ Т.Ключ ИЗ Т'),
    query(HEAD.replace('Н.Код', 'Н.Код Код') + 'ВЫБРАТЬ Т.Ключ ИЗ Т'),
    query(HEAD.replace('Н;', 'Н ИНДЕКСИРОВАТЬ ПО Ключ;') + 'ВЫБРАТЬ Т.Ключ ИЗ Т'),
    'Запрос = Новый Запрос("' + HEAD + 'ВЫБРАТЬ Т.Ключ ИЗ Т");'.replace('\n', ' '),
    NEW + 'Запрос.Текст = "' + HEAD.replace('\n', ' ') + '"\n+ "ВЫБРАТЬ Т.Ключ ИЗ Т";',
])
def test_temp_field_reports(src):
    src = src.replace('Запрос("' + HEAD, 'Запрос("' + HEAD.replace('\n', ' '))
    assert len(temp(src)) == 1


@pytest.mark.parametrize('src', [
    query(HEAD + 'ВЫБРАТЬ Т.Ключ, Т.Код ИЗ Т'),
    query(HEAD + 'ВЫБРАТЬ Ссылка ИЗ Справочник.С'),
    query(HEAD + 'ВЫБРАТЬ * ИЗ Т'),
    query(HEAD.replace('Н;', 'Н ИНДЕКСИРОВАТЬ ПО Код;') + 'ВЫБРАТЬ Т.Ключ ИЗ Т'),
    query(HEAD.replace('Н;', 'Н УПОРЯДОЧИТЬ ПО Н.Код;') + 'ВЫБРАТЬ Т.Ключ ИЗ Т'),
    query(HEAD + 'ВЫБРАТЬ Т.* ИЗ Т'),
    query(HEAD + 'ВЫБРАТЬ Ключ, Код ИЗ Т'),
    query(HEAD + 'ВЫБРАТЬ Т.Ключ ИЗ Т {ГДЕ Т.Ключ}'),
    query(HEAD + 'ВЫБРАТЬ Т.Ключ ИЗ Т ИТОГИ ПО Код'),
    query(HEAD.replace('ВЫБРАТЬ', 'ВЫБРАТЬ РАЗЛИЧНЫЕ') + 'ВЫБРАТЬ Т.Ключ ИЗ Т'),
    query(HEAD.replace('Н;', 'Н ОБЪЕДИНИТЬ ВЫБРАТЬ М.А, М.Б ИЗ С КАК М;') + 'ВЫБРАТЬ Т.Ключ ИЗ Т'),
    'Запрос.МенеджерВременныхТаблиц = М;\n' + query(HEAD + 'ВЫБРАТЬ Т.Ключ ИЗ Т'),
    query(HEAD + 'ВЫБРАТЬ Т.Ключ ИЗ Т') + '\nЗапрос.Текст = Запрос.Текст + Хвост;',
    NEW + 'Запрос.Текст = "' + HEAD.replace('\n', ' ') + 'ВЫБРАТЬ Т.Ключ ИЗ Т" + Хвост;',
    'Процедура Ф(Запрос)\n' + query(HEAD + 'ВЫБРАТЬ Т.Ключ ИЗ Т')[len(NEW):] + '\nКонецПроцедуры',
])
def test_temp_field_silent(src):
    assert temp(src) == []


def test_tool_passes_context_and_audits_only_count(tmp_path):
    mcp = MCPServer('test')
    bsl_analysis.register(mcp, AuditLog(str(tmp_path), service='test'))
    result = asyncio.run(mcp.call_tool('bsl_analyze', {
        'src': 'Элементы["СекретноеПоле"].Видимость = Ложь;', 'levels': ['information'],
        'form_elements': ['СекретноеПоле']}))
    assert 'StringIndexAccess' in result.content[0].text
    log = ''.join(p.read_text(encoding='utf-8') for p in tmp_path.iterdir() if p.is_file())
    assert 'form_elements_count' in log and 'СекретноеПоле' not in log
