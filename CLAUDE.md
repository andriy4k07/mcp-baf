# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Independent Python MCP server for read-only BAF database access, local platform help and BSL analysis. Implementation and idea attribution is maintained in [docs/sources.md](docs/sources.md); the project does not promise parity with any upstream repository.

Code comments and docstrings are in Russian, the README is in Ukrainian — follow that convention in new code.

## Commands

```sh
.venv/bin/pip install -e ".[dev]"          # install with dev deps
.venv/bin/python -m pytest tests           # run all tests
.venv/bin/python -m pytest tests/test_server.py::test_registered_tools  # single test
```

There is no linter or formatter configured. Manual e2e check (`scripts/e2e_check.py --base <url>`) uses the 0.7.6 extension; pytest provides local mocked contract checks.

The dependency `mcp-baf-audit` is a sibling repo: in local development install it with `pip install -e ../mcp-baf-audit`; releases pin by git tag.

## Architecture

Entry point `__main__.py:main` has two modes: `--install` runs `installer.py` (loads the 1C extension via DESIGNER), otherwise `server.create_server(config)` builds an AccessMCP (MCPServer subclass, official MCP SDK 2.3+) server and runs it on stdio. The installer/help/version paths do not import the MCP server.

**MCP SDK 2.** Import `MCPServer`/`Context` from `mcp.server.mcpserver`; use snake_case Python fields (`read_only_hint`, `input_schema`, `is_error`). `AccessMCP.call_tool` must forward the request context; the return value is `CallToolResult`. Expected validation/BAF errors become `ToolError` so clients retain their explanation. `scripts/e2e_check.py` uses the public `Client` API. Protocol tests cover modern discovery and legacy initialization; wire fields retain camelCase through `model_dump(by_alias=True)`.

**Tool registration pattern.** Each module in `src/mcp_baf/tools/` exposes `register(mcp, client, audit)`; `server.create_server` calls them in a fixed order. Tools return ready-made markdown strings (not JSON). Every tool body is wrapped in `tools/common.py:traced_text`, which emits a `tool_call`/`tool_error` audit event and pins a `trace_id` in a contextvar.

**Audit (mcp-baf-audit, schema v2).** `audit.log` (JSONL, size-rotated) is the business audit; it is separate from the operational `server.log`. `OneCClient` receives the audit writer and emits exactly one `one_c.http` event per 1C call (status, duration, response size — never the body); those events inherit the tool's `trace_id` via the contextvar. Secrets are auto-redacted by the audit package. stderr only gets ERROR-level logs because MCP clients render any stderr line as an error.

**HTTP client (`client.py`).** httpx-based `OneCClient` with basic auth, `Connection: close` (to avoid exhausting 1C session limits), and streamed reads capped at `--max-response-size` so an oversized response fails with a clear `OneCError` instead of OOM. `post(check=...)` validates the envelope of a 200 response (`error_kind=envelope_error`, used by `/query`). Under `--mask-pii` 1C error text is hidden except for the constant phrases in `_SAFE_DETAILS`/`_SAFE_PREFIX`: test any logic that reads `OneCError` text with `mask_pii=True` as well.

**Search index (`dumpindex/`).** SQLite FTS5 index over `.bsl` files from a `--dump` config export. Built in a background thread — the server starts immediately and `search_code` returns "index is building" until ready. Disk cache in the cache dir (name = sha256 of dump path) with incremental updates by mtime+size; SQLite access is serialized with a lock. The tool calls `ensure_fresh()` before each index search: a single-flight background diff against the dump (TTL 15 s, waits ≤ 3 s), no restart needed. Every change writes a random `generation` to `meta` in the same transaction; `_snapshot` retries a search if it changed midway, and vectors of another generation fall back to BM25. A failed refresh keeps the last valid index. Take `status_note()` before the search, never after. `smart` mode expands query tokens with ru↔en BSL synonym groups (`synonyms.py`) before BM25 ranking, literal matches first; ё/е spellings are expanded at query time (`_spellings`, `_fold`; not in `regex`), so the index is not rebuilt; context lines are capped at `MAX_CONTEXT_LINE`, and PII masking (`SearchParams.redact`) must run before the cut; `subscriptions` (`subscriptions.py`) finds event subscriptions by source straight from the XML, without the index; `regex`/`exact` scan module contents line by line. Without `--dump`, `search_code` is not registered at all (tests rely on this). Optional hybrid mode (`dumpindex/vectors.py`, `--embed-url`/`--rerank-url`, extra `mcp-baf[rag]` = numpy): per-method chunks embedded via an OpenAI-style server, float16 vectors cached in `vectors.db`, BM25+vector RRF, optional rerank; `hybrid` appears in the tool schema only when embeddings are configured.

**Dump metadata (`dumpindex/metaparser.py`).** Reads properties the HTTP service does not return straight from the dump XML (no index, no EDT): `get_object_structure` serves the `DUMP_ONLY_DIRS` types (ScheduledJob, CommonAttribute, Sequence, FunctionalOption, FunctionalOptionsParameter, DocumentJournal) only with `--dump` and adds accounting flags to AccountingRegister; `get_metadata_tree` suggests objects by synonym for an unknown `filter`. Keep `DUMP_ONLY_DIRS` separate from `OBJECT_TYPE_TO_DUMP_DIR`, which whitelists HTTP paths. A dump failure must not break an HTTP answer.

