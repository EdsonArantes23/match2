"""ESPN website data adapter. Only use network access/republication when authorized."""
import json, re, html
from datetime import datetime
from datetime import timezone
from urllib.parse import urlsplit

FIXTURES='https://www.espn.com/soccer/team/fixtures/_/id/363/eng.chelsea'
HISTORY='401879222'

def commentary_url(mid):
    if not re.fullmatch(r'\d+',str(mid)): raise ValueError('Invalid ESPN match ID')
    return 'https://www.espn.com/soccer/commentary/_/gameId/'+str(mid)

class PageFormatError(ValueError):
    """Fixed, non-sensitive diagnostic message for an unexpected page."""

MARKER = re.compile(r"""(?:window\s*\[\s*['"]__espnfitt__['"]\s*\]|window\s*\.\s*__espnfitt__)\s*=\s*""")

def page_shape(page):
    return 'espnfitt_assignment='+str(bool(MARKER.search(page)))+'; espnfitt_token='+str('__espnfitt__' in page)

def content(page):
    m=MARKER.search(page)
    if not m:
        low=page[:200000].lower()
        if any(x in low for x in ('access denied','verify you are human','captcha','request blocked','just a moment...')):
            raise PageFormatError('Page appears to be an access/challenge page; no ESPN data')
        raise PageFormatError('ESPN embedded data assignment not found in HTML')
    try:
        obj=json.JSONDecoder().raw_decode(page[m.end():].lstrip())[0]
    except json.JSONDecodeError as e:
        raise PageFormatError('ESPN embedded JSON invalid at position '+str(e.pos)) from None
    if not isinstance(obj,dict) or not isinstance(obj.get('page'),dict) or not isinstance(obj['page'].get('content'),dict):
        raise PageFormatError('ESPN JSON has no page.content object')
    return obj['page']['content']

def fixtures(page):
    f=content(page).get('fixtures')
    if not isinstance(f,dict): raise PageFormatError('ESPN page.content.fixtures missing')
    if not isinstance(f.get('team'),dict) or str(f['team'].get('id'))!='363': raise PageFormatError('Wrong or missing ESPN calendar team ID')
    if not isinstance(f.get('events'),list): raise PageFormatError('ESPN calendar events array missing')
    rows={}
    for x in f['events']:
        teams=x.get('competitors') or x.get('teams') or []
        if len(teams)!=2 or not any(str(t.get('id'))=='363' for t in teams): continue
        h=next((t for t in teams if t.get('isHome') is True),None); a=next((t for t in teams if t.get('isHome') is False),None)
        if not h or not a: continue
        mid=str(x['id']); url=commentary_url(mid); dt=None
        if not x.get('tbd'):
            try: dt=datetime.fromisoformat(x['date'].replace('Z','+00:00')).astimezone(timezone.utc)
            except (ValueError,KeyError): pass
        st=x.get('status') or {}; detail=str(st.get('detail','')); state=str(st.get('state',''))
        status=next((s for s in ('Postponed','Cancelled','Canceled','Abandoned') if s.lower() in detail.lower()),'PostMatch' if x.get('completed') or state=='post' else 'Live' if state=='in' else 'PreMatch')
        rows[mid]=dict(id='espn:'+mid,espn_id=mid,home=h['displayName'],away=a['displayName'],competition=x.get('league',''),venue=(x.get('venue') or {}).get('fullName',''),date=dt.strftime('%a %d %b %Y') if dt else 'TBC',clock=dt.strftime('%H:%M') if dt else 'TBC',ts=dt.timestamp() if dt else None,status=status,url=url)
    return list(rows.values())

def clean(text):
    return html.unescape(re.sub(r'<[^>]+>','',re.sub(r'<br\s*/?>','\n',text,flags=re.I))).strip()

LABELS={'Goal':'⚽ GOAL','Substitution':'🔄 SUBSTITUTION','Yellow Card':'🟨 YELLOW CARD','Red Card':'🟥 RED CARD','Corner Awarded':'🚩 CORNER','Foul':'⚠️ FOUL','Shot Off Target':'🎯 SHOT OFF TARGET','Shot Blocked':'🛡️ BLOCKED SHOT','Shot On Target':'🥅 SHOT ON TARGET','Offside':'🚫 OFFSIDE','Start Delay':'Play delayed','End Delay':'Play resumes','Kickoff':'Kick-off','End Regular Time':'Second half ends'}

