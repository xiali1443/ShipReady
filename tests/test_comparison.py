from __future__ import annotations

import copy
import unittest

from shipready.comparison import CATEGORIES, compare_runs

_SHA = "0123456789abcdef" * 4


def run(
    label: str,
    statuses: dict[str, str],
    *,
    fixture: str = "good",
    mode: str = "mock",
    aggregate: str = "PASS",
) -> dict:
    return {
        "id": label,
        "fixture": fixture,
        "status": aggregate,
        "model_mode": mode,
        "cases": [
            {
                "id": case_id,
                "title": case_id.replace("_", " ").title(),
                "status": status,
                "expected": f"Criterion for {case_id}.",
                "actual": "Actual browser observation",
                "evidence": [f"{case_id}.png", f"{case_id}.observation.json"],
            }
            for case_id, status in statuses.items()
        ],
        "metadata": {
            "reported_model_mode": mode,
            "requirement_refs": [
                {
                    "case_id": case_id,
                    "requirement_id": f"REQ-{case_id}",
                    "source": f"knowledge_data/{fixture}.md",
                    "start_line": 2,
                    "end_line": 3,
                }
                for case_id in statuses
            ],
            "evidence_manifest": [
                {"filename": filename, "bytes": 430, "sha256": _SHA}
                for case_id in statuses
                for filename in (f"{case_id}.png", f"{case_id}.observation.json")
            ],
        },
    }


