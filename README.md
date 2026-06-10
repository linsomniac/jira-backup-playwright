# jira-backup-playwright

Unattended backups of a Jira Cloud site, driven through the Atlassian Backup
Manager web UI with [Playwright](https://playwright.dev/python/) (the backup
REST API is deprecated). Runs headless in a Podman container built from the
official Playwright image, so the host needs no browser and the host OS does
not matter.

## How it works

The backup runs in two stages, combined by `run_it` inside the container:

1. **`jira_backup.py`** — logs in (username + password + TOTP 2FA), opens the
   Backup Manager (`/secure/admin/CloudExport.jspa`), ticks "include
   attachments", clicks *Create backup for cloud*, and confirms a new backup
   actually started. Writes a small handoff state file.
2. **`jira_download.py`** — polls the Backup Manager until a download link
   appears (the link only renders once the backup completes), downloads the
   archive to a `.part` file, validates it (non-empty, valid zip), and
   atomically renames it into place. Re-authenticates in place if the session
   expires during the (potentially hours-long) poll.

Each stage prints exactly one Nagios-style summary line to stdout and exits
0/1/2/3 (OK/WARNING/CRITICAL/UNKNOWN); diagnostics go to stderr. `run_it`
reduces the two stages to a single line + exit code, so the whole thing drops
straight into cron and passive monitoring.

## Quick start (Podman)

```sh
./build_image                                    # build localhost/jira-backup:latest
cp jira.container.env.example jira.container.env
chmod 0600 jira.container.env                    # then edit: URL, user, password, TOTP secret
./run_jira_backup                                # backups land in ./backups/
```

The account must have **site-admin** rights (the Backup Manager is an admin
page). `JIRA_TOTP_SECRET` is the base32 secret for the *authenticator app*
2FA method — the scripts generate codes with pyotp, so the host clock must be
NTP-accurate.

`run_jira_backup` is overridable via the environment:

| Variable           | Default                          | Purpose                                  |
|--------------------|----------------------------------|------------------------------------------|
| `JIRA_IMAGE`       | `localhost/jira-backup:latest`   | container image to run                    |
| `JIRA_ENV_FILE`    | `<dir>/jira.container.env`       | secrets env-file passed to `podman run`   |
| `JIRA_BACKUPS_DIR` | `<dir>/backups`                  | host directory mounted at `/backups`      |
| `JIRA_CHOWN`       | *(unset)*                        | `user[:group]` to chown backups to after the run (useful with rootful podman, where output files land root-owned) |

Rootless podman works fine (the browser already runs with `--no-sandbox`),
and with rootless the downloaded files are owned by you — no `JIRA_CHOWN`
needed.

### Cron

```cron
#  Weekly, Sunday 01:30. One summary line on stdout, diagnostics to a log.
30 1 * * 0  /path/to/jira-backup-playwright/run_jira_backup 2>/path/to/jira-backup-playwright/backups/last-run.log
```

Wrap it in your monitoring's passive-result forwarder if you have one (the
exit code and the single stdout line follow the Nagios plugin convention).

## Configuration reference

All configuration is via environment variables — from `jira.container.env`
for container runs, or from a `.env` next to the scripts for direct runs
(loaded by the scripts themselves; real environment variables win).

| Variable                      | Default            | Purpose                                            |
|-------------------------------|--------------------|----------------------------------------------------|
| `JIRA_URL`                    | *(required)*       | site URL, e.g. `https://yoursite.atlassian.net`    |
| `JIRA_USERNAME`               | *(required)*       | Atlassian account email                            |
| `JIRA_PASSWORD`               | *(required)*       | account password                                   |
| `JIRA_TOTP_SECRET`            | *(empty)*          | base32 TOTP secret; if unset and 2FA is required, an interactive terminal prompts for the code |
| `JIRA_HEADLESS`               | `true`             | set `false` to watch the browser (debugging)       |
| `JIRA_INCLUDE_ATTACHMENTS`    | `true`             | tick "include attachments"                         |
| `JIRA_DOWNLOAD_DIR`           | CWD                | where the backup zip is saved                      |
| `JIRA_BACKUP_DIR`             | `<scripts>/backups`| where debug screenshots are saved                  |
| `JIRA_STATE_FILE`             | `<scripts>/.backup_state.json` | stage-1 → stage-2 handoff              |
| `JIRA_CREATE_CONFIRM_SECONDS` | `120`              | how long stage 1 waits to confirm the backup started |
| `JIRA_DOWNLOAD_WAIT_MINUTES`  | `240`              | how long stage 2 polls for the download link       |
| `JIRA_POLL_INTERVAL_SECONDS`  | `30`               | poll interval while waiting                        |
| `JIRA_BROWSER_CHANNEL`        | *(unset)*          | e.g. `chrome` to use a system Chrome (not needed in the container) |
| `JIRA_BROWSER_EXECUTABLE`     | *(unset)*          | explicit browser path (e.g. on NixOS)              |

## Running without the container

The scripts only need Python 3.10+, `playwright` and `pyotp`:

```sh
uv venv && uv pip install playwright==1.55.0 pyotp
uv run playwright install chromium     # on Ubuntu also: ... install-deps
cp jira.container.env.example .env     # edit; use real host paths, not /backups
uv run ./run_it                        # or the stages individually:
uv run python jira_backup.py
uv run python jira_download.py
```

The stages can be pointed at a specific interpreter with `JIRA_PYTHON` (env
or `.env`), which `run_it` reads without sourcing the file.

## Failure behaviour

- Transient browser/network errors are retried with a fresh browser + login
  (3 attempts for create, 4 for download). Login/2FA, rate-limit, and config
  errors are not retried.
- If Atlassian refuses a new backup (one already in progress / cooldown),
  stage 1 exits WARNING and stage 2 still downloads whatever backup is
  available.
- On failure a screenshot is saved to `JIRA_BACKUP_DIR` (`debug_*.png`) with
  any typed TOTP code blanked first.

## Security notes

- `jira.container.env` / `.env` hold live credentials — keep them `0600`,
  never commit them (`.gitignore` covers both).
- Secrets are never logged; debug screenshots blank the TOTP field first.
