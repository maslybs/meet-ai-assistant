"""Session health logs without conversation text, arguments, or credentials."""
import logging

_LOGGER = logging.getLogger("voice-agent.health")


def attach_session_diagnostics(session, *, model, voice, thinking_level=None):
    _LOGGER.info(
        "Session configured model=%s voice=%s thinking=%s",
        model, voice, thinking_level or "default",
    )

    @session.on("function_tools_executed")
    def tools_executed(event):
        calls = event.function_calls
        outputs = event.function_call_outputs
        for index, call in enumerate(calls):
            output = outputs[index] if index < len(outputs) else None
            status = "missing_output" if output is None else (
                "error" if output.is_error else "ok"
            )
            log = _LOGGER.info if status == "ok" else _LOGGER.warning
            log("Tool completed name=%s status=%s", call.name, status)

    @session.on("error")
    def session_error(event):
        _LOGGER.error(
            "Session error type=%s recoverable=%s",
            type(event.error).__name__, getattr(event.error, "recoverable", None),
        )

    @session.on("close")
    def session_closed(event):
        _LOGGER.info(
            "Session closed reason=%s error_type=%s",
            event.reason, type(event.error).__name__ if event.error else "none",
        )

    @session.on("user_input_transcribed")
    def input_transcribed(event):
        # Metadata only: never retain the caller's words in service health logs.
        if event.is_final:
            _LOGGER.info("User speech recognized characters=%s", len(event.transcript or ''))
