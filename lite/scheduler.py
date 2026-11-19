"""Single transfer worker with SQLite-backed jobs, checkpoints and dashboard alerts."""
import fcntl
import json
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from .transfer import RECONCILE_SECONDS

DEFAULT_CRON = "0 8,18,20 * * *"
MAX_ATTEMPTS = 3
RETRY_DELAYS = (60, 180)
MAX_PENDING_ATTEMPTS = MAX_ATTEMPTS + 2


def _number(value, names):
    if value in names:
        return names[value]
    if not re.fullmatch(r"[0-9]+", value):
        raise ValueError("定时表达式含无效值")
    return int(value)


def _field(spec, low, high, names):
    selected = set()
    for part in spec.lower().split(","):
        span, slash, step_spec = part.partition("/")
        step = _number(step_spec, {}) if slash else 1
        if step < 1:
            raise ValueError("定时间隔须大于零")
        if span == "*":
            start, end = low, high
        else:
            first, dash, last = span.partition("-")
            start = _number(first, names)
            end = _number(last, names) if dash else (high if slash else start)
        if not low <= start <= end <= high:
            raise ValueError("定时表达式的值超出范围")
        selected.update(range(start, end + 1, step))
    return frozenset(selected)


@lru_cache(maxsize=64)
def _cron(expr):
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError("定时表达式需要五个字段")
    months = {name: n for n, name in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
    days = {name: n for n, name in enumerate("mon tue wed thu fri sat sun".split())}
    # CronTrigger.from_crontab numbers Monday as zero and requires all fields to match.
    limits = [(0, 59, {}), (0, 23, {}), (1, 31, {}), (1, 12, months), (0, 6, days)]
    return tuple(_field(part, *limit) for part, limit in zip(parts, limits))


def validate_cron(expr):
    if not isinstance(expr, str):
        raise ValueError("定时表达式应为文本")
    _cron(expr)


def _minute(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("时间格式为 HH:MM")
    return int(value[:2]) * 60 + int(value[3:])


def validate_window(window):
    if not isinstance(window, dict):
        raise ValueError("时间窗口格式错误")
    start, end = _minute(window.get("start")), _minute(window.get("end"))
    interval = window.get("interval_minutes")
    if type(interval) is not int or not 1 <= interval <= 1440 or start > end:
        raise ValueError("起止时间须在同一天内且间隔须为 1 至 1440 分钟")


def validate_schedule(task):
    weekdays = task.get("weekdays", list(range(1, 8)))
    if not isinstance(weekdays, list) or any(type(day) is not int or not 1 <= day <= 7 for day in weekdays):
        raise ValueError("星期须为 1 至 7")
    if task.get("enddate"):
        if not isinstance(task["enddate"], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", task["enddate"]):
            raise ValueError("结束日期格式为 YYYY-MM-DD")
        date.fromisoformat(task["enddate"])


def _slots(cfg, day):
    window = cfg.get("window")
    if window:
        validate_window(window)
        return range(_minute(window["start"]), _minute(window["end"]) + 1, window["interval_minutes"])
    mins, hours, dates, months, weekdays = _cron(cfg.get("crontab", DEFAULT_CRON))
    if day.day not in dates or day.month not in months or day.weekday() not in weekdays:
        return ()
    return sorted(hour * 60 + minute for hour in hours for minute in mins)


SCHEMA = """
CREATE TABLE IF NOT EXISTS task_state(
    task_id TEXT PRIMARY KEY, last_slot INTEGER NOT NULL DEFAULT -1, pending TEXT
);
CREATE TABLE IF NOT EXISTS jobs(
    task_id TEXT PRIMARY KEY, taskname TEXT NOT NULL, day TEXT, due_at REAL NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1, active_run INTEGER
);
CREATE TABLE IF NOT EXISTS runs(
    id INTEGER PRIMARY KEY, task_id TEXT, taskname TEXT, started_at REAL, finished_at REAL,
    status TEXT, saved INTEGER NOT NULL DEFAULT 0, attempt INTEGER, message TEXT
);
CREATE INDEX IF NOT EXISTS task_run ON runs(task_id,id);
CREATE TABLE IF NOT EXISTS windows(
    task_id TEXT, day TEXT, taskname TEXT, last_at REAL, empty INTEGER DEFAULT 0,
    saved INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, closed INTEGER DEFAULT 0,
    PRIMARY KEY(task_id, day)
);
CREATE TABLE IF NOT EXISTS alerts(
    id INTEGER PRIMARY KEY, task_id TEXT, taskname TEXT, kind TEXT, scope TEXT,
    created_at REAL, updated_at REAL, count INTEGER DEFAULT 1, message TEXT, resolved INTEGER DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS active_alert ON alerts(task_id,kind,scope) WHERE resolved=0;
"""


class Scheduler:
    def __init__(self, db_path, load_config, run_task, *, enabled=True, clock=time.time):
        self.load_config = load_config
        self.run_task = run_task
        self.enabled = enabled
        self.clock = clock
        self.config_lock = threading.RLock()
        self._lock = threading.RLock()
        self._worker_lock = threading.Lock()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._thread = None
        self._last_poll = None
        self._checked_minute = None
        self._error = ""
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lease = None
        if enabled:
            self._lease = open(str(path) + ".worker.lock", "a")
            try:
                fcntl.flock(self._lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self._lease.close()
                raise RuntimeError("另一调度进程已在运行") from None
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        if enabled:
            self._recover()

    def _recover(self):
        now = self.clock()
        with self._db:
            for job in self._db.execute("SELECT * FROM jobs WHERE active_run IS NOT NULL").fetchall():
                self._db.execute("UPDATE runs SET finished_at=?,status='interrupted',message=? WHERE id=?",
                                 (now, "进程中断，将核对转存记录", job["active_run"]))
                if not self._retry(job, now, interrupted=True):
                    self._failure(job, now, "任务连续中断，请手动重试")

    def _retry(self, job, now, interrupted=False):
        row = self._db.execute("SELECT pending FROM task_state WHERE task_id=?", (job["task_id"],)).fetchone()
        pending = json.loads(row[0]) if row and row[0] else None
        limit = MAX_PENDING_ATTEMPTS if pending else MAX_ATTEMPTS
        attempt = job["attempt"]
        if attempt >= limit:
            return False
        due = now if interrupted else now + RETRY_DELAYS[min(attempt, len(RETRY_DELAYS)) - 1]
        # A lost write response needs two observations and the provider's visibility grace.
        # Reserve enough attempts even if the first write happened during an ordinary retry.
        if pending and attempt + 1 >= MAX_ATTEMPTS:
            submitted = pending.get("submitted_at")
            if isinstance(submitted, (float, int)):
                due = max(due, submitted + RECONCILE_SECONDS)
        self._db.execute("UPDATE jobs SET active_run=NULL,attempt=attempt+1,due_at=? WHERE task_id=?",
                         (due, job["task_id"]))
        return True

    def start(self):
        with self._lock:
            if self.enabled and not self._thread and not self._stopping.is_set():
                self._thread = threading.Thread(target=self._loop, name="quark-scheduler", daemon=True)
                self._thread.start()

    def stop(self, timeout=None):
        self._stopping.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                return False
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None
                if self._lease:
                    self._lease.close()
        return True

    def wake(self):
        with self._lock:
            self._checked_minute = None
        self._wake.set()

    def _loop(self):
        while not self._stopping.is_set():
            self._wake.clear()
            try:
                if self.tick():
                    continue
            except Exception:
                # A broken config or DB error must be visible and must not kill the worker.
                with self._lock:
                    self._error = "调度器读取配置或状态失败，请检查配置与磁盘"
            now = self.clock()
            with self._lock:
                due = self._db.execute("SELECT MIN(due_at) FROM jobs WHERE active_run IS NULL").fetchone()[0]
            delay = 60 - now % 60
            if due is not None:
                delay = min(delay, max(1, due - now))
            self._wake.wait(delay)

    def trigger(self, task_id):
        if not self.enabled or self._stopping.is_set():
            return False
        with self.config_lock:
            tasks = self.load_config().get("tasks", [])
            task = next((t for t in tasks if t["id"] == task_id), None)
            if task is None:
                return False
            with self._lock, self._db:
                if self._stopping.is_set():
                    return False
                now = self.clock()
                changed = self._db.execute("""
                    INSERT INTO jobs(task_id,taskname,due_at) VALUES(?,?,?)
                    ON CONFLICT(task_id) DO UPDATE SET due_at=excluded.due_at
                    WHERE jobs.active_run IS NULL AND jobs.attempt>1 AND jobs.attempt<? AND jobs.due_at>excluded.due_at
                """, (task_id, task["name"], now, MAX_PENDING_ATTEMPTS)).rowcount
        self.wake()
        return bool(changed)

    def status(self):
        with self._lock:
            jobs = self._db.execute("SELECT task_id,active_run FROM jobs ORDER BY due_at,rowid").fetchall()
            alerts = [dict(row) for row in self._db.execute("SELECT * FROM alerts ORDER BY resolved,updated_at DESC,id DESC LIMIT 100")]
            for alert in alerts:
                alert["resolved"] = bool(alert["resolved"])
            return {
                "enabled": self.enabled, "error": self._error,
                "running": next((j["task_id"] for j in jobs if j["active_run"] is not None), None),
                "pending_ids": [r[0] for r in self._db.execute("SELECT task_id FROM task_state WHERE pending IS NOT NULL")],
                "latest": {r["task_id"]: dict(r) for r in self._db.execute(
                    "SELECT * FROM runs WHERE id IN (SELECT MAX(id) FROM runs GROUP BY task_id)")},
                "queued": [j["task_id"] for j in jobs if j["active_run"] is None],
                "runs": [dict(row) for row in self._db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 100")],
                "alerts": alerts,
            }

    def _schedule(self, cfg, tasks, now):
        if self._checked_minute == int(now // 60):
            return
        self._checked_minute = int(now // 60)
        zone = ZoneInfo(cfg.get("timezone", "Asia/Shanghai"))
        local = datetime.fromtimestamp(now, zone)
        day = local.date()
        stale = self._db.execute("""
            SELECT * FROM jobs j WHERE day < ? AND due_at < ? AND NOT EXISTS (
                SELECT 1 FROM task_state s WHERE s.task_id=j.task_id AND s.pending IS NOT NULL
            )
        """, (day.isoformat(), now - 300)).fetchall()
        for job in stale:
            message = "服务恢复时已超过原定更新日，请检查运行记录"
            self._db.execute("""
                INSERT INTO runs(task_id,taskname,started_at,finished_at,status,attempt,message)
                VALUES(?,?,?,?,'failed',?,?)
            """, (job["task_id"], job["taskname"], now, now, job["attempt"], message))
            self._failure(job, now, message)
        slots = _slots(cfg, day)
        if not slots:
            return
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        local_minute = local.hour * 60 + local.minute
        # Coalesce ticks missed while a transfer was active, with the upstream 5-minute grace period.
        lower = int(now // 60) * 60 if self._last_poll is None else max(self._last_poll, now - 300)
        slot = next((m for m in reversed(slots) if m <= local_minute), None)
        if slot is None:
            return
        slot_at = int((midnight + timedelta(minutes=slot)).timestamp())
        if slot_at < int(lower // 60) * 60:
            return
        last_at = (midnight + timedelta(minutes=slots[-1])).timestamp()
        for task_id, task in tasks.items():
            if not task.get("enabled", True) or day.isoweekday() not in task.get("weekdays", range(1, 8)):
                continue
            if task.get("enddate") and day.isoformat() > task["enddate"]:
                continue
            self._db.execute("INSERT OR IGNORE INTO task_state(task_id) VALUES(?)", (task_id,))
            changed = self._db.execute("UPDATE task_state SET last_slot=? WHERE task_id=? AND last_slot<?",
                                       (slot_at, task_id, slot_at)).rowcount
            if changed:
                self._db.execute("""
                    INSERT INTO windows(task_id,day,taskname,last_at) VALUES(?,?,?,?)
                    ON CONFLICT(task_id,day) DO UPDATE SET last_at=excluded.last_at,taskname=excluded.taskname
                """, (task_id, day.isoformat(), task["name"], last_at))
                self._db.execute("""
                    INSERT INTO jobs(task_id,taskname,day,due_at) VALUES(?,?,?,?)
                    ON CONFLICT(task_id) DO UPDATE SET day=COALESCE(jobs.day,excluded.day)
                """, (task_id, task["name"], day.isoformat(), now))

    def _alert(self, task_id, name, kind, scope, now, message):
        self._db.execute("""
            INSERT INTO alerts(task_id,taskname,kind,scope,created_at,updated_at,message)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(task_id,kind,scope) WHERE resolved=0 DO UPDATE SET
            count=count+1,taskname=excluded.taskname,updated_at=excluded.updated_at,message=excluded.message
        """, (task_id, name, kind, scope, now, now, message))

    def _finalize(self, tasks, now, timezone):
        windows = self._db.execute("""
            SELECT * FROM windows w WHERE closed=0 AND last_at<=? AND NOT EXISTS (
                SELECT 1 FROM jobs j WHERE j.task_id=w.task_id AND j.day=w.day
            )
        """, (now,)).fetchall()
        for window in windows:
            task = tasks.get(window["task_id"])
            if task and task.get("enabled", True) and window["empty"] and not window["saved"] and not window["failed"]:
                # A manual check may already have saved today's episode before the configured window.
                midnight = datetime.fromisoformat(window["day"]).replace(tzinfo=ZoneInfo(timezone))
                success = self._db.execute("""
                    SELECT 1 FROM runs WHERE task_id=? AND saved>0 AND started_at>=? AND started_at<? LIMIT 1
                """, (window["task_id"], midnight.timestamp(), (midnight + timedelta(days=1)).timestamp())).fetchone()
                if not success:
                    self._alert(window["task_id"], task["name"], "no_update", window["day"], now,
                                window["day"] + " 检查窗口结束，未发现可转存的新文件")
            self._db.execute("UPDATE windows SET closed=1 WHERE task_id=? AND day=?",
                             (window["task_id"], window["day"]))

    def _failure(self, job, now, message):
        self._alert(job["task_id"], job["taskname"], "failure", "", now, message)
        self._db.execute("UPDATE windows SET failed=failed+1 WHERE task_id=? AND day=?", (job["task_id"], job["day"]))
        self._db.execute("DELETE FROM jobs WHERE task_id=?", (job["task_id"],))

    def _callbacks(self, task_id, run_id, day):
        def checkpoint(value, confirmed=0):
            encoded = json.dumps(value, ensure_ascii=False) if value is not None else None
            with self._lock, self._db:
                self._db.execute("""
                    INSERT INTO task_state(task_id,pending) VALUES(?,?)
                    ON CONFLICT(task_id) DO UPDATE SET pending=excluded.pending
                """, (task_id, encoded))
                if confirmed:
                    self._db.execute("UPDATE runs SET saved=saved+? WHERE id=?", (confirmed, run_id))
                    self._db.execute("UPDATE windows SET saved=saved+? WHERE task_id=? AND day=?",
                                     (confirmed, task_id, day))
        checkpoint.confirmed = lambda count: checkpoint(None, confirmed=count)
        return checkpoint

    def tick(self):
        """Poll the schedule and perform at most one due job. The worker drains the queue serially."""
        if not self.enabled or self._stopping.is_set() or not self._worker_lock.acquire(blocking=False):
            return False
        try:
            return self._tick()
        finally:
            self._worker_lock.release()

    def _claim(self):
        cfg = self.load_config()
        tasks = {t["id"]: t for t in cfg.get("tasks", [])}
        now = self.clock()
        with self._lock, self._db:
            self._schedule(cfg, tasks, now)
            self._last_poll = now
            self._error = ""
            self._finalize(tasks, now, cfg.get("timezone", "Asia/Shanghai"))
            job = self._db.execute("""
                SELECT * FROM jobs WHERE due_at<=? AND active_run IS NULL ORDER BY due_at,rowid LIMIT 1
            """, (now,)).fetchone()
            if job is None:
                return None
            task_id = job["task_id"]
            source = tasks.get(task_id)
            if source is None or (job["day"] and not source.get("enabled", True)):
                self._db.execute("DELETE FROM jobs WHERE task_id=?", (task_id,))
                return None
            task = dict(source)
            pending = self._db.execute("SELECT pending FROM task_state WHERE task_id=?", (task_id,)).fetchone()
            if pending and pending["pending"]:
                task["pending_transfer"] = json.loads(pending["pending"])
            run_id = self._db.execute("""
                INSERT INTO runs(task_id,taskname,started_at,status,attempt,message) VALUES(?,?,?,'running',?,'')
            """, (task_id, task["name"], now, job["attempt"])).lastrowid
            self._db.execute("UPDATE jobs SET active_run=? WHERE task_id=?", (run_id, task_id))

        return cfg, tasks, job, task, run_id

    def _tick(self):
        with self.config_lock:
            claim = self._claim()
        if claim is None:
            return False
        cfg, tasks, job, task, run_id = claim
        task_id = task["id"]
        saved = 0
        retryable = False
        try:
            result = self.run_task(cfg.get("cookie", ""), task, checkpoint=self._callbacks(task_id, run_id, job["day"]))
            if type(result["saved"]) is not int or result["saved"] < 0:
                raise ValueError("invalid transfer result")
            saved = result["saved"]
            status = "saved" if saved else "empty"
            message = f"已转存 {saved} 个文件" if saved else "未发现可转存的新文件"
        except Exception as exc:
            status = "failed"
            # Only transfer errors carry user-safe messages. Other exceptions can contain credentials.
            retryable = getattr(exc, "retryable", True)
            message = str(exc)[:300] if hasattr(exc, "retryable") else "转存执行异常"

        now = self.clock()
        with self._lock, self._db:
            count = self._db.execute("SELECT saved FROM runs WHERE id=?", (run_id,)).fetchone()[0]
            saved = max(saved, count)
            if status == "failed":
                if retryable and self._retry(job, now):
                    status = "retry"
                else:
                    self._failure(job, now, message)
            else:
                self._db.execute("DELETE FROM jobs WHERE task_id=?", (task_id,))
                self._db.execute("UPDATE windows SET saved=saved+?,empty=empty+? WHERE task_id=? AND day=?",
                                 (saved - count, int(not saved), task_id, job["day"]))
                self._db.execute("""
                    UPDATE alerts SET resolved=1,updated_at=? WHERE task_id=? AND resolved=0
                    AND (kind='failure' OR ? > 0)
                """, (now, task_id, saved))
            self._db.execute("UPDATE runs SET status=?,saved=?,finished_at=?,message=? WHERE id=?",
                             (status, saved, now, message, run_id))
            self._finalize(tasks, now, cfg.get("timezone", "Asia/Shanghai"))
            self._db.execute("""DELETE FROM runs WHERE id <= (SELECT MAX(id)-4000 FROM runs)
                                AND id NOT IN (SELECT MAX(id) FROM runs GROUP BY task_id)""")
            self._db.execute("DELETE FROM windows WHERE closed=1 AND last_at < ?", (now - 90*86400,))
            self._db.execute("DELETE FROM alerts WHERE (resolved=1 OR kind='no_update') AND updated_at < ?", (now - 90*86400,))
        return True
