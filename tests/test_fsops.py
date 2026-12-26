"""项目文件与命令工具层（fsops）的边界与功能测试（不联网）。"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from omni import fsops


class FsopsBase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="omni_fs_"))
        (self.root / "omni").mkdir()
        (self.root / "omni" / "a.py").write_text("x = 1\nprint('你好')\n", encoding="utf-8")
        (self.root / "omni" / "b.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        (self.root / "docs").mkdir()
        (self.root / "docs" / "note.md").write_text("beta note\n", encoding="utf-8")
        (self.root / "apikey.txt").write_text("secret-key\n", encoding="utf-8")
        (self.root / "data").mkdir()
        (self.root / "data" / "db.txt").write_text("db\n", encoding="utf-8")
        (self.root / ".workbuddy").mkdir()
        (self.root / ".workbuddy" / "m.md").write_text("mem\n", encoding="utf-8")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text("gitcfg\n", encoding="utf-8")
        (self.root / "omni" / "bin.dat").write_bytes(b"\x00\x01\x02binary")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)


class TestPaths(FsopsBase):
    def test_rejects_absolute_parent_and_protected_paths(self):
        for bad in ("/etc/passwd", "C:/Windows/win.ini", "omni/../apikey.txt", "../x", "apikey.txt", "data/db.txt",
                    ".workbuddy/m.md", ".git/config", "omni/.git/config"):
            with self.assertRaises(fsops.FsError, msg=bad):
                fsops.read_file(self.root, bad)
        with self.assertRaises(fsops.FsError):
            fsops.resolve(self.root, "")
        self.assertEqual(fsops.resolve(self.root, "omni/a.py")[0], "omni/a.py")

    def test_list_skips_protected_and_cache_entries(self):
        data = fsops.list_dir(self.root, "")
        names = {e["name"] for e in data["entries"]}
        self.assertIn("omni", names)
        self.assertNotIn("apikey.txt", names)
        self.assertNotIn("data", names)
        self.assertNotIn(".workbuddy", names)
        self.assertNotIn(".git", names)
        with self.assertRaises(fsops.FsError):
            fsops.list_dir(self.root, "data")

    def test_tree_excludes_protected(self):
        text = fsops.tree(self.root)
        self.assertIn("omni/a.py", text)
        self.assertNotIn("apikey.txt", text)
        self.assertNotIn("data/db.txt", text)
        self.assertNotIn(".git/", text)


class TestReadWrite(FsopsBase):
    def test_read_lines_and_binary(self):
        r = fsops.read_file(self.root, "omni/b.txt", offset=2, limit=1)
        self.assertEqual(r["text"], "beta")
        self.assertEqual(r["total_lines"], 3)
        self.assertTrue(r["truncated"])
        with self.assertRaises(fsops.FsError):
            fsops.read_file(self.root, "omni/bin.dat")
        with self.assertRaises(fsops.FsError):
            fsops.read_file(self.root, "omni/none.txt")

    def test_write_patch_mkdir_delete(self):
        w = fsops.write_file(self.root, "omni/sub/new.py", "VALUE = 1\n")
        self.assertTrue(w["created"])
        self.assertIn("VALUE = 1", (self.root / "omni" / "sub" / "new.py").read_text(encoding="utf-8"))
        p = fsops.patch_file(self.root, "omni/sub/new.py", [{"old": "VALUE = 1", "new": "VALUE = 2"}])
        self.assertEqual(p["applied"], 1)
        self.assertIn("VALUE = 2", (self.root / "omni" / "sub" / "new.py").read_text(encoding="utf-8"))
        with self.assertRaises(fsops.FsError):
            fsops.patch_file(self.root, "omni/sub/new.py", [{"old": "不存在", "new": "x"}])
        with self.assertRaises(fsops.FsError):
            fsops.write_file(self.root, "apikey.txt", "x")
        with self.assertRaises(fsops.FsError):
            fsops.write_file(self.root, "data/x.txt", "x")
        d = fsops.mkdir(self.root, "omni/empty")
        self.assertFalse(d["existed"])
        self.assertTrue((self.root / "omni" / "empty").is_dir())
        fsops.delete_path(self.root, "omni/empty")
        self.assertFalse((self.root / "omni" / "empty").exists())
        fsops.delete_path(self.root, "omni/sub/new.py")
        self.assertFalse((self.root / "omni" / "sub" / "new.py").exists())
        with self.assertRaises(fsops.FsError):
            fsops.delete_path(self.root, ".")
        with self.assertRaises(fsops.FsError):
            fsops.delete_path(self.root, "apikey.txt")

    def test_grep(self):
        r = fsops.grep(self.root, "beta", glob="*.md")
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["matches"][0]["path"], "docs/note.md")
        r2 = fsops.grep(self.root, "print", rel="omni", glob="*.py")
        self.assertEqual(r2["count"], 1)
        self.assertIn("你好", r2["matches"][0]["text"])
        self.assertEqual(fsops.grep(self.root, "db")["count"], 0)  # 不命中受保护的 data/
        with self.assertRaises(fsops.FsError):
            fsops.grep(self.root, "(")


class TestRunCommand(FsopsBase):
    def test_run_ok_and_fail(self):
        ok = fsops.run_command(self.root, [sys.executable, "-c", "print('hi')"])
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["exit_code"], 0)
        self.assertEqual(ok["stdout"], "hi")
        bad = fsops.run_command(self.root, [sys.executable, "-c", "import sys; print('err'); sys.exit(3)"])
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["exit_code"], 3)
        self.assertEqual(bad["stdout"], "err")

    def test_run_cwd_and_timeout(self):
        r = fsops.run_command(self.root, [sys.executable, "-c", "import os; print(os.getcwd())"], cwd="omni")
        self.assertEqual(Path(r["stdout"]).resolve(), (self.root / "omni").resolve())
        t = fsops.run_command(self.root, [sys.executable, "-c", "import time; time.sleep(3)"], timeout=1)
        self.assertFalse(t["ok"])
        self.assertIn("超时", t["stderr"])
        with self.assertRaises(fsops.FsError):
            fsops.run_command(self.root, [], )
        with self.assertRaises(fsops.FsError):
            fsops.run_command(self.root, "echo hi", cwd="data")


if __name__ == "__main__":
    unittest.main()
