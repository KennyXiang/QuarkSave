"""Quark web-drive transfer client for the lightweight scheduler (standard library)."""
import http.client
import json
import posixpath
import re
import time
import unicodedata
from urllib import error, parse, request


VIDEO_EXTENSIONS = frozenset(
    ".mkv .mp4 .m4v .mov .avi .ts .m2ts .mts .webm .mpg .mpeg .wmv .flv .rm .rmvb .m2v .vob .ogv .3gp .asf".split()
)
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_ENTRIES = 10_000
MAX_SOURCE_BYTES = 8 * 1024 * 1024
RECONCILE_SECONDS = 600
API_ROOT = "https://drive-pc.quark.cn/1/clouddrive/"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/112.0.5615.165 "
              "Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch")


class TransferError(Exception):
    def __init__(self, message, retryable=False, *, rejected=False):
        super().__init__(message)
        self.retryable = retryable
        # Explicit rejection of a write before it was accepted by the service.
        self.rejected = rejected


class _InactiveJob(TransferError):
    """The old job failed or Quark no longer has a record of it."""


def parse_share(url):
    try:
        parts = parse.urlsplit(url.strip())
        match = re.fullmatch(r"/s/([A-Za-z0-9_-]+)/?", parts.path)
        if parts.scheme not in ("https", "http") or parts.netloc.lower() != "pan.quark.cn" or not match:
            raise ValueError
        fragment, _, frag_query = parts.fragment.partition("?")
        params = {**parse.parse_qs(frag_query), **parse.parse_qs(parts.query)}
        folder = params.get("pdir_fid", ["0"])[0]
        if fragment.rstrip("/") not in ("", "/list/share"):
            segments = fragment.rstrip("/").split("/")
            if segments[:3] != ["", "list", "share"]:
                raise ValueError
            for segment in segments[3:]:
                anchor = re.fullmatch(r"([a-zA-Z0-9]{32})(?:-.*)?", parse.unquote(segment))
                if not anchor:
                    raise ValueError
                folder = anchor[1]
        if folder != "0" and not re.fullmatch(r"[a-zA-Z0-9]{32}", folder):
            raise ValueError
        return match[1], params.get("pwd", [""])[0], folder
    except (AttributeError, TypeError, ValueError):
        raise TransferError("夸克分享地址或子目录无效，请重新复制链接。") from None


_CN_DIGITS = dict(zip("零一二三四五六七八九", range(10)), 〇=0, 两=2, 兩=2)
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_QUALITY_NUMBERS = {144, 240, 264, 265, 360, 480, 540, 576, 720, 1080, 1280, 1440, 1920, 2160, 3840, 4320, 7680}


def episode_number(filename):
    stem = unicodedata.normalize("NFKC", posixpath.splitext(filename)[0])
    marked = re.search(r"第\s*([0-9]{1,5}|[零〇一二两兩三四五六七八九十百千]+)\s*[集话話回]", stem)
    if marked:
        value = marked[1]
        if value.isascii():
            return int(value)
        if all(char in _CN_DIGITS for char in value):
            return int("".join(str(_CN_DIGITS[char]) for char in value))
        total, digit = 0, 0
        for char in value:
            if char in _CN_UNITS:
                total += (digit or 1) * _CN_UNITS[char]
                digit = 0
            else:
                digit = _CN_DIGITS[char]
        return total + digit
    marked = re.search(
        r"(?:S[0-9]{1,2}[ ._-]*E|(?<![A-Za-z0-9])[0-9]{1,2}x|(?<![A-Za-z])(?:EPISODE|EP|E))[ ._-]*([0-9]{1,5})(?![0-9])",
        stem, re.I,
    )
    if marked:
        return int(marked[1])

    # Strip dates before testing unmarked release-group and leading-number formats.
    stem = re.sub(r"(?<![0-9])(?:19|20)[0-9]{2}[-.年/][01]?[0-9][-.月/][0-3]?[0-9]日?", " ", stem)
    leading = re.match(r"^\s*([0-9]{1,5})(?:v[0-9]+)?(?![A-Za-z0-9])", stem, re.I)
    if leading and not 1900 <= int(leading[1]) <= 2099:
        return int(leading[1])
    patterns = (
        r"[\[【(]\s*([0-9]{1,4})(?:v[0-9]+)?(?:\s*END)?\s*[\]】)]",
        r"(?:^|\s)-\s*([0-9]{1,4})(?:v[0-9]+)?(?=$|[ ._\[【(])",
        r"(?:\s|_)\s*([0-9]{1,4})(?:v[0-9]+)?(?=$|[\s\[【(])",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, stem, re.I):
            number = int(match[1])
            if number not in _QUALITY_NUMBERS and not 1900 <= number <= 2099:
                return number
    return None


