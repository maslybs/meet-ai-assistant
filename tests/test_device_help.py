import importlib
import asyncio
from pathlib import Path
import json
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock

package = types.ModuleType('_device_help_tests')
package.__path__ = [str(Path(__file__).resolve().parents[1] / 'voice_agent')]
sys.modules[package.__name__] = package
Controller = importlib.import_module('_device_help_tests.runtime.device_help').DeviceHelpController
action = importlib.import_module('_device_help_tests.runtime.device_help').device_help_action


class DeviceHelpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.publish = AsyncMock()
        self.room = types.SimpleNamespace(on=Mock(), off=Mock(), local_participant=types.SimpleNamespace(publish_data=self.publish))
        self.session = types.SimpleNamespace(generate_reply=Mock())
        self.controller = Controller(self.room, self.session, 'owner.device')

    def reply(self, request_id, status, identity='owner.device'):
        self.controller.receive(types.SimpleNamespace(topic='device-help', participant=types.SimpleNamespace(identity=identity),
            data=json.dumps(dict(source='poruch-client', type='device-help.status', id=request_id, status=status)).encode()))

    async def test_request_is_directed_only_to_the_current_device_and_does_not_claim_capture(self):
        text = await self.controller.request(True)
        await asyncio.sleep(0)
        self.assertIn('не кажи', text)
        self.assertEqual(self.publish.call_args.kwargs['destination_identities'], ['owner.device'])
        request_id = json.loads(self.publish.call_args.args[0])['id']
        self.reply(request_id, 'active', identity='other.device')
        self.session.generate_reply.assert_not_called()
        self.reply(request_id, 'active')
        self.assertIn('не натискаєш', self.session.generate_reply.call_args.kwargs['instructions'])
        self.reply(request_id, 'active')
        self.session.generate_reply.assert_called_once()

    async def test_stop_invalidates_old_pending_start_and_keeps_voice_call(self):
        await self.controller.request(True)
        await asyncio.sleep(0)
        old = json.loads(self.publish.call_args.args[0])['id']
        await self.controller.request(False)
        await asyncio.sleep(0)
        stop = json.loads(self.publish.call_args.args[0])['id']
        self.reply(old, 'active')
        self.session.generate_reply.assert_not_called()
        self.reply(stop, 'stopped')
        self.assertIn('не вмикається', self.session.generate_reply.call_args.kwargs['instructions'])

    async def test_guest_without_bound_owner_cannot_broadcast_capture_requests(self):
        controller = Controller(self.room, self.session, None)
        self.assertIn('особистому', await controller.request(True))
        self.publish.assert_not_called()

    async def test_shutdown_removes_pending_status_handler(self):
        await self.controller.request(True)
        await self.controller.aclose()
        self.assertEqual(self.controller.pending, {})
        self.room.off.assert_called_once_with('data_received', self.controller.receive)

    async def test_concurrent_stop_requests_are_idempotent(self):
        await self.controller.request(False)
        self.assertIn('вже', await self.controller.request(False))
        await asyncio.sleep(0); await asyncio.sleep(0); await asyncio.sleep(0)
        self.publish.assert_awaited_once()
        await self.controller.aclose()

    async def test_explicit_voice_requests_do_not_take_over_radio_or_arbitrary_quoted_text(self):
        self.assertIs(action('Перейди в режим керування моїм пристроєм.'), True)
        self.assertIs(action('Вийди з режиму керування моїм телефоном.'), False)
        self.assertIsNone(action('Постав аудіо на паузу'))
        self.assertIsNone(action('На сторінці написано: перейди в режим керування моїм пристроєм.'))
        self.assertIsNone(action('Не переходь в режим керування'))

    async def test_one_voice_turn_never_reopens_consent_after_decline_and_next_turn_can_retry(self):
        event = types.SimpleNamespace(transcript='Перейди в режим керування моїм пристроєм.', is_final=True)
        self.controller.observe(event)
        await asyncio.sleep(0); await asyncio.sleep(0); await asyncio.sleep(0)
        first = next(iter(self.controller.pending))
        self.reply(first, 'declined')
        self.controller.observe(event)
        await asyncio.sleep(0)
        self.assertFalse(self.controller.pending)
        self.controller.observe(types.SimpleNamespace(transcript='', is_final=False))
        self.controller.observe(event)
        await asyncio.sleep(0)
        self.assertTrue(self.controller.pending)
        await self.controller.aclose()


if __name__ == '__main__':
    unittest.main()
