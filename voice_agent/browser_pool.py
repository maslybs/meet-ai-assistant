import asyncio
import os
import time
from dataclasses import dataclass
from typing import Any, Optional, Tuple

try:
    from playwright.async_api import async_playwright  # type: ignore
except ImportError:  # pragma: no cover - playwright optional
    async_playwright = None  # type: ignore[assignment]


@dataclass(frozen=True)
class ProxyConfig:
    server: str
    username: Optional[str]
    password: Optional[str]
    bypass: Optional[str]


@dataclass(frozen=True)
class BrowserContextConfig:
    chromium_args: Tuple[str, ...]
    user_agent: Optional[str]
    locale: str
    timezone_id: str
    viewport: Tuple[int, int]
    proxy: Optional[ProxyConfig]


class PlaywrightBrowserPool:
    """
    Lazily launch a headless Chromium instance and reuse it across tool calls.
    Automatically tears down the browser after a configurable idle timeout.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._page_slot = asyncio.Lock()
        self._leased_pages: set[int] = set()
        self._host_slot: Any = None
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._context_config: Optional[BrowserContextConfig] = None
        self._chromium_args: Tuple[str, ...] | None = None
        self._active_pages = 0
        self._idle_timeout = 20.0
        self._last_used = 0.0
        self._idle_task: Optional[asyncio.Task[None]] = None

    async def acquire_page(
        self,
        *,
        config: BrowserContextConfig,
        launch_timeout_ms: int,
        idle_timeout_s: float,
        queue_timeout_s: float = 20.0,
    ) -> Any:
        if async_playwright is None:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "Playwright is not installed. Run `pip install playwright` and "
                "`python -m playwright install chromium`."
            )

        # A context must never be replaced while another call is using it.
        # Serial leases also keep Chromium memory use bounded.
        await asyncio.wait_for(self._page_slot.acquire(), timeout=queue_timeout_s)
        try:
            async with self._lock:
                self._idle_timeout = max(0.0, idle_timeout_s)
                await self._ensure_browser_locked(config=config, launch_timeout_ms=launch_timeout_ms)
                page = await self._context.new_page()
                self._active_pages += 1
                self._leased_pages.add(id(page))
                self._last_used = time.monotonic()
            return page
        except BaseException:
            try:
                await self.shutdown()
            finally:
                self._page_slot.release()
            raise

    async def release_page(self, page: Any) -> None:
        # Make release idempotent, including cancellation/error cleanup paths.
        if id(page) not in self._leased_pages:
            return
        self._leased_pages.remove(id(page))
        cleanup = asyncio.create_task(self._release_owned_page(page))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise

    async def _release_owned_page(self, page: Any) -> None:
        close_failed = False
        try:
            try:
                await asyncio.wait_for(page.close(), timeout=3.0)
            except Exception:  # pragma: no cover - defensive cleanup
                close_failed = True
        finally:
            try:
                async with self._lock:
                    self._active_pages = max(0, self._active_pages - 1)
                    self._last_used = time.monotonic()

                    if self._active_pages == 0:
                        if close_failed or self._idle_timeout <= 0.0:
                            await self._shutdown_locked()
                        elif self._idle_task is None:
                            self._idle_task = asyncio.create_task(self._idle_cleanup())
            finally:
                self._page_slot.release()

    async def _ensure_browser_locked(
        self,
        *,
        config: BrowserContextConfig,
        launch_timeout_ms: int,
    ) -> None:
        assert async_playwright is not None  # guarded by caller

        launch_timeout_ms = max(1000, launch_timeout_ms)

        need_new_browser = (
            self._browser is None
            or self._chromium_args != config.chromium_args
            or not self._browser.is_connected()
            or (self._context_config is not None and self._context_config.proxy != config.proxy)
        )
        browser_to_close = None
        context_to_close = None
        playwright_to_stop = None

        if need_new_browser and self._browser is not None:
            browser_to_close = self._browser
            context_to_close = self._context
            playwright_to_stop = self._playwright
            self._context = None
            self._browser = None
            self._playwright = None
            self._context_config = None
            self._chromium_args = None

        if browser_to_close or context_to_close or playwright_to_stop:
            await self._shutdown_objects(context_to_close, browser_to_close, playwright_to_stop)

        if self._browser is None:
            await self._acquire_host_slot_locked(timeout_s=20.0)
            if self._playwright is None:
                self._playwright = await async_playwright().start()
            launch_params = dict(
                headless=True,
                args=list(config.chromium_args),
                timeout=launch_timeout_ms,
            )
            if config.proxy is not None:
                launch_params["proxy"] = {
                    "server": config.proxy.server,
                }
                if config.proxy.username:
                    launch_params["proxy"]["username"] = config.proxy.username
                if config.proxy.password:
                    launch_params["proxy"]["password"] = config.proxy.password
                if config.proxy.bypass:
                    launch_params["proxy"]["bypass"] = config.proxy.bypass
            self._browser = await self._playwright.chromium.launch(**launch_params)
            self._chromium_args = config.chromium_args

        if self._context is None or self._context_config != config:
            if self._context is not None:
                await self._context.close()
            viewport_width, viewport_height = config.viewport
            self._context = await self._browser.new_context(
                user_agent=config.user_agent,
                locale=config.locale,
                viewport={"width": viewport_width, "height": viewport_height},
                timezone_id=config.timezone_id,
            )
            self._context_config = config

        if self._idle_task is not None and self._active_pages == 0:
            # Cancel pending idle shutdown if a new page is requested while idle.
            self._idle_task.cancel()
            self._idle_task = None

    async def _idle_cleanup(self) -> None:
        try:
            while True:
                timeout = self._idle_timeout
                await asyncio.sleep(timeout)
                async with self._lock:
                    now = time.monotonic()
                    if self._active_pages > 0 or self._browser is None:
                        continue
                    if (now - self._last_used) < timeout:
                        continue
                    await self._shutdown_locked()
                break
        except asyncio.CancelledError:  # pragma: no cover - cooperative cancellation
            raise
        finally:
            async with self._lock:
                if self._idle_task is asyncio.current_task():
                    self._idle_task = None

    def _reset_locked(self) -> None:
        self._browser = None
        self._context = None
        self._playwright = None
        self._context_config = None
        self._chromium_args = None
        self._last_used = time.monotonic()

    async def _acquire_host_slot_locked(self, timeout_s: float) -> None:
        """Optionally bound Chromium instances across independent voice workers."""
        path = os.getenv("VOICE_AGENT_BROWSER_LOCK_FILE", "").strip()
        if not path or self._host_slot is not None:
            return
        import fcntl  # Linux/macOS; unused when the optional host lock is disabled.

        slot = open(path, "a")
        deadline = time.monotonic() + timeout_s
        try:
            while True:
                try:
                    fcntl.flock(slot.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._host_slot = slot
                    return
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("Another voice worker is still using Chromium")
                    await asyncio.sleep(0.1)
        except BaseException:
            slot.close()
            raise

    async def _shutdown_locked(self) -> None:
        browser, context, playwright = self._browser, self._context, self._playwright
        self._reset_locked()
        try:
            await self._shutdown_objects(context, browser, playwright)
        finally:
            if self._host_slot is not None:
                self._host_slot.close()
                self._host_slot = None

    @staticmethod
    async def _shutdown_objects(context: Any, browser: Any, playwright: Any) -> None:
        if context is not None:
            try:
                await asyncio.wait_for(context.close(), timeout=3.0)
            except Exception:  # pragma: no cover - defensive cleanup
                pass
        if browser is not None:
            try:
                await asyncio.wait_for(browser.close(), timeout=3.0)
            except Exception:
                pass
        if playwright is not None:
            try:
                await asyncio.wait_for(playwright.stop(), timeout=3.0)
            except Exception:
                pass

    async def warmup(
        self,
        *,
        config: BrowserContextConfig,
        launch_timeout_ms: int,
        idle_timeout_s: float,
    ) -> None:
        page = await self.acquire_page(
            config=config,
            launch_timeout_ms=launch_timeout_ms,
            idle_timeout_s=idle_timeout_s,
        )
        await self.release_page(page)

    async def shutdown(self) -> None:
        async with self._lock:
            if self._idle_task:
                self._idle_task.cancel()
                self._idle_task = None
            await self._shutdown_locked()


_POOL: Optional[PlaywrightBrowserPool] = None


def get_browser_pool() -> PlaywrightBrowserPool:
    global _POOL
    if _POOL is None:
        _POOL = PlaywrightBrowserPool()
    return _POOL


__all__ = ["BrowserContextConfig", "PlaywrightBrowserPool", "ProxyConfig", "get_browser_pool"]
