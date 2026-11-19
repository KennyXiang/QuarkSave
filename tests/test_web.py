import http.client
import json
import threading
import unittest

from lite.web import make_server


class ExampleService:
    def __init__(self):
        self.writes = []

    def snapshot(self):
        return {
            "tasks": [],
            "settings": {"cookie_set": True, "cookie": "sensitive-account-cookie"},
            "status": {"enabled": True, "running": None, "queued": [], "runs": [{"name":"新番","at":"20:02","summary":"已转存 1 个文件", "raw":"raw-run-data"}], "alerts": []},
            "webui": {"password": "secret-admin-value"},
        }

    def save_task(self, data):
        self.writes.append(("save", data))

    def delete_task(self, task_id):
        self.writes.append(("delete", task_id))

    def save_settings(self, data):
        self.writes.append(("settings", data))

    def run_now(self, task_id):
        self.writes.append(("run", task_id))
        return True


class WebTest(unittest.TestCase):
    def setUp(self):
        self.service = ExampleService()
        self.server = make_server("127.0.0.1", 0, self.service, "keeper", "测试用密码")
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port
        self.origin = "http://127.0.0.1:" + str(self.port)

    def call(self, method, path, payload=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        request_headers = {"Origin": self.origin, "Content-Type": "application/json"}
        request_headers.update(headers or {})
        body = json.dumps(payload) if payload is not None else None
        try:
            connection.request(method, path, body, request_headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode()
        finally:
            connection.close()

    def sign_in(self):
        code, headers, body = self.call("POST", "/api/login", {"username": "keeper", "password": "测试用密码"})
        self.assertEqual(code, 200)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        return {"Cookie": headers["Set-Cookie"].split(";")[0], "X-CSRF-Token": json.loads(body)["csrf"]}

    def test_protected_state_and_write_only_settings(self):
        self.assertEqual(self.call("GET", "/api/state")[0], 401)
        code, headers, body = self.call("GET", "/api/state", headers=self.sign_in())
        self.assertEqual(code, 200)
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertTrue(json.loads(body)["settings"]["cookie_set"])
        self.assertNotIn("sensitive-account-cookie", body)
        self.assertNotIn("secret-admin-value", body)
        self.assertEqual(json.loads(body)["status"]["runs"][0]["summary"], "已转存 1 个文件")
        self.assertNotIn("raw-run-data", body)

    def test_mutations_require_same_origin_session_and_csrf_token(self):
        session = self.sign_in()
        for headers, expected in [({}, 401), ({"Cookie": session["Cookie"]}, 403),
                                  ({**session, "Origin": "http://elsewhere.test"}, 403)]:
            with self.subTest(headers=list(headers)):
                self.assertEqual(self.call("POST", "/api/run", {"id": "show-1"}, headers)[0], expected)
        self.assertFalse(self.service.writes)
        self.assertEqual(self.call("POST", "/api/run", {"id": "show-1"}, session)[0], 200)
        self.assertEqual(self.service.writes, [("run", "show-1")])

    def test_cookie_check_is_protected_and_returns_only_status(self):
        from unittest.mock import Mock
        self.service.check_cookie = Mock(return_value="valid")
        session = self.sign_in()
        for headers, expected in [({}, 401), ({"Cookie": session["Cookie"]}, 403),
                                  ({**session, "Origin": "http://elsewhere.test"}, 403)]:
            self.assertEqual(self.call("POST", "/api/check-cookie", {}, headers)[0], expected)
        self.service.check_cookie.assert_not_called()
        code, _, body = self.call("POST", "/api/check-cookie", {}, session)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {"status": "valid"})
        self.service.check_cookie.assert_called_once_with()

    def test_forged_host_blocked_even_with_session(self):
        self.assertEqual(self.call("GET", "/api/state", headers={**self.sign_in(), "Host": "other.test"})[0], 403)

    def test_logout_invalidates_session(self):
        session = self.sign_in()
        self.assertEqual(self.call("POST", "/api/logout", {}, session)[0], 200)
        self.assertEqual(self.call("GET", "/api/state", headers=session)[0], 401)

    def test_hides_internal_errors_and_rejects_oversized_body(self):
        session = self.sign_in()

        def failing(_):
            raise RuntimeError("secret backend diagnostic")

        self.service.run_now = failing
        code, _, body = self.call("POST", "/api/run", {"id": "show-1"}, session)
        self.assertEqual(code, 500)
        self.assertNotIn("secret backend diagnostic", body)
        self.assertEqual(self.call("POST", "/api/settings", {"cookie": "x" * 70000}, session)[0], 413)

    def test_login_throttle(self):
        for _ in range(5):
            self.assertEqual(self.call("POST", "/api/login", {"username": "keeper", "password": "invalid"})[0], 401)
        self.assertEqual(self.call("POST", "/api/login", {"username": "keeper", "password": "invalid"})[0], 429)

    def test_unknown_assets_and_traversal_are_rejected(self):
        self.assertEqual(self.call("GET", "/static/../web.py")[0], 404)
        code, headers, body = self.call("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn('lang="zh-CN"', body)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])

    def test_missing_credentials_do_not_start_an_unprotected_server(self):
        with self.assertRaises(ValueError):
            make_server("127.0.0.1", 0, self.service, "", "")


if __name__ == "__main__":
    unittest.main()
