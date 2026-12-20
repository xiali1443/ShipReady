# ShipReady · HTTP API

Default: `http://127.0.0.1:7860`. Interactive OpenAPI: `/docs`; spec:
`/openapi.json`. Browser submissions from a non-loopback origin are rejected.
Run locally, not as a public multi-tenant service.

| Method | Path | Response |
|---|---|---|
| GET | `/api/health` | `status`, API `version`, `fixture_ids`, `live_configured`. Readiness does not validate the provider remotely. |
| GET | `/api/projects?limit=100&offset=0` | Locally stored project metadata, newest first; no HTML or checks. |
| POST | `/api/projects` | 201 and metadata only; see the single-file snapshot contract below. |
| GET | `/api/projects/{id}` | Metadata only for one local project. |
| POST | `/api/projects/{id}/runs` | 202 and standard queued run. Empty body or `{}`; model mode is always `mock`. |
| POST | `/api/runs` | 202 and queued run. Fields: `fixture` is `good` or `faulty`; `model_mode` is `mock` (default) or `live`. Unknown fields are rejected. 429 if the in-process queue is full. |
| GET | `/api/runs?limit=100&offset=0` | Plain array of runs, newest first. |
| GET | `/api/runs/{id}` | Persisted run record including cases and events. |
| DELETE | `/api/runs/{id}` | Cancels an active run. Returns the cancelled record. 409 for a completed run other than CANCELLED. Does not delete history. |
| GET | `/api/runs/{current_id}/compare?baseline={baseline_id}` | Compare two distinct saved, terminal runs. Direction is baseline → current; unknown run 404, active 409, same ID 422. |
| GET | `/api/runs/{current_id}/compare.md?baseline={baseline_id}` | Download the same comparison as Markdown. |
| GET | `/api/runs/{id}/events` | SSE replay of stored events followed by live events until the run is terminal. Supports `Last-Event-ID` or `?after=`. |
| GET | `/api/runs/{id}/report.json` | The same run snapshot as the detail endpoint. |
| GET | `/api/runs/{id}/report.html` | Human-readable case table, evidence links and expandable event log. Escaped text; no client-side code. |
| GET | `/api/runs/{id}/report.pdf` | Standalone PDF snapshot. Attachment response. |
| GET | `/api/runs/{id}/FIX_TASKS.md` | Downloadable Markdown listing evidence-linked follow-up tasks for observed failures. |
| GET | `/api/runs/{id}/artifacts/{filename}` | Only evidence linked by a recorded case. Screenshots/video display inline; text-like files download. |

Example:

```sh
curl -H 'Content-Type: application/json' \
  -d '{"fixture":"faulty","model_mode":"mock"}' http://127.0.0.1:7860/api/runs
```

Run fields: `id` (opaque), `fixture`, `status`, `model_mode`, `created_at`,
`finished_at`, `cases`, `events`, and optional descriptive `metadata`.
A case has `id`, `title`, `expected`, `actual`, `status`, and `evidence` (array of
relative filenames). Requirement traceability is available at
`metadata.requirement_refs` (case ID, requirement ID, source, line range); live
advisory labels at `metadata.model_triage` do not alter case verdicts. The
evidence manifest records SHA-256 and byte lengths of captured files within
the run digest budget, for later comparison. When a file is missing, results needing that evidence
are reported as UNVERIFIED rather than passed. Evidence references are local
HTTP links while the workbench is running, not embedded in the HTML export.

Run status progresses QUEUED → RUNNING → a terminal state: PASS, FAIL, PARTIAL,
BLOCKED, UNVERIFIED, CANCELLED. Unknown runs return 404. Model mode indicates
how planning was requested; it is not evidence by itself.

The SSE payload uses default message frames:

```text
id: 3
data: {"type":"run.started","message":"Fixture verification started.","status":"RUNNING","ts":"2026-01-02T03:04:05.000Z","seq":3}
```

After a terminal event, clients should close their EventSource to avoid its
default reconnection behavior. The server also closes the stream. For a
non-streaming implementation, poll the detail endpoint until terminal.


## Run comparisons (v0.2)

