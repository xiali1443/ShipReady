"""Pure formatter and real comparator integration."""
from __future__ import annotations

import unittest

from shipready.comparison import compare_runs
from shipready.comparison_notes import comparison_markdown


def row(
    ident: str, category: str, old: str, new: str,
    old_artifact: str = "before.png", new_artifact: str = "after.png",
    **extra,
) -> dict:
    return {
        "id": ident, "title": ident, "category": category, "reason": "Runner comparison.",
        "reason_code": "SAME_CRITERION",
        "baseline_status": old, "current_status": new,
        "baseline_requirement_id": "REQ-101", "current_requirement_id": "REQ-101",
        "baseline_evidence": [old_artifact], "current_evidence": [new_artifact], **extra,
    }


def snapshot(*cases: dict) -> dict:
    return {
        "baseline_id": "older-run", "current_id": "newer-run", "status": "COMPARED",
        "counts": {}, "cases": list(cases),
    }


class NotesTest(unittest.TestCase):
    def test_evidence_linked_regression_and_fixed(self) -> None:
        md = comparison_markdown(snapshot(
            row("search_filter", "regression", "PASS", "FAIL"),
            row("save_after_reload", "FIXED", "FAIL", "PASS"),
        ))
        self.assertIn("回归 (REGRESSION) | 1", md)
        self.assertIn("已验证修复 (FIXED) | 1", md)
        self.assertIn(r"search\_filter | 回归 | PASS | FAIL", md)
        self.assertIn("/api/runs/older-run/artifacts/before.png", md)
        self.assertIn("/api/runs/newer-run/artifacts/after.png", md)

    def test_evidence_and_rules_gate_claims(self) -> None:
        changed = row("changed-rule", "fixed", "FAIL", "PASS")
        changed["current_requirement_id"] = "REQ-999"
        md = comparison_markdown(snapshot(
            row("missing-proof", "fixed", "FAIL", "PASS", new_artifact="../bad"),
            changed,
            row("blocked", "fixed", "FAIL", "BLOCKED"),
            row("removed", "INCOMPARABLE", "FAIL", None),
        ))
        self.assertIn("已验证修复 (FIXED) | 0", md)
        self.assertIn("不可比 / 未判定 (INCOMPARABLE) | 4", md)
        self.assertIn("REQ-101 → REQ-999", md)
        self.assertNotIn("../bad", md)

    def test_empty_report_and_injection_boundaries(self) -> None:
        self.assertIn("没有逐项结果", comparison_markdown(snapshot()))
        case = row("bad", "fixed", "FAIL", "PASS", new_artifact="https://example.test/a")
        case["title"] = "<script>x</script> | [text](https://example.test/a)"
        result = snapshot(case)
        result["baseline_id"] = "../another"
        md = comparison_markdown(result)
        self.assertNotIn("<script>", md)
        self.assertNotIn("/api/runs/../another", md)
        self.assertNotIn("](https://", md)
        self.assertIn("已验证修复 (FIXED) | 0", md)

    def test_real_comparator_passthrough_and_changed_criterion(self) -> None:
        def run(ident, status, expected, mode):
            case = {"id": "test-case", "title": "Known case", "status": status,
                    "evidence": ["snapshot.png"], "expected": expected}
            return {"id": ident, "status": status, "model_mode": mode, "cases": [case],
                    "metadata": {"evidence_manifest": [
                        {"filename": "snapshot.png", "bytes": 500, "sha256": "a" * 64}
                    ], "requirement_refs": [{"case_id": "test-case", "requirement_id": "REQ-101"}]}}

        before = run("old", "FAIL", "Present after reload.", "mock")
        after = run("new", "PASS", "Present after reload.", "live")
        md = comparison_markdown(compare_runs(before, after))
        self.assertIn("已验证修复 (FIXED) | 1", md)
        self.assertIn("mock → live", md)
        after["cases"][0]["expected"] = "Absence after reload."
        md = comparison_markdown(compare_runs(before, after))
        self.assertIn("已验证修复 (FIXED) | 0", md)
        self.assertIn("不可比 / 未判定 (INCOMPARABLE) | 1", md)
        self.assertIn("预期验收标准发生变化", md)
