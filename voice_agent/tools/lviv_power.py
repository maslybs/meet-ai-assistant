"""Official Lvivoblenergo planned outage schedule, no credentials required."""
import asyncio
from datetime import datetime, timedelta
from html.parser import HTMLParser
import json
import re
from urllib.error import URLError
from zoneinfo import ZoneInfo

from .http import fetch_bytes

SOURCE = 'https://poweron.loe.lviv.ua/'
API = 'https://api.loe.lviv.ua/api/menu_items/'
MENU_API = 'https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic'
KYIV = ZoneInfo('Europe/Kyiv')
GROUP = re.compile(r'[1-6]\.[12]\Z')
HEADERS = {'Accept':'application/json','User-Agent':'MeetAssistant/1.0'}
DATE = r'\d{2}\.\d{2}\.\d{4}'
CLOCK = r'(?:[01]\d|2[0-4]):[0-5]\d'

class Paragraphs(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.parts = None
    def handle_starttag(self, tag, attrs):
        if tag == 'p':
            self.parts = []
    def handle_data(self, data):
        if self.parts is not None:
            self.parts.append(data)
    def handle_endtag(self, tag):
        if tag == 'p' and self.parts is not None:
            self.rows.append(' '.join(''.join(self.parts).split()))
            self.parts = None

def minutes(s):
    h,m=map(int,s.split(':'))
    if h==24 and m!=0:
        raise ValueError('Invalid 24h time')
    return h*60+m

def clock(n):
    return f'{n//60:02d}:{n%60:02d}'

def parse_schedule(item, day, now):
    if not isinstance(item,dict):
        raise ValueError('Unknown source format')
    html=item.get('rawHtml') or item.get('rawMobileHtml')
    if not html:
        return None
    if not isinstance(html,str) or len(html)>100000:
        raise ValueError('Unknown schedule format')
    p=Paragraphs(); p.feed(html)
    dates=[m.group(1) for row in p.rows if (m:=re.fullmatch(r'Графік погодинних відключень на ('+DATE+r')',row,re.I))]
    updates=[m.groups() for row in p.rows if (m:=re.fullmatch(r'Інформація станом на ('+CLOCK+r') ('+DATE+r')',row,re.I))]
    if dates != [day.strftime('%d.%m.%Y')] or len(updates)!=1:
        raise ValueError('Date or update not verified')
    updated=datetime.strptime(' '.join(updates[0]),'%H:%M %d.%m.%Y').replace(tzinfo=KYIV)
    if updated>now+timedelta(minutes=5) or updated.date()<day-timedelta(days=1):
        raise ValueError('Invalid update timestamp')
    groups={}
    for row in p.rows:
        match=re.fullmatch(r'Група ([1-6]\.[12])\.\s*(.*)',row,re.I)
        if not match:
            continue
        g,body=match.groups()
        if g in groups:
            raise ValueError('Duplicate group')
        if re.fullmatch(r'Електроенергія є\.?',body,re.I):
            groups[g]=[]
            continue
        m=re.fullmatch(r'Електроенергії немає\s+(.+?)\.?',body,re.I)
        if not m:
            raise ValueError('Unknown group status')
        chunks=re.split(r'\s*,\s*',m[1])
        intervals=[]
        for chunk in chunks:
            slot=re.fullmatch(r'з\s+('+CLOCK+r')\s+до\s+('+CLOCK+r')',chunk,re.I)
            if not slot:
                raise ValueError('Unknown outage interval')
            start,end=map(minutes,slot.groups())
            if not 0<=start<end<=1440 or intervals and start<intervals[-1][1]:
                raise ValueError('Invalid outage interval')
            if intervals and start==intervals[-1][1]:
                intervals[-1]=(intervals[-1][0],end)
            else:
                intervals.append((start,end))
        groups[g]=intervals
    if set(groups)!={f'{i}.{j}' for i in range(1,7) for j in (1,2)}:
        raise ValueError('Incomplete schedule')
    return updated,groups

async def get_schedule(group, day='today', *, now=None):
    if not GROUP.fullmatch(group):
        raise ValueError('Invalid subgroup')
    if day not in ('today','tomorrow'):
        raise ValueError('Invalid day')
    now=now or datetime.now(KYIV)
    requested=now.date()+timedelta(days=day=='tomorrow')
    result={'group':group,'date':requested.isoformat(),'source':SOURCE,
            'checked_at':now.isoformat(),'notice':'Плановий графік, не фактичний стан мережі; аварійні відключення та зміни можливі.'}
    expected='Today' if day=='today' else 'Tomorrow'
    errors=(URLError,OSError,ValueError,TypeError,asyncio.TimeoutError)
    try:
        item=json.loads(await fetch_bytes(API+('238' if day=='today' else '256'),headers=HEADERS,timeout=8))
        if not isinstance(item,dict) or item.get('name')!=expected:
            raise ValueError('Wrong schedule item')
        parsed=parse_schedule(item,requested,now)
        result['source_route']='direct_item'
        if parsed is None and day=='today':
            raise ValueError('Missing current schedule')
    except errors:
        # Same official data used by the website, only as fallback. Never use archive.
        try:
            menus=json.loads(await fetch_bytes(MENU_API,headers=HEADERS,timeout=8))
            if not isinstance(menus,list):
                raise ValueError('Invalid official menu')
            items=[i for m in menus if isinstance(m,dict) and m.get('type')=='photo-grafic' for i in (m.get('menuItems') or []) if isinstance(i,dict) and i.get('name')==expected]
            if len(items)!=1:
                raise ValueError('Missing or ambiguous schedule item')
            parsed=parse_schedule(items[0],requested,now)
            result['source_route']='website_menu_fallback'
        except errors:
            return dict(result,status='unavailable',message='Не вдалося підтвердити актуальний офіційний графік. Не вгадуй час.')
    if parsed is None:
        return dict(result,status='not_published',message='Графік на цю дату ще не опубліковано або джерело не повернуло його.')
    updated,groups=parsed
    intervals=groups[group]
    available=[]; last=0
    for start,end in intervals:
        if last<start: available.append((last,start))
        last=end
    if last<1440: available.append((last,1440))
    fmt=lambda slots:[{'from':clock(a),'to':clock(b)} for a,b in slots]
    result.update(status='ok',updated_at=updated.isoformat(),outages=fmt(intervals),planned_power=fmt(available))
    if day=='today':
        minute=now.hour*60+now.minute
        current=next(((a,b) for a,b in intervals if a<=minute<b),None)
        future=next(((a,b) for a,b in intervals if a>minute),None)
        result['planned_now']='off' if current else 'on'
        result['next_planned_off']=clock(future[0]) if future else None
        result['current_outage_ends']=clock(current[1]) if current else None
        result['next_planned_on']=clock(current[1]) if current else None
        if current and current[1]==1440:
            result['next_planned_on']=None
            result['notice']+=' Відключення до 24:00 не гарантує увімкнення опівночі; перевір графік на завтра.'
    return result
