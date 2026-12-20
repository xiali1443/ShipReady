"""Version lineage, provenance, and HTTP compatibility for local projects."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from shipready.api import create_app
from shipready import projects
from shipready.db import RunStore
from shipready.projects import AddProjectRevision, CreateProject, ProjectRevisionConflict, ProjectStore, ProjectWriteError

CHECKS = [
    {"id": "status", "title": "Status", "type": "text_contains",
     "test_id": "status", "expected": "private expected marker"},
]
BASE_HTML = "<h1 data-testid='status'>private base source marker</h1>"
NEW_HTML = "<h1 data-testid='status'>private new source marker</h1>"


def definition(html: str = BASE_HTML) -> dict:
    return {"name": "Same local project", "html": html, "checks": CHECKS}


def update(base_revision: str, html: str = NEW_HTML) -> dict:
    return {"base_revision": base_revision, "html": html, "checks": CHECKS}


class ProjectRevisionRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.projects_seen: list[dict] = []

    async def verifier(self, project, _directory, _emit):
        self.projects_seen.append(project)
        if "pause-run" in project["html"]:
            await asyncio.sleep(30)
        # Test only the API/provenance path; use no simulated passing evidence.
        return {"status": "UNVERIFIED", "cases": []}

    def client(self) -> TestClient:
        return TestClient(create_app(data_dir=self.data, project_verifier=self.verifier))

    def register(self, client: TestClient, html: str = BASE_HTML) -> tuple[str, dict]:
        response = client.post("/api/projects", json=definition(html))
        self.assertEqual(response.status_code, 201, response.text)
        base = response.json()
        return f"/api/projects/{base['id']}", base

    def wait_run(self, client: TestClient, response) -> dict:
        self.assertEqual(response.status_code, 202, response.text)
        queued = response.json()
        for _ in range(120):
            current = client.get(f"/api/runs/{queued['id']}").json()
            if current["status"] not in {"RUNNING", "QUEUED"}:
                return current
            time.sleep(0.025)
        raise AssertionError("Project run did not finish")

    def test_append_does_not_rewrite_legacy_files_and_runs_can_pin_old_revisions(self) -> None:
        with self.client() as client:
            path, base = self.register(client)
            self.assertEqual(client.get(f"{path}/revisions").json(), [{**base, "parent_revision": None}])
        directory = self.data / "projects" / base["id"]
        base_files = {filename: (directory / filename).read_bytes() for filename in ("project.json", "snapshot.json")}
        self.assertFalse((directory / "revisions").exists())

        with self.client() as client:
            first = client.post(f"{path}/revisions", json=update(base["revision"]))
            self.assertEqual(first.status_code, 201, first.text)
            first_meta = first.json()
            self.assertEqual(first_meta["parent_revision"], base["revision"])
            added_html = NEW_HTML + "<p>third revision</p>"
            second = client.post(f"{path}/revisions", json=update(first_meta["revision"], added_html))
            self.assertEqual(second.status_code, 201, second.text)
            second_meta = second.json()
            self.assertEqual(second_meta["parent_revision"], first_meta["revision"])

        with self.client() as client:
            history = client.get(f"{path}/revisions")
            self.assertEqual(history.json(), [second_meta, first_meta, {**base, "parent_revision": None}])
            latest = {key: second_meta[key] for key in base}
            self.assertEqual(client.get(path).json(), latest)
            self.assertEqual(client.get("/api/projects").json(), [latest])
            for marker in ("private base source marker", "private new source marker", "private expected marker"):
                self.assertNotIn(marker, history.text)
                self.assertNotIn(marker, client.get(path).text)
            old = self.wait_run(client, client.post(f"{path}/runs", json={"revision": base["revision"]}))
            current = self.wait_run(client, client.post(f"{path}/runs", json={}))
            for run, revision in ((old, base["revision"]), (current, second_meta["revision"])):
                self.assertEqual(run["model_mode"], "mock")
                self.assertEqual(run["fixture"], f"project:{base['id']}")
                self.assertEqual(run["metadata"]["fixture_revision"], revision)
                self.assertEqual(run["metadata"]["project"]["revision"], revision)
            self.assertEqual([project["html"] for project in self.projects_seen], [BASE_HTML, added_html])
            self.assertEqual(base_files, {filename: (directory / filename).read_bytes() for filename in base_files})

    def test_validation_keeps_lineage_unambiguous(self) -> None:
        with self.client() as client:
            path, base = self.register(client)
            another_path, another = self.register(client, NEW_HTML + "<p>unrelated</p>")
            self.assertEqual(client.get("/api/projects/missing/revisions").status_code, 404)
            self.assertEqual(client.post("/api/projects/missing/revisions", json=update(base["revision"])).status_code, 404)
            self.assertEqual(client.get(f"{path}/revisions?url=x").status_code, 422)
            self.assertEqual(client.post(f"{path}/revisions?x=1", json=update(base["revision"])).status_code, 422)
            too_big = client.post(f"{path}/revisions", content=b"{}", headers={
                "Content-Length": str(projects.MAX_PAYLOAD_BYTES + 1), "Content-Type": "application/json",
            })
            self.assertEqual(too_big.status_code, 413)
            for body in (
                update("not-a-revision"), update("A" * 64), definition(),
                {**update(base["revision"]), "url": "https://example.invalid"},
                {**update(base["revision"]), "checks": [{**CHECKS[0], "unexpected": "private field value"}]},
            ):
                response = client.post(f"{path}/revisions", json=body)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertNotIn("private field value", response.text)
                self.assertNotIn(NEW_HTML, response.text)
            duplicate = client.post(f"{path}/revisions", json=update(base["revision"], BASE_HTML))
            self.assertEqual(duplicate.status_code, 409)
            self.assertIn("already exist", duplicate.text)
            self.assertEqual(client.get(f"{path}/revisions").json(), [{**base, "parent_revision": None}])

            response = client.post(f"{path}/revisions", json=update(base["revision"]))
            self.assertEqual(response.status_code, 201, response.text)
            child = response.json()
            stale = client.post(f"{path}/revisions", json=update(base["revision"], "<p>stale attempt</p>"))
            self.assertEqual(stale.status_code, 409)
            self.assertIn("newer revision", stale.text)
            past = client.post(f"{path}/revisions", json=update(child["revision"], BASE_HTML))
            self.assertEqual(past.status_code, 409)
            self.assertIn("already exist", past.text)
            with patch.object(projects, "MAX_PROJECT_REVISIONS", 2):
                capped = client.post(f"{path}/revisions", json=update(child["revision"], "<p>new attempt</p>"))
                self.assertEqual(capped.status_code, 409)
                self.assertIn("limit is reached", capped.text)
                self.assertEqual(len(client.get(f"{path}/revisions").json()), 2)
            self.assertEqual(client.get(f"{another_path}/revisions").json(), [{**another, "parent_revision": None}])
            for body in ({"revision": None}, {"revision": "bad"}, {"revision": "A" * 64},
                         {"model_mode": "live"}, {"revision": child["revision"], "model_mode": "mock"}, []):
                self.assertEqual(client.post(f"{path}/runs", json=body).status_code, 422)
            self.assertEqual(client.post(f"{path}/runs", json={"revision": another["revision"]}).status_code, 404)
            self.assertEqual(client.get("/api/runs").json(), [])

    def test_queued_and_cancelled_run_retain_pinned_provenance(self) -> None:
        with self.client() as client:
            path, base = self.register(client, "<p>pause-run old version</p>")
            response = client.post(f"{path}/revisions", json=update(base["revision"]))
            self.assertEqual(response.status_code, 201, response.text)
            queued_response = client.post(f"{path}/runs", json={"revision": base["revision"]})
            self.assertEqual(queued_response.status_code, 202)
            queued = queued_response.json()
            self.assertEqual(queued["status"], "QUEUED")
            self.assertEqual(queued["metadata"]["project"]["revision"], base["revision"])
            run_url = f"/api/runs/{queued['id']}"
            cancelled = client.delete(run_url).json()
            self.assertEqual(cancelled["status"], "CANCELLED")
            self.assertEqual(cancelled["metadata"], queued["metadata"])
        with self.client() as client:
            self.assertEqual(client.get(run_url).json()["metadata"]["fixture_revision"], base["revision"])

    def test_interrupted_run_keeps_its_selected_revision_on_startup_recovery(self) -> None:
        with self.client() as client:
            _, base = self.register(client)
        run_id = "c" * 32
        metadata = {
            "fixture_revision": base["revision"],
            "project": {key: base[key] for key in ("id", "name", "revision")},
        }
        store = RunStore(self.data / "runs.sqlite3")
        store.create(run_id, f"project:{base['id']}", "mock", metadata=metadata)
        self.assertTrue(store.start(run_id))
        with self.client() as client:
            recovered = client.get(f"/api/runs/{run_id}").json()
            self.assertEqual(recovered["status"], "BLOCKED")
            self.assertEqual(recovered["metadata"], metadata)

    def test_modified_child_content_fails_closed_without_rewriting_base(self) -> None:
        with self.client() as client:
            path, base = self.register(client)
            child = client.post(f"{path}/revisions", json=update(base["revision"])).json()
            snapshot = self.data / "projects" / base["id"] / "revisions" / base["revision"] / "snapshot.json"
            stored = json.loads(snapshot.read_text(encoding="utf-8"))
            snapshot.write_text(json.dumps({**stored, "html": "<p>edited snapshot</p>"}), encoding="utf-8")
            self.assertEqual(client.post(f"{path}/runs").status_code, 409)
            self.assertEqual(client.post(f"{path}/revisions", json=update(child["revision"], "<p>another</p>")).status_code, 409)
            old = self.wait_run(client, client.post(f"{path}/runs", json={"revision": base["revision"]}))
            self.assertEqual(old["metadata"]["fixture_revision"], base["revision"])
            self.assertEqual([project["html"] for project in self.projects_seen], [BASE_HTML])


class AtomicRevisionStoreTests(unittest.TestCase):
    def test_competing_writers_leave_exactly_one_child(self) -> None:
        with TemporaryDirectory() as tmp:
            first_store, second_store = ProjectStore(Path(tmp)), ProjectStore(Path(tmp))
            first_store.initialize()
            base = first_store.create(CreateProject.model_validate(definition()))
            original = projects._write_private
            written = Barrier(2)

            def stage(path: Path, payload: dict) -> None:
                original(path, payload)
                if path.name == "snapshot.json":
                    written.wait(timeout=10)

            def append(store: ProjectStore, html: str):
                try:
                    return store.add_revision(base["id"], AddProjectRevision.model_validate(update(base["revision"], html)))
                except ProjectRevisionConflict as err:
                    return err

            with patch.object(projects, "_write_private", stage), ThreadPoolExecutor(max_workers=2) as workers:
                a = workers.submit(append, first_store, NEW_HTML)
                b = workers.submit(append, second_store, "<p>parallel attempt</p>")
                results = [a.result(timeout=15), b.result(timeout=15)]
            winners = [result for result in results if isinstance(result, dict)]
            conflicts = [result for result in results if isinstance(result, ProjectRevisionConflict)]
            self.assertEqual(len(winners), 1)
            self.assertEqual(len(conflicts), 1)
            self.assertEqual(first_store.history(base["id"]), [winners[0], {**base, "parent_revision": None}])
            revisions = Path(tmp) / base["id"] / "revisions"
            self.assertEqual(sorted(p.name for p in revisions.iterdir()), [base["revision"]])

    def test_failed_stage_leaves_base_readable_and_no_partial_child(self) -> None:
        with TemporaryDirectory() as tmp:
            store = ProjectStore(Path(tmp))
            store.initialize()
            base = store.create(CreateProject.model_validate(definition()))
            original = projects._write_private

            def fail_second_file(path: Path, payload: dict) -> None:
                if path.name == "snapshot.json":
                    raise OSError("controlled write failure")
                original(path, payload)

            with patch.object(projects, "_write_private", fail_second_file):
                with self.assertRaises(ProjectWriteError):
                    store.add_revision(base["id"], AddProjectRevision.model_validate(update(base["revision"])))
            self.assertEqual(store.history(base["id"]), [{**base, "parent_revision": None}])
            self.assertEqual(store.snapshot(base["id"])["html"], BASE_HTML)
            self.assertEqual(list((Path(tmp) / base["id"] / "revisions").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