Comparison uses saved functional results, not another browser or model run.
It does not update either saved report. Before comparing a case, ShipReady
rechecks case-linked evidence against the run's stored byte length and
SHA-256 manifest. Missing or altered evidence is excluded, not counted as a
new regression. A comparable verdict needs intact screenshot evidence and
matching requirement identities/check criteria. Legacy runs without a
fixture revision can still compare on their observable evidence and criteria.

New runs record the packaged fixture's revision hash at execution under
`metadata.fixture_revision`. A fixture revision difference is traceable but
does not by itself make stable requirements incomparable: comparing two
software revisions is precisely the intended workflow. A revision hash is not
a signature or proof of the test's functional correctness.


## Local HTML project snapshots (v0.3)

This version can import a **single UTF-8 HTML file you own** and a
declarative list of functional acceptance checks. It cannot import a repository,
install dependencies, run build/start commands, accept a target URL, or browse
other pages through a test plan. Imported runs operate in an isolated offline
browser session against the one local snapshot and never invoke the model
provider. No arbitrary Playwright code or CSS selector is accepted.

Send `application/json` with no query-string options:

```json
{
  "name": "Personal checklist",
  "html": "<!doctype html><main><h1 data-testid='title'>My checklist</h1></main>",
  "checks": [
    {"id":"title_text","title":"Checklist title","type":"text_contains",
     "test_id":"title","expected":"My checklist"},
    {"id":"mobile","title":"No horizontal overflow","type":"no_overflow"}
  ]
}
```

- The body cap is 2 MiB, including JSON overhead, with or without
  `Content-Length`. The HTML field itself must be nonblank and no more than
  256 KiB after UTF-8 encoding. The project name is 1–100 characters, check
  titles are 1–160 characters, and there must be 1–12 checks.
- Checks must specify `id`, `title`, and `type`. IDs use ASCII letters/digits
  with underscores and hyphens after the first letter/digit (64 max).
  They are unique without regard to case and must not be Windows device names
  (CON, PRN, AUX, NUL, COM1–COM9 or LPT1–LPT9). `*_test_id` values use exact
  `data-testid` attributes, with ASCII letters/digits and optional underscores,
  periods, colons and hyphens after the first letter/digit (64 max).
- Only the additional fields listed below are valid for each type. `expected`
  is a nonblank, case-sensitive substring (up to 400 characters); `value` is
  text up to 400 characters, including the empty string. Unknown fields and
  duplicate JSON keys are rejected.

| Check type | Required additional fields |
|---|---|
| `visible` | `test_id` |
| `text_contains` | `test_id`, `expected` |
| `click_then_text` | `action_test_id`, `test_id`, `expected` |
| `fill_click_reload_text` | `input_test_id`, `value`, `action_test_id`, `test_id`, `expected` |
| `no_overflow` | none |

Project responses have exactly `id`, `name`, `revision`, `checks_count`,
and `created_at`. IDs are generated lowercase hexadecimal; the revision is a
SHA-256 of the canonical HTML/check snapshot. Neither the source nor the
raw check list is returned by the registration/list/detail endpoints. Snapshots
are private local files under `SHIPREADY_DATA_DIR/projects` (by default
`var/shipready/projects`). They are not committed, uploaded, or edited in
place by the API. The registry holds up to 200 local snapshots. Keep test data
synthetic and do not put production credentials in HTML or acceptance checks.
Run evidence and reports may contain text displayed or checked in the fixture.

Start a run through `POST /api/projects/{id}/runs` without parameters. Use
the normal run/event/report endpoints afterward. The run identifies its fixture
as `project:<id>`; once complete, its metadata identifies the project revision.
Only two runs from the **same imported project ID** may be compared. Registering
another snapshot creates a new project ID, even if its content is identical.
Cross-project comparison and comparison of imported versus bundled runs are
not supported. Existing bundled fixtures retain their normal comparison
behavior.

Registration returns 422 for invalid fields/JSON, 413 for an oversized HTTP
body, 415 for an unsupported upload media type and 409 if the registry is full.
A project run returns 404 for unknown projects, 409 if its stored snapshot
cannot be verified, or 422 for nonempty run options. Inspect the terminal run
status and actual evidence before claiming passing functional acceptance.
