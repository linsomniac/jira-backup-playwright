#  Image for the Jira Cloud backup tool (Playwright-driven, see README.md).
#
#  The base image ships the Chromium browser (/ms-playwright) + system libraries,
#  but NOT the playwright Python package, so install it here pinned to the image
#  version (matching the bundled browsers), plus pyotp for TOTP 2FA. No
#  `playwright install` is needed — PLAYWRIGHT_BROWSERS_PATH=/ms-playwright is
#  already set in the base image.
#
#  AIDEV-NOTE: keep PLAYWRIGHT_VERSION and the pip pin in lockstep — the python
#  package version must match the browsers bundled in the base image.
ARG PLAYWRIGHT_VERSION=1.55.0
FROM mcr.microsoft.com/playwright/python:v${PLAYWRIGHT_VERSION}-noble
ARG PLAYWRIGHT_VERSION

RUN python3 -m pip install --no-cache-dir --break-system-packages \
      playwright==${PLAYWRIGHT_VERSION} pyotp \
    && python3 -c "from playwright.sync_api import sync_playwright; print('playwright import OK')"

WORKDIR /app
COPY jira_common.py jira_backup.py jira_download.py run_it /app/
RUN chmod +x /app/run_it
