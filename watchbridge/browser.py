"""Playwright browser ownership for one persistent profile and optional remote sign-in."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

from .config import Config
from .extractor import ExtractionError, ExtractionResult, extract_keep_watching

LOG = logging.getLogger("watchbridge.browser")

LAUNCH_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--window-size=1440,900",
]


class ParamountBrowser:
    """One Chromium at a time, using the profile volume.

    Normal polls launch headless and close the browser. Remote-view mode keeps a
    headed browser open on Xvfb so the user can sign in; scheduled polls are
    paused by the daemon while that view is active.
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._playwright: Any = None
        self._context: Any = None
        self._page: Any = None

    @property
    def remote_open(self) -> bool:
        return self._context is not None

    def _launch(self, headless: bool) -> Any:
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:  # pragma: no cover - depends on container image
            raise ExtractionError(f"Playwright is not available: {exc}") from exc
        self._playwright = sync_playwright().start()
        try:
            return self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.cfg.chromium_profile_dir),
                headless=headless,
                args=LAUNCH_ARGS,
                viewport={"width": 1440, "height": 900},
                timeout=self.cfg.page_timeout_ms,
            )
        except Exception as exc:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None
            raise ExtractionError(f"browser launch failed: {exc}") from exc

    def start_remote(self) -> None:
        display = os.environ.get("DISPLAY")
        if not display:
            raise ExtractionError("remote view needs DISPLAY (run under Xvfb/supervisord)")
        # Xvfb and the daemon start together under supervisord. Wait briefly for the display socket.
        match = display.rsplit(":", 1)[-1].split(".", 1)[0]
        if match.isdigit():
            x_socket = Path(f"/tmp/.X11-unix/X{match}")
            deadline = time.monotonic() + 12.0
            while not x_socket.exists() and time.monotonic() < deadline:
                time.sleep(0.25)
        context = self._launch(headless=False)
        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(self.cfg.page_timeout_ms)
        self._context = context
        self._page = page
        try:
            page.goto(self.cfg.base_url, wait_until="domcontentloaded", timeout=self.cfg.page_timeout_ms)
        except Exception as exc:
            LOG.warning("initial remote-view navigation did not finish: %s", _short_error(exc))
        try:
            page.wait_for_timeout(1500)
        except Exception:
            pass

    def _wait_for_app(self, page: Any) -> None:
        deadline = time.monotonic() + max(0.0, self.cfg.settle_seconds)
        expected = self.cfg.profile_name
        js = r"""
        (expected) => {
          const text = ((document.body && (document.body.innerText || document.body.textContent)) || "");
          const url = String(location.href || "");
          return {
            expected: text.toUpperCase().includes(String(expected || "").toUpperCase()),
            keepWatching: /keep watching/i.test(text),
            password: !!document.querySelector('input[type="password"]'),
            loginUrl: /(?:login|signin|sign-in|auth)/i.test(url),
          };
        }
        """
        while True:
            try:
                state = page.evaluate(js, expected)
                if state.get("expected") or state.get("keepWatching") or state.get("password") or state.get("loginUrl"):
                    try:
                        page.wait_for_timeout(1200)
                    except Exception:
                        pass
                    return
            except Exception:
                pass
            if time.monotonic() >= deadline:
                return
            try:
                page.wait_for_timeout(750)
            except Exception:
                return

    def _capture_page(self, page: Any) -> ExtractionResult:
        page.set_default_timeout(self.cfg.page_timeout_ms)
        try:
            page.goto(self.cfg.base_url, wait_until="domcontentloaded", timeout=self.cfg.page_timeout_ms)
        except Exception as exc:
            # A slow page can time out after the DOM is already usable. Inspect it once; never retry.
            LOG.warning("home navigation did not finish cleanly: %s", _short_error(exc))
            try:
                if not page.url or page.url == "about:blank":
                    raise ExtractionError(f"failed to open Paramount+ Home: {_short_error(exc)}") from exc
            except ExtractionError:
                raise
            except Exception as inspect_exc:
                raise ExtractionError(f"failed to open Paramount+ Home: {_short_error(exc)}") from inspect_exc
        self._wait_for_app(page)
        return extract_keep_watching(page, self.cfg)

    def capture(self) -> ExtractionResult:
        """One Home load. Uses the open remote browser when present, else headless."""
        if self._context is not None:
            try:
                page = self._page if self._page and not self._page.is_closed() else self._context.new_page()
            except Exception as exc:
                raise ExtractionError(f"remote browser page is not usable: {_short_error(exc)}") from exc
            self._page = page
            return self._capture_page(page)

        context = self._launch(headless=True)
        self._context = context
        try:
            page = context.pages[0] if context.pages else context.new_page()
            self._page = page
            return self._capture_page(page)
        finally:
            self.close()

    def close(self) -> None:
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
        self._context = None
        self._page = None
        self._playwright = None


def _short_error(exc: BaseException) -> str:
    text = str(exc).replace("\n", " ").strip()
    return text[:300] or exc.__class__.__name__
