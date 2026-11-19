import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from lite.scheduler import Scheduler, validate_cron, validate_schedule, validate_window


def when(day, minute, hour=20):
    return datetime(2026, 11, day, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


class Failure(Exception):
    def __init__(self, message="夸克请求超时", retryable=True):
        super().__init__(message)
        self.retryable = retryable


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "jobs.sqlite"
        self.now = when(18, 0)
        self.task = dict(id="a", name="测试", enabled=True, weekdays=[3], enddate="2026-11-18")
        self.cfg = dict(cookie="test", tasks=[self.task], timezone="Asia/Shanghai",
                        crontab="0,1,2,3,4,5,6,7,8,9,10 20 * * *")
        self.run_task = Mock(return_value={"saved": 0, "skipped": 4, "ignored": 0})
        self.s = self.make()

    def make(self, enabled=True):
        s = Scheduler(self.path, lambda: self.cfg, self.run_task, enabled=enabled,
                      clock=lambda: self.now)
        self.addCleanup(s.stop)
        return s

    def tick(self, at):
        self.now = at
        self.s.tick()

    def test_active_window_uses_local_weekday_and_inclusive_deadline(self):
        self.tick(when(18, 59, 19))
        self.assertEqual(self.run_task.call_count, 0)
        for minute in range(11):
            self.tick(when(18, minute))
        self.tick(when(18, 10))
        self.tick(when(18, 11))
        self.tick(when(19, 0))
        self.assertEqual(self.run_task.call_count, 11)
        self.assertEqual(len(self.s.status()["alerts"]), 1)
        self.assertEqual(self.s.status()["alerts"][0]["kind"], "no_update")
        self.s.stop()
        self.s = self.make()
        self.tick(when(18, 10))
        self.assertEqual(self.run_task.call_count, 11)

    def test_manual_save_earlier_on_update_day_suppresses_empty_window_alert(self):
        self.now = when(18, 0, 10)
        self.run_task.return_value = {"saved": 1}
        self.assertTrue(self.s.trigger("a"))
        self.s.tick()
        self.run_task.return_value = {"saved": 0}
        self.tick(when(18, 10))
        self.assertEqual(self.s.status()["alerts"], [])

    def test_unresolved_alert_visible_among_recently_resolved_alerts(self):
        with self.s._db:
            self.s._alert("a", "active", "failure", "", self.now, "链接失效")
            for i in range(110):
                self.s._alert(str(i), "old", "failure", "", self.now+1, "链接失效")
            self.s._db.execute("UPDATE alerts SET resolved=1 WHERE task_id!='a'")
        self.assertEqual(self.s.status()["alerts"][0]["task_id"], "a")

    def test_window_override_crosses_hour_and_sends_nothing_after_save(self):
        self.cfg["window"] = {"start": "19:57", "end": "20:03", "interval_minutes": 3}
        for hour, minute in [(19,57), (19,58), (20,0), (20,1)]:
            self.tick(when(18, minute, hour))
        self.run_task.return_value = {"saved": 2}
        self.tick(when(18, 3))
        self.assertEqual(self.run_task.call_count, 3)
        self.assertEqual(self.s.status()["alerts"], [])
        self.assertEqual(self.s.status()["runs"][0]["status"], "saved")

    def test_partial_transfer_success_survives_failed_attempt_and_empty_retry(self):
        def partial(cookie, task, *, checkpoint):
            checkpoint({"names": ["one"]})
            checkpoint.confirmed(1)
            raise Failure()
        self.run_task.side_effect = partial
        self.tick(when(18, 9))
        self.assertEqual(self.s.status()["runs"][0]["saved"], 1)
        self.run_task.side_effect = None
        self.tick(when(18, 10))
        self.assertFalse(self.s.status()["alerts"])

    def test_confirmed_counts_are_not_added_twice(self):
        def success(cookie, task, *, checkpoint):
            checkpoint({"names": ["one"]})
            checkpoint.confirmed(1)
            return {"saved": 1}
        self.run_task.side_effect = success
        self.tick(when(18, 10))
        self.assertEqual(self.s.status()["runs"][0]["saved"], 1)
        self.assertEqual(self.s._db.execute("SELECT saved FROM windows").fetchone()[0], 1)

    def test_old_scheduled_job_does_not_run_on_an_unrelated_weekday_after_restart(self):
        self.run_task.side_effect = Failure()
        self.tick(when(18, 9))
        self.s.stop()
        self.s = self.make()
        self.tick(when(19, 15))
        self.assertEqual(self.run_task.call_count, 1)
        self.assertEqual(self.s.status()["queued"], [])
        self.assertEqual(self.s.status()["alerts"][0]["kind"], "failure")
        self.assertEqual(self.s.status()["latest"]["a"]["status"], "failed")

    def test_ineligible_task_never_called_or_reported_as_empty(self):
        self.task["weekdays"] = []
        self.tick(when(18, 10))
        self.task.update(weekdays=[4], enddate="2026-11-18")
        self.tick(when(19, 10))
        self.task.update(enabled=False, enddate="")
        self.tick(when(26, 10))
        self.assertEqual(self.run_task.call_count, 0)
        self.assertEqual(self.s.status()["alerts"], [])

    def test_manual_deduplicates_and_staging_never_runs(self):
        self.now = when(19, 34)
        self.assertTrue(self.s.trigger("a"))
        self.assertFalse(self.s.trigger("a"))
        self.assertFalse(self.s.trigger("not-found"))
        self.s.tick()
        self.assertEqual(self.run_task.call_count, 1)
        self.s.stop()
        self.s = self.make(enabled=False)
        self.assertFalse(self.s.trigger("a"))
        self.tick(when(18, 0))
        self.assertEqual(self.run_task.call_count, 1)

    def test_manual_retry_accelerates_an_existing_delayed_job_once(self):
        self.run_task.side_effect = Failure()
        self.tick(when(18, 5))
        self.assertTrue(self.s.trigger("a"))
        self.assertFalse(self.s.trigger("a"))
        self.run_task.side_effect = None
        self.s.tick()
        self.assertEqual(self.run_task.call_count, 2)
        self.assertEqual(self.s.status()["runs"][0]["attempt"], 2)
        self.assertEqual(self.s.status()["queued"], [])

    def test_interrupted_attempt_resumes_with_atomic_checkpoint(self):
        def crash(cookie, task, *, checkpoint):
            checkpoint({"names":["two"]})
            raise SystemExit
        self.run_task.side_effect = crash
        with self.assertRaises(SystemExit):
            self.tick(when(18, 0))
        self.s.stop()
        self.s = self.make()
        self.assertEqual(self.s.status()["runs"][0]["status"], "interrupted")
        self.run_task.side_effect = None
        self.s.tick()
        self.assertEqual(self.run_task.call_args.args[1]["pending_transfer"], {"names":["two"]})
        self.assertEqual(self.s.status()["runs"][0]["attempt"], 2)

    def test_retry_survives_reopen_and_errors_are_distinct_from_empty(self):
        self.run_task.side_effect = Failure()
        self.tick(when(18, 10))
        self.assertEqual(self.s.status()["runs"][0]["status"], "retry")
        self.s.stop()
        self.s = self.make()
        for at in [self.now+600, self.now+1200, self.now+1800, self.now+2400]:
            self.tick(at)
        status = self.s.status()
        self.assertEqual(self.run_task.call_count, 3)
        self.assertEqual([a["kind"] for a in status["alerts"]], ["failure"])
        self.assertEqual(status["runs"][0]["status"], "failed")
        self.assertEqual(status["queued"], [])

    def test_ambiguous_submission_reconciles_after_grace_across_midnight_and_restart(self):
        self.cfg["window"] = {"start":"23:59", "end":"23:59", "interval_minutes":1}
        submitted = when(18,59,23)
        def lose_then_confirm(cookie, task, *, checkpoint):
            pending = task.get("pending_transfer")
            if not pending:
                checkpoint({"names":["new"], "submitted_at":submitted, "checks":0, "task_id":None})
                raise Failure()
            if self.now - submitted < 600 or not pending["checks"]:
                checkpoint({**pending, "checks":pending["checks"] + 1})
                raise Failure()
            checkpoint.confirmed(1)
            return {"saved":1}
        self.run_task.side_effect = lose_then_confirm
        self.tick(submitted)
        self.tick(submitted+60)
        self.assertEqual(self.run_task.call_count, 2)
        self.s.stop()
        self.s = self.make()
        self.tick(submitted+599)
        self.assertEqual(self.run_task.call_count, 2)
        self.tick(submitted+600)
        self.assertEqual(self.s.status()["runs"][0]["status"], "saved")
        self.assertEqual(self.s.status()["pending_ids"], [])
        self.assertEqual(self.s.status()["alerts"], [])

    def test_ambiguous_result_on_last_regular_attempt_gets_bounded_extra_probes(self):
        base = self.now = when(18,10)
        def uncertain(cookie, task, *, checkpoint):
            if self.run_task.call_count >= 3 and not task.get("pending_transfer"):
                checkpoint({"names":["new"], "submitted_at":self.now, "checks":0, "task_id":None})
            raise Failure()
        self.run_task.side_effect = uncertain
        self.s.tick()
        self.tick(base+60)
        self.tick(base+240)
        self.assertEqual(self.s.status()["latest"]["a"]["status"], "retry")
        for i in range(1, 7):
            self.tick(base+240+600*i)
        self.assertEqual(self.run_task.call_count, 5)
        self.assertEqual(self.s.status()["runs"][0]["status"], "failed")
        self.assertEqual([a["kind"] for a in self.s.status()["alerts"]], ["failure"])

    def test_definite_failure_dedupes_alert_and_recovery_closes_incident(self):
        self.run_task.side_effect = Failure("分享失效", False)
        self.tick(when(18, 0))
        self.tick(when(18, 1))
        self.assertEqual(self.run_task.call_count, 2)
        self.assertEqual(self.s.status()["alerts"][0]["count"], 2)
        self.run_task.side_effect = None
        self.tick(when(18, 2))
        self.assertTrue(self.s.status()["alerts"][0]["resolved"])

    def test_checkpoint_is_committed_before_callback_returns_and_survives_edit(self):
        pending = {"batch": ["one"], "job_id":"fake"}
        self.task["dest_path"] = "/old"
        def lost(cookie, task, *, checkpoint):
            checkpoint(pending)
            raise Failure()
        self.run_task.side_effect = lost
        self.tick(when(18, 0))
        self.s.stop()
        self.s = self.make()
        self.assertEqual(self.s.status()["pending_ids"], ["a"])
        self.task["dest_path"] = "/new"
        def restored(cookie, task, *, checkpoint):
            self.assertEqual(task["pending_transfer"], pending)
            self.assertEqual(task["dest_path"], "/new")
            checkpoint(None)
            return {"saved": 1}
        self.run_task.side_effect = restored
        self.tick(when(18, 5))
        self.assertEqual(self.s.status()["runs"][0]["status"], "saved")
        self.run_task.side_effect = None
        self.tick(when(18, 6))
        self.assertEqual(self.s.status()["pending_ids"], [])
        self.assertEqual(self.run_task.call_args.args[1]["dest_path"], "/new")
        self.assertFalse(self.run_task.call_args.args[1].get("pending_transfer"))

    def test_delayed_worker_can_finalize_window_after_last_slot(self):
        self.tick(when(18, 8))
        self.s.stop()
        self.s = self.make()
        self.tick(when(18, 30))
        self.assertEqual([a["kind"] for a in self.s.status()["alerts"]], ["no_update"])

    def test_running_job_never_overlaps_manual_trigger(self):
        entered, release = threading.Event(), threading.Event()
        def blocked(*args, **kwargs):
            entered.set()
            release.wait(3)
            return {"saved": 1}
        self.run_task.side_effect = blocked
        self.s.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertFalse(self.s.trigger("a"))
            self.assertEqual(self.s.status()["running"], "a")
            self.assertTrue(self.s.config_lock.acquire(timeout=0.2))
            self.s.config_lock.release()
            self.assertFalse(self.s.stop(timeout=0))
        finally:
            release.set()
            self.s.stop()
        self.assertEqual(self.run_task.call_count, 1)

    def test_latest_result_survives_history_limits_and_cleanup(self):
        self.task["weekdays"] = []
        self.cfg["tasks"].append(dict(self.task, id="b", name="周末"))
        self.assertTrue(self.s.trigger("b"))
        self.s.tick()
        # Simulate a long history while keeping verification fast.
        with self.s._db:
            self.s._db.executemany("INSERT INTO runs(task_id,status) VALUES('a','empty')",
                                   [()] * 4050)
        self.assertTrue(self.s.trigger("a"))
        self.s.tick()
        state = self.s.status()
        self.assertNotIn("b", [row["task_id"] for row in state["runs"]])
        self.assertEqual(state["latest"]["b"]["status"], "empty")
        self.assertEqual(state["latest"]["a"]["id"], state["runs"][0]["id"])

    def test_validation(self):
        validate_cron("*/5 8-11,20 * jan-dec mon-fri")
        for bad in ["* * *", "*/0 * * * *", "99 * * * *", "* * * * 7"]:
            with self.assertRaises(ValueError):
                validate_cron(bad)
        for bad in [dict(start="25:00",end="26:00",interval_minutes=1),
                    dict(start="23:00",end="01:00",interval_minutes=1),
                    dict(start="01:00",end="02:00",interval_minutes=0)]:
            with self.assertRaises(ValueError):
                validate_window(bad)
        with self.assertRaises(ValueError):
            validate_schedule(dict(weekdays=[0]))
