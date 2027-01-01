import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime
from time import monotonic
from typing import Optional

from playwright.async_api import (
    async_playwright,
    Browser,
    Page,
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
)

from .config import DeilabsConfig, DEILABS_URL, LAB_IN_OUT_URL
from .selectors import LAB_SELECTORS, ENTER_BUTTON_SELECTORS, EXIT_BUTTON_SELECTORS
from .logger import Logger


@asynccontextmanager
async def shared_browser():
    """Yield one headless Firefox that several clients can use in turn."""
    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        try:
            yield browser
        finally:
            await browser.close()


class DeilabsClient:
    """
    DeiLabs automation.

    If `browser` is given, the client opens its own isolated context in it and
    leaves it running; otherwise it launches and closes a private browser.
    """

    def __init__(self, config: DeilabsConfig, browser: Optional[Browser] = None):
        self.config = config
        self.browser = browser
        self.page_wait_timeout_ms = int(os.getenv("DEILABS_PAGE_WAIT_TIMEOUT_MS", "8000"))
        self.action_wait_timeout_ms = int(os.getenv("DEILABS_ACTION_WAIT_TIMEOUT_MS", "8000"))
        self.poll_interval_ms = int(os.getenv("DEILABS_POLL_INTERVAL_MS", "250"))
        self.selector_timeout_ms = int(os.getenv("DEILABS_SELECTOR_TIMEOUT_MS", "1200"))
        self.nav_retries = max(0, int(os.getenv("DEILABS_NAV_RETRIES", "2")))
        self.nav_retry_delay_ms = max(0, int(os.getenv("DEILABS_NAV_RETRY_DELAY_MS", "700")))

    # ---------- Helpers ----------
    def _session_expired_message(self) -> str:
        return (
            "Session expired: please login again with "
            f"`deilabs login --user-id {self.config.user_id}`.\n"
            f"If you use the Telegram bot, upload the refreshed `auth_{self.config.user_id}.json` file."
        )

    def _is_retryable_navigation_error(self, exc: Exception) -> bool:
        if isinstance(exc, PlaywrightTimeoutError):
            return True
        msg = str(exc).lower()
        retry_markers = (
            "ns_error_net_interrupt",
            "net::err_",
            "timed out",
            "timeout",
            "temporarily unavailable",
            "connection reset",
            "connection aborted",
            "network changed",
        )
        return any(marker in msg for marker in retry_markers)

    async def _is_session_expired_async(self, page: Page) -> bool:
        url = (page.url or "").lower()
        if "login" in url or "shibboleth" in url:
            return True
        html = (await page.content()).lower()
        return ("session expired" in html) or ("session seems to have expired" in html)

    async def _is_inside_lab_async(self, page: Page) -> bool:
        """Return True if the page indicates that the user is already inside the lab."""
        html = await page.content()
        return ("You have entered the lab" in html) or ("Exit from lab" in html)

    @asynccontextmanager
    async def _async_session_page(self):
        if self.browser is None:
            async with shared_browser() as browser:
                async with self._async_context_page(browser) as page:
                    yield page
            return

        async with self._async_context_page(self.browser) as page:
            yield page

    @asynccontextmanager
    async def _async_context_page(self, browser: Browser):
        context = await browser.new_context(storage_state=self.config.storage_state_path)
        try:
            yield await context.new_page()
        finally:
            await context.close()

    async def _async_wait_until(self, page: Page, predicate, timeout_ms: int) -> bool:
        """Poll an async predicate until it becomes true or timeout expires."""
        deadline = monotonic() + (timeout_ms / 1000.0)
        while monotonic() < deadline:
            try:
                if await predicate():
                    return True
            except Exception:
                pass
            await page.wait_for_timeout(self.poll_interval_ms)
        try:
            return bool(await predicate())
        except Exception:
            return False

    async def _has_lab_select_async(self, page: Page) -> bool:
        """Return True if the lab dropdown is present."""
        for sel in LAB_SELECTORS:
            if await page.query_selector(sel) is not None:
                return True
        return False

    async def _async_wait_for_page_ready(self, page: Page) -> None:
        """Wait for a stable state after opening the in/out page."""
        async def ready() -> bool:
            if await self._is_session_expired_async(page):
                return True
            if await self._are_labs_closed_async(page):
                return True
            if await self._is_inside_lab_async(page):
                return True
            return await self._has_lab_select_async(page)

        await self._async_wait_until(page, ready, timeout_ms=self.page_wait_timeout_ms)

    async def _async_open_lab_page(self, page: Page) -> None:
        attempts = self.nav_retries + 1
        for attempt in range(1, attempts + 1):
            try:
                await page.goto(
                    LAB_IN_OUT_URL,
                    wait_until="domcontentloaded",
                    timeout=self.page_wait_timeout_ms,
                )
                return
            except (PlaywrightError, PlaywrightTimeoutError) as exc:
                if self._is_retryable_navigation_error(exc) and attempt < attempts:
                    Logger.log(
                        "lab_page_retry",
                        f"Navigation error ({attempt}/{attempts}): {exc}",
                        level="WARNING",
                        url=LAB_IN_OUT_URL,
                        user_id=self.config.user_id,
                        success=False,
                    )
                    await page.wait_for_timeout(self.nav_retry_delay_ms * attempt)
                    continue
                raise

    async def save_state_async(self, page: Page, tag: str) -> None:
        """Save screenshot + HTML for debugging."""
        os.makedirs("screenshots", exist_ok=True)
        timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        base = os.path.join("screenshots", f"{timestamp}_{tag}")

        try:
            await page.screenshot(path=f"{base}.png", full_page=True)
            html = await page.content()
            with open(f"{base}.html", "w", encoding="utf-8") as f:
                f.write(html)
            Logger.log(
                "save_state",
                f"Saved screenshot and HTML as {base}.*",
                url=page.url,
                user_id=self.config.user_id,
            )
        except Exception as e:
            Logger.log(
                "save_state_error",
                f"Could not save state: {e}",
                level="ERROR",
                user_id=self.config.user_id,
            )

    async def _enter_lab_async(self, page: Page) -> str:
        """Select the lab and click Enter, with robust fallbacks and logging."""
        select_found = False
        for sel in LAB_SELECTORS:
            try:
                if await page.query_selector(sel) is None:
                    continue
                await page.select_option(sel, label=self.config.lab_name, timeout=self.selector_timeout_ms)
                Logger.log(
                    "select_lab",
                    f"Selected lab '{self.config.lab_name}' via selector {sel}",
                    url=page.url,
                    user_id=self.config.user_id,
                )
                select_found = True
                break
            except Exception:
                continue

        if not select_found:
            await self.save_state_async(page, "no_select")
            return f"Could not find lab select element for '{self.config.lab_name}'."

        clicked = False
        for btn_sel in ENTER_BUTTON_SELECTORS:
            try:
                await page.click(btn_sel, timeout=self.selector_timeout_ms, no_wait_after=True)
                Logger.log(
                    "click_enter",
                    f"Clicked Enter via selector {btn_sel}",
                    url=page.url,
                    user_id=self.config.user_id,
                )
                clicked = True
                break
            except Exception:
                continue

        if not clicked:
            await self.save_state_async(page, "no_enter_button")
            return "Could not click Enter button."

        async def entered_or_expired() -> bool:
            return await self._is_inside_lab_async(page) or await self._is_session_expired_async(page)

        await self._async_wait_until(page, entered_or_expired, timeout_ms=self.action_wait_timeout_ms)

        if await self._is_inside_lab_async(page):
            return f"Presence logged successfully for lab: {self.config.lab_name}"
        await self.save_state_async(page, "enter_uncertain")
        return "Tried to log presence, but could not confirm success."

    async def _are_labs_closed_async(self, page: Page) -> bool:
        """Return True if the page shows 'laboratories closed' message."""
        html = await page.content()
        return (
            "Laboratories close" in html
            or "Laboratories are closed at this time" in html
        )

    async def ensure_presence_async(self) -> str:
        Logger.log(
            "ensure_presence_start",
            "Ensuring lab presence (headless)...",
            url=LAB_IN_OUT_URL,
            user_id=self.config.user_id,
        )

        async with self._async_session_page() as page:
            await self._async_open_lab_page(page)
            await self._async_wait_for_page_ready(page)
            Logger.log(
                "page_loaded",
                "laboratory_in_outs page opened.",
                url=page.url,
                user_id=self.config.user_id,
            )

            if self.config.debug:
                await self.save_state_async(page, "before")

            if await self._is_session_expired_async(page):
                msg = self._session_expired_message()
                Logger.log(
                    "session_expired",
                    msg,
                    level="WARNING",
                    url=page.url,
                    user_id=self.config.user_id,
                    success=False,
                )
                return msg

            if await self._are_labs_closed_async(page):
                msg = (
                    "Laboratories are currently closed. "
                    "Presence cannot be logged at this time."
                )
                Logger.log(
                    "labs_closed",
                    msg,
                    url=page.url,
                    user_id=self.config.user_id,
                    success=False,
                )
                return msg

            if await self._is_inside_lab_async(page):
                msg = "You are already inside the lab.\nNothing to do."
                Logger.log(
                    "already_inside",
                    msg,
                    url=page.url,
                    user_id=self.config.user_id,
                    success=True,
                )
            else:
                try:
                    msg = await self._enter_lab_async(page)
                    Logger.log(
                        "enter_lab",
                        msg,
                        url=page.url,
                        user_id=self.config.user_id,
                        success="successfully" in msg.lower(),
                    )
                except Exception as e:
                    Logger.log(
                        "enter_lab_error",
                        str(e),
                        level="ERROR",
                        url=page.url,
                        user_id=self.config.user_id,
                        success=False,
                    )
                    await self.save_state_async(page, "enter_error")
                    raise

            if self.config.debug:
                await self.save_state_async(page, "after")
            return msg

    async def leave_lab_async(self) -> str:
        Logger.log(
            "leave_start",
            "Trying to leave lab...",
            url=LAB_IN_OUT_URL,
            user_id=self.config.user_id,
        )

        async with self._async_session_page() as page:
            await self._async_open_lab_page(page)
            await self._async_wait_for_page_ready(page)

            if await self._is_session_expired_async(page):
                msg = self._session_expired_message()
                Logger.log(
                    "leave_session_expired",
                    msg,
                    level="WARNING",
                    url=page.url,
                    user_id=self.config.user_id,
                    success=False,
                )
                return msg

            if not await self._is_inside_lab_async(page):
                if await self._are_labs_closed_async(page):
                    msg = "You are not in any lab and laboratories are currently closed."
                else:
                    msg = "You are not in any lab."
                Logger.log(
                    "leave_not_inside",
                    msg,
                    url=page.url,
                    user_id=self.config.user_id,
                    success=True,
                )
                return msg

            clicked = False
            for sel in EXIT_BUTTON_SELECTORS:
                try:
                    await page.click(sel, timeout=self.selector_timeout_ms, no_wait_after=True)
                    Logger.log(
                        "click_exit",
                        f"Clicked Exit via selector {sel}",
                        url=page.url,
                        user_id=self.config.user_id,
                    )
                    clicked = True
                    break
                except Exception:
                    continue

            if not clicked:
                await self.save_state_async(page, "no_exit_button")
                msg = "Could not find Exit button."
                Logger.log(
                    "leave_no_button",
                    msg,
                    level="ERROR",
                    url=page.url,
                    user_id=self.config.user_id,
                    success=False,
                )
                return msg

            async def left_or_expired() -> bool:
                if await self._is_session_expired_async(page):
                    return True
                if await self._is_inside_lab_async(page):
                    return False
                # A half-loaded page has no "Exit from lab" either: require proof
                # that the outside page is really there before calling it done.
                return await self._has_lab_select_async(page) or await self._are_labs_closed_async(page)

            await self._async_wait_until(page, left_or_expired, timeout_ms=self.action_wait_timeout_ms)

            if await self._is_session_expired_async(page):
                msg = self._session_expired_message()
                Logger.log(
                    "leave_session_expired",
                    msg,
                    level="WARNING",
                    url=page.url,
                    user_id=self.config.user_id,
                    success=False,
                )
                return msg

            if await self._is_inside_lab_async(page):
                await self.save_state_async(page, "exit_uncertain")
                msg = "Tried to leave lab, but status is uncertain (still appears inside)."
                success = False
            else:
                msg = "You have exited the lab."
                success = True

            Logger.log(
                "leave_result",
                msg,
                url=page.url,
                user_id=self.config.user_id,
                success=success,
            )
            return msg

    async def get_status_async(self) -> str:
        Logger.log(
            "status_start",
            "Checking lab status...",
            url=LAB_IN_OUT_URL,
            user_id=self.config.user_id,
        )

        async with self._async_session_page() as page:
            await self._async_open_lab_page(page)
            await self._async_wait_for_page_ready(page)

            if await self._is_session_expired_async(page):
                msg = self._session_expired_message()
                Logger.log(
                    "status_session_expired",
                    msg,
                    level="WARNING",
                    url=page.url,
                    user_id=self.config.user_id,
                    success=False,
                )
                return msg

            if await self._are_labs_closed_async(page):
                msg = "Laboratories are currently closed."
                Logger.log(
                    "status_labs_closed",
                    msg,
                    url=page.url,
                    user_id=self.config.user_id,
                    success=True,
                )
                return msg

            if await self._is_inside_lab_async(page):
                msg = "You are already inside the lab."
            else:
                msg = "You are not in any lab."

            Logger.log(
                "status_result",
                msg,
                url=page.url,
                user_id=self.config.user_id,
                success=True,
            )
            return msg

    # ---------- Public API ----------
    def interactive_login(self) -> None:
        """
        Open a visible browser window so the user can log in manually.
        After login, the authenticated storage state is saved to config.storage_state_path.

        NOTE: must be run from a graphical session (or via ssh -X / ssh -Y).
        """
        # Friendly sanity check on DISPLAY availability
        if not os.environ.get("DISPLAY"):
            Logger.log(
                "interactive_login_error",
                "No DISPLAY found. Run this command from a graphical session or via ssh -X.",
                level="ERROR",
                user_id=self.config.user_id,
            )
            raise RuntimeError(
                "No DISPLAY found. Run `cli.py login` from a graphical session "
                "on the machine, or via `ssh -X`, or perform login on another "
                "machine and copy the corresponding auth_<user_id>.json file."
            )

        Logger.log(
            "interactive_login_start",
            "Starting interactive login...",
            url=DEILABS_URL,
            user_id=self.config.user_id,
        )

        from playwright.sync_api import sync_playwright  # local import ok

        with sync_playwright() as p:
            browser = p.firefox.launch(headless=False)
            context = browser.new_context()
            page = context.new_page()

            page.goto(DEILABS_URL)
            Logger.log(
                "interactive_login",
                "Browser opened, please complete UniPD login.",
                url=page.url,
                user_id=self.config.user_id,
            )
            input(
                "When you see the DeiLabs page logged in, press ENTER here to save session... "
            )

            context.storage_state(path=self.config.storage_state_path)
            browser.close()

        Logger.log(
            "interactive_login_done",
            f"Session saved to {self.config.storage_state_path}",
            user_id=self.config.user_id,
            success=True,
        )

    # Blocking variants, used by the CLI.
    def ensure_presence(self) -> str:
        """Enter the configured lab unless already inside."""
        return asyncio.run(self.ensure_presence_async())

    def leave_lab(self) -> str:
        """Leave the lab if currently inside."""
        return asyncio.run(self.leave_lab_async())

    def get_status(self) -> str:
        """Check current status without changing anything."""
        return asyncio.run(self.get_status_async())
