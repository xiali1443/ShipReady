"""Qualify the real ShipReady launcher on a disposable machine/CI job.

Runs only known, QA-owned synthetic browser fixtures. Port 7860 must be
unused. No existing app, .env, Git credentials or project data is copied.
Run the matching mode on native Windows/Linux or with a real Docker daemon.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4
from zipfile import ZipFile

from qa.benchmark import CheckFailure, Client, check_fixture, load_truth, require
from qa.regression_smoke import write_json
from qa.revision_smoke import FORWARD, compare, payload, project_path, register, run_project, snapshot
from shipready import __version__


REPO = Path(__file__).resolve().parents[1]
ADDRESS = '127.0.0.1'
PORT = 7860
LOCAL_DATA_NAME = '本机 Store'
SOURCE_FILES = (
    '.dockerignore', '.env.example', '.gitattributes', '.gitignore', 'Dockerfile', 'compose.yaml',
    'requirements.lock', 'requirements.txt', 'Start-ShipReady.cmd', 'start.sh',
)
SOURCE_DIRS = ('shipready', 'frontend', 'examples', 'scripts', 'docker')
NEVER_COPY = shutil.ignore_patterns(
    '.env*', '.git', '.venv', 'node_modules', 'dist', '__pycache__', '.pytest_cache',
    '.mypy_cache', '.shipready_deps', 'var', '*.sqlite*', '*.log',
)
ENV_ALLOW = {
    'PATH', 'PATHEXT', 'SYSTEMROOT', 'SYSTEMDRIVE', 'COMSPEC', 'WINDIR', 'USERPROFILE', 'LOCALAPPDATA',
    'APPDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROGRAMDATA', 'HOMEDRIVE', 'HOMEPATH',
    'TEMP', 'TMP', 'TMPDIR', 'HOME', 'LANG', 'LANGUAGE', 'LC_ALL', 'TERM', 'TZ', 'CI',
    'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'ALL_PROXY', 'SSL_CERT_FILE', 'SSL_CERT_DIR',
    'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE', 'NODE_EXTRA_CA_CERTS', 'PIP_CERT', 'PLAYWRIGHT_BROWSERS_PATH',
    'SHIPREADY_CHROMIUM_EXECUTABLE', 'PIP_CACHE_DIR', 'NPM_CONFIG_CACHE',
}
DOCKER_SANDBOX_PROBE = """\
import asyncio
import sys
from playwright.async_api import async_playwright
from shipready.project_runner import _open_sandboxed_browser

async def probe():
    async with asyncio.timeout(24):
        async with async_playwright() as playwright:
            browser = await _open_sandboxed_browser(playwright)
            try:
                print(f"Sandboxed Chromium launched: {browser.version}", flush=True)
            finally:
                await browser.close()

try:
    asyncio.run(probe())
except Exception as exc:
    print(f"ShipReady sandbox probe FAILED: {type(exc).__name__}", file=sys.stderr, flush=True)
    raise
else:
    print("ShipReady sandbox probe PASSED", flush=True)
