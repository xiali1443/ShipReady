"""Run an independent functional qualification against a local ShipReady process.

This intentionally has no application imports. Its expected results come only
from the checked-in QA truth table, not from the implementation under test.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re
import struct
import sys
from time import monotonic, sleep
from urllib.parse import quote
import zlib


HERE = Path(__file__).resolve().parent
ACTIVE = {'QUEUED', 'PENDING', 'RUNNING', 'RETRYING', 'WAITINGFORAPPROVAL'}
TERMINAL = {'PASS', 'FAIL', 'PARTIAL', 'BLOCKED', 'UNVERIFIED', 'CANCELLED'}
CASE_STATUSES = TERMINAL
PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
SAFE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,159}\Z')


class CheckFailure(RuntimeError):
    """A failed qualification assertion; not a verdict on a fixture case."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise CheckFailure(message)


class Client:
    """A bounded HTTP client for the disposable loopback test instance only."""

    def __init__(self, port: int, timeout: float):
        self.port, self.timeout = port, timeout

    def request(self, path: str, *, payload: dict | None = None, good: tuple[int, ...] = (200,)) -> tuple[str, bytes]:
        method = 'POST' if payload is not None else 'GET'
        conn = HTTPConnection('127.0.0.1', self.port, timeout=self.timeout)
        try:
            if payload is None:
                conn.request(method, path)
            else:
                conn.request(method, path, json.dumps(payload).encode(), {'Content-Type': 'application/json'})
            response = conn.getresponse()
            require(response.status in good, f'{method} {path}: HTTP {response.status}, expected {good}')
            body = response.read(MAX_RESPONSE_BYTES + 1)
            require(len(body) <= MAX_RESPONSE_BYTES, f'{method} {path}: response too large')
            return response.getheader('Content-Type', '').split(';', 1)[0].strip(), body
        finally:
            conn.close()

    def json(self, path: str, *, payload: dict | None = None, good: tuple[int, ...] = (200,)):
        mimetype, body = self.request(path, payload=payload, good=good)
        require(mimetype == 'application/json', f'{path}: expected application/json, got {mimetype!r}')
        return json.loads(body)


def png_dimensions(data: bytes) -> tuple[int, int]:
    """Check a non-empty PNG file's framing, dimensions, compressed image and chunk CRCs."""
    require(data.startswith(PNG_SIGNATURE), 'not a PNG file')
    pos = len(PNG_SIGNATURE)
    dims = None
    format_info = None
    payload = bytearray()
    while len(data) - pos >= 12:
        length, tag = struct.unpack_from('>I4s', data, pos)
        body_at, crc_at = pos + 8, pos + 8 + length
        require(crc_at + 4 <= len(data), 'truncated PNG chunk')
        chunk = data[body_at:crc_at]
        check, = struct.unpack_from('>I', data, crc_at)
        require(zlib.crc32(chunk, zlib.crc32(tag)) == check, 'bad PNG chunk CRC')
        if tag == b'IHDR':
            require(pos == len(PNG_SIGNATURE) and length == 13, 'invalid PNG header')
            width, height, depth, color, compression, filtering, interlace = struct.unpack('>IIBBBBB', chunk)
            require(1 <= width <= 4096 and 1 <= height <= 4096, 'invalid PNG dimensions')
            require(depth == 8 and color in {2, 6} and (compression, filtering, interlace) == (0, 0, 0),
                    'expected a non-interlaced RGB(A) browser screenshot')
            format_info, dims = (3 if color == 2 else 4), (width, height)
        elif tag == b'IDAT':
            payload.extend(chunk)
        if tag == b'IEND':
            require(dims is not None and payload and length == 0 and crc_at + 4 == len(data), 'incomplete PNG')
            stride = dims[0] * format_info + 1
            expected_bytes = stride * dims[1]
            decoder = zlib.decompressobj()
            scanlines = decoder.decompress(payload, expected_bytes + 1)
            require(len(scanlines) == expected_bytes and decoder.eof and not decoder.unused_data, 'corrupt PNG image data')
            require(all(n <= 4 for n in scanlines[::stride]), 'invalid PNG scanline filters')
            return dims
        pos = crc_at + 4
    raise CheckFailure('missing PNG end chunk')


def parse_events(body: bytes) -> list[dict]:
    events = []
    for event in re.split(rb'\r?\n\r?\n', body):
        rows = [line[5:].removeprefix(b' ') for line in event.splitlines() if line.startswith(b'data:')]
        if rows:
            obj = json.loads(b'\n'.join(rows))
            require(isinstance(obj, dict) and isinstance(obj.get('type'), str)
                    and isinstance(obj.get('message'), str), 'bad SSE event shape')
            events.append(obj)
    return events


def load_truth() -> dict[str, dict[str, str]]:
    return json.loads((HERE / 'truth.json').read_text(encoding='utf-8'))


