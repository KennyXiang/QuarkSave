import json
import unittest
from io import BytesIO
from unittest.mock import Mock, patch
from urllib import parse
from urllib.error import HTTPError, URLError

from lite.transfer import QuarkClient, TransferError, episode_number, parse_share, run_task


TASK = {"share_url": "https://pan.quark.cn/s/abc?pwd=1234", "dest_path": "/动漫/测试",
        "start_episode": 12}


def item(fid, name, directory=False):
    return {"fid": fid, "file_name": name, "dir": directory, "share_fid_token": "t" + fid}


class FakeQuark:
    def __init__(self, sources, present=(), dest="dest"):
        self.sources, self.present, self.dest = sources, list(present), dest
        self.created, self.saves, self.polled = [], [], []
        self.pending_names = []

    def token(self, share_id, password):
        return "stoken"

    def shared_files(self, share_id, token, parent):
        return self.sources[parent]

    def destination(self, path):
        return self.dest

    def mkdir(self, path):
        self.created.append(path)
        self.dest = "created"
        return self.dest

    def files(self, parent):
        return [item(str(i), n) for i, n in enumerate(self.present)]

    def save(self, share_id, token, destination, batch):
        self.saves.append([entry["fid"] for entry in batch])
        self.pending_names = [entry["file_name"] for entry in batch]
        return "job"

    def wait(self, job):
        self.polled.append(job)
        self.present.extend(self.pending_names)


class TestFilenames(unittest.TestCase):
    def test_anime_episode_forms(self):
        cases = {"150.神印王座.1080P.mp4": 150, "150集 动漫.mkv": 150, "150中文标题.mkv": 150,
                 "第十二話.mkv": 12, "动漫 第0112集.mp4": 112, "006.MP4": 6, "240.mp4": 240,
                 "264.剧名.1080P.mp4": 264, "265 动漫 2160p.mkv": 265, "360集.mkv": 360,
                 "240p 画质.mkv": None, "1920x1080 预告.mp4": None, "1x07 - Title.mkv": 7,
                 "Title.S02E17.2160p.mkv": 17, "Title - EP.09.mp4": 9,
                 "[字幕组] Title - 13v2 [1080p].mkv": 13, "[组] 剧名 [015][4K].mkv": 15,
                 "动漫 2024 [12] HEVC.mkv": 12, "动漫 1080p.mkv": None,
                 "Title [720] [2160] [2024].mp4": None, "Title 1920x1080 x265.mkv": None,
                 "2024-03-08 大预告.mkv": None, "Title.2024.03.08.mkv": None,
                 "Title [10bit] [DDP5.1] [4K].mkv": None}
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(episode_number(name), expected)

    def test_password_and_nested_folder_from_actual_share_link_format(self):
        first, last = "a" * 32, "b" * 32
        self.assertEqual(parse_share(f"https://pan.quark.cn/s/abc?pwd=xY2z#/list/share/{first}-剧集/{last}-第二季"),
                         ("abc", "xY2z", last))
        self.assertEqual(parse_share("https://pan.quark.cn/s/abc"), ("abc", "", "0"))
        for bad in ("https://evil.invalid/s/abc", "https://pan.quark.cn/s/abc#/list/share/not-a-folder"):
            with self.subTest(bad=bad), self.assertRaises(TransferError):
                parse_share(bad)


