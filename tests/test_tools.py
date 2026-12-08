"""Bounded requests, weather time slicing, and real LiveKit registration."""
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import threading
import types
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
for name, path in [("_tool_tests", ROOT / "voice_agent"),
                   ("_tool_tests.tools", ROOT / "voice_agent/tools")]:
    package = types.ModuleType(name)
    package.__path__ = [str(path)]
    sys.modules[name] = package


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


http = load("_tool_tests.tools.http", ROOT / "voice_agent/tools/http.py")
weather = load("_tool_tests.tools.weather", ROOT / "voice_agent/tools/weather.py")
radio = load("_tool_tests.tools.radio", ROOT / "voice_agent/tools/radio.py")
search = load("_tool_tests.tools.search", ROOT / "voice_agent/tools/search.py")
live = load("_tool_tests.gemini_live", ROOT / "voice_agent/runtime/gemini_live.py")


class Response:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, size):
        return self.data[:size]


class GeminiMessageTests(unittest.TestCase):
    def test_progress_utterance_keeps_function_stream_open(self):
        raw = json.dumps({"serverContent": {"turnComplete": True, "interactionStatus": "IN_PROGRESS"}}).encode()
        content = json.loads(live.normalize_live_message(raw))["serverContent"]
        self.assertFalse(content["turnComplete"])
        self.assertEqual(content["interactionStatus"], "IN_PROGRESS")

    def test_final_idle_message_is_unchanged(self):
        raw = json.dumps({"serverContent": {"turnComplete": True, "interactionStatus": "IDLE"}})
        self.assertIs(live.normalize_live_message(raw), raw)

    def test_older_protocol_and_audio_frames_are_unchanged(self):
        for raw in [b'{"serverContent":{"turnComplete":true}}', '{"serverContent":{"modelTurn":{"parts":[]}}}']:
            self.assertIs(live.normalize_live_message(raw), raw)

    def test_malformed_message_is_left_to_sdk(self):
        raw = b'{"interactionStatus":broken}'
        self.assertIs(live.normalize_live_message(raw), raw)



class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_response_size_is_bounded(self):
        with patch.object(http, "_MAX_BYTES", 8), patch.object(http.request, "urlopen", return_value=Response(b"a" * 9)):
            with self.assertRaises(ValueError):
                await http.fetch_bytes("https://example.com")

    async def test_malformed_json(self):
        with patch.object(http, "fetch_bytes", AsyncMock(return_value=b"broken")):
            with self.assertRaises(ValueError):
                await http.fetch_json("https://example.com")

    async def test_non_object_json(self):
        with patch.object(http, "fetch_bytes", AsyncMock(return_value=b"[]")):
            with self.assertRaises(ValueError):
                await http.fetch_json("https://example.com")

    async def test_cancelled_requests_hold_worker_slots(self):
        started = 0
        gate = threading.Event()
        def download(*args, **kwargs):
            nonlocal started
            started += 1
            gate.wait(2)
            return Response(b"ok")
        tasks = []
        try:
            with patch.object(http.request, "urlopen", side_effect=download):
                tasks = [asyncio.create_task(http.fetch_bytes("https://example.com")) for _ in range(8)]
                for _ in range(100):
                    if started == 3:
                        break
                    await asyncio.sleep(0.005)
                self.assertEqual(started, 3)
                for task in tasks[:3]:
                    task.cancel()
                await asyncio.gather(*tasks[:3], return_exceptions=True)
                await asyncio.sleep(0.03)
                self.assertEqual(started, 3)
                gate.set()
                await asyncio.gather(*tasks[3:])
                self.assertEqual(started, 8)
        finally:
            gate.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


class SearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_results_keep_title_url_and_snippet_as_separate_fields(self):
        payload = {"items": [{"title": "НБУ", "link": "https://bank.gov.ua", "snippet": "Курс\nвалют"}]}
        with patch.dict(search.os.environ, {"GOOGLE_SEARCH_API_KEY": "test-key", "GOOGLE_SEARCH_ENGINE_ID": "test-id"}), \
             patch.object(search, "fetch_json", AsyncMock(return_value=payload)):
            result = json.loads(await search.google_search_api(None, "НБУ", 2))
            self.assertEqual(result["results"], [{"title": "НБУ", "url": "https://bank.gov.ua", "snippet": "Курс валют"}])
            self.assertNotIn("test-key", json.dumps(result))

    async def test_http_error_does_not_echo_provider_error_body(self):
        from urllib.error import HTTPError
        from io import BytesIO
        error = HTTPError("https://example.com?key=test-key", 403, "forbidden", {}, BytesIO(b"test-key"))
        with patch.dict(search.os.environ, {"GOOGLE_SEARCH_API_KEY": "test-key", "GOOGLE_SEARCH_ENGINE_ID": "test-id"}), \
             patch.object(search, "fetch_json", AsyncMock(side_effect=error)):
            result = await search.google_search_api(None, "НБУ", 2)
            self.assertIn("403", result)
            self.assertNotIn("test-key", result)


