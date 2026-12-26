# Runtime upgrade independent QA — real browser, loopback services and SOL work order

**Outcome:** independent cross-module synthetic acceptance passes. No user
project, historical data, external service or real credential was used. QA
does not equate a static candidate with executing that line, or a worker
submission with a platform-verified model execution. The current test is not
proof of complete feature/branch coverage, database tracing, backend stacks,
distributed tracing, arbitrary projects or actual production readiness.

## Environment / baseline

The integration agent (00) independently established the original D2 + SOL
integration baseline in a separate cloud copy: 151 tests passed, 128 subtests,
zero failures/errors/skips, 96.83 s. Linux applicable locked dependencies
matched; real official sandbox Chromium was available. See
`docs/upgrade/runtime-round-baseline.md`. This is not a run claimed by 06.

Independent 06 runs used an isolated data-directory per test, independently
launched loopback Uvicorn services, actual Chromium with sandbox enabled and
model calls disabled for all automated checks. The latest combined run of
`tests/test_runtime_upgrade_e2e.py` and `tests/test_runtime_upgrade_agent.py`
was **3 passed in 32.33 s**. Earlier equivalent full runs were 26.98 and
26.34 s. After the optional-trace work-order and reporting enhancement,
the independent actual A/B/C race test was rerun: **1 passed in 24.32 s**
(including new trace-protocol negatives and report revalidation). All real screenshots/observation evidence/trace evidence were
independently SHA256-verified. No user data or source was overwritten.

## Actual acceptance scope

### ShipReady accepts ShipReady (separate service and runner)

Start a second isolated instance, explicitly register it as a loopback service,
approve two independent requirements, and run by the separate primary runner.
Actively click the Classic → Upgrade Workbench button, observe the reachable
V2 project-import control, and perform a real HTTP GET /api/v2/health (status
200, JSON status ok). Both approved requirements PASS, with actual screenshot
and API observation evidence. API request/response/completion trace present.
Service runtime/source binding remains unverified; no code attribution or AI
work order, no recursive analysis.

### Synthetic real vehicle UI/backend race

The public fixture is `examples/runtime-race/`; independent expected condition
is selected vehicle == displayed vehicle with the vehicle's independent
metric. The API has real differential asynchronous delays, and the case rapidly
clicks A→B→C and waits for **three actual completed browser requests**, not a
fixed time. Normal B request and privacy probe are independent cases.

| Revision | Selected / displayed / metric | Run result | Request A / C completion elapsed ms | Coverage (approved denominator 4) |
|---|---|---|---|---|
| A (sequence guard) | CAR-C / CAR-C / 330 | PASS | 2544.665 / 1464.839 | 3 PASS, 1 NOT_TESTED |
| B (guard removed) | CAR-C / CAR-A / 110 | FAIL | 2347.294 / 1133.654 | 2 PASS, 1 FAIL, 1 NOT_TESTED |
| C (sequence + identity guard) | CAR-C / CAR-C / 330 | PASS | 2694.184 / 1574.696 | 3 PASS, 1 NOT_TESTED |

A and C demonstrate that an out-of-order response does **not** itself prove
a defect. For all three, independent trace identifies A/B/C request-start
and matching request IDs, actual upstream response vehicle fields, request
finish C before A and monotonic sequence/elapsed values. B links the exact
late A/early C pair to an actual failure observation in the active step.
Actual selected/displayed discrepancy is independently asserted; the causal
hypothesis of stale-response overwrite is supported by the synthetic A/B/C
source change and retest, not implied by timing alone.

Trace links locate the JS request candidate `selectVehicle` and Python route
declaration candidate `signals` with exact source snippet hashes. All service
links explicitly remain unverified source candidates, coverage_confirmed=false,
backend_execution=unknown. No backend stack/function execution, database
activity, line coverage or causal proof is manufactured. The fixture's DOM
selector helper is not falsely claimed as a resolved direct source binding.

### Rule coverage, evidence loss, privacy and tampering

- Four explicitly approved requirements per revision; three mapped cases, one
  unmapped independent export rule remains NOT_TESTED. An unapproved draft
  stays out of denominator. A/C pass all mapped requirements; B independently
  fails rapid-switch requirement. Coverage reflects approved requirement
  inventory, not percentage of all product behavior.
- Requesting C coverage against the A run returns PASS=0, UNKNOWN=4.
  Deleting a synthetic C normal-case screenshot produces PASS=2,
  UNKNOWN=1, NOT_TESTED=1; the missing evidence is not upgraded to PASS.
- Browser external .invalid fetch is prevented before outbound access by browser
  policy (no claim of a fabricated request event). A same-origin unauthorized
  POST probe explicitly exercises runtime proxy blocking, with observed
  request_blocked event and no corresponding upstream response. Synthetic
  private query, response token and console markers do not appear in public
  trace/run/links. Only explicitly approved query/response/DOM values are
  observed in the trace endpoint; report exports metadata only.
- Altering one byte of a synthetic persisted C trace causes the trace API to
  omit all events of the affected case, mark its trace missing, omit its
  trace-links and omit its trace events from report. No fabricated history.
