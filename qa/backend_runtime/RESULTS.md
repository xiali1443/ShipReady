# Second backend-runtime round — independent synthetic acceptance

**Result:** independent actual loopback service, sandbox Chromium, and approved
API inventory checks passed. The backend trace is **service-reported**, not
independent proof of the application's backend call stack, database operations,
source-line execution, defect causality, or coverage. No user project, log,
credential, real vehicle, external service, Qwen or remote inference was used.

## Baseline and command

00 independently reran the previous frozen runtime-upgrade baseline:
176 tests / 128 subtests passed, 0 failures or skipped, 144.33s, actual Chrome
sandbox and matched persistent locked dependencies. This is attributed to 00,
not to this independent 06 run.

Independent QA ran the actual new fixture and cross-module test suite:
**4 passed in 31.94 seconds** using the pinned Python environment, real
Chromium sandbox, and isolated data dirs. The actual previous-version
compatibility script separately passed; a direct real HTTP SDK smoke passed.
Earlier 3-item independent suite was 3/3 PASS, 30.28s; 4-item run includes
the stronger final inventory/trace boundaries. No model calls in any round.

```bash
SHIPREADY_BACKEND_RUNTIME_QA=1 SHIPREADY_REQUIRE_BROWSER=1 \
SHIPREADY_LIVE_ENABLED=0 \
SHIPREADY_CHROMIUM_EXECUTABLE=/path/to/sandboxed/chromium \
python -B -m pytest -q -s -p no:cacheprovider tests/test_backend_runtime_upgrade.py
```

Optional private evidence is retained only via explicit
`SHIPREADY_BACKEND_QA_PRIVATE_ROOT`, which must be outside the tracked source
tree; each run creates a fresh private directory. The actual evidence bundles
are held outside the source and not published. Run the legacy compatibility
utility with explicit `--previous-source` pointing at the previous trusted
snapshot. It never mutates the previous source or original data.

## Actual manually instrumented synthetic service

The pre-existing A/B/C fixture is unchanged. New separate
`examples/runtime-race/instrumented_server.py` imports and expressly installs
the SDK. It wraps actual route/invented service calculations and a real
in-memory SQLite lookup in static handler/service/db span labels. Independent
direct HTTP verifies that absent legitimate request correlation yields no
trace header; explicit valid ID yields three nested service-reported spans;
actual controlled HTTP503 reports a span with error status.

The primary real browsers perform A→B→C selection, wait for **three actual
completed requests**, and observe the independent UI state. Other cases cover
a normal B request and the deliberately expected error HTTP503. Per revision:
9 reported spans from the 3 rapidly issued requests, three more from the
normal request, plus one error span = 13 total. Each exact request ID and
originating step, three-level parent hierarchy, status and parent-enclosed
service offset were verified independently. No span/relation claims that the
platform observed a real call stack or SQL coverage.

| Revision | Actual selection / shown / metric | Real browser verdict | A/C completion elapsed (ms) |
|---|---|---|---|
| A | CAR-C / CAR-C / 330 | PASS | 2289.182 / 1039.613 |
| B | CAR-C / CAR-A / 110 | FAIL | 2279.199 / 1009.926 |
| C | CAR-C / CAR-C / 330 | PASS | 2188.016 / 925.855 |

All revisions have real client-side temporal disorder. B independently violates
the UI business condition; A and C do not. No model inference, no source
assignment based on spans, no backend or database coverage inference. Exact
service-reported span relation records have source_ref_id=null,
coverage_confirmed=false and
backend_execution=service_reported_not_independently_verified. Static service
source binding remains unverified.

## Actual double opt-in, adversarial trace and cancellation

| Service registration / approved case backend trace | Actual service saw request header | Accepted spans in probe |
|---|---:|---:|
| off / off | false | 0 |
| off / on | false | 0 |
| on / off | false | 0 |
| on / on | true | 1 |

These are observed booleans from the actual independent endpoint, not simply
metadata or mocked request assertions. Old or uninstrumented service yields
missing, with no fake spans. SDK's separate legitimate partial trace is
recorded truncated and must not be presented as full observation.

