"""Independently verify the v1.0 failure-review UI with real offline Chromium.

Run after building frontend/dist. Starts its own process and data directory,
uses synthetic fixtures and the Mock/no-provider path, and only reaches
loopback. Screenshots contain only the synthetic QA workbench.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import quote, urlsplit

from playwright.sync_api import expect, sync_playwright

from qa.benchmark import CheckFailure, Client, load_truth, png_dimensions, require, wait_run
from qa.platform_smoke import launch_env, safe_log
from qa.regression_smoke import write_json
from qa.revision_smoke import CHECKS, TRUTH, html_source


ROOT = Path(__file__).resolve().parents[1]
READY = re.compile(r'Uvicorn running on http://127\.0\.0\.1:(\d+)')
PROJECT = 'QA Evidence Review'
PNG = re.compile(r'[a-zA-Z0-9_.-]+\.png\Z')


@contextmanager
def workbench_server():
    require((ROOT / 'frontend' / 'dist' / 'index.html').is_file(),
            'Build the workbench first (npm --prefix frontend run build).')
    with TemporaryDirectory(prefix='ShipReady failure review ') as temporary:
        base = Path(temporary)
        env = launch_env(base, 'windows' if os.name == 'nt' else 'linux')
        env.update(SHIPREADY_DATA_DIR=str(base / 'private-state'), SHIPREADY_LIVE_ENABLED='0', PYTHONIOENCODING='utf-8')
        log_path = base / 'workbench.log'
        opts = {'start_new_session': True} if os.name != 'nt' else {}
        with log_path.open('wb') as log:
            proc = subprocess.Popen(
                [sys.executable, '-m', 'uvicorn', 'shipready.api:app', '--host', '127.0.0.1', '--port', '0', '--no-access-log'],
                cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **opts,
            )
        try:
            deadline = monotonic() + 25
            while monotonic() < deadline and proc.poll() is None:
                match = READY.search(log_path.read_text(encoding='utf-8', errors='replace'))
                if match:
                    client = Client(int(match[1]), 8)
                    info = client.json('/api/health')
                    require(info.get('status') == 'ok' and info.get('live_configured') is False,
                            'verification requires the isolated workbench with all model calls disabled')
                    require(client.json('/api/runs') == [] and client.json('/api/projects') == [],
                            'temporary workbench unexpectedly contained existing data')
                    yield client, info['version']
                    return
                sleep(.15)
            raise CheckFailure('isolated Uvicorn did not start')
        except Exception:
            print(safe_log(log_path.read_text(encoding='utf-8', errors='replace')[-5000:]), file=sys.stderr)
            raise
        finally:
            if proc.poll() is None:
                if os.name == 'nt':
                    proc.terminate()
                else:
                    os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    if os.name == 'nt':
                        proc.kill()
                    else:
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=10)


def fixture_run(page, client: Client, origin: str, fixture: str) -> dict:
    page.get_by_role('button', name='新建验收', exact=True).click()
    modal = page.get_by_role('dialog', name='新建验收')
    expect(modal).to_be_visible()
    modal.locator(f'input[name="fixture"][value="{fixture}"]').check()
    modal.locator('input[name="model-mode"][value="mock"]').check()
    with page.expect_response(lambda r: r.url == origin + '/api/runs' and r.request.method == 'POST') as posted:
        modal.get_by_role('button', name='开始验收', exact=True).click()
    response = posted.value
    require(response.status == 202 and response.request.post_data_json == {'fixture': fixture, 'model_mode': 'mock'},
            'workbench did not start the intended Mock fixture')
    return observed_run(page, client, response.json()['id'], load_truth()[fixture], fixture)


def observed_run(page, client: Client, run_id: str, truth: dict, fixture: str) -> dict:
    run = wait_run(client, run_id, 90)
    status = 'FAIL' if 'FAIL' in truth.values() else 'PASS'
    require(run.get('fixture') == fixture and run.get('model_mode') == 'mock' and run.get('status') == status
            and {case['id']: case['status'] for case in run['cases']} == truth,
            'browser measurements did not match independently maintained fixture values')
    expect(page.locator('.run-meta .mono').first).to_have_text(run_id)
    expect(page.locator('.status-badge')).to_have_text('失败' if status == 'FAIL' else '通过', timeout=24_000)
    return run


def import_and_run(page, client: Client, origin: str) -> dict:
    page.get_by_role('button', name='导入项目', exact=True).click()
    dialog = page.get_by_role('dialog', name='导入本地项目')
    expect(dialog).to_be_visible()
    dialog.get_by_label('项目名称').fill(PROJECT)
    dialog.locator('#project-html').set_input_files({
        'name': 'synthetic-review.html', 'mimeType': 'text/html', 'buffer': html_source('old').encode(),
    })
    dialog.locator('#project-manifest').set_input_files({
        'name': 'synthetic-checks.json', 'mimeType': 'application/json',
        'buffer': json.dumps({'checks': CHECKS['old']}).encode(),
    })
    with page.expect_response(lambda r: r.url == origin + '/api/projects' and r.request.method == 'POST') as posted:
        dialog.get_by_role('button', name='导入项目', exact=True).click()
    require(posted.value.status == 201, 'workbench did not accept the QA-owned project')
    project = posted.value.json()
    expect(page.get_by_role('heading', name=PROJECT, exact=True)).to_be_visible()
    path = f'/api/projects/{project["id"]}/runs'
    with page.expect_response(lambda r: r.url == origin + path and r.request.method == 'POST') as created:
        page.get_by_role('button', name='运行项目', exact=True).click()
    response = created.value
    require(response.status == 202 and response.request.post_data_json == {'revision': project['revision']},
            'imported-project run did not target the displayed revision')
    result = observed_run(page, client, response.json()['id'], TRUTH['old'], 'project:' + project['id'])
    require(result['metadata']['fixture_revision'] == project['revision'], 'run used an unintended imported snapshot')
    return result


def selected_failure(page, run: dict, case: dict, client: Client) -> str:
    selected = page.locator('.case-list .case-row[aria-pressed="true"]')
    expect(selected).to_have_count(1)
    expect(selected).to_contain_text(case['title'])
    panel = page.get_by_role('region', name='原始验收证据', exact=True)
    analysis = panel.get_by_role('region', name='失败分析', exact=True)
    expect(analysis).to_be_visible()
    for label in ('预期结果', '实际结果'):
        expect(analysis.get_by_text(label, exact=True)).to_be_visible()
    require(case['expected'] != case['actual'], 'the selected fixture has no distinct expected/observed evidence')
    for value in (case['expected'], case['actual']):
        expect(analysis).to_contain_text(value)
    expect(analysis.get_by_text(re.compile(r'排查建议\s*[（(]本地[)）]'))).to_be_visible()
    expect(analysis).to_contain_text(re.compile(r'(不是|并非|不代表|未确认|尚未确定).{0,14}根因'))
    expect(analysis.get_by_text('模型辅助标签', exact=True)).to_have_count(0)

    files = [name for name in case['evidence'] if PNG.fullmatch(name)]
    require(bool(files), 'selected failing item does not have a PNG artifact')
    evidence = panel.locator('.screen-view img')
    expect(evidence).to_be_visible()
    path = f'/api/runs/{run["id"]}/artifacts/{quote(files[0], safe="")}'
    expect(evidence).to_have_attribute('src', path)
    expect(evidence).to_have_attribute('alt', '运行截图：' + files[0])
    media, raw = client.request(path)
    require(media == 'image/png', 'the screenshot was not served as a PNG')
    expected_size = png_dimensions(raw)
    live_size = tuple(evidence.evaluate('(img) => img.decode().then(() => [img.naturalWidth, img.naturalHeight])'))
    require(expected_size == live_size and min(live_size) >= 200, 'the viewer did not decode the real screenshot')
    entry = next((row for row in run['metadata']['evidence_manifest'] if row['filename'] == files[0]), None)
    require(entry and entry['sha256'] == hashlib.sha256(raw).hexdigest(), 'the visible screenshot is not in the run evidence manifest')
    original = panel.get_by_role('link', name='打开原始截图', exact=True)
    expect(original).to_have_attribute('href', path)
    return path


def zoom_by_keyboard(page, path: str) -> None:
    button = page.get_by_role('button', name='放大截图', exact=True)
    expect(button).to_be_enabled()
    button.focus()
    expect(button).to_be_focused()
    button.press('Enter')
    dialog = page.get_by_role('dialog', name='截图预览', exact=True)
    expect(dialog).to_be_visible()
    photo = dialog.get_by_role('img')
    expect(photo).to_have_attribute('src', path)
    require(photo.evaluate('(img) => img.decode().then(() => img.naturalWidth)') >= 200,
            'the enlarged evidence did not decode')
    expect(dialog.get_by_role('button', name='关闭预览', exact=True)).to_be_focused()
    page.keyboard.press('Escape')
    expect(dialog).not_to_be_visible()
    expect(button).to_be_focused()
    button.click()
    expect(dialog).to_be_visible()
    dialog.get_by_role('button', name='关闭预览', exact=True).click()
    expect(dialog).not_to_be_visible()


def review_failed(page, run: dict, client: Client, artifacts: Path) -> str:
    failures = [case for case in run['cases'] if case['status'] == 'FAIL']
    first_path = selected_failure(page, run, failures[0], client)
    zoom_by_keyboard(page, first_path)
    case_rows = page.locator('.case-list .case-row')
    expect(case_rows).to_have_count(len(run['cases']))
    show_failed = page.get_by_role('button', name=re.compile(r'^失败项(?:\s|$)'))
    show_all = page.get_by_role('button', name=re.compile(r'^全部验收项(?:\s|$)'))
    expect(show_all).to_have_attribute('aria-pressed', 'true')
    show_failed.focus()
    show_failed.press('Space')
    expect(show_failed).to_have_attribute('aria-pressed', 'true')
    expect(show_failed).to_be_focused()
    expect(case_rows).to_have_count(len(failures))
    for passing in [row for row in run['cases'] if row['status'] == 'PASS']:
        expect(case_rows.filter(has_text=passing['title'])).to_have_count(0)
    expect(case_rows.first).to_contain_text(failures[0]['title'])
    case_rows.filter(has_text=failures[1]['title']).click()
    require(selected_failure(page, run, failures[1], client) != first_path, 'choosing another failure kept the first screenshot')
    show_all.focus()
    show_all.press('Space')
    expect(show_all).to_have_attribute('aria-pressed', 'true')
    expect(case_rows).to_have_count(len(run['cases']))
    passing = next(row for row in run['cases'] if row['status'] == 'PASS')
    case_rows.filter(has_text=passing['title']).click()
    expect(page.get_by_role('region', name='失败分析', exact=True)).not_to_be_visible()
    case_rows.filter(has_text=failures[0]['title']).click()
    selected_failure(page, run, failures[0], client)
    show_failed.click()
    expect(case_rows).to_have_count(len(failures))
    require(page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), '1440px review has horizontal overflow')
    page.evaluate('window.scrollTo(0, 0)')
    page.screenshot(path=str(artifacts / 'failure-desktop.png'), full_page=True)
    page.set_viewport_size({'width': 390, 'height': 844})
    expect(page.get_by_role('region', name='失败分析', exact=True)).to_be_visible()
    require(page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), '390px review has horizontal overflow')
    bounds = page.locator('.screen-view img').bounding_box()
    require(bounds and bounds['x'] >= -1 and bounds['x'] + bounds['width'] <= 391, 'mobile screenshot spills horizontally')
    page.screenshot(path=str(artifacts / 'failure-mobile.png'), full_page=True)
    page.set_viewport_size({'width': 1440, 'height': 900})
    return first_path


def missing_artifact(context, client: Client, origin: str, first_path: str, run: dict) -> None:
    """Simulate a 404 for one PNG response, without deleting/altering the actual evidence."""
    failed = next(case for case in run['cases'] if case['status'] == 'FAIL')
    page = context.new_page()
    unavailable = []

    def not_found(route):
        unavailable.append(route.request.url)
        route.fulfill(status=404, content_type='text/plain', body='Missing synthetic PNG')

    page.route(origin + first_path, not_found)
    page.goto(origin)
    expect(page.locator('.run-meta .mono').first).to_have_text(run['id'])
    expect(page.get_by_role('region', name='失败分析', exact=True)).to_contain_text(failed['actual'])
    expect(page.locator('.screen-view img')).to_have_count(0)
    expect(page.get_by_role('region', name='原始验收证据').get_by_text('无法加载截图预览', exact=True)).to_be_visible()
    expect(page.get_by_role('link', name='打开原始截图', exact=True)).not_to_be_visible()
    require(bool(unavailable), 'missing-artifact branch was not actually exercised in the browser')
    require(client.request(first_path)[0] == 'image/png', 'the synthetic missing-artifact test changed real evidence')
    page.close()


def exercise(client: Client, artifacts: Path, version: str) -> dict:
    origin = f'http://127.0.0.1:{client.port}'
    errors: list[str] = []
    report: dict = {}
    with sync_playwright() as playwright:
        executable = os.environ.get('SHIPREADY_CHROMIUM_EXECUTABLE')
        options = {'executable_path': executable} if executable else {}
        with playwright.chromium.launch(headless=True, chromium_sandbox=True, args=['--disable-background-networking'],
                                       **options) as browser:
            with browser.new_context(viewport={'width': 1440, 'height': 900}, service_workers='block') as context:
                def loopback_only(route):
                    url = urlsplit(route.request.url)
                    if (url.scheme, url.netloc) == ('http', f'127.0.0.1:{client.port}'):
                        route.continue_()
                    else:
                        route.abort()

                context.route('**/*', loopback_only)
                context.on('page', lambda new_page: new_page.on('pageerror', lambda error: errors.append(str(error))))
                page = context.new_page()
                page.goto(origin)
                expect(page.get_by_text('服务在线', exact=True)).to_be_visible()
                expect(page.get_by_text('还没有运行记录。', exact=True)).to_be_visible()
                expect(page.get_by_role('heading', name='交付结论，要有证据。', exact=True)).to_be_visible()
                expect(page.get_by_role('region', name='失败分析', exact=True)).not_to_be_visible()

                good = fixture_run(page, client, origin, 'good')
                expect(page.get_by_role('region', name='失败分析', exact=True)).not_to_be_visible()
                expect(page.locator('.case-list .case-row')).to_have_count(7)
                empty_filter = page.get_by_role('button', name=re.compile(r'^失败项(?:\s|$)'))
                empty_filter.click()
                expect(page.get_by_text('本次运行没有已确认的失败项。', exact=True)).to_be_visible()
                expect(page.get_by_role('region', name='失败分析', exact=True)).not_to_be_visible()
                page.get_by_role('button', name=re.compile(r'^全部验收项(?:\s|$)')).click()
                expect(page.locator('.case-list .case-row')).to_have_count(7)
                faulty = fixture_run(page, client, origin, 'faulty')
                original = review_failed(page, faulty, client, artifacts)
                missing_artifact(context, client, origin, original, faulty)
                owned = import_and_run(page, client, origin)
                first = next(case for case in owned['cases'] if case['status'] == 'FAIL')
                selected_failure(page, owned, first, client)
                require(not errors, f'workbench JavaScript errors: {errors}')
                report = {'passed': True, 'version': version, 'chromium': browser.version,
                          'run_ids': {'good': good['id'], 'faulty': faulty['id'], 'imported': owned['id']},
                          'built_in_faulty_failures': 6, 'imported_failures': 3,
                          'checked': ['fresh and all-pass UI has no failure analysis',
                                      'first measured failing assertion selected',
                                      'expectation, observation and local checklist tied to one assertion',
                                      'filter by failed/all and switch screenshot by case',
                                      'native keyboard focus, Escape and screenshot decoding',
                                      'simulated 404 fallback preserved original evidence and verdict',
                                      'same real review for imported offline project',
                                      'no horizontal overflow at 1440px and 390px'],
                          'screenshots': ['failure-desktop.png', 'failure-mobile.png'],
                          'page_errors': errors, 'model_used': False}
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--artifacts', type=Path, required=True)
    opts = parser.parse_args()
    require(not opts.out.exists(), 'verification result output already exists')
    opts.artifacts.mkdir(parents=True, exist_ok=True)
    require(not any(opts.artifacts.iterdir()), 'artifact directory must be empty')
    with workbench_server() as (client, version):
        report = exercise(client, opts.artifacts, version)
    write_json(opts.out, report)
    print('PASS: failure review, live browser evidence and keyboard/mobile checks; no model calls.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
