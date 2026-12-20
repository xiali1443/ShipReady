"""Shared bootstrap for the Windows and Unix launchers."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterator

ROOT = Path(__file__).resolve().parents[1]
VENV = ROOT / ".venv"
FRONTEND = ROOT / "frontend"
DIST = FRONTEND / "dist"
RUNTIME_PYTHON = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
DOTENV = ROOT / ".env"
CACHE_DIR = ROOT / ".shipready_deps"
BUILD_CACHE = CACHE_DIR / "workbench-build.json"
INSTALL_CACHE = VENV / ".shipready-python.json"
LOCKFILE = ROOT / "requirements.lock"
CONFIG_NAMES = ("SHIPREADY_PORT", "SHIPREADY_CHROMIUM_EXECUTABLE", "PLAYWRIGHT_BROWSERS_PATH")
WINDOWS = os.name == "nt"
CACHE_SCHEMA = 1


class StartupError(RuntimeError):
    """An actionable launcher error, without spilling configuration values."""


def log(message: str) -> None:
    print(f"[shipready] {message}", flush=True)


def _pins_are_ready() -> bool:
    # Runtime packages are deliberately checked inside .venv, not in system Python.
    from importlib.metadata import version
    from importlib.util import find_spec
    from packaging.requirements import Requirement

    if sys.version_info[:2] != (3, 12):
        return False
    try:
        for line in LOCKFILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            need = Requirement(line)
            if (need.marker is None or need.marker.evaluate()) and not need.specifier.contains(
                version(need.name), prereleases=True,
            ):
                return False
        return all(find_spec(name) for name in ("uvicorn", "fastapi", "playwright", "dotenv"))
    except (ValueError, ImportError):
        return False


def _local_config() -> dict[str, str]:
    from dotenv import dotenv_values

    values = dotenv_values(DOTENV, encoding="utf-8-sig", verbose=False) if DOTENV.is_file() else {}
    return {key: value for key in CONFIG_NAMES if (value := os.environ.get(key, values.get(key))) is not None}


def _browser_probe() -> int:
    from playwright.sync_api import Error, sync_playwright

    executable = os.environ.get("SHIPREADY_CHROMIUM_EXECUTABLE") or None
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=executable, timeout=12_000, chromium_sandbox=True)
            browser.close()
    except Error as exc:
        if not executable and "Executable doesn't exist at" in str(exc):
            return 3  # installation, not an OS/browser startup failure
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def _serve(port: str) -> int:
    # Don't import the app in system Python, and honor .env without overriding process variables.
    from dotenv import load_dotenv
    import uvicorn

    if DOTENV.is_file():
        load_dotenv(DOTENV, encoding="utf-8-sig", override=False)
    config = uvicorn.Config("shipready.api:app", host="127.0.0.1", port=int(port))
    server = uvicorn.Server(config)
    if WINDOWS:
        signal.signal(signal.SIGBREAK, lambda _signum, frame: server.handle_exit(signal.SIGINT, frame))
    server.run()
    return 0 if server.started else 1


def _runtime(action: str, *args: str) -> list[str]:
    return [str(RUNTIME_PYTHON), "-m", "scripts.launch", action, *args]


def _safe_install_env() -> dict[str, str]:
    # pip, npm and the browser installer do not need a model credential.
    return {key: value for key, value in os.environ.items() if key.upper() != "SHIPREADY_API_KEY"}


def _run(command: list[str], phase: str, *, cwd: Path = ROOT, env: dict[str, str] | None = None) -> None:
    try:
        completed = subprocess.run(command, cwd=cwd, env=_safe_install_env() if env is None else env, check=False)
    except OSError as exc:
        raise StartupError(f"{phase} could not start ({exc.strerror or exc}).") from None
    if completed.returncode:
        raise StartupError(f"{phase} failed (exit {completed.returncode}); see the output above.")


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _contents_digest(paths: list[Path]) -> str:
    inventory = {path.relative_to(ROOT).as_posix(): _digest(path) for path in paths}
    return hashlib.sha256(json.dumps(inventory, sort_keys=True).encode("utf-8")).hexdigest()


def _cache(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _record(path: Path, value: dict) -> None:
    # A failed check must never be interpreted as a successful cached preparation.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as staging:
        pending = Path(staging.name)
        try:
            json.dump(value, staging, sort_keys=True)
        except BaseException:
            staging.close()
            pending.unlink(missing_ok=True)
            raise
    try:
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


@contextlib.contextmanager
def _setup_lock() -> Iterator[None]:
    CACHE_DIR.mkdir(exist_ok=True)
    with (CACHE_DIR / "launch.lock").open("a+b") as owner:
        if WINDOWS:
            import msvcrt

            # Lock a fixed byte, including when opening an empty previous lock file.
            owner.seek(0)
            try:
                msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise StartupError("Another ShipReady window is preparing this copy. Wait for it to finish.") from None
            try:
                yield
            finally:
                owner.seek(0)
                msvcrt.locking(owner.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StartupError("Another ShipReady window is preparing this copy. Wait for it to finish.") from None
            yield


def _python_ready(force: bool) -> None:
    if sys.version_info[:2] != (3, 12):
        raise StartupError("Python 3.12 is required; set SHIPREADY_PYTHON to its executable if needed.")
    if not RUNTIME_PYTHON.is_file():
        if VENV.exists() and any(VENV.iterdir()):
            raise StartupError("The existing .venv is incomplete; move it aside before retrying.")
        log("Creating the local Python environment.")
        _run([sys.executable, "-m", "venv", str(VENV)], "Python environment creation")
    stamp = {"schema": CACHE_SCHEMA, "lock": _digest(LOCKFILE)}
    pins = _runtime("--internal-check-pins")
    if not force and _cache(INSTALL_CACHE) == stamp and subprocess.run(
        pins, env=_safe_install_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    ).returncode == 0:
        log("Python dependencies ready (cached).")
        return
    runtime_check = subprocess.run(
        [str(RUNTIME_PYTHON), "-c", "import sys; sys.exit(sys.version_info[:2] != (3, 12))"],
        env=_safe_install_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
    if runtime_check.returncode:
        raise StartupError("The existing .venv no longer runs Python 3.12; move it aside before retrying.")
    INSTALL_CACHE.unlink(missing_ok=True)
    log("Installing Python dependencies from requirements.lock.")
    command = [str(RUNTIME_PYTHON), "-m", "pip", "install", "--disable-pip-version-check", "-r", str(LOCKFILE)]
    if force:
        command.append("--force-reinstall")
    _run(command, "Python dependency installation")
    _run(pins, "Locked Python dependency verification")
    _record(INSTALL_CACHE, stamp)


def _prepare_browser(config: dict[str, str]) -> None:
    env = _safe_install_env()
    env.update(config)
    explicit = config.get("SHIPREADY_CHROMIUM_EXECUTABLE")
    if explicit and (not Path(explicit).is_absolute() or not Path(explicit).is_file()):
        raise StartupError("SHIPREADY_CHROMIUM_EXECUTABLE must refer to an existing absolute executable path.")
    probe = _runtime("--internal-browser-probe")
    outcome = subprocess.run(probe, env=env, check=False).returncode
    if outcome == 0:
        log("Chromium ready (configured executable)." if explicit else "Chromium ready (cached).")
        return
    if outcome != 3 or explicit:
        raise StartupError("Chromium could not start. Check the browser path or its operating-system dependencies.")
    log("Installing Playwright Chromium.")
    _run([str(RUNTIME_PYTHON), "-m", "playwright", "install", "chromium"], "Chromium installation", env=env)
    _run(probe, "Chromium startup verification", env=env)
    log("Chromium ready.")


def _tree(directory: Path) -> list[Path]:
    return sorted(path for path in directory.rglob("*") if path.is_file())


def _prepare_frontend(force: bool) -> None:
    lock_inputs = [FRONTEND / filename for filename in ("package.json", "package-lock.json")]
    build_inputs = lock_inputs + [FRONTEND / filename for filename in ("index.html", "tsconfig.json", "vite.config.ts")]
    for directory in (FRONTEND / "src", FRONTEND / "public", ROOT / "examples" / "offline-project"):
        build_inputs.extend(_tree(directory))
    expected = {"schema": CACHE_SCHEMA, "inputs": _contents_digest(build_inputs)}
    index = DIST / "index.html"
    if not force and index.is_file():
        prior = _cache(BUILD_CACHE)
        if prior.get("inputs") == expected["inputs"] and prior.get("schema") == CACHE_SCHEMA:
            if prior.get("outputs") == _contents_digest(_tree(DIST)):
                log("Workbench build ready (cached).")
                return
    npm = shutil.which("npm.cmd" if WINDOWS else "npm")
    node = shutil.which("node")
    if npm is None or node is None:
        raise StartupError("Node.js 22.12 or newer and npm are required to build the workbench.")
    node_version = subprocess.check_output([node, "-p", "process.versions.node"], text=True).strip()
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", node_version)
    if not match or tuple(map(int, match.groups())) < (22, 12, 0):
        raise StartupError("Node.js 22.12 or newer is required to build the workbench.")
    npm_cache = FRONTEND / "node_modules" / ".shipready-npm.json"
    node_stamp = {"schema": CACHE_SCHEMA, "lock": _contents_digest(lock_inputs), "node": node_version}
    node_modules_ready = (FRONTEND / "node_modules" / "vite" / "bin" / "vite.js").is_file() and (
        FRONTEND / "node_modules" / "vue-tsc" / "bin" / "vue-tsc.js"
    ).is_file()
    if force or not node_modules_ready or _cache(npm_cache) != node_stamp:
        npm_cache.unlink(missing_ok=True)
        log("Installing workbench dependencies from package-lock.json.")
        _run([npm, "ci", "--no-audit", "--no-fund"], "Workbench dependency installation", cwd=FRONTEND)
        _record(npm_cache, node_stamp)
    BUILD_CACHE.unlink(missing_ok=True)
    log("Building the workbench.")
    _run([npm, "run", "build"], "Workbench build", cwd=FRONTEND)
    if not index.is_file():
        raise StartupError("The workbench build did not produce frontend/dist/index.html.")
    _record(BUILD_CACHE, {**expected, "outputs": _contents_digest(_tree(DIST))})
    log("Workbench build ready.")


def _port(value: str) -> str:
    if re.fullmatch(r"[1-9][0-9]{0,4}", value) is None or int(value) > 65535:
        raise StartupError("Invalid port; use an integer from 1 to 65535.")
    return value


def _wait_on_windows(command: list[str]) -> int:
    old_break_handler = signal.getsignal(signal.SIGBREAK)

    def interrupted(_signum: int | None, _frame: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGBREAK, interrupted)
    try:
        with subprocess.Popen(command, cwd=ROOT) as server:
            try:
                return server.wait()
            except KeyboardInterrupt:
                # The console signal reaches this child too. Only stop OUR child if it doesn't exit.
                try:
                    return server.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    server.terminate()
                    return server.wait(timeout=8)
    finally:
        signal.signal(signal.SIGBREAK, old_break_handler)


def main() -> int:
    os.chdir(ROOT)
    if sys.argv[1:] == ["--internal-check-pins"]:
        return 0 if _pins_are_ready() else 1
    if sys.argv[1:] == ["--internal-config"]:
        print(json.dumps(_local_config()))
        return 0
    if sys.argv[1:] == ["--internal-browser-probe"]:
        return _browser_probe()
    if len(sys.argv) == 3 and sys.argv[1] == "--internal-serve":
        try:
            return _serve(_port(sys.argv[2]))
        except KeyboardInterrupt:
            return 130

    parser = argparse.ArgumentParser(description="Prepare and start the loopback-only ShipReady workbench.")
    parser.add_argument("--setup-only", action="store_true", help="Prepare and verify dependencies without starting a server.")
    parser.add_argument("--rebuild", action="store_true", help="Refresh locked Python/Node dependencies and rebuild the workbench.")
    parser.add_argument("--port", help="Loopback port (default: SHIPREADY_PORT or 7860).")
    args = parser.parse_args()

    try:
        if args.port is not None:
            _port(args.port)
        with _setup_lock():
            _python_ready(args.rebuild)
            config = json.loads(subprocess.check_output(_runtime("--internal-config"), text=True, env=_safe_install_env()))
            port = _port(args.port if args.port is not None else config.get("SHIPREADY_PORT", "7860"))
            _prepare_browser(config)
            _prepare_frontend(args.rebuild)
        if args.setup_only:
            log("Setup complete. No server was started.")
            return 0
        log(f"Starting ShipReady at http://127.0.0.1:{port} (Ctrl+C to stop).")
        command = _runtime("--internal-serve", port)
        if WINDOWS:
            return _wait_on_windows(command)
        os.execv(command[0], command)
        return 0
    except KeyboardInterrupt:
        log("Stopped.")
        return 130
    except (StartupError, OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"[shipready] Startup stopped: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