- Reports preserve run verdict (including B FAIL), exact coverage summary,
  digest-verified trace event IDs and independently bounded source-candidate
  metadata. They omit opt-in query/response/value data and capability fields.

### SOL worker: separate real operator submission and protocol safety

**Real worker:** root operator used a genuine gpt-6.2-sol subagent on an
authorized synthetic failed order and submitted its result through the actual
agent bridge. The initial worker job was interrupted and is stored separately
as blocked/no submission; a fresh job bound to the identical preview payload
completed. Independent 06 verified the public job and original data using a
copy of the isolated evidence: status complete, actual observed order 2125
vs independent 5500, program difference -3375 cents, real restored source
and evidence IDs, exact snippet SHA/observation evidence SHA, original run
FAIL unchanged, exported report FAIL and separate complete/blocked agent
entries. The original evidence directory hash before/after the read-only
copy verification was identical. No claim/lease capability accessed, no
second model request. The platform honestly reports model_verified=false,
agent_execution_confirmed=false and no fabricated verified model-call
counts or inference durations; the operator, not the platform, witnessed
actual SOL execution.

**Second actual opt-in trace worker:** root performed a separate genuine
gpt-6.2-sol subagent call on another isolated real A PASS/B FAIL synthetic
order with a genuine runtime request/response trace and failure observation,
explicitly selected the verified trace summary, and submitted the worker's
structured result via the bridge. It completed; TR1 restored the exact
runtime_trace evidence ID, distinct from the functional observation/screenshot
evidence. Its diagnosis is appropriately conditional (candidate may omit
quantity), proposes independent quantity × price retest, and explicitly
states that observed request sequence does not prove causality. Independent
06 checked the public job in a fresh copy of the isolated data, verified the
actual trace file and functional evidence SHA256, correct program fact
-3375 cents, actual source snippet hash, trace_status=included, report
verified_trace_evidence_ids and trace_evidence_status=verified. Both saved
functional run and report remained FAIL. Model identity and execution
confirmation remain honestly false in the platform; root independently
witnessed actual SOL. Original evidence directory all-file hashes remained
unchanged. No additional model request or capability access by QA.

**Separate protocol negatives (not actual SOL):** on a distinct actual
synthetic browser failure (measured text 7, independent 28), test explicit
consent, digest mismatch, forged claim and lease, forged short ID, one-time
claim/submit, cancellation, authorization revocation, expiry, stale evidence
after claim, and validated fixture submission retaining honest declarations.
All passed. Program facts use actual observation; the fixture's attempted
invented model fact is discarded. The original run verdict is not changed.
A fixture submission is not actual model execution and is not labeled such.

**Optional runtime trace order:** an additional real A/B/C browser run with the
final public work-order interface verified the **same actual B failure**.
Default off sends no trace; explicit opt-in T5 sends only the independently
verified sequence/status/method summary with the isolated short trace alias
TR1, not raw URL, query, response, console or DOM values. A deliberately forged
TR999 fixture was rejected. A valid synthetic protocol submission restored TR1
to the exact independently hash-verified runtime trace evidence; report marked
that evidence verified. Altering the trace file after claim rejected the next
submission; the previously saved suggestion stayed historical, but its report
trace-evidence status became unverified and original run/report FAIL remained.
After restoring the synthetic trace bytes, no user or production data was
modified. This test used no actual model and does not assert SOL diagnosed the
race. The final opt-in race run again had A PASS/B FAIL/C PASS; measured A/C
request completion ms: A 3034.4/1795.621; B 2175.309/909.575; C
2249.198/982.681.

## Reproduction and artifacts

The fixture and QA source are public synthetic data only. Runtime acceptance
is explicitly opt-in; use the project environment's locked interpreter and
real sandbox Chromium. The service subprocess harness is exercised on Linux
with a pre-bound inherited loopback socket. Do not disable the sandbox.

```bash
SHIPREADY_RUNTIME_QA=1 SHIPREADY_REQUIRE_BROWSER=1 SHIPREADY_LIVE_ENABLED=0 \
SHIPREADY_CHROMIUM_EXECUTABLE=/path/to/sandboxed/chromium \
python -B -m pytest -q -s -p no:cacheprovider tests/test_runtime_upgrade_e2e.py tests/test_runtime_upgrade_agent.py
```

Optional QA evidence retention is explicitly enabled by
`SHIPREADY_KEEP_RUNTIME_QA=1`, resulting in a fresh isolated temporary directory.
No retained raw JSON/screenshots, data directories, paths tied to a particular
machine, model capabilities, tokens, or internal credentials are published.
The separate `qa/runtime/verify_actual_sol.py` utility accepts explicit
already-exported *public* job/outcome JSON and a separately authorized
isolated synthetic data directory, copies the data, then verifies the public
result without new requests for analysis. It never reads capability files.

This report distinguishes the two operator-witnessed actual SOL submissions
(including one verified, explicitly opted-in runtime trace citation) from
simulated protocol checks. Actual SOL diagnosis of the synthetic vehicle
race itself, general user-project coverage, backend function execution and
full application acceptance remain unverified by this independent round.
