"""工作目录（上传、建目录、下载、删除）与 Web 路由测试（本地回环，不联网）。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from omni import config as cfg
from omni import web, workspace


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omni_ws_"))
        self._old = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.WORKSPACE_DIR)
        cfg.DATA_DIR = self.tmp / "data"
        cfg.DB_PATH = cfg.DATA_DIR / "t.db"
        cfg.BLOB_DIR = cfg.DATA_DIR / "blobs"
        cfg.WORKSPACE_DIR = cfg.DATA_DIR / "workspace"

    def tearDown(self):
        cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.WORKSPACE_DIR = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestWorkspace(Base):
    def test_mkdir_upload_list_download_delete(self):
        workspace.mkdir("项目A")
        workspace.mkdir("项目A/资料")
        res = workspace.upload("项目A/资料", "需求.txt", "第一版内容".encode("utf-8"))
        self.assertEqual(res["path"], "项目A/资料/需求.txt")
        self.assertEqual(res["size"], len("第一版内容".encode("utf-8")))

        root = workspace.list_dir("")
        self.assertEqual([e["name"] for e in root["entries"]], ["项目A"])
        self.assertEqual(root["entries"][0]["type"], "dir")
        self.assertEqual(root["path"], "")
        self.assertEqual(root["parent"], "")

        sub = workspace.list_dir("项目A/资料")
        self.assertEqual(sub["parent"], "项目A")
        self.assertEqual(sub["entries"][0]["name"], "需求.txt")
        self.assertEqual(sub["entries"][0]["type"], "file")
        self.assertEqual(sub["entries"][0]["size"], res["size"])

        fpath, name, mime, size = workspace.file_for_download("项目A/资料/需求.txt")
        self.assertEqual(name, "需求.txt")
        self.assertEqual(mime, "text/plain")
        self.assertEqual(size, res["size"])
        self.assertEqual(fpath.read_bytes().decode("utf-8"), "第一版内容")

        d = workspace.delete("项目A/资料/需求.txt")
        self.assertTrue(d["trashed"].startswith(".trash/"))
        self.assertEqual(workspace.list_dir("项目A/资料")["entries"], [])
        trash = [p.name for p in (workspace.root() / ".trash").iterdir()]
        self.assertEqual(len(trash), 1)
        self.assertNotIn(".trash", [e["name"] for e in workspace.list_dir("")["entries"]])

    def test_upload_duplicate_auto_renames(self):
        a = workspace.upload("", "报告.pdf", b"one")
        b = workspace.upload("", "报告.pdf", b"two")
        c = workspace.upload("", "报告.pdf", b"three")
        self.assertEqual(a["path"], "报告.pdf")
        self.assertEqual(b["path"], "报告 (1).pdf")
        self.assertEqual(c["path"], "报告 (2).pdf")
        self.assertEqual(workspace.file_for_download("报告.pdf")[0].read_bytes(), b"one")
        self.assertEqual(workspace.file_for_download("报告 (1).pdf")[0].read_bytes(), b"two")

    def test_path_traversal_and_illegal_names_rejected(self):
        bad = ["../x", "..\\x", "/etc/passwd", "C:/Windows/x", "a/../../b", ".trash/x", "a/./../b"]
        for rel in bad:
            with self.assertRaises(workspace.WorkspaceError, msg=rel):
                workspace.list_dir(rel)
            with self.assertRaises(workspace.WorkspaceError, msg=rel):
                workspace.mkdir(rel)
            with self.assertRaises(workspace.WorkspaceError, msg=rel):
                workspace.file_for_download(rel)
            with self.assertRaises(workspace.WorkspaceError, msg=rel):
                workspace.upload(rel, "a.txt", b"x")
        for name in ["", "..", ".", "a<b>c?.txt", "CON.txt", 'x"y.txt']:
            if name in ("a<b>c?.txt", 'x"y.txt'):
                # 非法字符被替换为下划线，仍落在工作目录内
                cleaned = workspace.safe_upload_name(name)
                self.assertNotIn("<", cleaned)
                self.assertNotIn('"', cleaned)
                continue
            with self.assertRaises(workspace.WorkspaceError, msg=name):
                workspace.safe_upload_name(name)

    def test_filename_basename_and_cleaning(self):
        self.assertEqual(workspace.safe_upload_name("../../evil.txt"), "evil.txt")
        self.assertEqual(workspace.safe_upload_name("a\\b\\c.txt"), "c.txt")
        r = workspace.upload("", "../../图片?.png", b"png")
        self.assertEqual(r["path"], "图片_.png")
        self.assertTrue((workspace.root() / "图片_.png").exists())
        escaped = self.tmp / "evil.txt"
        self.assertFalse(escaped.exists())

    def test_symlink_escape_blocked(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("secret", encoding="utf-8")
        link = workspace.root() / "link"
        try:
            os.symlink(outside, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("当前环境不支持创建符号链接")
        with self.assertRaises(workspace.WorkspaceError):
            workspace.list_dir("link")
        with self.assertRaises(workspace.WorkspaceError):
            workspace.upload("link", "a.txt", b"x")
        with self.assertRaises(workspace.WorkspaceError):
            workspace.file_for_download("link/secret.txt")

    def test_size_limit_and_upload_path(self):
        old = workspace.MAX_UPLOAD
        workspace.MAX_UPLOAD = 4
        try:
            with self.assertRaises(workspace.WorkspaceError) as cm:
                workspace.upload("", "big.bin", b"12345")
            self.assertIn("上限", str(cm.exception))
            src = self.tmp / "moved.bin"
            src.write_bytes(b"1234")
            res = workspace.upload_path("", "moved.bin", src)
            self.assertEqual(res["size"], 4)
            self.assertFalse(src.exists())
            self.assertEqual(workspace.file_for_download("moved.bin")[0].read_bytes(), b"1234")
        finally:
            workspace.MAX_UPLOAD = old

    def test_mkdir_existing_and_download_directory_rejected(self):
        workspace.mkdir("d")
        with self.assertRaises(workspace.WorkspaceError):
            workspace.mkdir("d")
        with self.assertRaises(workspace.WorkspaceError):
            workspace.file_for_download("d")
        with self.assertRaises(workspace.WorkspaceError):
            workspace.delete("")
        with self.assertRaises(workspace.WorkspaceError):
            workspace.delete("missing.txt")


class TestWorkspaceWeb(Base):
    def setUp(self):
        super().setUp()
        from omni import auth

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.httpd.server_address[:2]
        self.base = f"http://{host}:{port}"
        auth.create_user("wsuser", "wspassword1")
        body = json.dumps({"username": "wsuser", "password": "wspassword1"}).encode("utf-8")
        login = urllib.request.Request(
            self.base + "/api/auth/login", data=body,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(login, timeout=5) as resp:
            self.cookie = resp.headers.get("Set-Cookie", "").split(";", 1)[0]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def req(self, path: str, data: bytes | None = None, headers: dict | None = None, method: str | None = None):
        hdrs = {"Cookie": self.cookie}
        hdrs.update(headers or {})
        if method == "POST":
            hdrs.setdefault("X-Requested-With", "omni")
        r = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_http_mkdir_upload_list_download_delete(self):
        code, _h, raw = self.req(
            "/api/workspace/mkdir",
            json.dumps({"path": "工作一"}).encode("utf-8"),
            {"Content-Type": "application/json"},
            "POST",
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["dir"]["path"], "工作一")

        payload = b"hello workspace \xe4\xb8\xad\xe6\x96\x87"
        q = urllib.parse.urlencode({"dir": "工作一", "name": "说明 文档.txt"})
        code, _h, raw = self.req(
            "/api/workspace/upload?" + q,
            payload,
            {"Content-Type": "application/octet-stream"},
            "POST",
        )
        self.assertEqual(code, 200)
        uploaded = json.loads(raw)["file"]
        self.assertEqual(uploaded["path"], "工作一/说明 文档.txt")
        self.assertEqual(uploaded["size"], len(payload))

        q = urllib.parse.urlencode({"path": "工作一"})
        code, _h, raw = self.req("/api/workspace?" + q)
        self.assertEqual(code, 200)
        ws = json.loads(raw)["workspace"]
        self.assertEqual(ws["path"], "工作一")
        self.assertEqual(ws["entries"][0]["name"], "说明 文档.txt")
        self.assertEqual(ws["entries"][0]["size"], len(payload))

        q = urllib.parse.urlencode({"path": "工作一/说明 文档.txt"})
        code, hdrs, raw = self.req("/api/workspace/download?" + q)
        self.assertEqual(code, 200)
        self.assertEqual(raw, payload)
        self.assertIn("attachment", hdrs.get("Content-Disposition", ""))
        self.assertIn("UTF-8''", hdrs.get("Content-Disposition", ""))

        code, _h, raw = self.req(
            "/api/workspace/delete",
            json.dumps({"path": "工作一/说明 文档.txt"}).encode("utf-8"),
            {"Content-Type": "application/json"},
            "POST",
        )
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["deleted"]["trashed"].startswith(".trash/"))

        q = urllib.parse.urlencode({"path": "../secret"})
        code, _h, raw = self.req("/api/workspace?" + q)
        self.assertEqual(code, 400)
        self.assertIn("..", json.loads(raw)["error"])

    def test_http_upload_errors(self):
        q = urllib.parse.urlencode({"dir": "", "name": "x.bin"})
        code, _h, raw = self.req("/api/workspace/upload?" + q, b"", {"Content-Type": "application/octet-stream"}, "POST")
        self.assertEqual(code, 400)

        old = workspace.MAX_UPLOAD
        workspace.MAX_UPLOAD = 4
        try:
            code, _h, raw = self.req(
                "/api/workspace/upload?" + q, b"12345", {"Content-Type": "application/octet-stream"}, "POST"
            )
            self.assertEqual(code, 413)
            self.assertIn("上限", json.loads(raw)["error"])
        finally:
            workspace.MAX_UPLOAD = old

        bad = urllib.parse.urlencode({"dir": "", "name": "../evil.txt"})
        # 名称取 basename 后仍安全，校验其落在工作目录根内
        code, _h, raw = self.req(
            "/api/workspace/upload?" + bad, b"ok", {"Content-Type": "application/octet-stream"}, "POST"
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["file"]["path"], "evil.txt")

        q2 = urllib.parse.urlencode({"path": "nope.txt"})
        code, _h, _raw = self.req("/api/workspace/download?" + q2)
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main()
