"""Compare two offline HTML revisions against the same manifest."""
from __future__ import annotations

import http.client
import json
import sys
import time

from run_example import FILES, HOST, PORT, TERMINAL, identifier, request

TITLE = "周末出发前 · 同项目版本回归示例"
REGRESSION_CASE = "persist-meeting"


def run(revision_path: str, revision: str, expected: str) -> dict:
    queued = request("POST", f"{revision_path}/runs", {"revision": revision})
    run_id = identifier(queued)
    print(f"Run {run_id} (revision {revision[:12]})", flush=True)
    end = time.monotonic() + 80
    while time.monotonic() < end:
        snapshot = request("GET", f"/api/runs/{run_id}")
        status = snapshot.get("status")
        if status in TERMINAL:
            if status != expected:
                raise RuntimeError(f"Run {run_id} returned {status}; expected {expected}.")
            return snapshot
        time.sleep(0.4)
    raise RuntimeError(f"Run {run_id} is still pending after 80 seconds.")


def main() -> int:
    try:
        checks = json.loads((FILES / "checks.json").read_text(encoding="utf-8"))
        original = request("POST", "/api/projects", {
            "name": TITLE,
            "html": (FILES / "index.html").read_text(encoding="utf-8"),
            "checks": checks,
        })
        project_id = identifier(original)
        path = f"/api/projects/{project_id}"
        baseline = run(path, original["revision"], "PASS")
        changed = request("POST", f"{path}/revisions", {
            "base_revision": original["revision"],
            "html": (FILES / "index-regression.html").read_text(encoding="utf-8"),
            "checks": checks,
        })
        if identifier(changed) != project_id or changed["parent_revision"] != original["revision"]:
            raise RuntimeError("Service did not preserve the expected project lineage.")
        current = run(path, changed["revision"], "FAIL")
        current_id, baseline_id = identifier(current), identifier(baseline)
        compare = f"/api/runs/{current_id}/compare?baseline={baseline_id}"
        comparison = request("GET", compare)
        seen = {row["id"]: row["category"] for row in comparison["cases"]}
        expected = {
            check["id"]: "REGRESSION" if check["id"] == REGRESSION_CASE else "UNCHANGED_PASS"
            for check in checks
        }
        print(f"Comparison: http://{HOST}:{PORT}{compare}")
        if comparison.get("status") != "COMPARED" or seen != expected:
            raise RuntimeError(f"Unexpected classifications: {seen}.")
        print("Verified example: one regression in save-and-reload, four unchanged passes.")
        return 0
    except (OSError, ValueError, RuntimeError, KeyError, http.client.HTTPException) as exc:
        print(f"Revision example did not complete: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
