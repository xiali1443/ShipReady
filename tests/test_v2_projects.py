"""Isolated v2 project import, snapshot integrity and local-target tests."""
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

from fastapi import HTTPException
from shipready import v2_projects as p


def folder(files):
    return [{"path": k, "content": v} for k, v in files.items()]


def zipped(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for k, v in files.items():
            archive.writestr(k, v)
    return base64.b64encode(out.getvalue()).decode()


class V2ProjectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {"SHIPREADY_DATA_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.files = {
            "index.html": '<script src="assets/脚本.js"></script><link rel="stylesheet" href="assets/style.css">',
            "assets/脚本.js": "const x = 42;",
            "assets/style.css": "body {color:black}",
            ".env": "private test marker",
        }

    def create(self, **fields):
        return p.create_revision({"name":"Example","mode":"static","files":folder(self.files),**fields})

    def test_folder_zip_manifest_and_assets(self):
        a = self.create()
        b = p.create_revision({"name":"ZIP","mode":"static","zip_base64":zipped(self.files)})
        self.assertEqual(a["content_digest"], b["content_digest"])
        self.assertEqual(a["files"], b["files"])
        self.assertTrue(a["can_run"])
        self.assertEqual(a["source_binding"], "verified")
        self.assertEqual(a["ignored"][0]["path"], ".env")
        root = p.snapshot_root(a["project_id"], a["revision"])
        self.assertFalse((root/".env").exists())
        data, mime = p.read_static_asset(a["project_id"], a["revision"], "/assets/%E8%84%9A%E6%9C%AC.js")
        self.assertEqual(data, b"const x = 42;")
        self.assertIn("javascript", mime)
        self.assertNotIn("private test marker", str(p.list_projects()))
        self.assertFalse((Path(self.tmp.name)/"projects").exists())

    def test_revision_lineage_stale_restore_and_diff(self):
        a = self.create()
        key = a["project_id"]
        changed = {"index.html":"<h1>changed</h1>", "new.txt":"new"}
        b = p.create_revision({"mode":"static","parent_revision":a["revision"],"files":folder(changed)}, key)
        c = p.create_revision({"mode":"static","parent_revision":b["revision"],"files":folder(self.files)}, key)
        self.assertEqual(a["content_digest"], c["content_digest"])
        self.assertNotEqual(a["revision"], c["revision"])
        self.assertEqual(p.get_revision(key)["revision"], c["revision"])
        diff = p.diff_revisions(key, a["revision"], b["revision"])
        self.assertEqual(diff["added"], ["new.txt"])
        self.assertEqual(diff["changed"], ["index.html"])
        self.assertEqual(set(diff["deleted"]), {"assets/脚本.js","assets/style.css"})
        self.assertEqual(p.list_revisions(key), [c,b,a])
        with self.assertRaises(HTTPException) as ctx:
            p.create_revision({"mode":"static","parent_revision":a["revision"],"files":folder(changed)}, key)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(p.read_snapshot_file(key,a["revision"],"assets/脚本.js"),b"const x = 42;")

    def test_stale_concurrent_append(self):
        a = self.create()
        def append(value):
            try:
                return p.create_revision({"mode":"static","parent_revision":a["revision"],
                    "files":folder({"index.html":value})},a["project_id"])
            except HTTPException as exc:
                return exc.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            result=list(pool.map(append,["<p>A</p>","<p>B</p>"]))
        self.assertEqual(sum(isinstance(item, dict) for item in result),1)
        self.assertIn(409,result)
        self.assertEqual(len(p.list_revisions(a["project_id"])),2)

    def test_paths_links_and_limits(self):
        for names in (["../evil"],["C:/secret"],["a\\b"],["A/x","a/y"],
                      ["a","a/child"],["A","a"],["NUL.txt"],["x."]):
            with self.subTest(names=names), self.assertRaises(HTTPException):
                self.create(files=[{"path":name,"content":"x"} for name in names])
        for names in ({"../escape":"x"}, {"A":"x","a":"y"}):
            with self.assertRaises(HTTPException):
                p.create_revision({"name":"Bad","mode":"source","zip_base64":zipped(names)})
        out=io.BytesIO()
        with zipfile.ZipFile(out,"w") as archive:
            link=zipfile.ZipInfo("link")
            link.create_system=3
            link.external_attr=(stat.S_IFLNK|0o777)<<16
            archive.writestr(link,"../escape")
        with self.assertRaises(HTTPException):
            p.create_revision({"name":"Bad","mode":"source","zip_base64":base64.b64encode(out.getvalue()).decode()})
        with patch.object(p,"MAX_FILE_BYTES",10), self.assertRaises(HTTPException) as ctx:
            self.create(files=folder({"index.html":"x"*11}))
        self.assertEqual(ctx.exception.status_code,413)
        self.assertEqual(list((Path(self.tmp.name)/"v2_projects/staging").iterdir()),[])
        self.assertEqual(p.list_projects(),[])

    def test_framework_and_target_security(self):
        data={"package.json":'{"dependencies":{"vue":"3"}}',
              "dist/index.html":'<script src="/assets/app.js"></script>',
              "dist/assets/app.js":"console.log(1)"}
        a=self.create(files=folder(data))
        self.assertIn("vue",a["stack"])
        self.assertEqual(a["asset_root"],"dist")
        self.assertEqual(p.read_static_asset(a["project_id"],a["revision"],"/assets/app.js")[0],b"console.log(1)")
        b=self.create(mode="source",files=folder({"main.py":"from fastapi import FastAPI"}))
        self.assertFalse(b["can_run"])
        self.assertIn("fastapi",b["stack"])
        target={"base_url":"http://127.0.0.1:8765","path_prefix":"/api","allowed_methods":["GET"],"authorized":True}
        c=p.create_revision({"name":"Service","mode":"combined","files":folder({"main.py":"from fastapi import FastAPI"}),"service":target})
        self.assertEqual(c["source_binding"],"unverified")
        self.assertEqual(p.validate_service_url(c,"http://127.0.0.1:8765/api/order","GET"),"http://127.0.0.1:8765/api/order")
        for url, method in [("http://evil.invalid:8765/api","GET"),("http://127.0.0.1:8765/apix","GET"),
                            ("http://127.0.0.1:8765/api/%2e%2e","GET"),("http://127.0.0.1:8765/api","POST")]:
            with self.assertRaises(HTTPException):
                p.validate_service_url(c,url,method)
        for invalid in ({"authorized":False},{"base_url":"http://localhost"},{"base_url":"http://user:pass@127.0.0.1:8765"}):
            with self.assertRaises(HTTPException):
                p.create_revision({"name":"Bad","mode":"service","service":{**target,**invalid}})

    def test_integrity_fails_closed(self):
        a=self.create()
        root=p.snapshot_root(a["project_id"],a["revision"])
        (root/"assets"/"脚本.js").write_bytes(b"const x = 43;")
        with self.assertRaises(HTTPException) as ctx:
            p.read_snapshot_file(a["project_id"],a["revision"],"assets/脚本.js")
        self.assertEqual(ctx.exception.status_code,409)
        with self.assertRaises(HTTPException):
            p.snapshot_root(a["project_id"],a["revision"])


if __name__ == "__main__":
    unittest.main()
