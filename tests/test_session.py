"""Recovery model selection and privacy of session health logs."""
import importlib
import contextlib
import io
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
package = types.ModuleType("_session_tests")
package.__path__ = [str(ROOT / "voice_agent")]
sys.modules[package.__name__] = package
session_module = importlib.import_module("_session_tests.runtime.session")
diagnostics = importlib.import_module("_session_tests.runtime.diagnostics")
AgentConfig = importlib.import_module("_session_tests.config").AgentConfig


class FakeSession:
    def __init__(self, **kwargs):
        self.options = kwargs
        self.handlers = {}

    def on(self, name):
        def attach(handler):
            self.handlers[name] = handler
            return handler
        return attach


class ModelRecoveryTests(unittest.TestCase):
    def test_access_grant_resolves_a_server_key_before_creating_a_session(self):
        config = AgentConfig(instructions="test", agent_name="test", voice="Leda")
        with patch.object(session_module, "resolve_grant_key", return_value="server-key") as resolve:
            settings = session_module.derive_session_settings(config,
                {"assistant_access_grant": "test-grant", "participantIdentity": "user.device", "gemini_api_key": "other-key"},
                room_name="private-room", env_managed_rooms=set(), default_api_key="default-key")
        self.assertEqual(settings.gemini_api_key, "server-key")
        resolve.assert_called_once_with("test-grant", "private-room", "user.device")

    def test_invalid_access_never_falls_back_to_the_server_default_key(self):
        config = AgentConfig(instructions="test", agent_name="test", voice="Leda")
        with patch.object(session_module, "resolve_grant_key", side_effect=ValueError("Access denied")):
            with self.assertRaises(ValueError):
                session_module.derive_session_settings(config, {"assistant_access_grant": "invalid"},
                    room_name="private-room", env_managed_rooms=set(), default_api_key="default-key")

    def test_server_override_applies_even_to_old_client_metadata(self):
        config = AgentConfig(instructions="test", agent_name="test", model="base", voice="Leda")
        with patch.dict(os.environ, {"VOICE_AGENT_REALTIME_MODEL_OVERRIDE": "gemini-3.1-flash-live-preview"}):
            settings = session_module.derive_session_settings(
                config, {"model": "gemini-3.8-live-extended-thinking"},
                room_name="test", env_managed_rooms=set(), default_api_key=None,
            )
        self.assertEqual(settings.model, "gemini-3.1-flash-live-preview")
        self.assertEqual(settings.voice, "Leda")

    def test_empty_override_preserves_requested_model(self):
        with patch.dict(os.environ, {"VOICE_AGENT_REALTIME_MODEL_OVERRIDE": "  "}):
            self.assertEqual(session_module.resolve_session_model("original"), "original")

    def test_recovery_model_keeps_medium_thinking_and_blocking_tools(self):
        agents = types.ModuleType("livekit.agents")
        agents.AgentSession = FakeSession
        agents.RoomInputOptions = agents.RoomOutputOptions = lambda **kwargs: kwargs
        plugins = types.ModuleType("livekit.plugins")
        plugins.google = types.SimpleNamespace(realtime=types.SimpleNamespace(
            RealtimeModel=lambda **kwargs: kwargs,
        ))
        genai = types.ModuleType("google.genai")
        genai.types = types.SimpleNamespace(
            ThinkingConfig=lambda **kwargs: kwargs,
            Behavior=types.SimpleNamespace(BLOCKING="BLOCKING", NON_BLOCKING="NON_BLOCKING"),
        )
        modules = {"livekit.agents": agents, "livekit.plugins": plugins, "google.genai": genai}
        settings = session_module.SessionSettings("test", "gemini-3.8-live-extended-thinking", "Leda", 0.8, False, None)
        with patch.dict(sys.modules, modules), patch.dict(os.environ, {
            "VOICE_AGENT_ENABLE_REALTIME": "1",
            "VOICE_AGENT_REALTIME_MODEL_OVERRIDE": "gemini-3.1-flash-live-preview",
        }), patch.object(session_module, "_resolve_video_sampler", return_value=None):
            artifact = session_module.build_agent_session(settings)
        self.assertFalse(artifact.session.options["discard_audio_if_uninterruptible"], "User commands must not be dropped while an agent utterance cannot be interrupted")
        options = artifact.session.options["llm"]
        self.assertEqual(options["model"], "gemini-3.1-flash-live-preview")
        self.assertEqual(options["voice"], "Leda")
        self.assertEqual(options["thinking_config"], {"thinking_level": "medium"})
        self.assertEqual(options["tool_behavior"], "BLOCKING")


class HealthLogTests(unittest.TestCase):
    def test_tool_failure_is_logged_without_arguments_or_output(self):
        session = FakeSession()
        diagnostics.attach_session_diagnostics(session, model="model", voice="Leda")
        event = types.SimpleNamespace(
            function_calls=[types.SimpleNamespace(name="get_weather", arguments="private-input")],
            function_call_outputs=[types.SimpleNamespace(is_error=True, output="private-output")],
        )
        with self.assertLogs(diagnostics._LOGGER, level="WARNING") as logs:
            session.handlers["function_tools_executed"](event)
        message = " ".join(logs.output)
        self.assertIn("name=get_weather status=error", message)
        self.assertNotIn("private-input", message)
        self.assertNotIn("private-output", message)

    def test_missing_output_and_session_error_do_not_break_logging(self):
        session = FakeSession()
        diagnostics.attach_session_diagnostics(session, model="model", voice="Leda")
        event = types.SimpleNamespace(
            function_calls=[types.SimpleNamespace(name="get_weather")], function_call_outputs=[],
        )
        with self.assertLogs(diagnostics._LOGGER, level="WARNING") as logs:
            session.handlers["function_tools_executed"](event)
            session.handlers["error"](types.SimpleNamespace(error=RuntimeError("private-key")))
        message = " ".join(logs.output)
        self.assertIn("missing_output", message)
        self.assertIn("type=RuntimeError", message)
        self.assertNotIn("private-key", message)


class StartupPrivacyTests(unittest.TestCase):
    def test_credentials_are_used_but_not_printed_in_either_startup_mode(self):
        agent = types.ModuleType("_session_tests.agent")
        agent.LIVEKIT_IMPORT_ERROR = None
        entrypoint = types.ModuleType("_session_tests.runtime.entrypoint")
        entrypoint.run_job = None
        with patch.dict(sys.modules, {agent.__name__: agent, entrypoint.__name__: entrypoint}):
            cli = importlib.import_module("_session_tests.cli")
        for mode in ["connect", "dispatch"]:
            with self.subTest(mode=mode):
                env = {
                    "VOICE_AGENT_AUTOSTART_MODE": mode, "VOICE_AGENT_ROOM": "test-room",
                    "VOICE_AGENT_WAIT_FOR_OCCUPANT": "false",
                    "LIVEKIT_API_KEY": "private-key", "LIVEKIT_API_SECRET": "private-secret",
                }
                output = io.StringIO()
                with patch.dict(os.environ, env, clear=True), patch.object(cli.sys, "argv", ["main.py"]), contextlib.redirect_stderr(output):
                    cli._apply_env_cli_defaults()
                    self.assertIn("private-key", cli.sys.argv)
                    self.assertIn("private-secret", cli.sys.argv)
                self.assertNotIn("private-key", output.getvalue())
                self.assertNotIn("private-secret", output.getvalue())
