"""Точка входа: mcp-baf --base <url> --user <user> --pass <password>."""

from __future__ import annotations

import hmac
import logging
import logging.handlers
import os
import sys

from mcp_baf_audit import default_cache_dir
from mcp_baf.fileperm import restrict_file
from mcp_baf.config import Config, ConfigError, load_config, parse_args

SERVER_LOG_NAME = "server.log"
SERVER_LOG_MAX_BYTES = 5 * (1 << 20)
SERVER_LOG_BACKUPS = 3


class _PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler, создающий и ротируемые файлы с правами 0600."""

    def _open(self):
        stream = super()._open()
        restrict_file(self.baseFilename)
        return stream


def _setup_logging(debug: bool, cache_dir: str) -> None:
    """Настраивает логирование.

    MCP-клиенты показывают каждую строку stderr как [error], поэтому туда
    попадает только ERROR и выше. Операционный журнал всегда пишется в
    server.log в кэш-каталоге (ротация по размеру, журнал переживает
    рестарты) на уровне INFO; --debug поднимает уровень до DEBUG и
    включает подробности httpx. Бизнес-аудит ведётся отдельно в audit.log
    через mcp-baf-audit.
    """
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if debug else logging.INFO)

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.ERROR)
    stderr_handler.setFormatter(
        logging.Formatter("%(levelname)s %(name)s %(message)s")
    )
    root.addHandler(stderr_handler)

    if not debug:
        # httpx дублирует наши строки клиента — оставляем только WARNING.
        for noisy in ("httpx", "httpcore", "httpx2", "httpcore2"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

    log_dir = cache_dir or default_cache_dir("mcp-baf")
    try:
        os.makedirs(log_dir, exist_ok=True)
        file_handler = _PrivateRotatingFileHandler(
            os.path.join(log_dir, SERVER_LOG_NAME),
            maxBytes=SERVER_LOG_MAX_BYTES,
            backupCount=SERVER_LOG_BACKUPS,
            encoding="utf-8",
        )
    except OSError:
        return  # не удалось создать лог-файл — остаёмся на ERROR-only stderr
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    root.addHandler(file_handler)


def _parse_dump_extensions(raw: str | None) -> "list[str] | str | None":
    """--dump-extensions: не задан — None (только основная конфигурация);
    без значения или «all» — "all"; иначе — проверенный список имён.

    Вызывается до установки, чтобы опечатка в именах не стоила полной установки.
    """
    if raw is None:
        return None
    if raw.strip().lower() == "all":
        return "all"
    from mcp_baf import installer

    names = [installer._safe_extension_name(s) for s in raw.split(",") if s.strip()]
    if not names:
        raise installer.InstallError("--dump-extensions: порожній список розширень")
    return names


def _run_dump(args, extensions: "list[str] | str | None", db_password: str | None = None) -> None:
    """Экспорт конфигурации после установки (mcp-baf --install ... --dump DIR)."""
    from mcp_baf import installer

    try:
        summary = installer.dump(
            db_path=args.install,
            out_dir=args.dump,
            extensions=extensions,
            server_mode=args.server,
            platform_exe=args.platform,
            db_user=args.db_user,
            db_password=args.db_password if db_password is None else db_password,
            platform_version=args.platform_version,
        )
    except installer.InstallError as exc:
        print(f"Dump error: {exc}", file=sys.stderr)
        sys.exit(1)
    failed = sorted(n for n, err in summary["extensions"].items() if err)
    if failed:
        print(f"Export completed with failed extensions: {', '.join(failed)}",
              file=sys.stderr)
        sys.exit(1)
    print(f"Configuration exported to {args.dump}")


def _run_install(args) -> None:
    """Режим --install: не зависит от серверной конфигурации и PII."""
    from mcp_baf import installer

    # При перенаправлении вывода Windows даёт stdout в cp1252: кириллица
    # (имена расширений, пути, лог DESIGNER) иначе роняет уже после установки.
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.stderr.reconfigure(errors="backslashreplace")
    try:
        dump_extensions = _parse_dump_extensions(args.dump_extensions)
    except installer.InstallError as exc:
        print(f"Dump error: {exc}", file=sys.stderr)
        sys.exit(1)
    # Пароль разрешается один раз: install и dump получают готовое значение.
    try:
        db_password = installer.resolve_db_password(args.db_password)
    except installer.InstallError as exc:
        print(f"Installation error: {exc}", file=sys.stderr)
        sys.exit(1)
    print("Installing MCP extension into 1C database...")
    try:
        installer.install(
            db_path=args.install,
            server_mode=args.server,
            platform_exe=args.platform,
            db_user=args.db_user,
            db_password=db_password,
            platform_version=args.platform_version,
            lang=args.lang,
        )
    except installer.InstallError as exc:
        print(f"Installation error: {exc}", file=sys.stderr)
        sys.exit(1)
    print("Extension installed successfully.")
    if args.techlog_dir:
        try:
            installer.install_logcfg(
                args.platform or installer.find_platform(), args.techlog_dir)
        except (installer.InstallError, OSError) as exc:
            # Расширение уже установлено: logcfg — необязательный шаг.
            print(f"logcfg.xml step skipped: {exc}", file=sys.stderr)
    if args.dump:
        _run_dump(args, dump_extensions, db_password)


def main() -> None:
    # Кэш, индексы и журналы (включая ротированный audit.log из mcp-baf-audit)
    # создаются только для владельца: 0600/0700. На Windows права задаёт ACL.
    os.umask(0o077)
    args = parse_args()
    if args.dump_extensions is not None and not (args.install and args.dump):
        print("--dump-extensions requires --install and --dump", file=sys.stderr)
        sys.exit(1)

    if args.install:
        _run_install(args)
        return
    from mcp_baf import service

    if args.stop:
        sys.exit(service.stop(args.cache_dir))
    if args.status:
        sys.exit(service.status(args.cache_dir))
    if args.logs:
        sys.exit(service.logs(args.logs, args.cache_dir))
    if args.uninstall_service:
        sys.exit(service.uninstall_service())
    try:
        config = load_config(args)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(1)
    if args.install_service:
        sys.exit(service.install_service(
            sys.argv[1:], config.cache_dir or os.environ.get("mcp_baf_CACHE_DIR")
            or service.default_service_data_dir()))
    _setup_logging(config.debug, config.cache_dir)

    # Подсистема ПДн (issue #53): стабильный ключ токенов в кэш-каталоге
    # (файл pii.key создаётся при старте с --mask-pii; mcp_baf_PII_KEY старше файла)
    # и пользовательские маркеры колонок из mcp_baf_PII_COLUMN_MARKERS /
    # --pii-column-markers. --rotate-pii-key — одноразовая ротация ключа.
    # Некорректный mcp_baf_PII_KEY — отказ запуска (configure_pii валидирует
    # env сразу; в тексте только ожидаемая длина, не значение ключа).
    from mcp_baf import pii

    try:
        pii.configure_pii(
            cache_dir=config.cache_dir or default_cache_dir("mcp-baf"),
            extra_column_markers=pii.split_marker_list(config.pii_column_markers),
            rotate=config.rotate_pii_key,
            enabled=config.mask_pii,
        )
    except (ValueError, OSError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(1)
    if config.rotate_pii_key:
        logging.getLogger(__name__).info("PII: ключ токенов заменён (--rotate-pii-key)")

    # Установка расширения, --help и --version не зависят от API MCP SDK.
    from mcp_baf.server import create_server

    server = create_server(config)
    if config.transport == "stdio":
        server.run(transport="stdio")
    else:
        tls = _resolve_tls(config) if config.transport == "https" else None
        _run_http(server, config, tls)


class _BearerAuthASGI:
    """ASGI-слой перед streamable-http: статический bearer-токен на каждый запрос."""

    def __init__(self, app, token: str) -> None:
        self._app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        values = [v for n, v in scope.get("headers") or [] if n == b"authorization"]
        # Несколько Authorization не принимаем: неясно, какому доверять.
        if len(values) != 1 or not hmac.compare_digest(values[0], self._expected):
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                            (b"www-authenticate", b"Bearer")],
            })
            await send({"type": "http.response.body", "body": b"unauthorized"})
            return
        # SDK сверяет владельца MCP-сессии через scope["user"]
        # (GHSA-jpw9-pfvf-9f58); без него проверка не срабатывает.
        from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
        from mcp.server.auth.provider import AccessToken

        scope["user"] = AuthenticatedUser(
            AccessToken(token=values[0].decode("latin-1"), client_id="mcp-baf", scopes=[])
        )
        await self._app(scope, receive, send)


def _resolve_tls(config: Config) -> tuple[str, str]:
    """(cert, key) для https: явные файлы или самоподписанный CA в <cache_dir>/tls/."""
    if config.tls_cert:
        return config.tls_cert, config.tls_key
    from mcp_baf.tls import ensure_self_signed, self_signed_hosts

    directory = os.path.join(config.cache_dir or default_cache_dir("mcp-baf"), "tls")
    hosts = self_signed_hosts(
        config.http_host,
        *(h for h in config.http_allowed_hosts.split(",")),
    )
    ca, cert, key = ensure_self_signed(directory, hosts)
    logging.getLogger(__name__).warning(
        "https: собственный сертификат не задан — самоподписанный CA %s", ca
    )
    return cert, key


def _default_host_names(config: Config) -> list[str]:
    """Хости, які сервер приймає за замовчуванням.

    localhost/loopback + bind-хост + hostname контейнера/хоста: цього досить
    для локального запуску, `docker compose` (`mcp-baf:8001`) і публікації порту.
    """
    import socket

    names = ["localhost", "127.0.0.1", "[::1]"]
    if config.http_host not in ("", "0.0.0.0", "::"):
        bind_host = config.http_host
        # Host-заголовок для IPv6 приходить у дужках: [::1]:8001.
        if ":" in bind_host and not bind_host.startswith("["):
            bind_host = f"[{bind_host}]"
        if bind_host not in names:
            names.append(bind_host)
    try:
        hostname = socket.gethostname()
    except OSError:  # pragma: no cover — екзотичне оточення без hostname
        hostname = ""
    if hostname and hostname not in names:
        names.append(hostname)
    return names


_LOOPBACK_BINDS = ('127.0.0.1', '::1', 'localhost')


def _is_loopback_bind(host: str) -> bool:
    """True для loopback-bind: уся петля 127.0.0.0/8, ::1 і `localhost`.

    Рядкового набору мало: 127.0.0.2..127.255.255.254 теж loopback, і bind на
    них — такий самий локальний запуск, як 127.0.0.1. `ipaddress` розбирає
    адресу, рядкове порівняння лишається для імен і некоректних значень.
    """
    import ipaddress

    # `--http-host [::1]` — людина пише адресу в дужках, як у URL/Host-заголовку.
    # `ipaddress` такої форми не розбирає (ValueError), тож нормалізуємо заздалегідь.
    host = host.strip().strip("[]")
    if host in _LOOPBACK_BINDS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:  # не адреса (ім'я хоста) — не loopback
        return False


def _origins(scheme: str, parsed: list[tuple[str, str | None]], config: Config) -> list[str]:
    """Origin-значення для `allowed_origins`.

    SDK 2.3.0 порівнює Origin точно або по тому самому шаблону `:*`, що й Host
    (`_validate_origin` повторює цикл `_validate_host`). Шаблоном не
    користуємось: Origin з портом — рівно `scheme://host:port`; без порту —
    реальний порт сервіса (`config.http_port`), а для 80/443 ще й варіант без
    порту, бо браузер його не пише (шаблон `:*` вимагає порт і його не покриє).
    """
    from mcp_baf.tls import host_header, host_name

    port = str(config.http_port)
    origins: list[str] = []
    for name, explicit_port in parsed:
        if explicit_port:
            origins.append(f"{scheme}://{host_header(name, explicit_port)}")
        else:
            origins.append(f"{scheme}://{host_header(name, port)}")
            if config.http_port in (80, 443):
                origins.append(f"{scheme}://{host_name(name)}")
    return list(dict.fromkeys(origins))


def _http_security(config: Config, scheme: str):
    """Захист від DNS-rebinding: увімкнений за замовчуванням.

    Явний `--http-allowed-hosts` вмикає її завжди. Без нього захист
    увімкнений лише при loopback-bind (уся петля 127.0.0.0/8, ::1, localhost):
    там працює браузерний DNS-rebinding, набір за замовчуванням —
    `_default_host_names` плюс голий Host і шаблони `:*`. При bind 0.0.0.0
    (контейнер, server-to-server за ім'ям сервісу) без явного списку вона
    вимкнена, як і було. Вимкнення примусово — `--disable-dns-rebinding` /
    `mcp_baf_HTTP_DISABLE_DNS_REBINDING=1`.
    """
    from mcp.server.transport_security import TransportSecuritySettings
    from mcp_baf.tls import host_header, host_name, split_host_port

    if not config.dns_rebinding_protection:
        logging.getLogger(__name__).warning(
            "DNS-rebinding protection disabled (mcp_baf_HTTP_DISABLE_DNS_REBINDING)"
        )
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)

    explicit = [h.strip() for h in config.http_allowed_hosts.split(",") if h.strip()]
    if not explicit and not _is_loopback_bind(config.http_host):
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    if explicit:
        # SDK 2.3.0 сверяет Host точно или по шаблону `host:*` (без него запрос
        # с реальным `Host: mcp-baf:18001` получает 421). Элемент без порта
        # получает ОБА варианта: голый `Host: mcp-baf` (reverse-proxy на 443
        # отдаёт заголовок без порта) и `mcp-baf:*` (любой реальный порт).
        # Явный порт остаётся точным.
        parsed = [split_host_port(h) for h in explicit]
        hosts: list[str] = []
        for name, explicit_port in parsed:
            if explicit_port:
                hosts.append(host_header(name, explicit_port))
            else:
                hosts.append(host_name(name))
                hosts.append(host_header(name, None))
        hosts = list(dict.fromkeys(hosts))
        origins = _origins(scheme, parsed, config)
    else:
        names = _default_host_names(config)
        hosts = []
        for n in names:
            # Голый Host (прокси на 443), реальный порт сервиса и любой порт.
            hosts += [n, f"{n}:{config.http_port}", f"{n}:*"]
        origins = _origins(scheme, [(n, None) for n in names], config)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


def _run_http(server, config: Config, tls: tuple[str, str] | None) -> None:
    """streamable-http (uvicorn) за bearer-слоем; TLS, если передан tls."""
    import asyncio

    import anyio
    import uvicorn

    from mcp_baf import service

    app = _BearerAuthASGI(
        server.streamable_http_app(
            host=config.http_host,
            transport_security=_http_security(
                config, "https" if tls else "http"
            ),
        ),
        config.http_token,
    )

    srv = uvicorn.Server(uvicorn.Config(
        app,
        host=config.http_host,
        port=config.http_port,
        log_level="info",
        ssl_certfile=tls[0] if tls else None,
        ssl_keyfile=tls[1] if tls else None,
    ))
    cache_dir = service.resolve_cache_dir(config.cache_dir)
    background = False

    def go_background() -> None:
        nonlocal background
        background = True
        srv.should_exit = True

    async def serve() -> None:
        await srv.serve()

    service.write_pid(cache_dir)
    service.start_key_listener(go_background)
    try:
        anyio.run(serve)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass  # Ctrl+C: uvicorn уже остановился штатно
    finally:
        service.remove_pid(cache_dir)
    if background:
        child = service.spawn_detached(cache_dir)
        print(f"Сервер працює у фоні, PID {service.wait_child_pid(cache_dir, child.pid)}\n"
              f"Журнал: {os.path.join(cache_dir, service.CONSOLE_LOG_NAME)}\n"
              # Явный каталог: без него --stop нашёл бы каталог службы, а не эту копию.
              f'Зупинити: mcp-baf --stop --cache-dir "{cache_dir}"')


if __name__ == "__main__":
    main()
