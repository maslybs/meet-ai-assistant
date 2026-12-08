import asyncio
from email.message import Message
import importlib
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch
import json

root = types.ModuleType('_call_feature_tests')
root.__path__ = [str(Path(__file__).resolve().parents[1] / 'voice_agent')]
sys.modules[root.__name__] = root
CallController = importlib.import_module('_call_feature_tests.runtime.call_control').CallController
farewell_audio = importlib.import_module('_call_feature_tests.runtime.call_control').farewell_audio
display = importlib.import_module('_call_feature_tests.runtime.information')
sources = importlib.import_module('_call_feature_tests.tools.audio_sources')
vision = importlib.import_module('_call_feature_tests.runtime.vision')
activity = importlib.import_module('_call_feature_tests.runtime.activity')
live_radio = importlib.import_module('_call_feature_tests.tools.live_radio')


class VisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_screenshot_analysis_uses_only_this_callers_key(self):
        response=types.SimpleNamespace(text='Зелений трикутник')
        generated=AsyncMock(return_value=response);close=AsyncMock()
        client=types.SimpleNamespace(aio=types.SimpleNamespace(models=types.SimpleNamespace(generate_content=generated),aclose=close))
        genai=types.ModuleType('google.genai');genai.Client=Mock(return_value=client)
        genai.types=types.SimpleNamespace(Part=types.SimpleNamespace(from_bytes=lambda **kwargs:kwargs),GenerateContentConfig=lambda **kwargs:kwargs)
        google=types.ModuleType('google');google.genai=genai
        with patch.dict(sys.modules,{'google':google,'google.genai':genai}):
            result=await vision.analyze_screenshot(b'png',api_key='caller-key')
        self.assertEqual(result,'Зелений трикутник');self.assertEqual(genai.Client.call_args.kwargs['api_key'],'caller-key')
        self.assertEqual(generated.call_args.kwargs['contents'][0]['data'],b'png');close.assert_awaited_once()


class CallTests(unittest.IsolatedAsyncioTestCase):
    async def test_farewell_asset_produces_valid_short_pcm_frames(self):
        sdk = types.ModuleType('livekit')
        sdk.rtc = types.SimpleNamespace(AudioFrame=lambda **values: types.SimpleNamespace(**values))
        with patch.dict(sys.modules, {'livekit':sdk}):
            frames = [frame async for frame in farewell_audio()]
        self.assertTrue(frames)
        self.assertTrue(all(len(frame.data)==frame.samples_per_channel*2 and frame.num_channels==1 for frame in frames))
        self.assertTrue(all(0 < frame.samples_per_channel <= 480 for frame in frames))
        seconds = sum(frame.samples_per_channel for frame in frames) / 24000
        self.assertGreater(seconds,.5);self.assertLess(seconds,5)

    async def test_disconnect_waits_for_farewell_and_repeated_requests_do_not_speak_twice(self):
        gate = asyncio.Event()
        session = types.SimpleNamespace(say=Mock(return_value=types.SimpleNamespace(wait_for_playout=gate.wait)), input=types.SimpleNamespace(set_audio_enabled=Mock()))
        shutdown = Mock()
        radio = types.SimpleNamespace(stop=AsyncMock())
        context = types.SimpleNamespace(disallow_interruptions=Mock(), wait_for_playout=AsyncMock())
        controller = CallController(session=session, shutdown=shutdown, radio_playback=radio)
        task = asyncio.create_task(controller.end(context))
        for _ in range(5): await asyncio.sleep(0)
        shutdown.assert_not_called()
        radio.stop.assert_awaited_once()
        gate.set(); await task; await controller.end(context)
        shutdown.assert_called_once_with('user-requested-end')
        session.say.assert_called_once()
        self.assertEqual(session.say.call_args.args[0], 'До зустрічі!')
        session.input.set_audio_enabled.assert_called_once_with(False)

    async def test_unavailable_speech_does_not_leave_the_call_stuck(self):
        session = types.SimpleNamespace(say=Mock(side_effect=RuntimeError('provider unavailable')), input=types.SimpleNamespace(set_audio_enabled=Mock()))
        shutdown = Mock(); context = types.SimpleNamespace(disallow_interruptions=Mock(), wait_for_playout=AsyncMock())
        with self.assertLogs('voice-agent.call', level='WARNING'):
            await CallController(session=session, shutdown=shutdown).end(context)
        shutdown.assert_called_once()


class InformationTests(unittest.IsolatedAsyncioTestCase):
    async def test_plain_text_card_uses_separate_topic_and_rejects_executable_urls(self):
        publish = AsyncMock(); board = display.InformationDisplay(types.SimpleNamespace(local_participant=types.SimpleNamespace(publish_data=publish)))
        await board.show(title='Товар', description='<script>plain text</script>', url='https://example.com/item', price='200 грн')
        payload=json.loads(publish.call_args.args[0])
        self.assertEqual(payload['item']['title'], 'Товар')
        self.assertEqual(publish.call_args.kwargs['topic'], 'assistant-information')
        with self.assertRaises(ValueError): await board.show(title='Товар', url='javascript:alert(1)')
        self.assertEqual(publish.await_count, 1)
        await board.clear();self.assertEqual(json.loads(publish.call_args.args[0])['type'],'information.clear')


