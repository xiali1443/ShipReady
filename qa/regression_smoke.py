"""Independently qualify read-only comparison and preservation of v0.1 snapshots.

Start release v0.1 and seed a temporary data directory via --seed-snapshot.
Stop it, start v0.2 against that same directory, then pass --baseline-snapshot.
No app source edits or calls to a model/external site are needed.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from qa.benchmark import Client, create_run, check_fixture, load_truth, png_dimensions, require


CATEGORIES = ('REGRESSION', 'FIXED', 'STILL_FAILING', 'UNCHANGED_PASS', 'INCOMPARABLE')
EXPECTED_BY_PAIR = {
    ('good', 'faulty'): ('REGRESSION', 6),
    ('faulty', 'good'): ('FIXED', 6),
    ('good', 'good'): ('UNCHANGED_PASS', 6),
    ('faulty', 'faulty'): ('STILL_FAILING', 6),
}


def write_json(dst: Path, data: dict) -> None:
    with dst.open('x', encoding='utf-8') as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write('\n')


def seed(client: Client, destination: Path) -> dict:
    require(client.json('/api/health').get('version') == '0.1.0', 'historical seeding requires release v0.1.0')
    require(client.json('/api/runs') == [], 'historical seed instance must be empty')
    snapshots = {}
    for fixture, truth in load_truth().items():
        measured = check_fixture(client, fixture, truth, 45)
        require(not measured['checks_failed'], str(measured['checks_failed']))
        snapshots[fixture] = client.json('/api/runs/' + measured['run_id'])
    result = {'version': '0.1.0', 'runs': snapshots}
    write_json(destination, result)
    return {'seeded': {fixture: run['id'] for fixture, run in snapshots.items()}}


def expected_counts(labels: dict[str, str]) -> dict[str, int]:
    counter = Counter(labels.values())
    return {item: counter[item] for item in CATEGORIES}


def verify_comparison(data: dict, baseline_id: str, current_id: str, labels: dict[str, str], reason: str | None = None) -> None:
    require(data.get('baseline_id') == baseline_id and data.get('current_id') == current_id,
            'comparison did not preserve baseline→current orientation')
    require(data.get('counts') == expected_counts(labels), f'incorrect category totals: {data.get("counts")}')
    cases = data.get('cases', [])
    require(len(cases) == len(labels) and {row['id']: row['category'] for row in cases} == labels,
            'per-case classifications differ from independent expectation')
    incomparable = sum(category == 'INCOMPARABLE' for category in labels.values())
    status = 'COMPARED' if incomparable == 0 else 'INCOMPARABLE' if incomparable == len(labels) else 'PARTIAL'
    require(data.get('status') == status, f'expected comparison status {status}, got {data.get("status")}')
    require(data.get('metadata', {}).get('functional_only') is True, 'missing functional-only comparison label')
    for row in cases:
        require(bool(row.get('reason')), 'missing case comparison rationale')
        if row['category'] != 'INCOMPARABLE':
            for side in ('baseline', 'current'):
                require(any(n.endswith('.png') for n in row.get(side + '_evidence', [])),
                        f'{row["id"]}: {side} screenshot not cited')
        elif reason:
            require(row.get('reason_code') == reason, f'{row["id"]}: expected reason {reason}')


def injected_edges(screenshot: bytes) -> dict:
    """Exercise controlled snapshots in a second throwaway TestClient instance.

    This is separate from the actual browser run matrix. An existing captured
    image is used as a stable sample evidence payload, not as a new browser run.
    """
    from fastapi.testclient import TestClient
    from shipready.api import create_app

    samples = iter((
        ('Original acceptance rule', 'REQ-QA-1', 'PASS'),
        ('Changed acceptance rule', 'REQ-QA-1', 'FAIL'),
        ('Original acceptance rule', 'REQ-QA-2', 'FAIL'),
        ('Original acceptance rule', 'REQ-QA-1', 'PASS'),
    ))

    async def fixture_verifier(fixture, mode, directory, emit):
        expected, requirement, status = next(samples)
        (directory / 'proof.png').write_bytes(screenshot)
        return {
            'status': status,
            'model_mode': mode,
            'cases': [{'id': 'qa_assertion', 'title': 'Regression edge fixture', 'status': status,
                       'expected': expected, 'actual': 'Injected qualification control', 'evidence': ['proof.png']}],
            'requirement_refs': [{'case_id': 'qa_assertion', 'requirement_id': requirement,
                                  'source': 'knowledge_data/good.md', 'start_line': 1, 'end_line': 1}],
        }

    def run(client: TestClient) -> dict:
        response = client.post('/api/runs', json={'fixture': 'good', 'model_mode': 'mock'})
        require(response.status_code == 202, 'qualification control could not start')
        run_id = response.json()['id']
        deadline = monotonic() + 4
        while monotonic() < deadline:
            status = client.get('/api/runs/' + run_id).json()
            if status['status'] in {'PASS', 'FAIL'}:
                return status
            sleep(.03)
        raise RuntimeError('controlled qualification case did not reach PASS/FAIL')

    def compare(client: TestClient, before: dict, after: dict, reason: str) -> dict:
        response = client.get('/api/runs/' + after['id'] + '/compare', params={'baseline': before['id']})
        require(response.status_code == 200, f'comparison failed for {reason}: {response.status_code}')
        result = response.json()
        verify_comparison(result, before['id'], after['id'], {'qa_assertion': 'INCOMPARABLE'}, reason)
        return result

    with TemporaryDirectory(prefix='shipready-qa-compare-edges-') as work:
        data = Path(work)
        with TestClient(create_app(data_dir=data, verifier=fixture_verifier)) as client:
            baseline, criterion, requirement, invalidated = (run(client) for _ in range(4))
            results = {
                'criterion_changed': compare(client, baseline, criterion, 'CRITERION_CHANGED'),
                'requirement_changed': compare(client, baseline, requirement, 'REQUIREMENT_CHANGED'),
            }
            # Only this function's new, disposable sandbox file is removed.
            (data / 'evidence' / invalidated['id'] / 'proof.png').unlink()
            results['missing_screenshot'] = compare(client, baseline, invalidated, 'SCREENSHOT_UNCONFIRMED')
            require(client.get('/api/runs/' + invalidated['id']).json() == invalidated,
                    'comparison modified or rewrote the historical run with missing proof')
            return results


def qualify(client: Client, snapshots: dict) -> dict:
    health = client.json('/api/health')
    require(health.get('version') == '0.2.0', 'current instance is not release v0.2.0')
    require(health.get('live_configured') is False, 'safe qualification requires explicitly disabled live model')
    require(snapshots.get('version') == '0.1.0', 'expected a v0.1.0 seed snapshot')
    before = snapshots['runs']
    after = {}
    for fixture, truth in load_truth().items():
        remembered = before[fixture]
        rematerialized = client.json('/api/runs/' + remembered['id'])
        require(remembered == rematerialized, f'{fixture}: v0.1 persisted run was not preserved byte-for-field')
        measured = check_fixture(client, fixture, truth, 45)
        require(not measured['checks_failed'], str(measured['checks_failed']))
        after[fixture] = measured

    comparisons = {}
    for (old_fixture, new_fixture), (change, number) in EXPECTED_BY_PAIR.items():
        base = before[old_fixture]['id']
        cur = after[new_fixture]['run_id']
        route = f'/api/runs/{cur}/compare?baseline={base}'
        data = client.json(route)
        labels = {case_id: ('UNCHANGED_PASS' if case_id == 'dashboard_load' else change)
                  for case_id in load_truth()[old_fixture]}
        require(sum(case_id != 'dashboard_load' for case_id in labels) == number, 'oracle did not cover six changed cases')
        verify_comparison(data, base, cur, labels)
        comparisons[f'{old_fixture}_to_{new_fixture}'] = data

    cur = after['faulty']['run_id']
    base = before['good']['id']
    mimetype, markdown = client.request(f'/api/runs/{cur}/compare.md?baseline={base}')
    message = markdown.decode('utf-8')
    require(mimetype in {'text/plain', 'text/markdown'} and base in message and cur in message
            and 'REGRESSION' in message, 'Markdown export omitted direction or classification')
    client.request(f'/api/runs/{cur}/compare?baseline={cur}', good=(422,))
    client.request(f'/api/runs/{cur}/compare?baseline=missing-run', good=(404,))

    blocked = create_run(client, 'faulty', 'live', 15)
    require(blocked['status'] == 'BLOCKED', 'unconfigured live run must be blocked')
    blocked_result = client.json(f'/api/runs/{blocked["id"]}/compare?baseline={base}')
    verify_comparison(blocked_result, base, blocked['id'],
                      {key: 'INCOMPARABLE' for key in load_truth()['good']}, 'RUN_NOT_COMPARABLE')

    evidence = after['good']['cases']['dashboard_load']['screenshots'][0]['file']
    path = '/api/runs/' + after['good']['run_id'] + '/artifacts/' + evidence
    _, photo = client.request(path)
    png_dimensions(photo)
    edges = injected_edges(photo)

    return {
        'passed': True,
        'measured_at_utc': datetime.now(timezone.utc).isoformat(),
        'archived_version': '0.1.0',
        'current_version': health['version'],
        'historical_snapshots_preserved': len(before),
        'fresh_real_browser_runs': after,
        'comparisons': comparisons,
        'blocked_comparison': blocked_result,
        'display_and_export_checks': {'markdown_export': 'PASS', 'self_comparison_rejected': 'PASS', 'missing_baseline': 'PASS'},
        'controlled_testclient_edges': edges,
        'scope': 'Bundled synthetic fixture comparisons. Controlled edge probes are injected, not browser benchmarks. No external site or live model used.',
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--port', type=int, default=7860)
    action = p.add_mutually_exclusive_group(required=True)
    action.add_argument('--seed-snapshot', type=Path)
    action.add_argument('--baseline-snapshot', type=Path)
    p.add_argument('--out', type=Path, help='Optional new raw result file')
    args = p.parse_args()
    if not 1 <= args.port <= 65_535:
        p.error('port out of range')
    client = Client(args.port, 15)
    result = seed(client, args.seed_snapshot) if args.seed_snapshot else qualify(client, json.loads(args.baseline_snapshot.read_text(encoding='utf-8')))
    if args.out:
        write_json(args.out, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