Independent malicious service actual responses tested: absent header,
wrong correlation ID, extra secret-like field, encoded header > limit,
33-span limit, orphan parent, duplicate span ID, non-approved label,
invalid offset and status. All invalid envelopes produce zero accepted spans;
where independent expected HTTP response is valid the original API checks
remain PASS. Redirect blocked before following destination (missing trace,
functional BLOCKED). A genuine delayed request was observed to have begun
before cancelling; run CANCELLED, no fabricated backend spans. Sensitive
synthetic markers do not appear in public trace, source links, inventory
or report. No outside service was accessed.

## Approved API inventory / observed coverage

- Per actual A/B/C snapshot, approved inventory denominator 3: actual successful
  HTTP signal endpoint=1, actual expected HTTP503 endpoint=1 (HTTP_ERROR),
  unrequested endpoint=1 (NOT_TESTED). B's independent functional result is
  still FAIL; HTTP success is not a business PASS. A case explicitly expecting
  HTTP503 can pass its independent functional check while inventory marks HTTP error.
- The actual separate ShipReady service's OpenAPI was retrieved from its
  expressly registered loopback URL. A clearly bounded selected subset of
  three **actual** GET definitions was imported; draft denominator 0, after
  human approval denominator 3. Only v2 health was actually executed, resulting
  HTTP_SUCCESS=1 and NOT_TESTED=2. No automatic requests to listed endpoints,
  no assertion that the entire application surface was covered.
- Equivalent parameter templates differing only in name correctly return
  duplicate error 409. Two distinct overlapping templates both match an actual
  request and become UNKNOWN, while a separate exact parameter-segment match
  gives HTTP_SUCCESS. One unrequested route is NOT_TESTED. Cross-project
  wrong run is rejected; old-revision run selected against current revision
  makes all rows UNKNOWN. Damaging the only trace for the known parameter
  request yields conservative UNKNOWN for all four inventory rows.
- External .invalid attempt is prevented by browser CSP before an outbound
  event; the explicit unauthorized same-origin POST is actually route-blocked,
  with no upstream response. No HTTP success/error coverage credit (2 NOT_TESTED,
  blocked POST UNKNOWN). The test forces the actual client event-budget
  threshold to four events: a genuine API functional PASS still occurs, but
  incomplete trace results INCOMPLETE=1 and UNKNOWN=1, no success claimed.
  This is a bounded collector test, not a synthetic complete trace.

## Evidence, report and old run compatibility

Independent QA verified actual screenshot/API/trace file SHA256, exact
originating request and scope, and all proved observed source-link metadata.
Report export segregates client-only runtime trace and an independent backend
section (basis service_reported vs client_observed marker). Backend execution
independently_verified=false, coverage_confirmed=false; API coverage explicitly
does not infer a business verdict. Metadata-only reports exclude arbitrary
raw headers, query/body, private response values or text. Service-reported
relations never carry a guessed source_ref_id.

Alter one byte of the C rapid-case runtime trace. Its entire trace and nine
associated service spans are omitted from live API, relations and report,
with the case marked missing; other verified normal-case three spans and
one error span remain, and independent normal HTTP observation remains.
The run's genuine functional PASS and existing functional evidence are not
changed. There is no invented history.

Original-runtime compatibility: run actual prior-version HTTP with the
previous frozen source, copy its isolated history to the new implementation,
verify prior PASS and its entire original trace event sequence exactly
unchanged; no newly invented backend spans, no opt-in marker. Register and
approve a new bounded inventory referencing that exact historical revision:
one observed HTTP request and one NOT_TESTED. Original old data-directory
all-file SHA256 unchanged.

## Scope and limitations

Actual independent sandbox Chromium, synthetic Python/FastAPI service,
manually instrumented SDK, actual loopback HTTP and actual SQLite synthetic
lookup only. Not independent verification of execution of a source line,
all backend routes, actual database internals, process/thread stacks,
distributed tracing, uninstrumented user projects, or full product coverage.
Optional service spans are voluntarily reported metadata; missing, illegal,
cancelled or partial data remains unavailable/incomplete rather than inferred.
The test does not evaluate a real external service, real business data,
model diagnosis, credentials, or automatic instrumentation/invocation of
discovered API paths.
