"""Qualify v0.4 data upgrade and restore using disposable loopback services.

From a clone with the v0.4.0 tag and ShipReady's dependencies installed:

    python -m qa.upgrade_restore_smoke --chromium /absolute/path/to/chromium

Omit --chromium to use Playwright's installed browser. This POSIX smoke test
creates its own data, never opens the operator's live data directory, and
stops the release before taking the backup. It doesn't modify the checkout.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import quote

from qa.benchmark import (
    CheckFailure,
    Client,
    check_fixture,
    load_truth,
    png_dimensions,
    require,
)
from qa.regression_smoke import write_json
from qa.revision_smoke import FORWARD, compare, health, payload, project_path, register, run_project


REPO = Path(__file__).resolve().parent.parent
LEGACY_TAG = "v0.4.0"
LEGACY_VERSION = "0.4.0"
ENVIRONMENT = {
    "HOME", "LANG", "LC_ALL", "LD_LIBRARY_PATH", "PATH",
    "PLAYWRIGHT_BROWSERS_PATH", "TEMP", "TMP", "TMPDIR", "TZ", "XDG_CACHE_HOME",
}


def digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def extract_release(root: Path) -> tuple[Path, str]:
    archive = root / "v04.tar"
    with archive.open("xb") as handle:
        subprocess.run(["git", "archive", "--format=tar", LEGACY_TAG], cwd=REPO, stdout=handle, check=True)
    tree = root / "v04-release"
    tree.mkdir()
    with tarfile.open(archive, "r:") as contents:
        contents.extractall(tree, filter="data")
    commit = subprocess.check_output(["git", "rev-parse", f"{LEGACY_TAG}^{{commit}}"], cwd=REPO, text=True).strip()
    return tree, commit


@contextmanager
def service(code: Path, data: Path, version: str, log: Path, chromium: Path | None):
    # Only the checkout and the disposable fixture state are exposed to the
    # server. In particular, inherit no model key or provider configuration.
    env = {name: val for name, val in os.environ.items() if name in ENVIRONMENT}
    env.update({
        "PYTHONDONTWRITEBYTECODE": "1",
        "SHIPREADY_DATA_DIR": str(data),
        "SHIPREADY_LIVE_ENABLED": "0",
    })
    if chromium:
        env["SHIPREADY_CHROMIUM_EXECUTABLE"] = str(chromium)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.listen()
        fd = listener.fileno()
        handle = log.open("xb")
        try:
            process = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "shipready.api:app", "--fd", str(fd), "--no-access-log"],
                cwd=code, env=env, pass_fds=(fd,), stdout=handle, stderr=subprocess.STDOUT,
            )
        finally:
            handle.close()
    stopped_cleanly = False
    failure = True
    try:
        client = Client(port, 3)
        deadline = monotonic() + 18
        while monotonic() < deadline:
            require(process.poll() is None, f"ShipReady {version} stopped before it was ready.")
            try:
                health(client, version)
            except (OSError, HTTPException):
                sleep(.12)
            else:
                break
        else:
            raise CheckFailure(f"ShipReady {version} did not become ready.")
        yield Client(port, 10)
        failure = False
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=15)
                stopped_cleanly = b"Application shutdown complete" in log.read_bytes()
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if failure:
            excerpt = log.read_bytes()[-4000:].decode("utf-8", "replace").strip()
            if excerpt:
                print(f"Service {version} log:\n{excerpt}", file=sys.stderr)
        else:
            require(stopped_cleanly, f"ShipReady {version} did not shut down cleanly; backup/restore cannot be qualified.")


def tree_inventory(root: Path) -> dict[str, str]:
    files = {}
    for path in sorted(root.rglob("*")):
        require(not path.is_symlink(), "unexpected symlink in disposable service data")
        if path.is_file():
            with path.open("rb") as handle:
                files[path.relative_to(root).as_posix()] = hashlib.file_digest(handle, "sha256").hexdigest()
    require("runs.sqlite3" in files, "no database in stopped service data")
    return files


def snapshot(client: Client, run_id: str) -> dict[str, str]:
    base = f"/api/runs/{run_id}"
    report = client.json(base)
    require(report.get("model_mode") == "mock" and report.get("id") == run_id, "report identity or mode changed")
    out = {}
    for name, mime in [
        ("report.json", "application/json"), ("report.html", "text/html"), ("FIX_TASKS.md", "text/markdown"),
    ]:
        kind, body = client.request(f"{base}/{name}")
        require(kind == mime and bool(body), f"{run_id}: missing {name}")
        if name == "report.json":
            require(json.loads(body) == report, f"{run_id}: report endpoint differs from run detail")
        out[name] = digest(body)
    names = sorted({name for case in report["cases"] for name in case["evidence"]})
    require(any(name.endswith(".png") for name in names), f"{run_id}: no real browser screenshots")
    for name in names:
        target = "artifacts/" + quote(name, safe="")
        kind, body = client.request(f"{base}/{target}")
        require(bool(body), f"{run_id}: empty saved evidence {name}")
        if name.endswith(".png"):
            require(kind == "image/png", f"{run_id}: wrong screenshot MIME type")
            png_dimensions(body)
        elif name.endswith(".json"):
            require(kind == "application/json" and isinstance(json.loads(body), dict),
                    f"{run_id}: invalid JSON evidence {name}")
        out[target] = digest(body)
    return out


def existing_comparison(client: Client, baseline: str, current: str) -> dict[str, str]:
    compare(client, baseline, current, FORWARD)
    base = f"/api/runs/{current}/compare"
    return {
        kind: digest(client.request(f"{base}{ext}?baseline={baseline}")[1])
        for kind, ext in (("comparison.json", ""), ("comparison.md", ".md"))
    }


def qualify(chromium: Path | None, candidate_version: str) -> dict:
    with TemporaryDirectory(prefix="shipready-upgrade-") as scratch:
        root = Path(scratch)
        release, commit = extract_release(root)
        data, backup, restored = (root / name for name in ("working-data", "stopped-backup", "restored-data"))
        with service(release, data, LEGACY_VERSION, root / "v04.log", chromium) as client:
            require(client.json("/api/runs") == [] and client.json("/api/projects") == [], "initial data is not empty")
            bundled = check_fixture(client, "good", load_truth()["good"], 70)
            require(not bundled["checks_failed"],
                    f'legacy bundled browser qualification failed: {bundled["checks_failed"]}')
            project = register(client, name="QA Transit Kiosk · backup and restore")
            path = project_path(project)
            first = run_project(client, project, project["revision"], "old")
            revision = client.json(f"{path}/revisions", payload=payload("new", project["revision"]), good=(201,))
            second = run_project(client, project, revision["revision"], "new")
            ids = [bundled["run_id"], first["id"], second["id"]]
            history = {ident: snapshot(client, ident) for ident in ids}
            catalog = client.json(f"{path}/revisions")
            pair = existing_comparison(client, first["id"], second["id"])
        stopped = tree_inventory(data)
        shutil.copytree(data, backup)
        require(tree_inventory(backup) == stopped, "stopped backup differs from the source directory")

        def replay(client: Client, upgrade_only: str | None = None) -> dict:
            listed = {row["id"] for row in client.json("/api/runs")}
            require(listed == set(ids), "restored/upgraded run catalog does not match the backup")
            if upgrade_only:
                client.request(f"/api/runs/{upgrade_only}", good=(404,))
            require(client.json(f"{path}/revisions") == catalog, "stored revision catalog changed")
            require(client.json(path)["revision"] == second["revision"], "historical rerun would use wrong latest version")
            for ident in ids:
                actual = snapshot(client, ident)
                differing = [key for key in set(actual) | set(history[ident]) if actual.get(key) != history[ident].get(key)]
                require(not differing, f"{ident}: historical byte changes: {', '.join(sorted(differing))}")
            require(existing_comparison(client, first["id"], second["id"]) == pair,
                    "historical comparison JSON or Markdown changed bytes")
            rerun = run_project(client, project, first["revision"], "old")
            require(rerun["id"] not in ids, "archived rerun reused an existing record")
            require(client.json(path)["revision"] == second["revision"], "rerunning old revision changed the latest one")
            return rerun

        with service(REPO, data, candidate_version, root / "upgrade.log", chromium) as client:
            upgrade = replay(client)
        shutil.copytree(backup, restored)
        require(tree_inventory(restored) == stopped, "restore copy differs from stopped backup")
        with service(REPO, restored, candidate_version, root / "restore.log", chromium) as client:
            restore = replay(client, upgrade["id"])
        require(tree_inventory(backup) == stopped, "an upgrade or restore wrote into the backup")
        require(upgrade["id"] != restore["id"], "historical reruns were not independent")
        return {
            "checked_at_utc": datetime.now(timezone.utc).isoformat(),
            "source_release": LEGACY_TAG,
            "source_commit": commit,
            "candidate_version": candidate_version,
            "scope": "Disposable synthetic functional fixtures only; real browser, no live model.",
            "stopped_data_files_copied": len(stopped),
            "historical_runs_replayed_per_candidate": len(ids),
            "historical_reports_byte_identical_per_candidate": 3 * len(ids),
            "historical_comparison_exports_byte_identical_per_candidate": len(pair),
            "historical_screenshots_byte_identical_per_candidate": sum(
                filename.endswith(".png") for files in history.values() for filename in files
            ),
            "historical_other_artifacts_byte_identical_per_candidate": sum(
                filename.startswith("artifacts/") and not filename.endswith(".png")
                for files in history.values() for filename in files
            ),
            "project_revisions_restored": len(catalog),
            "restored_copy_excludes_upgrade_only_run": True,
            "backup_unchanged": True,
            "upgrade_rerun": upgrade,
            "independent_restore_rerun": restore,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium", type=Path, help="optional absolute path to a local Chromium executable")
    parser.add_argument("--candidate-version", default="0.5.0", help="expected version in the current checkout")
    parser.add_argument("--output", type=Path, help="write a new JSON result file, without overwriting")
    args = parser.parse_args()
    try:
        require(os.name == "posix", "automatic stopped-process copy requires POSIX; use the documented manual procedure elsewhere")
        chromium = args.chromium if args.chromium is not None else (
            Path(os.environ["SHIPREADY_CHROMIUM_EXECUTABLE"]) if "SHIPREADY_CHROMIUM_EXECUTABLE" in os.environ else None
        )
        if chromium is not None:
            require(chromium.is_absolute() and chromium.is_file(), "Chromium must be an existing absolute file")
        if args.output is not None:
            require(not args.output.exists(), "result file already exists")
        result = qualify(chromium, args.candidate_version)
        if args.output is not None:
            write_json(args.output, result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (CheckFailure, HTTPException, OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        print(f"Upgrade/restore qualification failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