class WeatherTests(unittest.IsolatedAsyncioTestCase):
    def test_hours_use_local_offset_and_skip_past(self):
        data = {"utc_offset_seconds": 10800, "hourly": {"time": [
            "2026-10-05T11:00", "2026-10-05T12:00", "2026-10-05T13:00", "2026-10-05T14:00"]}}
        with patch.object(weather, "datetime") as clock:
            clock.now.return_value = datetime(2026, 10, 5, 9, 30, tzinfo=timezone.utc)
            self.assertEqual(weather._upcoming_hour_indices(data), [2, 3])

    def test_hourly_slice_spans_midnight_and_keeps_24(self):
        from datetime import timedelta
        start = datetime(2026, 10, 5)
        data = {"utc_offset_seconds": 0, "hourly": {"time": [
            (start + timedelta(hours=i)).isoformat(timespec="minutes") for i in range(72)]}}
        with patch.object(weather, "datetime") as clock:
            clock.now.return_value = datetime(2026, 10, 5, 23, 30, tzinfo=timezone.utc)
            self.assertEqual(weather._upcoming_hour_indices(data), list(range(24, 48)))

    async def test_tomorrow_requests_at_least_two_days(self):
        with patch.object(weather, "geocode_location", AsyncMock(return_value={"name": "Київ"})), \
             patch.object(weather, "_fetch_json", AsyncMock(return_value={})) as fetch:
            await weather.get_weather(location="Київ", days=1, when="завтра")
            self.assertEqual(fetch.call_args.args[1]["forecast_days"], 2)


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        radio._RADIO_JSON_CACHE.clear()

    async def test_cache_reuses_fresh_response(self):
        with patch.object(radio, "fetch_json", AsyncMock(return_value={"channels": []})) as fetch:
            await radio._fetch_json_url("https://example.com/channels")
            await radio._fetch_json_url("https://example.com/channels")
            self.assertEqual(fetch.await_count, 1)

    async def test_expired_cache_is_refetched_and_size_is_bounded(self):
        with patch.object(radio, "fetch_json", AsyncMock(return_value={})) as fetch:
            radio._RADIO_JSON_CACHE["https://example.com/old"] = (-1000, {})
            await radio._fetch_json_url("https://example.com/old")
            for i in range(10):
                await radio._fetch_json_url(f"https://example.com/{i}")
            self.assertEqual(fetch.await_count, 11)
            self.assertLessEqual(len(radio._RADIO_JSON_CACHE), 8)


class RadioSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_latest_uses_publication_time(self):
        episodes = [
            {"title": "Старий", "published": "Sun, 27 Sep 2026 15:00:00 +0300", "audio_url": "https://example.com/old.mp3"},
            {"title": "Новий", "published": "Sun, 04 Oct 2026 23:00:00 +0300", "audio_url": "https://example.com/new.mp3"},
            {"title": "Без дати", "audio_url": "https://example.com/unknown.mp3"}]
        with patch.object(radio, "smart_ukr_radio_search", AsyncMock(return_value=json.dumps({"episodes": episodes}))):
            result = json.loads(await radio.resolve_smart_ukr_radio_episode(query="новини", episode_query="latest"))
            self.assertEqual(result["audio_url"], "https://example.com/new.mp3")
            result = json.loads(await radio.resolve_smart_ukr_radio_episode(query="новини", episode_query="Старий"))
            self.assertEqual(result["audio_url"], "https://example.com/old.mp3")


try:
    from livekit.agents import llm, RunContext
    from livekit.plugins.google.utils import create_tools_config
    from google.genai import types as genai_types
except ImportError:
    llm = None


