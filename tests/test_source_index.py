"""Independent source/impact unit tests using disposable synthetic snapshots."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from shipready.source_index import build_source_index, digest, safe_source_path
from shipready.impact import actual_changes, rank_candidates, build_impact


class SourceIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def index(self, name, files, binding="verified"):
        folder = self.root / name
        folder.mkdir()
        manifest = []
        for path, text in files.items():
            child = folder / path
            child.parent.mkdir(parents=True, exist_ok=True)
            raw = text.encode("utf-8")
            child.write_bytes(raw)
            manifest.append({"path":path, "size":len(raw), "sha256":sha256(raw).hexdigest()})
        meta = {"project_id":"synthetic", "revision":name, "source_binding":binding, "files":manifest}
        return build_source_index(folder, meta), folder, meta

    def test_python_ast_unicode_and_snapshot_digest(self):
        idx, folder, meta = self.index("one", {"中文/计算.py":"def total(items):\n    return sum(items)\n\n@app.get('/example')\ndef page():\n    return total([])\n"})
        total = next(s for s in idx.symbols.values() if s.symbol == "total")
        page = next(s for s in idx.symbols.values() if s.symbol == "page")
        self.assertEqual(total.start_line, 1)
        self.assertEqual(total.end_line, 2)
        self.assertEqual(total.snippet_hash, digest(idx.snippet(total)))
        self.assertIn("route:GET:/example", page.targets)
        self.assertTrue(any(e["from_ref_id"] == page.ref_id and e["to_ref_id"] == total.ref_id for e in idx.edges))
        (folder/"中文/计算.py").write_text("tampered", encoding="utf-8")
        reread = build_source_index(folder, meta)
        self.assertFalse(reread.symbols)
        self.assertTrue(any("摘要不匹配" in w for w in reread.limitations))
        with self.assertRaises(ValueError):
            safe_source_path(folder, "../other.py")

    def test_python_cycle_and_rename_unknown(self):
        before, _, _ = self.index("a", {"one.py":"def alpha():\n    return beta()\n\ndef beta():\n    return alpha()\n"})
        after, _, _ = self.index("b", {"two.py":"def alpha():\n    return beta()\n\ndef beta():\n    return alpha()+1\n"})
        changed, unknown = actual_changes(after,before,{"added":["two.py"],"deleted":["one.py"],"changed":[]})
        self.assertTrue(changed)
        self.assertTrue(any("删除" in s for s in unknown))
        impact = build_impact(after, {"run_id":"r"}, [], changed, unknown, kind="actual_revision_diff", candidates=[])
        self.assertLess(len(impact["edges"]), 10)
        self.assertTrue(impact["expand_regression"])

    def test_js_module_alias_disambiguation_and_impact(self):
        files = {"数值.js":"export function metric(xs) {\n return xs.reduce((a,b)=>a+b,0);\n}\n",
                 "other.js":"export function metric(xs) { return 99; }\n",
                 "views.js":"import {metric as calc} from './数值.js';\nexport function direct(){document.getElementById('view-a').textContent=calc([2]);}\nfunction helper(){return calc([3]);}\nexport function indirect(){document.getElementById('view-b').textContent=helper();}\n",
                 "separate.js":"import {metric} from './other.js';\nexport function independent(){document.getElementById('export').textContent=metric([1]);}\n",
                 "index.html":"<div id='view-a' data-testid='widget-a'></div><div id='view-b'></div><div id='export'></div>"}
        old, _, _ = self.index("old",files)
        new_files = {**files, "数值.js":files["数值.js"].replace("a+b","a-b")}
        new, _, _ = self.index("new",new_files)
        if not any(s.language == "javascript" for s in new.symbols.values()):
            self.skipTest("Trusted installed TypeScript parser unavailable")
        changes, unknown = actual_changes(new,old,{"added":[],"deleted":[],"changed":["数值.js"]})
        self.assertEqual([(s.path,s.symbol) for s in changes],[("数值.js","metric")])
        cases = [{"case_id":"a","review_state":"approved","case_version":1,"assertions":[{"target":{"test_id":"widget-a"}}]},
                 {"case_id":"b","review_state":"approved","case_version":1,"assertions":[{"target":{"test_id":"view-b"}}]},
                 {"case_id":"c","review_state":"approved","case_version":1,"assertions":[{"target":{"test_id":"export"}}]}]
        run = {"run_id":"r","observations":[{"case_id":"a","target":{"test_id":"widget-a"},"status":"FAIL","evidence_ids":["proof"]}]}
        candidates = rank_candidates(new, run, cases, changes, {"proof"})
        self.assertEqual(candidates[0]["path"],"数值.js")
        self.assertEqual(candidates[0]["symbol"],"metric")
        self.assertFalse(rank_candidates(new,run,cases,changes,set()))
        impact = build_impact(new,run,cases,changes,unknown,kind="actual_revision_diff",candidates=candidates)
        by_target={f["target_id"]:f for f in impact["affected_features"]}
        self.assertEqual(by_target["widget-a"]["relationship"],"direct")
        self.assertEqual(by_target["view-b"]["relationship"],"indirect")
        self.assertNotIn("export",by_target)
        self.assertEqual(len(by_target["view-b"]["path_ids"]),2)

    def test_unverified_binding_does_not_promote_runtime_trace(self):
        idx, _, _ = self.index("service", {"calc.py":"def calc():\n    return 1\n"}, "unverified")
        run = {"run_id":"r","observations":[{"case_id":"x","status":"FAIL","evidence_ids":["e"],"trace_refs":[{"kind":"runtime_stack","path":"calc.py","line":2}]}]}
        self.assertFalse(rank_candidates(idx,run,[],[],{"e"}))
        impact = build_impact(idx,run,[],[],[],kind="predicted_candidate",candidates=[])
        self.assertTrue(impact["expand_regression"])
        self.assertTrue(any("尚未核实" in u for u in impact["unknowns"]))


if __name__ == "__main__":
    unittest.main()
