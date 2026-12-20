"""Qualify owned, offline HTML project import on an isolated loopback instance.

The two inputs are original QA-owned pages with known functional outcomes.
No outside site, credential, real account or arbitrary browser command is used.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote, urlsplit

from qa.benchmark import Client, SAFE_ID, check_case, check_fixture, load_truth, parse_events, require, wait_run
from qa.regression_smoke import verify_comparison


SOURCE_ONLY = 'private-fixture-comment-intentionally-not-a-catalog-field'
CHECKS = [
    {'id': 'page_visible', 'title': 'Warehouse workbench is visible', 'type': 'visible', 'test_id': 'headline'},
    {'id': 'inventory_ok', 'title': 'Inventory is shown', 'type': 'text_contains', 'test_id': 'inventory', 'expected': '17 pieces'},
    {'id': 'dispatch_action', 'title': 'Dispatch updates its result', 'type': 'click_then_text',
     'test_id': 'dispatch-result', 'action_test_id': 'dispatch-button', 'expected': 'Dispatched'},
    {'id': 'note_persist', 'title': 'Saved note survives reload', 'type': 'fill_click_reload_text', 'test_id': 'note-result',
     'action_test_id': 'note-save', 'input_test_id': 'note-input', 'value': 'PO-37', 'expected': 'PO-37'},
    {'id': 'mobile_width', 'title': 'Panel fits mobile width', 'type': 'no_overflow'},
]
TRUTH = {
    'good': {row['id']: 'PASS' for row in CHECKS},
    'faulty': {'page_visible': 'PASS', 'inventory_ok': 'FAIL', 'dispatch_action': 'FAIL',
               'note_persist': 'FAIL', 'mobile_width': 'FAIL'},
}


def qa_html(faulty: bool) -> str:
    """Plain deterministic fixture; disjoint from ShipReady’s bundled samples."""
    width = 'min-width:670px;' if faulty else ''
    inventory = '5 pieces' if faulty else '17 pieces'
    dispatch = 'Ready' if faulty else 'Dispatched'
    save = '' if faulty else 'localStorage.setItem("warehouse-note", input.value);'
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>QA Supply Desk</title><style>
  * {{box-sizing:border-box}} body {{font-family:system-ui,sans-serif;background:#e6efe8;color:#14281c;margin:0}}
  main {{max-width:840px;padding:22px;margin:auto;{width}}} section {{background:white;border:1px solid #bbb;padding:14px;margin:12px 0}}
  button,input {{font:inherit;margin-right:5px;margin-bottom:5px;max-width:100%}}
</style></head>
<body><main><h1 data-testid="headline">Supply Desk</h1><!-- {SOURCE_ONLY} -->
<section><h2>Inventory</h2><p data-testid="inventory">In stock: {inventory}</p></section>
<section><h2>Dispatch</h2><button data-testid="dispatch-button">Dispatch order</button>
<p data-testid="dispatch-result">Ready</p></section>
<section><h2>Record</h2><label for="note">Order note</label><input id="note" data-testid="note-input" />
<button data-testid="note-save">Save note</button><p data-testid="note-result">No saved note</p></section></main>
<script>
const pick = (name) => document.querySelector('[data-testid="' + name + '"]');
const input = pick('note-input');
const result = pick('note-result');
const existing = localStorage.getItem('warehouse-note');
if (existing) result.textContent = existing;
pick('dispatch-button').addEventListener('click', () => pick('dispatch-result').textContent = '{dispatch}');
pick('note-save').addEventListener('click', () => {{ {save} result.textContent = input.value; }});
</script></body></html>'''


def project_view(result: dict, name: str) -> dict:
    require(isinstance(result, dict), 'project response not an object')
    require(result.get('name') == name and result.get('checks_count') == len(CHECKS), 'catalog metadata bad')
    identifier, revision = result.get('id'), result.get('revision')
    require(isinstance(identifier, str) and bool(SAFE_ID.fullmatch(identifier)), 'missing valid project ID')
    require(isinstance(revision, str) and bool(re.fullmatch(r'(?:sha256:)?[a-f0-9]{64}', revision)), 'missing project revision')
    require(isinstance(result.get('created_at'), str) and result['created_at'], 'missing project creation time')
    encoded = json.dumps(result, ensure_ascii=False)
    require('html' not in result and 'checks' not in result and SOURCE_ONLY not in encoded, 'raw HTML or manifest exposed through catalog')
    return result


def load_project(client: Client, fixture: str) -> dict:
    name = 'QA Supply Desk / ' + fixture
    payload = {'name': name, 'html': qa_html(fixture == 'faulty'), 'checks': CHECKS}
    meta = project_view(client.json('/api/projects', payload=payload, good=(201,)), name)
    projected = client.json('/api/projects/' + quote(meta['id'], safe=''))
    require(project_view(projected, name) == meta, 'project detail differs from create result')
    return meta


def ownership_checks(client: Client, project: dict, fixture: str) -> dict:
    created = client.json('/api/projects/' + quote(project['id'], safe='') + '/runs', payload={}, good=(202,))
    run = wait_run(client, created['id'], 75)
    fixture_name = 'project:' + project['id']
    require(run.get('fixture') == fixture_name and run.get('model_mode') == 'mock', 'project run escaped its fixture or forced mock mode')
    want = 'PASS' if fixture == 'good' else 'FAIL'
    require(run.get('status') == want, f'{fixture} overall: expected {want}, got {run.get("status")}')
    path = '/api/runs/' + quote(run['id'], safe='')
    cases: dict[str, dict] = {}
    for row in run['cases']:
        check_case(row, client, path, cases)
    actual = {identifier: result['status'] for identifier, result in cases.items()}
    require(actual == TRUTH[fixture], f'{fixture}: wanted {TRUTH[fixture]}, got {actual}')
    report = client.json(path + '/report.json')
    require(report == run, 'run and report do not match')
    metadata = run.get('metadata', {})
    references = metadata.get('requirement_refs', [])
    require(isinstance(references, list) and len(references) == len(CHECKS)
            and {ref.get('case_id') for ref in references} == set(TRUTH[fixture]), 'manifest-to-evidence mapping incomplete')
    require(all(ref.get('requirement_id') and ref.get('source') for ref in references), 'missing requirement references')
    require(project['revision'] in json.dumps(metadata), 'project revision missing from run metadata')
    registered_checks = {row['id']: row for row in CHECKS}
    measured_cases = {row['id']: row for row in run['cases']}
    sources = {ref['source'] for ref in references}
    require(len(sources) == 1, 'registered acceptance rows should point to one saved plan')
    plan_source = next(iter(sources))
    require(isinstance(plan_source, str) and bool(SAFE_ID.fullmatch(plan_source)), 'unsafe or absent plan artifact name')
    _, plan_bytes = client.request(path + '/artifacts/' + quote(plan_source, safe=''))
    plan = json.loads(plan_bytes)
    plan_lines = plan_bytes.decode('utf-8').splitlines()
    require(plan.get('project_id') == project['id'] and plan.get('project_revision') == project['revision'],
            'exported plan not bound to the imported entity and revision')
    for ref in references:
        idx, case = ref['start_line'], ref['case_id']
        require(type(idx) is int and 1 <= idx <= len(plan_lines) and idx == ref.get('end_line'), 'bad acceptance line interval')
        plan_row = json.loads(plan_lines[idx - 1].strip().removesuffix(','))
        require(plan_row.get('check') == registered_checks[case] and plan_row.get('requirement_id') == ref['requirement_id'],
                f'{case}: trace citation does not match imported assertion')
        file = 'check-' + case + '.observation.json'
        require(file in measured_cases[case].get('evidence', []), f'{case}: structured observation is not cited')
        measurement = client.json(path + '/artifacts/' + quote(file, safe=''))
        require(measurement.get('case_id') == case and measurement.get('project_id') == project['id']
                and measurement.get('fixture_revision') == project['revision'] and isinstance(measurement.get('observed'), dict),
                f'{case}: browser observation is not bound to its registered case and revision')
    kind, html = client.request(path + '/report.html')
    require(kind == 'text/html' and run['id'].encode() in html and SOURCE_ONLY.encode() not in html, 'report did not render expected non-source output')
    require(SOURCE_ONLY not in json.dumps(report), 'raw source appeared in JSON report')
    stream_kind, event_data = client.request(path + '/events')
    events = parse_events(event_data)
    require(stream_kind == 'text/event-stream' and events == run['events'] and len(events) >= 2, 'lost or non-persisted progress events')
    return {'run_id': run['id'], 'status': want, 'cases': cases, 'requirement_refs': references, 'events': len(events)}


def validation_checks(client: Client, project_id: str) -> dict[str, str]:
    endpoint = '/api/projects'
    okay = {'name': 'Invalid inputs convention', 'html': qa_html(False), 'checks': CHECKS}
    invalid = {
        'name_limit': {**okay, 'name': 'a' * 101},
        'html_limit': {**okay, 'html': '<!--' + 'a' * (256 * 1024) + '-->'},
        'html_utf8_limit': {**okay, 'html': '<!--' + '测' * 90_000 + '-->'},
        'check_count': {**okay, 'checks': [dict(CHECKS[0], id=f'visible_{i}') for i in range(13)]},
        'unknown_check_type': {**okay, 'checks': [dict(CHECKS[0], type='unknown_check')]},
        'duplicate_check_id': {**okay, 'checks': [CHECKS[0], CHECKS[0]]},
        'missing_action': {**okay, 'checks': [{k: v for k, v in CHECKS[2].items() if k != 'action_test_id'}]},
    }
    results = {}
    before = client.json(endpoint)
    for name, body in invalid.items():
        _, data = client.request(endpoint, payload=body, good=(400, 413, 422))
        require(SOURCE_ONLY.encode() not in data, f'{name}: source returned in validation response')
        results[name] = 'rejected'
    client.request(endpoint + '/not-a-project', good=(404,))
    project_run = endpoint + '/' + quote(project_id, safe='') + '/runs'
    client.request(project_run, payload={'model_mode': 'live'}, good=(400, 422))
    require(client.json(endpoint) == before, 'rejected import appeared in catalog')
    return {**results, 'missing_project': '404', 'live_override': 'rejected'}


def qualify(client: Client, legacy: bool) -> dict:
    health = client.json('/api/health')
    require(health.get('version') == '0.3.0' and health.get('live_configured') is False, 'qualification needs local v0.3.0 with live mode disabled')
    projects = {fixture: load_project(client, fixture) for fixture in TRUTH}
    require(projects['good']['id'] != projects['faulty']['id'] and
            projects['good']['revision'] != projects['faulty']['revision'], 'different imports share an ID or revision')
    listing = client.json('/api/projects')
    require(isinstance(listing, list) and all(p in listing for p in projects.values())
            and SOURCE_ONLY not in json.dumps(listing), 'catalog is incomplete or includes raw source')
    errors = validation_checks(client, projects['good']['id'])
    runs = {fixture: ownership_checks(client, meta, fixture) for fixture, meta in projects.items()}
    repeat = ownership_checks(client, projects['good'], 'good')
    base, cur = runs['good']['run_id'], repeat['run_id']
    same_project = client.json(f'/api/runs/{cur}/compare?baseline={base}')
    verify_comparison(same_project, base, cur, {identifier: 'UNCHANGED_PASS' for identifier in TRUTH['good']})
    client.request(f'/api/runs/{cur}/compare?baseline={runs["faulty"]["run_id"]}', good=(422,))
    previous = None
    if legacy:
        previous = {fixture: check_fixture(client, fixture, truth, 60) for fixture, truth in load_truth().items()}
        require(all(not item['checks_failed'] for item in previous.values()), 'preexisting fixture qualification regressed')
        base, cur = previous['good']['run_id'], previous['faulty']['run_id']
        report = client.json(f'/api/runs/{cur}/compare?baseline={base}')
        verify_comparison(report, base, cur, {identifier: ('UNCHANGED_PASS' if identifier == 'dashboard_load' else 'REGRESSION')
                                              for identifier in load_truth()['good']})
    return {'passed': True, 'version': health['version'], 'measured_at_utc': datetime.now(timezone.utc).isoformat(),
            'projects': projects, 'fresh_imported_runs': runs, 'repeat_run': repeat, 'same_project_comparison': same_project,
            'cross_project_comparison': 'rejected', 'validation': errors, 'v01_v02_compatibility': previous,
            'scope': 'Offline QA-owned HTML pages and existing built-in synthetic fixtures; live mode disabled.'}


def after_restart(client: Client, previous: dict) -> dict:
    require(previous.get('passed') is True and previous.get('version') == '0.3.0', 'not a measured v0.3 qualification result')
    for fixture, project in previous['projects'].items():
        require(project_view(client.json('/api/projects/' + quote(project['id'], safe='')), project['name']) == project,
                f'{fixture}: project changed across restart')
        old = previous['fresh_imported_runs'][fixture]
        detail = client.json('/api/runs/' + quote(old['run_id'], safe=''))
        attested: dict = {}
        for row in detail['cases']:
            check_case(row, client, '/api/runs/' + quote(old['run_id'], safe=''), attested)
        require(detail['status'] == old['status'] and attested == old['cases'], f'{fixture}: historical results not preserved')
    return {'passed': True, 'projects_restored': len(previous['projects']), 'historical_runs_and_pngs_rechecked': len(previous['fresh_imported_runs'])}


def qualify_workbench(client: Client, port: int, output: Path) -> dict:
    """Check file upload and explicitly separate import from starting a run."""
    import os
    from playwright.sync_api import expect, sync_playwright

    require(client.json('/api/health').get('live_configured') is False, 'workbench QA requires live model off')
    output.mkdir(parents=True, exist_ok=False)
    host = f'127.0.0.1:{port}'
    origin = 'http://' + host
    name = 'QA UI Supply Desk'
    errors: list[str] = []
    with sync_playwright() as pw:
        executable = os.environ.get('SHIPREADY_CHROMIUM_EXECUTABLE')
        options = {'executable_path': executable} if executable else {}
        with pw.chromium.launch(headless=True, **options).new_context(
            viewport={'width': 1440, 'height': 900}, service_workers='block',
        ) as browser:
            def local_only(route):
                url = urlsplit(route.request.url)
                if (url.scheme, url.netloc) == ('http', host):
                    route.continue_()
                else:
                    route.abort()

            browser.route('**/*', local_only)
            page = browser.new_page()
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(origin)
            expect(page.get_by_text('服务在线', exact=True)).to_be_visible()
            initial_runs = client.json('/api/runs')
            page.get_by_role('button', name='导入项目', exact=True).click()
            modal = page.get_by_role('dialog', name='导入本地项目')
            expect(modal).to_be_visible()
            button = modal.get_by_role('button', name='导入项目', exact=True)
            expect(button).to_be_disabled()
            modal.locator('#project-html').set_input_files({'name':'supply-qa.html', 'mimeType':'text/html',
                                                            'buffer':qa_html(False).encode('utf-8')})
            modal.locator('#project-manifest').set_input_files({'name':'acceptance.json', 'mimeType':'application/json',
                                                                'buffer':json.dumps({'checks':CHECKS}).encode('utf-8')})
            modal.get_by_label('项目名称').fill(name)
            expect(modal.get_by_text('5 项清单已读取', exact=True)).to_be_visible()
            page.screenshot(path=str(output / 'import-dialog.png'))
            with page.expect_response(lambda r: r.url == origin + '/api/projects' and r.request.method == 'POST') as event:
                button.click()
            require(event.value.status == 201, 'browser project import was rejected')
            project = project_view(event.value.json(), name)
            expect(modal).not_to_be_visible()
            expect(page.get_by_role('heading', name=name, exact=True)).to_be_visible()
            require(client.json('/api/runs') == initial_runs, 'import impermissibly started a run without an explicit action')
            nav = page.get_by_role('navigation', name='选择项目')
            expect(nav.get_by_role('button', name=re.compile(name))).to_have_attribute('aria-pressed', 'true')
            path = '/api/projects/' + project['id'] + '/runs'
            with page.expect_response(lambda r: r.url == origin + path and r.request.method == 'POST') as event:
                page.get_by_role('button', name='运行项目验收', exact=True).click()
            require(event.value.status == 202, 'browser project run was rejected')
            run = event.value.json()
            expect(page.locator('.status-badge')).to_have_text('通过', timeout=70_000)
            expect(page.locator('.stats .ink-pass')).to_have_text('5')
            expect(page.locator('.stats .ink-fail')).to_have_text('0')
            screenshot = page.locator('.screen-view img')
            expect(screenshot).to_have_attribute('src', re.compile('/api/runs/' + run['id'] + '/artifacts/check-.*\\.png'))
            require(screenshot.evaluate('(img) => img.decode().then(() => img.naturalWidth)') >= 200, 'browser screenshot did not decode')
            expect(page.get_by_text('本地项目执行确定性功能检查，不调用外部模型。', exact=True)).to_be_visible()
            require(SOURCE_ONLY not in page.content(), 'HTML source was embedded in the workbench')
            with page.expect_download() as downloaded:
                page.get_by_role('link', name='JSON', exact=True).click()
            report = json.loads(downloaded.value.path().read_text(encoding='utf-8'))
            require(report['id'] == run['id'] and report['fixture'] == 'project:' + project['id']
                    and report['model_mode'] == 'mock', 'wrong JSON was downloaded')
            page.screenshot(path=str(output / 'project-result.png'))
            nav.get_by_role('button', name='内置样例', exact=True).click()
            expect(page.get_by_role('button', name='新建验收', exact=True)).to_be_visible()
            nav.get_by_role('button', name=re.compile(name)).click()
            expect(screenshot).to_have_attribute('src', re.compile('/api/runs/' + run['id'] + '/artifacts/'))
            page.set_viewport_size({'width': 390, 'height': 844})
            require(page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1'), 'imported project view overflows 390px')
            require(not errors, f'workbench emitted JS errors: {errors}')
    return {'passed': True, 'project_id': project['id'], 'run_id': run['id'], 'api_run_mode': 'mock',
            'visible_passes': 5, 'visible_failures': 0, 'ui_checks': ['both files uploaded', 'import did not execute the project',
            'manual run started', 'real screenshot decoded', 'JSON report downloaded', 'project scope switch',
            'no horizontal overflow at 390px'], 'page_errors': errors}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=7860)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--skip-legacy', action='store_true', help='Skip v0.1 and v0.2 compatibility browser checks')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--verify-after-restart', type=Path, help='Existing result from this QA script to verify without creating runs')
    modes.add_argument('--ui-artifacts', type=Path, help='Exercise the real workbench and save screenshots into a new directory')
    args = parser.parse_args()
    if not 1 <= args.port <= 65_535:
        parser.error('port out of range')
    if args.out and args.out.exists():
        parser.error('result output already exists')
    client = Client(args.port, 20)
    if args.verify_after_restart:
        result = after_restart(client, json.loads(args.verify_after_restart.read_text(encoding='utf-8')))
    elif args.ui_artifacts:
        result = qualify_workbench(client, args.port, args.ui_artifacts)
    else:
        result = qualify(client, not args.skip_legacy)
    serialized = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        with args.out.open('x', encoding='utf-8') as handle:
            handle.write(serialized + '\n')
    print(serialized)
    return 0


if __name__ == '__main__':
    sys.exit(main())
