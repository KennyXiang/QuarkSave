# QuarkSave · Automated Video Saving for Quark Drive

[简体中文](README.zh-CN.md) · [AGPL-3.0](LICENSE)

A lightweight Quark Drive auto-save tool purpose-built for video media, including movies, TV series, anime and regularly updated video collections.

Configure a share URL, a destination folder, a starting episode and update days. QuarkSave recognizes episode numbers for series. Set the starting episode to 0 for movies and other collections that do not require episode filtering. It checks for new video files during the configured time window and asks Quark Drive to save them directly in the cloud.

QuarkSave is derived from [Cp0204/quark-auto-save](https://github.com/Cp0204/quark-auto-save), based on upstream commit [1c35e96](https://github.com/Cp0204/quark-auto-save/commit/1c35e969332e03980f60c34fc15b2467370bafb2). It retains the original AGPL-3.0 license and Git history. Thanks to the upstream author and contributors.

## Improvements

| Area | QuarkSave implementation |
| --- | --- |
| Resource usage | Python standard library, SQLite, and plain HTML/CSS/JS; no additional runtime pip dependencies or plugin loading |
| Subscription management | Filter videos by extension and episode number; configure starting episodes, update days and check windows |
| Transfer reliability | Single worker, durable job state, bounded retries with backoff, destination deduplication and asynchronous result verification |
| Account checks | Check the saved Cookie from the dashboard and distinguish valid, expired and inconclusive results |
| Security | Login, CSRF protection, same-origin validation and write-only Cookie; loopback port and SSH tunnel recommended |
| Reduced scope | Removed check-ins, media-library integrations, renaming, resource search and external notifications; failure details are shown in the dashboard |

### Measured resource usage

These measurements were collected using Docker statistics on the same Azure Linux VM with 2 vCPUs and 842 MiB of RAM.

| Metric | Upstream deployment | QuarkSave |
| --- | ---: | ---: |
| Idle memory | 35.23 MiB | 17.16 MiB (~51% reduction) |
| Docker image size | 104.4 MB | 70.3 MB (~33% reduction) |

During a run that included a real scheduled cloud transfer, the new container recorded a cgroup memory peak of 49.67 MiB. Actual usage varies with subscription count, directory size and network conditions.

## Docker Compose installation

The image is hosted on [GitHub Container Registry](https://github.com/KennyXiang/QuarkSave/pkgs/container/quarksave) for Linux amd64 and arm64. Install Docker and Docker Compose, then run these commands as a regular user.

```bash
mkdir -p quarksave
cd quarksave
curl -fsSLO https://raw.githubusercontent.com/KennyXiang/QuarkSave/main/compose.yaml
mkdir -m 700 -p data
printf 'QUARK_UID=%s\nQUARK_GID=%s\n' "$(id -u)" "$(id -g)" > .env
docker compose pull
docker compose run --rm quarksave python -m lite.init
docker compose up -d --wait
```

Run initialization once to set an administrator password interactively. The default username is `admin`. For a different time zone, append `--timezone America/Los_Angeles` to the initialization command. The image includes time zone data. Configuration and job state persist in `./data`, and Compose defaults to a 96 MiB memory limit and 0.5 CPU.

For a remote installation, establish an SSH tunnel from your computer.

```bash
ssh -N -L 5005:127.0.0.1:5005 user@your-server
```

Open [http://127.0.0.1:5005](http://127.0.0.1:5005) and sign in with your configured account. Save and check your own Quark web Cookie in Settings (设置), then add subscriptions in the dashboard (currently in Chinese).

## Install with an AI assistant

Copy this prompt into an AI coding assistant with terminal access, such as Codex.

> Help me deploy QuarkSave (<https://github.com/KennyXiang/QuarkSave>). Check the target machine and Docker Compose availability, read the latest README and compose.yaml, and use the GHCR image with a persistent data directory. Detect existing installations and preserve their configuration. For a new installation, initialize the administrator interactively. Bind the management port to loopback and use an SSH tunnel for remote access. Verify container health and the login page, then give me the access URL. Ask me to enter passwords and Quark Cookies in my local terminal or the management page, keeping credentials out of the chat, shell history and GitHub.

## Usage

- The starting episode is inclusive. Use 0 to accept all supported video files. Common formats include leading digits, `S01E12`, `EP12` and Chinese episode markers such as `第十二话`. With a positive starting episode, files whose episode number cannot be recognized are skipped.
- The service checks the shared directory, including a single wrapper folder when present. For shares containing different seasons or resolutions, subscribe to the corresponding subfolder.
- Files keep their original names. Existing videos with the same name are skipped. Transient network failures are retried with backoff, and SQLite stores pending submissions. A save succeeds only after the destination files are confirmed.
- If a submission response is lost, the service waits at least ten minutes and checks the destination at least twice before saving missing files again. Quark's API lacks an idempotency key, so extreme delays can still cause duplicates.
- Choose reasonable update days and intervals to limit requests to Quark. Only save material you are entitled to access and retain.

## Migrating from upstream

```bash
python3 -m lite.config /path/to/old/quark_config.json ./data/config.json
python3 -m ops.preview ./data/config.json
```

The migration utility supports a single account, a limited set of known legacy episode-filter rules, and cron expressions convertible into one daily window. Unsupported rules halt migration and require manual review and configuration. Back up the original configuration before migrating. The preview only reads the shared and destination directories.

`data/config.json` stores credentials and subscriptions. `data/state.sqlite` stores run history and recovery records. Back up the entire `data` directory and protect the credentials it contains. To update, run `docker compose pull && docker compose up -d --wait` in the original Compose directory. GitHub Actions automatically publishes `latest` and `sha-<full commit SHA>` tags after tests pass on updates to `main`. Set `QUARKSAVE_IMAGE=ghcr.io/kennyxiang/quarksave:sha-<commit SHA>` in `.env` to pin a version. The repository's `ops/deploy.py` is a migration and verification script tailored to the original personal installation. For general installations, use the Docker Compose instructions above.

## Development and testing

```bash
python3 -m unittest discover -s tests -v
```

Tests use mocked Quark requests and a local HTTP server. Run tests before submitting changes and tag deployment images with their Git commit.

## License and credits

QuarkSave is distributed under the [GNU Affero General Public License v3.0](LICENSE) and preserves the license, history and attribution of [Cp0204/quark-auto-save](https://github.com/Cp0204/quark-auto-save). It is an independent community derivative. Quark APIs may change over time.