class TestTransfer(unittest.TestCase):
    def run_transfer(self, client, **fields):
        return run_task("fixture", {**TASK, **fields}, client=client)

    def test_repeats_only_missing_eligible_videos_and_preserves_extension_setting(self):
        api = FakeQuark({"0": [item("1", "S01E11.mkv"), item("2", "S01E12.mkv"),
                               item("3", "S01E13.mkv"), item("4", "S01E13.srt"),
                               item("5", "trailer.1080p.mkv")]}, present=["S01E12.mp4", "S01E13.srt"])
        result = self.run_transfer(api, ignore_extension=True)
        self.assertEqual((result["saved"], result["skipped"], result["ignored"]), (1, 1, 3))
        self.assertEqual(self.run_transfer(api, ignore_extension=True)["skipped"], 2)
        self.assertEqual(api.saves, [["3"]])

    def test_zero_allows_unknown_videos_and_one_shared_wrapper_is_unwrapped(self):
        api = FakeQuark({"0": [item("dir", "Anime", True)],
                         "dir": [item("1", "trailer.mp4"), item("sub", "Extras", True)],
                         "sub": [item("2", "OP.mkv")]})
        self.assertEqual(self.run_transfer(api, start_episode=0)["saved"], 1)
        self.assertEqual(self.run_transfer(api, start_episode=0, recursive=True)["saved"], 1)

    def test_empty_and_dry_runs_create_no_cloud_folders(self):
        api = FakeQuark({"0": [item("1", "S01E12.mkv")]}, dest=None)
        result = run_task("fixture", TASK, client=api, dry_run=True)
        self.assertEqual((result["would_save"], result["saved"]), (1, 0))
        self.assertEqual(self.run_transfer(api, start_episode=15)["saved"], 0)
        self.assertEqual((api.saves, api.created), ([], []))
        self.assertEqual(self.run_transfer(api)["saved"], 1)
        self.assertEqual(api.created, [TASK["dest_path"]])

    def test_persist_intent_before_submit_and_known_job_before_poll(self):
        api = FakeQuark({"0": [item("e", "S01E12.mkv")]})
        saved_states = []
        run_task("fixture", TASK, client=api, checkpoint=saved_states.append)
        self.assertEqual([s and s["task_id"] for s in saved_states], [None, "job", None])
        self.assertEqual(saved_states[0]["names"], ["S01E12.mkv"])

    def test_lost_submit_response_never_causes_automatic_resubmission(self):
        api = FakeQuark({"0": [item("e", "S01E12.mkv")]})
        state = []
        with patch.object(api, "save", side_effect=TransferError("网络异常", retryable=True)):
            with self.assertRaises(TransferError):
                run_task("fixture", TASK, client=api, checkpoint=state.append)
        self.assertIsNone(state[-1]["task_id"])
        with self.assertRaises(TransferError):
            self.run_transfer(api, pending_transfer=state[-1])
        self.assertEqual(api.saves, [])
        api.present.append("S01E12.mkv")
        self.run_transfer(api, pending_transfer=state[-1])
        self.assertEqual(api.saves, [])

    def test_two_probes_and_grace_replan_only_missing_after_lost_response(self):
        api = FakeQuark({"0": [item("a", "E12.mkv"), item("b", "E13.mkv")]}, present=["E12.mkv"])
        task = {**TASK, "pending_transfer": {"names": ["E12.mkv", "E13.mkv"], "dest_fid": "dest",
                                            "task_id": None, "submitted_at": 1000, "checks": 0}}
        with patch("lite.transfer.time.time", return_value=1001), self.assertRaises(TransferError):
            run_task("fixture", task, client=api)
        self.assertFalse(api.saves)
        self.assertEqual(task["pending_transfer"]["checks"], 1)
        with patch("lite.transfer.time.time", return_value=1200), self.assertRaises(TransferError):
            run_task("fixture", task, client=api)
        with patch("lite.transfer.time.time", return_value=1601):
            result = run_task("fixture", task, client=api)
        self.assertEqual(result["saved"], 2)
        self.assertEqual(result["skipped"], 0)
        self.assertEqual(api.saves, [["b"]])
        self.assertIsNone(task["pending_transfer"])

    def test_old_intent_needs_two_actual_observations(self):
        api = FakeQuark({"0": [item("a", "E12.mp4")]})
        task = {**TASK, "pending_transfer": {"names": ["E12.mp4"], "dest_fid": "dest",
                                            "task_id": None, "submitted_at": 3000}}
        with patch("lite.transfer.time.time", return_value=9900), self.assertRaises(TransferError):
            run_task("fixture", task, client=api)
        self.assertFalse(api.saves)
        with patch("lite.transfer.time.time", return_value=9960):
            run_task("fixture", task, client=api)
        self.assertEqual(api.saves, [["a"]])

    def test_active_job_never_reissues_after_grace(self):
        api = FakeQuark({"0": [item("a", "E12.mp4")]})
        pending = {"names": ["E12.mp4"], "dest_fid": "dest", "task_id": "job",
                   "checks": 3, "submitted_at": 10}
        with patch.object(api, "wait", side_effect=TransferError("processing", retryable=True)), self.assertRaises(TransferError):
            self.run_transfer(api, pending_transfer=pending)
        self.assertEqual(api.saves, [])

    def test_terminal_async_failure_can_recover_after_grace(self):
        api = FakeQuark({"0": [item("a", "E12.mp4")]})
        job_api = QuarkClient("fixture")
        task = {**TASK, "pending_transfer": {"names": ["E12.mp4"], "dest_fid": "dest",
                                            "task_id": "failed", "submitted_at": 10}}
        with patch.object(job_api, "_request", return_value={"data": {"status": 3}}), patch.object(api, "wait", job_api.wait):
            with self.assertRaises(TransferError):
                run_task("fixture", task, client=api)
        run_task("fixture", task, client=api)
        self.assertEqual(api.saves, [["a"]])

    def test_resume_known_job_even_if_original_share_later_expires(self):
        api = FakeQuark({})
        api.pending_names = ["E12.mkv"]
        pending = {"names": ["E12.mkv"], "task_id": "job", "dest_fid": "dest"}
        state = []
        with patch.object(api, "token", side_effect=TransferError("分享失效", retryable=False)):
            with self.assertRaises(TransferError):
                run_task("fixture", {**TASK, "pending_transfer": pending}, client=api, checkpoint=state.append)
        self.assertEqual((api.polled, api.saves, state), (["job"], [], [None]))

    def test_duplicate_basename_in_nested_directories_is_reported_before_writing(self):
        api = FakeQuark({"0": [item("d1", "A", True), item("d2", "B", True)],
                         "d1": [item("x", "E12.mkv")], "d2": [item("y", "E12.mkv")]})
        with self.assertRaises(TransferError):
            self.run_transfer(api, recursive=True)
        self.assertFalse(api.saves)

    def test_batches_at_most_100(self):
        api = FakeQuark({"0": [item(str(i), f"E{i}.mp4") for i in range(210)]})
        self.run_transfer(api, start_episode=0)
        self.assertEqual(list(map(len, api.saves)), [100, 100, 10])