class Response:
    def __init__(self, mime, body=b'', url='https://example.com/live'):
        self.headers=Message();self.headers['Content-Type']=mime;self.body=body;self.url=url;self.read=Mock(return_value=body)
    def geturl(self): return self.url
    def __enter__(self): return self
    def __exit__(self,*args): pass


class AudioTests(unittest.IsolatedAsyncioTestCase):
    async def test_station_and_playlist_lead_to_a_verified_audio_source(self):
        replies=[{'links':['https://example.com/station.pls']},{'links':['https://stream.example.com/live']},{'audio_url':'https://stream.example.com/live','content_type':'audio/mpeg'}]
        with patch.object(sources, 'inspect_resource', side_effect=replies) as read:
            result=json.loads(await sources.find_audio_source('https://example.com/radio'))
        self.assertEqual(result['audio_url'],'https://stream.example.com/live');self.assertEqual(read.call_count,3)

    async def test_discovery_is_bounded_and_reports_unavailable_sources(self):
        with patch.object(sources,'inspect_resource',return_value={'links':[f'https://example.com/{i}' for i in range(20)]}) as read:
            result=json.loads(await sources.find_audio_source('https://example.com'))
        self.assertIsNone(result['audio_url']);self.assertLessEqual(read.call_count,6)

    def test_stream_probe_checks_headers_without_reading_infinite_audio(self):
        response=Response('audio/mpeg')
        with patch.object(sources,'public_url',side_effect=lambda url:url),patch.object(sources.request,'build_opener',return_value=types.SimpleNamespace(open=lambda *a,**k:response)):
            result=sources.inspect_resource('https://example.com/live')
        response.read.assert_not_called();self.assertEqual(result['content_type'],'audio/mpeg')

    def test_playlist_is_resolved_relative_to_its_actual_location(self):
        response=Response('audio/x-scpls',b'[playlist]\nFile1=/live.mp3',url='https://example.com/radio/list.pls')
        with patch.object(sources,'public_url',side_effect=lambda url:url),patch.object(sources.request,'build_opener',return_value=types.SimpleNamespace(open=lambda *a,**k:response)):
            self.assertEqual(sources.inspect_resource(response.url)['links'],['https://example.com/live.mp3'])

    def test_private_network_destinations_are_rejected(self):
        with patch.object(sources.socket,'getaddrinfo',return_value=[(None,None,None,None,('127.0.0.1',80))]):
            with self.assertRaises(ValueError): sources.public_url('http://localhost/radio')


class ToolActivityTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_tools_keep_cue_until_the_last_tool_finishes(self):
        publish = AsyncMock();state=activity.ToolActivity(types.SimpleNamespace(local_participant=types.SimpleNamespace(publish_data=publish)))
        await asyncio.gather(state.begin(),state.begin())
        self.assertEqual(publish.await_count,1)
        await state.end();self.assertEqual(publish.await_count,1)
        await state.end();self.assertEqual(publish.await_count,2)
        self.assertTrue(json.loads(publish.call_args_list[0].args[0])['busy'])
        self.assertFalse(json.loads(publish.call_args_list[1].args[0])['busy'])
        self.assertEqual(publish.call_args.kwargs['topic'],'assistant-activity')

    async def test_unavailable_data_transport_never_fails_the_tool(self):
        state=activity.ToolActivity(types.SimpleNamespace(local_participant=types.SimpleNamespace(publish_data=AsyncMock(side_effect=OSError('offline')))))
        await state.begin();await state.end();self.assertEqual(state.pending,0)

    async def test_cancellation_is_not_swallowed(self):
        state=activity.ToolActivity(types.SimpleNamespace(local_participant=types.SimpleNamespace(publish_data=AsyncMock(side_effect=asyncio.CancelledError))))
        with self.assertRaises(asyncio.CancelledError):await state.begin()


class LiveRadioTests(unittest.TestCase):
    def test_station_names_and_aliases_preserve_verified_source(self):
        for alias,key in [('Хіт ФМ','hitfm'),('увімкни Kiss FM','kissfm'),('Релакс','relax'),('радіо рокс','roks')]:
            item=live_radio.find_station(alias);self.assertEqual(item['id'],key)
            self.assertTrue(item['audio_url'].startswith('https://'));self.assertTrue(item['page_url'].startswith('https://play.tavr.media/'))
        self.assertIsNone(live_radio.find_station('невідома станція'))
        self.assertIsNone(live_radio.find_station('KISS FM або Radio Relax'))
        self.assertEqual(len(json.loads(live_radio.list_stations())),4)
