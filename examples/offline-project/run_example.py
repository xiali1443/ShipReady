"""Run one bundled ShipReady example through the local HTTP interface."""
from __future__ import annotations

import argparse
import http.client
import json
import re
import sys
import time
from pathlib import Path

FILES = Path(__file__).parent
HOST = "127.0.0.1"
PORT = 7860
TERMINAL = {"PASS", "FAIL", "PARTIAL", "UNVERIFIED", "BLOCKED", "CANCELLED"}
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")


def request(method: str, path: str, body: dict | None = None) -> dict:
    connection = http.client.HTTPConnection(HOST, PORT, timeout=8)
    try:
        payload = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {} if body is None else {"Content-Type": "application/json"}
        connection.request(method, path, body=payload, headers=headers)
        response = connection.getresponse()
        data = response.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            raise RuntimeError("Local response exceeded expected size.")
        if not 200 <= response.status < 300:
            raise RuntimeError(f"{method} {path} returned HTTP {response.status}.")
        value = json.loads(data)
        if not isinstance(value, dict):
            raise RuntimeError(f"{method} {path} did not return an object.")
        return value
    finally:
        connection.close()


def identifier(snapshot: dict) -> str:
    value = snapshot.get("id")
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise RuntimeError("Local service did not return a valid ID.")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--negative", action="store_true", help="Use one intentionally incorrect expectation.")
    selectors = parser.parse_args()
    checks_file = FILES / ("checks-negative.json" if selectors.negative else "checks.json")
    expect = "FAIL" if selectors.negative else "PASS"
    try:
        project = request("POST", "/api/projects", {
            "name": "周末出发前 · 故意不匹配" if selectors.negative else "周末出发前 · 正常验收",
            "html": (FILES / "index.html").read_text(encoding="utf-8"),
            "checks": json.loads(checks_file.read_text(encoding="utf-8")),
        })
        project_id = identifier(project)
        run_id = identifier(request("POST", f"/api/projects/{project_id}/runs", {}))
        print(f"Project {project_id}; Run {run_id}", flush=True)
        end = time.monotonic() + 80
        while time.monotonic() < end:
            snapshot = request("GET", f"/api/runs/{run_id}")
            if snapshot.get("status") in TERMINAL:
                print(f"Run result: {snapshot['status']}; expected example result: {expect}")
                for case in snapshot.get("cases", []):
                    print(f"  {case.get('id')}: {case.get('status')}")
                print(f"Report: http://{HOST}:{PORT}/api/runs/{run_id}/report.html")
                return 0 if snapshot["status"] == expect else 1
            time.sleep(0.4)
        raise RuntimeError("Local run is still pending after 80 seconds. Check the ShipReady workbench.")
    except (OSError, ValueError, RuntimeError, http.client.HTTPException) as exc:
        print(f"Example did not complete: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