@unittest.skipIf(llm is None, "LiveKit is only installed in the server environment")
class AgentToolsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.module = load("_tool_tests.agent", ROOT / "voice_agent/agent.py")
        self.agent = self.module.GeminiVisionAgent(instructions="Перевірка")
        self.context = llm.ToolContext(self.agent.tools)

    async def call(self, name, args):
        call = llm.FunctionToolCall(name=name, arguments=json.dumps(args), call_id="check")
        context = RunContext(session=types.SimpleNamespace(), speech_handle=types.SimpleNamespace(num_steps=1),
            function_call=llm.FunctionCall(call_id="check", name=name, arguments=call.arguments))
        return await llm.execute_function_call(call, self.context, call_ctx=context)

    async def test_all_descriptions_and_schemas_reach_google(self):
        config = create_tools_config(self.context, tool_behavior=genai_types.Behavior.NON_BLOCKING)
        declarations = [d for tool in config for d in tool.function_declarations]
        self.assertEqual(len(declarations), 47)
        for declaration in declarations:
            self.assertTrue(declaration.description, declaration.name)
            for name, schema in (declaration.parameters.properties or {}).items() if declaration.parameters else []:
                self.assertIsNotNone(schema.type, (declaration.name, name))
                self.assertFalse(schema.any_of, (declaration.name, name))
        rss_tool = next(d for d in declarations if d.name == "fetch_rss_news")
        self.assertIn("24", rss_tool.description)

    async def test_search_activity_is_finished_on_timeout_and_cancellation(self):
        activity = types.SimpleNamespace(begin=AsyncMock(), end=AsyncMock())
        self.agent._tool_activity = activity
        async def blocked(*args, **kwargs):
            await asyncio.sleep(10)
        with patch.object(self.module, "_TOOL_DEADLINE_SECONDS", 0.02), patch.object(self.module.search, "google_search_api", side_effect=blocked):
            await self.call("google_search_api", {"query":"погода"})
        activity.begin.assert_awaited_once(); activity.end.assert_awaited_once()
        with patch.object(self.module.search, "google_search_api", AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.call("google_search_api", {"query":"погода"})
        self.assertEqual(activity.end.await_count,2)

    async def test_known_live_station_plays_without_search_and_keeps_source(self):
        self.agent._radio_playback = types.SimpleNamespace(play=AsyncMock(return_value="Грає"))
        with patch.object(self.module.search, "google_search_api", AsyncMock()) as search:
            result = await self.call("play_live_radio", {"station":"Хіт ФМ"})
        self.assertFalse(result.fnc_call_out.is_error);search.assert_not_called()
        self.assertEqual(self.agent._radio_playback.play.call_args.kwargs["audio_url"],"https://tavr.tvstitch.com/HitFM")
        self.assertEqual(self.agent._radio_playback.play.call_args.kwargs["page_url"],"https://play.tavr.media/hitfm/")
        self.assertIn("Ти — Ганна", self.agent.instructions)
        self.assertIn("жіночому роді", self.agent.instructions)

    async def test_name_tool_is_available_and_delegates_to_verified_personal_memory(self):
        result = await self.call('remember_user_name', {'name': 'Богдан'})
        self.assertFalse(result.fnc_call_out.is_error)
        self.assertIn('не зберігається', result.fnc_call_out.output)
        self.agent._personal_memory = types.SimpleNamespace(remember_name=Mock(return_value='Ім’я збережено.'))
        result = await self.call('remember_user_name', {'name': 'Богдан'})
        self.agent._personal_memory.remember_name.assert_called_once_with('Богдан')
        self.assertIn('Ім’я збережено', result.fnc_call_out.output)
        self.assertIn('Не пропонуй і не обіцяй їх', self.agent.instructions)

    async def test_valid_parameters_are_forwarded(self):
        with patch.object(self.module.search, "google_search_api", AsyncMock(return_value="результат")) as search:
            result = await self.call("google_search_api", {"query": "курс", "limit": 2})
            self.assertFalse(result.fnc_call_out.is_error)
            search.assert_awaited_once_with(None, query="курс", limit=2)

    async def test_deadline_reports_tool_error_and_releases_slot(self):
        async def blocked(*args, **kwargs):
            await asyncio.sleep(10)
        with patch.object(self.module, "_TOOL_DEADLINE_SECONDS", 0.02), \
             patch.object(self.module.search, "google_search_api", side_effect=blocked):
            result = await self.call("google_search_api", {"query": "курс"})
            self.assertTrue(result.fnc_call_out.is_error)
            self.assertIn("вчасно", result.fnc_call_out.output)
        self.assertEqual(self.agent._network_tool_slots._value, 4)

    async def test_controls_can_run_while_network_slots_are_full(self):
        self.agent._radio_playback = types.SimpleNamespace(pause=AsyncMock(return_value="пауза"))
        for _ in range(4):
            await self.agent._network_tool_slots.acquire()
        result = await asyncio.wait_for(self.call("pause_radio_playback", {}), 0.3)
        self.assertFalse(result.fnc_call_out.is_error)
        self.agent._radio_playback.pause.assert_awaited_once()

    async def test_external_failure_has_no_secret_url_in_output(self):
        with patch.object(self.module.search, "google_search_api", AsyncMock(side_effect=OSError("https://example.com?key=secret"))):
            with self.assertLogs("livekit.agents", level="ERROR") as logs:
                result = await self.call("google_search_api", {"query": "курс"})
            self.assertTrue(result.fnc_call_out.is_error)
            self.assertNotIn("secret", result.fnc_call_out.output)
            self.assertNotIn("secret", "\n".join(logs.output))

    async def test_cancellation_is_propagated(self):
        with patch.object(self.module.search, "google_search_api", AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.call("google_search_api", {"query": "курс"})
