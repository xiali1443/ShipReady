"""Verify a previous schema survives upgrade without changed snapshots or event ids."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from shipready.db import RunStore

V1 = """
PRAGMA user_version=1;
CREATE TABLE runs (
  id TEXT PRIMARY KEY, fixture TEXT NOT NULL CHECK(fixture IN ('good','faulty')),
  model_mode TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
  finished_at TEXT, cases_json TEXT NOT NULL, metadata_json TEXT NOT NULL
);
CREATE INDEX runs_created_idx ON runs(created_at DESC,id DESC);
CREATE TABLE run_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  payload_json TEXT NOT NULL
);
CREATE INDEX events_run_idx ON run_events(run_id,seq);
INSERT INTO runs VALUES ('seed','good','mock','PASS','start','end','[{"id":"one"}]','{"proof":1}');
INSERT INTO run_events VALUES (11,'seed','{"type":"run.finished","message":"Checked"}');
"""

class StoreMigration(unittest.TestCase):
    def test_upgrade_keeps_snapshots_and_event_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            filepath = Path(directory) / "runs.sqlite3"
            with closing(sqlite3.connect(filepath)) as con, con:
                con.executescript(V1)
            store = RunStore(filepath)
            before = store.get("seed")
            store.initialize()
            self.assertEqual(store.get("seed"), before)
            store.initialize()
            self.assertEqual(store.get("seed"), before)
            store.create("project-run", "project:" + "a" * 32, "mock")
            self.assertEqual(store.get("project-run")["events"][0]["seq"], 12)
            with closing(sqlite3.connect(filepath)) as con, con:
                self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 2)
                self.assertFalse(con.execute("PRAGMA foreign_key_check").fetchall())

    def test_fresh_store_only_accepts_bounded_mock_project_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            store = RunStore(Path(directory) / "runs.sqlite3")
            store.initialize()
            for fixture, mode in (("project:" + "z"*32, "mock"), ("project:" + "0"*32, "live"),
                                  ("project:" + "0"*31, "mock"), ("unknown", "mock")):
                with self.subTest(fixture=fixture, mode=mode), self.assertRaises(sqlite3.IntegrityError):
                    store.create("denied", fixture, mode)
            store.create("fixture-live", "faulty", "live")
            store.create("project-mock", "project:" + "0"*32, "mock")

    def test_newer_schema_is_not_modified(self):
        with tempfile.TemporaryDirectory() as directory:
            filepath = Path(directory) / "runs.sqlite3"
            with closing(sqlite3.connect(filepath)) as con, con:
                con.execute("PRAGMA user_version = 9")
            with self.assertRaisesRegex(RuntimeError, "newer"):
                RunStore(filepath).initialize()
            with closing(sqlite3.connect(filepath)) as con, con:
                self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 9)
