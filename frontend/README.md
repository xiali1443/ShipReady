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
