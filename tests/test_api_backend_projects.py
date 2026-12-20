"""API/snapshot integration tests. Injected project verifier is a transport seam."""

from __future__ import annotations

import base64
import copy
import json
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from shipready.api import create_app
from shipready.projects import MAX_HTML_BYTES, MAX_PAYLOAD_BYTES


class ProjectApiTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.verifier_calls: list[dict] = []
        self.definition = {
            "name": "Owned local checklist",
            "html": "<!doctype html><h1 data-testid='app:title'>Personal private fixture</h1>",
            "checks": [
                {"id": "title", "title": "A" * 160, "type": "text_contains",
                 "test_id": "app:title", "expected": "checklist"},
                {"id": "viewport", "title": "Viewport", "type": "no_overflow"},
            ],
        }

    async def stub_project(self, project, directory, emit):
        self.verifier_calls.append(project)
        emit({"type": "executor", "message": "Controlled API seam; not a browser test."})
        image = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aJ1sAAAAASUVORK5CYII=")
        cases = []
        refs = []
        for index, check in enumerate(project["checks"], start=1):
            name = check["id"] + ".png"
            (directory / name).write_bytes(image)
            cases.append({"id": check["id"], "title": check["title"], "expected": "Controlled expected.",
                          "actual": "Controlled result.", "status": "PASS", "evidence": [name]})
            refs.append({"case_id": check["id"], "requirement_id": f"LOCAL-{index}",
                         "source": "acceptance-plan.txt", "start_line": index, "end_line": index})
        return {"status": "PASS", "model_mode": "mock", "cases": cases, "requirement_refs": refs}

    def app(self) -> TestClient:
        return TestClient(create_app(data_dir=self.data, project_verifier=self.stub_project))

    def create(self, client: TestClient) -> dict:
        response = client.post("/api/projects", json=self.definition)
        self.assertEqual(response.status_code, 201, response.text)
        metadata = response.json()
        self.assertEqual(set(metadata), {"id", "name", "checks_count", "revision", "created_at"})
        self.assertRegex(metadata["id"], r"^[a-f0-9]{32}$")
        self.assertRegex(metadata["revision"], r"^[a-f0-9]{64}$")
        return metadata

    def wait(self, client: TestClient, run_id: str) -> dict:
        for _ in range(100):
            run = client.get(f"/api/runs/{run_id}").json()
            if run["status"] not in {"QUEUED", "RUNNING"}:
                return run
            time.sleep(0.025)
        raise AssertionError("Project run did not complete")

    def test_registry_persistence_and_privacy(self) -> None:
        with self.app() as client:
            created = self.create(client)
            project_id = created["id"]
            response = client.get("/api/projects")
            self.assertEqual(response.json(), [created])
            self.assertNotIn("Personal private fixture", response.text)
            self.assertEqual(client.get(f"/api/projects/{project_id}").json(), created)
            self.assertEqual(client.get("/api/projects/missing").status_code, 404)
            self.assertEqual(client.get(f"/api/projects/{project_id}/snapshot.json").status_code, 404)
            self.assertEqual(client.post(f"/api/projects/{project_id}/runs", json={"model_mode": "live"}).status_code, 422)
            self.assertEqual(client.post(f"/api/projects/{project_id}/runs?url=x").status_code, 422)
            self.assertEqual(self.verifier_calls, [])
        with self.app() as client:
            self.assertEqual(client.get(f"/api/projects/{project_id}").json(), created)
            metadata_file = self.data / "projects" / project_id / "project.json"
            self.assertNotIn("Personal private fixture", metadata_file.read_text(encoding="utf-8"))

    def test_real_route_forces_mock_and_only_same_project_compares(self) -> None:
        with self.app() as client:
            first, other = self.create(client), self.create(client)
            first_endpoint = f"/api/projects/{first['id']}/runs"
            first_a = client.post(first_endpoint)
            first_b = client.post(first_endpoint, json={})
            other_run = client.post(f"/api/projects/{other['id']}/runs", json={})
            self.assertEqual([first_a.status_code, first_b.status_code, other_run.status_code], [202, 202, 202])
            a, b, different = [self.wait(client, response.json()["id"]) for response in (first_a, first_b, other_run)]
            self.assertEqual(a["fixture"], f"project:{first['id']}")
            self.assertEqual(a["model_mode"], "mock")
            self.assertEqual(a["metadata"]["fixture_revision"], first["revision"])
            self.assertNotIn("Personal private fixture", json.dumps(a))
            self.assertEqual(self.verifier_calls[0]["html"], self.definition["html"])
            comparison_url = f"/api/runs/{b['id']}/compare"
            ok = client.get(comparison_url, params={"baseline": a["id"]})
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.json()["counts"]["UNCHANGED_PASS"], 2)
            cross = client.get(comparison_url, params={"baseline": different["id"]})
            self.assertEqual(cross.status_code, 422)

    def test_edited_local_snapshot_refuses_to_run(self) -> None:
        with self.app() as client:
            project = self.create(client)
            disk = self.data / "projects" / project["id"] / "snapshot.json"
            altered = json.loads(disk.read_text(encoding="utf-8"))
            altered["html"] += "<p>Unexpected local edit</p>"
            disk.write_text(json.dumps(altered), encoding="utf-8")
            response = client.post(f"/api/projects/{project['id']}/runs")
            self.assertEqual(response.status_code, 409)
            self.assertEqual(self.verifier_calls, [])
            self.assertEqual(client.get("/api/runs").json(), [])

    def test_check_shapes_and_no_unbounded_upload(self) -> None:
        with self.app() as client:
            url = "/api/projects"

            def invalid(edit) -> None:
                incoming = copy.deepcopy(self.definition)
                edit(incoming)
                r = client.post(url, json=incoming)
                self.assertEqual(r.status_code, 422, r.text)

            invalid(lambda d: d.update(url="https://example.invalid/input"))
            invalid(lambda d: d["checks"][0].update(command="not-accepted"))
            invalid(lambda d: d["checks"][1].update(test_id=None))
            invalid(lambda d: d["checks"][0].pop("expected"))
            invalid(lambda d: d["checks"][0].update(test_id="a[foo]"))
            invalid(lambda d: d["checks"][0].update(id="CON"))
            invalid(lambda d: d["checks"][0].update(id="title.with.dot"))
            invalid(lambda d: d["checks"].append({**d["checks"][0], "id": "TITLE"}))
            invalid(lambda d: d.update(html="雪" * (MAX_HTML_BYTES // 3 + 1)))
            invalid(lambda d: d.update(checks=[{**d["checks"][0], "id": f"case{i}"} for i in range(13)]))
            malformed_unicode = json.dumps({**self.definition, "html": "\ud800"}, ensure_ascii=True)
            self.assertEqual(client.post(url, content=malformed_unicode, headers={
                "Content-Type": "application/json",
            }).status_code, 422)
            duplicate_json = b'{"name":"A","name":"B","html":"x","checks":[]}'
            self.assertEqual(client.post(url, content=duplicate_json, headers={"Content-Type":"application/json"}).status_code, 422)
            declared_large = client.post(url, content=b"{}", headers={
                "Content-Type": "application/json", "Content-Length": str(MAX_PAYLOAD_BYTES + 1),
            })
            self.assertEqual(declared_large.status_code, 413)
            oversized = client.post(
                url, content=iter([b"x" * (MAX_PAYLOAD_BYTES // 2 + 1)] * 2),
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(oversized.status_code, 413)
            self.assertEqual(client.post(url, content=b"{}", headers={"Content-Type":"text/plain"}).status_code, 415)
            secret = "check-value-should-not-be-echoed"
            response = client.post(url, json={**self.definition, "extra": secret})
            self.assertEqual(response.status_code, 422)
            self.assertNotIn(secret, response.text)
            self.assertEqual(client.get(url).json(), [])


if __name__ == "__main__":
    unittest.main()
