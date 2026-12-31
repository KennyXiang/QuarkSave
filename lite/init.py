"""Initialize an empty local installation without overwriting existing data."""
import argparse
from getpass import getpass
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import ConfigStore


def initialize(path, password, timezone):
    if not password or not password.strip():
        raise ValueError("Admin password must not be empty")
    ZoneInfo(timezone)
    ConfigStore(path).create({
        "version": 1,
        "cookie": "",
        "webui": {"username": "admin", "password": password},
        "timezone": timezone,
        "window": {"start": "20:00", "end": "20:15", "interval_minutes": 5},
        "tasks": [],
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timezone", default="Asia/Shanghai")
    args = parser.parse_args()
    path = Path(os.environ.get("DATA_DIR", "/data")) / "config.json"
    if path.exists():
        parser.exit(1, "Configuration already exists. Keep it and start the service.\n")
    password = getpass("Admin password: ")
    if password != getpass("Confirm admin password: "):
        parser.exit(1, "Passwords do not match.\n")
    try:
        initialize(path, password, args.timezone)
    except FileExistsError:
        parser.exit(1, "Configuration already exists. Keep it and start the service.\n")
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
    except KeyError:
        parser.exit(1, "Unknown time zone.\n")
    print("Configuration initialized. Login username: admin")


if __name__ == "__main__":
    main()
