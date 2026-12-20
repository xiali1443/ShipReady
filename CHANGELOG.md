# Changelog

## 1.0.0
- Make measured failures easier to review in the workbench, with their expected and observed results, original browser evidence, and screenshot inspection.
- Keep troubleshooting rooted in local case results and evidence. Optional live-model priority and category labels remain advisory and separate.
- Document the first run, report formats, same-project regression comparisons, and supported local startup paths.

## 0.5.0
- Guard each local data directory with a process lock so a second instance cannot start recovery on the same history.
- Make the native launch and local Compose workflows easier to check and diagnose while preserving sandboxed Chromium.
- Document stable data directories and stopped-service backup, upgrade, and restore procedures. Mock remains the default; no public hosting is enabled.

## 0.4.0
- Keep immutable revisions under one registered project; explicitly re-run the latest or a chosen revision.
- Compare functional evidence across revisions of the same project. Changing or removing a check is not a confirmed fix; cross-revision results without definition provenance are incomparable.
- Preserve existing snapshots and run reports and add a local hands-on regression example.

## 0.3.0
- Import a user-owned standalone HTML page with a bounded JSON acceptance manifest.
- Run browser-only checks with a separate origin, renderer sandbox and no outbound model calls.
- Persist project-scoped runs while migrating existing SQLite history in place.

## 0.2.0
- Compare completed runs with reproducible fixture revisions and evidence integrity checks.
- Separate regressions, confirmed fixes, unresolved failures, and incomparable results.
- Add a workbench comparison view and a portable Markdown comparison report.
- Lock Python dependencies for repeatable local installation.

## 0.1.0
- First functional QA workflow built around bundled synthetic fixtures.
- Local workbench for run status, case evidence and exportable reports.
- Model-assisted triage is optional, explicit, and cannot decide browser verdicts.
