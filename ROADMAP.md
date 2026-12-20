# ShipReady roadmap

| Version | Scope | Release gate |
| --- | --- | --- |
| v0.1 | Bundled functional fixtures; real browser evidence; run history, reports, read-only requirement retrieval, optional model triage | Independently replay positive and negative fixtures; missing evidence is not a pass |
| v0.2 | Version comparison, report replay and evidence integrity checks; more varied functional benchmark cases | Known regressions and incomparable runs are distinguished |
| v0.3 | Curated manually registered local test manifests, richer visual checks, optional approved test data and document ingestion | Default-deny tools, explicit same-origin test scope, separate provenance and negative coverage |
| v1.0 candidate | Windows and container verification, reliable migrations, complete operator documentation, measured live-provider comparisons | No simulated/pass-through results presented as real, independent end-to-end sign-off |

No scans, exploit verification, arbitrary browser targets, arbitrary shell commands, or automatic publication of run data are planned.
