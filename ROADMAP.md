# ShipReady roadmap

| Version | Scope | Release gate |
| --- | --- | --- |
| v0.1 | Bundled functional fixtures; real browser evidence; run history, reports, read-only requirement retrieval, optional model triage | Independently replay positive and negative fixtures; missing evidence is not a pass |
| v0.2 | Version comparison, report replay and evidence integrity checks; more varied functional benchmark cases | Known regressions and incomparable runs are distinguished |
| v0.3 | Offline, user-owned single-HTML import with declarative functional manifest | Real browser positive and negative results, no external sites or model calls, scoped evidence and preserved older history |
| v0.4 candidate | More functional manifest types, reruns, and an explicit version lineage for the same imported project | Incomparable checks and schema differences never count as fixes |
| v1.0 candidate | Windows and container verification, reliable migrations, complete operator documentation, measured live-provider comparisons | No simulated/pass-through results presented as real, independent end-to-end sign-off |

No scans, exploit verification, arbitrary browser targets, arbitrary shell commands, or automatic publication of run data are planned.
