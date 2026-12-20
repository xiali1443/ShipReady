"""Independently qualify offline project lineage on a disposable loopback instance.

Optional migration exercise: seed tagged v0.3.0 with --seed-v03, restart
v0.4.0 against that same private data directory, and pass --legacy-seed.
After the v0.4 test, restart v0.4 on the same data and pass --after-restart.
The QA-owned sample and truth table do not import app implementation code.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

from qa.benchmark import Client, check_case, require, wait_run
from qa.regression_smoke import verify_comparison, write_json


NAME = 'QA Transit Kiosk'
SOURCE_MARK = 'qa-transit-private-source-marker'
REV = re.compile(r'[0-9a-f]{64}\Z')
PID = re.compile(r'[0-9a-f]{32}\Z')


def text_check(case: str, title: str, node: str, expected: str) -> dict:
    return {'id': case, 'title': title, 'type': 'text_contains', 'test_id': node, 'expected': expected}


REGRESSION = text_check('departure', 'Departure board', 'departure', 'Gate 9')
FIX = text_check('arrivals', 'Arrival status', 'arrivals', 'On time')
STEADY = {'id': 'title_visible', 'title': 'Station heading', 'type': 'visible', 'test_id': 'station-name'}
OLD_POLICY = text_check('policy', 'Baggage allowance policy', 'policy', '40 kg')
NEW_POLICY = text_check('policy', 'Baggage allowance policy', 'policy', '20 kg')
OLD_SELECTOR = text_check('queue', 'Queue count', 'desk-a', 'Queue open')
NEW_SELECTOR = text_check('queue', 'Queue count', 'desk-b', 'Queue open')
OLD_KIOSK = {'id': 'receipts', 'title': 'Receipts kiosk', 'type': 'visible', 'test_id': 'receipt-stand'}
NEW_KIOSK = {'id': 'passes', 'title': 'Transit passes kiosk', 'type': 'visible', 'test_id': 'pass-stand'}

# Reverse ordering of the shared cases in v2; order alone must not cause a false regression.
CHECKS = {
    'old': [REGRESSION, FIX, STEADY, OLD_POLICY, OLD_SELECTOR, OLD_KIOSK],
    'new': [NEW_KIOSK, NEW_SELECTOR, NEW_POLICY, STEADY, FIX, REGRESSION],
}
TRUTH = {
    'old': {'departure': 'PASS', 'arrivals': 'FAIL', 'title_visible': 'PASS',
            'policy': 'FAIL', 'queue': 'FAIL', 'receipts': 'PASS'},
    'new': {'departure': 'FAIL', 'arrivals': 'PASS', 'title_visible': 'PASS',
            'policy': 'PASS', 'queue': 'PASS', 'passes': 'PASS'},
}
FORWARD = {'departure': 'REGRESSION', 'arrivals': 'FIXED', 'title_visible': 'UNCHANGED_PASS',
           'policy': 'INCOMPARABLE', 'queue': 'INCOMPARABLE', 'receipts': 'INCOMPARABLE', 'passes': 'INCOMPARABLE'}
BACKWARD = {**FORWARD, 'departure': 'FIXED', 'arrivals': 'REGRESSION'}


def html_source(revision: str) -> str:
    gate, arrivals, desk, kiosk = (
        ('Gate 9', 'Delayed', 'desk-a', 'receipt-stand') if revision == 'old'
        else ('Gate 2', 'On time', 'desk-b', 'pass-stand')
    )
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>QA Transit Kiosk</title><style>
body {{font:17px system-ui;background:#e8e3fa;color:#2c1743;margin:0}}
main {{max-width:780px;border:1px solid #b8a7ca;padding:20px;margin:18px auto;background:#fff}}
dt {{font-weight:bold;margin-top:14px}} dd {{margin-inline-start:0}}
</style></head><body><main><!-- {SOURCE_MARK} -->
<h1 data-testid="station-name">Transit Hall</h1><dl>
<dt>Departure</dt><dd data-testid="departure">{gate}</dd>
<dt>Arrivals</dt><dd data-testid="arrivals">{arrivals}</dd>
<dt>Baggage policy</dt><dd data-testid="policy">20 kg</dd>
<dt>Queue</dt><dd data-testid="{desk}">{'Queue closed' if revision == 'old' else 'Queue open'}</dd>
</dl><section data-testid="{kiosk}"><h2>Service kiosk</h2><p>Staffed</p></section>
</main></body></html>'''


def project_path(project: dict) -> str:
    return '/api/projects/' + project['id']


def run_path(run_id: str) -> str:
    return '/api/runs/' + run_id


def health(client: Client, version: str) -> None:
    info = client.json('/api/health')
    require(info.get('version') == version and info.get('live_configured') is False,
            f'requires local ShipReady {version} with Live disabled')


def only_public(metadata: dict, project: dict | None = None) -> None:
    require(isinstance(metadata, dict) and isinstance(metadata.get('id'), str)
            and PID.fullmatch(metadata['id']) is not None, 'invalid project ID')
    require(isinstance(metadata.get('revision'), str) and REV.fullmatch(metadata['revision']) is not None,
            'invalid revision hash')
    require(type(metadata.get('checks_count')) is int and metadata['checks_count'] == 6, 'bad check count')
    require(isinstance(metadata.get('created_at'), str) and metadata['created_at'], 'missing revision creation time')
    if project:
        require(metadata.get('id') == project['id'] and metadata.get('name') == project['name'],
                'appending a revision changed the owning project')
    require(set(metadata) <= {'id', 'name', 'revision', 'checks_count', 'created_at', 'parent_revision'}
            and SOURCE_MARK not in json.dumps(metadata), 'project endpoint exposed non-catalog content')


def register(client: Client, name: str = NAME) -> dict:
    project = client.json('/api/projects', payload={'name': name, 'html': html_source('old'),
                                                   'checks': CHECKS['old']}, good=(201,))
    only_public(project)
    require(project.get('name') == name, 'wrong owner name')
    return project


def payload(revision: str, base_revision: str) -> dict:
    return {'html': html_source(revision), 'checks': CHECKS[revision], 'base_revision': base_revision}


def attested(client: Client, run_id: str, project: dict, revision: str, edition: str) -> dict:
    run = wait_run(client, run_id, 70)
    truth = TRUTH[edition]
    require(run.get('fixture') == 'project:' + project['id'] and run.get('model_mode') == 'mock',
            'run escaped its project or tried to use a live model')
    metadata = run['metadata']
    provenance = metadata.get('project', {})
    require(run.get('status') == 'FAIL' and metadata.get('fixture_revision') == revision
            and provenance.get('id') == project['id'] and provenance.get('revision') == revision,
            'run did not execute intended failing revision')
    base = run_path(run_id)
    cases: dict[str, dict] = {}
    for case in run['cases']:
        check_case(case, client, base, cases)
        filename = 'check-' + case['id'] + '.observation.json'
        require(filename in case['evidence'], f'{case["id"]}: no observation artifact')
        entry = client.json(base + '/artifacts/' + filename)
        require(entry.get('fixture_revision') == revision and entry.get('project_id') == project['id']
                and entry.get('case_id') == case['id'] and isinstance(entry.get('observed'), dict),
                'browser observation has wrong provenance')
    require({case: x['status'] for case, x in cases.items()} == truth, f'{edition} truth table mismatch: {cases}')
    return {'id': run_id, 'revision': revision, 'statuses': truth,
            'screenshots_decoded': sum(len(case['screenshots']) for case in cases.values())}


def run_project(client: Client, project: dict, rev: str, edition: str, explicit: bool = True) -> dict:
    body = {'revision': rev} if explicit else {}
    created = client.json(project_path(project) + '/runs', payload=body, good=(202,))
    return attested(client, created['id'], project, rev, edition)


def snapshot(client: Client, run_id: str) -> dict[str, str]:
    base = run_path(run_id)
    kind, body = client.request(base + '/report.json')
    require(kind == 'application/json' and json.loads(body) == client.json(base),
            'run details and saved report diverge')
    report = json.loads(body)
    files = sorted({name for case in report['cases'] for name in case['evidence']})
    require(bool(files), 'saved report has no evidence')
    result = {'report.json': hashlib.sha256(body).hexdigest()}
    for file in files:
        result[file] = hashlib.sha256(client.request(base + '/artifacts/' + file)[1]).hexdigest()
    return result


def compare(client: Client, baseline: str, current: str, categories: dict[str, str]) -> dict:
    suffix = '?baseline=' + baseline
    base = run_path(current) + '/compare'
    data = client.json(base + suffix)
    verify_comparison(data, baseline, current, categories)
    mime, raw = client.request(base + '.md' + suffix)
    require(mime == 'text/markdown' and baseline.encode() in raw and current.encode() in raw,
            'Markdown did not cite its actual runs')
    require(all(f'({cat}) | {data["counts"][cat]} |' in raw.decode() for cat in set(categories.values())),
            'Markdown summary disagrees with the verified classifications')
    return {case['id']: {'category': case['category'], 'reason_code': case['reason_code']}
            for case in data['cases']}


def seed(client: Client) -> dict:
    health(client, '0.3.0')
    require(client.json('/api/projects') == [] and client.json('/api/runs') == [], 'seed instance is not empty')
    project = register(client)
    old = run_project(client, project, project['revision'], 'old', explicit=False)
    return {'version': '0.3.0', 'project': project, 'baseline': old, 'hashes': snapshot(client, old['id'])}


def qualify(client: Client, legacy: dict | None) -> dict:
    health(client, '0.4.0')
    if legacy:
        require(legacy.get('version') == '0.3.0', 'incorrect legacy source version')
        project = legacy['project']
        old_run = legacy['baseline']['id']
        require(legacy['hashes'] == snapshot(client, old_run), 'v0.3 baseline changed during upgrade')
        require(client.json(project_path(project)) == project, 'v0.3 project metadata changed during upgrade')
    else:
        project = register(client)
    base = project_path(project)
    rev1 = project['revision']
    history = client.json(base + '/revisions')
    require(len(history) == 1, 'wrong initial lineage')
    only_public(history[0], project)
    require(history[0]['revision'] == rev1 and history[0].get('parent_revision', False) is None,
            'root revision failed to record no parent')
    before = run_project(client, project, rev1, 'old')
    before_hashes = snapshot(client, before['id'])
    current = client.json(base + '/revisions', payload=payload('new', rev1), good=(201,))
    only_public(current, project)
    rev2 = current['revision']
    require(rev1 != rev2 and current.get('parent_revision') == rev1, 'new content did not create explicit lineage')
    newest = client.json(base)
    require(newest['revision'] == rev2 and any(p['id'] == project['id'] and p['revision'] == rev2
                                             for p in client.json('/api/projects')), 'latest catalog not updated')
    revised = client.json(base + '/revisions')
    require([r['revision'] for r in revised] == [rev2, rev1] and revised[0] == current and revised[1] == history[0],
            'revision history not newest-first or old metadata changed')
    after = run_project(client, project, rev2, 'new', explicit=False)
    forward = compare(client, before['id'], after['id'], FORWARD)
    backward = compare(client, after['id'], before['id'], BACKWARD)
    require(forward['receipts']['reason_code'] == forward['passes']['reason_code'] == 'CASE_MISSING',
            'added/removed cases lack explicit missing-case reason')
    require(all(forward[k]['reason_code'] == 'RULE_DEFINITION_CHANGED' for k in ('policy', 'queue')),
            'changed expected value and selector must identify a changed declaration')
    require(before_hashes == snapshot(client, before['id']), 'comparison or append rewrote baseline report/evidence')
    negatives = [
        (base + '/revisions', {**payload('old', rev1), 'html': html_source('old') + '<!-- qa uncommitted draft -->'},
         409, 'stale base'),
        (base + '/revisions', payload('new', rev2), 409, 'identical latest'),
        (base + '/revisions', {'html': html_source('new'), 'checks': CHECKS['new']}, 422, 'missing base'),
        (base + '/revisions', payload('old', 'a' * 63), 422, 'malformed base'),
        (base + '/runs', {'revision': 'b' * 64}, 404, 'unknown revision'),
        (base + '/runs', {'revision': 'b' * 63}, 422, 'malformed revision'),
        (base + '/runs', {'revision': rev1, 'model_mode': 'live'}, 422, 'live override'),
    ]
    unchanged_run_list = client.json('/api/runs')
    for path, data, status, label in negatives:
        _, raw = client.request(path, payload=data, good=(status,))
        require(SOURCE_MARK.encode() not in raw, f'{label}: validation leaked source')
    require(client.json(base + '/revisions') == revised and client.json('/api/runs') == unchanged_run_list,
            'rejected requests mutated the history or started a run')
    unrelated = register(client, NAME + ' second import')
    require(unrelated['id'] != project['id'] and unrelated['revision'] == rev1,
            'equal input content must not imply equal project identity')
    other = run_project(client, unrelated, rev1, 'old')
    client.request(run_path(after['id']) + '/compare?baseline=' + other['id'], good=(422,))
    legacy_cross = None
    if legacy:
        require(legacy['hashes'] == snapshot(client, old_run), 'upgrade/append rewrote old report or evidence')
        same = {case: ('UNCHANGED_PASS' if status == 'PASS' else 'STILL_FAILING') for case, status in TRUTH['old'].items()}
        compare(client, old_run, before['id'], same)
        legacy_cross = compare(client, old_run, after['id'], dict.fromkeys(FORWARD, 'INCOMPARABLE'))
        require(all(legacy_cross[k]['reason_code'] == 'RULE_DEFINITION_UNKNOWN'
                    for k in ('departure', 'arrivals', 'title_visible', 'policy', 'queue')),
                'pre-fingerprint runs must not be interpreted as changed or comparable across revisions')
    return {'passed': True, 'version': '0.4.0', 'measured_at_utc': datetime.now(timezone.utc).isoformat(),
            'project': project, 'revisions': revised, 'baseline': before, 'current': after,
            'forward': forward, 'backward': backward, 'baseline_hashes': before_hashes,
            'current_hashes': snapshot(client, after['id']),
            'negative_requests': {label: code for _, _, code, label in negatives},
            'cross_project_comparison': '422', 'v03_cross_revision_guard': legacy_cross,
            'v03_history_unchanged': bool(legacy)}


def after_restart(client: Client, previous: dict) -> dict:
    health(client, '0.4.0')
    require(previous.get('passed') and previous.get('version') == '0.4.0', 'malformed previous result')
    project, revisions = previous['project'], previous['revisions']
    before, after = previous['baseline'], previous['current']
    require(client.json(project_path(project) + '/revisions') == revisions, 'revision history changed after restart')
    require(snapshot(client, before['id']) == previous['baseline_hashes']
            and snapshot(client, after['id']) == previous['current_hashes'], 'saved evidence not preserved across restart')
    old = run_project(client, project, before['revision'], 'old')
    newest = run_project(client, project, after['revision'], 'new', explicit=False)
    require(compare(client, old['id'], newest['id'], FORWARD) == previous['forward'], 'classification changed after restart')
    return {'passed': True, 'exact_old_rerun': old, 'latest_default_rerun': newest, 'saved_report_and_evidence_preserved': True}


def workbench(client: Client, output: Path) -> dict:
    from playwright.sync_api import expect, sync_playwright

    health(client, '0.4.0')
    output.mkdir(parents=True, exist_ok=True)
    require(not any(output.iterdir()), 'UI artifact destination must be empty')
    project = register(client, NAME + ' / Browser')
    rev1 = project['revision']
    host = f'127.0.0.1:{client.port}'
    origin = 'http://' + host
    base = project_path(project)
    errors = []
    with sync_playwright() as playwright:
        executable = os.environ.get('SHIPREADY_CHROMIUM_EXECUTABLE')
        flags = {'executable_path': executable} if executable else {}
        using = playwright.chromium.launch(headless=True, chromium_sandbox=True, **flags)
        with using, using.new_context(viewport={'width': 1440, 'height': 900}, service_workers='block') as context:
            def local_only(route):
                url = urlsplit(route.request.url)
                if (url.scheme, url.netloc) == ('http', host):
                    route.continue_()
                else:
                    route.abort()

            context.route('**/*', local_only)
            page = context.new_page()
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(origin)
            expect(page.get_by_text('服务在线', exact=True)).to_be_visible()
            page.get_by_role('navigation', name='选择项目').get_by_role('button', name=project['name']).click()
            versions = page.get_by_label('选择项目版本', exact=True)
            expect(versions).to_have_value(rev1)

            def click_run(revision, edition):
                with page.expect_response(lambda r: r.url == origin + base + '/runs' and r.request.method == 'POST') as posted:
                    page.get_by_role('button', name='运行项目', exact=True).click()
                r = posted.value
                require(r.status == 202 and r.request.post_data_json == {'revision': revision},
                        'workbench did not submit the exact selected revision')
                run = attested(client, r.json()['id'], project, revision, edition)
                expect(page.locator('.run-meta .mono')).to_have_text(run['id'], timeout=20_000)
                expect(page.locator('.status-badge')).to_have_text('失败', timeout=20_000)
                return run

            previous = click_run(rev1, 'old')
            run_count = len(client.json('/api/runs'))
            page.get_by_role('button', name='添加新版本', exact=True).click()
            dialog = page.get_by_role('dialog', name='添加新版本')
            expect(dialog).to_be_visible()
            add = dialog.get_by_role('button', name='添加新版本', exact=True)
            expect(add).to_be_disabled()
            dialog.locator('#project-html').set_input_files({
                'name': 'qa-transit-v2.html', 'mimeType': 'text/html', 'buffer': html_source('new').encode(),
            })
            dialog.locator('#project-manifest').set_input_files({
                'name': 'transit-checks.json', 'mimeType': 'application/json',
                'buffer': json.dumps({'checks': CHECKS['new']}).encode(),
            })
            expect(add).to_be_enabled()
            page.screenshot(path=str(output / 'revision-upload.png'))
            with page.expect_response(lambda r: r.url == origin + base + '/revisions' and r.request.method == 'POST') as posted:
                add.click()
            r = posted.value
            require(r.status == 201 and r.request.post_data_json == payload('new', rev1),
                    'workbench did not append the supplied HTML and checks to the displayed base')
            rev2 = r.json()['revision']
            expect(dialog).not_to_be_visible()
            expect(versions).to_have_value(rev2)
            require(len(client.json('/api/runs')) == run_count, 'revision upload implicitly started a test')
            newest = click_run(rev2, 'new')
            page.get_by_role('button', name='版本对比', exact=True).click()
            baseline = page.get_by_label('选择基准运行', exact=True)
            expect(baseline).to_be_visible()
            baseline.select_option(previous['id'])
            page.get_by_role('button', name='开始比较', exact=True).click()
            expect(page.get_by_text('部分可比', exact=True)).to_be_visible()
            for selector, count in [('回归', 1), ('已修复', 1), ('不可对比', 4)]:
                tile = page.locator('.comparison-counts').get_by_role('button', name=re.compile(selector))
                expect(tile.locator('strong')).to_have_text(str(count))
            for lane in ('基准运行', '当前运行'):
                image = page.get_by_role('img', name=re.compile(lane + '截图'))
                expect(image).to_be_visible()
                require(image.evaluate('(img) => img.decode().then(()=>img.naturalWidth)') >= 200,
                        f'{lane}: browser could not decode displayed evidence')
            with page.expect_download() as downloaded:
                page.get_by_role('link', name='比较报告', exact=True).click()
            notes = downloaded.value.path().read_text(encoding='utf-8')
            require(all(run['id'] in notes for run in (previous, newest)) and '(REGRESSION) | 1 |' in notes
                    and '(FIXED) | 1 |' in notes, 'download was not the displayed comparison')
            page.screenshot(path=str(output / 'revision-comparison.png'))
            versions.select_option(rev1)
            rerun = click_run(rev1, 'old')
            require(rerun['id'] != previous['id'], 'historical rerun overwrote the first run')
            require(SOURCE_MARK not in page.content(), 'frontend embedded the offline source into the workbench')
            page.set_viewport_size({'width': 390, 'height': 844})
            require(page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'),
                    'revision workbench overflows at 390px')
            require(not errors, f'workbench JS errors: {errors}')
    return {'passed': True, 'project_id': project['id'], 'baseline': previous, 'current': newest,
            'exact_old_rerun': rerun, 'browser_screenshots': ['revision-upload.png', 'revision-comparison.png'],
            'explicit_run_only': True, 'both_comparison_evidence_images_decoded': True,
            'markdown_download_verified': True, 'no_mobile_horizontal_overflow_at_390_px': True, 'page_errors': errors}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=7860)
    parser.add_argument('--out', type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--seed-v03', action='store_true')
    mode.add_argument('--legacy-seed', type=Path)
    mode.add_argument('--after-restart', type=Path)
    mode.add_argument('--ui-artifacts', type=Path, help='Exercise the real workbench and save screenshots')
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or (args.out and args.out.exists()):
        parser.error('supply a valid loopback port and an unused result path')
    client = Client(args.port, 20)
    if args.seed_v03:
        result = seed(client)
    elif args.after_restart:
        result = after_restart(client, json.loads(args.after_restart.read_text(encoding='utf-8')))
    elif args.ui_artifacts:
        result = workbench(client, args.ui_artifacts)
    else:
        result = qualify(client, json.loads(args.legacy_seed.read_text(encoding='utf-8')) if args.legacy_seed else None)
    if args.out:
        write_json(args.out, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
