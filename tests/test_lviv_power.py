import unittest
from datetime import datetime,date
from voice_agent.tools import lviv_power as p
class PowerTests(unittest.TestCase):
    def fixture(self):
        rows=['Графік погодинних відключень на 08.12.2026','Інформація станом на 19:11 08.12.2026']
        rows += [f'Група {i}.{j}. '+('Електроенергії немає з 19:30 до 22:30.' if (i,j)==(3,2) else 'Електроенергія є.') for i in range(1,7) for j in (1,2)]
        return {'rawHtml':''.join(f'<p>{r}</p>' for r in rows)}
    def test_valid(self):
        _,g=p.parse_schedule(self.fixture(),date(2026,12,8),datetime(2026,12,8,20,tzinfo=p.KYIV))
        self.assertEqual(g['3.2'],[(1170,1350)])
        self.assertEqual(g['6.2'],[])
    def test_wrong_date(self):
        with self.assertRaises(ValueError): p.parse_schedule(self.fixture(),date(2026,12,9),datetime(2026,12,8,20,tzinfo=p.KYIV))
    def test_missing_group(self):
        item=self.fixture();item['rawHtml']=item['rawHtml'].replace('Група 6.2.','Інша група.')
        with self.assertRaises(ValueError): p.parse_schedule(item,date(2026,12,8),datetime(2026,12,8,20,tzinfo=p.KYIV))
    def test_no_schedule(self):
        self.assertIsNone(p.parse_schedule({},date(2026,12,9),datetime(2026,12,8,20,tzinfo=p.KYIV)))

class AsyncPowerTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_shape_and_midnight(self):
        from unittest.mock import AsyncMock,patch
        import json
        item=PowerTests().fixture()
        item['name']='Today'
        item['rawHtml']=item['rawHtml'].replace('з 19:30 до 22:30','з 19:30 до 24:00')
        now=datetime(2026,12,8,20,tzinfo=p.KYIV)
        with patch.object(p,'fetch_bytes',AsyncMock(return_value=json.dumps(item).encode())):
            r=await p.get_schedule('3.2',now=now)
        self.assertEqual(r['status'],'ok')
        self.assertEqual(r['planned_now'],'off')
        self.assertIsNone(r['next_planned_on'])
        self.assertEqual(r['current_outage_ends'],'24:00')
    async def test_fallback_official_website_menu(self):
        from unittest.mock import AsyncMock,patch
        from urllib.error import URLError
        import json
        item=PowerTests().fixture()
        item['name']='Today'
        menus=[{'type':'photo-grafic','menuItems':[item]}]
        with patch.object(p,'fetch_bytes',AsyncMock(side_effect=[URLError('temporary'),json.dumps(menus).encode()])):
            r=await p.get_schedule('3.2',now=datetime(2026,12,8,20,tzinfo=p.KYIV))
        self.assertEqual(r['source_route'],'website_menu_fallback')
        self.assertEqual(r['next_planned_on'],'22:30')
    async def test_network_failure_does_not_guess(self):
        from unittest.mock import AsyncMock,patch
        from urllib.error import URLError
        with patch.object(p,'fetch_bytes',AsyncMock(side_effect=URLError('unavailable'))):
            r=await p.get_schedule('3.2',now=datetime(2026,12,8,20,tzinfo=p.KYIV))
        self.assertEqual(r['status'],'unavailable')
        self.assertNotIn('outages',r)
    async def test_unpublished_tomorrow(self):
        from unittest.mock import AsyncMock,patch
        with patch.object(p,'fetch_bytes',AsyncMock(return_value=b'{"name":"Tomorrow"}')):
            r=await p.get_schedule('3.2','tomorrow',now=datetime(2026,12,8,20,tzinfo=p.KYIV))
        self.assertEqual(r['status'],'not_published')

class QueueMemoryTests(unittest.TestCase):
    def test_queue_is_profile_specific_and_persists(self):
        from voice_agent.memory import MemoryStore
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import uuid
        with TemporaryDirectory() as tmp:
            store=MemoryStore(Path(tmp)/'memory.sqlite3')
            a,b=str(uuid.uuid4()),str(uuid.uuid4())
            first=store.bind(a,'assistant-first')
            self.assertIsNone(first.lviv_power_group())
            self.assertFalse(first.set_lviv_power_group('3.2'))
            first.observe_input('Моя черга 3.2')
            self.assertTrue(first.set_lviv_power_group('3.2'))
            self.assertTrue(first.set_lviv_power_group('3.2'))
            self.assertFalse(first.set_lviv_power_group('9.2'))
            next_call=store.bind(a,'assistant-second')
            self.assertEqual(next_call.lviv_power_group(),'3.2')
            self.assertIsNone(store.bind(b,'assistant-other').lviv_power_group())
            next_call.observe_input('Тепер моя черга 4.1')
            self.assertTrue(next_call.set_lviv_power_group('4.1'))
            self.assertEqual(first.lviv_power_group(),'4.1')
            with store.connection() as db:
                self.assertEqual(db.execute('select count(*) from facts where subject=?',(a,)).fetchone()[0],1)