_THROTTLED = re.compile(r"频繁|限流|稍后重试|too many requests", re.I)


def _api_error(status, code=None, message="", *, endpoint=""):
    throttled = status == 429 or bool(_THROTTLED.search(message))
    transient = throttled or status in (408, 425) or status >= 500
    if throttled:
        reason = "夸克请求受限，请稍后重试"
    elif status == 404 and endpoint in ("share/sharepage/token", "share/sharepage/detail"):
        reason = "夸克分享不存在或已失效，请更新分享链接"
    elif status in (401, 403) or re.search(r"登录|登陆|login|cookie", message, re.I):
        reason = "夸克拒绝访问，请检查 Cookie 与分享权限"
    elif re.search(r"空间|容量|quota", message, re.I):
        reason = "夸克网盘空间或转存额度不足"
    elif re.search(r"分享|提取码|passcode|share", message, re.I):
        reason = "分享或提取码无效，请检查分享链接"
    elif transient:
        reason = "夸克服务暂时不可用"
    else:
        reason = "夸克拒绝了请求，请检查分享、提取码和网盘目录"
    suffix = f"，代码 {code}" if isinstance(code, int) else ""
    return TransferError(f"{reason}（HTTP {status}{suffix}）。", retryable=transient,
                         rejected=not (status == 408 or status >= 500))


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_payload(response):
    raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise TransferError("夸克响应超过单次读取上限。")
    return json.loads(raw)


_LOGIN_REJECTION = re.compile(
    r"未登[录陆]|请(?:先|重新)?登[录陆]|(?:登[录陆](?:状态|态)?|cookie)(?:已|已经)?(?:失效|过期|无效)"
    r"|\b(?:not (?:logged in|login)|login required|require login|(?:session|cookie) (?:expired|invalid))\b", re.I,
)


