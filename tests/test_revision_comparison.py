"""Comparison gates for separate immutable snapshots of the same project."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from shipready.api import _normalize
from shipready.comparison import compare_runs
from shipready.comparison_notes import comparison_markdown
from shipready.project_flow import _rule_digest


_PROJECT = "a" * 32
_OLDER = "b" * 64
_NEWER = "c" * 64


def _rule(case_id: str, **edits: str) -> dict:
    return {
        "id": case_id, "title": f"Title of {case_id}", "type": "fill_click_reload_text",
        "test_id": "result", "input_test_id": "username", "action_test_id": "submit",
        "value": "local fixture text", "expected": "Successfully saved",
        **edits,
    }


def _run(revision: str, rows: list[tuple[dict, str]], *, run_id: str = "run") -> dict:
    cases, manifest, requirements, fingerprints = [], {}, [], []
    for rule, verdict in rows:
        case_id = rule["id"]
        proof = [f"check-{case_id}.png", f"check-{case_id}.observation.json", "acceptance-plan.json"]
        cases.append({
            "id": case_id, "title": rule["title"], "status": verdict, "evidence": proof,
            "expected": "Display prose, including an embedded fingerprint only as legacy presentation.",
        })
        for name in proof:
            manifest[name] = {"filename": name, "bytes": 100, "sha256": "d" * 64}
        requirements.append({"case_id": case_id, "requirement_id": f"REQ-{case_id}"})
        fingerprints.append({"case_id": case_id, "sha256": _rule_digest(rule)})
    return {
        "id": run_id, "fixture": f"project:{_PROJECT}", "model_mode": "mock", "cases": cases,
        "status": "FAIL" if any(status == "FAIL" for _, status in rows) else "PASS",
        "metadata": {
            "project": {"id": _PROJECT, "revision": revision}, "fixture_revision": revision,
            "evidence_manifest": list(manifest.values()), "requirement_refs": requirements,
            "project_check_digests": fingerprints,
        },
    }


class RevisionComparisonTests(TestCase):
    def test_fixes_and_regressions_require_matching_definitions_on_both_revisions(self) -> None:
        previous = _run(_OLDER, [
            (_rule("fixed"), "FAIL"), (_rule("regressed"), "PASS"),
            (_rule("changed"), "FAIL"), (_rule("retired"), "FAIL"),
            (_rule("steady"), "PASS"),
        ], run_id="baseline")
        current = _run(_NEWER, [
            (_rule("steady", title="Renamed"), "PASS"), (_rule("added"), "PASS"),
            (_rule("regressed"), "FAIL"), (_rule("fixed"), "PASS"),
            (_rule("changed", expected="Other expectation"), "PASS"),
        ], run_id="current")
        # New display copy need not prevent comparison of identical rules.
        current["cases"][3]["expected"] = "Reworded display prose"
        result = compare_runs(previous, current)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual((result["baseline_id"], result["current_id"]), ("baseline", "current"))
        self.assertEqual(result["counts"], {
            "REGRESSION": 1, "FIXED": 1, "STILL_FAILING": 0, "UNCHANGED_PASS": 1, "INCOMPARABLE": 3,
        })
        rows = {row["id"]: (row["category"], row["reason_code"]) for row in result["cases"]}
        self.assertEqual(rows, {
            "fixed": ("FIXED", "SAME_CRITERION"), "regressed": ("REGRESSION", "SAME_CRITERION"),
            "steady": ("UNCHANGED_PASS", "SAME_CRITERION"), "changed": ("INCOMPARABLE", "RULE_DEFINITION_CHANGED"),
            "retired": ("INCOMPARABLE", "CASE_MISSING"), "added": ("INCOMPARABLE", "CASE_MISSING"),
        })
        self.assertEqual(result["metadata"]["baseline_project_revision"], _OLDER)
        self.assertEqual(result["metadata"]["current_project_revision"], _NEWER)
        self.assertTrue(result["metadata"]["cross_project_revisions"])
        markdown = comparison_markdown(result)
        self.assertIn(f"`{_OLDER}` → `{_NEWER}`", markdown)
        self.assertIn("| 已验证修复 (FIXED) | 1 |", markdown)
        self.assertNotIn("Other expectation", repr(result))
        self.assertNotIn("local fixture text", markdown)

    def test_every_executable_rule_field_changes_the_digest(self) -> None:
        initial = _rule("case")
        fields = ("type", "test_id", "input_test_id", "action_test_id", "value", "expected")
        self.assertEqual(_rule_digest(initial), _rule_digest(dict(reversed(list(initial.items())))))
        self.assertEqual(_rule_digest(initial), _rule_digest(_rule("new-id", title="different title")))
        for field in fields:
            with self.subTest(field=field):
                modified = _rule("case", **{field: f"new-{field}"})
                result = compare_runs(_run(_OLDER, [(initial, "FAIL")]), _run(_NEWER, [(modified, "PASS")]))
                self.assertEqual(result["cases"][0]["reason_code"], "RULE_DEFINITION_CHANGED")
                self.assertEqual(result["counts"]["FIXED"], 0)

    def test_legacy_run_can_rerun_same_revision_but_is_not_cross_revision_proof(self) -> None:
        legacy = _run(_OLDER, [(_rule("case"), "PASS")])
        legacy["metadata"].pop("project_check_digests")
        same_revision = _run(_OLDER, [(_rule("case"), "PASS")])
        next_revision = _run(_NEWER, [(_rule("case"), "FAIL")])
        self.assertEqual(compare_runs(legacy, same_revision)["counts"]["UNCHANGED_PASS"], 1)
        self.assertEqual(compare_runs(legacy, next_revision)["cases"][0]["reason_code"], "RULE_DEFINITION_UNKNOWN")

    def test_rejects_unconfirmed_scope_or_revision_and_duplicate_fingerprints(self) -> None:
        old = _run(_OLDER, [(_rule("case"), "FAIL")])
        current = _run(_NEWER, [(_rule("case"), "PASS")])
        for update, reason in (
            (lambda r: r.update(fixture="project:" + "f" * 32), "PROJECT_SCOPE_MISMATCH"),
            (lambda r: r["metadata"].update(fixture_revision=_OLDER), "PROJECT_REVISION_UNKNOWN"),
            (lambda r: r["metadata"].pop("project"), "PROJECT_REVISION_UNKNOWN"),
            (lambda r: r["metadata"]["project_check_digests"].append({"case_id": "case", "sha256": "bad"}),
             "RULE_DEFINITION_UNKNOWN"),
        ):
            with self.subTest(reason=reason):
                unconfirmed = deepcopy(current)
                update(unconfirmed)
                self.assertEqual(compare_runs(old, unconfirmed)["cases"][0]["reason_code"], reason)

    def test_cross_revision_requires_screenshot_observation_and_plan(self) -> None:
        old = _run(_OLDER, [(_rule("case"), "FAIL")])
        new = _run(_NEWER, [(_rule("case"), "PASS")])
        for artifact, reason in (
            ("check-case.png", "SCREENSHOT_UNCONFIRMED"),
            ("check-case.observation.json", "PROJECT_PROOF_UNCONFIRMED"),
            ("acceptance-plan.json", "PROJECT_PROOF_UNCONFIRMED"),
        ):
            with self.subTest(artifact=artifact):
                missing = deepcopy(new)
                missing["metadata"]["evidence_manifest"] = [
                    row for row in missing["metadata"]["evidence_manifest"] if row["filename"] != artifact
                ]
                self.assertEqual(compare_runs(old, missing)["cases"][0]["reason_code"], reason)
        result = compare_runs(old, new)
        self.assertIn("| 已验证修复 (FIXED) | 1 |", comparison_markdown(result))
        result["cases"][0]["current_evidence"].remove("check-case.observation.json")
        self.assertIn("| 已验证修复 (FIXED) | 0 |", comparison_markdown(result))

    def test_api_stores_only_unambiguous_registered_fingerprints(self) -> None:
        raw = {
            "status": "BLOCKED", "cases": [{"id": key} for key in ("ok", "repeat", "invalid")],
            "project_check_digests": [
                {"case_id": "ok", "sha256": "a" * 64, "expected": "no additional record fields"},
                {"case_id": "repeat", "sha256": "b" * 64},
                {"case_id": "repeat", "sha256": "not-a-digest"},
                {"case_id": "invalid", "sha256": "A" * 64},
                {"case_id": "not-a-case", "sha256": "e" * 64},
            ],
        }
        with TemporaryDirectory() as root:
            normal_metadata = _normalize(raw, Path(root), "mock")[2]
            project_metadata = _normalize(raw, Path(root), "mock", registered_project=True)[2]
        self.assertNotIn("project_check_digests", normal_metadata)
        self.assertEqual(project_metadata["project_check_digests"], [{"case_id": "ok", "sha256": "a" * 64}])
