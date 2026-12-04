"""Independent ESPN Summary JSON adapter, Premier League only. No website requests."""
import re
from datetime import datetime
from urllib.parse import urlencode
from espn_page import PageFormatError
BASE='https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/summary?'
def url(mid):
    if not re.fullmatch(r'\d{1,15}',str(mid)): raise PageFormatError('Invalid ESPN match ID')
    return BASE+urlencode({'event':mid})
def name(t): return t.get('displayName') or t.get('fullName') or t.get('name') or ''
def decode(d,mid):
    if not isinstance(d,dict): raise PageFormatError('Summary JSON is not an object')
    cs=d.get('header',{}).get('competitions') or []
    if len(cs)!=1 or str(cs[0].get('id'))!=str(mid): raise PageFormatError('Summary match ID mismatch')
    h=cs[0]; sides={x.get('homeAway'):x for x in h.get('competitors',[])}
    if set(sides)!= {'home','away'} or '363' not in {str(x.get('team',{}).get('id')) for x in sides.values()}: raise PageFormatError('Not a Chelsea match')
    home,away=(name(sides[k]['team']) for k in ('home','away'))
    if not home or not away: raise PageFormatError('Missing team name')
    status=h.get('status',{}).get('type',{}); state=status.get('state'); code=status.get('name','')
    if any(w in code.upper() for w in ('CANCEL','POSTPON','ABANDON','SUSPEND')): raise PageFormatError('Match postponed, cancelled or suspended')
    if state not in ('pre','in','post'): raise PageFormatError('Unknown Summary match state')
    if state=='post' and not status.get('completed'): raise PageFormatError('Post state without completed flag')
    try: kickoff=datetime.fromisoformat(h['date'].replace('Z','+00:00')); assert kickoff.tzinfo
    except (ValueError,TypeError,KeyError,AssertionError): raise PageFormatError('Missing or invalid Summary kickoff') from None
    out=[]; seen=set(); goals=[]
    def add(key,m,label,*lines):
        key='api-'+str(key)
        if key in seen: raise PageFormatError('Duplicate Summary event ID')
        seen.add(key); out.append([key,m,label,'FACTS:\n'+'\n'.join(str(x) for x in lines if x)])
    for r in d.get('rosters') or []:
        side=r.get('homeAway'); starters=[x for x in r.get('roster',[]) if x.get('starter') is True]; bench=[x for x in r.get('roster',[]) if x.get('starter') is False]
        if side not in sides or len(starters)!=11: continue
        def player(x): return ('#'+str(x['jersey'])+' ' if x.get('jersey') else '')+name(x.get('athlete',{}))
        add('lineup-'+side,'PRE','📋 STARTING LINEUP',name(sides[side]['team']), 'Formation: '+str(r.get('formation') or '—'),'\n'.join(map(player,starters)),'Substitutes: '+', '.join(map(player,bench)))
    comments=d.get('commentary') or []
    if not isinstance(comments,list): raise PageFormatError('Invalid Summary commentary array')
    if any(not isinstance(x.get('sequence'),int) for x in comments): raise PageFormatError('Missing Summary commentary sequence')
    for x in sorted(comments,key=lambda x:x['sequence']):
        raw=x.get('text') or ''; p=x.get('play') or {}; typ=p.get('type',{}).get('text',''); low=raw.lower()
        if not raw: continue
        m=re.sub(r"(\d)'\+",r'\1+',x.get('time',{}).get('displayValue') or '') or 'LIVE'
        key='comment-'+str(x['sequence']); team=name(p.get('team',{})); players=[name(q.get('athlete',{})) for q in p.get('participants',[])]; players=[q for q in players if q]
        label={'Corner Awarded':'🚩 CORNER','Foul':'⚠️ FOUL','Shot Blocked':'🛡️ BLOCKED SHOT','Shot Off Target':'🎯 SHOT OFF TARGET','Shot On Target':'🥅 SHOT ON TARGET','Offside':'🚫 OFFSIDE','Yellow Card':'🟨 YELLOW CARD','Red Card':'🟥 RED CARD','Start Delay':'⏳ PLAY DELAYED','End Delay':'▶️ PLAY RESUMES','Substitution':'🔄 SUBSTITUTION'}.get(typ,'Match update')
        lines=[]
        if typ=='Goal' or low.startswith('goal!'):
            label='⚽ GOAL'+(' — '+team if team else '')
            if players: lines.append('Scorer: '+players[0]); goals.append(f'{m} {players[0]} ({team})')
            assist=re.search(r'Assisted by ([^.]+)',raw,re.I)
            if assist: lines.append('Assist: '+assist[1])
            score=re.search(re.escape(home)+r'\s+(\d+),\s*'+re.escape(away)+r'\s+(\d+)',raw,re.I)
            if score: lines.append(f'{home} {score[1]}–{score[2]} {away}')
        elif typ=='Substitution' and len(players)>=2: lines.extend(['ON: '+players[0],'OFF: '+players[1]])
        elif 'lineups are announced' in low: label='📋 TEAM NEWS'; m='PRE'
        elif 'first half begins' in low: label='Kick-off'; m="0'"
        elif 'first half ends' in low: label='Half-time'
        elif 'second half begins' in low: label='Second half begins'; m="46'"
        elif 'match ends' in low: label='🏁 FULL-TIME'; m='FT'
        elif 'second half ends' in low: label='End of second half'
        elif 'added time' in low: label='⏱️ ADDED TIME'
        elif re.search(r'\bvar\b',low): label='📺 VAR'
        elif 'wins a free kick' in low: label='👟 FREE KICK'
        elif typ=='Shot On Target' and 'saved' in low: label='🧤 SAVE'
        if label!='Match update' and not label.startswith('⚽') and re.search(r'hits the (?:bar|post|crossbar|woodwork)',low): label='💥 WOODWORK'
        add(key,m,label,*lines,raw)
    if state=='post' and all(sides[k].get('score') is not None for k in ('home','away')):
        stats={r.get('homeAway'):{x.get('name'):x.get('displayValue') for x in r.get('statistics',[])} for r in d.get('boxscore',{}).get('teams',[])}
        lines=[]
        for k,l in [('possessionPct','Possession (%)'),('totalShots','Shots'),('shotsOnTarget','Shots on target'),('blockedShots','Blocked shots'),('wonCorners','Corners'),('offsides','Offsides'),('foulsCommitted','Fouls'),('yellowCards','Yellow cards'),('redCards','Red cards'),('saves','Saves'),('accuratePasses','Accurate passes'),('totalPasses','Passes'),('accurateCrosses','Accurate crosses'),('totalCrosses','Crosses'),('interceptions','Interceptions'),('totalTackles','Tackles'),('totalClearance','Clearances')]:
            a,b=(stats.get(s,{}).get(k) for s in ('home','away'))
            if a is not None and b is not None: lines.append(f'{l}: {a}–{b}')
        add('final','FT','📊 FINAL SCORE & STATISTICS',f"{home} {sides['home']['score']}–{sides['away']['score']} {away}", 'Scorers: '+'; '.join(goals) if goals else '', '\n'.join(lines))
    return out,state,home+' vs '+away,kickoff.timestamp()
