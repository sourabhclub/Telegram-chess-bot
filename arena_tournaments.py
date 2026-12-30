"""Persistent tournament rules. All scoring comes from durable server match results."""
import json
import secrets
import time

FORMATS = ('swiss', 'knockout', 'round_robin', 'double_round_robin', 'arena')
READY_SECONDS = 30
RESULTS = ('1-0', '0-1', '1/2-1/2')

def schema(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS arena_tournaments (id TEXT PRIMARY KEY, state_json TEXT NOT NULL, created DOUBLE PRECISION NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS arena_tournament_games (game_id TEXT PRIMARY KEY, tournament_id TEXT NOT NULL, private INTEGER NOT NULL)')
    conn.execute('CREATE INDEX IF NOT EXISTS arena_tournament_games_event ON arena_tournament_games(tournament_id)')

def load(conn, id, postgres=False):
    row=conn.execute('SELECT state_json FROM arena_tournaments WHERE id=?'+(' FOR UPDATE' if postgres else ''),(id,)).fetchone()
    return json.loads(row['state_json']) if row else None

def save(conn,e):
    conn.execute('UPDATE arena_tournaments SET state_json=? WHERE id=?',(json.dumps(e,separators=(',',':')),e['id']))

def create(conn,title,fmt,control,private,max_players,rounds,duration=30,starts_at=None):
    e={'id':secrets.token_urlsafe(18),'title':title,'format':fmt,'control':control,'private':private,'max_players':max_players,'rounds':rounds,'status':'open','round':0,'players':[],'matches':[],'created':time.time(),'duration':duration,'starts_at':starts_at,'paused':[]}
    conn.execute('INSERT INTO arena_tournaments(id,state_json,created) VALUES(?,?,?)',(e['id'],json.dumps(e),e['created']))
    return e

def match(e,w,b,now=None):
    m={'id':secrets.token_urlsafe(12),'round':e['round'],'white':w,'black':b,'game_id':None,'ready':[],'result':None if b else 'bye','ready_until':(time.time() if now is None else now)+READY_SECONDS if b else None}
    e['matches'].append(m)
    return m

def standings(e):
    scores={p['id']:0 for p in e['players']}; wins=dict(scores); played=dict(scores); opponents={p:[] for p in scores}
    for m in e['matches']:
        w,b,r=m['white'],m['black'],m['result']
        if r=='bye': scores[w]+=1;continue
        if r not in RESULTS: continue
        if e['format']=='knockout' and r=='1/2-1/2':continue
        scores[w]+=1 if r=='1-0' else .5 if r=='1/2-1/2' else 0
        scores[b]+=1 if r=='0-1' else .5 if r=='1/2-1/2' else 0
        wins[w]+=r=='1-0';wins[b]+=r=='0-1';played[w]+=1;played[b]+=1
        opponents[w].append(b);opponents[b].append(w)
    rows=[{**p,'score':scores[p['id']],'wins':wins[p['id']],'played':played[p['id']],'buchholz':sum(scores[x] for x in opponents[p['id']])} for p in e['players']]
    return sorted(rows,key=lambda p:(-p['score'],-p['buchholz'],-p['wins'],-p['rating'],p['id']))

def color_pair(e,a,b):
    def balance(x):return sum((m['white']==x)-(m['black']==x) for m in e['matches'] if m['black'] and m['result'] in RESULTS)
    return (a,b) if balance(a)<balance(b) or (balance(a)==balance(b) and e['round']%2==1) else (b,a)

def next_round(e,now=None):
    e['round']+=1
    fmt=e['format']; players=[p['id'] for p in e['players']]
    if fmt in ('round_robin','double_round_robin'):
        if len(players)%2:players.append(None)
        # fixed first seat, rotate others, each pair exactly once.
        tail=players[1:];rot=(e['round']-1)%len(tail);p=[players[0]]+tail[-rot:]+tail[:-rot] if rot else players
        cycle=len(p)-1
        for i in range(len(p)//2):
            a,b=p[i],p[-1-i]
            if a is None or b is None:
                # Rest does not count as a point in round robin.
                continue
            if fmt=='double_round_robin' and e['round']>cycle:
                prior=next(m for m in e['matches'] if m['round']==e['round']-cycle and {m['white'],m['black']}=={a,b})
                match(e,prior['black'],prior['white'],now=now)
            else:match(e,*color_pair(e,a,b),now=now)
    elif fmt=='swiss':
        pool=[p['id'] for p in standings(e)]
        if len(pool)%2:
            previous={m['white'] for m in e['matches'] if m['result']=='bye'}
            bye=next((x for x in reversed(pool) if x not in previous),pool[-1]);pool.remove(bye);match(e,bye,None,now=now)
        seen={frozenset((m['white'],m['black'])) for m in e['matches'] if m['black']}
        budget=[10000]
        def solve(xs):
            if not xs:return []
            budget[0]-=1
            if budget[0]<0:return None
            a=xs[0]
            for i in range(1,len(xs)):
                b=xs[i]
                if frozenset((a,b)) in seen:continue
                rest=solve(xs[1:i]+xs[i+1:])
                if rest is not None:return [(a,b)]+rest
            return None
        pairs=solve(pool)
        if pairs is None:
            pairs=[]
            while pool:
                a=pool.pop(0);i=next((i for i,b in enumerate(pool) if frozenset((a,b)) not in seen),0);pairs.append((a,pool.pop(i)))
        for a,b in pairs:match(e,*color_pair(e,a,b),now=now)
    else:
        if e['round']==1:
            pool=[p['id'] for p in sorted(e['players'],key=lambda p:-p['rating'])]
            size=1<<(len(pool)-1).bit_length()
            # Top seeds receive a bye; remaining seeds play high vs low.
            for _ in range(size-len(pool)):match(e,pool.pop(0),None,now=now)
        else:
            prev=[m for m in e['matches'] if m['round']==e['round']-1 and m['result'] in ('bye','1-0','0-1')]
            pool=[m['white'] if m['result'] in ('bye','1-0') else m['black'] for m in prev]
        while len(pool)>=2:match(e,*color_pair(e,pool.pop(0),pool.pop(-1)),now=now)
        if pool:match(e,pool[0],None,now=now)

def start(e,now=None,online=None):
    now=time.time() if now is None else now
    n=len(e['players'])
    if e['status']!='open' or n<2:raise ValueError('At least two players are required.')
    if e['format'] in ('round_robin','double_round_robin'):
        e['rounds']=(n-1 if n%2==0 else n)*(2 if e['format']=='double_round_robin' else 1)
    elif e['format']=='knockout':e['rounds']=(n-1).bit_length()
    elif e['format']=='arena':
        e['rounds']=0;e['round']=1;e['ends_at']=now+60*e.get('duration',30)
        e['status']='running';e['started_at']=now;arena_pair(e,online,now);return
    else:e['rounds']=min(e['rounds'],n-1)
    e['status']='running';e['started_at']=now;next_round(e,now)

def arena_pair(e,online=None,now=None):
    now=time.time() if now is None else now
    if now>=e.get('ends_at',now):return
    busy={x for m in e['matches'] if m['result'] is None for x in (m['white'],m['black'])}
    paused=set(e.get('paused',[]))
    pool=[p['id'] for p in standings(e) if p['id'] not in busy|paused and (online is None or p['id'] in online)]
    last={}
    for m in e['matches']:
        if m['black']:last[m['white']]=m['black'];last[m['black']]=m['white']
    while len(pool)>=2:
        a=pool.pop(0);j=next((i for i,x in enumerate(pool) if last.get(a)!=x and last.get(x)!=a),0)
        match(e,*color_pair(e,a,pool.pop(j)),now=now)

def advance(e,now=None,online=None):
    now=time.time() if now is None else now
    if e['status']!='running':return
    if e['format']=='arena':
        if now>=e.get('ends_at',now):
            if not any(m['result'] is None for m in e['matches']):e['status']='finished'
        else:arena_pair(e,online,now)
    else:
        while not any(m['round']==e['round'] and m['result'] is None for m in e['matches']):
            if e['format']=='knockout':
                winners=[m['white'] if m['result'] in ('bye','1-0') else m['black'] for m in e['matches'] if m['round']==e['round'] and m['result'] in ('bye','1-0','0-1')]
                if len(winners)<=1:
                    e['status']='finished'
                    if winners:e['winner']=winners[0]
                    return
            if e['round']>=e['rounds']:e['status']='finished';return
            next_round(e,now)

def tick(e,now=None,online=None):
    now=time.time() if now is None else now
    if e['status']=='open' and e.get('starts_at') and now>=e['starts_at'] and len(e['players'])>=2:
        start(e,now,online);return True
    if e['status']!='running':return False
    before=(e['status'],e['round'],len(e['matches']))
    changed=False
    for m in e['matches']:
        if m['result'] is not None or m['game_id'] or m['round']!=e['round']:continue
        if not m.get('ready_until'):
            m['ready_until']=now+READY_SECONDS;changed=True;continue
        if now<m['ready_until']:continue
        ready=set(m['ready'])
        if online is not None:ready.intersection_update(online)
        w,b=m['white'],m['black']
        if e['format']=='arena':
            # Expired pairing awards no points; absent accounts pause until they rejoin.
            m['result']='void'
            e['paused']=list(set(e.get('paused',[]))|({w,b}-ready))
        else:
            m['result']='1-0' if ready=={w} else '0-1' if ready=={b} else '0-0'
        m['reason']='Ready timeout';changed=True
    if e['format']=='arena' and now>=e.get('ends_at',now):
        for m in e['matches']:
            if m['result'] is None and not m['game_id']:
                m['result']='void';m['reason']='Tournament time ended';changed=True
    advance(e,now,online)
    return changed or before!=(e['status'],e['round'],len(e['matches']))

def record(e,gid,result,now=None):
    now=time.time() if now is None else now
    if result not in RESULTS:return False
    m=next((m for m in e['matches'] if m['game_id']==gid),None)
    if not m or m['result'] is not None:return False
    m['result']=result
    if e['status']!='running':return True
    if e['format']=='knockout' and result=='1/2-1/2':
        match(e,m['black'],m['white'],now=now);return True
    # Arena pairing is done by server tick with current online availability.
    if e['format']!='arena':advance(e,now)
    elif now>=e.get('ends_at',0) and not any(x['result'] is None for x in e['matches']):e['status']='finished'
    return True

def finish(conn,gid,result,postgres=False):
    ref=conn.execute('SELECT tournament_id FROM arena_tournament_games WHERE game_id=?',(gid,)).fetchone()
    if not ref:return
    e=load(conn,ref['tournament_id'],postgres)
    if e and record(e,gid,result):
        save(conn,e);return e

def public_view(e,token,owner=False):
    names={p['id']:p['name'] for p in e['players']}
    me=next((p for p in e['players'] if p['id']==token),None)
    rows=standings(e)
    if e['status']=='finished' and e.get('winner'):
        rows.sort(key=lambda p:p['id']!=e['winner'])
    ratings={p['id']:p['rating'] for p in e['players']}
    matches=[]
    for m in e['matches']:
        mine=token in (m['white'],m['black'])
        matches.append({'id':m['id'],'round':m['round'],'white':names[m['white']],'black':names.get(m['black'],'Bye'),'result':m['result'],'mine':mine,'ready':mine and token in m['ready'],'both_ready':len(m['ready'])==2,'game_id':m['game_id'] if mine else None,'live':bool(m['game_id'] and not m['result']),'white_rating':ratings.get(m['white']),'black_rating':ratings.get(m['black']),'color':('white' if token==m['white'] else 'black') if mine else None,'opponent_ready':mine and any(x!=token for x in m['ready']),'ready_until':m.get('ready_until'),'reason':m.get('reason')})
    return {**{k:e[k] for k in ('id','title','format','control','private','max_players','rounds','status','round')},'joined':bool(me),'count':len(e['players']),'owner':owner,'winner':names.get(e.get('winner')) or (rows[0]['name'] if e['status']=='finished' and e['format']!='knockout' and rows and any(m['result'] in RESULTS for m in e['matches']) else None),'starts_at':e.get('starts_at'),'ends_at':e.get('ends_at'),'paused':token in e.get('paused',[]),'server_now':time.time(),'standings':[{k:p[k] for k in ('name','rating','score','wins','played','buchholz')}|{'me':p['id']==token} for p in rows],'matches':matches}
