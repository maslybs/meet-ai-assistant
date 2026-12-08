import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import uuid

spec = importlib.util.spec_from_file_location('isolated_memory', Path(__file__).parents[1] / 'voice_agent/memory.py')
memory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(memory)


class PersonalMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'memory.sqlite3'
        self.store = memory.MemoryStore(self.path)
        self.a, self.b = str(uuid.uuid4()), str(uuid.uuid4())

    def signed(self, subject, device=None, room=None, **changes):
        device = device or str(uuid.uuid4()); room = room or 'assistant-' + str(uuid.uuid4())
        claims = dict(v=1, aud='meet-memory', sub=subject, device=device, room=room, identity=subject+'.'+device, iat=1000, exp=2000)
        claims.update(changes)
        enc = lambda x: base64.urlsafe_b64encode(x).rstrip(b'=').decode()
        payload = enc(json.dumps(claims).encode())
        sig = enc(hmac.new(b'secret', ('meet-memory-v1.'+payload).encode(), hashlib.sha256).digest())
        return payload+'.'+sig, claims

    def test_two_users_never_share_history_or_facts_even_with_same_provider_credentials(self):
        a = self.store.bind(self.a, 'assistant-one'); b = self.store.bind(self.b, 'assistant-two')
        a.capture('a1', 'user', 'Моє улюблене місто — Полтава.'); a.remember('Улюблене місто — Полтава.')
        b.capture('b1', 'user', 'Моє улюблене місто — Львів.'); b.remember('Улюблене місто — Львів.')
        self.assertNotIn('Полтава', str(b.history()) + b.instructions())
        self.assertNotIn('Львів', str(a.history()) + a.instructions())
        self.assertIn('Полтава', str(memory.MemoryStore(self.path).bind(self.a, 'assistant-next').history()))

    def test_paired_devices_same_subject_recall_across_unique_rooms(self):
        proofs = [self.signed(self.a), self.signed(self.a)]
        bound = []
        for proof, claims in proofs:
            uid = memory.verified_subject(proof, claims['room'], claims['identity'], secret='secret', now=1100)
            bound.append(self.store.bind(uid, claims['room']))
        bound[0].capture('x', 'user', 'Пам’ятай мою улюблену книжку.'); bound[0].remember('Користувач любить книжку.')
        self.assertTrue(bound[1].history()); self.assertIn('любить книжку', bound[1].instructions())
        self.assertNotEqual(proofs[0][1]['device'], proofs[1][1]['device'])
        self.assertNotEqual(proofs[0][1]['room'], proofs[1][1]['room'])

    def test_forgery_other_room_identity_expired_and_wrong_audience_are_rejected(self):
        token, claims = self.signed(self.a)
        for value, room, identity in [(token[:-3]+'xxx',claims['room'],claims['identity']),
                                      (token,'assistant-other',claims['identity']),
                                      (token,claims['room'],self.b+'.'+claims['device'])]:
            with self.assertRaises(PermissionError): memory.verified_subject(value, room, identity, secret='secret', now=1100)
        for change in [dict(exp=1000),dict(exp=999999),dict(aud='meet-assistant'),dict(sub='../other')]:
            value, fields = self.signed(self.a, **change)
            with self.assertRaises(PermissionError): memory.verified_subject(value, fields['room'], fields['identity'], secret='secret', now=1100)

    def test_guests_have_no_global_memory_and_arbitrary_ids_are_not_a_scope(self):
        self.assertIsNone(memory.memory_for_call({'userId':self.a}, 'demo-room'))
        with self.assertRaises(PermissionError): self.store.bind('../someone', 'assistant-one')
        with self.assertRaises(PermissionError): self.store.bind(self.a, '../db')

    def test_forget_only_clears_current_subject_and_stops_current_capture(self):
        a = self.store.bind(self.a, 'assistant-one'); b = self.store.bind(self.b, 'assistant-two')
        for target in [a,b]: target.capture('x','user','Збережені відомості.'); target.remember('Підтверджена згадка.')
        a.forget();a.capture('late','user','Це не має повернутися.')
        self.assertEqual(a.history(),[]);self.assertTrue(b.history());self.assertNotIn('Підтверджена згадка',a.instructions())

    def test_duplicate_events_and_key_redaction_and_fact_source(self):
        a = self.store.bind(self.a, 'assistant-one')
        self.assertIn('Спершу',a.remember('Без підтвердженого джерела.'))
        secret = 'AIza' + 'x'*32
        a.capture('same','user','Мій ключ '+secret);a.capture('same','user','Мій ключ '+secret)
        self.assertEqual(len(a.history()),1);self.assertNotIn(secret,str(a.history()))
        self.assertIn('не збережено',a.remember(secret))
        self.assertEqual(self.path.stat().st_mode & 0o777,0o600)

    def test_concurrent_users_and_restart_keep_isolation(self):
        def write(index):
            subject = self.a if index%2 else self.b
            self.store.bind(subject,'assistant-parallel').capture(str(index),'user',('A' if index%2 else 'B')+str(index))
        with ThreadPoolExecutor(max_workers=8) as pool: list(pool.map(write,range(60)))
        restarted=memory.MemoryStore(self.path)
        for subject,prefix in [(self.a,'A'),(self.b,'B')]:
            history=restarted.bind(subject,'assistant-next').history()
            self.assertEqual(len(history),24);self.assertTrue(all(item['text'].startswith(prefix) for item in history))

    def test_selective_forgetting_preserves_other_facts_users_and_sentence_parts(self):
        a=self.store.bind(self.a,'assistant-one');b=self.store.bind(self.b,'assistant-two')
        a.capture('one','user','Я люблю котів. Мене звати Ліда.')
        a.remember('Люблю котів.');a.remember('Мене звати Ліда.','critical')
        b.capture('two','user','Люблю котів.');b.remember('Люблю котів.')
        found=json.loads(a.search('кот'))
        a.forget_parts(str(found['facts'][0]['id']),'Я люблю котів.')
        self.assertNotIn('котів',a.instructions());self.assertIn('Ліда',a.instructions())
        self.assertIn('котів',b.instructions())
        a.capture('late','assistant','Я люблю котів.')
        self.assertNotIn('котів',str(a.history()))
        self.assertIn('не збережено',a.remember('Люблю котів.'))

    def test_forgetting_needs_search_and_cannot_select_another_users_id(self):
        a=self.store.bind(self.a,'assistant-one');b=self.store.bind(self.b,'assistant-two')
        b.capture('two','user','Важливий факт.');b.remember('Важливий факт.')
        foreign=json.loads(b.search('факт'))['facts'][0]['id']
        self.assertIn('Спочатку',a.forget_parts(str(foreign)))
        self.assertIn('Важливий факт',b.instructions())

    def test_fragment_deletion_keeps_the_rest_of_a_combined_fact(self):
        a=self.store.bind(self.a,'assistant-one');a.capture('one','user','Живу в Полтаві. Маю кота.')
        a.remember('Живу в Полтаві. Маю кота.')
        a.search('Полтав');a.forget_parts(fragments='Живу в Полтаві.')
        self.assertNotIn('Полтаві',a.instructions());self.assertIn('Маю кота',a.instructions())

    def test_forgetting_request_itself_does_not_reintroduce_deleted_information(self):
        a=self.store.bind(self.a,'assistant-one');a.capture('one','user','Моє улюблене місто Полтава.')
        a.remember('Моє улюблене місто Полтава.')
        a.capture('old-answer','assistant','Полтава — ваше улюблене місто. Ім’я лишається незмінним.')
        request='Забудь лише Полтава як моє улюблене місто.'
        a.capture('forget','user',request);found=json.loads(a.search('Полтава'))
        a.forget_parts(str(found['facts'][0]['id']),'Моє улюблене місто Полтава.')
        a.capture('late-request','user',request)
        a.capture('late-answer','assistant','Я видалила згадку про Полтаву.')
        self.assertNotIn('Полтава',a.instructions())
        self.assertNotIn('Полтаву',a.instructions())

    def test_deduplication_keeps_important_old_facts_beyond_the_old_200_fact_limit(self):
        a=self.store.bind(self.a,'assistant-one');a.capture('one','user','Це мої факти.')
        a.remember('Живу в Полтаві.','critical');a.remember('ЖИВУ В ПОЛТАВІ!')
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM facts WHERE subject=?',(self.a,)).fetchone()[0],1)
            for i in range(205):db.execute('INSERT INTO facts(subject,text,source,created) VALUES(?,?,?,?)',(self.a,'Згадка '+str(i),'assistant-one',i))
        a.remember('Новий важливий факт.')
        self.assertIn('ПОЛТАВІ',a.instructions())
        self.assertTrue(json.loads(a.search('Полтав'))['facts'])

    def test_only_explicit_user_requests_authorize_deletion_and_partial_is_not_all(self):
        a=self.store.bind(self.a,'assistant-one')
        for text in ['Не забудь купити хліб','Як видалити пам’ять?','Привіт']:
            a.capture(text,'user',text);self.assertFalse(a.deletion_requested())
        a.capture('part','user','Забудь мою адресу.')
        self.assertTrue(a.deletion_requested());self.assertFalse(a.deletion_requested(all_memory=True))
        a.capture('mixed','user','Забудь Полтава як моє місто, але не видаляй моє ім’я.')
        self.assertTrue(a.deletion_requested());self.assertFalse(a.deletion_requested(all_memory=True))
        a.capture('all','user','Забудь усе.')
        self.assertTrue(a.deletion_requested(all_memory=True))

    def test_history_is_bounded_without_evicting_saved_facts(self):
        a=self.store.bind(self.a,'assistant-one');a.capture('start','user','Важливі дані.');a.remember('Важливий факт.')
        for i in range(50):a.capture(str(i),'user','x'*4000)
        with self.store.connection() as db:self.assertLessEqual(db.execute('SELECT SUM(LENGTH(text)) FROM messages WHERE subject=?',(self.a,)).fetchone()[0],160000)
        self.assertIn('Важливий факт',a.instructions())


if __name__ == '__main__': unittest.main()
