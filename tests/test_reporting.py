"""Required download exporters; optional independent PDF text round-trip."""
import importlib.util
import io
import re
import unittest

from shipready.report_exports import fix_tasks_markdown, report_pdf


def specimen() -> dict:
    return {
        "id": "ship-test-2026",
        "fixture": "faulty",
        "status": "FAIL",
        "model_mode": "mock",
        "created_at": "2026-12-20T17:00:00Z",
        "cases": [
            {"id": "save_after_reload", "title": "Save & reload / 刷新保存", "status": "FAIL",
             "expected": "Saved order survives refresh.", "actual": "Saved order is absent after refresh.",
             "evidence": ["save_after_reload.png", "../private.png", "https://example.test/a"]},
            {"id": "order_total", "title": "Wrong value (no evidence)", "status": "FAIL",
             "expected": "55.00", "actual": "54.00", "evidence": []},
            {"id": "download", "title": "Good download", "status": "PASS",
             "expected": "Nonempty", "actual": "4 rows", "evidence": ["export.csv"]},
            {"id": "startup", "title": "Pending", "status": "BLOCKED", "evidence": []},
        ],
        "events": [{"ts": "17:01", "type": "run.result", "message": "Fixture execution finished."}],
    }


class MarkdownTest(unittest.TestCase):
    def test_includes_only_evidence_linked_failures(self) -> None:
        md = fix_tasks_markdown(specimen())
        self.assertEqual(1, len(re.findall(r"^## ", md, re.M)))
        self.assertIn("刷新保存", md)
        self.assertIn("(artifacts/save_after_reload.png)", md)
        self.assertIn("Saved order survives refresh.", md)
        self.assertIn("Saved order is absent after refresh.", md)
        self.assertNotIn("private.png", md)
        self.assertNotIn("https://example.test", md)
        self.assertNotIn("Good download", md)
        self.assertNotIn("Wrong value", md)
        self.assertNotIn("Pending", md)
        self.assertIn("does not establish root causes", md)

    def test_fenced_untrusted_observations_and_empty_snapshot(self) -> None:
        run = specimen()
        run["cases"][0]["actual"] = "body\n~~~\n# literal text"
        run["cases"][0]["title"] = "<svg> [literal link]"
        md = fix_tasks_markdown(run)
        self.assertIn("~~~~\nbody\n~~~\n# literal text\n~~~~", md)
        self.assertIn("&lt;svg&gt;", md)
        run["cases"] = []
        self.assertIn("does not imply acceptance", fix_tasks_markdown(run))


class PdfTest(unittest.TestCase):
    def test_real_multipage_document(self) -> None:
        run = specimen()
        run["cases"] *= 10
        pdf = report_pdf(run)
        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertGreaterEqual(len(re.findall(rb"/Type\s*/Page\b", pdf)), 2)
        self.assertTrue(pdf.rstrip().endswith(b"%%EOF"))

    @unittest.skipUnless(importlib.util.find_spec("pypdf"), "Optional PDF parser is not installed")
    def test_pdf_readable_text(self) -> None:
        from pypdf import PdfReader
        pdf = PdfReader(io.BytesIO(report_pdf(specimen())))
        text = " ".join(page.extract_text() for page in pdf.pages)
        for fragment in ("Acceptance report", "Saved order is absent after refresh.", "save_after_reload.png", "Fixture execution finished."):
            self.assertIn(fragment, text)
        self.assertNotIn("../private.png", text)