**1C extension (`extension_src/`).** XML config-dump sources of the extension, shipped inside the package. `installer.py` copies them to a temp dir, patches the XML for the target platform version (dump format version, compatibility mode, elements unknown to old platforms) and loads via DESIGNER `/LoadConfigFromFiles` with a retry chain for known errors. `server.py:EXPECTED_EXTENSION_VERSION` must match the extension version — the server checks `/version` at startup and logs/audits a mismatch. When changing `extension_src/`, bump both.

**Config (`config.py`).** Precedence: defaults < env vars (prefix `mcp_baf_`) < CLI flags. The service URL path `/hs/mcp-baf` is hard-coded in the extension's `RootURL` and must match `--base`.

**Generated code.** `src/mcp_baf/bsl/_functions_data.py` (BSL reference for `bsl_syntax_help`) is generated by `python scripts/gen_bsl_data.py <path/to/functions.go>` from the Go repo — don't edit it by hand.

## Development workflow (owner's hard rules)

- **Never open a PR before the owner has tested the change on the live 1C base himself.** Loop: implement → he reinstalls the extension/package on the live base → he says "перевіряй" → verify through the MCP tools → then branch/commit/PR.
- Branch per task named after the actual work (`fix/<what>`, `feature/<N>-<name>`); commit in logical blocks (several commits grouped by file/feature); commit messages in English; PR title in English (body may be Ukrainian). He often asks for the PR title+description as markdown text to paste himself.
- Only the owner can install the extension on the live base (`--install`; supports `--lang ua|ru`, default Ukrainian — the target base's primary language is Ukrainian). Remember the `EXPECTED_EXTENSION_VERSION` sync rule above on every `extension_src/` change.
- Ecosystem context: this is the read side; the write side is the sibling `baf-write-mcp`, shared logging is `mcp-baf-audit` (PyPI), and both feed `baf-ops-dashboard` and the remote hermes-agent. Everything is branded "baf" — don't reintroduce "1c" into URLs, names, or docs.

## graphify

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

Rules:
- For codebase questions, first run `graphify query "<question>"` when graphify-out/graph.json exists. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. These return a scoped subgraph, usually much smaller than GRAPH_REPORT.md or raw grep output.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).

## New local tools and access control

- `access.py:AccessMCP` filters `list_tools` and gates HTTP tool calls by GET `/capabilities`, cached for 30 s (5 s after a failure) and shared by both — no extra request per call; the extension handler is the authority and returns 403. Every registered tool must be in `access.TOOL_METHODS` or in the explicit local set in `tests/test_server.py`. Missing/unavailable capabilities denies HTTP tools; local tools remain available. Denials are audited without business arguments. After the access check `call_tool` rejects argument names missing from the tool schema (the SDK drops them silently); values never enter the message or the audit. Extension handlers check the same effective method permissions.
- `helpindex/` adapts the MIT HBK container parser from onec-help-mcp; preserve the copyright header and bundled license. The index is SQLite FTS5 with prefix matching, built in a background thread, atomically cached by input manifest; a broken `.hbk` is skipped, not fatal. It is enabled only by `--help-dir`; section classification is heuristic.
- `bsl_native/` is an independently implemented Python lexer/parser, seventeen basic checks and a conservative indentation formatter. Both BSL tools are always registered. It is not a full compiler or BSL Language Server; preprocessor conditions are evaluated only for the literals `#Если Истина`/`Ложь` (false branches are dead); any other condition, including `Не Ложь`, is treated as unknown and suppresses `ReservedDeclarationName`. `src` is code, not a path; no subprocesses or code files are created. Preserve all tokens when formatting, including literals/comments and LF/CRLF. Before changing the lexer/parser, run it over real config dumps: a false `ParseError` blocks `bsl_format`. With `--help-dir`, `HelpIndex.type_names()` feeds `analyze(src, known_types)`: plain `Тип("X")`/`Новый X` are checked as `UnknownTypeName` (off below `MIN_KNOWN_TYPES`). Bump `helpindex.SCHEMA_VERSION` when changing page parsing. `StringIndexAccess` runs only when `form_elements` is passed; `UnusedTempTableField` (`querytemp.py`, a deliberately silent-when-unsure query mini-parser) runs only when listed in `diagnostic_codes`. Check new diagnostics for false positives on real dumps too. Source text and diagnostics must not enter the audit.
- Document fill diagnostics and 1C-side tool containers are deferred. Do not enable them implicitly. Posting diagnostics exist only as the read-only prompt `diagnose_posting` (no 1C endpoint).
- Maximum 16 tools, 13 prompts. Package version 0.5.3; extension version and EXPECTED_EXTENSION_VERSION 0.7.6. Keep Configuration.xml version and ConfigDumpInfo.xml routes/IDs consistent as well.
