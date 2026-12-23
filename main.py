"""BLUECORE ESPN LIVE Lab — separate Telegram bot, automatic multi-competition LIVE."""
import asyncio, hashlib, html, io, json, logging, os, re, sqlite3, time, zipfile
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.error import RetryAfter, BadRequest, NetworkError
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, filters
import espn_page as ep
import espn_api as api
import espn_calendar as cal
VERSION='1.2.7 ESPN API Auto LIVE'
ROOT=Path(__file__).resolve().parent

LONDON = ZoneInfo('Europe/London')

def uk_time(ts):
    if ts is None:
        return 'TBC'
    return datetime.fromtimestamp(ts, LONDON).strftime('%d.%m.%Y %H:%M UK')

def public_fixture_text(text):
    # Previous releases may have left time changes queued in UTC+03:00.
    def convert(m):
        dt = datetime.strptime(m[1], '%d.%m.%Y %H:%M').replace(tzinfo=timezone.utc)
        return uk_time(dt.timestamp() - 3*3600)
    return re.sub(r'(\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}) MSK\b', convert, text)

def utc(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds')
def authorized(): return os.getenv('ESPN_COMMENTARY_AUTHORIZED')=='1'
def digest(s): return hashlib.sha256(s.encode()).hexdigest()
def render(ev,match,mid,test=False,source="Summary API / Play-by-Play"):
    _,minute,label,body=ev
    body=body.removeprefix('FACTS:\n')
    return ('🧪 HISTORICAL TEST\n' if test else '')+f'{minute} — {label}\n{match}\n\n{body}\n\n📡 ESPN | {source}\n{ep.commentary_url(mid)}'
def format_html(text):
    # Strip the internal source footer only at Telegram delivery. Keep revision hashes stable.
    text = text.partition('\n\n📡 ESPN | ')[0].rstrip()
    return '\n'.join('<b>'+html.escape(line,quote=False)+'</b>' if i==0 or re.match(r'^(?:Scorer:|Assist:|🟢 ON:|🔴 OFF:|[^:]+ \d+–\d+ [^:]+$)',line) else html.escape(line,quote=False) for i,line in enumerate(text.splitlines()))
def safe_exc(e):
    if isinstance(e,httpx.HTTPStatusError): return 'HTTP '+str(e.response.status_code)
    if isinstance(e,ep.PageFormatError): return 'PageFormatError: '+str(e)
    if isinstance(e,ValueError) and str(e) in ('Empty calendar','Unknown match state','Missing match kickoff','Unexpected live match date','Invalid topic','Response too large'): return 'ValueError: '+str(e)
    return type(e).__name__

def match_clock(row):
    body=row['body']
    stamp,_,label=body.partition('\n')[0].partition(' — ')
    if row['card']=='api-final': return 60001
    if stamp=='FT': return 60000
    if 'SHOOTOUT' in label: return 50000
    if stamp=='HT': return 4599
    if 'HALF-TIME' in label: return 4598
    if 'SECOND HALF UNDERWAY' in label: return 4600
    if 'KICK-OFF' in label: return 0
    if stamp=='PRE' or row['card'].startswith('api-fixture-'): return -1
    if 'EXTRA TIME' in label:
        second='second half extra time' in body.lower()
        if 'extra time begins' in body.lower(): return 10600 if second else 9100
        return 10598 if 'first half extra time' in body.lower() else 12098
    m=re.fullmatch(r"(\d{1,3})['’]?(?:\+(\d{1,2}))?['’]?",stamp.strip())
    if m: return int(m[1])*100+1+min(96,int(m[2] or 0))
    return None

def live_action(row, frontier):
    """Only a strictly earlier match clock is late. Sequence is a tie breaker."""
    clock=match_clock(row)
    if clock is None or clock>=frontier:
        return 'send'
    return 'correct' if important_event(row) else 'merge'


def important_event(row):
    header=row['body'].splitlines()[0]
    if re.search(r'GOAL|VAR|CARD|SUBSTITUTION|PENALTY|SHOOTOUT|FULL-TIME|FINAL SCORE',header):
        return True
    if re.search(r'\b(?:penalty (?:awarded|conceded|saved|missed|won|kick)|wins a penalty|concedes a penalty|sent off|red card|yellow card|goal disallowed|goal overturned|var decision)\b',
                 row['body'].partition('\n\n')[2],re.I):
        return True
    return False


def timeline(rows):
    # ESPN sequence breaks ties. Untimed commentary follows its preceding play.
    keys={}
    previous=-1
    for r in rows:
        clock=match_clock(r)
        if clock is not None: previous=clock
        keys[r['card']]=(previous,r['seq'],0)
    by_card={r['card']:r for r in rows}
    for r in rows:
        card=r['card']
        if not card.endswith('-free-kick'): continue
        foul=card[:-10]+'-main'
        if foul in keys and keys[foul][0]==keys[card][0] and 'FOUL' in by_card[foul]['body'].splitlines()[0]:
            keys[card]=(*keys[foul][:2],1)
    ordered=sorted(rows,key=lambda r:keys[r['card']])
    for i in range(1,len(ordered)):
        a,b=ordered[i-1:i+1]
        if match_clock(a)==match_clock(b) and 'PLAY RESUMES' in a['body'].splitlines()[0] and 'PLAY DELAYED' in b['body'].splitlines()[0]:
            ordered[i-1],ordered[i]=b,a
    return ordered

class Lab:
    def __init__(self):
        self.admin=int(os.environ['ADMIN_ID']); self.group=int(os.environ['GROUP_ID']); self.protected=int(os.getenv('PROTECTED_THREAD_ID','34'))
        self.path=Path(os.getenv('DATA_DIR','espn_data')); self.path.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(self.path/'espn_lab.sqlite3'); self.db.row_factory=sqlite3.Row; self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''CREATE TABLE IF NOT EXISTS late_updates(mid TEXT,card TEXT,topic INTEGER,PRIMARY KEY(mid,card,topic));
        CREATE TABLE IF NOT EXISTS refused_edits(mid TEXT,topic INTEGER,msg_id INTEGER,PRIMARY KEY(mid,topic,msg_id));
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT);
        CREATE TABLE IF NOT EXISTS fixtures(mid TEXT PRIMARY KEY,data TEXT);
        CREATE TABLE IF NOT EXISTS matches(mid TEXT PRIMARY KEY,started TEXT,post_at REAL,closed INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS events(mid TEXT,card TEXT,topic INTEGER,body TEXT,revision TEXT,observed TEXT,state TEXT,msg_id INTEGER,sent_revision TEXT,sent_at TEXT,ord INTEGER,PRIMARY KEY(mid,card,topic));
        CREATE TABLE IF NOT EXISTS journal(id INTEGER PRIMARY KEY AUTOINCREMENT,utc TEXT,kind TEXT,mid TEXT,detail TEXT);
        CREATE TABLE IF NOT EXISTS event_identity(mid TEXT,card TEXT,signature TEXT,seq INTEGER,PRIMARY KEY(mid,card));
        CREATE TABLE IF NOT EXISTS event_alias(mid TEXT,alias TEXT,card TEXT,PRIMARY KEY(mid,alias));
        '''); self.db.commit()
        # A crash during send has unknown delivery status. Never silently resend.
        self.run("UPDATE events SET state=CASE WHEN msg_id IS NULL THEN 'uncertain' ELSE 'pending' END WHERE state='sending'")
        # A new process must never drain old live posts before the first poll.
        self.live_floor={}
        self.active_live=set()
        self.run("""UPDATE events SET state='history' WHERE state='pending'
            AND msg_id IS NULL AND card LIKE 'api-%' AND card NOT LIKE 'api-fixture-%'
""")
        # Preserve already-sent match history; don't replay on deployment.
        if self.get('stability_edition')!='1':
            self.run("UPDATE matches SET closed=1 WHERE mid IN (SELECT mid FROM events WHERE card='api-final' AND state='sent') AND post_at IS NOT NULL")
            self.set('stability_edition',1)
        if self.get('api_edition')!='1':
            self.set('enabled',0); self.set('api_edition',1)
        if self.get('auto_edition')!='1':
            # Older Manual Lab versions cached a different fixture schema. Only the
            # rebuildable calendar is migrated; match/event history remains untouched.
            for row in self.db.execute('SELECT mid,data FROM fixtures').fetchall():
                try:
                    f=json.loads(row['data'])
                    if not all(k in f for k in ('mid','league','ts','status','home','away','competition')): self.run('DELETE FROM fixtures WHERE mid=?',(row['mid'],))
                except (ValueError,TypeError): self.run('DELETE FROM fixtures WHERE mid=?',(row['mid'],))
            oldpin=self.get('pin')
            if oldpin:
                self.set('previous_pin',oldpin)
                # Preserve a still-open v1.1 match until it closes; don't pin future matches.
                if self.db.execute('SELECT 1 FROM matches WHERE mid=? AND closed=0',(oldpin,)).fetchone():
                    self.run('INSERT OR IGNORE INTO fixtures VALUES(?,?)',(oldpin,json.dumps(dict(mid=oldpin,league='eng.1',home='Chelsea',away='Opponent',ts=None,status='in',competition='Premier League'))))
                self.set('pin','')
            self.set('auto_edition',1)
        self.calendar_lock=asyncio.Lock(); self.calendar_wake=asyncio.Event(); self.next_scoreboards=0; self.due={}
        self.wake=asyncio.Event(); self.send_wake=asyncio.Event(); self.net_lock=asyncio.Lock(); self.tasks=[]; self.next_cal=0; self.last='Ожидает запуска'; self.last_send=0; self.next_poll=0
        if not self.get('topic') and os.getenv('ESPN_THREAD_ID','').isdigit():
            v=int(os.environ['ESPN_THREAD_ID']);
            if self.valid_topic(v): self.set('topic',v)
    def run(self,sql,args=()):
        cur=self.db.execute(sql,args); self.db.commit(); return cur
    def get(self,k,default=''):
        r=self.db.execute('SELECT v FROM settings WHERE k=?',(k,)).fetchone(); return r[0] if r else default
    def set(self,k,v): self.run('INSERT OR REPLACE INTO settings VALUES(?,?)',(k,str(v)))
    def log(self,kind,mid='',detail=''):
        self.run('INSERT INTO journal(utc,kind,mid,detail) VALUES(?,?,?,?)',(utc(),kind,str(mid),str(detail)[:4000])); logging.info('%s %s %s',kind,mid,str(detail)[:250])
    def valid_topic(self,v): return v>1 and v!=self.protected
    def enabled(self): return self.get('enabled')=='1' and authorized() and self.valid_topic(int(self.get('topic','0')))
    def allowed(self,u): return u.effective_user and u.effective_user.id==self.admin and u.effective_chat.type=='private'
    def status(self):
        counts=dict(self.db.execute('SELECT state,count(*) FROM events GROUP BY state').fetchall())
        mode=(self.get('pin')+' / '+self.get('pin_league','eng.1')) if self.get('pin') else 'Автоматически'
        nxt=self.next_fixture(); nextline=(nxt['home']+' vs '+nxt['away']+' | '+cal.msk(nxt['ts'])+' | '+(nxt['league'] or 'лига не определена')) if nxt else 'пока не найден'
        return f'🔴 BLUECORE {VERSION}\nИсточник: ESPN Summary API / Play-by-Play\nLIVE: {"включён" if self.enabled() else "выключен"}\nТема: {self.get("topic","не задана")} (основная тема {self.protected} защищена)\nИнтервал: {self.get("interval","30")} сек.\nМатч: {mode}\nБлижайший: {nextline}\nРазрешение: {"подтверждено" if authorized() else "не подтверждено"}\nОчередь: {counts}\nКалендарь: {self.get("calendar_status","ожидает обновления")}\n{self.last}'
    def menu(self):
        rows=[('🟢 LIVE выключить' if self.enabled() else '🔴 LIVE включить','toggle'),('📌 Тема ESPN LIVE','topic'),('⏱ Интервал','interval'),('🎯 Матч: Авто / ID + лига','pin'),('📅 Календарь матчей','fixtures'),('🔄 Обновить календарь','calendar'),('🌐 Проверить ESPN API','probe'),('🧪 Архив API TXT','test'),('🧪 Архив Manual TXT','manual_test'),('📥 Экспорт LIVE ZIP','export'),('🔄 Статус','status')]
        return InlineKeyboardMarkup([[InlineKeyboardButton(t,callback_data=k)] for t,k in rows])
    async def page(self,client,url,kind,mid=''):
        if not authorized(): raise PermissionError('Authorization not confirmed')
        if self.get('blocked')=='1': raise PermissionError('Requests stopped after denial')
        start=time.monotonic()
        try:
            async with self.net_lock:
                if self.get('blocked')=='1': raise PermissionError('Requests stopped after denial')
                client.cookies.clear()
                r=await client.get(url,follow_redirects=False)
                self.log('HTTP',mid,f'{kind} HTTP {r.status_code} {round((time.monotonic()-start)*1000)} ms; bytes={len(r.content)}; content_type={r.headers.get("Content-Type","").split(";")[0][:80]}')
                if r.status_code in (202,401,403,429) or 300<=r.status_code<400:
                    self.set('blocked',1); self.set('enabled',0)
                    retry=r.headers.get('Retry-After',''); until=time.time()+900
                    try: until=max(until,time.time()+int(retry) if retry.isdigit() else parsedate_to_datetime(retry).timestamp())
                    except (ValueError,TypeError,OverflowError): pass
                    self.set('blocked_until',until); self.last=f'ESPN HTTP {r.status_code}: остановлено. Retry-After: {r.headers.get("Retry-After", "—")}. Не повторять без проверки разрешения.'
                if r.status_code==202: raise ep.PageFormatError("HTTP 202: no usable Summary response; requests stopped")
                if r.status_code==400 and kind.startswith(('schedule','scoreboard')):
                    # Only bounded provider error fields; never store raw response or headers.
                    try:
                        err=r.json(); detail=next((str(err[k]) for k in ('message','detail','error','code') if isinstance(err.get(k),(str,int))), '') if isinstance(err,dict) else ''
                        detail=re.sub(r'https?://\S+','[url]',detail)
                        if detail: self.log('CALENDAR_HTTP400',mid,kind+' | '+ ' '.join(detail.split())[:240])
                    except ValueError: pass
                r.raise_for_status()
                if r.status_code!=200: raise ep.PageFormatError("Expected HTTP 200 from Summary API")
                if len(r.content)>8_000_000: raise ValueError('Response too large')
                try: data=r.json()
                except ValueError: raise ep.PageFormatError('Summary response is not JSON') from None
                return data
        except Exception as e:
            self.log('REQUEST_ERROR',mid,kind+' '+safe_exc(e)); raise
    def ingest(self,page,mid,expected=None,now=None):
        now=time.time() if now is None else now
        mode=self.get('key_mode_'+mid)
        if not mode:
            mode='legacy' if self.db.execute("SELECT 1 FROM events WHERE mid=? AND card LIKE 'api-comment-%' LIMIT 1",(mid,)).fetchone() else 'stable'
            self.set('key_mode_'+mid,mode)
        legacy=mode=='legacy'
        identities={}
        ev,state,match,kickoff=api.decode(page,mid,legacy_keys=legacy,identities=identities)
        row=self.db.execute('SELECT * FROM matches WHERE mid=?',(mid,)).fetchone()
        if row and row['closed']: return 0
        was_post=bool(row and row['post_at'] is not None)
        if was_post and state!='post': self.log('STALE_STATE',mid,'post -> live ignored'); return 0
        if was_post and now-row['post_at']>=1800:
            self.run('UPDATE matches SET closed=1 WHERE mid=?',(mid,)); self.log('CLOSED',mid,'30 min after first post state'); return 0
        if self.db.execute("SELECT 1 FROM events WHERE mid=? AND card NOT LIKE 'api-%'",(mid,)).fetchone():
            raise ep.PageFormatError('Existing Manual events for this match; use a separate test database/topic')
        if state=='post' and not row:
            self.run('INSERT INTO matches(mid,started,post_at,closed) VALUES(?,?,?,1)',(mid,utc(),now)); self.last='Матч завершён до запуска мониторинга; архив не публикуется'; return 0
        if state=='pre' and not -3600<=kickoff-now<=7200: self.last='Ожидает окна матча (2 часа до старта)'; return 0
        if state=='in' and abs(kickoff-now)>6*3600: raise ValueError('Unexpected live match date')
        if not row: self.run('INSERT INTO matches(mid,started) VALUES(?,?)',(mid,utc()))
        if state=='post': self.run('UPDATE matches SET post_at=COALESCE(post_at,?) WHERE mid=?',(now,mid))
        topic=int(self.get('topic','0')); new=0
        if not self.valid_topic(topic): raise ValueError('Invalid topic')
        session=(mid,topic)
        baseline=state!='pre' and session not in self.live_floor
        if state=='in': self.active_live.add(session)
        floor=self.live_floor.get(session,-2)
        boundary=-2
        # A commentary row may arrive without a play ID, then gain one or receive a corrected ID.
        # Only reconcile a unique matching signature when the earlier key is absent from this snapshot.
        aliases={r[0]:r[1] for r in self.db.execute('SELECT alias,card FROM event_alias WHERE mid=?',(mid,))}
        current={aliases.get(e[0],e[0]) for e in ev}; counts=Counter(v[0] for v in identities.values()); used=set()
        for order,event in enumerate(ev):
            rawkey=event[0]; card=aliases.get(rawkey,rawkey); ident=identities.get(rawkey)
            if not legacy and ident and not self.db.execute('SELECT 1 FROM events WHERE mid=? AND card=? AND topic=?',(mid,card,topic)).fetchone() and counts[ident[0]]==1:
                candidates=[r[0] for r in self.db.execute('SELECT card,seq FROM event_identity WHERE mid=? AND signature=? AND ABS(seq-?)<=2',(mid,*ident)) if r[0] not in current and r[0] not in used and (r[1]==ident[1] or 'fallback-' in r[0] or 'fallback-' in rawkey)]
                if len(candidates)==1:
                    card=candidates[0]; self.run('INSERT OR REPLACE INTO event_alias VALUES(?,?,?)',(mid,rawkey,card)); self.log('RECONCILED',mid,rawkey+' -> '+card)
            if card in used: continue
            used.add(card)
            text=render(event,match,mid); rev=digest(text); observed=utc()
            if len(text.encode('utf-16-le'))//2>4096:
                self.log('OVERSIZE',mid,card); continue
            old=self.db.execute('SELECT * FROM events WHERE mid=? AND card=? AND topic=?',(mid,card,topic)).fetchone()
            clock=match_clock({'body':text,'card':card})
            if clock is not None: boundary=max(boundary,clock)
            if was_post and not old and card!='api-final': continue
            if ident: self.run('INSERT OR REPLACE INTO event_identity VALUES(?,?,?,?)',(mid,card,*ident))
            if old and old['state']=='history' and state=='pre' and clock==-1:
                self.run("UPDATE events SET state='pending',observed=? WHERE mid=? AND card=? AND topic=?",(observed,mid,card,topic))
                old=self.db.execute('SELECT * FROM events WHERE mid=? AND card=? AND topic=?',(mid,card,topic)).fetchone()
            if old and old['state']=='late_skipped':
                if was_post or old['revision']==rev or not important_event({'body':text}): continue
                self.log('IMPORTANT_REVISION',mid,card)
            if old and old['state'] in ('history','expired'): continue
            if old and old['revision']==rev: continue
            if old:
                # Preserve uncertain sends for manual review; an edit uses the existing Telegram ID.
                newstate='uncertain' if old['state']=='uncertain' else 'sending' if old['state']=='sending' else 'pending'
                self.run("UPDATE events SET body=?,revision=?,observed=CASE WHEN state='pending' THEN observed ELSE ? END,state=? WHERE mid=? AND card=? AND topic=?",(text,rev,observed,newstate,mid,card,topic)); self.log('UPDATED',mid,card)
            else:
                historical=baseline or (clock is not None and clock<floor)
                if state=='post' and session in self.active_live and card=='api-final':
                    historical=False
                status='history' if historical else 'pending'
                self.run('INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)',(mid,card,topic,text,rev,observed,status,None,None,None,order))
                if not historical:
                    self.log('OBSERVED',mid,card)
                    new+=1
        if state=='pre':
            self.live_floor[session]=-2
        elif baseline:
            # A blank response during a restart is not a reliable snapshot.
            if boundary>=0:
                self.live_floor[session]=boundary
            self.log('RESTART_BASELINE',mid,f'topic={topic} events={len(ev)} clock={boundary}')
        self.last=f'{match} | {state} | API: {len(ev)} | новых: {new} | {utc()}'
        self.log('POLL',mid,f'state={state} api={len(ev)} new={new}')
        if state=='post':
            post=self.db.execute('SELECT post_at FROM matches WHERE mid=?',(mid,)).fetchone()[0]
            if now-post>=1800: self.run('UPDATE matches SET closed=1 WHERE mid=?',(mid,)); self.log('CLOSED',mid,'30 min after first post state')
        self.send_wake.set(); return new
    def fixture_rows(self):
        return [json.loads(r[0]) for r in self.db.execute('SELECT data FROM fixtures')]
    def fixture_row(self,mid):
        r=self.db.execute('SELECT data FROM fixtures WHERE mid=?',(mid,)).fetchone()
        return json.loads(r[0]) if r else None
    def save_fixture(self,r,now=None,notify=True):
        now=time.time() if now is None else now
        old=self.fixture_row(r['mid']); r=dict(r); mid=r['mid']
        if old:
            if not r['league']: r['league']=old.get('league','')
            if r['status']=='unknown': r['status']=old['status']
            # Never regress a completed match to pre/live due to stale calendar.
            if old['status']=='post' and r['status'] in ('pre','in'): return
            if old['status']=='in' and r['status']=='pre' and old['ts']==r['ts']: return
        r['updated']=now
        topic=int(self.get('topic','0'))
        changes=[]
        if old and old['status'] not in ('post','abandoned','cancelled'):
            if old['ts']!=r['ts']: changes.append('Kick-off: '+uk_time(old['ts'])+' → '+uk_time(r['ts']))
            if old['status']!=r['status'] and ({old['status'],r['status']} & {'postponed','cancelled','abandoned','suspended'}): changes.append('Status: '+old['status']+' → '+r['status'])
        # Calendar notifications and cached fixture commit together, even across a restart.
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO fixtures VALUES(?,?)',(mid,json.dumps(r,ensure_ascii=False)))
            if changes and notify and self.enabled() and self.valid_topic(topic) and (r['ts'] is None or r['ts']>=now-21600 or old['ts'] is None or old['ts']>=now-21600):
                card='api-fixture-'+str(time.time_ns()); body='📅 FIXTURE UPDATED\n'+r['home']+' vs '+r['away']+'\n'+r['competition']+'\n\n'+'\n'.join(changes)+'\n\n📡 ESPN | Calendar\n'+ep.commentary_url(mid)
                self.db.execute('INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)',(mid,card,topic,body,digest(body),utc(),'pending',None,None,None,0))
        if changes: self.log('FIXTURE_CHANGED',mid,'; '.join(changes)); self.send_wake.set()
    def next_fixture(self,now=None):
        now=time.time() if now is None else now
        rows=[r for r in self.fixture_rows() if r['status'] in ('pre','in') and r['ts'] is not None and r['ts']>=now-21600 and not self.db.execute('SELECT 1 FROM matches WHERE mid=? AND closed=1',(r['mid'],)).fetchone()]
        return min(rows,key=lambda r:r['ts'],default=None)
    def calendar_text(self):
        rows=sorted((r for r in self.fixture_rows() if r['status'] in ('pre','in','postponed','suspended') and (r['ts'] is None or r['ts']>=time.time()-21600)),key=lambda r:r['ts'] if r['ts'] is not None else float('inf'))
        return '📅 ESPN — Chelsea fixtures\n'+(self.get('calendar_status') or 'Календарь ещё не обновлялся')+'\n\n'+('\n\n'.join(f"{cal.msk(r['ts'])} | {r['status']}\n{r['home']} vs {r['away']}\n{r['competition']} | {r['league'] or 'league unknown'} | ID {r['mid']}" for r in rows[:20]) or 'Нет известных предстоящих матчей. Это не подтверждает отсутствие матчей в ESPN.')
    async def refresh_calendar(self,client,force=False):
        async with self.calendar_lock:
            now=time.time(); successes=[]; failures=[]; merged={}
            try: coverage=json.loads(self.get('calendar_coverage','{}'))
            except (ValueError,TypeError): coverage={}
            async def fetch(url,hint,kind):
                try:
                    data=await self.page(client,url,kind)
                    rows=cal.parse(data,hint)
                    for r in rows:
                        old=merged.get(r['mid'])
                        # Team schedule wins future dates; explicit live/final/suspension states override.
                        if not old or not old['league'] or r['status'] in ('in','post','postponed','cancelled','abandoned','suspended'):
                            merged[r['mid']]=r
                    successes.append(kind); self.log('CALENDAR_OK','',f'{kind}: Chelsea fixtures={len(rows)}')
                    return rows,None
                except asyncio.CancelledError: raise
                except Exception as e:
                    failures.append(kind+' '+safe_exc(e)); self.log('CALENDAR_ERROR','',failures[-1]); return None,e
            allrows,_=await fetch(cal.schedule_url(),'','schedule_all')
            # Persist the working all-team feed immediately, even if a supplemental request fails.
            for r in merged.values(): self.save_fixture(r,now)
            if force or now>=self.next_scoreboards:
                leagues=list(dict.fromkeys([*cal.LEAGUES,*(r['league'] for r in [*self.fixture_rows(),*merged.values()] if cal.valid_league(r.get('league')) and r['status'] in ('pre','in','postponed'))]))
                for league in leagues:
                    if self.get('blocked')=='1' or (not force and not self.enabled()): break
                    # The all-team schedule worked on Bothost; use the same endpoint family per league.
                    rows,err=await fetch(cal.schedule_url(league),league,'schedule '+league)
                    method='schedule'; detail=''
                    if rows is None or not rows:
                        if self.get('blocked')=='1' or (not force and not self.enabled()): break
                        await asyncio.sleep(.2)
                        # Short bounded date range instead of the rejected 16-day / limit=500 query.
                        score,score_err=await fetch(cal.scoreboard_url(league,now),league,'scoreboard '+league)
                        if isinstance(score_err,httpx.HTTPStatusError) and score_err.response.status_code==400 and self.get('blocked')!='1' and (force or self.enabled()):
                            await asyncio.sleep(.2)
                            score,score_err=await fetch(cal.scoreboard_url(league,now,True),league,'scoreboard_day '+league)
                            method='scoreboard_day'
                        else: method='scoreboard_7d'
                        if score is not None:
                            rows=score if rows is None else rows+score
                            if err is None: method='schedule+'+method
                        elif rows is not None:
                            method='schedule'; detail='scoreboard: '+safe_exc(score_err)
                        else: detail=safe_exc(score_err)
                    coverage[league]={'ok':rows is not None,'method':method,'count':len(rows) if rows is not None else 0,'checked':utc(),'detail':detail}
                    await asyncio.sleep(.2)
                self.next_scoreboards=time.time()+(900 if allrows is None or not allrows or any(not r['league'] for r in allrows) else 3600)
                self.set('calendar_coverage',json.dumps(coverage,ensure_ascii=False))
            for r in merged.values(): self.save_fixture(r,now)
            full=sum(1 for v in coverage.values() if v.get('ok') and v.get('method','').startswith('schedule'))
            limited=sum(1 for v in coverage.values() if v.get('ok') and not v.get('method','').startswith('schedule'))
            bad=[k for k,v in coverage.items() if not v.get('ok')]
            last_check=max((v.get('checked','') for v in coverage.values()),default='—')
            self.set('calendar_status',f'{utc()} | основной: {"OK" if allrows is not None else "ошибка"} | турниры: {full} календарь, {limited} ограниченный поиск, {len(bad)} ошибок, {max(0,len(cal.LEAGUES)-len(coverage))} не проверено | проверка турниров: {last_check} | запросы OK: {len(successes)}, ошибок: {len(failures)}'+(' | недоступны: '+', '.join(bad) if bad else '')+(' | '+', '.join(failures)[:200] if failures else ''))
            if successes: self.set('calendar_last_ok',utc())
            self.wake.set()
            return successes,failures
    async def calendar_loop(self):
        async with httpx.AsyncClient(timeout=20,follow_redirects=False,headers={'User-Agent':'BLUECORE-ESPN-Lab/1.2.1','Accept':'application/json'}) as client:
            while True:
                if self.enabled() and self.get('blocked')!='1' and time.time()>=self.next_cal:
                    try: await self.refresh_calendar(client)
                    except asyncio.CancelledError: raise
                    except Exception as e: self.log('CALENDAR_ERROR','',safe_exc(e))
                    r=self.next_fixture(); near=bool(r and r['ts']-time.time()<=10800)
                    self.next_cal=time.time()+(300 if near else 900)
                try: await asyncio.wait_for(self.calendar_wake.wait(),timeout=30)
                except asyncio.TimeoutError: pass
                self.calendar_wake.clear()
    def candidates(self,now):
        active=[]; rows={r['mid']:r for r in self.fixture_rows()}
        for m in self.db.execute('SELECT * FROM matches WHERE closed=0').fetchall():
            mid=m['mid']; r=rows.get(mid)
            if m['post_at'] is not None and now-m['post_at']>=1800:
                self.run('UPDATE matches SET closed=1 WHERE mid=?',(mid,)); self.log('CLOSED',mid,'30 min after final'); continue
            if r and r['status'] in ('cancelled','abandoned'):
                self.run('UPDATE matches SET closed=1 WHERE mid=?',(mid,)); continue
            if r and r['status'] in ('postponed','suspended') and (r['ts'] is None or r['ts']>now+7200 or r['ts']<now-21600): continue
            if r and r['ts'] is not None and r['ts']>now+7200: continue
            if m['post_at'] is None and r and r['ts'] is not None and r['ts']<now-21600:
                if r['ts']<now-86400 and r['status'] not in ('postponed','suspended'):
                    self.run('UPDATE matches SET closed=1 WHERE mid=?',(mid,)); self.log('STALE_CLOSED',mid,'24h since kickoff without final state')
                continue
            if r and r['league']: active.append((mid,r['league']))
        pin=self.get('pin')
        if pin:
            if self.db.execute('SELECT 1 FROM matches WHERE mid=? AND closed=1',(pin,)).fetchone():
                self.set('pin',''); self.log('AUTO_RESUME',pin,'manual match closed'); pin=''
            else:
                r=rows.get(pin)
                if not r or r['status'] not in ('cancelled','abandoned'):
                    if not r or (r['status'] not in ('postponed','suspended') and (r['ts'] is None or r['ts']<=now+7200)):
                        active.append((pin,self.get('pin_league','eng.1')))
                    return list(dict.fromkeys(active))
                self.set('pin',''); self.log('AUTO_RESUME',pin,'manual match cancelled'); pin=''
        for r in sorted(rows.values(),key=lambda x:x['ts'] or float('inf')):
            if not r['league'] or r['status'] not in ('pre','in') or r['ts'] is None or not now-21600<=r['ts']<=now+7200: continue
            if self.db.execute('SELECT 1 FROM matches WHERE mid=? AND closed=1',(r['mid'],)).fetchone(): continue
            active.append((r['mid'],r['league']))
        # One request per game, even if it appears in multiple calendar feeds.
        return list(dict(active).items())
    async def poll(self):
        async with httpx.AsyncClient(timeout=20,follow_redirects=False,headers={'User-Agent':'BLUECORE-ESPN-Lab/1.2.1','Accept':'application/json'}) as client:
            while True:
                if self.enabled() and self.get('blocked')!='1':
                    now=time.time(); candidates=self.candidates(now)
                    if not candidates:
                        r=self.next_fixture(now)
                        self.last='Ожидает следующего матча'+(f": {r['home']} vs {r['away']} | {cal.msk(r['ts'])} | {r['league']}" if r else '; календарь проверяется автоматически')
                    for mid,league in candidates:
                        if not self.enabled() or self.get('blocked')=='1': break
                        if time.time()<self.due.get(mid,0): continue
                        self.due[mid]=time.time()+int(self.get('interval','30'))
                        try:
                            data=await self.page(client,api.url(mid,league),'summary '+league,mid)
                            if not self.enabled(): break
                            r=cal.from_summary(data,mid,league)
                            self.save_fixture(r)
                            if r['status'] in ('postponed','cancelled','abandoned','suspended'):
                                self.last=f"{r['home']} vs {r['away']} | {r['status']}"; self.due[mid]=time.time()+300; continue
                            if r['status']=='pre' and r['ts'] is None:
                                self.due[mid]=time.time()+900; continue
                            self.ingest(data,mid)
                            if r['status']=='pre' and (r['ts'] is None or r['ts']-time.time()>7200): self.due[mid]=time.time()+900
                        except asyncio.CancelledError: raise
                        except Exception as e:
                            if self.get('blocked')!='1':
                                self.last='Ошибка '+mid+': '+safe_exc(e)+'; автоматический повтор'
                                self.log('POLL_ERROR',mid,self.last); self.due[mid]=time.time()+max(60,int(self.get('interval','30')))
                                if isinstance(e,(ValueError,KeyError,TypeError,AttributeError)): self.due[mid]=time.time()+300
                try: await asyncio.wait_for(self.wake.wait(),timeout=int(self.get('interval','30')))
                except asyncio.TimeoutError: pass
                self.wake.clear()
    def compose(self, members):
        blocks=[]
        for part in sorted(members,key=lambda r:(match_clock(r) is None,match_clock(r),r['ord'])):
            text=part['body'].partition('\n\n📡 ESPN | ')[0].rstrip()
            if part['card'].startswith('api-fixture-'):
                text=public_fixture_text(text)
            key=(part['mid'],part['card'],part['topic'])
            if self.db.execute('SELECT 1 FROM late_updates WHERE mid=? AND card=? AND topic=?',key).fetchone():
                marked=text.replace('\n',' — ↩️ Late correction\n',1)
                if len(marked.encode('utf-16-le'))<=8192: text=marked
            lines=text.splitlines()
            if blocks and len(lines)>2 and lines[1]==match_name:
                del lines[1]
            elif not blocks:
                match_name=lines[1] if len(lines)>1 else ''
            blocks.append('\n'.join(lines))
        if len('\n\n'.join(blocks).encode('utf-16-le'))>8192: return None
        return '\n\n'.join(map(format_html,blocks))

    def merge_target(self,event,rows):
        game,topic=event['mid'],event['topic']
        blocked={r[0] for r in self.db.execute('SELECT msg_id FROM refused_edits WHERE mid=? AND topic=?',(game,topic))}
        corrections={r[0] for r in self.db.execute('SELECT card FROM late_updates WHERE mid=? AND topic=?',(game,topic))}
        groups={}
        for r in rows:
            if r['msg_id'] and r['card'] not in corrections and match_clock(r) is not None:
                groups.setdefault(r['msg_id'],[]).append(r)
        clock=match_clock(event)
        if clock<=0 or clock>=50000: return None
        # A block may grow only within the gap between its neighbours.
        ids=sorted(groups)
        options=[]
        for i,msg in enumerate(ids):
            parts=groups[msg]
            if msg in blocked or any(r['state'] not in ('sent','pending') for r in parts): continue
            if i and max(map(match_clock,groups[ids[i-1]]))>clock: continue
            if i+1<len(ids) and min(map(match_clock,groups[ids[i+1]]))<clock: continue
            times=list(map(match_clock,parts))
            if min(times)<=0 or max(times)>=50000 or any(t in (4598,4599,4600,9100,10598,10600,12098) for t in times): continue
            if self.compose(parts+[event]) is None: continue
            rank=0 if clock in times else 1 if max(times)<clock else 2
            options.append((rank,-msg,msg))
        return min(options)[2] if options else None

    async def deliver_one(self,bot):
        if not self.enabled(): return False
        # Do not replay old unsent match history after a prolonged outage.
        cutoff=datetime.fromtimestamp(time.time()-7200,timezone.utc).isoformat(timespec='milliseconds')
        self.run("UPDATE events SET state='expired' WHERE state='pending' AND observed<? AND (card LIKE 'api-fixture-%' OR mid IN (SELECT mid FROM matches WHERE closed=1))",(cutoff,))
        await asyncio.sleep(max(0,3.5-(time.monotonic()-self.last_send)))
        if not self.enabled(): return False
        topic=int(self.get('topic'))
        pending=self.db.execute("""SELECT * FROM events WHERE state='pending' AND topic=?
            AND card LIKE 'api-%' ORDER BY msg_id IS NOT NULL,rowid""",(topic,)).fetchall()
        row=None
        checked=set()
        for item in pending:
            game=item['mid']
            if item['msg_id'] or item['card'].startswith('api-fixture-'):
                row=item
                break
            if game in checked: continue
            checked.add(game)
            rows=self.db.execute("""SELECT e.*,coalesce(i.seq,e.ord) AS seq FROM events e
                LEFT JOIN event_identity i USING(mid,card) WHERE e.mid=? AND e.topic=?
                AND e.card LIKE 'api-%' AND e.card NOT LIKE 'api-fixture-%'
                ORDER BY seq,e.rowid""",(game,topic)).fetchall()
            ordered=timeline(rows)
            clocks=[match_clock(r) for r in rows if r['msg_id']]
            frontier=max((t for t in clocks if t is not None),default=-2)
            candidate=None
            for event in ordered:
                if event['state']!='pending' or event['msg_id']: continue
                action=live_action(event,frontier)
                if action=='merge':
                    target=self.merge_target(event,rows)
                    if target is not None:
                        # Keep a durable edit target even if the request times out.
                        self.run("UPDATE events SET msg_id=? WHERE mid=? AND card=? AND topic=?",(target,game,event['card'],topic))
                        candidate=dict(event,msg_id=target)
                        break
                    self.run("UPDATE events SET state='late_skipped' WHERE mid=? AND card=? AND topic=?",(game,event['card'],topic))
                    self.log('NO_EDIT_TARGET',game,event['card'])
                    continue
                candidate=event
                break
            if candidate is None: continue
            header=candidate['body'].splitlines()[0]
            wait=any(t in header for t in ('HALF-TIME','FULL-TIME','PLAY RESUMES'))
            if 'FREE KICK' in header and candidate['card'].endswith('-free-kick'):
                wait=not any(r['card']==candidate['card'][:-10]+'-main' for r in rows)
            if action in ('correct','merge') or any(r['state']=='pending' and not r['msg_id'] and
                    re.search(r'GOAL|RED CARD|VAR|PENALTY|FINAL SCORE',r['body'].splitlines()[0]) for r in rows):
                wait=False
            if wait and time.time()-datetime.fromisoformat(candidate['observed']).timestamp()<min(32,int(self.get('interval','30'))+2):
                continue
            row=candidate
            if action=='correct':
                self.run('INSERT OR IGNORE INTO late_updates VALUES(?,?,?)',(game,row['card'],topic))
            break
        if row is None: return False
        key=(row['mid'],row['card'],topic)
        members=[row]
        if row['msg_id']:
            members=self.db.execute("SELECT * FROM events WHERE mid=? AND topic=? AND msg_id=? ORDER BY ord,rowid",(row['mid'],topic,row['msg_id'])).fetchall()
        formatted=self.compose(members)
        if formatted is None:
            self.run("UPDATE events SET state='edit_oversize' WHERE mid=? AND card=? AND topic=?",key)
            self.log('EDIT_OVERSIZE',row['mid'],row['card'])
            return True
        self.run("UPDATE events SET state='sending' WHERE mid=? AND card=? AND topic=?",key)
        try:
            if row['msg_id']:
                try: await bot.edit_message_text(chat_id=self.group,message_id=row['msg_id'],text=formatted,parse_mode='HTML',disable_web_page_preview=True)
                except BadRequest as e:
                    if 'message is not modified' not in str(e).lower():
                        with self.db:
                            self.db.execute("INSERT OR IGNORE INTO refused_edits VALUES(?,?,?)",(row['mid'],topic,row['msg_id']))
                            self.db.execute("""UPDATE events SET state=CASE WHEN sent_revision IS NULL THEN 'pending' ELSE 'edit_failed' END,
                                msg_id=CASE WHEN sent_revision IS NULL THEN NULL ELSE msg_id END
                                WHERE mid=? AND topic=? AND msg_id=? AND state IN ('sending','pending')""",(row['mid'],topic,row['msg_id']))
                        self.log('EDIT_REFUSED',row['mid'],row['card'])
                        return True
                mid=row['msg_id']
            else:
                msg=await bot.send_message(chat_id=self.group,message_thread_id=row['topic'],text=formatted,parse_mode='HTML',disable_web_page_preview=True); mid=msg.message_id
            with self.db:
                for part in members:
                    self.db.execute("UPDATE events SET msg_id=?,sent_revision=?,sent_at=?,state=CASE WHEN revision=? THEN 'sent' ELSE 'pending' END WHERE mid=? AND card=? AND topic=?",(mid,part['revision'],utc(),part['revision'],part['mid'],part['card'],topic))
            kind='LATE_MERGED' if row['msg_id'] and not row['sent_revision'] else 'EDITED' if row['msg_id'] else 'SENT'
            self.log(kind,row['mid'],f"{row['card']} telegram={mid}")
        except RetryAfter as e:
            self.run("UPDATE events SET state='pending' WHERE mid=? AND card=? AND topic=?",key); self.log('FLOOD_WAIT',row['mid'],str(e.retry_after)); await asyncio.sleep(e.retry_after.total_seconds()+1 if hasattr(e.retry_after,'total_seconds') else float(e.retry_after)+1)
        except asyncio.CancelledError: raise
        except Exception as e:
            self.run("UPDATE events SET state=? WHERE mid=? AND card=? AND topic=?",('pending' if row['msg_id'] and isinstance(e,NetworkError) else 'uncertain',*key)); self.log('SEND_ERROR',row['mid'],row['card']+' '+type(e).__name__); await asyncio.sleep(10)
        finally: self.last_send=time.monotonic()
        return True
    async def sender(self,bot):
        while True:
            if not await self.deliver_one(bot):
                try: await asyncio.wait_for(self.send_wake.wait(),timeout=3)
                except asyncio.TimeoutError: pass
                self.send_wake.clear()
    async def start(self,app): self.tasks=[asyncio.create_task(self.poll()),asyncio.create_task(self.calendar_loop()),asyncio.create_task(self.sender(app.bot))]; self.log('START','',VERSION)
    async def stop(self,app):
        for t in self.tasks: t.cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True); self.db.close()
    async def show(self,u,c):
        if self.allowed(u): await u.message.reply_text(self.status(),reply_markup=self.menu())
    def export(self):
        data=io.BytesIO()
        with zipfile.ZipFile(data,'w',zipfile.ZIP_DEFLATED) as z:
            for table in ('journal','events','matches','fixtures','event_identity','event_alias','late_updates','refused_edits'):
                rows=[dict(r) for r in self.db.execute('SELECT * FROM '+table)]
                z.writestr(table+'.jsonl','\n'.join(json.dumps(r,ensure_ascii=False) for r in rows))
            z.writestr('calendar_coverage.json',self.get('calendar_coverage','{}'))
            z.writestr('report.txt',self.status()+'\nUTC: '+utc()+'\nObserved timestamps are not provider publication timestamps. Uncertain = delivery not confirmed.\n')
            z.writestr('LIVE.txt','\n\n'+'\n\n'.join(f"{r['observed']} | {r['sent_at']} | {r['state']}\n{r['body']}" for r in self.db.execute('SELECT * FROM events ORDER BY rowid')))
        data.seek(0); return data
    async def callback(self,u,c):
        q=u.callback_query
        if not self.allowed(u): await q.answer('Нет доступа'); return
        await q.answer(); a=q.data; reply=q.message.reply_text
        if a=='toggle':
            if self.get('enabled')=='1': self.set('enabled',0)
            elif not authorized(): await reply('Для LIVE требуется разрешение на автоматизированное получение и публикацию ESPN.'); return
            elif self.get('blocked')=='1': await reply('Запросы остановлены после отказа API. Проверьте разрешение и Retry-After. Команда /unblock только после устранения причины.'); return
            elif not self.valid_topic(int(self.get('topic','0'))): await reply('Укажите отдельную тему ESPN.'); return
            else: self.set('enabled',1); self.next_cal=0; self.due.clear()
            self.wake.set(); self.calendar_wake.set(); self.send_wake.set()
        elif a in ('topic','interval','pin'):
            if self.enabled() and a!='interval': await reply('Сначала выключите LIVE.'); return
            c.user_data['action']=a; await reply({'topic':'Введите ID отдельной темы ESPN (не основная тема).','interval':'Введите 30–300 секунд.','pin':'Введите auto для автоматического режима или gameId и код турнира через пробел (например 401879213 eng.1). Один ID — АПЛ, либо лига из календаря.'}[a]); return
        elif a=='fixtures': await reply(self.calendar_text()[:3900]); return
        elif a=='calendar':
            if not authorized(): await reply('Требуется разрешение на использование ESPN API.'); return
            if self.enabled():
                self.next_cal=0; self.next_scoreboards=0; self.calendar_wake.set(); await reply('Обновление запрошено. Смотрите календарь и статус.'); return
            async with httpx.AsyncClient(timeout=20,follow_redirects=False,headers={'User-Agent':'BLUECORE-ESPN-Lab/1.2.1','Accept':'application/json'}) as client:
                await self.refresh_calendar(client,force=True)
            await reply(self.calendar_text()[:3900]); return
        elif a=='probe':
            if not authorized(): await reply('Проверка API требует подтверждённого разрешения на использование данных ESPN.'); return
            if self.enabled(): await reply('LIVE уже идёт; смотрите статус и отчёт.'); return
            try:
                async with httpx.AsyncClient(timeout=20,follow_redirects=False,headers={'User-Agent':'BLUECORE-ESPN-Lab/1.2.1','Accept':'application/json'}) as client:
                    mid=self.get('pin'); league=self.get('pin_league','eng.1')
                    if not mid:
                        await self.refresh_calendar(client,force=True)
                        r=min((x for x in self.fixture_rows() if x['league'] and x['status'] in ('pre','in') and x['ts'] is not None and x['ts']>=time.time()-21600 and not self.db.execute('SELECT 1 FROM matches WHERE mid=? AND closed=1',(x['mid'],)).fetchone()),key=lambda x:x['ts'],default=None)
                        if not r: await reply(self.calendar_text()[:3900]); return
                        mid,league=r['mid'],r['league']
                    data=await self.page(client,api.url(mid,league),'summary_probe',mid)
                    r=cal.from_summary(data,mid,league); self.save_fixture(r,notify=False)
                    ev,state,match,kickoff=api.decode(data,mid)
                    line=f'{match} | {league} | ID {mid} | HTTP 200 | API events {len(ev)} | state={state} | kickoff {cal.msk(kickoff)}'
                    self.last=line; self.log('PROBE_OK',mid,line)
                    await reply(line+'\nБез публикации в группу. HTTP 200 не гарантирует LIVE.'); return
            except Exception as e:
                self.last='Ошибка диагностики: '+safe_exc(e); self.log('PROBE_ERROR',self.get('pin'),self.last)
                await reply(self.last+'\nЭкспорт LIVE ZIP содержит журнал HTTP.'); return
        elif a in ('test','manual_test'):
            manual=a=='manual_test'; archive=json.loads((ROOT/('archive.json' if manual else 'api_archive.json')).read_text(encoding='utf-8'))
            source='Manual Commentary' if manual else 'Summary API / Play-by-Play'
            text=f'ARCHIVE — ESPN {source} | {len(archive)} saved events\n\n'+'\n\n'.join(render(e,'Chelsea vs Crystal Palace',ep.HISTORY,True,source) for e in archive)
            await q.message.reply_document(InputFile(io.BytesIO(text.encode()),filename='ESPN_'+('manual' if manual else 'api')+'_archive_test.txt')); return
        elif a=='export': await q.message.reply_document(InputFile(self.export(),filename='ESPN_LIVE_report.zip')); return
        await reply(self.status(),reply_markup=self.menu())
    async def input(self,u,c):
        if not self.allowed(u): return
        a=c.user_data.pop('action',None); v=u.message.text.strip()
        if a not in ('topic','interval','pin'): return
        if self.enabled() and a!='interval': await u.message.reply_text('Сначала выключите LIVE.'); return
        if a=='pin':
            if v.casefold() in ('auto','авто'):
                self.set('pin',''); self.next_cal=0; self.due.clear(); self.calendar_wake.set(); self.wake.set(); await u.message.reply_text(self.status(),reply_markup=self.menu()); return
            parts=v.lower().split()
            if len(parts) not in (1,2) or not re.fullmatch(r'\d{1,15}',parts[0]): await u.message.reply_text('Некорректный ID. Формат: gameId league или auto'); return
            v=parts[0]; cached=self.fixture_row(v); league=parts[1] if len(parts)==2 else (cached or {}).get('league') or 'eng.1'
            if not cal.valid_league(league): await u.message.reply_text('Некорректный код турнира'); return
        elif not v.isdigit() or (a=='topic' and not self.valid_topic(int(v))) or (a=='interval' and not 30<=int(v)<=300): await u.message.reply_text('Некорректное значение. Основная тема защищена.'); return
        # Do not silently move a partially sent match to a different topic.
        if a=='topic' and self.db.execute('SELECT 1 FROM matches WHERE closed=0').fetchone() and self.get('topic') and v!=self.get('topic'): await u.message.reply_text('Нельзя менять тему во время незакрытого матча.'); return
        if a=='pin' and any(mid!=v for mid,_ in self.candidates(time.time()) if self.db.execute('SELECT 1 FROM matches WHERE mid=? AND closed=0',(mid,)).fetchone()): await u.message.reply_text('Предыдущий матч ещё не закрыт.'); return
        if a=='pin': self.set('pin_league',league)
        self.set(a,v); self.due.clear(); self.wake.set(); await u.message.reply_text(self.status(),reply_markup=self.menu())
    async def unblock(self,u,c):
        if not self.allowed(u): return
        if c.args!=['confirm'] or not authorized(): await u.message.reply_text('После устранения причины отказа и окончания Retry-After: /unblock confirm. LIVE останется выключенным.'); return
        if time.time()<float(self.get('blocked_until','0')): await u.message.reply_text('Период ожидания ещё не закончился.'); return
        self.set('blocked',0); self.set('enabled',0); await u.message.reply_text('Снята локальная остановка. Проверьте доступ к API.')

def main():
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s'); logging.getLogger('httpx').setLevel(logging.WARNING); logging.getLogger('httpcore').setLevel(logging.WARNING)
    for k in ('BOT_TOKEN','GROUP_ID','ADMIN_ID'):
        if not os.getenv(k): raise RuntimeError('Missing '+k)
    e=Lab(); app=Application.builder().token(os.environ['BOT_TOKEN']).post_init(e.start).post_shutdown(e.stop).build()
    app.add_handler(CommandHandler(['start','status','help'],e.show)); app.add_handler(CommandHandler('unblock',e.unblock)); app.add_handler(CallbackQueryHandler(e.callback)); app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,e.input))
    async def err(u,c): logging.error('Telegram handler: %s',type(c.error).__name__)
    app.add_error_handler(err); print('BLUECORE '+VERSION+' starting',flush=True); app.run_polling(bootstrap_retries=3)
if __name__=='__main__': main()
