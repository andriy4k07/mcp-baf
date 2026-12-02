"""Права 0600 для файлов кэша (индексы кода, журналы): читать их должен только владелец."""

from __future__ import annotations

import contextlib
import os


def restrict_file(path: str) -> None:
    """chmod 0600 на POSIX, best-effort; на Windows права задаются ACL каталога."""
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)


def ensure_private_file(path: str) -> None:
    """Создаёт файл (если нет) сразу с 0600: библиотека аудита открывает его лениво."""
    with contextlib.suppress(OSError):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600))
    restrict_file(path)
