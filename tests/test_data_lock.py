"""Lifespan ownership tests, including an abrupt shutdown in a separate process."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from queue import Queue
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from shipready.api import create_app
from shipready.data_lock import DataDirectoryBusyError, DataDirectoryLockError, LOCK_NAME, hold_data_directory
from shipready.db import RunStore


class DataDirectoryLockTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / "data"

    def test_duplicate_startup_fails_before_storage_access(self) -> None:
        with TestClient(create_app(data_dir=self.data)) as first:
            with (
                patch.object(RunStore, "initialize", side_effect=AssertionError("accessed busy storage")),
                self.assertRaisesRegex(DataDirectoryBusyError, "already in use.*SHIPREADY_DATA_DIR"),
            ):
                with TestClient(create_app(data_dir=self.data / ".." / "data")):
                    self.fail("two application lifespans owned the same data directory")
            self.assertEqual(first.get("/api/health").status_code, 200)
            with TestClient(create_app(data_dir=self.data.parent / "other")) as other:
                self.assertEqual(other.get("/api/health").status_code, 200)
        lock_file = self.data / LOCK_NAME
        self.assertTrue(lock_file.is_file())
        before = lock_file.stat()
        with TestClient(create_app(data_dir=self.data)) as restarted:
            self.assertEqual(restarted.get("/api/health").status_code, 200)
        self.assertEqual(lock_file.stat().st_ino, before.st_ino)

    def test_startup_failure_releases_the_lock(self) -> None:
        with patch.object(RunStore, "initialize", side_effect=RuntimeError("test startup failure")):
            with self.assertRaisesRegex(RuntimeError, "test startup failure"):
                with TestClient(create_app(data_dir=self.data)):
                    self.fail("broken startup unexpectedly succeeded")
        with TestClient(create_app(data_dir=self.data)) as restarted:
            self.assertEqual(restarted.get("/api/health").status_code, 200)

    def test_lock_outlasts_running_task_cancellation(self) -> None:
        started, still_owned = Event(), Event()

        async def verifier(_fixture, _mode, _directory, _emit):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                try:
                    with hold_data_directory(self.data):
                        pass
                except DataDirectoryBusyError:
                    still_owned.set()

        with TestClient(create_app(data_dir=self.data, verifier=verifier)) as client:
            response = client.post("/api/runs", json={"fixture": "good", "model_mode": "mock"})
            self.assertEqual(response.status_code, 202)
            self.assertTrue(started.wait(timeout=5))
        self.assertTrue(still_owned.is_set())
        with hold_data_directory(self.data):
            self.assertTrue((self.data / LOCK_NAME).is_file())

    def test_lock_path_must_not_follow_a_symlink(self) -> None:
        self.data.mkdir()
        target = self.data.parent / "other-file"
        target.write_text("not a lock", encoding="utf-8")
        try:
            (self.data / LOCK_NAME).symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links are unavailable")
        with self.assertRaisesRegex(DataDirectoryLockError, "symbolic link"):
            with TestClient(create_app(data_dir=self.data)):
                self.fail("a symbolic link was used for locking")
        self.assertEqual(target.read_text(encoding="utf-8"), "not a lock")
        self.assertFalse((self.data / "runs.sqlite3").exists())

    def test_abrupt_exit_releases_ownership_and_restart_preserves_history(self) -> None:
        # The verifier is a controlled storage seam, not a browser smoke test.
        script = """
import asyncio
import json
from pathlib import Path
import sys
import time
from fastapi.testclient import TestClient
from shipready.api import create_app

async def verifier(fixture, mode, directory, emit):
    if fixture == "faulty":
        await asyncio.Event().wait()
    (directory / "lifecycle.txt").write_bytes(b"lifecycle test fixture")
    return {"status": "UNVERIFIED", "cases": [
        {"id": "lifecycle", "expected": "not a browser assertion", "actual": "test seam",
         "status": "UNVERIFIED", "evidence": ["lifecycle.txt"]},
    ]}

def start(client, fixture, want):
    response = client.post("/api/runs", json={"fixture": fixture, "model_mode": "mock"})
    response.raise_for_status()
    run_id = response.json()["id"]
    cutoff = time.monotonic() + 6
    while time.monotonic() < cutoff:
        run = client.get("/api/runs/" + run_id).json()
        if run["status"] == want:
            return run
        time.sleep(0.02)
    raise RuntimeError("run did not reach " + want)

with TestClient(create_app(data_dir=Path(sys.argv[1]), verifier=verifier)) as client:
    saved = start(client, "good", "UNVERIFIED")
    active = start(client, "faulty", "RUNNING")
    print(json.dumps({"saved": saved, "active": active["id"]}), flush=True)
    while True:
        time.sleep(1)
"""
        child = subprocess.Popen(
            [sys.executable, "-c", script, str(self.data)],
            cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE, text=True, encoding="utf-8",
        )
        try:
            assert child.stdout is not None
            lines: Queue[str] = Queue()
            Thread(target=lambda: lines.put(child.stdout.readline()), daemon=True).start()
            ready = lines.get(timeout=15)
            self.assertTrue(ready, f"owner exited without ready state (exit code {child.poll()})")
            record = json.loads(ready)
            active_id = record["active"]
            with self.assertRaisesRegex(DataDirectoryBusyError, "already in use"):
                with TestClient(create_app(data_dir=self.data)):
                    self.fail("acquired a lock already held by another process")
            self.assertEqual(RunStore(self.data / "runs.sqlite3").get(active_id)["status"], "RUNNING")

            child.kill()  # no ASGI shutdown, explicit unlock, or PID-file cleanup
            self.assertNotEqual(child.wait(timeout=10), 0)
            self.assertTrue((self.data / LOCK_NAME).exists())
            with TestClient(create_app(data_dir=self.data)) as restarted:
                saved = record["saved"]
                self.assertEqual(restarted.get(f"/api/runs/{saved['id']}").json(), saved)
                evidence = restarted.get(f"/api/runs/{saved['id']}/artifacts/lifecycle.txt")
                self.assertEqual(evidence.content, b"lifecycle test fixture")
                active = restarted.get(f"/api/runs/{active_id}").json()
                self.assertEqual(active["status"], "BLOCKED")
                self.assertIn("service stopped", active["events"][-1]["message"])
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            if child.stdout is not None:
                child.stdout.close()


if __name__ == "__main__":
    unittest.main()
