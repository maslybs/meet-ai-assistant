"""Adapt Gemini 3.8 utterance boundaries to the installed LiveKit adapter."""
import json


def normalize_live_message(raw):
    marker = b'"interactionStatus"' if isinstance(raw, bytes) else '"interactionStatus"'
    if marker not in raw:
        return raw
    try:
        message = json.loads(raw)
    except (ValueError, TypeError):
        return raw
    content = message.get("serverContent") if isinstance(message, dict) else None
    if not isinstance(content, dict) or content.get("interactionStatus") != "IN_PROGRESS" or not content.get("turnComplete"):
        return raw
    # Google ends the progress utterance while the tool call is still pending.
    # SDK 1.68 drops interactionStatus; LiveKit otherwise closes the function stream.
    content["turnComplete"] = False
    encoded = json.dumps(message, ensure_ascii=False)
    return encoded.encode("utf-8") if isinstance(raw, bytes) else encoded


def realtime_model_class():
    from livekit.plugins.google.realtime.realtime_api import RealtimeModel, RealtimeSession

    class GeminiRealtimeSession(RealtimeSession):
        async def _recv_task(self, session):
            socket = session._ws
            original_recv = socket.recv

            async def receive(*args, **kwargs):
                return normalize_live_message(await original_recv(*args, **kwargs))

            socket.recv = receive
            try:
                await super()._recv_task(session)
            finally:
                if socket.recv is receive:
                    socket.recv = original_recv

    class GeminiRealtimeModel(RealtimeModel):
        def session(self):
            session = GeminiRealtimeSession(self)
            self._sessions.add(session)
            return session

    return GeminiRealtimeModel
