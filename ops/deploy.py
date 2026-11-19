"""Deploy or roll back this single-host migration. Run on the Docker host."""
import argparse
import http.cookiejar
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request

from lite.config import migrate

ROOT = Path.home() / 'quark-anime'
DATA = ROOT / 'data'
OLD = 'quark-auto-save'
NEW = 'quark-anime'
STAGE = 'quark-anime-stage'
IMAGE = 'quark-anime:personal'


def docker(*args):
    return subprocess.check_output(['docker', *args], text=True).strip()


def inspect_container(name):
    return json.loads(docker('inspect', '--type', 'container', name))[0]


def migrated_config():
    raw = (DATA / 'config.json').read_text()
    cfg = json.loads(raw)
    old = inspect_container(OLD)
    mount = next(m['Source'] for m in old['Mounts'] if m['Destination'] == '/app/config')
    old_config = json.loads((Path(mount) / 'quark_config.json').read_text())
    env = dict(pair.split('=', 1) for pair in old['Config']['Env'])
    fresh = migrate(old_config, env.get('TZ', 'Asia/Shanghai'))
    for key, env_key in [('username', 'WEBUI_USERNAME'), ('password', 'WEBUI_PASSWORD')]:
        if env.get(env_key):
            fresh['webui'][key] = env[env_key]
    if fresh != cfg:
        raise RuntimeError('迁移结果与当前原版配置不一致，已停止切换')
    return cfg


def launch(name, staging=False):
    limits = ['--read-only', '--user', f'{os.getuid()}:{os.getgid()}', '--cap-drop=ALL',
              '--security-opt=no-new-privileges:true', '--memory=96m', '--memory-swap=96m',
              '--cpus=0.50', '--pids-limit=40', '--stop-timeout=65',
              '--log-driver=json-file', '--log-opt=max-size=1m', '--log-opt=max-file=2',
              '--health-cmd=wget -q -O /dev/null http://127.0.0.1:5005/',
              '--health-interval=2m', '--health-timeout=5s', '--health-start-period=5s',
              '--mount', 'type=bind,src=/usr/share/zoneinfo,dst=/usr/share/zoneinfo,readonly',
              '-e', 'LISTEN_HOST=0.0.0.0']
    data = ROOT / 'stage-data' if staging else DATA
    if staging:
        data.mkdir(mode=0o700, exist_ok=True)
        limits += ['-e', 'DISABLE_SCHEDULE=1', '--mount',
                   f'type=bind,src={DATA / "config.json"},dst=/data/config.json,readonly']
    port = '127.0.0.1::5005' if staging else '127.0.0.1:5005:5005'
    docker('run', '-d', '--name', name, '--restart', 'no' if staging else 'unless-stopped',
           *limits, '--mount', f'type=bind,src={data},dst=/data', '-p', port, IMAGE)


def verify(name, cfg):
    port = inspect_container(name)['NetworkSettings']['Ports']['5005/tcp']
    if len(port) != 1 or port[0]['HostIp'] != '127.0.0.1':
        raise RuntimeError('管理端口绑定异常')
    origin = 'http://127.0.0.1:' + port[0]['HostPort']
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(http.cookiejar.CookieJar()))
    for attempt in range(25):
        try:
            with opener.open(origin + '/', timeout=2) as r:
                assert r.status == 200
            break
        except (OSError, URLError):
            if attempt == 24:
                raise
            time.sleep(.5)
    try:
        opener.open(origin + '/api/state', timeout=5)
    except HTTPError as e:
        if e.code != 401:
            raise
    else:
        raise RuntimeError('管理数据可未登录访问')
    def request(path, payload=None, csrf=''):
        headers = {'Content-Type': 'application/json', 'Origin': origin, 'X-CSRF-Token': csrf}
        data = None if payload is None else json.dumps(payload).encode()
        with opener.open(Request(origin + path, data=data, headers=headers), timeout=5) as r:
            return json.load(r)
    request('/api/login', cfg['webui'])
    state = request('/api/state')
    tasks = state['tasks']
    keys = ('id','name','share_url','dest_path','start_episode','weekdays','enabled','enddate')
    if [[t[k] for k in keys] for t in tasks] != [[t[k] for k in keys] for t in cfg['tasks']]:
        raise RuntimeError('管理页任务与迁移配置不一致')
    s, w = state['settings'], cfg['window']
    if not s['cookie_set'] or [s['window_start'],s['window_end'],s['interval_minutes'],s['timezone']] != [w['start'],w['end'],w['interval_minutes'],cfg['timezone']]:
        raise RuntimeError('管理页时区或检查时段不一致')
    if cfg['cookie'] in json.dumps(state, ensure_ascii=False):
        raise RuntimeError('管理页返回了 Cookie')
    request('/api/logout', {}, state['csrf'])
    print(f'{name} 验证通过，原账号可登录，{len(tasks)} 个订阅与时间窗口一致。')


def rollback():
    docker('stop', NEW)
    docker('start', OLD)
    if not inspect_container(OLD)['State']['Running']:
        raise RuntimeError('旧容器启动失败')
    print('原容器已恢复。新版容器、状态库和原始备份均保留。')


def activate(cfg):
    verify(STAGE, cfg)
    # Stage has its own scheduling-disabled DB and shares no writable files.
    docker('stop', STAGE)
    if not inspect_container(OLD)['State']['Running']:
        raise RuntimeError('原容器未运行，无法确认当前版本')
    docker('stop', OLD)
    try:
        migrated_config()  # Detect a last-minute edit before ownership changes.
        launch(NEW)
        verify(NEW, cfg)
    except BaseException:
        if subprocess.run(['docker','inspect','--type','container',NEW],stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0:
            docker('stop', NEW)
        docker('start', OLD)
        raise


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument('action', choices=['stage','activate','verify','rollback'])
    action = p.parse_args().action
    if action == 'rollback':
        rollback()
    elif action == 'verify':
        verify(NEW, json.loads((DATA/'config.json').read_text()))
    else:
        cfg = migrated_config()
        if action == 'stage':
            launch(STAGE, staging=True)
            verify(STAGE, cfg)
        else:
            activate(cfg)


if __name__ == '__main__':
    main()
