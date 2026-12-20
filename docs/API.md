# ShipReady · HTTP API

Default: `http://127.0.0.1:7860`. Interactive OpenAPI: `/docs`; spec:
`/openapi.json`. Browser submissions from a non-loopback origin are rejected.
Run locally, not as a public multi-tenant service.

| Method | Path | Response |
|---|---|---|
| GET | `/api/health` | `status`, API `version`, `fixture_ids`, `live_configured`. Readiness does not validate the provider remotely. |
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
