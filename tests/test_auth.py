"""账号、会话、用户级 API Key 与多用户隔离测试（本地回环，不联网）。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from omni import auth, config as cfg, providers, store, web


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omni_auth_"))
        self._old = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR)
        cfg.DATA_DIR = self.tmp / "data"
        cfg.DB_PATH = cfg.DATA_DIR / "t.db"
        cfg.BLOB_DIR = cfg.DATA_DIR / "blobs"
        store.init_db()

    def tearDown(self):
        cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _models_file(self) -> Path:
        models = self.tmp / "models.json"
        models.write_text(
            json.dumps(
                {
                    "providers": {"dashscope": {"base_url": "http://127.0.0.1:1", "api_key_env": "DASHSCOPE_API_KEY"}},
                    "tiers": {
                        "strong": {"provider": "dashscope", "model": "m"},
                        "mid": {"provider": "dashscope", "model": "m"},
                        "weak": {"provider": "dashscope", "model": "m"},
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return models


class TestAccounts(Base):
    def test_password_hash_and_verify(self):
        h = auth.hash_password("secret123")
        self.assertTrue(h.startswith("pbkdf2_sha256$"))
        self.assertNotIn("secret123", h)
        self.assertTrue(auth.verify_password("secret123", h))
        self.assertFalse(auth.verify_password("wrong", h))
        self.assertNotEqual(auth.hash_password("secret123"), h)  # 随机盐
        self.assertFalse(auth.verify_password("secret123", "garbage"))
        with self.assertRaises(ValueError):
            auth.hash_password("short")

    def test_user_crud(self):
        u = auth.create_user("alice", "alicepass1")
        self.assertFalse(u["is_admin"])
        with self.assertRaises(ValueError):
            auth.create_user("alice", "alicepass1")
        with self.assertRaises(ValueError):
            auth.create_user("a", "alicepass1")
        with self.assertRaises(ValueError):
            auth.create_user("bad name!", "alicepass1")
        self.assertEqual(auth.authenticate("alice", "alicepass1")["id"], u["id"])
        self.assertIsNone(auth.authenticate("alice", "wrongpass1"))
        self.assertIsNone(auth.authenticate("nobody", "alicepass1"))
        a = auth.create_user("root", "rootpass1", is_admin=True)
        self.assertEqual([x["username"] for x in auth.list_users()], ["alice", "root"])
        self.assertEqual(auth.count_admins(), 1)
        auth.set_password(u["id"], "newpass123")
        self.assertIsNone(auth.authenticate("alice", "alicepass1"))
        self.assertIsNotNone(auth.authenticate("alice", "newpass123"))
        self.assertTrue(auth.delete_user(u["id"]))
        self.assertIsNone(auth.get_user(u["id"]))
        self.assertIsNotNone(auth.authenticate("root", "rootpass1"))

    def test_session_lifecycle(self):
        u = auth.create_user("alice", "alicepass1")
        token, ttl = auth.create_session(u["id"], "127.0.0.1")
        self.assertGreater(ttl, 0)
        self.assertEqual(auth.session_user(token)["username"], "alice")
        self.assertIsNone(auth.session_user("bad-token"))
        conn = store.sqlite3.connect(cfg.DB_PATH)
        rows = [r[0] for r in conn.execute("SELECT token_hash FROM sessions")]
        conn.close()
        self.assertNotIn(token, rows)  # 库里只存 token 哈希
        auth.delete_session(token)
        self.assertIsNone(auth.session_user(token))

        token2, _ = auth.create_session(u["id"])
        conn = store.sqlite3.connect(cfg.DB_PATH)
        conn.execute("UPDATE sessions SET expires_at=?", (time.time() - 10,))
        conn.commit()
        conn.close()
        self.assertIsNone(auth.session_user(token2))

    def test_delete_user_sessions_and_keep_token(self):
        u = auth.create_user("alice", "alicepass1")
        t1, _ = auth.create_session(u["id"])
        t2, _ = auth.create_session(u["id"])
        auth.delete_user_sessions(u["id"], keep_token=t1)
        self.assertIsNotNone(auth.session_user(t1))
        self.assertIsNone(auth.session_user(t2))
        auth.delete_user_sessions(u["id"])
        self.assertIsNone(auth.session_user(t1))


class TestApiKeys(Base):
    def setUp(self):
        super().setUp()
        self.u1 = auth.create_user("alice", "alicepass1")
        self.u2 = auth.create_user("bob", "bobpass123")

    def test_key_encrypted_at_rest_and_masked(self):
        raw = "sk-test-1234567890abcdef"
        k = auth.add_api_key(self.u1["id"], "dashscope", raw, "主力")
        self.assertEqual(k["provider"], "dashscope")
        self.assertEqual(k["label"], "主力")
        self.assertNotIn(raw, json.dumps(k))
        self.assertNotIn("key_enc", k)
        self.assertEqual(k["hint"], "sk-tes…cdef")

        conn = store.sqlite3.connect(cfg.DB_PATH)
        enc = conn.execute("SELECT key_enc FROM api_keys WHERE id=?", (k["id"],)).fetchone()[0]
        conn.close()
        self.assertTrue(enc.startswith("v1:"))
        self.assertNotIn(raw, enc)
        self.assertNotIn(raw.encode(), Path(cfg.DB_PATH).read_bytes())
        self.assertNotEqual(Path(cfg.DATA_DIR / ".master_key").stat().st_mode & 0o777, 0o644)

        listed = auth.list_api_keys(self.u1["id"])
        self.assertEqual(len(listed), 1)
        self.assertNotIn(raw, json.dumps(listed))
        self.assertEqual(auth.resolve_user_key(self.u1["id"], "dashscope"), raw)
        self.assertEqual(auth.key_counts(self.u1["id"]), {"dashscope": 1})
        self.assertTrue(auth.has_any_key(self.u1["id"]))

    def test_key_validation(self):
        with self.assertRaises(ValueError):
            auth.add_api_key(self.u1["id"], "nope-provider", "sk-1234567890")
        with self.assertRaises(ValueError):
            auth.add_api_key(self.u1["id"], "dashscope", "short")
        with self.assertRaises(ValueError):
            auth.add_api_key(self.u1["id"], "dashscope", "sk-1234 567890")
        with self.assertRaises(ValueError):
            auth.add_api_key(99999, "dashscope", "sk-1234567890")

    def test_key_rotation_default_and_delete(self):
        a = auth.add_api_key(self.u1["id"], "dashscope", "sk-aaaaaaaaaaaa", "A")
        b = auth.add_api_key(self.u1["id"], "dashscope", "sk-bbbbbbbbbbbb", "B")
        # 未设首选：按最久未使用轮换
        self.assertEqual(auth.resolve_user_key(self.u1["id"], "dashscope"), "sk-aaaaaaaaaaaa")
        self.assertEqual(auth.resolve_user_key(self.u1["id"], "dashscope"), "sk-bbbbbbbbbbbb")
        self.assertEqual(auth.resolve_user_key(self.u1["id"], "dashscope"), "sk-aaaaaaaaaaaa")
        # 设首选后固定优先
        self.assertTrue(auth.set_default_api_key(self.u1["id"], b["id"]))
        for _ in range(3):
            self.assertEqual(auth.resolve_user_key(self.u1["id"], "dashscope"), "sk-bbbbbbbbbbbb")
        # 删除首选后另一条自动补位
        self.assertTrue(auth.delete_api_key(self.u1["id"], b["id"]))
        keys = auth.list_api_keys(self.u1["id"])
        self.assertEqual(len(keys), 1)
        self.assertTrue(keys[0]["is_default"])
        self.assertEqual(auth.resolve_user_key(self.u1["id"], "dashscope"), "sk-aaaaaaaaaaaa")
        # 跨用户不可操作
        self.assertFalse(auth.delete_api_key(self.u2["id"], a["id"]))
        self.assertFalse(auth.set_default_api_key(self.u2["id"], a["id"]))

    def test_keys_isolated_between_users(self):
        auth.add_api_key(self.u1["id"], "dashscope", "sk-alice-123456")
        self.assertIsNone(auth.resolve_user_key(self.u2["id"], "dashscope"))
        self.assertEqual(auth.key_counts(self.u2["id"]), {})
        self.assertFalse(auth.has_any_key(self.u2["id"]))
        self.assertIsNone(auth.resolve_user_key(self.u2["id"], "dashscope"))

    def test_provider_uses_user_key(self):
        auth.add_api_key(self.u1["id"], "dashscope", "sk-alice-123456")
        models = self._models_file()
        old_env = os.environ.pop("DASHSCOPE_API_KEY", None)
        try:
            reg1 = cfg.load_registry(models, user_id=self.u1["id"])
            self.assertEqual(reg1.user_id, self.u1["id"])
            prov = reg1.providers["dashscope"]
            self.assertEqual(cfg.resolve_api_key(prov, provider="dashscope", user_id=self.u1["id"]), "sk-alice-123456")
            self.assertEqual(cfg.resolve_api_key(prov, provider="dashscope", user_id=self.u2["id"]), "")
            reg2 = cfg.load_registry(models, user_id=self.u2["id"])
            with self.assertRaises(providers.ProviderError) as cm:
                providers.chat(reg2, "mid", [{"role": "user", "content": "hi"}])
            self.assertIn("API Key", str(cm.exception))
        finally:
            if old_env is not None:
                os.environ["DASHSCOPE_API_KEY"] = old_env

    def test_media_component_env_uses_user_key(self):
        """媒体组件模板 {{env.DASHSCOPE_API_KEY}} 按当前登录用户的 Key 解析。"""
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        from omni import invoke

        self._models_file()
        old_cfg_dir = cfg.CONFIG_DIR
        cfg.CONFIG_DIR = self.tmp
        old_env = os.environ.pop("DASHSCOPE_API_KEY", None)
        seen: list[str | None] = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # noqa: A003
                return

            def do_GET(self):  # noqa: N802
                seen.append(self.headers.get("Authorization"))
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            spec = {
                "type": "http",
                "method": "GET",
                "url": f"http://127.0.0.1:{port}/probe",
                "headers": {"Authorization": "Bearer {{env.DASHSCOPE_API_KEY}}"},
                "timeout": 5,
            }
            cap = {"id": "c_probe", "name": "probe_media", "kind": "component", "spec": spec}
            # 用户没配 Key、进程环境也没有：渲染占位符即失败，不发请求
            with self.assertRaises(invoke.InvokeError) as cm:
                invoke.invoke_component(cap, {}, user_id=self.u1["id"])
            self.assertIn("DASHSCOPE_API_KEY", str(cm.exception))
            self.assertEqual(seen, [])
            # 用户 Key 自动填入同名环境变量，且按用户隔离
            auth.add_api_key(self.u1["id"], "dashscope", "sk-alice-123456")
            auth.add_api_key(self.u2["id"], "dashscope", "sk-bob-654321")
            invoke.invoke_component(cap, {}, user_id=self.u1["id"])
            invoke.invoke_component(cap, {}, user_id=self.u2["id"])
            self.assertEqual(seen, ["Bearer sk-alice-123456", "Bearer sk-bob-654321"])
            # 未登录（user_id=0）或该用户没配 Key 时回退进程环境
            os.environ["DASHSCOPE_API_KEY"] = "env-fallback-key"
            invoke.invoke_component(cap, {}, user_id=0)
            self.assertEqual(seen[-1], "Bearer env-fallback-key")
            self.assertEqual(invoke._runtime_env(self.u1["id"])["DASHSCOPE_API_KEY"], "sk-alice-123456")
        finally:
            srv.shutdown()
            srv.server_close()
            cfg.CONFIG_DIR = old_cfg_dir
            os.environ.pop("DASHSCOPE_API_KEY", None)
            if old_env is not None:
                os.environ["DASHSCOPE_API_KEY"] = old_env

    def test_master_key_mismatch_detected(self):
        auth.add_api_key(self.u1["id"], "dashscope", "sk-alice-123456")
        (cfg.DATA_DIR / ".master_key").write_bytes(b"x" * 32)
        with self.assertRaises(ValueError):
            auth.resolve_user_key(self.u1["id"], "dashscope")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


class TestAuthWeb(Base):
    def setUp(self):
        super().setUp()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.httpd.server_address[:2]
        self.base = f"http://{host}:{port}"
        self.opener = urllib.request.build_opener(_NoRedirect)
        web._login_fails.clear()
        self.alice = auth.create_user("alice", "alicepass1")
        self.bob = auth.create_user("bob", "bobpass123", is_admin=True)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        web._login_fails.clear()
        super().tearDown()

    def req(self, method, path, body=None, cookie=None, csrf=True):
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = cookie
        if method == "POST" and csrf:
            headers["X-Requested-With"] = "omni"
        r = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(r, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def login(self, username, password):
        code, hdrs, raw = self.req("POST", "/api/auth/login", {"username": username, "password": password}, csrf=False)
        self.assertEqual(code, 200, raw)
        sc = hdrs.get("Set-Cookie", "")
        self.assertIn("HttpOnly", sc)
        self.assertIn("SameSite=Lax", sc)
        return sc.split(";", 1)[0]

    def test_login_required_and_redirects(self):
        code, hdrs, raw = self.req("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b'id="app"', raw)
        code, hdrs, _ = self.req("GET", "/omni")
        self.assertEqual(code, 302)
        self.assertEqual(hdrs.get("Location"), "/login?next=/omni")
        code, _h, raw = self.req("GET", "/login")
        self.assertEqual(code, 200)
        self.assertIn("登录", raw.decode("utf-8"))
        code, _h, raw = self.req("GET", "/api/tasks")
        self.assertEqual(code, 401)
        self.assertTrue(json.loads(raw)["login"])
        code, _h, raw = self.req("POST", "/api/run", {"requirement": "x"})
        self.assertEqual(code, 401)

    def test_login_and_logout(self):
        code, hdrs, raw = self.req("POST", "/api/auth/login", {"username": "alice", "password": "wrongpass1"}, csrf=False)
        self.assertEqual(code, 401)
        self.assertNotIn("Set-Cookie", hdrs)

        cookie = self.login("alice", "alicepass1")
        code, _h, raw = self.req("GET", "/api/auth/me", cookie=cookie)
        self.assertEqual(code, 200)
        me = json.loads(raw)
        self.assertEqual(me["user"]["username"], "alice")
        self.assertFalse(me["user"]["is_admin"])
        self.assertEqual(me["key_counts"], {})
        self.assertTrue(any(p["name"] == "dashscope" for p in me["providers"]))
        self.assertNotIn("password_hash", json.dumps(me))
        code, hdrs, _ = self.req("GET", "/", cookie=cookie)
        self.assertEqual(code, 200)
        code, hdrs, _ = self.req("GET", "/omni", cookie=cookie)
        self.assertEqual(code, 200)
        code, hdrs, _ = self.req("GET", "/login", cookie=cookie)
        self.assertEqual(code, 302)
        self.assertEqual(hdrs.get("Location"), "/omni")
        code, hdrs, _ = self.req("GET", "/login?next=//evil.example", cookie=cookie)
        self.assertEqual(code, 302)
        self.assertEqual(hdrs.get("Location"), "/omni")

        code, _h, _raw = self.req("POST", "/api/auth/logout", {}, cookie=cookie)
        self.assertEqual(code, 200)
        code, _h, _raw = self.req("GET", "/api/tasks", cookie=cookie)
        self.assertEqual(code, 401)

    def test_login_rate_limit(self):
        for _ in range(web.LOGIN_MAX_FAILS):
            code, _h, _raw = self.req(
                "POST", "/api/auth/login", {"username": "alice", "password": "badpass1"}, csrf=False
            )
            self.assertEqual(code, 401)
        code, hdrs, raw = self.req(
            "POST", "/api/auth/login", {"username": "alice", "password": "alicepass1"}, csrf=False
        )
        self.assertEqual(code, 429)
        self.assertIn("Retry-After", hdrs)

    def test_keys_api_masking_and_csrf(self):
        cookie = self.login("alice", "alicepass1")
        secret = "sk-web-0123456789abcdef"
        # 缺 CSRF 头被拒
        code, _h, raw = self.req("POST", "/api/keys", {"provider": "dashscope", "key": secret}, cookie=cookie, csrf=False)
        self.assertEqual(code, 403)

        code, _h, raw = self.req("POST", "/api/keys", {"provider": "dashscope", "key": secret, "label": "主"}, cookie=cookie)
        self.assertEqual(code, 200, raw)
        self.assertNotIn(secret, raw.decode("utf-8"))
        kid = json.loads(raw)["key"]["id"]

        code, _h, raw = self.req("GET", "/api/keys", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertNotIn(secret, raw.decode("utf-8"))
        keys = json.loads(raw)["keys"]
        self.assertEqual(len(keys), 1)
        self.assertEqual(keys[0]["label"], "主")
        self.assertEqual(keys[0]["hint"], "sk-web…cdef")
        self.assertNotIn("key_enc", keys[0])

        # 另一用户看不到也用不到
        cookie_b = self.login("bob", "bobpass123")
        code, _h, raw = self.req("GET", "/api/keys", cookie=cookie_b)
        self.assertEqual(json.loads(raw)["keys"], [])
        code, _h, _raw = self.req("POST", "/api/keys/delete", {"id": kid}, cookie=cookie_b)
        self.assertEqual(code, 404)
        self.assertEqual(len(auth.list_api_keys(self.bob["id"])), 0)

        code, _h, _raw = self.req("POST", "/api/keys/default", {"id": kid}, cookie=cookie)
        self.assertEqual(code, 200)
        code, _h, _raw = self.req("POST", "/api/keys/delete", {"id": kid}, cookie=cookie)
        self.assertEqual(code, 200)
        code, _h, raw = self.req("GET", "/api/keys", cookie=cookie)
        self.assertEqual(json.loads(raw)["keys"], [])

    def test_run_requires_user_api_key(self):
        cookie = self.login("alice", "alicepass1")
        code, _h, raw = self.req("POST", "/api/run", {"requirement": "测试"}, cookie=cookie)
        self.assertEqual(code, 400)
        data = json.loads(raw)
        self.assertTrue(data.get("need_key"))
        self.assertIn("API Key", data.get("error", ""))

    def test_task_and_asset_isolation(self):
        cookie_a = self.login("alice", "alicepass1")
        cookie_b = self.login("bob", "bobpass123")
        store.create_task("t_alice0001", "alice 的需求", "fp1", "quick", user_id=self.alice["id"])
        store.create_task("t_bob00001", "bob 的需求", "fp2", "quick", user_id=self.bob["id"])
        a_alice = store.put_asset("alice 素材", source="ai", state="已生成", task_id="t_alice0001", user_id=self.alice["id"])
        a_bob = store.put_asset("bob 素材", source="ai", state="已生成", task_id="t_bob00001", user_id=self.bob["id"])

        code, _h, raw = self.req("GET", "/api/tasks", cookie=cookie_a)
        self.assertEqual([t["id"] for t in json.loads(raw)["tasks"]], ["t_alice0001"])
        code, _h, raw = self.req("GET", "/api/tasks", cookie=cookie_b)
        self.assertEqual([t["id"] for t in json.loads(raw)["tasks"]], ["t_bob00001"])
        code, _h, _raw = self.req("GET", "/api/tasks/t_alice0001", cookie=cookie_a)
        self.assertEqual(code, 200)
        code, _h, _raw = self.req("GET", "/api/tasks/t_alice0001", cookie=cookie_b)
        self.assertEqual(code, 404)
        code, _h, _raw = self.req("POST", "/api/tasks/t_alice0001/resume", {"answer": "继续"}, cookie=cookie_b)
        self.assertEqual(code, 404)

        code, _h, raw = self.req("GET", "/api/assets", cookie=cookie_a)
        self.assertEqual([a["id"] for a in json.loads(raw)["assets"]], [a_alice])
        code, _h, _raw = self.req("GET", f"/api/assets/{a_alice}", cookie=cookie_a)
        self.assertEqual(code, 200)
        code, _h, _raw = self.req("GET", f"/api/assets/{a_alice}", cookie=cookie_b)
        self.assertEqual(code, 404)
        code, _h, _raw = self.req("GET", f"/api/assets/{a_bob}/raw", cookie=cookie_b)
        self.assertEqual(code, 200)
        code, _h, _raw = self.req("GET", f"/api/assets/{a_bob}/raw", cookie=cookie_a)
        self.assertEqual(code, 404)

    def test_user_admin(self):
        cookie_a = self.login("alice", "alicepass1")
        cookie_b = self.login("bob", "bobpass123")
        code, _h, _raw = self.req("GET", "/api/users", cookie=cookie_a)
        self.assertEqual(code, 403)
        code, _h, _raw = self.req("POST", "/api/users", {"username": "carol", "password": "carolpass1"}, cookie=cookie_a)
        self.assertEqual(code, 403)

        code, _h, raw = self.req("GET", "/api/users", cookie=cookie_b)
        self.assertEqual(code, 200)
        names = {u["username"] for u in json.loads(raw)["users"]}
        self.assertEqual(names, {"alice", "bob"})

        code, _h, raw = self.req(
            "POST", "/api/users", {"username": "carol", "password": "carolpass1"}, cookie=cookie_b
        )
        self.assertEqual(code, 200, raw)
        carol_id = json.loads(raw)["user"]["id"]
        cookie_c = self.login("carol", "carolpass1")

        # 管理员重置密码后旧会话失效
        code, _h, _raw = self.req(
            "POST", "/api/users/password", {"id": carol_id, "password": "carolpass2"}, cookie=cookie_b
        )
        self.assertEqual(code, 200)
        code, _h, _raw = self.req("GET", "/api/auth/me", cookie=cookie_c)
        self.assertEqual(code, 401)
        cookie_c = self.login("carol", "carolpass2")

        # 不能删除自己
        code, _h, _raw = self.req("POST", "/api/users/delete", {"id": self.bob["id"]}, cookie=cookie_b)
        self.assertEqual(code, 400)
        # 删除普通用户成功，其会话失效
        code, _h, _raw = self.req("POST", "/api/users/delete", {"id": carol_id}, cookie=cookie_b)
        self.assertEqual(code, 200)
        code, _h, _raw = self.req("GET", "/api/auth/me", cookie=cookie_c)
        self.assertEqual(code, 401)

    def test_change_own_password_keeps_current_session(self):
        cookie_a = self.login("alice", "alicepass1")
        other = self.login("alice", "alicepass1")
        code, _h, _raw = self.req(
            "POST", "/api/auth/password", {"old_password": "wrongpass1", "new_password": "newpass123"}, cookie=cookie_a
        )
        self.assertEqual(code, 400)
        code, _h, _raw = self.req(
            "POST", "/api/auth/password", {"old_password": "alicepass1", "new_password": "short"}, cookie=cookie_a
        )
        self.assertEqual(code, 400)
        code, _h, _raw = self.req(
            "POST", "/api/auth/password", {"old_password": "alicepass1", "new_password": "newpass123"}, cookie=cookie_a
        )
        self.assertEqual(code, 200)
        code, _h, _raw = self.req("GET", "/api/auth/me", cookie=cookie_a)
        self.assertEqual(code, 200)
        code, _h, _raw = self.req("GET", "/api/auth/me", cookie=other)
        self.assertEqual(code, 401)
        self.login("alice", "newpass123")


if __name__ == "__main__":
    unittest.main()
