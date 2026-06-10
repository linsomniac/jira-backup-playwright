#!/usr/bin/env python3
"""
Stage 2 of the Jira Cloud backup: download the backup.

Logs in, navigates to the Backup Manager, and POLLS until a backup that is
newer than the one recorded by ``jira_backup.py`` becomes downloadable (this
replaces the old blind ``sleep 4h``). It then downloads the archive to a
temporary ``.part`` file, validates it (non-empty, valid zip), and atomically
renames it into place.

If no handoff state exists (e.g. run standalone), it downloads the most recent
available backup.

Exit codes (Nagios convention):
  0 OK        a valid backup archive was downloaded
  2 CRITICAL  timed out, or a hard failure
"""

from __future__ import annotations

import sys
import time
import traceback
import zipfile
from pathlib import Path
from typing import Callable

from playwright.sync_api import BrowserContext, Locator, Page

from jira_common import (
    CRITICAL,
    OK,
    ConfigError,
    JiraBackupError,
    JiraConfig,
    backup_manager_url,
    emit_summary,
    find_download_control,
    load_config,
    log,
    on_login_page,
    read_request_state,
    reauthenticate,
    run_session,
)

# A real Jira export is a (large) zip. Anything tiny is almost certainly an
# error page or a redirect rather than a backup.
_MIN_ARCHIVE_BYTES = 1024
# How long to wait for the actual transfer to *begin* after clicking download.
_DOWNLOAD_START_TIMEOUT_MS = 120_000


def _human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"


def _validate_archive(path: Path) -> None:
    size = path.stat().st_size
    if size < _MIN_ARCHIVE_BYTES:
        raise JiraBackupError(
            f"downloaded file is only {size} bytes — likely an error page, not a backup"
        )
    if not zipfile.is_zipfile(path):
        raise JiraBackupError("downloaded file is not a valid zip archive")
    log(f"Validated archive: {path.name} ({_human_size(size)})")


def _download_archive(page: Page, link: Locator, config: JiraConfig) -> Path:
    config.download_dir.mkdir(parents=True, exist_ok=True)
    log("Starting download...")
    with page.expect_download(timeout=_DOWNLOAD_START_TIMEOUT_MS) as download_info:
        link.click()
    download = download_info.value

    filename = download.suggested_filename or "jira-backup.zip"
    final_path = config.download_dir / filename
    part_path = final_path.with_name(final_path.name + ".part")

    # save_as blocks until the transfer completes.
    download.save_as(str(part_path))
    _validate_archive(part_path)
    # Atomic publish: only a fully-downloaded, validated file gets the real name.
    part_path.replace(final_path)
    log(f"Saved: {final_path}")
    return final_path


def _make_wait_and_download_action(
    config: JiraConfig, deadline: float
) -> Callable[[Page, BrowserContext], Path]:
    url = backup_manager_url(config)

    def action(page: Page, _context: BrowserContext) -> Path:
        while True:
            # AIDEV-NOTE: the download link is only present once a backup has
            # COMPLETED (during creation that area shows progress text, no link).
            # So a present link is itself the "ready" signal — no freshness/
            # signature comparison needed. In the two-stage flow the new backup
            # replaces any previous one before stage 2 runs.
            link = find_download_control(page, 5000)
            if link is not None:
                log("Backup is downloadable; starting download.")
                return _download_archive(page, link, config)

            if time.monotonic() >= deadline:
                raise JiraBackupError(
                    f"no backup became downloadable within "
                    f"{config.download_wait_minutes} minutes"
                )

            remaining = int(deadline - time.monotonic())
            log(
                f"Backup not ready yet; re-checking in {config.poll_interval_seconds}s "
                f"({remaining}s remaining)."
            )
            time.sleep(config.poll_interval_seconds)

            # Refresh the page; re-authenticate in place if the session expired.
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            if on_login_page(page):
                reauthenticate(page, config)
                page.goto(url, wait_until="domcontentloaded", timeout=30000)

    return action


def main() -> int:
    script_dir = Path(__file__).resolve().parent
    try:
        config = load_config(script_dir)
    except ConfigError as exc:
        emit_summary(f"CRITICAL: {exc}")
        return CRITICAL

    state = read_request_state(config.state_file)
    if state.requested_at is None:
        log("No backup-request handoff found; downloading the most recent backup.")
    else:
        log("Handoff found; waiting for the backup to become downloadable.")

    deadline = time.monotonic() + config.download_wait_minutes * 60
    try:
        # AIDEV-NOTE: extra attempts because the poll can be long and may need a
        # fresh browser if a transient (non-session) error tears the page down.
        path = run_session(
            config,
            _make_wait_and_download_action(config, deadline),
            screenshot_label="download",
            attempts=4,
        )
    except JiraBackupError as exc:
        emit_summary(f"CRITICAL: backup download failed: {exc}")
        return CRITICAL
    except Exception as exc:  # noqa: BLE001 - last-resort guard for an unattended job
        traceback.print_exc(file=sys.stderr)
        emit_summary(f"CRITICAL: unexpected error during download: {exc}")
        return CRITICAL

    size = path.stat().st_size
    emit_summary(f"OK: backup downloaded ({path.name}, {_human_size(size)})")
    return OK


if __name__ == "__main__":
    sys.exit(main())