def events(page,mid,feed='manual',expected=None):
    g=content(page).get('gamepackage')
    if not isinstance(g,dict): raise PageFormatError('ESPN page.content.gamepackage missing')
    teams=g.get('prsdTms')
    if not isinstance(teams,dict) or not all(isinstance(teams.get(k),dict) and teams[k].get('displayName') for k in ('home','away')): raise PageFormatError('ESPN home/away team data missing')
    home=teams['home']; away=teams['away']; uid=str(g.get('compUID') or '')
    if not re.search(r'(?:^|~)e:'+re.escape(str(mid))+r'(?:~|$)',uid) or not any(str(t.get('id'))=='363' for t in (home,away)): raise PageFormatError('ESPN match identity mismatch')
    if expected and (home['displayName']!=expected['home'] or away['displayName']!=expected['away']): raise PageFormatError('ESPN fixture teams mismatch')
    c=g.get('mtchCmmntry') or {}
    if not isinstance(c,dict): raise PageFormatError('ESPN mtchCmmntry is not an object')
    field={'manual':'mnlCmntry','plays':'plays'}[feed]; rows=c.get(field) or []
    if not isinstance(rows,list): raise PageFormatError('Unexpected commentary structure')
    state=g.get('gmInfo',{}).get('gameState',''); out=[]; seen=set(); phase='PRE'
    # The captured ESPN arrays are newest-first. Reverse rather than sort by minute.
    for x in reversed(rows):
        cid=str(x.get('cardId') or '')
        if not cid or cid in seen: continue
        raw=clean(x.get('text') or '')
        if not raw: continue
        seen.add(cid); low=raw.lower(); typ=x.get('title') or (x.get('type') or {}).get('txt',''); m=re.sub(r"(\d)'\+",r'\1+',x.get('timeLabel') or '')
        label=LABELS.get(typ,typ or 'Match update'); side=x.get('homeAway'); team=teams.get(side,{}).get('displayName','')
        if 'first half begins' in low or (re.search(r'\b(?:kick.?off|underway)\b',low) and m in ("0'","1'") and phase=='PRE'): label='Kick-off'; phase='LIVE'
        elif re.search(r'^(?:full.time|match ends)|the referee blows his whistle, bringing an end',low): label='Full-time summary' if phase=='FT' else '🏁 FULL-TIME'; phase='FT'; m=m or 'FT'
        elif re.search(r'^(?:half.time|first half ends)|we.ve reached the break',low): label='Half-time analysis' if phase=='HT' else 'Half-time'; phase='HT'; m=m or 'HT'
        elif 'second half begins' in low or re.search(r'^second half (?:is|gets) underway',low) or ('back underway' in low and phase=='HT'): label='Second half begins'; phase='LIVE'
        elif 'added time' in low and ('fourth official' in low or 'minutes of added time' in low): label='⏱️ ADDED TIME'
        elif re.search(r'\bvar\b',low): label='📺 VAR — NO PENALTY' if re.search(r'no foul|no penalty',low) else '📺 VAR'
        elif 'lineups are announced' in low or re.match(r'^(?:chelsea|'+re.escape(away['displayName'].lower())+r'|'+re.escape(home['displayName'].lower())+r')\s+(?:xi\b|subs:)',low): label='📋 TEAM NEWS'
        elif typ=='Shot On Target' and 'saved' in low: label='🧤 SAVE'
        elif re.match(r'^post!|^crossbar!|^woodwork!',low): label='💥 WOODWORK'
        elif re.match(r'^big save\b|^great save\b',low): label='🧤 SAVE'
        elif re.match(r'^[^.!?]{1,60}heads wide!',low): label='🎯 SHOT OFF TARGET'
        if label=='Match update' and m:
            if re.search(r'clearing off the line|cleared off the line|goal.line clearance',low): label='🛡️ GOAL-LINE CLEARANCE'
            elif re.search(r'\b(?:shot|effort|header)\b',low) and re.search(r'\bblock(?:ed|ing| it)\b',low): label='🛡️ BLOCKED SHOT'
            elif re.search(r'mak(?:es|ing) (?:the|another|a|an) (?:\w+ )?save|make the stop|making it comfortable for|claimed by .*henderson',low) and re.search(r'\b(?:shot|effort|header|denied)\b',low): label='🧤 SAVE'
            elif re.search(r'(?:shot|effort|header|volley|heads|heading|chance).{0,130}(?:wide|over the crossbar|behind the goal|wrong side of the post|missing the top corner)',low): label='🎯 SHOT OFF TARGET'
            elif re.search(r'giving (?:the visitors|the hosts|chelsea|palace) a corner',low): label='🚩 CORNER'
            elif 'receive treatment' in low: label='🤕 INJURY'
        if m and phase=='PRE': phase='LIVE'
        if not m: m=phase
        lines=[]
        if typ=='Goal':
            label='⚽ GOAL'+(' — '+team if team else '')
            for p in x.get('participants',[]):
                if p.get('type') in ('scorer','assister') and p.get('name'):
                    lines.append(('Scorer: ' if p['type']=='scorer' else 'Assist: ')+p['name'])
            if x.get('hmScr') is not None and x.get('awScr') is not None: lines.append(f"{home['displayName']} {x['hmScr']}–{x['awScr']} {away['displayName']}")
        elif typ=='Substitution':
            for p in x.get('participants',[]):
                if p.get('type') in ('subbed-in','subbed-out') and p.get('name'): lines.append(('ON: ' if p['type']=='subbed-in' else 'OFF: ')+p['name'])
        lines.append(raw)
        out.append(['page-'+feed+'-'+cid,m,label,'FACTS:\n'+'\n'.join(lines)])
    return out,state

async def get_page(client,url):
    # No authentication, cookie replay or login redirects. Stop on denied access.
    r=await client.get(url,follow_redirects=False); r.raise_for_status()
    if urlsplit(str(r.url)).hostname!='www.espn.com': raise ValueError('Unexpected ESPN host')
    return r.text
