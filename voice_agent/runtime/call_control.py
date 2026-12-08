"""Leave a call only after the farewell has finished playing."""
import asyncio
import logging
from pathlib import Path
import wave

_LOGGER = logging.getLogger("voice-agent.call")


async def farewell_audio():
    from livekit import rtc

    path = Path(__file__).resolve().parent.parent / "data/goodbye-leda.wav"
    with wave.open(str(path), "rb") as source:
        rate, channels = source.getframerate(), source.getnchannels()
        if source.getsampwidth() != 2:
            raise ValueError("Unsupported farewell format")
        while data := source.readframes(rate // 50):
            yield rtc.AudioFrame(data=data, sample_rate=rate, num_channels=channels,
                                 samples_per_channel=len(data) // (2 * channels))


class CallController:
    def __init__(self, *, session, shutdown, radio_playback=None):
        self.session = session
        self.shutdown = shutdown
        self.radio_playback = radio_playback
        self.ending = False

    async def end(self, context):
        if self.ending:
            return
        self.ending = True
        try:
            context.disallow_interruptions()
            if self.radio_playback is not None:
                await self.radio_playback.stop()
            await asyncio.wait_for(context.wait_for_playout(), timeout=10)
            self.session.input.set_audio_enabled(False)
            # Fixed audio avoids another Gemini tool turn while ending this one.
            speech = self.session.say(
                "До зустрічі!", audio=farewell_audio(),
            )
            await asyncio.wait_for(speech.wait_for_playout(), timeout=25)
        except Exception as error:
            # An unavailable speech provider must not trap the user in a call.
            _LOGGER.warning("Farewell failed type=%s", type(error).__name__)
        finally:
            _LOGGER.info("Leaving call at user request")
            self.shutdown("user-requested-end")
