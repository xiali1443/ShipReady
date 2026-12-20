"""Exercise the actual local workbench in a disposable Chromium session."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=7860)
    parser.add_argument('--artifacts', type=Path, required=True, help='New directory for verification screenshots')
    args = parser.parse_args()
    if not 1 <= args.port <= 65_535:
        parser.error('Port out of range')
    args.artifacts.mkdir(parents=True, exist_ok=False)
    origin = f'http://127.0.0.1:{args.port}'
    errors: list[str] = []
    results: dict[str, dict] = {}
    with sync_playwright() as p:
        binary = os.environ.get('SHIPREADY_CHROMIUM_EXECUTABLE')
        browser = p.chromium.launch(headless=True, **({'executable_path': binary} if binary else {}))
        with browser.new_context(viewport={'width': 1440, 'height': 900}, service_workers='block') as context:
            def loopback_only(route):
                target = urlsplit(route.request.url)
                if (target.scheme, target.netloc) == ('http', f'127.0.0.1:{args.port}'):
                    route.continue_()
                else:
                    route.abort()

            context.route('**/*', loopback_only)
            page = context.new_page()
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(origin)
            expect(page.get_by_text('服务在线', exact=True)).to_be_visible()
            # New database required: confirm the initial dashboard does not invent runs.
            expect(page.get_by_text('还没有运行记录。', exact=True)).to_be_visible()
            expect(page.get_by_role('heading', name='交付结论，要有证据。')).to_be_visible()
            page.screenshot(path=str(args.artifacts / 'empty.png'))

            for fixture, title, status, passed, failed in (
                ('good', '标准样例', '通过', 7, 0),
                ('faulty', '缺陷样例', '失败', 1, 6),
            ):
                page.get_by_role('button', name='新建验收', exact=True).click()
                modal = page.get_by_role('dialog', name='新建验收')
                expect(modal).to_be_visible()
                modal.locator(f'input[name="fixture"][value="{fixture}"]').check()
                modal.locator('input[name="model-mode"][value="mock"]').check()
                with page.expect_response(lambda resp: resp.url == origin + '/api/runs' and resp.request.method == 'POST') as created:
                    modal.get_by_role('button', name='开始验收').click()
                assert created.value.status == 202
                run_id = created.value.json()['id']
                expect(page.get_by_role('heading', name=title, exact=True)).to_be_visible()
                expect(page.locator('.status-badge')).to_have_text(status, timeout=45_000)
                expect(page.locator('.stats .ink-pass')).to_have_text(str(passed))
                expect(page.locator('.stats .ink-fail')).to_have_text(str(failed))
                expect(page.locator('.case-row')).to_have_count(7)
                expect(page.get_by_role('main', name='交付验收详情').get_by_text('模拟模型', exact=True)).to_be_visible()
                details = page.locator('.assertions dl')
                for label in ('预期结果', '实际结果'):
                    expect(details.locator('dt', has_text=label).locator('xpath=following-sibling::dd[1]')).to_have_text(re.compile(r'\S.+'))
                expect(page.locator('.event')).not_to_have_count(0)
                screen = page.locator('.screen-view img')
                expect(screen).to_be_visible()
                assert f'/api/runs/{run_id}/artifacts/' in (screen.get_attribute('src') or '')
                page.wait_for_function("document.querySelector('.screen-view img')?.naturalWidth >= 200")
                page.get_by_role('button', name='放大截图').click()
                expect(page.locator('.lightbox')).to_be_visible()
                page.get_by_role('button', name='关闭预览').click()
                expect(page.locator('.lightbox')).not_to_be_visible()
                with page.expect_popup() as opened:
                    page.get_by_role('link', name='HTML 报告').click()
                report = opened.value
                expect(report.get_by_role('heading', name='ShipReady verification report')).to_be_visible()
                expect(report.get_by_text(f'Run: {run_id}', exact=False)).to_be_visible()
                report.close()
                with page.expect_download() as downloaded:
                    page.get_by_role('link', name='JSON', exact=True).click()
                payload = json.loads(downloaded.value.path().read_text(encoding='utf-8'))
                assert payload['id'] == run_id and payload['model_mode'] == 'mock' and len(payload['cases']) == 7
                page.screenshot(path=str(args.artifacts / f'{fixture}.png'))
                results[fixture] = {'run_id': run_id, 'passed': passed, 'failed': failed}

            # Switching history and refreshing must not leave another run's evidence selected.
            history = page.get_by_role('complementary', name='验收运行记录')
            history.get_by_role('button', name='标准样例', exact=False).click()
            expect(page.get_by_role('heading', name='标准样例', exact=True)).to_be_visible()
            assert results['good']['run_id'] in (page.locator('.screen-view img').get_attribute('src') or '')
            history.get_by_role('button', name='缺陷样例', exact=False).click()
            expect(page.get_by_role('heading', name='缺陷样例', exact=True)).to_be_visible()
            page.reload()
            expect(history.get_by_role('button', name='标准样例', exact=False)).to_be_visible()
            expect(page.get_by_role('heading', name='缺陷样例', exact=True)).to_be_visible()
            assert results['faulty']['run_id'] in (page.locator('.screen-view img').get_attribute('src') or '')

            page.set_viewport_size({'width': 390, 'height': 844})
            expect(page.get_by_role('heading', name='缺陷样例', exact=True)).to_be_visible()
            assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1'), 'mobile workbench overflows horizontally'
            page.screenshot(path=str(args.artifacts / 'mobile.png'), full_page=True)
            assert not errors, f'Workbench raised JS errors: {errors}'
        browser.close()
    rendered = json.dumps({'checks_passed': True, 'fixtures': results, 'page_errors': errors}, ensure_ascii=False, indent=2)
    (args.artifacts / 'ui-result.json').write_text(rendered + '\n', encoding='utf-8')
    print(rendered)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
