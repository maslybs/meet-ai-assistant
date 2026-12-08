import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
import contextlib
import io
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("meet_access_test", Path(__file__).resolve().parents[1] / "voice_agent/access.py")
access = importlib.util.module_from_spec(spec)
spec.loader.exec_module(access)


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.file = Path(self.directory.name) / "codes.json"
        self.code = "test-access-code-12345678901234"
        self.code_id = hashlib.sha256(self.code.encode()).hexdigest()
        self.config = {"codes": {self.code_id: {"key_env": "TEST_PROVIDER_KEY", "enabled": True}}}
        self.file.write_text(json.dumps(self.config))
        self.env = patch.dict(os.environ, {"ASSISTANT_ACCESS_CODES_FILE": str(self.file), "LIVEKIT_API_SECRET": "test-signing-secret", "TEST_PROVIDER_KEY": "test-provider-key"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.directory.cleanup()

    def grant(self):
        return access.issue_grant(self.code, "assistant-private-room", "user.device", now=1000)

    def test_code_issues_a_bound_grant_without_exposing_the_code_or_key(self):
        result = self.grant()
        self.assertEqual(result["expiresAt"], 1090000)
        self.assertEqual(access.resolve_grant_key(result["grant"], result["room"], "user.device", now=1001), "test-provider-key")
        visible = json.dumps(result) + access._decode(result["grant"].split(".")[0]).decode()
        self.assertNotIn(self.code, visible)
        self.assertNotIn("test-provider-key", visible)

    def test_room_identity_expiry_and_signature_cannot_be_changed(self):
        token = self.grant()["grant"]
        for room, identity, now in [("other-room", "user.device", 1001), ("assistant-private-room", "other.device", 1001), ("assistant-private-room", "user.device", 1090)]:
            with self.assertRaises(ValueError):
                access.resolve_grant_key(token, room, identity, now=now)
        with self.assertRaises(ValueError):
            access.resolve_grant_key(token + "broken", "assistant-private-room", "user.device", now=1001)

    def test_revocation_applies_to_an_already_issued_grant(self):
        token = self.grant()["grant"]
        self.config["codes"][self.code_id]["enabled"] = False
        self.file.write_text(json.dumps(self.config))
        with self.assertRaises(ValueError):
            access.resolve_grant_key(token, "assistant-private-room", "user.device", now=1001)
        with self.assertRaises(ValueError):
            self.grant()

    def test_invalid_code_and_missing_provider_key_never_use_another_key(self):
        with self.assertRaises(ValueError):
            access.issue_grant("wrong-code-12345678901234", "room", "user.device")
        with patch.dict(os.environ, {"TEST_PROVIDER_KEY": ""}):
            with self.assertRaises(ValueError):
                self.grant()

    def test_malformed_grants_are_rejected(self):
        for token in [None, "", "invalid", "a.b.c", "☀.☀", "a" * 5000]:
            with self.assertRaises((ValueError, TypeError)):
                access.resolve_grant_key(token, "room", "user.device", now=1001)

    def test_short_code_accepts_digits_and_one_middle_dash(self):
        code = '12345678'
        self.config['codes'][hashlib.sha256(code.encode()).hexdigest()] = {'key_env': 'TEST_PROVIDER_KEY', 'enabled': True}
        self.file.write_text(json.dumps(self.config))
        for value in ['12345678', '1234-5678', ' 1234-5678 ']:
            grant = access.issue_grant(value, 'room', 'user.device', now=1000)
            self.assertEqual(access.resolve_grant_key(grant['grant'], 'room', 'user.device', now=1001), 'test-provider-key')
        for value in ['1234567', '123456789', '1234-5679', 'shortkey', None]:
            with self.assertRaises(ValueError): access.issue_grant(value, 'room', 'user.device')

    def test_cli_short_code_is_hashed_and_does_not_replace_existing_codes(self):
        output = io.StringIO()
        with patch('sys.argv', ['meet-access', 'add', '--label', 'Short test', '--key-env', 'TEST_PROVIDER_KEY', '--short']), contextlib.redirect_stdout(output):
            access.main()
        value = output.getvalue().strip()
        self.assertRegex(value, r'^[0-9]{4}-[0-9]{4}$')
        saved = json.loads(self.file.read_text())
        self.assertIn(self.code_id, saved['codes'])
        self.assertNotIn(value, self.file.read_text())
        self.assertNotIn(value.replace('-', ''), self.file.read_text())
        grant = access.issue_grant(value, 'room', 'user.device', now=1000)
        self.assertEqual(access.resolve_grant_key(grant['grant'], 'room', 'user.device', now=1001), 'test-provider-key')

    def test_demo_expiry_caps_grants_and_rejects_issue_and_redemption_at_deadline(self):
        self.config['codes'][self.code_id].update(demo=True, expires_at=1050)
        self.file.write_text(json.dumps(self.config))
        result = self.grant()
        self.assertEqual(result['expiresAt'], 1050000)
        self.assertEqual(result['access'], {'kind': 'demo', 'expiresAt': 1050000, 'expired': False})
        self.assertEqual(access.resolve_grant_deadline(result['grant'], result['room'], 'user.device', now=1001), 1050)
        for now in [1050, 1051]:
            with self.assertRaises(ValueError): access.issue_grant(self.code, 'room', 'user.device', now=now)
            with self.assertRaises(ValueError): access.resolve_grant_key(result['grant'], result['room'], 'user.device', now=now)
        self.assertTrue(access.access_info(self.code, now=1050)['expired'])

    def test_malformed_demo_deadlines_fail_closed_and_standard_code_is_unchanged(self):
        self.assertEqual(self.grant()['access'], {'kind': 'standard', 'expiresAt': None, 'expired': False})
        for expiry in [None, False, '1050', float('nan'), float('inf'), -1]:
            self.config['codes'][self.code_id].update(demo=True, expires_at=expiry)
            self.file.write_text(json.dumps(self.config))
            with self.assertRaises(ValueError): self.grant()

    def test_same_code_grants_do_not_share_room_or_identity(self):
        first = access.issue_grant(self.code, 'assistant-first', 'first.device', now=1000)
        second = access.issue_grant(self.code, 'assistant-second', 'second.device', now=1000)
        self.assertNotEqual(first['grant'], second['grant'])
        with self.assertRaises(ValueError): access.resolve_grant_key(first['grant'], 'assistant-second', 'second.device', now=1001)

    def test_demo_cli_adds_only_a_new_hashed_entry_with_72_hour_lifetime(self):
        output = io.StringIO()
        before = self.config['codes'][self.code_id].copy()
        with patch('sys.argv', ['meet-access', 'add', '--label', 'Demo', '--short', '--demo', '--ttl-hours', '72']), patch.object(access.time, 'time', return_value=1000), contextlib.redirect_stdout(output):
            access.main()
        saved = json.loads(self.file.read_text())
        self.assertEqual(saved['codes'][self.code_id], before)
        key = hashlib.sha256(output.getvalue().strip().replace('-', '').encode()).hexdigest()
        self.assertEqual(saved['codes'][key]['expires_at'], 1000 + 72 * 3600)
        self.assertIs(saved['codes'][key]['demo'], True)


if __name__ == "__main__":
    unittest.main()