def summarize(truth: dict[str, str], observed: dict[str, str]) -> dict:
    counts = Counter({'tp': 0, 'fp': 0, 'tn': 0, 'fn': 0, 'unresolved': 0})
    for identifier, expected in truth.items():
        status = observed.get(identifier)
        if status not in {'PASS', 'FAIL'}:
            counts['unresolved'] += 1
        elif status == 'FAIL':
            counts['tp' if expected == 'FAIL' else 'fp'] += 1
        else:
            counts['fn' if expected == 'FAIL' else 'tn'] += 1
    actual_defects = sum(status == 'FAIL' for status in truth.values())
    expected_passes = len(truth) - actual_defects
    detected = counts['tp'] + counts['fp']
    precision = counts['tp'] / detected if detected else None
    recall = counts['tp'] / actual_defects if actual_defects else None
    f1 = (2 * precision * recall / (precision + recall) if precision + recall else 0.0) if precision is not None and recall is not None else None
    return {
        **counts,
        'expected_cases': len(truth),
        'precision': precision,
        'recall': recall,
        'f1': f1,
        'false_positive_rate': counts['fp'] / expected_passes if expected_passes else None,
        'completion_rate': (len(truth) - counts['unresolved']) / len(truth) if truth else None,
    }


class ReportParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.has_html = False
        self.text_parts = []

    def handle_starttag(self, tag, attrs):
        if tag == 'html':
            self.has_html = True

    def handle_data(self, data):
        self.text_parts.append(data)


def wait_run(client: Client, run_id: str, limit: float) -> dict:
    require(isinstance(run_id, str) and bool(SAFE_ID.fullmatch(run_id)), 'invalid run id')
    deadline = monotonic() + limit
    while monotonic() < deadline:
        run = client.json(f'/api/runs/{run_id}')
        require(isinstance(run, dict) and run.get('id') == run_id, 'detail returned a different run')
        status = run.get('status')
        if status in TERMINAL:
            return run
        require(status in ACTIVE, f'unknown run state {status!r}')
        sleep(.2)
    raise CheckFailure(f'run {run_id} did not complete in {limit:g}s')


def create_run(client: Client, fixture: str, mode: str, limit: float) -> dict:
    created = client.json('/api/runs', payload={'fixture': fixture, 'model_mode': mode}, good=(200, 201, 202))
    require(isinstance(created, dict), 'create run did not return an object')
    run = wait_run(client, created.get('id'), limit)
    require(run.get('fixture') == fixture and run.get('model_mode') == mode, 'fixture or run mode was not preserved')
    return run


def check_case(case: dict, client: Client, base: str, attested: dict) -> None:
    require(isinstance(case, dict), 'case item must be an object')
    identifier = case.get('id')
    require(isinstance(identifier, str) and identifier not in attested, f'bad or repeated case ID {identifier!r}')
    status = case.get('status')
    require(status in CASE_STATUSES, f'{identifier}: invalid status {status!r}')
    require(all(isinstance(case.get(key), str) and case[key].strip() for key in ('title', 'expected', 'actual')),
            f'{identifier}: empty test title, expectation or observed result')
    evidence = case.get('evidence')
    require(isinstance(evidence, list), f'{identifier}: evidence must be an array')
    require(len(evidence) <= 20, f'{identifier}: unexpected evidence count')
    if status in {'PASS', 'FAIL'}:
        require(bool(evidence), f'{identifier}: conclusive status without evidence')
    screenshots = []
    for filename in evidence:
        require(isinstance(filename, str) and bool(SAFE_ID.fullmatch(filename)), f'{identifier}: bad evidence filename')
        kind, data = client.request(f'{base}/artifacts/{quote(filename, safe="")}')
        if filename.lower().endswith('.png'):
            require(kind == 'image/png', f'{identifier}: bad image content type {kind!r}')
            width, height = png_dimensions(data)
            require(width >= 200 and height >= 200, f'{identifier}: implausible screenshot size {width}x{height}')
            screenshots.append({'file': filename, 'width': width, 'height': height, 'size_bytes': len(data)})
    if status in {'PASS', 'FAIL'}:
        require(bool(screenshots), f'{identifier}: no decodable screenshot for conclusive result')
    attested[identifier] = {'status': status, 'screenshots': screenshots}


