"""Local administration over a loopback connection or SSH port forward."""
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from collections import deque
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_STATIC = Path(__file__).with_name("static")
_ASSETS = {
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/static/app.css": ("app.css", "text/css; charset=utf-8"),
}
_LOCAL_AUTHORITY = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?", re.ASCII | re.I)
_TASK = {"id", "name", "share_url", "dest_path", "start_episode", "weekdays", "enabled", "enddate"}
_PUBLIC_SETTINGS = {
    "window_start", "window_end", "interval_minutes", "timezone",
    "cookie_set",
}
_SETTINGS = {
    "window_start", "window_end", "interval_minutes", "cookie",
}


def _selected(data, fields):
    return {key: data[key] for key in fields if key in data}


def _public_state(snapshot):
    tasks = []
    for task in snapshot["tasks"]:
        item = _selected(task, _TASK | {"issue"})
        item["last_run"] = _selected(task.get("last_run") or {}, {"at", "summary", "state"})
        tasks.append(item)
    status = snapshot["status"]
    return {
        "tasks": tasks,
        "settings": _selected(snapshot["settings"], _PUBLIC_SETTINGS),
        "status": {
            "alerts": [_selected(alert, {"at", "message"}) for alert in status.get("alerts", [])],
            "running": bool(status.get("running")),
            "runs": [_selected(run, {"name", "at", "summary"}) for run in status.get("runs", [])[:30]],
        },
    }


class UserError(ValueError):
    """A validation message explicitly designed to be shown in the admin UI."""


class _LocalServer(ThreadingHTTPServer):
    """Bound the number and idle time of simultaneous admin connections."""
    daemon_threads = True

    def __init__(self, address, handler):
        self.slots = threading.BoundedSemaphore(12)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            request.settimeout(8)
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).digest()


class _Accounts:
    def __init__(self, username, password):
        if not isinstance(username, str) or not username.strip() or not isinstance(password, str) or not password:
            raise ValueError("请配置管理账号和密码")
        self.username, self.password = _digest(username), _digest(password)
        self.sessions = {}
        self.failures = deque()
        self.lock = threading.Lock()

    def login(self, username, password):
        with self.lock:
            now = time.monotonic()
            while self.failures and self.failures[0] <= now - 60:
                self.failures.popleft()
            if len(self.failures) >= 5:
                return 429, None, None
            valid_user = hmac.compare_digest(_digest(username), self.username)
            valid_password = hmac.compare_digest(_digest(password), self.password)
            if not (valid_user and valid_password):
                self.failures.append(now)
                return 401, None, None
            self.failures.clear()
            self.sessions = {k: v for k, v in self.sessions.items() if v[0] > now}
            if len(self.sessions) >= 8:
                del self.sessions[next(iter(self.sessions))]
            session, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            self.sessions[session] = (now + 8 * 3600, csrf)
            return 200, session, csrf

    def csrf_for(self, session):
        with self.lock:
            expiry, csrf = self.sessions.get(session, (0, None))
            if expiry > time.monotonic():
                return csrf
            self.sessions.pop(session, None)
            return None

    def logout(self, session):
        with self.lock:
            self.sessions.pop(session, None)


