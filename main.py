"""BLUECORE ESPN LIVE Lab — separate Telegram bot, manual commentary only."""
import asyncio, hashlib, io, json, logging, os, re, sqlite3, time, zipfile
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.error import RetryAfter, BadRequest, NetworkError
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, filters
import espn_page as ep
VERSION='1.0.1 ESPN LIVE Lab Diagnostic Fix'
ROOT=Path(__file__).resolve().parent

def utc(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds')
def authorized(): return os.getenv('ESPN_COMMENTARY_AUTHORIZED')=='1'
def digest(s): return hashlib.sha256(s.encode()).hexdigest()
def render(ev,match,mid,test=False):
    _,minute,label,body=ev
    body=body.removeprefix('FACTS:\n')
    return ('🧪 HISTORICAL TEST\n' if test else '')+f'{minute} — {label}\n{match}\n\n{body}\n\n📡 ESPN | Manual Commentary\n{ep.commentary_url(mid)}'
def safe_exc(e):
    if isinstance(e,httpx.HTTPStatusError): return 'HTTP '+str(e.response.status_code)
    if isinstance(e,ep.PageFormatError): return 'PageFormatError: '+str(e)
    if isinstance(e,ValueError) and str(e) in ('Empty calendar','Unknown match state','Missing match kickoff','Unexpected live match date','Invalid topic','Response too large'): return 'ValueError: '+str(e)
    return type(e).__name__

class Lab:
    def __init__(self):
        self.admin=int(os.environ['ADMIN_ID']); self.group=int(os.environ['GROUP_ID']); self.protected=int(os.getenv('PROTECTED_THREAD_ID','34'))
        self.path=Path(os.getenv('DATA_DIR','espn_data')); self.path.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(self.path/'espn_lab.sqlite3'); self.db.row_factory=sqlite3.Row; self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT);
        CREATE TABLE IF NOT EXISTS fixtures(mid TEXT PRIMARY KEY,data TEXT);
        CREATE TABLE IF NOT EXISTS matches(mid TEXT PRIMARY KEY,started TEXT,post_at REAL,closed INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS events(mid TEXT,card TEXT,topic INTEGER,body TEXT,revision TEXT,observed TEXT,state TEXT,msg_id INTEGER,sent_revision TEXT,sent_at TEXT,ord INTEGER,PRIMARY KEY(mid,card,topic));
        CREATE TABLE IF NOT EXISTS journal(id INTEGER PRIMARY KEY AUTOINCREMENT,utc TEXT,kind TEXT,mid TEXT,detail TEXT);
        '''); self.db.commit()
        # A crash during send has unknown delivery status. Never silently resend.
        self.run("UPDATE events SET state='uncertain' WHERE state='sending'")
        self.wake=asyncio.Event(); self.send_wake=asyncio.Event(); self.net_lock=asyncio.Lock(); self.tasks=[]; self.next_cal=0; self.last='Ожидает запуска'; self.last_send=0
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
        return f'🔴 BLUECORE {VERSION}\nИсточник: ESPN Manual Commentary\nLIVE: {"включён" if self.enabled() else "выключен"}\nТема: {self.get("topic","не задана")} (основная тема {self.protected} защищена)\nИнтервал: {self.get("interval","30")} сек.\nМатч: {self.get("pin") or "Автоматически"}\nРазрешение: {"подтверждено" if authorized() else "не подтверждено"}\nОчередь: {counts}\n{self.last}'
    def menu(self):
        rows=[('🟢 LIVE выключить' if self.enabled() else '🔴 LIVE включить','toggle'),('📌 Тема ESPN LIVE','topic'),('⏱ Интервал','interval'),('🎯 ID матча / Авто','pin'),('📅 Обновить календарь','calendar'),('📋 Ближайшие матчи','fixtures'),('🌐 Проверить сайт ESPN','probe'),('🧪 Архивный тест TXT','test'),('📥 Экспорт LIVE ZIP','export'),('🔄 Статус','status')]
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
                if r.status_code in (401,403,429) or 300<=r.status_code<400:
                    self.set('blocked',1); self.set('enabled',0)
                    retry=r.headers.get('Retry-After',''); until=time.time()+900
                    try: until=max(until,time.time()+int(retry) if retry.isdigit() else parsedate_to_datetime(retry).timestamp())
                    except (ValueError,TypeError,OverflowError): pass
                    self.set('blocked_until',until); self.last=f'ESPN HTTP {r.status_code}: остановлено. Retry-After: {r.headers.get("Retry-After", "—")}. Не повторять без проверки разрешения.'
                r.raise_for_status()
                if len(r.content)>8_000_000: raise ValueError('Response too large')
                self.log('PAGE_SHAPE',mid,kind+' '+ep.page_shape(r.text))
                return r.text
        except Exception as e:
            self.log('REQUEST_ERROR',mid,kind+' '+safe_exc(e)); raise
    async def sync(self,client):
        rows=ep.fixtures(await self.page(client,ep.FIXTURES,'calendar'))
        if not rows: raise ep.PageFormatError('ESPN calendar has no recognized Chelsea fixtures')
        # Only current calendar rows are candidates; retain previously observed match in matches table.
        self.db.execute('DELETE FROM fixtures')
        self.db.executemany('INSERT INTO fixtures VALUES(?,?)',[(x['espn_id'],json.dumps(x,ensure_ascii=False)) for x in rows]); self.db.commit()
        self.next_cal=time.time()+300; self.last=f'Календарь: {len(rows)} матчей; {utc()}'; return rows
    def fixtures(self): return [json.loads(r[0]) for r in self.db.execute('SELECT data FROM fixtures')]
    def candidates(self,now):
        pin=self.get('pin'); rows=self.fixtures(); active={r[0] for r in self.db.execute('SELECT mid FROM matches WHERE closed=0')}
        if pin: return [(pin,next((x for x in rows if x['espn_id']==pin),None))] if not self.db.execute('SELECT 1 FROM matches WHERE mid=? AND closed=1',(pin,)).fetchone() else []
        chosen={x['espn_id']:x for x in rows if x.get('ts') and -4*3600<=x['ts']-now<=7200 and x['status'] not in ('PostMatch','Postponed','Cancelled','Canceled','Abandoned')}
        for mid in active: chosen.setdefault(mid,next((x for x in rows if x['espn_id']==mid),None))
        return [(mid,x) for mid,x in chosen.items() if not self.db.execute('SELECT 1 FROM matches WHERE mid=? AND closed=1',(mid,)).fetchone()]
    def ingest(self,page,mid,expected=None,now=None):
        now=time.time() if now is None else now
        ev,state=ep.events(page,mid,'manual',expected); g=ep.content(page)['gamepackage']; teams=g['prsdTms']; match=teams['home']['displayName']+' vs '+teams['away']['displayName']; gm=g.get('gmInfo',{})
        if state not in ('pre','in','post'): raise ep.PageFormatError('Unknown or missing ESPN match state')
        row=self.db.execute('SELECT * FROM matches WHERE mid=?',(mid,)).fetchone()
        if row and row['closed']: return 0
        # Never publish a completed historical match on first encounter.
        if state=='post' and not row:
            self.run('INSERT INTO matches(mid,started,post_at,closed) VALUES(?,?,?,1)',(mid,utc(),now)); self.last='Матч завершён до запуска мониторинга; архив не публикуется'; return 0
        try: kickoff=datetime.fromisoformat(gm['dtTm'].replace('Z','+00:00')).timestamp()
        except (ValueError,KeyError,TypeError): raise ep.PageFormatError('Missing or invalid ESPN match kickoff') from None
        if state=='pre' and not -3600<=kickoff-now<=7200: self.last='Ожидает окна матча (2 часа до старта)'; return 0
        if state=='in' and abs(kickoff-now)>6*3600: raise ValueError('Unexpected live match date')
        if not row: self.run('INSERT INTO matches(mid,started) VALUES(?,?)',(mid,utc()))
        if state=='post': self.run('UPDATE matches SET post_at=COALESCE(post_at,?) WHERE mid=?',(now,mid))
        topic=int(self.get('topic','0')); new=0
        if not self.valid_topic(topic): raise ValueError('Invalid topic')
        for order,event in enumerate(ev):
            card=event[0]; text=render(event,match,mid); rev=digest(text); observed=utc()
            if len(text.encode('utf-16-le'))//2>4096:
                self.log('OVERSIZE',mid,card); continue
            old=self.db.execute('SELECT * FROM events WHERE mid=? AND card=? AND topic=?',(mid,card,topic)).fetchone()
            if old and old['revision']==rev: continue
            if old:
                # Preserve uncertain sends for manual review; an edit uses the existing Telegram ID.
                newstate='uncertain' if old['state']=='uncertain' else 'sending' if old['state']=='sending' else 'pending'
                self.run('UPDATE events SET body=?,revision=?,observed=?,state=? WHERE mid=? AND card=? AND topic=?',(text,rev,observed,newstate,mid,card,topic)); self.log('UPDATED',mid,card)
            else:
                self.run('INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)',(mid,card,topic,text,rev,observed,'pending',None,None,None,order)); self.log('OBSERVED',mid,card); new+=1
        self.last=f'{match} | {state} | Manual: {len(ev)} | новых: {new} | {utc()}'
        self.log('POLL',mid,f'state={state} manual={len(ev)} new={new}')
        if state=='post':
            post=self.db.execute('SELECT post_at FROM matches WHERE mid=?',(mid,)).fetchone()[0]
            if now-post>=600: self.run('UPDATE matches SET closed=1 WHERE mid=?',(mid,)); self.log('CLOSED',mid,'10 min after first post state')
        self.send_wake.set(); return new
    async def poll(self):
        async with httpx.AsyncClient(timeout=20,follow_redirects=False,headers={'User-Agent':'BLUECORE-ESPN-Lab/1.0.1','Accept':'text/html'}) as client:
            while True:
                if self.enabled() and self.get('blocked')!='1':
                    try:
                        if time.time()>=self.next_cal and not self.get('pin'):
                            try: await self.sync(client)
                            except Exception as e:
                                self.next_cal=time.time()+300; self.log('CALENDAR_ERROR','',safe_exc(e))
                                if self.get('blocked')=='1': raise
                                self.last='Календарь: '+safe_exc(e)+'; продолжаем известные матчи'
                                if isinstance(e,ep.PageFormatError) and (not self.fixtures() or 'challenge page' in str(e)): raise
                        for mid,x in self.candidates(time.time()):
                            if not self.enabled(): break
                            page=await self.page(client,ep.commentary_url(mid),'manual',mid)
                            if self.enabled(): self.ingest(page,mid,x)
                    except asyncio.CancelledError: raise
                    except Exception as e:
                        if self.get('blocked')!='1':
                            self.last='Ошибка: '+safe_exc(e)
                            if isinstance(e,(ValueError,KeyError,TypeError,AttributeError)):
                                self.set('enabled',0)
                                self.last+='; LIVE остановлен до проверки формата страницы'
                            self.log('POLL_ERROR',self.get('pin'),self.last)
                try: await asyncio.wait_for(self.wake.wait(),timeout=int(self.get('interval','30')))
                except asyncio.TimeoutError: pass
                self.wake.clear()
    async def deliver_one(self,bot):
        if not self.enabled(): return False
        row=self.db.execute("SELECT * FROM events WHERE state='pending' AND topic=? ORDER BY rowid LIMIT 1",(int(self.get('topic')),)).fetchone()
        if not row: return False
        key=(row['mid'],row['card'],row['topic']); delay=max(0,3.5-(time.monotonic()-self.last_send)); await asyncio.sleep(delay)
        if not self.enabled() or int(self.get('topic'))!=row['topic']: return False
        self.run("UPDATE events SET state='sending' WHERE mid=? AND card=? AND topic=?",key)
        try:
            if row['msg_id']:
                try: await bot.edit_message_text(chat_id=self.group,message_id=row['msg_id'],text=row['body'],disable_web_page_preview=True)
                except BadRequest as e:
                    if 'message is not modified' not in str(e).lower(): raise
                mid=row['msg_id']
            else:
                msg=await bot.send_message(chat_id=self.group,message_thread_id=row['topic'],text=row['body'],disable_web_page_preview=True); mid=msg.message_id
            self.run("UPDATE events SET msg_id=?,sent_revision=?,sent_at=?,state=CASE WHEN revision=? THEN 'sent' ELSE 'pending' END WHERE mid=? AND card=? AND topic=?",(mid,row['revision'],utc(),row['revision'],*key)); self.log('EDITED' if row['msg_id'] else 'SENT',row['mid'],f"{row['card']} telegram={mid}")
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
    async def start(self,app): self.tasks=[asyncio.create_task(self.poll()),asyncio.create_task(self.sender(app.bot))]; self.log('START','',VERSION)
    async def stop(self,app):
        for t in self.tasks: t.cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True); self.db.close()
    async def show(self,u,c):
        if self.allowed(u): await u.message.reply_text(self.status(),reply_markup=self.menu())
    def export(self):
        data=io.BytesIO()
        with zipfile.ZipFile(data,'w',zipfile.ZIP_DEFLATED) as z:
            for table in ('journal','events','matches','fixtures'):
                rows=[dict(r) for r in self.db.execute('SELECT * FROM '+table)]
                z.writestr(table+'.jsonl','\n'.join(json.dumps(r,ensure_ascii=False) for r in rows))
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
            elif self.get('blocked')=='1': await reply('Запросы остановлены после отказа сайта. Проверьте разрешение и Retry-After. Команда /unblock только после устранения причины.'); return
            elif not self.valid_topic(int(self.get('topic','0'))): await reply('Укажите отдельную тему ESPN.'); return
            else: self.set('enabled',1); self.next_cal=0
            self.wake.set(); self.send_wake.set()
        elif a in ('topic','interval','pin'):
            if self.enabled() and a!='interval': await reply('Сначала выключите LIVE.'); return
            c.user_data['action']=a; await reply({'topic':'Введите ID отдельной темы ESPN (не основная тема).','interval':'Введите 30–300 секунд.','pin':'Введите ESPN gameId или auto.'}[a]); return
        elif a in ('calendar','probe'):
            if not authorized(): await reply('Проверка сайта требует подтверждённого разрешения (ESPN_COMMENTARY_AUTHORIZED=1).'); return
            if self.enabled(): await reply('LIVE уже идёт; смотрите статус и отчёт, чтобы не создавать лишние запросы.'); return
            try:
                async with httpx.AsyncClient(timeout=20,follow_redirects=False,headers={'User-Agent':'BLUECORE-ESPN-Lab/1.0.1'}) as client:
                    if a=='calendar':
                        rows=await self.sync(client)
                        await reply(f'Календарь HTTP 200: {len(rows)} матчей'); return
                    pin=self.get('pin')
                    if pin:
                        # A pinned-match diagnostic is independent of the calendar and does not enqueue messages.
                        p=await self.page(client,ep.commentary_url(pin),'pinned_probe',pin)
                        m,state=ep.events(p,pin,'manual'); b,_=ep.events(p,pin,'plays')
                        g=ep.content(p)['gamepackage']; teams=g['prsdTms']; gm=g.get('gmInfo') or {}
                        if state not in ('pre','in','post'): raise ep.PageFormatError('Unknown or missing ESPN match state')
                        try: kickoff=datetime.fromisoformat(gm['dtTm'].replace('Z','+00:00'))
                        except (ValueError,KeyError,TypeError): raise ep.PageFormatError('Missing or invalid ESPN match kickoff') from None
                        line=f"{teams['home']['displayName']} vs {teams['away']['displayName']} | ID {pin} | HTTP 200 | Manual {len(m)} | Play-by-Play {len(b)} | state={state} | kickoff {kickoff.isoformat()}"
                        self.last=line; self.log('PROBE_OK',pin,line)
                        await reply(line+'\nБез публикации в группу. HTTP 200 не гарантирует LIVE.'); return
                    rows=await self.sync(client)
                    p=await self.page(client,ep.commentary_url(ep.HISTORY),'historical',ep.HISTORY); m,state=ep.events(p,ep.HISTORY,'manual'); b,_=ep.events(p,ep.HISTORY,'plays')
                    lines=[f'Календарь HTTP 200: {len(rows)} матчей',f'Архив HTTP 200: Manual {len(m)}, Play-by-Play {len(b)}, state={state}']
                    nexts=sorted((x for x in rows if x.get('ts') and x['ts']>time.time()),key=lambda x:x['ts'])
                    if nexts:
                        x=nexts[0]; p=await self.page(client,x['url'],'upcoming',x['espn_id']); ev,state=ep.events(p,x['espn_id'],'manual',x); lines.append(f"{x['home']} vs {x['away']} | ID {x['espn_id']} | HTTP 200 | Manual {len(ev)} | {state}")
                    await reply('\n'.join(lines)+'\nHTTP 200 не гарантирует LIVE.'); return
            except Exception as e:
                self.last='Ошибка диагностики: '+safe_exc(e); self.log('PROBE_ERROR',self.get('pin'),self.last)
                await reply(self.last+'\nЭкспорт LIVE ZIP содержит HTTP и PAGE_SHAPE.'); return
        elif a=='fixtures':
            rows=sorted((x for x in self.fixtures() if x.get('ts') and x['ts']>time.time()-7200),key=lambda x:x['ts']); await reply(('\n'.join(f"{x['date']} {x['clock']} UTC | {x['home']} – {x['away']} | {x['espn_id']}" for x in rows) or 'Календарь пуст. Обновите.')[:3900]); return
        elif a=='test':
            archive=json.loads((ROOT/'archive.json').read_text(encoding='utf-8')); text='ARCHIVE — ESPN Manual | 69 saved events\n\n'+'\n\n'+'\n\n'.join(render(e,'Chelsea vs Crystal Palace',ep.HISTORY,True) for e in archive); await q.message.reply_document(InputFile(io.BytesIO(text.encode()),filename='ESPN_archive_test.txt')); return
        elif a=='export': await q.message.reply_document(InputFile(self.export(),filename='ESPN_LIVE_report.zip')); return
        await reply(self.status(),reply_markup=self.menu())
    async def input(self,u,c):
        if not self.allowed(u): return
        a=c.user_data.pop('action',None); v=u.message.text.strip()
        if a not in ('topic','interval','pin'): return
        if self.enabled() and a!='interval': await u.message.reply_text('Сначала выключите LIVE.'); return
        if a=='pin':
            if v.lower()=='auto': v=''
            elif not re.fullmatch(r'\d{1,15}',v): await u.message.reply_text('Некорректный ID'); return
        elif not v.isdigit() or (a=='topic' and not self.valid_topic(int(v))) or (a=='interval' and not 30<=int(v)<=300): await u.message.reply_text('Некорректное значение. Основная тема защищена.'); return
        # Do not silently move a partially sent match to a different topic.
        if a=='topic' and self.db.execute('SELECT 1 FROM matches WHERE closed=0').fetchone() and self.get('topic') and v!=self.get('topic'): await u.message.reply_text('Нельзя менять тему во время незакрытого матча.'); return
        if a=='pin' and v and self.db.execute('SELECT 1 FROM matches WHERE closed=0 AND mid<>?',(v,)).fetchone(): await u.message.reply_text('Предыдущий матч ещё не закрыт.'); return
        self.set(a,v); self.wake.set(); await u.message.reply_text(self.status(),reply_markup=self.menu())
    async def unblock(self,u,c):
        if not self.allowed(u): return
        if c.args!=['confirm'] or not authorized(): await u.message.reply_text('После устранения причины отказа и окончания Retry-After: /unblock confirm. LIVE останется выключенным.'); return
        if time.time()<float(self.get('blocked_until','0')): await u.message.reply_text('Период ожидания ещё не закончился.'); return
        self.set('blocked',0); self.set('enabled',0); await u.message.reply_text('Снята локальная остановка. Проверьте сайт вручную.')

def main():
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s'); logging.getLogger('httpx').setLevel(logging.WARNING); logging.getLogger('httpcore').setLevel(logging.WARNING)
    for k in ('BOT_TOKEN','GROUP_ID','ADMIN_ID'):
        if not os.getenv(k): raise RuntimeError('Missing '+k)
    e=Lab(); app=Application.builder().token(os.environ['BOT_TOKEN']).post_init(e.start).post_shutdown(e.stop).build()
    app.add_handler(CommandHandler(['start','status','help'],e.show)); app.add_handler(CommandHandler('unblock',e.unblock)); app.add_handler(CallbackQueryHandler(e.callback)); app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,e.input))
    async def err(u,c): logging.error('Telegram handler: %s',type(c.error).__name__)
    app.add_error_handler(err); print('BLUECORE '+VERSION+' starting',flush=True); app.run_polling(bootstrap_retries=3)
if __name__=='__main__': main()