def check_fixture(client: Client, fixture: str, truth: dict[str, str], limit: float) -> dict:
    started = monotonic()
    run = create_run(client, fixture, 'mock', limit)
    elapsed = monotonic() - started
    base = '/api/runs/' + quote(run['id'], safe='')
    entries = run.get('cases')
    require(isinstance(entries, list), f'{fixture}: details lack cases')
    require(len(entries) <= 50, f'{fixture}: unexpected case count')
    attested: dict[str, dict] = {}
    checks = []
    for case in entries:
        try:
            check_case(case, client, base, attested)
        except (CheckFailure, OSError, ValueError, zlib.error) as exc:
            checks.append(str(exc))
    observed = {identifier: result['status'] for identifier, result in attested.items()}
    if observed != truth:
        checks.append(f'{fixture}: classifications do not match the independent truth table')
    wanted_overall = 'PASS' if all(v == 'PASS' for v in truth.values()) else 'FAIL'
    if run['status'] != wanted_overall:
        checks.append(f'{fixture}: expected overall {wanted_overall}, got {run["status"]}')
    report = client.json(base + '/report.json')
    require(isinstance(report, dict), f'{fixture}: JSON report must be an object')
    report_run = report.get('run', report)
    required_fields = ('id', 'status', 'cases', 'model_mode')
    require(isinstance(report_run, dict) and all(run[k] == report_run.get(k) for k in required_fields),
            f'{fixture}: JSON report does not match measured run fields')
    kind, html = client.request(base + '/report.html')
    require(kind == 'text/html', f'{fixture}: report did not return HTML')
    parser = ReportParser()
    parser.feed(html.decode('utf-8'))
    report_text = ' '.join(parser.text_parts)
    require(parser.has_html and bool(report_text.strip()) and run['status'] in report_text and run['id'] in report_text,
            f'{fixture}: HTML lacks run identifier or verdict')
    kind, sse = client.request(base + '/events')
    require(kind == 'text/event-stream', f'{fixture}: no SSE content type')
    events = parse_events(sse)
    require(len(events) >= 2 and events == run.get('events'), f'{fixture}: missing or divergent recorded progress events')
    result = {
        'fixture': fixture,
        'run_id': run['id'],
        'status': run['status'],
        'elapsed_seconds': round(elapsed, 3),
        'cases': attested,
        'counted_events': len(events),
        'checks_failed': checks,
        'metrics': summarize(truth, observed),
    }
    return result


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--port', type=int, default=7860, help='Port of the disposable API on 127.0.0.1')
    p.add_argument('--timeout', type=float, default=45, help='Maximum run time to wait, in seconds')
    p.add_argument('--repeats', type=int, default=1, help='Independent repetitions (1–10) per fixture')
    p.add_argument('--out', type=Path, help='Optionally create a new JSON result file (never overwrites)')
    p.add_argument('--check-unconfigured-live', action='store_true',
                   help='Verify blocked live mode; only on a disposable API explicitly configured without live credentials')
    args = p.parse_args(argv)
    if not 1 <= args.port <= 65535 or not 1 <= args.repeats <= 10 or not 1 <= args.timeout <= 180:
        p.error('invalid port, repeats, or timeout')
    if args.out and args.out.exists():
        p.error('result output already exists')
    client = Client(args.port, min(args.timeout, 20))
    observed = {}
    expected = {}
    rows = []
    suite_problems = []
    try:
        health = client.json('/api/health')
        require(isinstance(health, dict) and health.get('status') == 'ok', 'health endpoint does not indicate readiness')
        if args.check_unconfigured_live:
            require(health.get('live_configured') is False,
                    'refusing the unconfigured-live test: health did not confirm live is unconfigured')
        client.request('/api/runs', payload={'fixture': '__not_a_bundle_fixture__', 'model_mode': 'mock'}, good=(400, 422))
        for i in range(1, args.repeats + 1):
            for fixture, truth in load_truth().items():
                expected.update({f'{i}/{fixture}/{identifier}': status for identifier, status in truth.items()})
                try:
                    row = check_fixture(client, fixture, truth, args.timeout)
                except (CheckFailure, ValueError, OSError, HTTPException, zlib.error) as exc:
                    row = {'fixture': fixture, 'checks_failed': [str(exc)]}
                row['repeat'] = i
                rows.append(row)
                observed.update({f'{i}/{fixture}/{identifier}': case['status']
                                 for identifier, case in row.get('cases', {}).items() if identifier in truth})
        ids = {row['run_id'] for row in rows if 'run_id' in row}
        listing = client.json('/api/runs')
        require(isinstance(listing, list) and ids.issubset({item['id'] for item in listing}), 'run history is incomplete')
        if args.check_unconfigured_live:
            response = create_run(client, 'good', 'live', args.timeout)
            require(response['status'] == 'BLOCKED' and not any(c.get('status') == 'PASS' for c in response.get('cases', [])),
                    'unconfigured live run must block without any passing case')
    except (CheckFailure, ValueError, OSError, HTTPException, zlib.error) as exc:
        suite_problems.append(str(exc))
    times = [row['elapsed_seconds'] for row in rows if 'elapsed_seconds' in row]
    failed = bool(suite_problems or any(row['checks_failed'] for row in rows))
    result = {
        'measured_at_utc': datetime.now(timezone.utc).isoformat(),
        'strategy': 'bundled browser fixture + mock model, operator-run',
        'passed': not failed,
        'runs': rows,
        'suite_problems': suite_problems,
        'metrics': summarize(expected, observed),
        'mean_run_seconds': round(sum(times) / len(times), 3) if times else None,
        'scope': 'Results measure only the checked synthetic fixture cases. No live model, real application or vulnerability testing.',
    }
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    print(rendered)
    if args.out:
        with args.out.open('x', encoding='utf-8') as handle:
            handle.write(rendered + '\n')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
