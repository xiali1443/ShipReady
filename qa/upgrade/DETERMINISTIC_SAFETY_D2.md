# D2 deterministic advisory safety acceptance

Base: stable A commit `85563058da719d390b7a735babd1b347cb74f0a4`.

## Released scope

- Numeric witnesses are deduplicated and grouped by exact assertion/observation. Only multiple distinct expressions in a single group mark ambiguity.
- T3 measured facts are generated from verified failed observations and their evidence allowlist, not model assertions. Numeric differences are actual minus expected, computed exactly from integers or decimal spellings of finite JSON numbers. Currency remains in cents; row counts are counts. Boolean, text, complex and non-finite values have no invented numeric difference.
- When source/runtime binding is unverified, T3 records program facts and limitations only (zero model calls); T4 is blocked (zero calls, no code advice). Function verdicts are not changed.
- T5 conservatively preserves the original engine expand-regression decision, unknown relationships and omissions from relation/context clipping. This is a program decision, not an AI inference.
- Existing model wire/schema/prompts and strict validation for verified-source hypotheses and patch advice are unchanged. D2 cache identity prevents reusing earlier untrusted advice for new requests; historical data remains intact.

## Independent acceptance

All data was synthetic and isolated from operational projects. Real Chromium ran with its sandbox enabled. The existing local Qwen model was retained.

- New deterministic safety checks: **8/8 PASS** (including actual static/combined browser failure, evidence allowlist, grouped ambiguity, T5 clipping, signed/zero/non-money difference, finite decimal extremes and non-numeric negatives).
- Existing local-analysis regression: **9/9 PASS**; existing G09 acceptance: **2/2 PASS**. Total **19/19**, no skips or errors, using mock/loopback synthetic model responses only.
- Independent A/D real-model comparison: two distinct synthetic samples, eight calls. Model request wire, validated hypotheses and patch suggestions matched the stable A baseline. The final D2 recheck of the non-money sample retained the same wire, diagnosis and advice, while the server fact now reports expected 68, actual 48, difference −20.
- Four independent A/D suggested changes were applied only to separate synthetic revisions and rerun with real Chromium: **4/4 corrective revisions passed**; the original failed revisions and their evidence remained unchanged. Five actual regression cases passed for each compared variant.
- Independent safety negatives: **6/6 PASS**, including unverified binding with zero model calls, missing evidence rejected with HTTP 422, T5 unknowns retaining expand-regression despite a negative model answer, exact numeric differences, non-numeric rejection and per-assertion ambiguity.

The experimental C2 joint-diagnosis/patch candidate is **not released or merged**. Its held-out semantic quality regressed despite promising latency; D2 intentionally retains the stable inference contract. No model, customer data, local paths, raw responses or screenshots are included in this source distribution.

## Reproduction

Use an isolated `SHIPREADY_DATA_DIR`, enable the explicitly gated browser suites and select a trusted local Chromium executable. No real model is required for these automated checks.

```text
python -B -m unittest discover -s tests -p test_deterministic_advisory_safety.py -v
python -B -m unittest discover -s tests -p test_v2_local_analysis.py -v
python -B -m unittest discover -s tests -p test_upgrade_e2e.py -k G09 -v
```
Set `SHIPREADY_D_REAL_BROWSER=1`, `SHIPREADY_REQUIRE_BROWSER=1`, `SHIPREADY_AI04_INTEGRATION=1`, `SHIPREADY_UPGRADE_QA=1` and `SHIPREADY_LIVE_ENABLED=0`.
