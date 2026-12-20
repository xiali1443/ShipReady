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