class ComparisonTests(unittest.TestCase):
    def test_forward_reverse_and_both_unchanged_outcomes(self):
        before = run("before", {"a": "PASS", "b": "FAIL", "c": "FAIL", "d": "PASS"}, aggregate="FAIL")
        after = run("after", {"a": "FAIL", "b": "PASS", "c": "FAIL", "d": "PASS"}, fixture="faulty", aggregate="FAIL")
        untouched = copy.deepcopy((before, after))
        forward = compare_runs(before, after)
        backward = compare_runs(after, before)
        self.assertEqual((forward["baseline_id"], forward["current_id"], forward["status"]), ("before", "after", "COMPARED"))
        self.assertEqual(forward["counts"], dict(zip(CATEGORIES, [1, 1, 1, 1, 0], strict=True)))
        self.assertEqual([row["category"] for row in forward["cases"]], list(CATEGORIES[:4]))
        self.assertEqual([row["category"] for row in backward["cases"]], ["FIXED", "REGRESSION", "STILL_FAILING", "UNCHANGED_PASS"])
        self.assertEqual(forward["cases"][0]["baseline_evidence"], ["a.png", "a.observation.json"])
        self.assertEqual((before, after), untouched)

    def test_rule_change_missing_case_and_partial_comparability(self):
        before = run("before", {"a": "PASS", "b": "PASS", "c": "FAIL", "old_only": "PASS"}, aggregate="FAIL")
        after = run("after", {"a": "FAIL", "b": "FAIL", "c": "PASS", "new_only": "PASS"}, aggregate="FAIL")
        after["metadata"]["requirement_refs"][0]["requirement_id"] = "different-rule"
        after["cases"][1]["expected"] = "New criterion"
        forward = compare_runs(before, after)
        self.assertEqual(forward["status"], "PARTIAL")
        self.assertEqual(forward["counts"]["REGRESSION"], 0)
        self.assertEqual(forward["counts"]["FIXED"], 1)
        self.assertEqual(forward["counts"]["INCOMPARABLE"], 4)
        self.assertEqual(
            [row["reason_code"] for row in forward["cases"]],
            ["REQUIREMENT_CHANGED", "CRITERION_CHANGED", "SAME_CRITERION", "CASE_MISSING", "CASE_MISSING"],
        )

    def test_preserving_internal_whitespace_in_requirement(self):
        before = run("before", {"a": "PASS"})
        after = run("after", {"a": "FAIL"}, aggregate="FAIL")
        before["cases"][0]["expected"] = "Exact output:\na  b"
        after["cases"][0]["expected"] = " Exact output:\r\na  b "
        self.assertEqual(compare_runs(before, after)["counts"]["REGRESSION"], 1)
        after["cases"][0]["expected"] = "Exact output:\na b"
        self.assertEqual(compare_runs(before, after)["counts"]["INCOMPARABLE"], 1)

    def test_evidence_must_be_a_tracked_screenshot(self):
        before = run("before", {"a": "PASS"})
        for defect in ("untracked", "absent", "metadata", "empty_png", "bad_digest", "duplicate_manifest"):
            after = run("after", {"a": "FAIL"}, aggregate="FAIL")
            with self.subTest(defect=defect):
                png = after["metadata"]["evidence_manifest"][0]
                if defect == "untracked":
                    after["cases"][0]["evidence"] = ["elsewhere.png"]
                elif defect == "absent":
                    after["metadata"]["evidence_manifest"].clear()
                elif defect == "metadata":
                    after["cases"][0]["evidence"] = ["a.observation.json"]
                elif defect == "empty_png":
                    png["bytes"] = 0
                elif defect == "bad_digest":
                    png["sha256"] = "invalid"
                elif defect == "duplicate_manifest":
                    after["metadata"]["evidence_manifest"].append(dict(png))
                result = compare_runs(before, after)
                self.assertEqual(result["status"], "INCOMPARABLE")
                self.assertEqual(result["counts"]["REGRESSION"], 0)
                self.assertEqual(result["cases"][0]["reason_code"], "SCREENSHOT_UNCONFIRMED")

    def test_missing_or_duplicate_requirement_and_duplicate_case(self):
        before = run("before", {"a": "PASS"})
        for defect in ("no_requirement", "duplicate_requirement", "duplicate_case"):
            after = run("after", {"a": "FAIL"}, aggregate="FAIL")
            if defect == "no_requirement":
                after["metadata"]["requirement_refs"] = []
            elif defect == "duplicate_requirement":
                after["metadata"]["requirement_refs"] *= 2
            else:
                after["cases"] *= 2
            with self.subTest(defect=defect):
                result = compare_runs(before, after)
                self.assertEqual(result["counts"]["INCOMPARABLE"], 1)
                self.assertEqual(result["counts"]["REGRESSION"], 0)
                self.assertEqual(
                    result["cases"][0]["reason_code"],
                    "CASE_DUPLICATE" if defect == "duplicate_case" else "REQUIREMENT_AMBIGUOUS",
                )

    def test_run_or_case_not_definitive_cannot_create_regression_or_fix(self):
        before = run("before", {"a": "FAIL"}, aggregate="FAIL")
        for state in ("QUEUED", "RUNNING", "BLOCKED", "CANCELLED", "UNVERIFIED", None):
            with self.subTest(run=state):
                after = run("after", {"a": "PASS"}, aggregate=state)
                self.assertEqual(compare_runs(before, after)["cases"][0]["reason_code"], "RUN_NOT_COMPARABLE")
                self.assertEqual(compare_runs(before, after)["counts"]["FIXED"], 0)
        for state in ("BLOCKED", "CANCELLED", "PARTIAL", "UNVERIFIED", None, []):
            with self.subTest(case=state):
                after = run("after", {"a": state}, aggregate="PARTIAL")
                self.assertEqual(compare_runs(before, after)["cases"][0]["reason_code"], "VERDICT_UNCONFIRMED")
                self.assertEqual(compare_runs(before, after)["counts"]["FIXED"], 0)

    def test_model_mode_is_recorded_but_model_advice_never_compared(self):
        before = run("before", {"a": "FAIL"}, aggregate="FAIL")
        after = run("after", {"a": "PASS"}, mode="live")
        after["metadata"]["model_triage"] = {"status": "COMPLETE", "issues": [{"case_id": "a", "priority": "HIGH"}]}
        mixed = compare_runs(before, after)
        self.assertEqual(mixed["counts"]["FIXED"], 1)
        self.assertEqual(mixed["metadata"], {
            "baseline_model_mode": "mock", "current_model_mode": "live",
            "mixed_model_modes": True, "functional_only": True,
        })
        after["metadata"]["reported_model_mode"] = "mock"
        self.assertEqual(compare_runs(before, after)["counts"]["FIXED"], 0)
        self.assertEqual(compare_runs(before, after)["cases"][0]["reason_code"], "RUN_NOT_COMPARABLE")
        after["model_mode"] = "unknown"
        self.assertEqual(compare_runs(before, after)["status"], "INCOMPARABLE")

    def test_empty_run_is_incomparable_never_compared(self):
        result = compare_runs(run("before", {}), run("after", {}))
        self.assertEqual(result["status"], "INCOMPARABLE")
        self.assertEqual(result["cases"], [])
        self.assertEqual(result["counts"], dict.fromkeys(CATEGORIES, 0))


if __name__ == "__main__":
    unittest.main()
