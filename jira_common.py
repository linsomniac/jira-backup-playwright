#!/usr/bin/env python3
"""
Shared helpers for the Jira Cloud backup automation scripts.

This module centralises everything that ``jira_backup.py`` and ``jira_download.py``
have in common: configuration loading (including a zero-dependency ``.env``
loader), the Atlassian login + 2FA flow, navigation to the Backup Manager,
robust "wait for one of these selectors" helpers, browser-session lifecycle with
retries, and Nagios-style status reporting.

Design notes for unattended (cron) operation:
- Diagnostic/progress output goes to STDERR via ``log()``.  Each top-level
  script prints exactly ONE concise summary line to STDOUT and exits with a
  Nagios-style code (0=OK, 1=WARNING, 2=CRITICAL, 3=UNKNOWN) so the surrounding
  nagios wrapper can forward a single passive result to Icinga.
- Secrets are NEVER printed (no logging of the password or generated TOTP code).
- Waiting is done with real polling loops (``wait_for_any_visible``), not the
  ``Locator.is_visible(timeout=...)`` argument, which Playwright IGNORES.
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence, TypeVar

import pyotp
from playwright.sync_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Locator,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

T = TypeVar("T")

# Nagios / Icinga plugin exit codes.
OK = 0
WARNING = 1
CRITICAL = 2
UNKNOWN = 3

# AIDEV-NOTE: The Backup Manager lives at this admin path. If the session is not
# authenticated (or the account lacks admin rights) Jira redirects to login.
CLOUD_EXPORT_PATH = "/secure/admin/CloudExport.jspa"


# --------------------------------------------------------------------------- #
# Exceptions
# --------------------------------------------------------------------------- #
class JiraBackupError(Exception):
    """A non-retryable failure in the backup workflow (maps to CRITICAL)."""


class ConfigError(JiraBackupError):
    """Missing or invalid configuration."""


class LoginError(JiraBackupError):
    """Login / 2FA / authorization failure (retrying will not help)."""


class RateLimitedError(JiraBackupError):
    """A new backup cannot be created right now — typically because one is
    already in progress (the Create button is disabled), or an Atlassian cooldown
    applies. The existing/in-progress backup can still be downloaded."""


# --------------------------------------------------------------------------- #
# Logging / status reporting
# --------------------------------------------------------------------------- #
def log(message: str) -> None:
    """Write a diagnostic/progress line to STDERR (never STDOUT)."""
    print(message, file=sys.stderr, flush=True)


def emit_summary(message: str) -> None:
    """Write the single machine-facing summary line to STDOUT."""
    print(message, flush=True)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
def load_dotenv(path: Path) -> None:
    """
    Minimal, dependency-free ``.env`` loader.

    Parses ``KEY=VALUE`` lines, tolerates a leading ``export``, and strips one
    layer of matching surrounding single/double quotes. Real environment
    variables already set take precedence (``setdefault``), so production can
    override the file. Lines that are blank or start with ``#`` are ignored.

    AIDEV-NOTE: intentionally does NOT handle multi-line values, escape
    sequences, or variable interpolation. Keep .env simple.
    """
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def _getenv_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _getenv_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


@dataclass
class JiraConfig:
    jira_url: str
    username: str
    password: str
    totp_secret: Optional[str]
    headless: bool
    include_attachments: bool
    download_dir: Path  # where the actual backup archive is saved
    debug_dir: Path  # where debug screenshots are saved
    state_file: Path  # handoff between the create and download stages
    create_confirm_seconds: int
    download_wait_minutes: int
    poll_interval_seconds: int
    # AIDEV-NOTE: optional browser overrides. On NixOS the bundled Playwright
    # Chromium will not run; point at a system browser via JIRA_BROWSER_EXECUTABLE
    # (e.g. /run/current-system/sw/bin/google-chrome) or JIRA_BROWSER_CHANNEL=chrome.
    browser_channel: Optional[str]
    browser_executable: Optional[str]


def load_config(script_dir: Path) -> JiraConfig:
    """
    Load and validate configuration from the environment.

    ``script_dir`` is used to anchor the default ``.env`` location and the
    handoff state file so the two stages agree regardless of the working
    directory cron happens to use.
    """
    load_dotenv(script_dir / ".env")

    jira_url = os.getenv("JIRA_URL")
    username = os.getenv("JIRA_USERNAME")
    password = os.getenv("JIRA_PASSWORD")
    missing = [
        name
        for name, value in (
            ("JIRA_URL", jira_url),
            ("JIRA_USERNAME", username),
            ("JIRA_PASSWORD", password),
        )
        if not value
    ]
    if missing:
        raise ConfigError(
            "missing required environment variables: " + ", ".join(missing)
        )
    assert jira_url and username and password  # for type-checkers

    download_dir = Path(os.getenv("JIRA_DOWNLOAD_DIR", str(Path.cwd())))
    debug_dir = Path(os.getenv("JIRA_BACKUP_DIR", str(script_dir / "backups")))
    state_file = Path(
        os.getenv("JIRA_STATE_FILE", str(script_dir / ".backup_state.json"))
    )

    return JiraConfig(
        jira_url=jira_url,
        username=username,
        password=password,
        totp_secret=os.getenv("JIRA_TOTP_SECRET") or None,
        headless=_getenv_bool("JIRA_HEADLESS", True),
        include_attachments=_getenv_bool("JIRA_INCLUDE_ATTACHMENTS", True),
        download_dir=download_dir,
        debug_dir=debug_dir,
        state_file=state_file,
        create_confirm_seconds=_getenv_int("JIRA_CREATE_CONFIRM_SECONDS", 120),
        download_wait_minutes=_getenv_int("JIRA_DOWNLOAD_WAIT_MINUTES", 240),
        poll_interval_seconds=_getenv_int("JIRA_POLL_INTERVAL_SECONDS", 30),
        browser_channel=os.getenv("JIRA_BROWSER_CHANNEL") or None,
        browser_executable=os.getenv("JIRA_BROWSER_EXECUTABLE") or None,
    )


# --------------------------------------------------------------------------- #
# Handoff state between the two stages
# --------------------------------------------------------------------------- #
@dataclass
class RequestState:
    """What the create stage records for the download stage.

    AIDEV-NOTE: freshness is NOT tracked by a backup "signature". Live testing
    showed that while a backup is being created, #cloudBackupLocation shows
    progress text with NO download <a> link — the link only appears on
    completion. So "a download link is present" is itself the completion signal,
    and the old link is never visible during a new backup. requested_at is kept
    only for diagnostics/logging.
    """

    requested_at: Optional[float]


def write_request_state(state_file: Path, requested_at: float) -> None:
    # Write atomically (tmp + replace) so a crash mid-write cannot leave a
    # half-written/garbled state file for the download stage to choke on.
    payload = json.dumps({"requested_at": requested_at})
    tmp = state_file.with_name(state_file.name + ".tmp")
    tmp.write_text(payload)
    tmp.replace(state_file)
    log(f"Wrote backup-request state to {state_file}")


def read_request_state(state_file: Path) -> RequestState:
    empty = RequestState(requested_at=None)
    try:
        data = json.loads(state_file.read_text())
    except (OSError, ValueError) as exc:
        log(f"(no usable handoff state: {exc})")
        return empty
    if not isinstance(data, dict):
        log("(handoff state file is not a JSON object; ignoring)")
        return empty
    requested = data.get("requested_at")
    try:
        requested_at = float(requested) if requested is not None else None
    except (TypeError, ValueError):
        requested_at = None
    return RequestState(requested_at=requested_at)


# --------------------------------------------------------------------------- #
# Playwright helpers
# --------------------------------------------------------------------------- #
def wait_for_any_visible(
    page: Page, selectors: Sequence[str], timeout_ms: int
) -> Optional[Locator]:
    """
    Poll ``selectors`` until one resolves to a visible element, or until
    ``timeout_ms`` elapses. Returns the matching locator, or ``None``.

    AIDEV-NOTE: this is the CORRECT way to wait — Playwright's
    ``Locator.is_visible(timeout=...)`` ignores its timeout and returns
    immediately, so the timeout must be enforced by this loop.
    """
    deadline = time.monotonic() + timeout_ms / 1000.0
    while True:
        for selector in selectors:
            locator = page.locator(selector).first
            try:
                if locator.count() > 0 and locator.is_visible():
                    return locator
            except PlaywrightError:
                continue
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.5)


def click_first(
    page: Page, selectors: Sequence[str], what: str, timeout_ms: int = 15000
) -> Locator:
    """Click the first visible element among ``selectors`` (waiting up to
    ``timeout_ms``). Raises ``JiraBackupError`` if none becomes visible."""
    locator = wait_for_any_visible(page, selectors, timeout_ms)
    if locator is None:
        raise JiraBackupError(f"could not find the {what} control")
    locator.click()
    return locator


def _blank_totp_fields(page: Page) -> None:
    # AIDEV-NOTE: the TOTP field is a plain text/tel input, so a code typed into
    # it is rendered in cleartext. Blank it before any screenshot so a debug
    # capture taken on a 2FA-stage failure cannot persist the live code to disk.
    for selector in _TOTP_SELECTORS:
        locator = page.locator(selector).first
        try:
            if locator.count() > 0:
                locator.fill("")
        except PlaywrightError:
            continue


def save_debug_screenshot(page: Optional[Page], debug_dir: Path, name: str) -> None:
    if page is None:
        return
    try:
        _blank_totp_fields(page)
        debug_dir.mkdir(parents=True, exist_ok=True)
        path = debug_dir / f"debug_{name}.png"
        page.screenshot(path=str(path))
        log(f"Saved debug screenshot: {path}")
    except Exception as exc:  # screenshots are best-effort diagnostics only
        log(f"(could not save debug screenshot: {exc})")


def launch_browser(playwright: Playwright, config: JiraConfig) -> Browser:
    # AIDEV-NOTE: --no-sandbox / --disable-dev-shm-usage make headless Chromium
    # reliable under cron and inside containers (no /dev/shm, no user namespace).
    # channel/executable_path default to None (bundled Chromium) unless overridden
    # for environments where the bundled browser won't run (e.g. NixOS).
    try:
        return playwright.chromium.launch(
            headless=config.headless,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
            channel=config.browser_channel,
            executable_path=config.browser_executable,
        )
    except PlaywrightError as exc:
        if "Executable doesn't exist" in str(exc):
            raise JiraBackupError(
                "Playwright browser is not installed. Run: "
                "playwright install chromium  (on Ubuntu also: playwright install-deps)"
            ) from exc
        raise


# --------------------------------------------------------------------------- #
# Login flow
# --------------------------------------------------------------------------- #
_USERNAME_SELECTORS = (
    'input[name="username"]',
    'input[type="email"]',
    "input#username",
)
_PASSWORD_SELECTORS = (
    'input[name="password"]',
    'input[type="password"]',
    "input#password",
)
# AIDEV-NOTE: verified against the live id.atlassian.com MFA page. The TOTP input
# (id two-step-verification-otp-code-input, name otpCode, type tel) only appears
# AFTER selecting "Use authenticator app" — the page defaults to a security-key
# prompt with no text input. See _handle_2fa.
_TOTP_SELECTORS = (
    "#two-step-verification-otp-code-input",
    'input[name="otpCode"]',
    'input[name="token"]',
    'input[name="otp"]',
    'input[type="tel"]',
    'input[autocomplete="one-time-code"]',
    'input[inputmode="numeric"]',
    'input[placeholder*="code" i]',
)
_USE_AUTHENTICATOR_SELECTORS = (
    'button:has-text("Use authenticator app")',
    'a:has-text("Use authenticator app")',
    'button:has-text("Enter a verification code")',
    'button:has-text("verification code")',
    'button:has-text("Use a different method")',
)
_NAV_SELECTORS = (
    "nav",
    '[role="navigation"]',
    '[data-vc*="atlassian-navigation"]',
    "#jira-frontend",
)
_LOGIN_ERROR_SELECTORS = (
    '[role="alert"]',
    '[data-testid*="error" i]',
    "#errorMessage",
    ".error-message",
    "text=/incorrect|couldn.?t|invalid|wrong|try again|not recogni[sz]ed/i",
)


def _read_login_error(page: Page) -> Optional[str]:
    for selector in _LOGIN_ERROR_SELECTORS:
        locator = page.locator(selector).first
        try:
            if locator.count() > 0 and locator.is_visible():
                text = locator.inner_text().strip()
                if text:
                    return text[:200]
        except PlaywrightError:
            continue
    return None


def _resolve_totp_code(config: JiraConfig) -> str:
    if config.totp_secret:
        # AIDEV-NOTE: never log the generated code. Correctness depends on the
        # host clock being NTP-accurate (TOTP is time-based).
        return pyotp.TOTP(config.totp_secret).now()
    if not sys.stdin.isatty():
        raise LoginError(
            "2FA is required but JIRA_TOTP_SECRET is not set and there is no "
            "interactive terminal (unattended run cannot prompt for a code)"
        )
    return input("Enter the 6-digit TOTP code: ").strip()


def login(page: Page, config: JiraConfig) -> None:
    """Perform the full Atlassian login (username, password, optional 2FA) and
    confirm it succeeded. Raises ``LoginError`` on any authentication problem."""
    log("Logging in...")

    user_field = wait_for_any_visible(page, _USERNAME_SELECTORS, 20000)
    if user_field is None:
        # AIDEV-NOTE: a re-auth / step-up screen (after a session lapses) can show
        # the password field only, with the username remembered. Treat a missing
        # username field as fatal ONLY if there is also no password field.
        if wait_for_any_visible(page, _PASSWORD_SELECTORS, 2000) is None:
            raise LoginError(
                "the username/email field never appeared on the login page"
            )
        log("Username step skipped (password-only re-auth screen).")
    else:
        user_field.fill(config.username)
        click_first(
            page,
            ('button[type="submit"]', 'button:has-text("Continue")', "#login-submit"),
            "continue (username)",
        )

    password_field = wait_for_any_visible(page, _PASSWORD_SELECTORS, 20000)
    if password_field is None:
        detail = _read_login_error(page)
        raise LoginError(
            detail
            or "the password field never appeared (unknown account, or an SSO "
            "redirect this script does not handle)"
        )
    password_field.fill(config.password)
    click_first(
        page,
        ('button[type="submit"]', 'button:has-text("Log in")', "#login-submit"),
        "log in",
    )

    # AIDEV-NOTE: let the MFA page fully settle before interacting. Submitting
    # into a half-loaded MFA transaction can bounce back to the start with "your
    # login request has expired"; a brief settle (mirroring the flow that worked
    # in testing) avoids that race.
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15000)
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(1500)

    _handle_2fa(page, config)
    _confirm_login(page)


def _handle_2fa(page: Page, config: JiraConfig) -> None:
    # AIDEV-NOTE: the MFA page usually defaults to a security-key prompt (no text
    # input), so check briefly for a TOTP field, then switch methods if absent.
    # Keep this initial wait short — a long dead-wait here risks the login
    # transaction token expiring before we submit the code.
    totp_field = wait_for_any_visible(page, _TOTP_SELECTORS, 3000)
    if totp_field is None:
        # The MFA page may default to another method (e.g. a security key) with
        # no text input. If so, switch to the authenticator-app method to reveal
        # the TOTP field, then wait for it.
        switch = wait_for_any_visible(page, _USE_AUTHENTICATOR_SELECTORS, 4000)
        if switch is not None:
            log("Selecting 'Use authenticator app' for 2FA.")
            switch.click()
            # Let the method-switch transaction settle before entering the code.
            page.wait_for_timeout(1500)
            totp_field = wait_for_any_visible(page, _TOTP_SELECTORS, 10000)
    if totp_field is None:
        log("No 2FA prompt detected; continuing.")
        return
    log("2FA prompt detected; entering TOTP code.")
    totp_field.fill(_resolve_totp_code(config))
    click_first(
        page,
        (
            'button[type="submit"]',
            'button:has-text("Verify")',
            'button:has-text("Continue")',
            'button:has-text("Submit")',
        ),
        "verify 2FA",
    )


def _confirm_login(page: Page) -> None:
    try:
        page.wait_for_load_state("domcontentloaded", timeout=30000)
    except PlaywrightTimeoutError:
        pass
    if wait_for_any_visible(page, _NAV_SELECTORS, 25000) is not None:
        log("Login confirmed.")
        return
    detail = _read_login_error(page)
    raise LoginError(
        detail
        or "login did not complete (no Jira navigation appeared) — possible bad "
        "credentials, a security challenge, or SSO"
    )


def backup_manager_url(config: JiraConfig) -> str:
    return config.jira_url.rstrip("/") + CLOUD_EXPORT_PATH


def on_login_page(page: Page, timeout_ms: int = 2000) -> bool:
    """True if the page currently shows a login form (session expired)."""
    return (
        wait_for_any_visible(
            page, _USERNAME_SELECTORS + _PASSWORD_SELECTORS, timeout_ms
        )
        is not None
    )


def open_backup_manager(page: Page, config: JiraConfig) -> None:
    url = backup_manager_url(config)
    log(f"Opening Backup Manager: {url}")
    page.goto(url, wait_until="domcontentloaded", timeout=30000)
    # If we land back on a login form, the session/admin rights are the problem.
    if on_login_page(page, 3000):
        raise LoginError(
            "redirected to login when opening the Backup Manager — the session "
            "expired or the account lacks site-admin rights"
        )


# AIDEV-NOTE: verified against the live CloudExport.jspa. When a backup is ready,
# the download link is rendered inside the (initially display:none) result form
# #ondemandcloudresultform, in the span #cloudBackupLocation. is_visible() gates
# on that form being shown, which is exactly "a backup is downloadable". The
# generic fallbacks remain in case the markup shifts. VERIFY if Jira changes it.
DOWNLOAD_SELECTORS = (
    "#cloudBackupLocation a[href]",
    "#cloudBackupLocation a",
    'a:has-text("Download backup file")',
    'a:has-text("Download cloud backup")',
    'a[href*="download" i][href*="backup" i]',
    'a[href*="download" i]',
    'a:has-text("Download")',
)


def find_download_control(page: Page, timeout_ms: int = 5000) -> Optional[Locator]:
    # AIDEV-NOTE: this matches the download <a> inside #cloudBackupLocation, which
    # is ONLY present once a backup has completed (during creation that span holds
    # progress text and no link). So a non-None result means "a backup is ready to
    # download" — that is the completion signal the download stage waits for.
    return wait_for_any_visible(page, DOWNLOAD_SELECTORS, timeout_ms)


def reauthenticate(page: Page, config: JiraConfig) -> None:
    """Re-run the login flow in place (used when a long poll outlives the
    session). Assumes the page is currently showing the login form."""
    log("Session appears to have expired; re-authenticating...")
    login(page, config)


# --------------------------------------------------------------------------- #
# Session lifecycle with retries
# --------------------------------------------------------------------------- #
def run_session(
    config: JiraConfig,
    action: Callable[[Page, BrowserContext], T],
    *,
    attempts: int = 3,
    screenshot_label: str = "failure",
) -> T:
    """
    Launch a browser, log in, open the Backup Manager, then run ``action``.

    Transient Playwright errors are retried (fresh browser + fresh login) up to
    ``attempts`` times with linear backoff. Authentication, rate-limit and
    configuration errors are NOT retried (retrying cannot help). A debug
    screenshot is captured on every failure.
    """
    last_error: Optional[Exception] = None
    for attempt in range(1, attempts + 1):
        with sync_playwright() as playwright:
            browser: Optional[Browser] = None
            page: Optional[Page] = None
            try:
                # Launch is INSIDE the try so a transient launch/profile/socket
                # failure is retried like any other transient error.
                browser = launch_browser(playwright, config)
                context = browser.new_context(accept_downloads=True)
                page = context.new_page()
                page.goto(config.jira_url, wait_until="domcontentloaded", timeout=30000)
                login(page, config)
                open_backup_manager(page, config)
                return action(page, context)
            except (LoginError, RateLimitedError, ConfigError):
                save_debug_screenshot(page, config.debug_dir, screenshot_label)
                raise
            except (PlaywrightTimeoutError, PlaywrightError) as exc:
                last_error = exc
                save_debug_screenshot(
                    page, config.debug_dir, f"{screenshot_label}_attempt{attempt}"
                )
                log(f"Transient error (attempt {attempt}/{attempts}): {exc}")
                if attempt >= attempts:
                    raise JiraBackupError(
                        f"failed after {attempts} attempts: {exc}"
                    ) from exc
                time.sleep(5 * attempt)
            finally:
                if browser is not None:
                    try:
                        browser.close()
                    except Exception:
                        pass
    # Loop always returns or raises; this satisfies the type checker.
    raise JiraBackupError(str(last_error) if last_error else "session failed")
