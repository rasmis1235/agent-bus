"""Shared UTF-8 helpers for cross-OS stdio, subprocesses, JSON, and HTTP boundaries."""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any

UTF8_ENV_VARS: dict[str, str] = {
    "PYTHONUTF8": "1",
    "PYTHONIOENCODING": "utf-8",
}

_CHARSET_RE = re.compile(r"charset=([a-zA-Z0-9._-]+)", re.IGNORECASE)


def configure_utf8_stdio(*, line_buffer_stdout: bool = False) -> None:
    """Force UTF-8 on sys.stdin, sys.stdout, and sys.stderr regardless of OS locale (e.g. Windows cp1252)."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        kwargs: dict[str, Any] = {"encoding": "utf-8", "errors": "replace"}
        if line_buffer_stdout and stream is sys.stdout:
            kwargs["line_buffering"] = True
            kwargs["write_through"] = True
        try:
            stream.reconfigure(**kwargs)
        except Exception:  # noqa: BLE001
            pass


def utf8_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a child process environment with Python UTF-8 mode enabled."""
    env = dict(os.environ)
    env.update(UTF8_ENV_VARS)
    if extra:
        env.update(extra)
    return env


def json_dumps_utf8(payload: Any, *, indent: int | None = None) -> str:
    """Serialize JSON preserving real Unicode characters cleanly (`ensure_ascii=False`)."""
    return json.dumps(payload, indent=indent, ensure_ascii=False)


def decode_bytes_utf8(raw: bytes, *, content_type: str = "") -> str:
    """Decode inbound HTTP/pipe bytes safely as UTF-8, falling back to declared/legacy charset only if needed."""
    match = _CHARSET_RE.search(content_type or "")
    declared = match.group(1).strip() if match else ""
    if declared:
        try:
            return raw.decode(declared)
        except (LookupError, UnicodeDecodeError):
            pass
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")
