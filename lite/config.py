"""Private file storage and a checked migration from the deployed upstream schema."""
import argparse
from datetime import date
import json
import os
from pathlib import Path
import re
import tempfile
import threading
from urllib.parse import urlsplit
import uuid
from zoneinfo import ZoneInfo

# The old rules were hand-written and some match a partial number. These are
# the episode boundaries they encode for the deployed subscriptions.
LEGACY_EPISODES = {
    '': 0,
    r'(?i)^(?:1[5-9]\d|[2-9]\d{2,}).*\.mp4$': 150,
    r'^(?:4\d|[5-9]\d|\d{3,})': 40,
    r'^(?:24\d|2[5-9]\d|[3-9]\d{2}|\d{4,})': 240,
    r'^(?:1[6-9]\d|[2-9]\d{2}|\d{4,})': 160,
    r'^(?:[1-9]\d|\d{3,})': 10,
    r'^(?:16[6-9]|1[7-9]\d|[2-9]\d{2}|\d{4,})': 166,
    r'^(?:10[3-9]|1[1-9]\d|[2-9]\d{2,}).': 103,
    r'^(?:20[8-9]|2[1-9]\d|[3-9]\d{2,})': 208,
}


def parse_legacy_schedule(expr):
    """Recognize a regularly spaced daily window, or halt before cutover."""
    fields = expr.split()
    if len(fields) != 5 or fields[2:] != ['*', '*', '*']:
        raise ValueError('原调度规则需要手动核对')
    def numbers(field, max_value):
        values = set()
        for item in field.split(','):
            match = re.fullmatch(r'(\d+)(?:-(\d+))?(?:/(\d+))?', item)
            if not match:
                raise ValueError('无法转换原调度规则')
            lo, hi, step = match.groups()
            a, b = int(lo), int(hi or lo)
            if not 0 <= a <= b <= max_value or int(step or 1) <= 0:
                raise ValueError('时间范围无效')
            values.update(range(a, b + 1, int(step or 1)))
        return sorted(values)
    times = [h * 60 + m for h in numbers(fields[1], 23) for m in numbers(fields[0], 59)]
    interval = times[1] - times[0] if len(times) > 1 else 1
    if list(range(times[0], times[-1] + 1, interval)) != times:
        raise ValueError('原调度含多个窗口，需要手动核对')
    def clock(t):
        return f'{t // 60:02d}:{t % 60:02d}'
    return {'start': clock(times[0]), 'end': clock(times[-1]), 'interval_minutes': interval}


def clean_string(value, maximum, label):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(label)
    return value.strip()


def validate_task(data):
    name = clean_string(data.get('name'), 180, '请输入动漫名称（最多 180 字）')
    share = clean_string(data.get('share_url'), 4096, '请输入夸克分享链接')
    url = urlsplit(share)
    if url.scheme != 'https' or url.netloc.lower() != 'pan.quark.cn' or not re.fullmatch(r'/s/[a-zA-Z0-9_-]+/?', url.path):
        raise ValueError('需要 https://pan.quark.cn/s/ 开头的分享链接')
    dest = clean_string(data.get('dest_path'), 2048, '请输入网盘保存目录')
    parts = dest.strip('/').split('/')
    if any(p in ('.', '..', '') for p in parts) and dest != '/':
        raise ValueError('请检查保存目录的路径')
    episode = data.get('start_episode')
    if type(episode) is not int or not 0 <= episode <= 99999:
        raise ValueError('起始集数应为 0 至 99999 的整数')
    weekdays = data.get('weekdays')
    if not isinstance(weekdays, list) or not weekdays or any(type(x) is not int or x not in range(1, 8) for x in weekdays):
        raise ValueError('请至少选择一个更新日')
    enddate = data.get('enddate', '')
    if enddate:
        if not isinstance(enddate, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', enddate):
            raise ValueError('截止日期格式为 YYYY-MM-DD')
        date.fromisoformat(enddate)
    if type(data.get('enabled', True)) != bool:
        raise ValueError('请检查订阅的启用状态')
    return dict(name=name, share_url=share, dest_path='/' + dest.strip('/'),
                start_episode=episode, weekdays=sorted(set(weekdays)),
                enabled=data.get('enabled', True), enddate=enddate or '')


def migrate(old, timezone='Asia/Shanghai'):
    ZoneInfo(timezone)
    cookies = old['cookie']
    if isinstance(cookies, list):
        if len(cookies) != 1:
            raise ValueError('当前迁移器只处理一个转存账号')
        cookies = cookies[0]
    cookie = clean_string(cookies, 65536, '需要有效的夸克 Cookie')
    tasks = []
    for i, src in enumerate(old['tasklist']):
        pattern = src.get('pattern', '')
        if pattern not in LEGACY_EPISODES or any(src.get(k) for k in ('replace', 'update_subdir', 'startfid')):
            raise ValueError(f'任务 {i + 1} 需要核对旧筛选规则')
        t = validate_task(dict(name=src['taskname'], share_url=src['shareurl'], dest_path=src['savepath'],
                               start_episode=LEGACY_EPISODES[pattern], weekdays=src.get('runweek', list(range(1, 8))),
                               enddate=src.get('enddate', '')))
        t['id'] = uuid.uuid5(uuid.NAMESPACE_URL, f"quark-lite:{i}:{t['share_url']}").hex
        t['ignore_extension'] = bool(src.get('ignore_extension'))
        if src.get('shareurl_ban'):
            t['issue'] = '旧版标记此分享失效，更新日会重新检查。'
        tasks.append(t)
    admin = old['webui']
    if not all(isinstance(admin.get(k),str) and admin[k] for k in ('username','password')):
        raise ValueError('缺少现有管理账号')
    return {'version': 1, 'cookie': cookie, 'webui': dict(username=admin['username'], password=admin['password']),
            'crontab': old['crontab'], 'window': parse_legacy_schedule(old['crontab']),
            'timezone': timezone, 'tasks': tasks}


class ConfigStore:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()

    def load(self):
        with self.lock:
            return json.loads(self.path.read_text(encoding='utf-8'))

    def create(self, data):
        with self.lock:
            self._write(data, exclusive=True)

    def edit(self, mutate):
        with self.lock:
            data = self.load()
            mutate(data)
            self._write(data)

    def _write(self, data, exclusive=False):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=self.path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            if exclusive:
                os.link(temporary, self.path)
            else:
                os.replace(temporary, self.path)
            d = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(d)
            finally:
                os.close(d)
        finally:
            Path(temporary).unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('original')
    parser.add_argument('destination')
    parser.add_argument('--timezone', default='Asia/Shanghai')
    args = parser.parse_args()
    new = migrate(json.loads(Path(args.original).read_text()), args.timezone)
    ConfigStore(args.destination).create(new)
    print(f"迁移 {len(new['tasks'])} 个订阅，时区 {new['timezone']}")
