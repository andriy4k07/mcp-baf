import logging
import os
import stat
import sys

import pytest

from mcp_baf import __main__ as entry
from mcp_baf.fileperm import ensure_private_file

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX-права")


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_ensure_private_file_creates_0600(tmp_path):
    p = tmp_path / "sub" / "audit.log"
    ensure_private_file(str(p))
    assert _mode(p) == 0o600


def test_server_log_is_0600_including_rotation(tmp_path, monkeypatch):
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(entry, "SERVER_LOG_MAX_BYTES", 50)
    entry._setup_logging(False, str(tmp_path))
    log = logging.getLogger("t")
    for _ in range(5):
        log.info("x" * 40)
    for h in root.handlers:
        h.close()
    names = [n for n in os.listdir(tmp_path) if n.startswith("server.log")]
    assert len(names) > 1
    assert all(_mode(tmp_path / n) == 0o600 for n in names)


def test_index_db_is_0600(tmp_path):
    from mcp_baf.dumpindex import DumpIndex

    dump = tmp_path / "dump"
    (dump / "Catalogs/A/Ext").mkdir(parents=True)
    (dump / "Catalogs/A/Ext/ManagerModule.bsl").write_text("Процедура П()\nКонецПроцедуры\n", encoding="utf-8")
    cache = tmp_path / "cache"
    idx = DumpIndex(str(dump), cache_dir=str(cache))
    assert idx.wait_ready(30), idx.build_error()
    idx.close()
    dbs = list(cache.rglob("index.db"))
    assert dbs and all(_mode(p) == 0o600 for p in dbs)
