"""写接口口令鉴权回归测试。"""
from __future__ import annotations

import json
import os
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from src.webapp import Handler, _check_write_auth


class _Headers(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class TestWriteAuthHelper(unittest.TestCase):
    def test_未配置口令时拒绝(self):
        with patch.dict(os.environ, {"GGET_WRITE_TOKEN": ""}):
            ok, err = _check_write_auth(_Headers({"X-GGET-Token": "x"}))
            self.assertFalse(ok)
            self.assertIn("GGET_WRITE_TOKEN", err)

    def test_缺少口令时拒绝(self):
        with patch.dict(os.environ, {"GGET_WRITE_TOKEN": "secret"}):
            ok, err = _check_write_auth(_Headers({}))
            self.assertFalse(ok)
            self.assertIn("缺少", err)

    def test_口令错误时拒绝(self):
        with patch.dict(os.environ, {"GGET_WRITE_TOKEN": "secret"}):
            ok, err = _check_write_auth(_Headers({"X-GGET-Token": "wrong"}))
            self.assertFalse(ok)
            self.assertIn("不正确", err)

    def test_X_GET_Token_正确时通过(self):
        with patch.dict(os.environ, {"GGET_WRITE_TOKEN": "secret"}):
            ok, err = _check_write_auth(_Headers({"X-GGET-Token": "secret"}))
            self.assertTrue(ok)
            self.assertEqual(err, "")

    def test_Bearer_头也支持(self):
        with patch.dict(os.environ, {"GGET_WRITE_TOKEN": "secret"}):
            ok, _ = _check_write_auth(_Headers({"Authorization": "Bearer secret"}))
            self.assertTrue(ok)


class TestWriteAuthHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _post(self, path: str, body: dict, headers: dict | None = None):
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers=h,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def _get(self, path: str, headers: dict | None = None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", headers=headers or {}
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_写接口无口令返回401且不执行(self):
        with patch.dict(os.environ, {"GGET_WRITE_TOKEN": "secret"}):
            with patch("src.webapp.api_team_save") as mocked:
                status, data = self._post("/api/team/save", {"team_id": "t1"})
                self.assertEqual(status, 401)
                self.assertTrue(data.get("auth_required"))
                mocked.assert_not_called()

    def test_写接口口令错误返回401(self):
        with patch.dict(os.environ, {"GGET_WRITE_TOKEN": "secret"}):
            status, data = self._post(
                "/api/team/save", {"team_id": "t1"}, {"X-GGET-Token": "wrong"}
            )
            self.assertEqual(status, 401)
            self.assertFalse(data.get("ok"))

    def test_写接口口令正确放行(self):
        with patch.dict(os.environ, {"GGET_WRITE_TOKEN": "secret"}):
            with patch(
                "src.webapp.api_team_save",
                return_value={"ok": True, "probe": "auth-ok"},
            ) as mocked:
                status, data = self._post(
                    "/api/team/save",
                    {"team_id": "t1"},
                    {"X-GGET-Token": "secret"},
                )
                self.assertEqual(status, 200)
                self.assertEqual(data.get("probe"), "auth-ok")
                mocked.assert_called_once()

    def test_只读计算接口无需口令(self):
        # /api/team/score 是纯计算接口，不在写接口口令校验范围内
        with patch.dict(os.environ, {"GGET_WRITE_TOKEN": "secret"}):
            with patch(
                "src.webapp.pairing.team_score", return_value={"ok": True}
            ):
                status, data = self._post("/api/team/score", {"pairs": []})
                self.assertEqual(status, 200)
                self.assertTrue(data.get("ok"))

    def test_write_auth_校验接口(self):
        with patch.dict(os.environ, {"GGET_WRITE_TOKEN": "secret"}):
            status, data = self._get("/api/write-auth")
            self.assertEqual(status, 401)
            self.assertFalse(data.get("ok"))
            status, data = self._get(
                "/api/write-auth", {"X-GGET-Token": "secret"}
            )
            self.assertEqual(status, 200)
            self.assertTrue(data.get("ok"))


if __name__ == "__main__":
    unittest.main()
