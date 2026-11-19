from datetime import datetime
import threading
import uuid
from zoneinfo import ZoneInfo

from .config import clean_string, validate_task
from .scheduler import validate_window
from .transfer import QuarkClient, TransferError, parse_share
from .web import UserError


class Service:
    def __init__(self, store, scheduler):
        self.store = store
        self.scheduler = scheduler
        self.cookie_check_lock = threading.Lock()

    def check_cookie(self):
        if not self.cookie_check_lock.acquire(blocking=False):
            raise UserError('正在检查已保存的 Cookie，请稍后再试。')
        try:
            cookie = self.store.load().get('cookie')
            if not cookie:
                return 'missing'
            status = QuarkClient(cookie).check_cookie()
            if self.store.load().get('cookie') != cookie:
                raise UserError('检查期间 Cookie 已更新，请重新检查。')
            return status
        finally:
            self.cookie_check_lock.release()

    def snapshot(self):
        cfg = self.store.load()
        state = self.scheduler.status()
        zone = ZoneInfo(cfg['timezone'])
        def clock(timestamp):
            return datetime.fromtimestamp(timestamp, zone).strftime('%m-%d %H:%M') if timestamp else ''
        tasks = []
        latest = state['latest']
        for task in cfg['tasks']:
            task = task.copy()
            row = latest.get(task['id'], {})
            at = clock(row.get('finished_at') or row.get('started_at'))
            kind = row.get('status', '')
            last_state = {'saved': 'ok', 'empty': 'ok', 'failed': 'error', 'interrupted': 'error', 'retry': 'retry'}.get(kind, 'idle')
            summary = row.get('message') or '尚未执行'
            if task['id'] == state['running']:
                last_state, summary = 'running', '正在检查'
            elif task['id'] in state['queued'] and kind != 'retry':
                last_state, summary = 'queued', '排队中'
            elif kind == 'retry':
                summary = '等待重试 · ' + summary
            if kind in ('saved', 'empty'):
                task.pop('issue', None)
            task['last_run'] = dict(state=last_state, summary=summary, at=at)
            tasks.append(task)
        alerts = [dict(at=clock(a['updated_at']), message=a['taskname'] + ' · ' + a['message'])
                  for a in state['alerts'] if not a['resolved']]
        if state['error']:
            alerts.insert(0, {'at': '', 'message': state['error']})
        runs = [dict(name=row['taskname'], at=clock(row.get('finished_at') or row['started_at']),
                     summary=row.get('message') or '正在检查') for row in state['runs'][:30]]
        w = cfg['window']
        return {'tasks': tasks, 'settings': dict(window_start=w['start'], window_end=w['end'],
                    interval_minutes=w['interval_minutes'], timezone=cfg['timezone'], cookie_set=bool(cfg['cookie'])),
                'status': dict(alerts=alerts, runs=runs, running=bool(state['running']))}

    def run_now(self, task_id):
        return self.scheduler.trigger(task_id)

    def save_task(self, submitted):
        try:
            task = validate_task(submitted)
        except ValueError:
            raise UserError('请检查名称、夸克链接、保存目录、起始集数和更新日。') from None
        try:
            parse_share(task['share_url'])
        except TransferError as exc:
            raise UserError(str(exc)) from None
        def update(cfg):
            if submitted.get('id'):
                previous = next((t for t in cfg['tasks'] if t['id'] == submitted['id']), None)
                if previous is None:
                    raise KeyError('missing')
                if any(previous[k] != task[k] for k in ('share_url', 'dest_path')):
                    st = self.scheduler.status()
                    if previous['id'] in st['pending_ids'] or previous['id'] == st['running']:
                        raise UserError('转存正在处理或核对中，请稍后修改分享和保存目录。')
                if previous['share_url'] != task['share_url']:
                    previous.pop('issue', None)
                previous.update(task)
            else:
                if len(cfg['tasks']) >= 300:
                    raise UserError('订阅数已达到上限')
                task['id'] = uuid.uuid4().hex
                cfg['tasks'].append(task)
        with self.scheduler.config_lock:
            self.store.edit(update)
        self.scheduler.wake()

    def delete_task(self, task_id):
        def remove(cfg):
            state = self.scheduler.status()
            if task_id == state['running'] or task_id in state['pending_ids'] or task_id in state['queued']:
                raise UserError('这项订阅还有待核对的转存或排队任务，请稍后再试。')
            tasks = [t for t in cfg['tasks'] if t['id'] != task_id]
            if len(tasks) == len(cfg['tasks']):
                raise KeyError('missing')
            cfg['tasks'] = tasks
        with self.scheduler.config_lock:
            self.store.edit(remove)
        self.scheduler.wake()

    def save_settings(self, submitted):
        def update(cfg):
            w = cfg['window']
            window = {'start': submitted.get('window_start', w['start']), 'end': submitted.get('window_end', w['end']),
                      'interval_minutes': submitted.get('interval_minutes', w['interval_minutes'])}
            try:
                validate_window(window)
                cookie = submitted.get('cookie')
                if cookie:
                    if self.scheduler.status()['running']:
                        raise UserError('正在转存，请在本次任务完成后更新 Cookie。')
                    value = clean_string(cookie, 60000, 'Cookie 格式无效')
                    value.encode('latin1')
                    cfg['cookie'] = value
            except UserError:
                raise
            except (ValueError, TypeError):
                raise UserError('请检查同一天内的起止时间、检查间隔和 Cookie 格式。') from None
            cfg['window'] = window
        with self.scheduler.config_lock:
            self.store.edit(update)
        self.scheduler.wake()
