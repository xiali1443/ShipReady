"""Verify v0.2's real workbench comparison against v0.1 seeded history."""

import argparse
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--port', type=int, default=7860)
    p.add_argument('--baseline-snapshot', type=Path, required=True)
    p.add_argument('--artifacts', type=Path, required=True)
    args = p.parse_args()
    if not 1 <= args.port <= 65_535:
        p.error('invalid port')
    baselines = json.loads(args.baseline_snapshot.read_text(encoding='utf-8'))
    assert baselines['version'] == '0.1.0'
    older = {key: rec['id'] for key, rec in baselines['runs'].items()}
    args.artifacts.mkdir(parents=True, exist_ok=False)
    host = f'127.0.0.1:{args.port}'
    origin = f'http://{host}'
    errors = []
    with sync_playwright() as pw:
        binary = os.environ.get('SHIPREADY_CHROMIUM_EXECUTABLE')
        options = {'executable_path': binary} if binary else {}
        browser = pw.chromium.launch(headless=True, **options)
        with browser.new_context(viewport={'width': 1440, 'height': 900}, service_workers='block') as context:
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
            page.get_by_role('button', name='新建验收', exact=True).click()
            dialog = page.get_by_role('dialog', name='新建验收')
            dialog.locator('input[name="fixture"][value="faulty"]').check()
            dialog.locator('input[name="model-mode"][value="mock"]').check()
            with page.expect_response(lambda r: r.url == origin + '/api/runs' and r.request.method == 'POST') as create:
                dialog.get_by_role('button', name='开始验收').click()
            assert create.value.status == 202
            current = create.value.json()['id']
            expect(page.get_by_role('heading', name='缺陷样例', exact=True)).to_be_visible()
            expect(page.locator('.status-badge')).to_have_text('失败', timeout=45_000)
            page.get_by_role('button', name='版本对比', exact=True).click()
            panel = page.get_by_role('region', name='运行对比')
            selector = panel.get_by_label('选择基准运行')

            def compare(base: str, category: str) -> None:
                selector.select_option(base)
                with page.expect_response(lambda r: '/compare?baseline=' + base in r.url) as observed:
                    panel.get_by_role('button', name='开始比较', exact=True).click()
                assert observed.value.status == 200
                expect(panel.get_by_role('status')).to_have_text('已比较')
                counts = panel.get_by_role('button', name=re.compile('^' + category + r'\s*6$'))
                expect(counts).to_be_visible()
                expect(panel.locator('.compare-row')).to_have_count(7)
                counts.click()
                expect(panel.locator('.compare-row')).to_have_count(6)
                for lane, run_id in [('基准运行证据', base), ('当前运行证据', current)]:
                    image = panel.get_by_role('region', name=lane).get_by_role('img')
                    expect(image).to_have_attribute('src', re.compile(f'/api/runs/{run_id}/artifacts/.*\\.png'))
                    assert image.evaluate('(img) => img.decode().then(() => img.naturalWidth)') >= 200
                panel.get_by_role('button', name='显示全部', exact=True).click()
                expect(panel.locator('.compare-row')).to_have_count(7)

            compare(older['good'], '回归')
            page.screenshot(path=str(args.artifacts / 'regressions.png'), full_page=True)
            with page.expect_download() as downloaded:
                panel.get_by_role('link', name='比较报告', exact=True).click()
            doc = downloaded.value.path().read_text(encoding='utf-8')
            assert older['good'] in doc and current in doc and '(REGRESSION) | 6 |' in doc

            compare(older['faulty'], '仍失败')
            assert panel.locator('.comparison-meta').inner_text().find(older['good'][:8]) == -1
            page.set_viewport_size({'width': 390, 'height': 844})
            assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1'), 'comparison layout overflows at 390×844'
            page.screenshot(path=str(args.artifacts / 'regressions-mobile.png'), full_page=True)

            page.get_by_role('button', name='运行详情', exact=True).click()
            expect(page.get_by_role('heading', name='验收清单')).to_be_visible()
            assert not errors, f'UI emitted JavaScript errors: {errors}'
        browser.close()
    result = {'passed': True, 'current_run': current, 'baseline_runs': older, 'checks': {
        'browser_submission': True, 'correct_live_comparison_counts': True, 'filter': True,
        'correctly_bound_loaded_images': True, 'markdown_download': True, 'change_baseline': True,
        'mobile_width_390': True, 'return_to_run_details': True,
    }, 'page_errors': errors}
    serialized = json.dumps(result, indent=2, ensure_ascii=False)
    (args.artifacts / 'ui-result.json').write_text(serialized + '\n', encoding='utf-8')
    print(serialized)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
