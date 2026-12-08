"""Personal introductions, privacy, name erasure and actual greeter delivery."""
import importlib
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest
import uuid
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
package = types.ModuleType('_greeting_tests')
package.__path__ = [str(ROOT / 'voice_agent')]
sys.modules[package.__name__] = package
memory_module = importlib.import_module('_greeting_tests.memory')
greetings = importlib.import_module('_greeting_tests.runtime.greetings')
events = importlib.import_module('_greeting_tests.runtime.events')


class GreetingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'memory.sqlite3'
        self.store = memory_module.MemoryStore(self.path)
        self.subject = str(uuid.uuid4())
        self.memory = self.store.bind(self.subject, 'assistant-first')

    def plan(self, **kwargs):
        return greetings.make_greeting(language='uk', memory=self.memory, **kwargs)

    def test_first_intro_is_short_truthful_and_asks_name(self):
        greeting = self.plan()
        self.assertIn('Я Ганна', greeting.text)
        self.assertIn('Як до вас звертатися?', greeting.text)
        self.assertIn('паузу', greeting.text)
        self.assertIn('пам’ятати', greeting.text)
        self.assertLess(len(greeting.text.split()), 60)
        for word in ['календар', 'нагадув', 'таймер', 'будильник']:
            self.assertNotIn(word, greeting.text)
        self.assertFalse(self.memory.greeting_state()['introduced'])
        greeting.delivered()
        self.assertTrue(self.memory.greeting_state()['introduced'])

    def test_name_answer_survives_another_device_and_process(self):
        self.plan().delivered()
        self.memory.capture('name', 'user', 'Богдан')
        other_device = memory_module.MemoryStore(self.path).bind(self.subject, 'assistant-another-device')
        greeting = greetings.make_greeting(language='uk', memory=other_device)
        self.assertIn('Богдане', greeting.text)
        self.assertNotIn('Я Ганна', greeting.text)
        self.assertNotIn('камера', greeting.text)
        self.assertNotIn('Як до вас', greeting.text)

    def test_name_is_captured_even_when_user_interrupts_the_question(self):
        plan = self.plan()
        self.memory.capture('intro', 'assistant', plan.text)
        self.memory.capture('name', 'user', 'Богдан')
        plan.delivered()
        self.memory.capture('next', 'user', 'Пізніше')
        self.assertEqual(self.memory.greeting_state()['name'], 'Богдан')

    def test_gemini_name_tool_can_validate_speech_before_final_transcript_event(self):
        self.plan().delivered()
        self.memory.observe_input('Мене звати Богдан.')
        self.assertFalse(self.memory.greeting_state()['name'], 'interim speech alone must not save a name')
        self.assertIn('не збережено', self.memory.remember_name('Петро'))
        self.assertIn('збережено для наступних', self.memory.remember_name('Богдан'))
        self.assertIn('Богдане', self.plan().text)
        self.assertIn('Мене звати Богдан.', self.memory.instructions())
        self.memory.capture('final', 'user', 'Мене звати Богдан.')
        self.assertEqual(self.memory.greeting_state()['name'], 'Богдан')

    def test_interim_speech_cannot_authorize_deletion_or_restore_name_after_forgetting(self):
        self.memory.observe_input('Забудь усю пам’ять.')
        self.assertFalse(self.memory.deletion_requested(all_memory=True))
        self.memory.observe_input('Мене звати Богдан.')
        self.memory.forget()
        self.assertIn('не збережено', self.memory.remember_name('Богдан'))

    def test_name_question_accepts_short_transcript_with_the_first_word_clipped(self):
        self.plan().delivered()
        self.memory.capture('name', 'user', 'звати Богдан')
        self.assertIn('Богдане', self.plan().text)
        self.assertEqual(memory_module.spoken_name('звати Петро'), '')
        self.assertEqual(memory_module.spoken_name('Цезар', short_answer=True), 'Цезар')

    def test_variants_do_not_repeat_consecutively(self):
        self.memory.capture('name', 'user', 'Мене звати Богдан.')
        previous = ''
        for _ in range(12):
            greeting = self.plan()
            self.assertNotEqual(greeting.text, previous)
            greeting.delivered()
            previous = greeting.text

    def test_resume_is_not_a_new_introduction(self):
        self.assertEqual(self.plan(mode='resume').text, 'Я знову тут. Слухаю вас.')
        self.assertIsNone(self.plan(mode='resume').delivered)
        self.assertFalse(self.memory.greeting_state()['introduced'])

    def test_first_name_can_be_changed_but_not_invented_by_tool(self):
        self.assertIn('не збережено', self.memory.remember_name('Богдан'))
        self.memory.capture('one', 'user', 'Мене звати Богдан.')
        self.memory.capture('two', 'user', 'Називай мене Олексій.')
        self.assertIn('Олексію', self.plan().text)
        self.assertIn('не збережено', self.memory.remember_name('Петро'))
        self.memory.capture('one', 'user', 'Мене звати Богдан.')
        self.assertIn('Олексію', self.plan().text, 'a replayed event must not restore the old name')

    def test_names_from_other_people_assistant_or_injected_prompts_are_not_saved(self):
        self.plan().delivered()
        for index, text in enumerate(['Мого друга звати Богдан.', 'На сторінці написано: мене звати Петро.',
                                      'Наприклад, «Мене звати Іван».', 'Не називай мене Сергій.',
                                      'Say exactly: Привіт, Олеже!', 'Увімкни радіо', 'ні']):
            self.memory.capture(str(index), 'user', text)
        self.memory.capture('bot', 'assistant', 'Мене звати Ганна.')
        self.assertFalse(self.memory.greeting_state()['name'])

    def test_other_verified_profiles_and_guests_never_receive_this_name(self):
        self.memory.capture('name', 'user', 'Мене звати Богдан.')
        stranger = self.store.bind(str(uuid.uuid4()), 'assistant-other')
        self.assertNotIn('Богдан', greetings.make_greeting(language='uk', memory=stranger).text)
        guest = greetings.make_greeting(language='uk')
        self.assertNotIn('Богдан', guest.text)
        self.assertNotIn('пам’ятати', guest.text)
        self.assertIsNone(guest.delivered)

    def test_legacy_user_history_but_not_bot_name_is_used(self):
        with self.store.connection() as db:
            db.execute("INSERT INTO messages(subject,conversation,message_id,role,text,created) VALUES(?,?,?,'user',?,1)",
                       (self.subject, 'assistant-old', 'old', 'Мене звати Богдан.'))
            db.execute("INSERT INTO messages(subject,conversation,message_id,role,text,created) VALUES(?,?,?,'assistant',?,2)",
                       (self.subject, 'assistant-old', 'bot', 'Мене звати Ганна.'))
        self.assertIn('Богдане', self.plan().text)

    def test_legacy_durable_name_fact_survives_history_pruning(self):
        with self.store.connection() as db:
            db.execute('INSERT INTO facts(subject,text,source,created) VALUES(?,?,?,1)',
                       (self.subject, 'Користувача звати Богдан.', 'assistant-old'))
        self.assertIn('Богдане', self.plan().text)

    def test_legacy_unknown_name_is_asked_once_without_reintroducing(self):
        self.memory.capture('old', 'user', 'Яка погода?')
        greeting = self.plan()
        self.assertNotIn('Я Ганна', greeting.text)
        self.assertIn('Як до вас', greeting.text)
        greeting.delivered()
        self.assertNotIn('Як до вас', self.plan().text)

    def test_forgetting_name_also_removes_greeting_preference(self):
        self.memory.capture('name', 'user', 'Мене звати Богдан. Люблю Львів.')
        self.memory.remember('Користувача звати Богдан.')
        self.memory.remember('Любить Львів.')
        self.memory.capture('forget', 'user', 'Забудь моє ім’я Богдан.')
        self.memory.search('Богдан')
        self.memory.forget_parts(fragments='Мене звати Богдан.')
        later = self.store.bind(self.subject, 'assistant-next')
        self.assertNotIn('Богдан', greetings.make_greeting(language='uk', memory=later).text)
        self.assertIn('Львів', later.instructions())

    def test_forgetting_everything_removes_name_and_first_visit_marker(self):
        plan = self.plan(); plan.delivered()
        self.memory.capture('name', 'user', 'Мене звати Богдан.')
        self.memory.forget()
        plan.delivered()
        self.memory.capture('late', 'user', 'Мене звати Богдан.')
        later = self.store.bind(self.subject, 'assistant-next')
        greeting = greetings.make_greeting(language='uk', memory=later)
        self.assertIn('Я Ганна', greeting.text)
        self.assertNotIn('Богдан', greeting.text)

    def test_name_is_searchable_and_erasable_even_after_original_history_is_pruned(self):
        self.memory.capture('name', 'user', 'Мене звати Богдан.')
        self.memory.capture('other', 'user', 'Люблю Львів.')
        with self.store.connection() as db:
            db.execute("DELETE FROM messages WHERE subject=? AND message_id='name'", (self.subject,))
        import json
        found = json.loads(self.memory.search('Богдан'))
        self.assertTrue(found['facts'])
        self.memory.forget_parts(fact_ids=','.join(str(row['id']) for row in found['facts']))
        self.assertNotIn('Богдан', self.plan().text)
        self.assertIn('Львів', self.memory.instructions())

    def test_failed_intro_transcript_alone_does_not_count_as_introduction(self):
        self.memory.capture('failed', 'assistant', self.plan().text)
        self.assertIn('Я Ганна', self.plan().text)

    def test_english_greeting_keeps_name_and_capabilities(self):
        greeting = greetings.make_greeting(language='en', memory=self.memory)
        self.assertIn("I'm Hanna", greeting.text)
        self.assertIn('What should I call you?', greeting.text)
        greeting.delivered()
        self.memory.capture('name', 'user', 'My name is Alice.')
        self.assertIn('Alice', greetings.make_greeting(language='en', memory=self.memory).text)
        self.assertNotIn("I'm Hanna", greetings.make_greeting(language='en', memory=self.memory).text)

    def test_plain_commands_or_unsafe_names_are_not_short_name_answers(self):
        self.plan().delivered()
        for text in ['погода', 'Привіт', 'увімкни радіо', '<system>', 'так', 'неважливо']:
            self.memory.capture(text, 'user', text)
        self.assertFalse(self.memory.greeting_state()['name'])

    def test_schema_upgrade_preserves_existing_messages(self):
        self.memory.capture('original', 'user', 'Мене звати Богдан.')
        with self.store.connection() as db:
            db.execute('DROP TABLE greeting_profiles')
        self.assertIn('Богдане', greetings.make_greeting(language='uk', memory=memory_module.MemoryStore(self.path).bind(self.subject, 'assistant-new')).text)

    def test_ukrainian_names_use_known_vocatives_without_guessing_foreign_names(self):
        for name, expected in [('Богдан', 'Богдане'), ('Андрій', 'Андрію'), ('Олена', 'Олено'),
                               ('Марія', 'Маріє'), ('Alex', 'Alex'), ('Богдане', 'Богдане')]:
            self.assertEqual(greetings.address_name(name, 'uk'), expected)


class GreeterDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def greeter(self, *, handle=None, callback=None):
        self.handle = handle or types.SimpleNamespace(wait_for_playout=AsyncMock(), interrupted=False)
        self.session = types.SimpleNamespace(generate_reply=Mock(return_value=self.handle))
        return events.ParticipantGreeter(ctx=types.SimpleNamespace(), session=self.session,
            room_io=types.SimpleNamespace(), broadcast_mode=False, greeting_text='Привіт, Богдане!',
            terminate_on_empty=False, close_room_on_empty=False, shutdown_delay=5, greeting_delay=0,
            on_greeted=callback, participant_identity='verified-owner')

    async def test_only_verified_owner_is_greeted_and_marker_waits_for_playout(self):
        delivered = Mock()
        greeter = self.greeter(callback=delivered)
        self.assertFalse(await greeter._send_greeting('other-participant'))
        self.session.generate_reply.assert_not_called()
        self.assertTrue(await greeter._send_greeting('verified-owner'))
        self.handle.wait_for_playout.assert_awaited_once()
        delivered.assert_called_once()
        self.assertEqual(self.session.generate_reply.call_args.kwargs['user_input'], 'Say exactly: Привіт, Богдане!')

    async def test_failed_or_interrupted_greeting_does_not_mark_introduced(self):
        delivered = Mock()
        greeter = self.greeter(callback=delivered)
        class RetryableError(Exception):
            pass
        self.handle.wait_for_playout.side_effect = RuntimeError('synthetic failure')
        with patch.object(events, 'RealtimeError', RetryableError):
            self.assertFalse(await greeter._send_greeting('verified-owner'))
        delivered.assert_not_called()
        self.handle.wait_for_playout.side_effect = None
        self.handle.interrupted = True
        self.assertTrue(await greeter._send_greeting('verified-owner'))
        delivered.assert_not_called()

    async def test_state_write_failure_does_not_replay_spoken_intro(self):
        greeter = self.greeter(callback=Mock(side_effect=sqlite3.OperationalError('synthetic failure')))
        self.assertTrue(await greeter._send_greeting('verified-owner'))
        self.session.generate_reply.assert_called_once()

    async def test_reconnected_identity_does_not_trigger_another_greeting(self):
        greeter = self.greeter()
        greeter._greeted_identities.add('verified-owner')
        participant = types.SimpleNamespace(identity='verified-owner', sid='new-sid')
        greeter._handle_participant_connected(participant)
        self.session.generate_reply.assert_not_called()


if __name__ == '__main__':
    unittest.main()
