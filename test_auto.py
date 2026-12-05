"""Offline regression tests. No network or real Telegram messages."""
import asyncio, copy, json, os, sys, tempfile, time, types, unittest, zipfile
from datetime import datetime, timezone
# For local environments without python-telegram-bot, mock imports only.
try: import telegram
except ImportError:
    for mod in ('telegram','telegram.error','telegram.ext'): sys.modules[mod]=types.ModuleType(mod)
    for name in ('InlineKeyboardButton','InlineKeyboardMarkup','InputFile'): setattr(sys.modules['telegram'],name,type(name,(),{}))
    for name in ('RetryAfter','BadRequest','NetworkError'): setattr(sys.modules['telegram.error'],name,type(name,(Exception,),{}))
    for name in ('Application','CommandHandler','CallbackQueryHandler','MessageHandler','filters'): setattr(sys.modules['telegram.ext'],name,type(name,(),{}))
import httpx
import espn_calendar as cal
import espn_api as api
from main import Lab, utc

def sample(mid,league,ts,state='pre',code=None,opponent='Opponent'):
    date=datetime.fromtimestamp(ts,timezone.utc).isoformat(); status={'type':{'state':state,'name':code or ('STATUS_FINAL' if state=='post' else 'STATUS_SCHEDULED' if state=='pre' else 'STATUS_FIRST_HALF'),'completed':state=='post'}}
    return {'id':str(mid),'date':date,'season':{'name':'2026-27 '+cal.LEAGUES.get(league,league)},'league':{'slug':league},'competitions':[{'id':str(mid),'date':date,'status':status,'competitors':[{'homeAway':'home','team':{'id':'363','displayName':'Chelsea'},'score':'1' if state=='post' else '0'},{'homeAway':'away','team':{'id':'364','displayName':opponent},'score':'0'}]}]}

def summary(e): return {'header':e,'commentary':[]}
class FakeBot:
    def __init__(self): self.sent=[]; self.edited=[]
    async def send_message(self,**kw): self.sent.append(kw); return types.SimpleNamespace(message_id=len(self.sent))
    async def edit_message_text(self,**kw): self.edited.append(kw)
class AutoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); os.environ.update(ADMIN_ID='1',GROUP_ID='-1001',DATA_DIR=self.tmp.name,ESPN_THREAD_ID='1787',ESPN_COMMENTARY_AUTHORIZED='1'); self.lab=Lab(); self.lab.set('enabled',1); self.now=time.time()
    def tearDown(self): self.lab.db.close(); self.tmp.cleanup()
    def test_calendar_all_competitions(self):
        rows=cal.parse({'events':[sample(i+100,k,self.now+3600+i) for i,k in enumerate(cal.LEAGUES)] + [sample(999,'custom.cup',self.now+4000)]})
        self.assertEqual(len(rows),len(cal.LEAGUES)+1)
        for r in rows: self.lab.save_fixture(r)
        self.assertEqual(len(self.lab.candidates(self.now)),len(rows)); self.assertIn(('999','custom.cup'),self.lab.candidates(self.now))
        self.assertIn('/eng.fa/summary?event=123',api.url('123','eng.fa'))
    def test_team_filter_and_tbc(self):
        e=sample(1,'eng.1',self.now); e['competitions'][0]['competitors'][0]['team']['id']='99'
        self.assertEqual(cal.parse({'events':[e]}),[])
        e=sample(2,'eng.1',self.now); e['timeValid']=False; self.lab.save_fixture(cal.fixture(e)); self.assertEqual(self.lab.candidates(self.now),[])
    def test_reschedule_and_restart(self):
        e=sample(1,'eng.fa',self.now+3600); self.lab.save_fixture(cal.fixture(e)); self.assertEqual(self.lab.candidates(self.now),[('1','eng.fa')]);
        p=sample(1,'eng.fa',self.now+3600,code='STATUS_POSTPONED'); self.lab.save_fixture(cal.fixture(p)); self.lab.save_fixture(cal.fixture(p)); self.assertEqual(self.lab.candidates(self.now),[])
        r=sample(1,'eng.fa',self.now+86400); self.lab.save_fixture(cal.fixture(r)); self.lab.save_fixture(cal.fixture(r)); self.assertEqual(self.lab.db.execute("SELECT count(*) FROM events WHERE card LIKE 'api-fixture-%'").fetchone()[0],2)
        self.lab.db.close(); self.lab=Lab(); self.assertTrue(self.lab.enabled()); self.assertEqual(self.lab.fixture_row('1')['ts'],cal.fixture(r)['ts']); self.lab.save_fixture(cal.fixture(r)); self.assertEqual(self.lab.db.execute('SELECT count(*) FROM events').fetchone()[0],2)
    async def test_auto_transition_and_delivery(self):
        a=sample(1,'eng.1',self.now-3600,'in'); b=sample(2,'uefa.champions',self.now+86400)
        for e in (a,b): self.lab.save_fixture(cal.fixture(e))
        self.assertEqual(self.lab.candidates(self.now),[('1','eng.1')]); self.lab.ingest(summary(a),'1',now=self.now)
        final=sample(1,'eng.1',self.now-3600,'post'); self.lab.save_fixture(cal.fixture(final)); self.lab.ingest(summary(final),'1',now=self.now)
        bot=FakeBot(); self.assertTrue(await self.lab.deliver_one(bot)); self.assertEqual(bot.sent[0]['message_thread_id'],1787)
        self.lab.ingest(summary(final),'1',now=self.now+1801); self.assertTrue(self.lab.enabled()); self.assertEqual(self.lab.candidates(self.now+1801),[])
        self.assertEqual(self.lab.candidates(self.now+86400-3600),[('2','uefa.champions')]); self.assertTrue(self.lab.enabled())
    def test_manual_one_shot(self):
        self.lab.set('pin','1'); self.lab.set('pin_league','eng.fa'); self.assertEqual(self.lab.candidates(self.now),[('1','eng.fa')]); self.lab.run('INSERT INTO matches VALUES(?,?,?,1)',('1',utc(),self.now)); self.assertEqual(self.lab.candidates(self.now),[]); self.assertEqual(self.lab.get('pin'),''); self.assertTrue(self.lab.enabled())
    def test_migration(self):
        self.lab.set('auto_edition',0); self.lab.set('pin','401879213'); self.lab.run('INSERT INTO matches VALUES(?,?,?,1)',('401879213',utc(),self.now)); self.lab.db.close(); self.lab=Lab(); self.assertEqual(self.lab.get('pin'),''); self.assertEqual(self.lab.get('previous_pin'),'401879213'); self.assertTrue(self.lab.enabled()); self.assertEqual(self.lab.candidates(self.now),[])
    async def test_calendar_fallback(self):
        def handler(req):
            if '/all/' in req.url.path: return httpx.Response(404)
            if '/eng.fa/' in req.url.path: return httpx.Response(200,json={'events':[sample(3,'eng.fa',self.now+3600)]})
            return httpx.Response(200,json={'events':[]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client: ok,errors=await self.lab.refresh_calendar(client,force=True)
        self.assertTrue(ok); self.assertTrue(errors); self.assertEqual(self.lab.candidates(self.now),[('3','eng.fa')]); self.assertTrue(self.lab.enabled())
    async def test_http400_calendar_recovery(self):
        calls=[]
        def handler(req):
            calls.append(str(req.url)); path=req.url.path
            if '/all/' in path: return httpx.Response(200,json={'events':[sample(1,'eng.1',self.now+86400)]})
            if '/uefa.champions/' in path and '/schedule' in path: return httpx.Response(200,json={'events':[sample(2,'uefa.champions',self.now+3600)]})
            if '/eng.fa/' in path and '/schedule' in path: return httpx.Response(400,json={'message':'invalid query'})
            if '/eng.fa/' in path and '/scoreboard' in path:
                if '-' in req.url.params.get('dates',''): return httpx.Response(400,json={'message':'invalid range'})
                return httpx.Response(200,json={'events':[sample(3,'eng.fa',self.now+7200)]})
            return httpx.Response(200,json={'events':[]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            ok,errors=await self.lab.refresh_calendar(client,force=True)
            self.assertTrue(self.lab.enabled()); self.assertEqual(self.lab.next_fixture()['mid'],'2')
            self.assertEqual(self.lab.fixture_row('3')['league'],'eng.fa'); self.assertEqual(self.lab.fixture_row('1')['league'],'eng.1')
            cov=json.loads(self.lab.get('calendar_coverage')); self.assertEqual(cov['eng.fa']['method'],'scoreboard_day'); self.assertTrue(cov['eng.fa']['ok'])
            self.assertTrue(any('HTTP 400' in e for e in errors)); self.assertFalse(any('limit=500' in u for u in calls))
            before=len(calls); await self.lab.refresh_calendar(client); self.assertEqual(len(calls),before+1)
            self.assertEqual(json.loads(self.lab.get('calendar_coverage')),cov)
    def test_calendar_reject_wrong_league(self):
        with self.assertRaises(cal.PageFormatError): cal.parse({'events':[sample(1,'eng.1',self.now)]},'uefa.champions')
        with self.assertRaises(cal.PageFormatError): cal.parse({'events':[],'leagues':[{'slug':'eng.1'}]},'eng.fa')
    async def test_all_400_keeps_cached_fixtures(self):
        self.lab.save_fixture(cal.fixture(sample(1,'eng.1',self.now+86400)))
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(400))) as client:
            ok,errors=await self.lab.refresh_calendar(client,force=True)
        self.assertFalse(ok); self.assertTrue(errors); self.assertTrue(self.lab.enabled()); self.assertEqual(self.lab.next_fixture()['mid'],'1')
        self.assertEqual(sum(not v['ok'] for v in json.loads(self.lab.get('calendar_coverage')).values()),len(cal.LEAGUES))
    async def test_denial_stops_all(self):
        calls=[]
        def handler(req): calls.append(req); return httpx.Response(429,headers={'Retry-After':'1200'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client: await self.lab.refresh_calendar(client,force=True)
        self.assertEqual(len(calls),1); self.assertFalse(self.lab.enabled()); self.assertEqual(self.lab.get('blocked'),'1'); self.assertGreater(float(self.lab.get('blocked_until')),self.now+1100)
    def test_old_post_not_replayed(self):
        e=sample(1,'eng.1',self.now-3600,'post'); self.lab.ingest(summary(e),'1',now=self.now); self.assertEqual(self.lab.db.execute('SELECT count(*) FROM events').fetchone()[0],0); self.assertTrue(self.lab.enabled())
    def test_no_post_regression(self):
        e=sample(1,'eng.1',self.now-3600,'post'); self.lab.save_fixture(cal.fixture(e)); self.lab.save_fixture(cal.fixture(sample(1,'eng.1',self.now-3600,'in'))); self.assertEqual(self.lab.fixture_row('1')['status'],'post')
if __name__=='__main__': unittest.main()