"""


def stage_source(destination: Path, *, git_archive: bool) -> str | None:
    destination.mkdir()
    if git_archive:
        revision = subprocess.check_output(['git', 'rev-parse', '--verify', 'HEAD^{commit}'], cwd=REPO, text=True).strip()
        require(re.fullmatch(r'[a-f0-9]{40,64}', revision) is not None, 'unable to identify the exact archive commit')
        archive = destination.parent / 'shipready-release-source.zip'
        subprocess.run(['git', 'archive', '--format=zip', '-o', str(archive), revision], cwd=REPO,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=90, check=True)
        # The only archive accepted here is from the trusted local checkout.
        # No user-supplied path or uploaded archive is accepted.
        with ZipFile(archive) as zipped:
            zipped.extractall(destination)
        require(not (destination / '.env').exists(), 'a committed .env unexpectedly appeared in the release source')
        return revision
    for name in SOURCE_FILES:
        source = REPO / name
        if source.is_file():
            shutil.copy2(source, destination / name)
    for name in SOURCE_DIRS:
        source = REPO / name
        if source.is_dir():
            shutil.copytree(source, destination / name, ignore=NEVER_COPY)
    return None


def launch_env(base: Path, mode: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key.upper() in ENV_ALLOW}
    env.setdefault('PIP_CACHE_DIR', str(base / 'pip-cache'))
    if not any(key.upper() == 'NPM_CONFIG_CACHE' for key in env):
        env['npm_config_cache'] = str(base / 'npm-cache')
    if mode == 'linux':
        env['PYTHON'] = sys.executable
    if mode == 'windows':
        env['SHIPREADY_NO_PAUSE'] = '1'
    env['PYTHONUNBUFFERED'] = '1'
    # Do not import global provider settings, credentials, test data directories
    # or port overrides. The staged .env below is the only app configuration.
    return env


def port_open() -> bool:
    with socket.socket() as sock:
        sock.settimeout(.4)
        return sock.connect_ex((ADDRESS, PORT)) == 0


def await_closed() -> None:
    deadline = monotonic() + 15
    while port_open() and monotonic() < deadline:
        sleep(.15)
    require(not port_open(), 'loopback port did not close after stopping the tested service')


def safe_log(data: str) -> str:
    data = re.sub(r'(?i)((?:https?|socks5h?)://)[^\s/@]+(?::[^\s/@]*)?@', r'\1[redacted]@', data)
    return re.sub(r'\bsk-[A-Za-z0-9_-]{15,}\b', '[redacted]', data)


class Launcher:
    def __init__(self, mode: str, source: Path, work: Path, log_dir: Path, timeout: float):
        self.mode, self.source, self.work, self.log_dir, self.timeout = mode, source, work, log_dir, timeout
        self.env = launch_env(work, mode)
        self.proc: subprocess.Popen | None = None
        self.log_files: list[Path] = []
        self.compose = ['docker', 'compose', '--project-name', 'shipreadyqa' + uuid4().hex[:12]]
        self.compose_started = False
        config = ['SHIPREADY_LIVE_ENABLED=0']
        if mode == 'docker':
            config.append('SHIPREADY_HOST_PORT=7860')
        else:
            config.append(f'SHIPREADY_DATA_DIR="{LOCAL_DATA_NAME}"')
        (source / '.env').write_text('\n'.join(config) + '\n', encoding='utf-8')

    def log_path(self, name: str) -> Path:
        path = self.log_dir / (name + '.log')
        self.log_files.append(path)
        return path

    def compose_command(self, args: list[str], log: str, timeout: float, check: bool = True) -> subprocess.CompletedProcess:
        path = self.log_path(log)
        with path.open('wb') as stream:
            return subprocess.run(self.compose + args, cwd=self.source, env=self.env, stdin=subprocess.DEVNULL,
                                  stdout=stream, stderr=subprocess.STDOUT, timeout=timeout, check=check)

    def start(self, phase: str, rebuild: bool) -> None:
        require(not port_open(), f'{ADDRESS}:{PORT} is occupied; refusing to run the platform smoke on an existing service')
        if self.mode == 'docker':
            self.compose_started = True
            args = ['up', '--wait', '--wait-timeout', '120']
            if rebuild:
                args.append('--build')
            self.compose_command(args, phase, self.timeout)
            return
        if self.mode == 'windows':
            command = [self.env.get('COMSPEC', 'cmd.exe'), '/D', '/C', 'call', str(self.source / 'Start-ShipReady.cmd')]
            flags = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP}
        else:
            command = ['bash', str(self.source / 'start.sh')]
            flags = {'start_new_session': True}
        with self.log_path(phase).open('wb') as stream:
            self.proc = subprocess.Popen(command, cwd=self.work, env=self.env, stdin=subprocess.DEVNULL,
                                         stdout=stream, stderr=subprocess.STDOUT, **flags)

    def ready(self, client: Client, version: str) -> float:
        started_at = monotonic()
        deadline = started_at + self.timeout
        while monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise CheckFailure(f'launcher exited before readiness (status {self.proc.returncode})')
            try:
                info = client.json('/api/health')
            except (CheckFailure, OSError):
                sleep(.5)
                continue
            require(info.get('status') == 'ok' and info.get('version') == version
                    and info.get('live_configured') is False, f'unexpected health payload: {info!r}')
            return round(monotonic() - started_at, 3)
        raise CheckFailure(f'launcher did not become healthy in {self.timeout:g}s')

    def restarted_from_cache(self) -> None:
        if self.mode == 'docker':
            return
        raw = (self.log_dir / 'restart-launch.log').read_text(encoding='utf-8', errors='replace')
        require('Python dependencies ready (cached).' in raw and 'Workbench build ready (cached).' in raw
                and ('Chromium ready (cached).' in raw or bool(self.env.get('SHIPREADY_CHROMIUM_EXECUTABLE'))),
                'source launcher restart did not confirm Python, Chromium and frontend cache reuse')

    def probe_data_ownership(self) -> str:
        tail = ['-m', 'uvicorn', 'shipready.api:app', '--host', ADDRESS, '--port', '0']
        if self.mode == 'docker':
            self.compose_command(
                ['exec', '-T', 'shipready', 'python', '-c', 'import os; assert os.geteuid() == 10001; print(os.geteuid())'],
                'container-runtime-user', 20,
            )
            blocked = self.compose_command(['exec', '-T', 'shipready', 'python'] + tail, 'data-ownership', 20, check=False)
        else:
            py = self.source / ('.venv/Scripts/python.exe' if self.mode == 'windows' else '.venv/bin/python')
            with self.log_path('data-ownership').open('wb') as stream:
                blocked = subprocess.run([str(py), *tail, '--env-file', '.env'], cwd=self.source, env=self.env,
                                         stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                                         timeout=20, check=False)
        log = (self.log_dir / 'data-ownership.log').read_text(encoding='utf-8', errors='replace')
        require(blocked.returncode != 0 and 'ShipReady data directory is already in use.' in log,
                'second backend against the same storage was not refused by the data lock')
        return 'second backend against the same store refused'

    def stop(self, phase: str, cleanup: bool = False) -> None:
        if self.mode == 'docker':
            if not self.compose_started:
                return
            try:
                self.compose_command(['logs', '--no-color', '--tail', '120', 'shipready'], phase + '-server', 30, check=False)
            finally:
                args = ['down', '--remove-orphans']
                if cleanup:
                    args.append('--volumes')
                self.compose_command(args, phase + '-down', 120)
                if cleanup:
                    self.compose_started = False
            await_closed()
            return
        proc = self.proc
        if proc is None:
            return
        if self.mode == 'windows':
            if proc.poll() is None:
                # Kill the owned cmd tree together; terminating cmd alone can
                # leave Uvicorn plus its listening port alive on Windows.
                with self.log_path(phase + '-taskkill').open('wb') as stream:
                    killed = subprocess.run(['taskkill.exe', '/PID', str(proc.pid), '/T', '/F'], env=self.env,
                                            stdout=stream, stderr=subprocess.STDOUT, timeout=30, check=False)
                require(killed.returncode == 0 or proc.poll() is not None, 'could not stop the Windows launcher tree')
            proc.wait(timeout=20)
        else:
            # The isolated process group belongs only to this harness.
            try:
                os.killpg(proc.pid, signal.SIGINT)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)
        await_closed()
        self.proc = None


class AssetLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.entrypoints: dict[str, str] = {}

    def handle_starttag(self, tag: str, fields: list[tuple[str, str | None]]) -> None:
        item = dict(fields)
        if tag == 'script' and item.get('type') == 'module' and (value := item.get('src')):
            self.entrypoints['script'] = value
        elif tag == 'link' and item.get('rel') == 'stylesheet' and (value := item.get('href')):
            self.entrypoints['style'] = value


def deployed_frontend(client: Client) -> list[str]:
    mime, page = client.request('/')
    require(mime == 'text/html' and b'ShipReady' in page, 'built workbench shell not served')
    parser = AssetLinks()
    parser.feed(page.decode('utf-8'))
    require(set(parser.entrypoints) == {'script', 'style'}, 'built workbench has no client assets')
    for name, url in parser.entrypoints.items():
        require(re.fullmatch(r'/assets/[a-zA-Z0-9._-]+\.(?:js|css)', url) is not None, 'unexpected workbench URL')
        content_type, content = client.request(url)
        require(len(content) > 100 and (content_type == 'text/css' if name == 'style' else 'javascript' in content_type),
                'workbench bundle not served with usable content')
    return sorted(parser.entrypoints)


def browser_matrix(client: Client) -> dict:
    bundled = {key: check_fixture(client, key, oracle, 100) for key, oracle in load_truth().items()}
    require(all(not result['checks_failed'] for result in bundled.values()), 'built-in functional cases failed independent truth table')
    base_id, broken_id = [bundled[case]['run_id'] for case in ('good', 'faulty')]
    expected = {case_id: ('REGRESSION' if status == 'FAIL' else 'UNCHANGED_PASS')
                for case_id, status in load_truth()['faulty'].items()}
    built_in_compare = compare(client, base_id, broken_id, expected)
    project = register(client, 'QA Platform Startup')
    rev1 = project['revision']
    old = run_project(client, project, rev1, 'old', explicit=True)
    head = client.json(project_path(project) + '/revisions', payload=payload('new', rev1), good=(201,))
    require(head.get('parent_revision') == rev1, 'uploaded revision did not extend the requested base')
    new = run_project(client, project, head['revision'], 'new', explicit=False)
    imported_compare = compare(client, old['id'], new['id'], FORWARD)
    return {'built_in': bundled, 'built_in_comparison': built_in_compare, 'project': project, 'revision': head,
            'baseline': old, 'current': new, 'imported_comparison': imported_compare}


def capture_fixture_trace(client: Client, launcher: Launcher) -> None:
    # Useful for spotting an unavailable browser or failed imported sandbox on
    # a hosted runner. The store contains only the harness's synthetic fixtures.
    if not port_open():
        return
    try:
        runs = client.json('/api/runs?limit=5')
        detail = []
        for one in runs:
            report = client.json('/api/runs/' + one['id'])
            detail.append({'status': report.get('status'), 'fixture': report.get('fixture'),
                           'events': report.get('events', [])[-20:]})
        launcher.log_path('fixture-diagnostics').write_text(safe_log(json.dumps(detail, ensure_ascii=False)), encoding='utf-8')
    except (CheckFailure, OSError, ValueError):
        return


def capture_docker_sandbox_trace(launcher: Launcher) -> None:
    """Before removing the failed container, retry the same launch, without a site or fixture."""
    if launcher.mode != 'docker' or not launcher.compose_started:
        return
    log = 'docker-sandbox-probe'
    try:
        completed = launcher.compose_command(
            ['exec', '-T', '-e', 'DEBUG=pw:browser', 'shipready', 'python', '-c', DOCKER_SANDBOX_PROBE],
            log, 36, check=False,
        )
        status = f'Docker sandbox diagnostic command exit status: {completed.returncode}'
    except subprocess.TimeoutExpired:
        status = 'Docker sandbox diagnostic command timed out without an exit status'
    except (OSError, subprocess.SubprocessError) as exc:
        status = f'Docker sandbox diagnostic command could not run: {type(exc).__name__}'
    try:
        with (launcher.log_dir / (log + '.log')).open('a', encoding='utf-8') as stream:
            stream.write(f'\n{status}\n')
    except OSError:
        print(status, file=sys.stderr)


def qualify(mode: str, base: Path, logs: Path, version: str, timeout: float, *, git_archive: bool) -> dict:
    source = base / 'ShipReady 验收 Sample'
    revision = stage_source(source, git_archive=git_archive)
    launcher = Launcher(mode, source, base, logs, timeout)
    client = Client(PORT, 5)
    try:
        start = monotonic()
        launcher.start('initial-launch', rebuild=True)
        launcher.ready(client, version)
        elapsed = round(monotonic() - start, 3)
        assets = deployed_frontend(client)
        result = browser_matrix(client)
        check_ids = [result['built_in'][k]['run_id'] for k in ('good', 'faulty')]
        check_ids += [result['baseline']['id'], result['current']['id']]
        hashes = {key: snapshot(client, key) for key in check_ids}
        store_lock = launcher.probe_data_ownership()
        history = client.json(project_path(result['project']) + '/revisions')
        if mode != 'docker':
            require((source / LOCAL_DATA_NAME / 'runs.sqlite3').is_file(), 'launcher ignored the spaces/CJK data path in .env')
        launcher.stop('initial-stop')
        launcher.start('restart-launch', rebuild=False)
        launcher.ready(client, version)
        launcher.restarted_from_cache()
        require(history == client.json(project_path(result['project']) + '/revisions'), 'restart lost or changed project history')
        require(all(snapshot(client, run_id) == previous for run_id, previous in hashes.items()),
                'restart changed a JSON report or the associated browser evidence')
        before = result['baseline']
        repeat = run_project(client, result['project'], before['revision'], 'old', explicit=True)
        require(compare(client, repeat['id'], result['current']['id'], FORWARD) == result['imported_comparison'],
                'historical run failed to reproduce cross-revision classifications after restart')
        return {'passed': True, 'mode': mode, 'platform': platform.platform(), 'app_version': version,
                'source': 'git_archive_head' if git_archive else 'working_files', 'archived_commit': revision,
                'entrypoint': {'windows': 'Start-ShipReady.cmd', 'linux': 'bash start.sh',
                               'docker': 'docker compose up --build --wait'}[mode],
                'staged_path_contains_spaces_and_cjk': True, 'workbench_assets_served': assets,
                'ready_seconds': elapsed, 'model_calls': 'none; Live disabled and only Mock fixtures used',
                'data_ownership': store_lock, 'container_uid': 10001 if mode == 'docker' else None,
                **result, 'restart': {'preserved_reports_with_evidence': len(hashes), 'exact_historical_rerun': repeat,
                                      'native_bootstrap_reused_cache': mode != 'docker'}}
    except Exception:
        capture_docker_sandbox_trace(launcher)
        if launcher.proc is not None or launcher.compose_started:
            capture_fixture_trace(client, launcher)
        raise
    finally:
        active_error = sys.exc_info()[0] is not None
        try:
            launcher.stop('final-cleanup', cleanup=True)
        except Exception as cleanup_error:
            if not active_error:
                raise
            print(f'Additionally, launcher cleanup failed: {cleanup_error}', file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('windows', 'linux', 'docker'), required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--log-dir', type=Path, help='Optional durable diagnostics directory (must be empty)')
    parser.add_argument('--expected-version', default=__version__)
    parser.add_argument('--startup-timeout', type=float, default=780)
    parser.add_argument('--from-git-archive', action='store_true', help='Stage a ZIP of the exact committed HEAD (not working files)')
    options = parser.parse_args()
    if (options.mode == 'windows' and os.name != 'nt') or (options.mode in {'linux', 'docker'} and sys.platform != 'linux'):
        parser.error('use a real matching Windows, Linux or Docker-on-Linux runner')
    if options.startup_timeout < 10 or options.out.exists():
        parser.error('a valid startup timeout and a new result path are required')
    if options.mode == 'docker' and shutil.which('docker') is None:
        parser.error('Docker CLI and a real Docker daemon are required')
    require(not port_open(), f'use a fresh runner with port {PORT} unoccupied')
    with TemporaryDirectory(prefix='ShipReady QA ') as temporary:
        base = Path(temporary)
        log_dir = base / 'logs'
        log_dir.mkdir()
        try:
            result = qualify(options.mode, base, log_dir, options.expected_version, options.startup_timeout,
                             git_archive=options.from_git_archive)
        except (CheckFailure, OSError, ValueError, subprocess.SubprocessError) as exc:
            for log_file in sorted(log_dir.glob('*.log')):
                detail = safe_log(log_file.read_text(encoding='utf-8', errors='replace')[-4500:])
                print(f'\n--- {log_file.name} ---\n{detail}', file=sys.stderr)
            print(f'ShipReady launcher qualification failed: {exc}', file=sys.stderr)
            return 1
        finally:
            if options.log_dir:
                options.log_dir.mkdir(parents=True, exist_ok=True)
                require(not any(options.log_dir.iterdir()), 'diagnostics output must be empty')
                for log_file in log_dir.glob('*.log'):
                    (options.log_dir / log_file.name).write_text(safe_log(log_file.read_text(
                        encoding='utf-8', errors='replace')), encoding='utf-8')
        result['measured_at_utc'] = datetime.now(timezone.utc).isoformat()
        write_json(options.out, result)
        print(f'PASS: {options.mode} launcher with real browser cases, same-store restart, and cleanup.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