class QuarkClient:
    def __init__(self, cookie):
        if not isinstance(cookie, str) or not cookie.strip() or re.search(r"[\r\n]", cookie):
            raise TransferError("请设置有效的夸克网页 Cookie。")
        self.cookie = cookie.strip()
        self.opener = request.build_opener(_NoRedirect())

    def _open(self, method, endpoint, query, body=None):
        params = {"pr": "ucpro", "fr": "pc", **(query or {})}
        url = API_ROOT + endpoint + "?" + parse.urlencode(params)
        req = request.Request(url, method=method,
                              data=json.dumps(body).encode() if body is not None else None,
                              headers={"Cookie": self.cookie, "User-Agent": USER_AGENT,
                                       "Content-Type": "application/json", "Referer": "https://pan.quark.cn/"})
        return self.opener.open(req, timeout=20)

    def _request(self, method, endpoint, query=None, body=None):
        try:
            with self._open(method, endpoint, query, body) as response:
                payload = _read_payload(response)
        except error.HTTPError as exc:
            exc.close()
            if endpoint == "task" and exc.code == 404:
                raise _InactiveJob("夸克已无此任务记录。", retryable=True) from None
            raise _api_error(exc.code, endpoint=endpoint) from None
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if isinstance(exc, UnicodeEncodeError):
                raise TransferError("Cookie 包含无效字符，请重新复制。", rejected=True) from None
            raise TransferError("未收到夸克的完整响应，请稍后重试。", retryable=True) from None
        if not isinstance(payload, dict) or "code" not in payload:
            raise TransferError("夸克返回了无法识别的响应。", retryable=True)
        try:
            status = int(payload.get("status", 200))
            code = int(payload["code"])
        except (TypeError, ValueError):
            raise TransferError("夸克返回了无法识别的状态码。", retryable=True) from None
        if not 200 <= status < 300 or code != 0:
            message = str(payload.get("message", ""))
            if endpoint == "task" and (status == 404 or re.search(r"任务不存在|task (?:not found|does not exist)", message, re.I)):
                raise _InactiveJob("夸克已无此任务记录。", retryable=True)
            raise _api_error(status, code, message, endpoint=endpoint)
        return payload

    @staticmethod
    def _field(payload, field):
        data = payload.get("data")
        value = data.get(field) if isinstance(data, dict) else None
        if not isinstance(value, (str, int)) or value == "":
            raise TransferError("夸克响应缺少必要的字段。", retryable=True)
        return str(value)

    def token(self, share_id, password):
        response = self._request("POST", "share/sharepage/token", body={"pwd_id": share_id, "passcode": password})
        return self._field(response, "stoken")

    def check_cookie(self):
        """Check private-drive access using only the first root-directory entry."""
        try:
            try:
                response = self._open("GET", "file/sort", {"pdir_fid": "0", "_page": 1, "_size": 1})
            except error.HTTPError as exc:
                response = exc
            with response:
                http_status = response.status
                if http_status == 401:
                    return "invalid"
                if http_status not in (200, 400, 403):
                    return "unknown"
                payload = _read_payload(response)
        except (OSError, http.client.HTTPException, ValueError, TransferError, RecursionError):
            return "unknown"

        if not isinstance(payload, dict):
            return "unknown"
        status = str(payload.get("status", http_status))
        if status == "401":
            return "invalid"
        if http_status == 200 and status == "200" and str(payload.get("code")) == "0":
            data = payload.get("data")
            rows = data.get("list") if isinstance(data, dict) else None
            if isinstance(rows, list) and all(isinstance(row, dict) and row.get("fid") for row in rows):
                return "valid"
            return "unknown"
        message = payload.get("message")
        if status not in ("200", "400", "403") or not isinstance(message, str) or _THROTTLED.search(message):
            return "unknown"
        if _LOGIN_REJECTION.search(message):
            return "invalid"
        return "unknown"

    def _pages(self, endpoint, query):
        page, files, seen, field_bytes = 1, [], set(), 0
        while True:
            response = self._request("GET", endpoint, {**query, "_page": page, "_size": 50,
                                     "_fetch_total": 1, "_sort": "file_type:asc,updated_at:desc"})
            data = response.get("data")
            entries = data.get("list") if isinstance(data, dict) else None
            metadata = response.get("metadata") or {}
            total = metadata.get("_total") if isinstance(metadata, dict) else None
            if not isinstance(entries, list):
                raise TransferError("夸克目录列表不完整。", retryable=True)
            for entry in entries:
                if not isinstance(entry, dict) or not entry.get("fid") or not entry.get("file_name"):
                    raise TransferError("夸克目录项缺少文件信息。", retryable=True)
                fid = str(entry["fid"])
                if fid in seen:
                    raise TransferError("读取期间夸克目录内容发生变化，请重试。", retryable=True)
                seen.add(fid)
                # Drop unused preview URLs and metadata before retaining a paginated list.
                row = {"fid": fid, "file_name": entry["file_name"], "dir": bool(entry.get("dir")),
                       "share_fid_token": entry.get("share_fid_token", "")}
                field_bytes += sum(len(str(v).encode("utf-8")) for v in row.values())
                if field_bytes > MAX_SOURCE_BYTES or len(seen) > MAX_ENTRIES:
                    raise TransferError("单个目录超过轻量服务的读取上限，请缩小目录范围。")
                files.append(row)
            if total is not None:
                try:
                    total = int(total)
                except (TypeError, ValueError):
                    raise TransferError("夸克目录文件数无效。", retryable=True) from None
                if total > MAX_ENTRIES:
                    raise TransferError("单个目录超过轻量服务的文件数上限，请缩小目录范围。")
                if len(files) >= total:
                    return files
                if not entries:
                    # Quark can include inaccessible items in a public share's total.
                    if endpoint == "share/sharepage/detail":
                        return files
                    raise TransferError("夸克目标目录分页不完整，请重试。", retryable=True)
            elif not entries:
                return files
            page += 1

    def shared_files(self, share_id, token, parent):
        return self._pages("share/sharepage/detail", {"pwd_id": share_id, "stoken": token, "pdir_fid": parent,
                           "force": 0, "_fetch_banner": 0, "_fetch_share": 0, "ver": 2, "fetch_share_full_path": 0})

    def files(self, parent):
        return self._pages("file/sort", {"pdir_fid": parent, "uc_param_str": "", "_fetch_sub_dirs": 0,
                           "_fetch_full_path": 0, "fetch_all_file": 1, "fetch_risk_file_name": 1})

    def destination(self, path):
        if path == "/":
            return "0"
        response = self._request("POST", "file/info/path_list", body={"file_path": [path], "namespace": "0"})
        items = response.get("data")
        if not isinstance(items, list):
            raise TransferError("无法确认夸克目标目录。", retryable=True)
        if not items:
            return None
        for entry in items:
            if isinstance(entry, dict) and entry.get("file_path") == path and entry.get("fid"):
                if entry.get("dir") is False:
                    raise TransferError("目标路径指向一个文件，请选择目录。")
                return str(entry["fid"])
        raise TransferError("夸克返回的目标目录与请求不符。", retryable=True)

    def mkdir(self, path):
        response = self._request("POST", "file", {"uc_param_str": ""}, {
            "pdir_fid": "0", "file_name": "", "dir_path": path, "dir_init_lock": False,
        })
        return self._field(response, "fid")

    def save(self, share_id, token, destination, batch):
        response = self._request("POST", "share/sharepage/save", {
            "uc_param_str": "", "app": "clouddrive", "__dt": 60000, "__t": time.time(),
        }, {"pwd_id": share_id, "stoken": token, "pdir_fid": "0", "scene": "link",
            "to_pdir_fid": destination, "fid_list": [item["fid"] for item in batch],
            "fid_token_list": [item["share_fid_token"] for item in batch]})
        return self._field(response, "task_id")

    def wait(self, job):
        for index in range(12):
            response = self._request("GET", "task", {"task_id": job, "retry_index": index, "uc_param_str": "",
                                     "__dt": 60000, "__t": time.time()})
            status = self._field(response, "status")
            if status == "2":
                return
            if status in ("-1", "3", "failed"):
                raise _InactiveJob("夸克转存任务失败，将重新核对已保存的文件。", retryable=True)
            if status not in ("0", "1"):
                raise TransferError("夸克任务状态异常，稍后将核对目标目录。", retryable=True)
            if index < 11:
                time.sleep(1)
        raise TransferError("夸克仍在处理，稍后继续核对同一笔转存。", retryable=True)


