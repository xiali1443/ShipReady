# ShipReady workbench

Vue 3 + TypeScript. The workbench lists persisted local runs, starts and cancels bundled-fixture verification, follows server-sent events with a polling fallback, and opens real evidence and report artifacts. It has no model credentials or seeded dashboard results.

From the repository root:

```sh
npm --prefix frontend ci
npm --prefix frontend run build
python -m uvicorn shipready.api:app --host 127.0.0.1 --port 7860
```

Open http://127.0.0.1:7860. During frontend development, start the same local API then run `npm --prefix frontend run dev`; Vite proxies `/api` to port 7860.

For a real-browser smoke check, build the frontend, install the project's Python and Chromium dependencies, then run `python frontend/qa/browser_smoke.py`. The script starts a temporary loopback service with separate data; it executes standard and faulty bundled fixtures, inspects recorded evidence, exercises report downloads and checks layout at 390 pixels. No model key is needed.

## Compare runs

Open a completed run and choose **版本对比**. Select an earlier completed run; the nearest run of the same fixture is preferred. The server validates each side's evidence and rule identity before assigning a comparison category. The workbench shows original screenshots (when available), the reason for each outcome, and a Markdown comparison download. A changed requirement, missing screenshot or cancelled run is not counted as a regression or repair.

The smoke script also compares actual fixture runs in both directions, verifies proof links, and checks that comparison stays usable on a narrow viewport.

## Import an offline HTML project

Choose **导入项目** and provide two UTF-8 files: an offline self-contained HTML page (up to 256 KiB), and a JSON manifest with 1–12 supported functional checks. The form can download or load the vetted [offline notebook example](../examples/offline-project/) as an input. Import does not start a run. Choose **运行项目** after confirming the stored name and check count.

Imported runs do not make model requests. Uploaded HTML is not rendered in the workbench. The runner works on a separate isolated copy, and the workbench displays captured screenshots and observed results only. For a comparative baseline, choose another terminal run of the same project. The browser smoke additionally exercises two actual uploads, malformed manifest rejection, persisted history, same-project comparison and rejected cross-project comparison.

To test a new version of that project, choose **版本历史** → **添加新版本** rather than registering another project. Use **选择项目版本** to pin a previous snapshot for a rerun. Comparing two finished runs only treats unchanged checks with intact evidence as regressions or fixes. See the [two-version example](../docs/PROJECTS.md#对比同一项目的两个版本).
