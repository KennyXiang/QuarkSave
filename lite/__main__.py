import os
from pathlib import Path
import signal
import threading

from .config import ConfigStore
from .scheduler import Scheduler, validate_window
from .service import Service
from .transfer import run_task
from .web import make_server


def main():
    os.umask(0o077)
    data = Path(os.getenv('DATA_DIR', '/data'))
    store = ConfigStore(data / 'config.json')
    cfg = store.load()
    validate_window(cfg['window'])
    scheduler = Scheduler(data / 'state.sqlite', store.load, run_task,
                          enabled=os.environ.get('DISABLE_SCHEDULE') != '1')
    web = make_server(os.environ.get('LISTEN_HOST', '127.0.0.1'), int(os.environ.get('PORT', '5005')),
                      Service(store, scheduler), cfg['webui']['username'], cfg['webui']['password'])
    def shutdown(*_):
        threading.Thread(target=web.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    scheduler.start()
    try:
        web.serve_forever(poll_interval=1)
    finally:
        web.server_close()
        scheduler.stop()


if __name__ == '__main__':
    main()
