"""https-транспорт: токен обязателен, plain http — двойной opt-in, TLS c генерируемым CA."""

import json
import os
import socket
import ssl
import subprocess
import sys
import time

import httpx
import pytest

from mcp_baf import config
from mcp_baf.tls import ensure_self_signed, self_signed_hosts


TOKEN = "tok-0123456789abcdef"


def _load(*argv):
    return config.load_config(config.parse_args(list(argv)))


def test_stdio_is_default_and_needs_no_token(monkeypatch):
    monkeypatch.delenv("mcp_baf_TRANSPORT", raising=False)
    assert _load().transport == "stdio"


@pytest.mark.parametrize("argv, message", [
    (["--transport", "http", "--http-token", TOKEN], "--allow-insecure-http"),
    (["--transport", "https"], "bearer token"),
    (["--transport", "https", "--http-token", TOKEN, "--tls-cert", "/c.pem"], "mcp_baf_TLS_KEY"),
])
def test_network_transport_guards(argv, message):
    with pytest.raises(config.ConfigError, match=message):
        _load(*argv)


@pytest.mark.parametrize("token", ["short-token", " " * 20, f" {TOKEN}"])
def test_weak_http_token_rejected(token):
    with pytest.raises(config.ConfigError, match="не коротший"):
        _load("--transport", "https", "--http-token", token)


def test_transport_options_from_env(monkeypatch):
    monkeypatch.setenv("mcp_baf_TRANSPORT", "http")
    monkeypatch.setenv("mcp_baf_ALLOW_INSECURE_HTTP", "1")
    monkeypatch.setenv("mcp_baf_HTTP_TOKEN", TOKEN)
    monkeypatch.setenv("mcp_baf_HTTP_PORT", "9100")
    cfg = _load()
    assert (cfg.transport, cfg.allow_insecure_http, cfg.http_token, cfg.http_port) == (
        "http", True, TOKEN, 9100)


def test_self_signed_ca_verifies_strictly(tmp_path):
    ca, cert, key = ensure_self_signed(str(tmp_path), self_signed_hosts("mcp-baf"))
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert, key)
    client_ctx = ssl.create_default_context(cafile=ca)
    client_ctx.verify_flags |= ssl.VERIFY_X509_STRICT  # дефолт Python 3.13+
    c_in, c_out, s_in, s_out = (ssl.MemoryBIO() for _ in range(4))
    client = client_ctx.wrap_bio(c_in, c_out, server_hostname="mcp-baf")
    server = server_ctx.wrap_bio(s_in, s_out, server_side=True)
    done = {"c": False, "s": False}
    for _ in range(10):
        for name, side, out, peer_in in (("c", client, c_out, s_in), ("s", server, s_out, c_in)):
            if not done[name]:
                try:
                    side.do_handshake()
                    done[name] = True
                except ssl.SSLWantReadError:
                    pass
            peer_in.write(out.read())
    assert all(done.values())


def test_self_signed_hosts_strips_ipv6_brackets_and_port():
    """SAN для `[::1]:8001` — IP `::1`, а не DNS `[`; порт в SAN не потрапляє."""
    assert self_signed_hosts("[::1]:8001") == self_signed_hosts()
    assert "::1" in self_signed_hosts("[::1]")
    assert "[::1]" not in self_signed_hosts("[::1]")
    assert "mcp-baf" in self_signed_hosts("mcp-baf")


def test_self_signed_san_contains_ipv6_ipaddress(tmp_path):
    from cryptography import x509
    from cryptography.x509.oid import NameOID

    ca, cert, key = ensure_self_signed(
        str(tmp_path), self_signed_hosts("[::1]:8001", "mcp-baf:18001"))
    with open(cert, "rb") as fh:
        leaf = x509.load_pem_x509_certificate(fh.read())
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "::1" in [str(v) for v in san.get_values_for_type(x509.IPAddress)]
    assert "mcp-baf" in san.get_values_for_type(x509.DNSName)
    # CN тоже должен быть валидным именем, а не "["
    cn = leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
    assert cn == "localhost"


def test_https_server_end_to_end(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith("mcp_baf_")}
    proc = subprocess.Popen(
        [sys.executable, "-m", "mcp_baf", "--base", "http://127.0.0.1:9/hs/mcp-baf",
         "--cache-dir", str(tmp_path), "--quiet", "--transport", "https",
         "--http-port", str(port), "--http-token", TOKEN],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env,
    )
    url = f"https://localhost:{port}/mcp"
    ca = tmp_path / "tls" / "ca.crt"
    try:
        deadline = time.monotonic() + 30
        while True:
            assert proc.poll() is None, proc.stderr.read()
            try:
                if ca.exists():
                    verify = ssl.create_default_context(cafile=str(ca))
                    denied = httpx.post(url, verify=verify)
                    break
            except httpx.ConnectError:
                pass
            assert time.monotonic() < deadline, "server did not come up"
            time.sleep(0.2)
        assert denied.status_code == 401
        allowed = httpx.post(url, verify=verify, headers={
            "Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"}}})
        assert allowed.status_code == 200, allowed.text

        def rpc(payload, session=None):
            headers = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream"}
            if session:
                headers["mcp-session-id"] = session
            resp = httpx.post(url, verify=verify, headers=headers, json=payload)
            assert resp.status_code in (200, 202), resp.text
            if "text/event-stream" in resp.headers.get("content-type", ""):
                lines = [ln[5:].strip() for ln in resp.text.splitlines() if ln.startswith("data:")]
                return json.loads(lines[-1]) if lines else None
            return resp.json() if resp.content else None

        session = allowed.headers.get("mcp-session-id")
        rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
        # UTF-8 round-trip: кириллица в аргументе и в ответе локального инструмента
        reply = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "bsl_syntax_help", "arguments": {"query": "СтрНайти"}}}, session)
        assert "error" not in reply and not reply["result"].get("isError"), reply
        assert "СтрНайти" in json.dumps(reply, ensure_ascii=False), reply
    finally:
        proc.terminate()
        proc.wait(timeout=10)
