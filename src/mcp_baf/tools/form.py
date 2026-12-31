"""Инструмент get_form_structure: структура управляемой формы объекта.

HTTP-endpoint 1С в серверном контексте не отдаёт состав элементов и
обработчики формы (нет доступа к ФормаКлиентскогоПриложения) — от него
приходят только имя и заголовок. Полная структура (элементы, команды,
обработчики) берётся из Form.xml локальной dump-выгрузки, когда сервер
запущен с флагом --dump.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any
from urllib.parse import quote

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from mcp_baf_audit import AuditWriter
from mcp_baf.client import OneCClient, OneCError
from mcp_baf.dumpindex import formparser
from mcp_baf.dumpindex.modulenames import OBJECT_TYPE_TO_DUMP_DIR, nfc
from mcp_baf.pii import MASKING_NOTE, mask_pii_text
from mcp_baf.dumpindex.modulenames import nfc
from mcp_baf.tools.common import (
    canonical_kind, escape_pipe, object_path_segments, traced_text, truncate_output,
    validate_metadata_name,
)

logger = logging.getLogger(__name__)


def register(
    mcp: MCPServer, client: OneCClient, audit: AuditWriter, dump_dir: str = "",
    mask_pii: bool = False,
) -> None:
    @mcp.tool(
        name="get_form_structure",
        title="Структура формы объекта",
        description=(
            "Получить структуру управляемой формы объекта 1С: элементы интерфейса, команды, "
            "кнопки и обработчики событий. "
            "Используй когда нужно понять как выглядит форма документа, справочника или обработки. "
            "ВАЖНО: HTTP-endpoint 1С в серверном контексте не отдаёт состав элементов и "
            "обработчики формы - для полной структуры запусти сервер с флагом --dump "
            "(выгрузка конфигурации в файлы), тогда состав элементов, команды и обработчики "
            "берутся из Form.xml. Без --dump возвращаются только имя и заголовок формы. "
            + MASKING_NOTE
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def get_form_structure(
        object_type: Annotated[str, Field(
            description="Тип объекта: Document, Catalog, DataProcessor, Report и т.д. (принимаются и русские/украинские: Справочник, Довідник)"
        )],
        object_name: Annotated[str, Field(description="Имя объекта метаданных")],
        form_name: Annotated[str, Field(description=(
            "Имя формы (если не указано - возвращается первая найденная форма). "
            "Неизвестное имя формы — ошибка, а не подмена основной формой"
        ))] = "",
    ) -> str:
        if not object_type or not object_name:
            raise ValueError("object_type and object_name are required")
        object_name = nfc(object_name)
        object_type = canonical_kind(object_type, "en")  # Довідник/Справочник -> Catalog

        async def run() -> str:
            form: dict[str, Any] = {}
            http_error: Exception | None = None
            dump_note = ""
            if object_type == "CommonForm":
                # Общие формы HTTP-сервис не отдаёт: только из dump.
                validate_metadata_name(object_name, "object_name")
                if not dump_dir:
                    raise ValueError("object_type=CommonForm доступен только при запуске с --dump")
                http_error = OneCError("общие формы читаются только из dump")
            else:
                # Оба сегмента подставляются в URL: белый список типов + имя по регексу.
                url_type, url_name = object_path_segments(
                    object_type, object_name, OBJECT_TYPE_TO_DUMP_DIR
                )
                # HTTP-endpoint отдаёт имя и заголовок формы (синоним из конфигурации).
                # form_name уходит query-параметром form: без него 1С молча отдавала
                # основную форму, и клиент получал структуру не той формы.
                endpoint = f"/form/{url_type}/{url_name}"
                if form_name:
                    endpoint += f"?form={quote(form_name, safe='')}"
                try:
                    form = await client.get(endpoint)
                except OneCError as exc:
                    http_error = explain_404(exc, form_name, bool(dump_dir)) or exc

            if dump_dir:
                try:
                    dump_form = await asyncio.to_thread(
                        form_from_dump,
                        dump_dir, object_type, object_name, form_name,
                    )
                except Exception as dump_error:  # noqa: BLE001
                    if http_error is not None:
                        # Оба источника упали — возвращаем комбинированную ошибку,
                        # чтобы было видно, почему показать нечего.
                        raise OneCError(
                            f"не удалось получить структуру формы: из 1С — {http_error}; "
                            f"из dump — {dump_error}"
                        ) from http_error
                    # HTTP дал хотя бы имя и заголовок, но обогащение из dump
                    # не сработало — логируем, чтобы пользователь заметил.
                    logger.warning(
                        "Form dump enrichment failed: object=%s.%s form=%s error=%s",
                        object_type, object_name, form_name, dump_error,
                    )
                    # Без пометки пустой состав элементов выглядит как «у формы их нет».
                    dump_note = (
                        f"\n\n> Структура из dump недоступна: {dump_error}"
                    )
                else:
                    merge_dump_into_form(form, dump_form)
            elif http_error is not None:
                raise OneCError(
                    f"не удалось получить структуру формы из 1С: {http_error}"
                ) from http_error

            return truncate_output(
                format_form_structure(form, mask_pii=mask_pii) + dump_note
            )

        return await traced_text(
            audit, "get_form_structure", run,
            args={
                "object_type": object_type,
                "object_name": object_name,
                "form_name": form_name,
            },
        )


def explain_404(exc: OneCError, form_name: str, has_dump: bool) -> OneCError | None:
    """Понятная причина 404 расширения: объект или форма. Для других ошибок — None.

    Различаем только по тексту ответа расширения («Object not found» / «Form not
    found»): client.py пропускает эти фразы и при --mask-pii.
    """
    text = str(exc)
    if "returned status 404" not in text:
        return None
    dump_hint = "" if has_dump else ". Форму можно прочитать из выгрузки: запустите сервер с --dump."
    if "Object not found" in text:
        return OneCError(
            "объект не найден в 1С: проверьте object_type и object_name "
            "(ответ 1С: Object not found)"
        )
    if "Form not found" in text:
        if form_name:
            return OneCError(
                f"форма «{form_name}» не найдена у объекта: проверьте form_name "
                f"(ответ 1С: Form not found){dump_hint}"
            )
        return OneCError(
            "у объекта нет основной формы: укажите form_name одной из его форм "
            f"(ответ 1С: Form not found){dump_hint}"
        )
    return None


def form_from_dump(
    dump_dir: str, object_type: str, object_name: str, form_name: str
) -> dict[str, Any]:
    """Загружает структуру формы из Form.xml dump-выгрузки."""
    # Ключи find_form_files — NFC; NFD-имя из запроса нормализуется так же.
    form_name = nfc(form_name)
    form_files = formparser.find_form_files(dump_dir, object_type, object_name)
    if not form_files:
        raise OneCError(f"в dump нет форм для {object_type}.{object_name}")

    if form_name:
        if form_name not in form_files:
            available = ", ".join(sorted(form_files))
            raise OneCError(
                f"форма «{form_name}» не найдена в dump (доступны: {available})"
            )
        selected = form_name
    else:
        # Первая форма по алфавиту — детерминированный результат.
        selected = min(form_files)

    info = formparser.parse_form_xml(form_files[selected])
    return convert_dump_form(selected, info)


def convert_dump_form(form_name: str, info: formparser.FormInfo) -> dict[str, Any]:
    """Преобразует разобранный Form.xml к формату HTTP-ответа 1С."""
    return {
        "name": form_name,
        "title": info.title,
        "elements": [
            {
                "name": e.name,
                "type": formparser.display_type(e.type),
                "title": e.title,
                "dataPath": e.data_path,
                "table": e.table,
                "events": [
                    {"event": ev.event, "handler": ev.handler} for ev in e.events
                ],
            }
            for e in info.elements
        ],
        "commands": [
            {"name": c.name, "action": c.action, "actions": c.actions, "call_types": c.call_types}
            for c in info.commands
        ],
        "handlers": [
            {"event": h.event, "handler": h.handler} for h in info.handlers
        ],
    }


def merge_dump_into_form(form: dict[str, Any], dump_form: dict[str, Any]) -> None:
    """Дополняет HTTP-ответ данными из dump.

    HTTP всегда отдаёт основную форму объекта, а dump — выбранную (form_name
    или первую по алфавиту). Если формы разные, имя и заголовок берутся из dump,
    иначе шапка и элементы описывали бы разные формы. Совпадающие имя и синоним
    остаются из HTTP. Элементы/команды/обработчики всегда берутся из dump,
    потому что HTTP их не отдаёт вовсе.
    """
    if nfc(form.get("name") or "") != dump_form["name"]:
        form["name"] = dump_form["name"]
        form["title"] = dump_form["title"]
    elif not form.get("title"):
        form["title"] = dump_form["title"]
    for key in ("elements", "commands", "handlers"):
        if dump_form[key]:
            form[key] = dump_form[key]
    # dump прочитан успешно: пустой список из Form.xml — это «нет элементов»,
    # а не «платформа не дала доступ». Флаг HTTP-недоступности снимаем.
    form["elements_available"] = True
    form["commands_available"] = True
    form.pop("elements_reason", None)
    form.pop("commands_reason", None)


def format_form_structure(f: dict[str, Any], mask_pii: bool = False) -> str:
    """Форматирует структуру формы; при mask_pii свободный текст маскируется.

    Заголовки, пути к данным и обработчики берутся из Form.xml — там могут
    оказаться телефоны/email из настроек формы, поэтому при --mask-pii они
    проходят ту же regex-маскировку, что и журнал регистрации.
    """
    def cell(value: Any) -> str:
        text = mask_pii_text(value) if mask_pii else str(value or "")
        return escape_pipe(text)

    lines = [f"# Форма: {cell(f.get('name'))}"]
    if f.get("title"):
        lines.append(f"**Заголовок:** {cell(f['title'])}")
    lines.append("")

    # Порожній список без позначки читається як «у форми немає елементів».
    # 1С у серверному контексті віддає елементи/команди лише за наявності доступу.
    unavailable = []
    if f.get("elements_available") is False:
        unavailable.append("элементы")
    if f.get("commands_available") is False:
        unavailable.append("команды")
    if unavailable:
        lines.append(
            "> Состав формы (" + " и ".join(unavailable) + ") недоступен из HTTP-сервиса 1С: "
            "пустой список не значит «их нет». Полная структура — с флагом `--dump`."
        )
        lines.append("")

    elements = f.get("elements") or []
    if elements:
        lines.append("## Элементы формы")
        lines.append("")
        # Колонка «Таблица» — только если в форме есть колонки таблиц: формы без таблиц
        # выводятся как прежде.
        with_table = any(e.get("table") for e in elements)
        headers = ["Имя", "Тип", "Заголовок", "Путь к данным"]
        if with_table:
            headers.append("Таблица")
        lines.append("| " + " | ".join(headers) + " |")
        lines.append("|" + "|".join("-" * (len(h) + 2) for h in headers) + "|")
        for e in elements:
            cells = [
                cell(e.get("name")),
                cell(e.get("type")),
                cell(e.get("title")),
                cell(e.get("dataPath")),
            ]
            if with_table:
                cells.append(cell(e.get("table")))
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")

        # События уровня элементов выводятся только если они вообще есть —
        # у большинства элементов формы их нет.
        element_events = [
            (e.get("name", ""), ev)
            for e in elements
            for ev in e.get("events") or []
        ]
        if element_events:
            lines.append("### События элементов")
            lines.append("")
            for name, ev in element_events:
                lines.append(
                    f"- **{cell(name)}** (`{cell(ev.get('event'))}`) → "
                    f"{cell(ev.get('handler'))}()"
                )
            lines.append("")

    commands = f.get("commands") or []
    if commands:
        lines.append("## Команды формы")
        lines.append("")
        for c in commands:
            acts = c.get("actions") or []
            if len(acts) > 1:
                # callType показываем только при нескольких действиях: он отличает их друг от друга.
                types = c.get("call_types") or [""] * len(acts)
                text = "; ".join(
                    f"{a} ({t})" if t else a for a, t in zip(acts, types)
                )
            else:
                text = c.get("action")
            lines.append(
                f"- **{cell(c.get('name'))}** → {cell(text)}"
            )
        lines.append("")

    handlers = f.get("handlers") or []
    if handlers:
        lines.append("## Обработчики событий")
        lines.append("")
        for h in handlers:
            lines.append(
                f"- **{cell(h.get('event'))}** → {cell(h.get('handler'))}()"
            )
        lines.append("")

    return "\n".join(lines) + "\n"
