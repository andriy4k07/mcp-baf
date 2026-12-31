"""Общие помощники для MCP-инструментов."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Awaitable, Callable, Collection
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from mcp.server.mcpserver.exceptions import ToolError
from mcp_baf_audit import AuditWriter, get_trace_id, new_trace_id, set_trace_id

from mcp_baf.client import OneCError
from mcp_baf.dumpindex.modulenames import nfc

# Ожидаемые отказы: их текст — подсказка агенту. SDK 2 отдаёт клиенту текст
# только ToolError, всё остальное (баги) остаётся скрытым и идёт в server.log.
# RuntimeError — состояние локальных индексов («строится», «недоступен»).
CLIENT_VISIBLE_ERRORS = (ValueError, PermissionError, RuntimeError, OneCError)


async def traced_text(
    audit: AuditWriter,
    tool: str,
    call: Callable[[], Awaitable[str]],
    *,
    args: dict[str, Any] | None = None,
) -> str:
    """Выполняет инструмент со сквозным аудитом и возвращает его текст как есть.

    Аналог mcp_baf_audit.traced, но для инструментов mcp-baf, которые
    возвращают готовый markdown, а не dict: текст НЕ оборачивается в JSON.
    Каждый вызов оставляет событие tool.call (tool, args, ok, duration_ms)
    либо tool.error с текстом исключения.

    trace_id фиксируется в начале (унаследованный из contextvar или новый,
    никогда не null) и записывается в события инструмента; вложенные события
    того же контекста (one_c.http из клиента) наследуют его через contextvar.
    Сбой аудита не ломает инструмент.
    """
    trace_id = get_trace_id() or new_trace_id()
    set_trace_id(trace_id)

    start = time.monotonic()
    try:
        result = await call()
    except Exception as exc:
        audit.write(
            "tool_error",
            level="error", trace_id=trace_id,
            tool=tool, args=args or {}, error=str(exc),
            duration_ms=int((time.monotonic() - start) * 1000),
        )
        if isinstance(exc, CLIENT_VISIBLE_ERRORS):
            raise ToolError(str(exc)) from exc
        raise

    audit.write(
        "tool_call",
        trace_id=trace_id,
        tool=tool, args=args or {}, ok=True,
        duration_ms=int((time.monotonic() - start) * 1000),
    )
    return result


def clamp_limit(value: int, default: int, maximum: int) -> int:
    """Нормализует пользовательский limit к диапазону [default, maximum]."""
    if value <= 0:
        return default
    return min(value, maximum)


# Имя объекта метаданных 1С: буква или подчёркивание, затем буквы/цифры/подчёркивания.
METADATA_NAME_RE = re.compile(r"^[^\W\d]\w*$", re.UNICODE)

# Потолок вывода инструментов: огромное дерево/структура не должно вытеснять
# из контекста агента всё остальное. Усечение всегда явно помечено в тексте.
MAX_TOOL_OUTPUT_CHARS = 60_000
# Одна ячейка таблицы (например, длинное текстовое поле): выше — обрезается с пометкой.
MAX_CELL_CHARS = 2000


# Единая таблица псевдонимов видов метаданных: en, ru, ua (ед.ч.), ru, ua, en (мн.ч.).
# Пустая строка — у вида нет такой формы. Инструменты принимают любой вариант и
# канонизируют его в ту форму, которую ждёт 1С (en / ru ед.ч. / ru мн.ч.).
_KIND_ROWS = """
Catalog Справочник Довідник Справочники Довідники Catalogs
Document Документ Документ Документы Документи Documents
Enum Перечисление Перелічення Перечисления Перелічення Enums
DataProcessor Обработка Обробка Обработки Обробки DataProcessors
Report Отчет Звіт Отчеты Звіти Reports
InformationRegister РегистрСведений РегістрВідомостей РегистрыСведений РегістриВідомостей InformationRegisters
AccumulationRegister РегистрНакопления РегістрНакопичення РегистрыНакопления РегістриНакопичення AccumulationRegisters
AccountingRegister РегистрБухгалтерии РегістрБухгалтерії РегистрыБухгалтерии РегістриБухгалтерії AccountingRegisters
CalculationRegister РегистрРасчета РегістрРозрахунку РегистрыРасчета РегістриРозрахунку CalculationRegisters
ChartOfAccounts ПланСчетов ПланРахунків ПланыСчетов ПланиРахунків ChartsOfAccounts
ChartOfCharacteristicTypes ПланВидовХарактеристик ПланВидівХарактеристик ПланыВидовХарактеристик ПланиВидівХарактеристик ChartsOfCharacteristicTypes
ChartOfCalculationTypes ПланВидовРасчета ПланВидівРозрахунку ПланыВидовРасчета ПланиВидівРозрахунку ChartsOfCalculationTypes
ExchangePlan ПланОбмена ПланОбміну ПланыОбмена ПланиОбміну ExchangePlans
BusinessProcess БизнесПроцесс БізнесПроцес БизнесПроцессы БізнесПроцеси BusinessProcesses
Task Задача Задача Задачи Задачі Tasks
Constant Константа Константа Константы Константи Constants
DocumentJournal ЖурналДокументов ЖурналДокументів ЖурналыДокументов ЖурналиДокументів DocumentJournals
- - - ОбщиеМодули ЗагальніМодулі CommonModules
- - - ОбщиеФормы ЗагальніФорми CommonForms
- - - ОбщиеКоманды ЗагальніКоманди CommonCommands
- - - Роли Ролі Roles
- - - Подсистемы Підсистеми Subsystems
ScheduledJob РегламентноеЗадание РегламентнеЗавдання РегламентныеЗадания РегламентніЗавдання ScheduledJobs
- - - WebСервисы WebСервіси WebServices
- - - HTTPСервисы HTTPСервіси HTTPServices
CommonAttribute ОбщийРеквизит ЗагальнийРеквізит ОбщиеРеквизиты ЗагальніРеквізити CommonAttributes
- - - ПараметрыСеанса ПараметриСеансу SessionParameters
- - - ПодпискиНаСобытия ПідпискиНаПодії EventSubscriptions
FunctionalOption ФункциональнаяОпция ФункціональнаОпція ФункциональныеОпции ФункціональніОпції FunctionalOptions
FunctionalOptionsParameter ПараметрФункциональныхОпций ПараметрФункціональнихОпцій ПараметрыФункциональныхОпций ПараметриФункціональнихОпцій FunctionalOptionsParameters
- - - ОпределяемыеТипы ВизначуваніТипи DefinedTypes
- - - ХранилищаНастроек СховищаНалаштувань SettingsStorages
- - - ОбщиеКартинки ЗагальніКартинки CommonPictures
- - - ПакетыXDTO ПакетиXDTO XDTOPackages
Sequence Последовательность Послідовність Последовательности Послідовності Sequences
- - - КритерииОтбора КритеріїВідбору FilterCriteria
- - - Стили Стилі Styles
- - - ЭлементыСтиля ЕлементиСтилю StyleItems
- - - Языки Мови Languages
- - - Интерфейсы Інтерфейси Interfaces
- - - WSСсылки WSПосилання WSReferences
- - - ВнешниеИсточникиДанных ЗовнішніДжерелаДаних ExternalDataSources
- - - Боты Боти Bots
- - - СервисыИнтеграции СервісиІнтеграції IntegrationServices
- - - WebSocketКлиенты WebSocketКлієнти WebSocketClients
"""


def _alias_key(s: str) -> str:
    return nfc(s).replace("ё", "е").replace("Ё", "Е")


# форма -> {ключ без ё: каноническое значение}; "en" и "ru" — единственное число.
_ALIASES: dict[str, dict[str, str]] = {"en": {}, "ru": {}, "ru_pl": {}}
for _line in _KIND_ROWS.strip().splitlines():
    _en, _ru, _ua, _ru_pl, _ua_pl, _en_pl = (x if x != "-" else "" for x in _line.split())
    for _name in (_en, _ru, _ua):
        if _name:
            _ALIASES["en"][_alias_key(_name)] = _en
            _ALIASES["ru"][_alias_key(_name)] = _ru
    for _name in (_ru_pl, _ua_pl, _en_pl):
        _ALIASES["ru_pl"][_alias_key(_name)] = _ru_pl


def canonical_kind(value: str, form: str) -> str:
    """Приводит вид метаданных (en/ru/ua, регистр значим, ё=е) к форме form: en, ru или ru_pl.

    Неизвестное значение возвращается как есть — его отклонит обычная проверка.
    """
    if not isinstance(value, str):
        return value
    return _ALIASES[form].get(_alias_key(value), nfc(value))


def validate_metadata_name(value: str, field: str) -> str:
    """Проверяет имя объекта метаданных перед подстановкой в URL/путь; возвращает NFC."""
    # NFD (вставка с macOS): «й» = и + U+0306, а \w комбинируемый знак не матчит.
    value = nfc(value) if isinstance(value, str) else value
    if not isinstance(value, str) or not METADATA_NAME_RE.fullmatch(value):
        raise ValueError(
            f"{field}: ожидается имя объекта метаданных — буква или подчёркивание, "
            "затем буквы, цифры и подчёркивания (без пробелов, точек и слэшей)"
        )
    return value


def validate_metadata_type(value: str, allowed: Collection[str]) -> str:
    """Проверяет тип объекта по белому списку; принимает en/ru/ua, возвращает английскую форму."""
    value = nfc(value) if isinstance(value, str) else value
    if isinstance(value, str) and value not in allowed:
        value = canonical_kind(value, "en")
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(
            "object_type: ожидается один из типов: " + ", ".join(sorted(allowed))
        )
    return value


def object_path_segments(
    object_type: str, object_name: str, allowed: Collection[str]
) -> tuple[str, str]:
    """Валидирует тип и имя объекта и возвращает percent-encoded URL-сегменты."""
    object_type = validate_metadata_type(object_type, allowed)
    object_name = validate_metadata_name(object_name, "object_name")
    return quote(object_type, safe=""), quote(object_name, safe="")


def truncate_output(text: str, limit: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    """Обрезает вывод по лимиту, сохраняя целые строки и явную пометку."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    newline = cut.rfind("\n")
    if newline > limit // 2:
        cut = cut[:newline]
    return (
        cut
        + "\n\n> Результат усечён: превышен лимит вывода "
        f"({limit} символов). Показана только часть — уточните запрос "
        "(filter/limit), чтобы получить полный список.\n"
    )


def escape_pipe(s: str) -> str:
    """Экранирует вертикальную черту и убирает переводы строк в markdown-таблицах."""
    # Сначала обратный слэш: иначе «\|» из данных превратится в экранированный слэш + голую черту.
    return re.sub(r"\r\n|\r|\n", " ", s).replace("\\", "\\\\").replace("|", "\\|")


def format_cell(v: Any) -> str:
    """Преобразует значение ячейки JSON-ответа в строку для markdown-таблицы."""
    if v is None:
        return ""
    if isinstance(v, bool):
        s = "true" if v else "false"
    elif isinstance(v, float):
        if not math.isfinite(v):
            s = str(v)
        elif v == int(v):
            s = str(int(v))
        else:
            # repr даёт кратчайшую точную запись; Decimal убирает экспоненту (1e-07).
            s = format(Decimal(repr(v)), "f")
    elif isinstance(v, str):
        s = v
    else:
        s = str(v)
    # Обрезка до экранирования: иначе можно разрезать «\|» и сломать таблицу.
    if len(s) > MAX_CELL_CHARS:
        s = s[:MAX_CELL_CHARS] + "…"
    return escape_pipe(s)
