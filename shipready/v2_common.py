"""Shared local storage and error helpers for the additive v2 API.

Legacy run data is deliberately not migrated into the v2 sidecar.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator, NoReturn
from uuid import uuid4

from fastapi import HTTPException

_REPO = Path(__file__).resolve().parent.parent
_request_data_dir: ContextVar[Path | None] = ContextVar("v2_data_dir", default=None)
_request_id: ContextVar[str | None] = ContextVar("v2_request_id", default=None)


def data_dir() -> Path:
    """Return configured data directory without touching legacy storage."""
    override = _request_data_dir.get()
    if override is not None:
        return override
    return Path(os.environ.get("SHIPREADY_DATA_DIR", str(_REPO / "var" / "shipready"))).resolve()


@contextmanager
def request_scope(directory: Path, request_id: str | None = None) -> Iterator[None]:
    token = _request_data_dir.set(directory.resolve())
    id_token = _request_id.set(request_id or uuid4().hex)
    try:
        yield
    finally:
        _request_id.reset(id_token)
        _request_data_dir.reset(token)


def connect() -> sqlite3.Connection:
    """Open the v2 sidecar. Caller owns its transaction and closes connection."""
    directory = data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(directory / "upgrade.sqlite3", timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=10000")
        try:
            connection.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            # A contending connection or filesystem without WAL can use rollback
            # journaling; maintain transaction guarantees in either case.
            pass
    except BaseException:
        connection.close()
        raise
    return connection


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_id(prefix: str = "") -> str:
    return f"{prefix}_{uuid4().hex}" if prefix else uuid4().hex


def error(status: int, code: str, detail: str, field: str | None = None) -> NoReturn:
    payload = {"code": code, "detail": detail, "request_id": _request_id.get() or uuid4().hex}
    if field is not None:
        payload["field"] = field
    raise HTTPException(status_code=status, detail=payload)
