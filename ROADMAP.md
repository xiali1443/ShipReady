# ShipReady roadmap

| Version | Scope | Release gate |
| --- | --- | --- |
| v0.1 | Bundled functional fixtures; real browser evidence; run history, reports, read-only requirement retrieval, optional model triage | Independently replay positive and negative fixtures; missing evidence is not a pass |
| v0.2 | Version comparison, report replay and evidence integrity checks; more varied functional benchmark cases | Known regressions and incomparable runs are distinguished |
| v0.3 | Offline, user-owned single-HTML import with declarative functional manifest | Real browser positive and negative results, no external sites or model calls, scoped evidence and preserved older history |
| v0.4 | Immutable version history and exact reruns for the same imported project | Independent browser QA checks known changes, incomparable cases, restart and existing history |
| v0.5 candidate | Startup and upgrade reliability, clearer operator diagnostics and measured provider compatibility | Exercise the user entry point on each claimed platform; preserve old data and distinguish browser results from provider failures |
| v1.0 candidate | Windows and container qualification, backed-up upgrades, and a complete operator guide | Independent end-to-end sign-off; real-provider results reported separately from Mock, with unsupported or unverified environments explicitly listed |

GitHub releases publish versions and source, not a public Web service. A public deployment is a separate decision; it needs documented authentication, user/workspace isolation, TLS, server-side secret handling, run and model quotas, and verified operating limits before public access. The local workbench does not provide that protection today.

No scans, exploit verification, arbitrary browser targets, arbitrary shell commands, or automatic publication of run data are planned.
