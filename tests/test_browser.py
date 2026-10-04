"""Browser regression tests without starting the voice agent or real Chromium."""
import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError


ROOT = Path(__file__).resolve().parents[1]
# Load only the tool modules; voice_agent.__init__ starts unrelated integrations.
for name, path in [("_browser_tests", ROOT / "voice_agent"),
                   ("_browser_tests.tools", ROOT / "voice_agent/tools")]:
    package = types.ModuleType(name)
    package.__path__ = [str(path)]
    sys.modules[name] = package


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


pool_module = load_module("_browser_tests.browser_pool", ROOT / "voice_agent/browser_pool.py")
browser = load_module("_browser_tests.tools.browser", ROOT / "voice_agent/tools/browser.py")
CONFIG = pool_module.BrowserContextConfig((), None, "uk-UA", "Europe/Kyiv", (1280, 720), None)
CONTENT = "Title: Курс валют\nURL Source: https://example.com\nMarkdown Content:\n" + "Євро та гривня. " * 50


class FakePage:
    def __init__(self):
        self.closed = False
        self.url = "https://example.com/"
        self.goto = AsyncMock(return_value=types.SimpleNamespace(status=200))
        self.wait_for_timeout = AsyncMock()
        self.route = AsyncMock()

    async def close(self):
        self.closed = True

    def set_default_timeout(self, value):
        pass

    def set_default_navigation_timeout(self, value):
        pass


class FakeContext:
    def __init__(self):
        self.closed = False
        self.fail_page = False
        self.page_gate = None

    async def new_page(self):
        if self.page_gate:
            await self.page_gate.wait()
        if self.fail_page:
            raise RuntimeError("page failed")
        return FakePage()

    async def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self):
        self.connected = True
        self.contexts = []

    def is_connected(self):
        return self.connected

    async def new_context(self, **kwargs):
        context = FakeContext()
        self.contexts.append(context)
        return context

    async def close(self):
        self.connected = False


class FakePlaywright:
    def __init__(self):
        self.browsers = []
        self.stops = 0
        self.chromium = self

    async def start(self):
        return self

    async def launch(self, **kwargs):
        instance = FakeBrowser()
        self.browsers.append(instance)
        return instance

    async def stop(self):
        self.stops += 1


class PoolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakePlaywright()
        self.patcher = patch.object(pool_module, "async_playwright", return_value=self.fake)
        self.patcher.start()
        self.pool = pool_module.PlaywrightBrowserPool()

    async def asyncTearDown(self):
        await self.pool.shutdown()
        self.patcher.stop()

    async def acquire(self, config=CONFIG, idle=20):
        return await self.pool.acquire_page(config=config, launch_timeout_ms=1000, idle_timeout_s=idle)

    async def test_parallel_call_does_not_close_active_context(self):
        first = await self.acquire()
        context = self.pool._context
        other = pool_module.BrowserContextConfig((), None, "en-US", "UTC", (1280, 720), None)
        task = asyncio.create_task(self.acquire(other))
        await asyncio.sleep(0.02)
        self.assertFalse(task.done())
        self.assertFalse(context.closed)
        await self.pool.release_page(first)
        second = await asyncio.wait_for(task, 1)
        self.assertTrue(context.closed)
        self.assertEqual(len(self.fake.browsers), 1)
        self.assertEqual(self.pool._active_pages, 1)
        await self.pool.release_page(second)

    async def test_reuses_browser_and_context_for_same_profile(self):
        first = await self.acquire()
        context = self.pool._context
        await self.pool.release_page(first)
        second = await self.acquire()
        self.assertIs(context, self.pool._context)
        self.assertEqual(len(self.fake.browsers), 1)
        await self.pool.release_page(second)
        await self.pool.release_page(second)
        self.assertEqual(self.pool._active_pages, 0)
        self.assertFalse(self.pool._page_slot.locked())

    async def test_cancelled_waiter_does_not_release_another_lease(self):
        first = await self.acquire()
        task = asyncio.create_task(self.acquire())
        await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.pool._page_slot.locked())
        self.assertEqual(self.pool._active_pages, 1)
        await self.pool.release_page(first)

    async def test_failed_page_creation_releases_slot_and_resources(self):
        first = await self.acquire()
        context = self.pool._context
        await self.pool.release_page(first)
        context.fail_page = True
        with self.assertRaises(RuntimeError):
            await self.acquire()
        self.assertFalse(self.pool._page_slot.locked())
        self.assertEqual(self.pool._active_pages, 0)
        self.assertIsNone(self.pool._browser)
        second = await self.acquire()
        await self.pool.release_page(second)

    async def test_cancelled_page_creation_recovers(self):
        first = await self.acquire()
        context = self.pool._context
        await self.pool.release_page(first)
        context.page_gate = asyncio.Event()
        task = asyncio.create_task(self.acquire())
        await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.pool._page_slot.locked())
        second = await self.acquire()
        await self.pool.release_page(second)

    async def test_disconnected_browser_is_relaunched(self):
        first = await self.acquire()
        instance = self.pool._browser
        await self.pool.release_page(first)
        instance.connected = False
        second = await self.acquire()
        self.assertEqual(len(self.fake.browsers), 2)
        await self.pool.release_page(second)

    async def test_idle_browser_is_closed(self):
        page = await self.acquire(idle=0.02)
        instance = self.pool._browser
        await self.pool.release_page(page)
        await asyncio.sleep(0.06)
        self.assertFalse(instance.connected)
        self.assertIsNone(self.pool._browser)
        self.assertEqual(self.fake.stops, 1)

    async def test_cancelled_release_still_closes_page_and_frees_slot(self):
        page = await self.acquire()
        closing = asyncio.Event()
        finish = asyncio.Event()
        async def close():
            closing.set()
            await finish.wait()
            page.closed = True
        page.close = close
        task = asyncio.create_task(self.pool.release_page(page))
        await closing.wait()
        task.cancel()
        await asyncio.sleep(0.01)
        self.assertTrue(self.pool._page_slot.locked())
        finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(page.closed)
        self.assertFalse(self.pool._page_slot.locked())
        self.assertEqual(self.pool._active_pages, 0)

    async def test_host_slot_blocks_other_pools_until_browser_closes(self):
        second_pool = pool_module.PlaywrightBrowserPool()
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(pool_module.os.environ, {"VOICE_AGENT_BROWSER_LOCK_FILE": str(Path(directory) / "browser.lock")}):
            first = await self.acquire()
            await self.pool.release_page(first)
            task = asyncio.create_task(second_pool.acquire_page(config=CONFIG, launch_timeout_ms=1000, idle_timeout_s=20))
            await asyncio.sleep(0.03)
            self.assertFalse(task.done())
            self.assertEqual(len(self.fake.browsers), 1)
            await self.pool.shutdown()
            second = await asyncio.wait_for(task, 1)
            self.assertEqual(len(self.fake.browsers), 2)
            self.assertFalse(self.fake.browsers[0].connected)
            await second_pool.release_page(second)
            await second_pool.shutdown()

    async def test_cancelled_host_slot_wait_does_not_keep_file_locked(self):
        second_pool = pool_module.PlaywrightBrowserPool()
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(pool_module.os.environ, {"VOICE_AGENT_BROWSER_LOCK_FILE": str(Path(directory) / "browser.lock")}):
            first = await self.acquire()
            task = asyncio.create_task(second_pool.acquire_page(config=CONFIG, launch_timeout_ms=1000, idle_timeout_s=20))
            await asyncio.sleep(0.02)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
            self.assertIsNone(second_pool._host_slot)
            self.assertFalse(second_pool._page_slot.locked())
            await self.pool.release_page(first)
            await self.pool.shutdown()
            second = await second_pool.acquire_page(config=CONFIG, launch_timeout_ms=1000, idle_timeout_s=20)
            await second_pool.release_page(second)
            await second_pool.shutdown()


class ContentTests(unittest.TestCase):
    def test_rejects_error_and_protection_responses(self):
        for value in ["", '<!DOCTYPE html><html>Just a moment</html>',
                      '{"code":403,"message":"Forbidden"}',
                      "Title: Just a moment...\n" + "Checking access. " * 20,
                      "Title: Example\nWarning: Target URL returned error 403\n" + CONTENT,
                      "Title: Example\nURL Source: https://example.com"]:
            with self.subTest(value=value):
                self.assertFalse(browser._content_is_usable(value))

    def test_accepts_real_content_with_error_words_in_article(self):
        self.assertTrue(browser._content_is_usable(CONTENT))
        self.assertTrue(browser._content_is_usable("Title: Article about access denied\n" + CONTENT))

    def test_rejects_reader_tracking_pixel_snapshot(self):
        content = "Title: https://hb.trustedstack.com/cksync\nURL Source: https://minfin.com.ua/ua/currency/\nMarkdown Content:\nA 1x1 image, likely be a tacker probe\n\nLinks/Buttons:\nThis page does not seem to contain any buttons/links."
        self.assertFalse(browser._content_is_usable(content))

    def test_reader_link_summary_is_not_article_content(self):
        self.assertFalse(browser._content_is_usable("Title: Empty\nMarkdown Content:\n\nLinks/Buttons:\nThis page does not seem to contain any buttons/links."))

    def test_rejects_localized_not_found_page(self):
        for title in ["Не знайдено", "Сторінку не знайдено", "404 Not Found"]:
            self.assertFalse(browser._content_is_usable(f"Title: {title}\nMarkdown Content:\nПерепрошуємо, на жаль, такої сторінки не існує."))

    def test_extra_wait_is_bounded(self):
        with patch.dict(browser.os.environ, {}, clear=True):
            self.assertEqual(browser._resolve_extra_wait(""), 500)
            self.assertEqual(browser._resolve_extra_wait(1000), 3000)
            self.assertEqual(browser._resolve_extra_wait(-4), 0)


class FetchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.environment = patch.dict(browser.os.environ, {}, clear=True)
        self.environment.start()
        browser._BROWSE_LOCK = asyncio.Lock()

    async def asyncTearDown(self):
        self.environment.stop()

    async def test_jina_uses_standard_client_and_bounded_read(self):
        calls = []
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, size):
                calls.append(size)
                return CONTENT.encode()
        with patch.object(browser.urllib_request, "urlopen", return_value=Response()) as opener:
            result = await browser._fetch_via_jina("https://example.com", 500)
        self.assertEqual(len(result), 500)
        req = opener.call_args.args[0]
        self.assertFalse(any(key.lower() == "user-agent" for key in req.headers))
        self.assertEqual(req.get_header("X-retain-images"), "none")
        self.assertEqual(calls, [512 * 1024])

    async def test_jina_does_not_retry_forbidden(self):
        error = HTTPError("https://example.com", 403, "Forbidden", {}, None)
        with patch.object(browser.urllib_request, "urlopen", side_effect=error) as opener:
            self.assertIsNone(await browser._fetch_via_jina("https://example.com", 500))
        self.assertEqual(opener.call_count, 1)

    async def test_jina_error_body_triggers_browser_fallback(self):
        with patch.object(browser, "_fetch_via_jina", AsyncMock(return_value=None)), \
             patch.object(browser, "_fetch_via_playwright", AsyncMock(return_value=CONTENT)) as fallback:
            self.assertEqual(await browser.browse_web_page(None, "https://example.com"), CONTENT)
        fallback.assert_awaited_once()

    async def test_fetches_are_serial_and_cancellation_releases_queue(self):
        started = asyncio.Event()
        hold = asyncio.Event()
        async def work(*args):
            started.set()
            await hold.wait()
            return CONTENT
        with patch.object(browser, "_browse_web_page_once", side_effect=work) as fetch:
            first = asyncio.create_task(browser.browse_web_page(None, "https://example.com/1"))
            await started.wait()
            second = asyncio.create_task(browser.browse_web_page(None, "https://example.com/2"))
            await asyncio.sleep(0.02)
            self.assertEqual(fetch.call_count, 1)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError): await first
            hold.set()
            self.assertEqual(await second, CONTENT)
        self.assertFalse(browser._BROWSE_LOCK.locked())

    async def test_playwright_extracts_loaded_text_after_navigation_timeout(self):
        fake_api = types.ModuleType("playwright.async_api")
        class NavigationTimeout(Exception): pass
        fake_api.TimeoutError = NavigationTimeout
        fake_package = types.ModuleType("playwright")
        fake_package.__path__ = []
        page = FakePage()
        page.goto.side_effect = NavigationTimeout()
        pool = types.SimpleNamespace(acquire_page=AsyncMock(return_value=page), release_page=AsyncMock())
        with patch.dict(sys.modules, {"playwright": fake_package, "playwright.async_api": fake_api}), \
             patch.object(browser, "get_browser_pool", return_value=pool), \
             patch.object(browser, "_extract_markdown_content", AsyncMock(return_value=CONTENT)):
            self.assertEqual(await browser._fetch_via_playwright("https://example.com", "", 2000), CONTENT)
        self.assertEqual(page.goto.call_args.kwargs["wait_until"], "domcontentloaded")
        self.assertIsNone(pool.acquire_page.call_args.kwargs["config"].user_agent)
        page.wait_for_timeout.assert_not_awaited()
        pool.release_page.assert_awaited_once_with(page)


if __name__ == "__main__":
    unittest.main()