class _Handler(BaseHTTPRequestHandler):
    server_version = "QuarkSave"
    sys_version = ""

    def log_message(self, format, *args):
        # The request target and some HTTP parsing errors can contain credentials.
        pass

    def _send(self, status, body, content_type, cookie=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, data, cookie=None):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", cookie)

    def send_error(self, code, message=None, explain=None):
        self._json(code, {"error": HTTPStatus(code).phrase})

    def _session(self):
        try:
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return ""
        entry = cookies.get("qas_lite")
        return entry.value if entry else ""

    def _local(self):
        hosts = self.headers.get_all("Host", [])
        if len(hosts) == 1 and _LOCAL_AUTHORITY.fullmatch(hosts[0]):
            return True
        self._json(403, {"error": "请通过本机地址打开管理页。"})
        return False

    def do_GET(self):
        if not self._local():
            return
        try:
            if self.path in _ASSETS:
                filename, content_type = _ASSETS[self.path]
                self._send(200, (_STATIC / filename).read_bytes(), content_type)
                return
            csrf = self.server.accounts.csrf_for(self._session())
            if self.path == "/":
                filename = "index.html" if csrf else "login.html"
                self._send(200, (_STATIC / filename).read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/state":
                if not csrf:
                    self._json(401, {"error": "请先登录。"})
                    return
                data = _public_state(self.server.service.snapshot())
                self._json(200, {**data, "csrf": csrf})
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            self._json(500, {"error": "读取订阅数据失败，请稍后重试。"})

    def _payload(self):
        if self.headers.get_content_type() != "application/json":
            self._json(415, {"error": "请求格式应为 JSON。"})
            return None
        lengths = self.headers.get_all("Content-Length", [])
        if (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,12}", lengths[0])
                or self.headers.get("Transfer-Encoding")):
            self.send_error(400)
            return None
        size = int(lengths[0])
        if size > 65536:
            self.send_error(413)
            return None
        try:
            body = self.rfile.read(size)
            data = json.loads(body.decode("utf-8"))
            if len(body) == size and isinstance(data, dict):
                return data
        except (ValueError, RecursionError):
            pass
        self.send_error(400)
        return None

    def do_POST(self):
        if not self._local():
            return
        origins = self.headers.get_all("Origin", [])
        if origins != ["http://" + self.headers["Host"]]:
            self._json(403, {"error": "请求来源无效，请重新打开管理页。"})
            return
        session = self._session()
        if self.path != "/api/login":
            csrf = self.server.accounts.csrf_for(session)
            if not csrf:
                self._json(401, {"error": "登录已过期，请重新登录。"})
                return
            token = self.headers.get("X-CSRF-Token", "")
            if not hmac.compare_digest(csrf.encode(), token.encode()):
                self._json(403, {"error": "请刷新页面后重试。"})
                return
        data = self._payload()
        if data is None:
            return
        if self.path == "/api/login":
            username, password = data.get("username", ""), data.get("password", "")
            if not isinstance(username, str) or not isinstance(password, str):
                self.send_error(400)
                return
            try:
                status, new_session, csrf = self.server.accounts.login(username, password)
            except UnicodeError:
                self.send_error(400)
                return
            if status == 429:
                self._json(429, {"error": "尝试过于频繁，请在一分钟后重试。"})
            elif status == 401:
                self._json(401, {"error": "账号或密码有误。"})
            else:
                self._json(200, {"csrf": csrf}, "qas_lite=" + new_session + "; HttpOnly; SameSite=Strict; Path=/")
            return
        try:
            service = self.server.service
            if self.path == "/api/task":
                service.save_task(_selected(data, _TASK))
            elif self.path == "/api/settings":
                service.save_settings(_selected(data, _SETTINGS))
            elif self.path == "/api/check-cookie":
                self._json(200, {"status": service.check_cookie()})
                return
            elif self.path in ("/api/run", "/api/delete"):
                task_id = data.get("id")
                if not isinstance(task_id, str) or not task_id:
                    self.send_error(400)
                    return
                if self.path == "/api/delete":
                    service.delete_task(task_id)
                elif service.run_now(task_id) is False:
                    self._json(409, {"error": "任务未加入队列，请检查任务是否正在运行或调度是否启用。"})
                    return
            elif self.path == "/api/logout":
                self.server.accounts.logout(session)
                self._json(200, {}, "qas_lite=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
                return
            else:
                self.send_error(404)
                return
        except UserError as error:
            self._json(400, {"error": str(error)})
            return
        except (ValueError, TypeError):
            self._json(400, {"error": "设置无效，请检查填写的内容。"})
            return
        except KeyError:
            self._json(404, {"error": "找不到这个订阅，请刷新页面。"})
            return
        except Exception:
            self._json(500, {"error": "操作失败，请检查服务状态后重试。"})
            return
        self._json(200, {"ok": True})


def make_server(host, port, service, username, password):
    accounts = _Accounts(username, password)
    server = _LocalServer((host, port), _Handler)
    server.accounts = accounts
    server.service = service
    return server