class TestAPI(unittest.TestCase):
    def test_cookie_probe_reads_one_private_page_even_when_more_files_exist(self):
        api = QuarkClient("fixture")
        for rows in ([], [item("1", "private")]):
            payload = {"status": 200, "code": 0, "data": {"list": rows}, "metadata": {"_total": 500 if rows else 0}}
            response = BytesIO(json.dumps(payload).encode())
            response.status = 200
            with self.subTest(rows=rows), patch.object(api.opener, "open", return_value=response) as opened:
                self.assertEqual(api.check_cookie(), "valid")
                opened.assert_called_once()
                req = opened.call_args.args[0]
                url = parse.urlsplit(req.full_url)
                self.assertEqual((req.method, url.scheme, url.netloc, url.path),
                                 ("GET", "https", "drive-pc.quark.cn", "/1/clouddrive/file/sort"))
                query = parse.parse_qs(url.query)
                self.assertEqual((query["pdir_fid"], query["_page"], query["_size"]), (["0"], ["1"], ["1"]))
                self.assertEqual(req.get_header("Cookie"), "fixture")
                self.assertIsNone(req.data)

    def test_cookie_probe_classifies_only_confirmed_login_rejections_as_invalid(self):
        api = QuarkClient("fixture")
        cases = [
            (401, None, "invalid"),
            (200, {"status": 401, "code": 3}, "invalid"),
            (200, {"status": 403, "code": 3, "message": "用户未登录"}, "invalid"),
            (403, {"code": 3, "message": "user not login"}, "invalid"),
            (200, {"code": 3, "message": "require login [guest]"}, "invalid"),
            (403, {"code": 3, "message": "access denied"}, "unknown"),
            (403, None, "unknown"),
            (403, {"code": 3, "message": "请求频繁，请重新登录后再试"}, "unknown"),
            (429, {"status": 401, "code": 1}, "unknown"),
            (503, {"code": 1, "message": "user not login"}, "unknown"),
            (200, {"status": 429, "code": 1, "message": "登录请求过于频繁"}, "unknown"),
            (200, {"status": 200, "code": 0, "data": {}}, "unknown"),
            (200, {"status": 200, "code": 0, "data": {"list": [None]}}, "unknown"),
            (200, {"data": {"list": []}}, "unknown"),
            (200, None, "unknown"),
        ]
        for status, payload, expected in cases:
            raw = BytesIO(b"unrecognized response" if payload is None else json.dumps(payload).encode())
            if status == 200:
                raw.status = status
                result = {"return_value": raw}
            else:
                result = {"side_effect": HTTPError("https://drive-pc.quark.cn/", status, "", {}, raw)}
            with self.subTest(status=status, payload=payload), patch.object(api.opener, "open", **result) as opened:
                self.assertEqual(api.check_cookie(), expected)
                opened.assert_called_once()
        with patch.object(api.opener, "open", side_effect=URLError("fixture")):
            self.assertEqual(api.check_cookie(), "unknown")

    def test_share_and_destination_list_request_all_pages(self):
        api = QuarkClient("fixture")
        for source in [True, False]:
            responses = [{"data": {"list": [item("1", "a")]}, "metadata": {"_total": 2}},
                         {"data": {"list": [item("2", "b")]}, "metadata": {"_total": 2}}]
            with patch.object(api, "_request", side_effect=responses) as req:
                files = api.shared_files("pwd", "token", "0") if source else api.files("0")
                self.assertEqual([f["fid"] for f in files], ["1", "2"])
                self.assertEqual([c.args[2]["_page"] for c in req.call_args_list], [1, 2])

    def test_hidden_share_entries_in_total_do_not_block_visible_episodes(self):
        api = QuarkClient("fixture")
        rows = [item(str(i), f"E{i}.mp4") for i in range(19)]
        responses = [{"data": {"list": rows}, "metadata": {"_total": 21}},
                     {"data": {"list": []}, "metadata": {"_total": 21}}]
        with patch.object(api, "_request", side_effect=responses) as request:
            self.assertEqual(len(api.shared_files("id", "token", "0")), 19)
            self.assertEqual(request.call_count, 2)
        with patch.object(api, "_request", side_effect=responses), self.assertRaises(TransferError):
            api.files("dest")

    def test_http_and_api_errors_are_sanitized_and_classified(self):
        from io import BytesIO
        from urllib.error import HTTPError
        api = QuarkClient("cookie-secret")
        for status, transient in [(403, False), (429, True), (503, True)]:
            error = HTTPError("https://private.invalid/?s=secret", status, "secret", {}, BytesIO(b"secret"))
            with patch.object(api.opener, "open", side_effect=error), self.assertRaises(TransferError) as caught:
                api.token("secret", "")
            self.assertEqual(caught.exception.retryable, transient)
            self.assertNotIn("secret", str(caught.exception))
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"status":403,"code":9,"message":"cookie-secret"}'
        with patch.object(api.opener, "open", return_value=response), self.assertRaises(TransferError) as caught:
            api.token("secret", "")
        self.assertFalse(caught.exception.retryable)
        self.assertNotIn("secret", str(caught.exception))

    def test_writes_use_upstream_endpoints_and_payloads(self):
        api = QuarkClient("fixture")
        responses = [{"data": []}, {"data": {"fid": "dest"}}, {"data": {"stoken": "s"}},
                     {"data": {"task_id": "job"}}, {"data": {"status": 2}}]
        with patch.object(api, "_request", side_effect=responses) as req:
            self.assertIsNone(api.destination("/动漫"))
            self.assertEqual(api.mkdir("/动漫"), "dest")
            token = api.token("share", "pass")
            api.wait(api.save("share", token, "dest", [item("abc", "ep12.mkv")]))
        self.assertEqual([c.args[1] for c in req.call_args_list],
                         ["file/info/path_list", "file", "share/sharepage/token", "share/sharepage/save", "task"])
        self.assertEqual(req.call_args_list[3].args[3], {"pwd_id": "share", "stoken": "s",
                         "pdir_fid": "0", "scene": "link", "to_pdir_fid": "dest",
                         "fid_list": ["abc"], "fid_token_list": ["tabc"]})

    def test_response_and_directory_size_limits(self):
        from io import BytesIO
        api = QuarkClient("fixture")
        with patch.object(api.opener, "open", return_value=BytesIO(b" " * 2048)), patch("lite.transfer.MAX_RESPONSE_BYTES", 512):
            with self.assertRaisesRegex(TransferError, "上限"):
                api.token("abc", "")
        with patch.object(api, "_request", return_value={"data": {"list": []}, "metadata": {"_total": 1000000}}):
            with self.assertRaisesRegex(TransferError, "上限"):
                api.files("0")
