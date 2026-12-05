"""ESPN JSON fixture discovery. No HTML scraping, no external source."""
import re
from datetime import datetime, timezone, timedelta
from urllib.parse import urlencode
from espn_page import PageFormatError
BASE='https://site.api.espn.com/apis/site/v2/sports/soccer/'
LEAGUES={
 'eng.1':'Premier League','uefa.champions':'UEFA Champions League',
 'eng.fa':'FA Cup','eng.league_cup':'English League Cup',
 'uefa.europa':'UEFA Europa League','uefa.europa.conf':'UEFA Conference League',
 'eng.charity':'FA Community Shield','uefa.super_cup':'UEFA Super Cup',
 'fifa.cwc':'FIFA Club World Cup','fifa.intercontinental_cup':'FIFA Intercontinental Cup',
 'club.friendly':'Club Friendly',
}
ALIASES={'english premier league':'eng.1','english fa cup':'eng.fa','english carabao cup':'eng.league_cup','carabao cup':'eng.league_cup','english league cup':'eng.league_cup','english fa community shield':'eng.charity','uefa europa conference league':'uefa.europa.conf','club friendlies':'club.friendly'}
ALIASES.update({v.casefold():k for k,v in LEAGUES.items()})
def valid_league(s): return isinstance(s,str) and bool(re.fullmatch(r'[a-z0-9][a-z0-9_.-]{0,79}',s)) and s not in ('all','undefined','none')
def league_from(obj):
    if isinstance(obj,str): return obj if valid_league(obj) and '.' in obj else ALIASES.get(obj.casefold(),'')
    if not isinstance(obj,dict): return ''
    for key in ('slug','leagueSlug','leagueAbbreviation','abbreviation'):
        v=obj.get(key)
        if valid_league(v) and '.' in v: return v
    for link in obj.get('links') or []:
        if not isinstance(link,dict): continue
        m=re.search(r'https://(?:www\.)?espn\.com/soccer/[^?#]+/(?:league|name)/([a-z0-9_.-]+)(?:[/?#]|$)',str(link.get('href','')))
        if m and valid_league(m[1]): return m[1]
    for key in ('name','displayName','shortName','abbreviation','altGameNote'):
        v=re.sub(r'^\d{4}(?:[-–]\d{2,4})?\s+','',str(obj.get(key,'')).strip()).casefold()
        if v in ALIASES: return ALIASES[v]
    return ''
def schedule_url(league='all'):
    if league!='all' and not valid_league(league): raise PageFormatError('Invalid league slug')
    return BASE+league+'/teams/363/schedule?'+urlencode({'fixture':'true','limit':200})
def scoreboard_url(league,now,single_day=False):
    if not valid_league(league): raise PageFormatError('Invalid league slug')
    dt=datetime.fromtimestamp(now,timezone.utc)
    dates=dt.strftime('%Y%m%d') if single_day else (dt-timedelta(days=1)).strftime('%Y%m%d')+'-'+(dt+timedelta(days=5)).strftime('%Y%m%d')
    params={'dates':dates} if single_day else {'dates':dates,'limit':100}
    return BASE+league+'/scoreboard?'+urlencode(params)
def timestamp(v):
    try:
        d=datetime.fromisoformat(str(v).replace('Z','+00:00'))
        return d.timestamp() if d.tzinfo else None
    except (ValueError,TypeError,OverflowError): return None
def status(obj):
    t=obj.get('status') or {}; t=t.get('type') or t
    code=str(t.get('name') or '').upper(); state=t.get('state')
    for word,label in [('POSTPON','postponed'),('CANCEL','cancelled'),('ABANDON','abandoned'),('SUSPEND','suspended')]:
        if word in code: return label
    if t.get('completed') is True: return 'post'
    return state if state in ('pre','in','post') else 'unknown'
def fixture(e,league_hint='',root_league=None):
    if not isinstance(e,dict): return None
    cs=e.get('competitions') or []
    if len(cs)!=1 or not isinstance(cs[0],dict): return None
    c=cs[0]; sides={x.get('homeAway'):x.get('team') or {} for x in c.get('competitors') or [] if isinstance(x,dict)}
    if set(sides)!={'home','away'} or '363' not in {str(x.get('id')) for x in sides.values()}: return None
    mid=str(e.get('id') or c.get('id') or '')
    if not re.fullmatch(r'\d{1,15}',mid) or str(c.get('id',mid))!=mid: return None
    # Explicit event metadata outranks the request's league hint.
    candidates=[e.get('league'),c.get('league'),e.get('season'),c.get('season'),e,c,root_league]
    league=next((v for obj in candidates if (v:=league_from(obj))),league_hint)
    if not valid_league(league): league=''
    names=[sides[s].get('displayName') or sides[s].get('name') for s in ('home','away')]
    if not all(isinstance(n,str) and n for n in names): return None
    dt=timestamp(c.get('date') or e.get('date'))
    if e.get('timeValid') is False or c.get('timeValid') is False or e.get('dateValid') is False or c.get('dateValid') is False: dt=None
    st=status(c if c.get('status') else e)
    return dict(mid=mid,league=league,home=names[0],away=names[1],ts=dt,status=st,competition=LEAGUES.get(league,league or str((e.get('season') or {}).get('name','Unknown'))))
def parse(data,hint=''):
    if not isinstance(data,dict) or not isinstance(data.get('events'),list): raise PageFormatError('Calendar JSON has no events array')
    root=(data.get('leagues') or [])
    root=root[0] if len(root)==1 and isinstance(root[0],dict) else None
    # The all-competitions response may advertise a single unrelated league at root; ignore it.
    rows={}; mismatched=0
    if hint and root and league_from(root) and league_from(root)!=hint:
        raise PageFormatError('Calendar league mismatch: '+league_from(root)+' != '+hint)
    for e in data['events']:
        r=fixture(e,hint,root if hint else None)
        if r and hint and r['league']!=hint: mismatched+=1; continue
        if r: rows[r['mid']]=r
    if mismatched and not rows: raise PageFormatError('Calendar returned another competition')
    return list(rows.values())
def from_summary(data,mid,hint):
    h=data.get('header') or {}; r=fixture(h,hint,h.get('league'))
    if not r or r['mid']!=str(mid): raise PageFormatError('Summary match/team mismatch')
    return r
def msk(ts):
    if ts is None: return 'TBC'
    return datetime.fromtimestamp(ts,timezone(timedelta(hours=3))).strftime('%d.%m.%Y %H:%M MSK')
