#!/usr/bin/env python3
"""
Stage 1 of the Jira Cloud backup: create a new backup.

Logs in, navigates to the Backup Manager, optionally ticks "include
attachments", clicks "Create backup for cloud", and confirms a NEW backup
actually started (detecting Atlassian's ~48h cooldown). It records a handoff
state file so stage 2 (``jira_download.py``) can wait for and download the
freshly-created backup. It does NOT download anything itself.

Exit codes (Nagios convention):
  0 OK        a new backup was confirmed started
  1 WARNING   rate-limited, or the click could not be confirmed
  2 CRITICAL  a hard failure (login, missing controls, etc.)
"""

from __future__ import annotations

import sys
import time
import traceback
from pathlib import Path
from typing import Callable, Optional

from playwright.sync_api import BrowserContext, Error as PlaywrightError, Page

from jira_common import (
    CRITICAL,
    OK,
    WARNING,
    ConfigError,
    JiraBackupError,
    JiraConfig,
    RateLimitedError,
    click_first,
    emit_summary,
    load_config,
    log,
    run_session,
    wait_for_any_visible,
    write_request_state,
)

# AIDEV-NOTE: selectors verified against the live CloudExport.jspa (2026-06-05).
# The create control is <input type=submit id=submit-cloud-new>. The attachments
# checkbox is <input type=checkbox id=cbAttachmentsCloud name=cbAttachments>.
# When a backup runs, the (initially display:none) #ondemandcloudresultform is
# shown and contains .aui-progress-indicator and the download span
# #cloudBackupLocation. VERIFY if Jira changes this page.
_CREATE_BUTTON_ID = "#submit-cloud-new"
_CREATE_BUTTON_SELECTORS = (
    _CREATE_BUTTON_ID,
    'input[type="submit"][value*="Create backup for cloud" i]',
    'button:has-text("Create backup for cloud")',
    'input[type="submit"][value*="backup" i]',
)
# AIDEV-NOTE: no live 48h-cooldown state was observed (back-to-back creates were
# allowed; the Create button only disables while a backup is in progress). These
# narrow text phrases are a best-effort secondary signal should a cooldown page
# ever appear — deliberately specific so they cannot match the page's descriptive
# blurb ("You can keep this backup locally or import it into…"). VERIFY if seen.
_RATE_LIMIT_SELECTORS = (
    "text=/create another backup/i",
    "text=/create your next backup/i",
    "text=/once every 48 hours/i",
    "text=/backup can be created (again )?(in|after|on)/i",
)
# Started = the result form / progress indicator becomes visible after clicking.
_PROGRESS_SELECTORS = (
    "#ondemandcloudresultform .aui-progress-indicator",
    "#ondemandcloudresultform",
    ".aui-progress-indicator",
)
_ATTACHMENT_CHECKBOX_SELECTORS = (
    "#cbAttachmentsCloud",
    'input[type="checkbox"][name="cbAttachments"]',
    'input[type="checkbox"][id*="attachments" i]',
    'input[type="checkbox"][name*="attachments" i]',
)


def _ensure_attachments(page: Page, config: JiraConfig) -> None:
    if not config.include_attachments:
        return
    checkbox = wait_for_any_visible(page, _ATTACHMENT_CHECKBOX_SELECTORS, 5000)
    if checkbox is None:
        # AIDEV-NOTE: do not fail the run, but make the wrong-config risk loud.
        log(
            "WARNING: 'include attachments' was requested but the checkbox was "
            "not found; the backup may NOT include attachments."
        )
        return
    try:
        if not checkbox.is_checked():
            checkbox.check()
            log("Enabled 'include attachments'.")
        else:
            log("'include attachments' already enabled.")
    except PlaywrightError as exc:
        log(f"WARNING: could not set the attachments checkbox: {exc}")


