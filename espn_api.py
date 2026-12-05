"""Independent ESPN Summary JSON adapter, Multi-competition. No website requests."""
import re, hashlib, unicodedata
from datetime import datetime
from urllib.parse import urlencode
from espn_page import PageFormatError
from espn_calendar import BASE, valid_league
def url(mid,league='eng.1'):
    if not re.fullmatch(r'\d{1,15}',str(mid)): raise PageFormatError('Invalid ESPN match ID')
    if not valid_league(league): raise PageFormatError('Invalid league slug')
    return BASE+league+'/summary?'+urlencode({'event':mid})
def name(t): return t.get('displayName') or t.get('fullName') or t.get('name') or ''
def signature(minute,raw):
    text=' '.join(''.join(c for c in unicodedata.normalize('NFKD',raw) if not unicodedata.combining(c)).casefold().split())
    # Ignore mutable shot result/assist, but retain actor and event role.
    m=re.match(r'attempt (?:missed|saved|blocked)\. (.+?\([^()]+\))',text)
    if m: text='shot '+m[1]
    elif text.startswith('goal!'):
        m=re.search(r'\. (.+?\([^()]+\))',text)
        if m: text='goal '+m[1]
    return minute+'|'+text

def decode(d,mid,legacy_keys=False,identities=None):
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
    out=[]; seen=set(); goals=[]; numbers={}
    def add(key,m,label,*lines):
        key='api-'+str(key)
        if key in seen: return  # Same stable event in one response; no duplicate publication.
        seen.add(key); out.append([key,m,label,'FACTS:\n'+'\n'.join(str(x) for x in lines if x)])
    for r in d.get('rosters') or []:
        for entry in r.get('roster',[]):
            n=name(entry.get('athlete',{})); jersey=entry.get('jersey')
            if n and jersey: numbers[n]=str(jersey)
        side=r.get('homeAway'); starters=[x for x in r.get('roster',[]) if x.get('starter') is True]; bench=[x for x in r.get('roster',[]) if x.get('starter') is False]
        if side not in sides or len(starters)!=11: continue
        def player(x): return ('#'+str(x['jersey'])+' ' if x.get('jersey') else '')+name(x.get('athlete',{}))
        add('lineup-'+side,'PRE','📋 STARTING LINEUP',name(sides[side]['team']), 'Formation: '+str(r.get('formation') or '—'),'\n'.join(map(player,starters)),'Substitutes: '+', '.join(map(player,bench)))
    def numbered(n): return ('#'+numbers[n]+' ' if n in numbers else '')+n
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
        period=p.get('period') or {}; shootout=period.get('number')==5 or 'shootout' in str(period.get('displayValue','')).lower() or 'shoot-out' in str(period.get('displayValue','')).lower()
        if shootout and (typ.startswith('Goal') or low.startswith('goal!') or 'penalty' in low): label='🥅 SHOOTOUT — PENALTY'
        elif ('penalty shootout' in low or 'penalty shoot-out' in low) and ('begins' in low or 'ends' in low): label='🥅 PENALTY SHOOTOUT'
        elif re.search(r'^(?:first|second) half extra time (?:begins|ends)|^extra time (?:begins|ends)',low): label='⏱️ EXTRA TIME'
        elif re.search(r'goal\s+(?:ruled out|disallowed|overturned|cancelled|canceled)|var decision:\s*no goal',low): label='📺 VAR — GOAL DISALLOWED'
        elif re.search(r'\bsecond yellow(?: card)?\b|\bsecond bookable offence\b',low): label='🟥 RED CARD — SECOND YELLOW'
        elif typ=='Goal' or low.startswith('goal!'):
            label='⚽ GOAL'+(' — '+team if team else '')
            if players: lines.append('Scorer: '+numbered(players[0])); goals.append(f'{m} {players[0]} ({team})')
            assist=re.search(r'Assisted by ([^.]+)',raw,re.I)
            if assist: lines.append('Assist: '+numbered(re.split(r' with | following | from ',assist[1],maxsplit=1)[0]))
            score=re.search(re.escape(home)+r'\s+(\d+),\s*'+re.escape(away)+r'\s+(\d+)',raw,re.I)
            if score: lines.append(f'{home} {score[1]}–{score[2]} {away}')
        elif typ=='Substitution' and len(players)>=2:
            label='🔄 SUBSTITUTION'+(' — '+team if team else '')
            lines.extend(['🟢 ON: '+numbered(players[0]),'🔴 OFF: '+numbered(players[1])])
        elif 'lineups are announced' in low: label='📋 TEAM NEWS'; m='PRE'
        elif 'first half begins' in low: label='▶️ KICK-OFF'; m="0'"
        elif 'first half ends' in low: label='⏸ HALF-TIME'
        elif 'second half begins' in low: label='▶️ SECOND HALF UNDERWAY'; m="46'"
        elif 'match ends' in low: label='🏁 FULL-TIME'; m='FT'
        elif low.startswith('second half ends'): continue  # FULL-TIME follows, avoid a redundant end message.
        elif 'added time' in low: label='⏱️ ADDED TIME'
        elif re.search(r'\bvar\b',low): label='📺 VAR'
        elif 'wins a free kick' in low: label='👟 FREE KICK'
        elif typ=='Shot On Target' and 'saved' in low: label='🧤 SAVE'
        if label!='Match update' and not label.startswith('⚽') and re.search(r'hits the (?:bar|post|crossbar|woodwork)',low): label='💥 WOODWORK'
        sig=signature(m,raw)
        if not legacy_keys:
            pid=p.get('id')
            if 'first half ends' in low: key='phase-halftime'
            elif pid: key='play-'+str(pid)+('-free-kick' if 'wins a free kick' in low else '-main')
            elif 'lineups are announced' in low: key='phase-team-news'
            elif 'first half begins' in low: key='phase-kickoff'
            elif 'second half begins' in low: key='phase-second-half'
            elif 'match ends' in low: key='phase-fulltime'
            elif 'added time' in low: key='phase-added-'+('first' if m.startswith('45') else 'second' if m.startswith('90') else 'extra-first' if m.startswith('105') else 'extra-second' if m.startswith('120') else m)
            else: key='fallback-'+str(x['sequence'])+'-'+hashlib.sha256(sig.encode()).hexdigest()[:12]
        if identities is not None: identities['api-'+key]=(sig,x['sequence'])
        add(key,m,label,*lines,raw)
    if (state=='post' or code=='STATUS_HALFTIME') and all(sides[k].get('score') is not None for k in ('home','away')):
        stats={r.get('homeAway'):{x.get('name'):x.get('displayValue') for x in r.get('statistics',[])} for r in d.get('boxscore',{}).get('teams',[])}
        lines=[]
        for k,l in [('possessionPct','Possession (%)'),('totalShots','Shots'),('shotsOnTarget','Shots on target'),('blockedShots','Blocked shots'),('wonCorners','Corners'),('offsides','Offsides'),('foulsCommitted','Fouls'),('yellowCards','Yellow cards'),('redCards','Red cards'),('saves','Saves'),('accuratePasses','Accurate passes'),('totalPasses','Passes'),('accurateCrosses','Accurate crosses'),('totalCrosses','Crosses'),('interceptions','Interceptions'),('totalTackles','Tackles'),('totalClearance','Clearances')]:
            a,b=(stats.get(s,{}).get(k) for s in ('home','away'))
            if a is not None and b is not None: lines.append(f'{l}: {a}–{b}')
        scoreline=f"{home} {sides['home']['score']}–{sides['away']['score']} {away}"
        shoot=[sides[k].get('shootoutScore') for k in ('home','away')]
        if all(x is not None for x in shoot): scoreline+=f'\nPenalties: {shoot[0]}–{shoot[1]}'
        if state=='post': add('final','FT','📊 FINAL SCORE & STATISTICS',scoreline, 'Scorers: '+'; '.join(dict.fromkeys(goals)) if len(set(goals))==int(sides['home']['score'])+int(sides['away']['score']) and goals else '', '\n'.join(lines))
        elif lines: add('ht-stats','HT','📊 HALF-TIME STATISTICS',scoreline,'\n'.join(lines))
    return out,state,home+' vs '+away,kickoff.timestamp()
