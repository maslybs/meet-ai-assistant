import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from ..resources import read_instructions
from ..access import resolve_grant_key
from ..config import (
    AgentConfig,
    _resolve_voice_override,
    _is_truthy,
    _append_rss_catalog_section,
    _append_radio_catalog_section,
)

_GEMINI_LOGGER = logging.getLogger("voice-agent.gemini")
_VIDEO_LOGGER = logging.getLogger("voice-agent.video")


@dataclass
class SessionSettings:
    instructions: str
    model: str
    voice: str
    temperature: float
    enable_search: bool
    gemini_api_key: Optional[str]


@dataclass
class SessionArtifacts:
    session: Any
    room_input_options: Any
    room_output_options: Any
    video_sampler: Optional[Any]


def normalize_room_name(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def resolve_session_model(requested_model: str) -> str:
    """Allow the operator to recover all rooms from a broken provider model."""
    return os.getenv("VOICE_AGENT_REALTIME_MODEL_OVERRIDE", "").strip() or requested_model


def derive_session_settings(
    base_config: AgentConfig,
    job_metadata: dict[str, Any],
    *,
    room_name: str,
    env_managed_rooms: set[str],
    default_api_key: Optional[str],
) -> SessionSettings:
    voice_override_raw = job_metadata.get("voice")
    voice_override = voice_override_raw.strip() if isinstance(voice_override_raw, str) else None
    temperature_override = job_metadata.get("temperature")
    search_override_raw = job_metadata.get("enable_search")
    if search_override_raw is None:
        search_override_raw = job_metadata.get("search_enabled")

    instructions_override = job_metadata.get("instructions")
    model_override = job_metadata.get("model")
    
    # Language-aware instructions loading
    language = job_metadata.get("language", "uk")
    if not instructions_override:
        if language == "en":
            prompt_path = Path("prompt_en.md")
            if prompt_path.exists():
                try:
                    instructions_override = read_instructions(prompt_path)
                    instructions_override = _append_rss_catalog_section(instructions_override)
                    instructions_override = _append_radio_catalog_section(instructions_override)
                    _GEMINI_LOGGER.info("Loaded English instructions from prompt_en.md")
                except Exception as exc:
                    _GEMINI_LOGGER.warning("Failed to load English prompt: %s", exc)

    effective_instructions = (
        (instructions_override or base_config.instructions).strip() or base_config.instructions
    )
    effective_model = resolve_session_model(
        (model_override or base_config.model).strip() or base_config.model
    )
    effective_voice = (
        (voice_override or base_config.voice).strip()
        or _resolve_voice_override(base_config.voice)
    )
    effective_temperature = float(temperature_override or base_config.temperature)
    effective_search_enabled = base_config.enable_search
    if search_override_raw is not None:
        effective_search_enabled = _is_truthy(search_override_raw)

    gemini_key_override = job_metadata.get("gemini_api_key")
    normalized_room = room_name.casefold() if room_name else ""
    use_env_key = bool(normalized_room and normalized_room in env_managed_rooms)
    gemini_api_key = default_api_key
    if not use_env_key:
        gemini_api_key = gemini_key_override or gemini_api_key
    if "assistant_access_grant" in job_metadata:
        # Recheck signature and revocation on the agent host, before opening Gemini.
        gemini_api_key = resolve_grant_key(
            job_metadata["assistant_access_grant"], room_name,
            job_metadata.get("participantIdentity"),
        )
    elif room_name.startswith('assistant-') and not gemini_key_override:
        raise PermissionError('Private assistant calls require an access grant or a personal API key')

    return SessionSettings(
        instructions=effective_instructions,
        model=effective_model,
        voice=effective_voice,
        temperature=effective_temperature,
        enable_search=effective_search_enabled,
        gemini_api_key=gemini_api_key,
    )


def _resolve_gemini_api_key() -> Optional[str]:
    """
    Support both GOOGLE_API_KEY (default expected by the plugin)
    and GEMINI_API_KEY (commonly used in docs for Gemini).
    """

    return os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")


def _resolve_gemini_tools(*, enable_search: bool) -> list[Any]:
    allow_google_tools = _is_truthy(os.getenv("VOICE_AGENT_ALLOW_GOOGLE_TOOLS", ""))
    if not enable_search or not allow_google_tools:
        if enable_search and not allow_google_tools:
            _GEMINI_LOGGER.info(
                "Gemini search requested but VOICE_AGENT_ALLOW_GOOGLE_TOOLS is disabled; skipping tool setup."
            )
        return []

    try:
        from livekit.plugins import google  # type: ignore
    except ImportError:
        _GEMINI_LOGGER.warning(
            "Gemini search requested but livekit.plugins.google is unavailable; skipping tool setup.",
        )
        return []

    try:
        from google.genai import types as google_types  # type: ignore
    except ImportError as exc:
        _GEMINI_LOGGER.warning(
            "Gemini search requested but google.genai.types is missing: %s", exc
        )
        return []

    try:
        return [google_types.GoogleSearch()]
    except Exception as exc:  # pragma: no cover - defensive guard
        _GEMINI_LOGGER.warning("Failed to configure Gemini Google Search tool: %s", exc)
        return []


def _resolve_video_sampler() -> Optional[Any]:
    """
    Build a voice-activity-aware video sampler so we only forward frames when needed.
    Allows overriding defaults via environment variables.
    """

    try:
        from livekit.agents import voice  # type: ignore
    except ImportError:
        return None

    speaking_fps_raw = os.getenv("VOICE_AGENT_VIDEO_FPS_SPEAKING", "1.0")
    silent_fps_raw = os.getenv("VOICE_AGENT_VIDEO_FPS_SILENT", "0.3")

    try:
        speaking_fps = max(0.0, float(speaking_fps_raw))
        silent_fps = max(0.0, float(silent_fps_raw))
    except ValueError:
        _VIDEO_LOGGER.warning(
            "Invalid VOICE_AGENT_VIDEO_FPS_* values (%s, %s); falling back to defaults.",
            speaking_fps_raw,
            silent_fps_raw,
        )
        speaking_fps, silent_fps = 1.0, 0.3

    return voice.VoiceActivityVideoSampler(
        speaking_fps=speaking_fps,
        silent_fps=silent_fps,
    )


def _log_video_sampler_settings(sampler: Optional[Any]) -> None:
    if sampler is None:
        _VIDEO_LOGGER.info("Video sampler not configured (using SDK defaults).")
        return

    speaking = getattr(sampler, "speaking_fps", "unknown")
    silent = getattr(sampler, "silent_fps", "unknown")
    _VIDEO_LOGGER.info(
        "Video sampler configured (speaking_fps=%s, silent_fps=%s).",
        speaking,
        silent,
    )


def build_agent_session(settings: SessionSettings) -> SessionArtifacts:
    if not _is_truthy(os.getenv("VOICE_AGENT_ENABLE_REALTIME", "1")):
        raise RuntimeError(
            "Google Realtime API usage is disabled (VOICE_AGENT_ENABLE_REALTIME=0). "
            "Remove or set the variable to 1 to enable the voice agent."
        )

    from livekit.agents import AgentSession, RoomInputOptions, RoomOutputOptions  # type: ignore
    from livekit.plugins import google  # type: ignore

    video_sampler = _resolve_video_sampler()
    agent_session_kwargs: dict[str, Any] = {}
    if video_sampler is not None:
        agent_session_kwargs["video_sampler"] = video_sampler

    gemini_tools = _resolve_gemini_tools(enable_search=settings.enable_search)
    runtime_model = resolve_session_model(settings.model)
    llm_kwargs: dict[str, Any] = {
        "model": runtime_model,
        "voice": settings.voice,
        "temperature": settings.temperature,
        "api_key": settings.gemini_api_key,
    }
    model_class = google.realtime.RealtimeModel
    thinking_level = None
    if runtime_model in {"gemini-3.8-live-extended-thinking", "gemini-3.1-flash-live-preview"}:
        from google.genai import types

        thinking_level = "medium"
        llm_kwargs["thinking_config"] = types.ThinkingConfig(
            thinking_level=thinking_level
        )
        if runtime_model == "gemini-3.8-live-extended-thinking":
            from .gemini_live import realtime_model_class

            model_class = realtime_model_class()
            llm_kwargs["tool_behavior"] = types.Behavior.NON_BLOCKING
        else:
            llm_kwargs["tool_behavior"] = types.Behavior.BLOCKING
    if gemini_tools:
        llm_kwargs["_gemini_tools"] = gemini_tools
        _GEMINI_LOGGER.info("Google Search tool enabled for Gemini Realtime session.")

    interruption_duration = float(os.getenv("VOICE_AGENT_MIN_INTERRUPTION_DURATION", "0.2"))
    interruption_words = int(os.getenv("VOICE_AGENT_MIN_INTERRUPTION_WORDS", "0"))
    endpoint_delay = float(os.getenv("VOICE_AGENT_MIN_ENDPOINTING_DELAY", "0.3"))

    session = AgentSession(
        llm=model_class(
            **llm_kwargs,
        ),
        user_away_timeout=None,
        allow_interruptions=True,
        discard_audio_if_uninterruptible=False,
        min_interruption_duration=max(0.05, interruption_duration),
        min_interruption_words=max(0, interruption_words),
        min_endpointing_delay=max(0.0, endpoint_delay),
        **agent_session_kwargs,
    )

    from .diagnostics import attach_session_diagnostics

    attach_session_diagnostics(
        session, model=runtime_model, voice=settings.voice, thinking_level=thinking_level
    )
    _log_video_sampler_settings(video_sampler)
    room_input_options = RoomInputOptions(
        video_enabled=True,
        close_on_disconnect=False,
    )
    room_output_options = RoomOutputOptions(transcription_enabled=True)
    return SessionArtifacts(
        session=session,
        room_input_options=room_input_options,
        room_output_options=room_output_options,
        video_sampler=video_sampler,
    )


__all__ = [
    "SessionSettings",
    "derive_session_settings",
    "normalize_room_name",
    "build_agent_session",
    "SessionArtifacts",
    "_resolve_gemini_api_key",
]