def _source_files(client, share_id, token, root, recursive):
    folders = [root]
    visited = set()
    entry_count = 0
    source_bytes = 0
    while folders:
        parent = folders.pop()
        if parent in visited:
            continue
        visited.add(parent)
        entries = client.shared_files(share_id, token, parent)
        entry_count += len(entries)
        source_bytes += sum(len(str(entry.get(field, "")).encode("utf-8")) for entry in entries
                            for field in ("fid", "file_name", "share_fid_token"))
        if entry_count > MAX_ENTRIES or source_bytes > MAX_SOURCE_BYTES:
            raise TransferError("分享超过轻量服务的扫描上限，请选择更具体的分享子目录。")
        unwrap = parent == root and len(entries) == 1
        for entry in entries:
            if entry.get("dir"):
                if recursive or unwrap:
                    folders.append(str(entry["fid"]))
            else:
                yield entry


def _present_names(client, dest):
    return {item["file_name"] for item in client.files(dest) if not item.get("dir")}


def _confirm(client, pending, checkpoint):
    names = set(pending["names"])
    dest = pending["dest_fid"]
    found = names & _present_names(client, dest)
    settled = pending.get("settled", False)
    if found != names and pending["task_id"] and not settled:
        try:
            client.wait(pending["task_id"])
        except _InactiveJob:
            settled = True
        else:
            settled = True
            found = names & _present_names(client, dest)
        # Transient read errors or a job still running leave its task ID intact.
    if found != names:
        now = time.time()
        submitted = pending.get("submitted_at", now)
        checks = pending.get("checks", 0) + 1
        if checks < 2 or now - submitted < RECONCILE_SECONDS:
            checkpoint({**pending, "checks": checks, "submitted_at": submitted, "settled": settled})
            raise TransferError("转存结果尚未确认，将核对目标目录；两次核对且满十分钟后补存缺失文件。", retryable=True)
    # This also allows a fresh source scan after the service lost the submission.
    confirmed = getattr(checkpoint, "confirmed", None)
    if confirmed is None:
        checkpoint(None)
    else:
        confirmed(len(found))
    return found


