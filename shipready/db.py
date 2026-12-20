"""SQLite storage for run snapshots and ordered, replayable events."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ACTIVE = frozenset({"QUEUED", "RUNNING"})
TERMINAL = frozenset({"PASS", "FAIL", "PARTIAL", "BLOCKED", "UNVERIFIED", "CANCELLED"})


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class RunStore:
    def __init__(self, filepath: Path):
        self.filepath = filepath

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.filepath, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        try:
            with con:
                yield con
        finally:
            con.close()

    def initialize(self) -> None:
        """Upgrade old run history transactionally, leaving event identities unchanged."""
        self.filepath.parent.mkdir(parents=True, exist_ok=True)
        with self._open() as con:
            con.execute("PRAGMA journal_mode = WAL")
            con.execute("PRAGMA foreign_keys = OFF")
            con.execute("BEGIN IMMEDIATE")
            try:
                version = con.execute("PRAGMA user_version").fetchone()[0]
                if version > 2:
                    raise RuntimeError("Run database was created by a newer ShipReady version.")
                existing = con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'"
                ).fetchone()
                if version < 2 and existing:
                    self._create_runs(con, "runs_v2")
                    columns = "id,fixture,model_mode,status,created_at,finished_at,cases_json,metadata_json"
                    con.execute(f"INSERT INTO runs_v2 ({columns}) SELECT {columns} FROM runs")
                    con.execute("DROP TABLE runs")
                    con.execute("ALTER TABLE runs_v2 RENAME TO runs")
                elif not existing:
                    self._create_runs(con, "runs")
                if version < 2 or not existing:
                    con.execute("CREATE INDEX IF NOT EXISTS runs_created_idx ON runs(created_at DESC, id DESC)")
                    con.execute("""
                        CREATE TABLE IF NOT EXISTS run_events (
                            seq INTEGER PRIMARY KEY AUTOINCREMENT,
                            run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                            payload_json TEXT NOT NULL
                        )
                    """)
                    con.execute("CREATE INDEX IF NOT EXISTS events_run_idx ON run_events(run_id, seq)")
                    if con.execute("PRAGMA foreign_key_check").fetchone():
                        raise RuntimeError("Run migration would leave inconsistent history. The database was not changed.")
                    con.execute("PRAGMA user_version = 2")
                con.commit()
            except BaseException:
                con.rollback()
                raise
            finally:
                con.execute("PRAGMA foreign_keys = ON")

    @staticmethod
    def _create_runs(con: sqlite3.Connection, table: str) -> None:
        if table not in {"runs", "runs_v2"}:
            raise ValueError("Internal run table identifier")
        con.execute(f"""
            CREATE TABLE {table} (
                id TEXT PRIMARY KEY,
                fixture TEXT NOT NULL CHECK(
                    fixture IN ('good','faulty') OR
                    (length(fixture)=40 AND substr(fixture,1,8)='project:'
                     AND substr(fixture,9) NOT GLOB '*[^0-9a-f]*')
                ),
                model_mode TEXT NOT NULL CHECK(model_mode IN ('mock','live')
                    AND (fixture IN ('good','faulty') OR model_mode='mock')),
                status TEXT NOT NULL CHECK(status IN (
                    'QUEUED','RUNNING','PASS','FAIL','PARTIAL',
                    'BLOCKED','UNVERIFIED','CANCELLED'
                )),
                created_at TEXT NOT NULL,
                finished_at TEXT,
                cases_json TEXT NOT NULL DEFAULT '[]',
                metadata_json TEXT NOT NULL DEFAULT '{{}}'
            )
        """)

    @staticmethod
    def _event(con: sqlite3.Connection, run_id: str, event: dict[str, Any]) -> None:
        safe = {k: v for k, v in event.items() if k not in {"seq", "ts"}}
        safe["ts"] = utc_now()
        con.execute(
            "INSERT INTO run_events(run_id, payload_json) VALUES (?, ?)",
            (run_id, _dumps(safe)),
        )

    def create(
        self, run_id: str, fixture: str, model_mode: str, *, metadata: dict[str, Any] | None = None,
    ) -> None:
        with self._open() as con:
            con.execute(
                """INSERT INTO runs(id, fixture, model_mode, status, created_at, metadata_json)
                   VALUES(?, ?, ?, 'QUEUED', ?, ?)""",
                (run_id, fixture, model_mode, utc_now(), _dumps(metadata or {})),
            )
            self._event(con, run_id, {"type": "run.queued", "message": "Run queued.", "status": "QUEUED"})

    def start(self, run_id: str) -> bool:
        with self._open() as con:
            result = con.execute(
                "UPDATE runs SET status='RUNNING' WHERE id=? AND status='QUEUED'", (run_id,)
            )
            if not result.rowcount:
                return False
            self._event(con, run_id, {"type": "run.started", "message": "Fixture verification started.", "status": "RUNNING"})
            return True

    def append(self, run_id: str, event: dict[str, Any]) -> None:
        with self._open() as con:
            # BEGIN IMMEDIATE prevents a late event racing a terminal state transition.
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is not None and row["status"] in ACTIVE:
                self._event(con, run_id, event)

    def finish(
        self,
        run_id: str,
        status: str,
        cases: list[dict[str, Any]],
        message: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        if status not in TERMINAL:
            raise ValueError("finish() requires a terminal status")
        with self._open() as con:
            result = con.execute(
                """UPDATE runs SET status=?, finished_at=?, cases_json=?, metadata_json=COALESCE(?, metadata_json)
                   WHERE id=? AND status IN ('QUEUED','RUNNING')""",
                (status, utc_now(), _dumps(cases), _dumps(metadata) if metadata is not None else None, run_id),
            )
            if not result.rowcount:
                return False
            self._event(con, run_id, {"type": "run.finished", "message": message, "status": status})
            return True

    def recover(self) -> int:
        with self._open() as con:
            con.execute("BEGIN IMMEDIATE")
            ids = [r["id"] for r in con.execute("SELECT id FROM runs WHERE status IN ('QUEUED','RUNNING')")]
            for ident in ids:
                con.execute(
                    "UPDATE runs SET status='BLOCKED', finished_at=? WHERE id=?",
                    (utc_now(), ident),
                )
                self._event(con, ident, {
                    "type": "run.finished", "status": "BLOCKED",
                    "message": "The service stopped before this run completed; start a fresh verification.",
                })
            return len(ids)

    @staticmethod
    def _serialize(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "fixture": row["fixture"],
            "status": row["status"],
            "model_mode": row["model_mode"],
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
            "cases": json.loads(row["cases_json"]),
            "metadata": json.loads(row["metadata_json"]),
        }

    @staticmethod
    def _events(con: sqlite3.Connection, run_id: str, after: int = 0) -> list[dict[str, Any]]:
        rows = con.execute(
            "SELECT seq, payload_json FROM run_events WHERE run_id=? AND seq>? ORDER BY seq",
            (run_id, after),
        )
        return [{**json.loads(row["payload_json"]), "seq": row["seq"]} for row in rows]

    def get(self, run_id: str) -> dict[str, Any] | None:
        with self._open() as con:
            con.execute("BEGIN")
            row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                return None
            return {**self._serialize(row), "events": self._events(con, run_id)}

    def list(self, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        with self._open() as con:
            con.execute("BEGIN")
            rows = list(con.execute(
                "SELECT * FROM runs ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?", (limit, offset)
            ))
            return [{**self._serialize(row), "events": self._events(con, row["id"])} for row in rows]

    def stream_state(self, run_id: str, after: int) -> tuple[str, list[dict[str, Any]]] | None:
        with self._open() as con:
            con.execute("BEGIN")
            row = con.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                return None
            return row["status"], self._events(con, run_id, after)
