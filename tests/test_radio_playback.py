import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

# Older Python provides audioop; tests for client playback do not use PCM operations.
try:
    import audioop
except ImportError:
    sys.modules.setdefault('audioop', types.ModuleType('audioop'))
path = Path(__file__).resolve().parents[1] / 'voice_agent/runtime/radio_playback.py'
spec = importlib.util.spec_from_file_location('_radio_playback_tests', path)
playback = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = playback
spec.loader.exec_module(playback)


class Events:
    def __init__(self): self.handlers = {}
    def on(self, name, callback=None):
        def attach(fn): self.handlers[name] = fn; return fn
        return attach(callback) if callback else attach
    def off(self, name, callback):
        if self.handlers.get(name) == callback: del self.handlers[name]


class VoiceControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = Events(); self.room = Events()
        self.room.local_participant = types.SimpleNamespace(publish_data=AsyncMock())
        self.mode = patch.object(playback, '_PLAYBACK_MODE', 'client'); self.mode.start()
        self.controller = playback.RadioPlaybackController(self.room, self.session, 'owner.device')
    async def asyncTearDown(self):
        await self.controller.aclose(); self.mode.stop()
    async def voice(self, text, final=True):
        self.session.handlers['user_input_transcribed'](types.SimpleNamespace(transcript=text, is_final=final))
        await asyncio.sleep(0); await asyncio.sleep(0)
    def commands(self):
        return [json.loads(call.args[0])['type'] for call in self.room.local_participant.publish_data.await_args_list]
    def status(self, identity='owner.device', **values):
        payload = dict(source='browser-radio-player', type='radio.status', audio_url='https://example.com/audio.mp3', status='playing')
        payload.update(values)
        self.room.handlers['data_received'](types.SimpleNamespace(participant=types.SimpleNamespace(identity=identity), topic='radio-control', data=json.dumps(payload).encode()))
    async def test_final_short_stop_is_applied_during_playback_without_an_llm_tool_turn(self):
        await self.controller.play(audio_url='https://example.com/audio.mp3')
        await self.voice('Зупини аудіо, будь ласка!')
        self.assertEqual(self.commands(), ['radio.play', 'radio.stop'])
        self.assertEqual(self.controller.state.status, 'stopped')
    async def test_partial_text_negative_and_conversational_requests_do_not_stop_playback(self):
        await self.controller.play(audio_url='https://example.com/audio.mp3')
        await self.voice('стоп', False)
        for text in ['не зупиняй аудіо', 'як можна зупинити музику', 'зупини таймер', 'розкажи про слово стоп']:
            await self.voice(text)
        self.assertEqual(self.commands(), ['radio.play'])
    async def test_pause_and_resume_keep_source_and_do_not_change_session_input(self):
        self.session.input = types.SimpleNamespace(set_audio_enabled=lambda _: self.fail('Input must remain untouched'))
        await self.controller.play(audio_url='https://example.com/audio.mp3')
        await self.voice('пауза'); await self.voice('продовж')
        self.assertEqual(self.commands(), ['radio.play', 'radio.pause', 'radio.resume'])
        self.assertEqual(self.controller.state.audio_url, 'https://example.com/audio.mp3')
    async def test_status_is_limited_to_owner_and_current_recording(self):
        await self.controller.play(audio_url='https://example.com/audio.mp3')
        self.status(identity='other.device', status='paused'); self.assertEqual(self.controller.state.status, 'playing')
        self.status(audio_url='https://example.com/old.mp3', status='paused'); self.assertEqual(self.controller.state.status, 'playing')
        self.status(status='paused'); self.assertEqual(self.controller.state.status, 'paused')
        self.status(status='ended'); await self.voice('стоп'); self.assertEqual(self.commands(), ['radio.play'])
    async def test_late_status_cannot_revive_stopped_recording_and_cleanup_removes_listeners(self):
        await self.controller.play(audio_url='https://example.com/audio.mp3'); await self.controller.stop()
        self.status(status='playing'); self.assertEqual(self.controller.state.status, 'stopped')
        await self.controller.aclose()
        self.assertEqual(self.session.handlers, {}); self.assertEqual(self.room.handlers, {})
    async def test_state_from_loading_player_remains_interruptible(self):
        await self.controller.play(audio_url='https://example.com/audio.mp3'); self.status(status='loading')
        await self.voice('стоп'); self.assertEqual(self.commands(), ['radio.play', 'radio.stop'])
    async def test_native_transport_requires_attested_owner_and_ignores_browser_state(self):
        def capability(identity):
            self.room.handlers['data_received'](types.SimpleNamespace(participant=types.SimpleNamespace(identity=identity), topic='radio-control', data=json.dumps(dict(source='native-radio-player',type='radio.capabilities',transport='livekit')).encode()))
        capability('other.device'); self.assertFalse(self.controller._native_transport)
        capability('owner.device'); await asyncio.sleep(0); self.assertTrue(self.controller._native_transport)
        self.controller._state.audio_url='https://example.com/audio.mp3'
        self.controller._state.status='playing';self.status(status='paused');self.assertEqual(self.controller.state.status,'playing')
    async def test_native_stop_closes_only_the_recording_not_session_input(self):
        self.controller._native_transport=True
        close=AsyncMock();self.controller._room_playback=types.SimpleNamespace(close=close)
        self.controller._state.status='loading'
        await self.controller.stop();close.assert_awaited_once()
        self.assertEqual(self.controller.state.status,'stopped');self.assertIn('radio.transport',self.commands())

    async def test_small_percentages_are_not_interpreted_as_amplification(self):
        await self.controller.set_volume('5%')
        self.assertAlmostEqual(self.controller.state.volume, .05)
        await self.controller.change_volume('+1%')
        self.assertAlmostEqual(self.controller.state.volume, .06)
        await self.controller.set_volume('0%')
        self.assertEqual(self.controller.state.volume, 0)
        await self.controller.set_volume('nan')
        self.assertEqual(self.controller.state.volume, 0)


class ParserTests(unittest.TestCase):
    def test_bounded_explicit_commands(self):
        for text in ['Стоп!', 'будь ласка вимкни музику', 'зупини', 'вимкніть радіо зараз', 'stop audio']:
            self.assertEqual(playback.playback_voice_action(text), 'stop', text)
        for text in ['не стоп', 'стоп ' * 100, None, 'як зупинити запис?', 'stop the timer']:
            self.assertIsNone(playback.playback_voice_action(text), text)


if __name__ == '__main__': unittest.main()