def run_task(cookie, task, *, checkpoint=None, client=None, dry_run=False):
    """Scan one share. A durable synchronous checkpoint is required for crash-safe writes."""
    client = client if client is not None else QuarkClient(cookie)
    if checkpoint is None:
        # Also supports a caller keeping the task dict in memory between invocations.
        def checkpoint(pending):
            task["pending_transfer"] = pending

    counts = {"saved": 0, "skipped": 0, "ignored": 0, "would_save": 0}
    pending = task.get("pending_transfer")
    recovered = set()
    if pending and not dry_run:
        recovered = _confirm(client, pending, checkpoint)
        counts["saved"] = len(recovered)

    share_id, link_password, root = parse_share(task.get("share_url", ""))
    path = task.get("dest_path")
    if not isinstance(path, str) or not path.startswith("/") or set(path.split("/")) & {".", ".."}:
        raise TransferError("目标目录须为绝对路径，例如 /动漫/片名。")
    path = "/" + "/".join(part for part in path.split("/") if part)
    start = task.get("start_episode", 1)
    if type(start) is not int or start < 0:
        raise TransferError("起始集数须为大于或等于零的整数。")
    token = client.token(share_id, task.get("password") or link_password)
    dest = client.destination(path)
    if pending and pending["dest_fid"] != dest:
        recovered.clear()
    ignore_ext = task.get("ignore_extension", False)
    def name_key(name):
        return posixpath.splitext(name)[0] if ignore_ext else name

    existing = client.files(dest) if dest is not None else []
    present = {
        name_key(entry["file_name"]) for entry in existing
        if not entry.get("dir") and posixpath.splitext(entry["file_name"])[1].lower() in VIDEO_EXTENSIONS
    }
    directories = {entry["file_name"] for entry in existing if entry.get("dir")}
    selected = {}
    for item in _source_files(client, share_id, token, root, task.get("recursive", False)):
        name = item["file_name"]
        if posixpath.splitext(name)[1].lower() not in VIDEO_EXTENSIONS or (start and (episode_number(name) or 0) < start):
            counts["ignored"] += 1
            continue
        key = name_key(name)
        if key in present:
            if name not in recovered:
                counts["skipped"] += 1
            continue
        if name in directories or (key in selected and selected[key]["fid"] != item["fid"]):
            raise TransferError("同名文件或目录发生冲突，请将任务指向更具体的分享子目录或目标目录。")
        if not item.get("share_fid_token"):
            raise TransferError("夸克未返回视频的转存凭据。", retryable=True)
        selected[key] = item

    if dry_run:
        counts["would_save"] = len(selected)
        return counts
    if not selected:
        return counts
    if dest is None:
        dest = client.mkdir(path)
    files = list(selected.values())
    for offset in range(0, len(files), 100):
        batch = files[offset:offset + 100]
        pending = {"dest_fid": dest, "names": [item["file_name"] for item in batch], "task_id": None,
                   "submitted_at": time.time(), "checks": 0}
        checkpoint(pending)
        try:
            job = client.save(share_id, token, dest, batch)
        except TransferError as exc:
            if exc.rejected:
                checkpoint(None)
            raise
        pending = {**pending, "task_id": job}
        checkpoint(pending)
        counts["saved"] += len(_confirm(client, pending, checkpoint))
    return counts
