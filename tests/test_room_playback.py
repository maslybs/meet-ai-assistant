import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch
try: import audioop
except ImportError: sys.modules.setdefault('audioop', types.ModuleType('audioop'))
spec=importlib.util.spec_from_file_location('_room_playback_tests',Path(__file__).resolve().parents[1]/'voice_agent/runtime/room_playback.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)

class RoomPlaybackTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.state=types.SimpleNamespace(status='playing',audio_url='https://example.com/a.mp3',title='test',page_url='',volume=1,playback_rate=1,track_sid='music',error='')
  self.room=types.SimpleNamespace(local_participant=types.SimpleNamespace(unpublish_track=AsyncMock()))
  self.notify=AsyncMock();self.player=module.RoomAudioPlayback(self.room,self.state,self.notify)
  self.player.source=types.SimpleNamespace(clear_queue=lambda:None,aclose=AsyncMock())
 async def asyncTearDown(self): await self.player.close()
 async def test_pause_resume_do_not_mutate_room_or_microphone(self):
  await self.player.pause();self.assertEqual(self.state.status,'paused');self.assertFalse(self.player.ready.is_set())
  await self.player.resume();self.assertEqual(self.state.status,'playing');self.assertTrue(self.player.ready.is_set())
 async def test_seek_keeps_paused_state_and_same_output_source(self):
  source=self.player.source
  await self.player.pause()
  with patch.object(self.player,'_run',new=AsyncMock()):
   await self.player.seek(30);await asyncio.sleep(0)
   self.assertEqual(self.player.position,30);self.assertIs(self.player.source,source);self.assertEqual(self.state.status,'paused')
 async def test_close_unpublishes_only_music_track(self):
  self.player.publication=types.SimpleNamespace(sid='music')
  await self.player.close();self.room.local_participant.unpublish_track.assert_awaited_once_with('music')
 def test_tempo_filter_supports_full_public_speed_range(self):
  self.assertEqual(self.player.tempo_filters(.25),'atempo=0.5,atempo=0.5')
  self.assertEqual(self.player.tempo_filters(3),'atempo=2,atempo=1.5')
