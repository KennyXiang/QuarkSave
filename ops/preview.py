"""Read-only transfer preflight. Intended to run on the server with its own config."""
import argparse
import json
import time
from pathlib import Path

from lite.transfer import TransferError, run_task


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('config')
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    for i, task in enumerate(cfg['tasks'], 1):
        for attempt in range(2):
            try:
                result = run_task(cfg['cookie'], task, dry_run=True)
                print(i, {k: int(v) for k, v in result.items()}, flush=True)
                break
            except TransferError as error:
                if attempt == 0 and error.retryable:
                    time.sleep(2)
                    continue
                print(i, '无法预检', str(error), flush=True)
                break
        time.sleep(.5)


if __name__ == '__main__':
    main()