def _check_rate_limited(page: Page) -> None:
    # Primary signal: the Create button is present but disabled. Live testing
    # showed Atlassian disables it while a backup is IN PROGRESS — back-to-back
    # creates after completion WERE allowed, so no 48h cooldown-disable was
    # observed on this instance. Either way, don't click a disabled button; the
    # download stage still fetches whatever backup results.
    button = page.locator(_CREATE_BUTTON_ID).first
    try:
        if button.count() > 0 and button.is_disabled():
            if _progress_visible(page, 1500):
                raise RateLimitedError("a backup is already in progress")
            detail = _rate_limit_message(page) or (
                "the 'Create backup for cloud' button is disabled "
                "(the ~48h cooldown is active, or a backup is in progress)"
            )
            raise RateLimitedError(detail)
    except PlaywrightError:
        pass
    # Secondary: an explicit cooldown message (narrow phrasings only).
    message = _rate_limit_message(page)
    if message is not None:
        raise RateLimitedError(message)


def _rate_limit_message(page: Page) -> Optional[str]:
    banner = wait_for_any_visible(page, _RATE_LIMIT_SELECTORS, 2000)
    if banner is None:
        return None
    try:
        return banner.inner_text().strip()[:200] or "backup creation is in cooldown"
    except PlaywrightError:
        return "backup creation is in cooldown"


def _progress_visible(page: Page, timeout_ms: int = 1500) -> bool:
    return wait_for_any_visible(page, _PROGRESS_SELECTORS, timeout_ms) is not None


def _confirm_started(page: Page, config: JiraConfig) -> bool:
    """Return True if an in-progress indicator appears within the configured
    window, proving a new backup actually started."""
    return _progress_visible(page, config.create_confirm_seconds * 1000)


def _make_create_action(
    config: JiraConfig,
) -> Callable[[Page, BrowserContext], bool]:
    """Build the create-backup action. Returns ``confirmed`` (a new backup
    was observed to start).

    ``clicked`` is held across run_session retries so we never click Create
    twice: if an earlier attempt already clicked and a backup is now in progress,
    a retry just confirms rather than re-submitting.
    """
    clicked = False

    def action(page: Page, _context: BrowserContext) -> bool:
        nonlocal clicked

        # Retry-safety: if an earlier attempt already clicked Create and a backup
        # is now in progress, do NOT click again (avoids a duplicate request or
        # tripping the cooldown). Only applies on a retry — never the first pass.
        if clicked and _progress_visible(page):
            log("Backup already started by an earlier attempt; not re-clicking.")
            return True

        _ensure_attachments(page, config)
        _check_rate_limited(page)

        log("Clicking 'Create backup for cloud'...")
        click_first(page, _CREATE_BUTTON_SELECTORS, "create backup")
        clicked = True

        confirmed = _confirm_started(page, config)
        if confirmed:
            log("Confirmed: a new backup is in progress.")
        else:
            log("Could not confirm an in-progress indicator after clicking Create.")
        return confirmed

    return action


def main() -> int:
    script_dir = Path(__file__).resolve().parent
    try:
        config = load_config(script_dir)
    except ConfigError as exc:
        emit_summary(f"CRITICAL: {exc}")
        return CRITICAL

    requested_at = time.time()
    try:
        confirmed = run_session(
            config, _make_create_action(config), screenshot_label="backup"
        )
    except RateLimitedError as exc:
        # No NEW backup, but the existing one is still worth fetching: the
        # download stage simply grabs whatever backup is currently downloadable.
        try:
            write_request_state(config.state_file, requested_at)
        except OSError as state_exc:
            log(f"WARNING: could not write handoff state file: {state_exc}")
        emit_summary(f"WARNING: no new backup created (rate-limited): {exc}")
        return WARNING
    except JiraBackupError as exc:
        emit_summary(f"CRITICAL: backup creation failed: {exc}")
        return CRITICAL
    except Exception as exc:  # noqa: BLE001 - last-resort guard for an unattended job
        traceback.print_exc(file=sys.stderr)
        emit_summary(f"CRITICAL: unexpected error during backup creation: {exc}")
        return CRITICAL

    try:
        write_request_state(config.state_file, requested_at)
    except OSError as exc:
        log(f"WARNING: could not write handoff state file: {exc}")

    if confirmed:
        emit_summary("OK: new Jira backup creation started")
        return OK
    emit_summary(
        "WARNING: clicked 'Create backup' but could not confirm it started "
        "(verify manually / check selectors)"
    )
    return WARNING


if __name__ == "__main__":
    sys.exit(main())
