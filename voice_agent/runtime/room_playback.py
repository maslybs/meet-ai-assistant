"""Play native-client audio through WebRTC's render path, alongside the call.

The microphone and AgentSession input are never changed by this player.
"""
import asyncio
import audioop
import json
import os
from typing import Any

RATE, CHANNELS, FRAME_MS = 48000, 2, 20
FRAME_BYTES = RATE * CHANNELS * 2 * FRAME_MS // 1000


class RoomAudioPlayback:
    def __init__(self, room: Any, state: Any, notify):
        self.room, self.state, self.notify = room, state, notify
        self.source = self.publication = self.process = None
        self.task = self.probe_task = None
        self.ready = asyncio.Event(); self.ready.set()
        self.position = 0.0; self.duration = 0.0
        self.speaking = False
        self.generation = 0

    def snapshot(self):
        return dict(transport='livekit', status=self.state.status, title=self.state.title,
                    audio_url=self.state.audio_url, page_url=self.state.page_url,
                    volume=self.state.volume, playback_rate=self.state.playback_rate,
                    current_time=self.position, duration=self.duration,
                    track_sid=self.state.track_sid, error=self.state.error)

    async def _cancel_decoder(self):
        self.generation += 1
        task, self.task = self.task, None
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self.source:
            self.source.clear_queue()

    async def start(self):
        from livekit import rtc
        self.source = rtc.AudioSource(RATE, CHANNELS, queue_size_ms=80)
        track = rtc.LocalAudioTrack.create_audio_track('radio-playback', self.source)
        options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_SCREENSHARE_AUDIO, dtx=False, red=False)
        options.audio_encoding.max_bitrate = 128000
        self.publication = await self.room.local_participant.publish_track(track, options)
        self.state.track_sid = self.publication.sid
        self.state.status = 'loading'
        self.probe_task = asyncio.create_task(self._probe_duration())
        self.task = asyncio.create_task(self._run(self.generation, 0.0, self.state.playback_rate))
        await self.notify()

    async def _probe_duration(self):
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                os.getenv('VOICE_AGENT_FFPROBE_BIN', 'ffprobe'), '-v', 'error',
                '-show_entries', 'format=duration', '-of', 'json', self.state.audio_url,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            output, _ = await asyncio.wait_for(process.communicate(), timeout=8)
            duration = float(json.loads(output).get('format', {}).get('duration', 0))
            if 0 < duration < 604800:
                self.duration = duration
                await self.notify()
        except (OSError, ValueError, asyncio.TimeoutError):
            pass
        finally:
            if process and process.returncode is None:
                process.kill(); await process.wait()

    async def pause(self):
        self.ready.clear()
        if self.source: self.source.clear_queue()
        self.state.status = 'paused'; await self.notify()

    async def resume(self):
        if self.state.status == 'ended': await self.seek(0)
        self.state.status = 'playing'; self.ready.set(); await self.notify()

    async def seek(self, position):
        paused = self.state.status == 'paused'
        await self._cancel_decoder()
        self.position = max(0.0, min(position, self.duration) if self.duration else position)
        if not paused: self.ready.set()
        self.state.status = 'paused' if paused else 'loading'
        self.task = asyncio.create_task(self._run(self.generation, self.position, self.state.playback_rate))
        await self.notify()

    async def close(self):
        await self._cancel_decoder()
        if self.probe_task:
            self.probe_task.cancel(); await asyncio.gather(self.probe_task, return_exceptions=True)
        if self.publication:
            await self.room.local_participant.unpublish_track(self.publication.sid)
            self.publication = None
        if self.source:
            await self.source.aclose(); self.source = None
        self.state.track_sid = ''

    @staticmethod
    def tempo_filters(rate):
        filters = []
        while rate < 0.5: filters.append('atempo=0.5'); rate /= 0.5
        while rate > 2: filters.append('atempo=2'); rate /= 2
        filters.append('atempo='+str(rate))
        return ','.join(filters)

    async def _run(self, generation, position, rate):
        from livekit import rtc
        process = None
        try:
            args = [os.getenv('VOICE_AGENT_FFMPEG_BIN', 'ffmpeg'), '-hide_banner', '-loglevel', 'error', '-nostdin',
                    '-rw_timeout', '15000000']
            if position: args += ['-ss', str(position)]
            args += ['-i', self.state.audio_url, '-vn', '-af', self.tempo_filters(rate),
                     '-f', 's16le', '-acodec', 'pcm_s16le', '-ac', str(CHANNELS), '-ar', str(RATE), 'pipe:1']
            process = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            self.process = process
            last_notify = 0.0
            while generation == self.generation:
                await self.ready.wait()
                final = False
                try: chunk = await process.stdout.readexactly(FRAME_BYTES)
                except asyncio.IncompleteReadError as error: chunk, final = error.partial, True
                # A pause may arrive while the network read is pending.
                await self.ready.wait()
                if chunk:
                    chunk = chunk[:len(chunk) // (CHANNELS * 2) * (CHANNELS * 2)]
                    volume = self.state.volume * (0.16 if self.speaking else 1)
                    if volume != 1: chunk = audioop.mul(chunk, 2, volume)
                    frame = rtc.AudioFrame(
                        data=chunk, sample_rate=RATE, num_channels=CHANNELS,
                        samples_per_channel=len(chunk) // (CHANNELS * 2))
                    await self.source.capture_frame(frame)
                    self.position += len(chunk) / (RATE * CHANNELS * 2) * rate
                    if self.state.status != 'paused': self.state.status = 'playing'
                    now = asyncio.get_running_loop().time()
                    if now - last_notify >= 1:
                        await self.notify(); last_notify = now
                if final:
                    code = await process.wait()
                    if code: raise RuntimeError('decoder failed')
                    await self.source.wait_for_playout()
                    self.state.status = 'ended'; await self.notify(); break
        except asyncio.CancelledError:
            raise
        except Exception:
            if generation == self.generation:
                self.state.status = 'error'; self.state.error = 'Не вдалося відтворити запис. Спробуйте інший запис.'
                await self.notify()
        finally:
            if process and process.returncode is None:
                process.terminate()
                try: await asyncio.wait_for(process.wait(), timeout=2)
                except asyncio.TimeoutError: process.kill(); await process.wait()
            if self.process is process: self.process = None
