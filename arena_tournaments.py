"""Persistent tournament rules. All scoring comes from durable server match results."""
import json
import secrets
import time

FORMATS = ('swiss', 'knockout', 'round_robin')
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

def create(conn,title,fmt,control,private,max_players,rounds):
    e={'id':secrets.token_urlsafe(18),'title':title,'format':fmt,'control':control,'private':private,'max_players':max_players,'rounds':rounds,'status':'open','round':0,'players':[],'matches':[],'created':time.time()}
    conn.execute('INSERT INTO arena_tournaments(id,state_json,created) VALUES(?,?,?)',(e['id'],json.dumps(e),e['created']))
    return e

def match(e,w,b):
    m={'id':secrets.token_urlsafe(12),'round':e['round'],'white':w,'black':b,'game_id':None,'ready':[],'result':None if b else 'bye'}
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

def next_round(e):
    e['round']+=1
    fmt=e['format']; players=[p['id'] for p in e['players']]
    if fmt=='round_robin':
        if len(players)%2:players.append(None)
        # fixed first seat, rotate others, each pair exactly once.
        tail=players[1:];rot=(e['round']-1)%len(tail);p=[players[0]]+tail[-rot:]+tail[:-rot] if rot else players
        for i in range(len(p)//2):
            a,b=p[i],p[-1-i]
            if a is None or b is None:
                # Rest does not count as a point in round robin.
                continue
            match(e,*color_pair(e,a,b))
    elif fmt=='swiss':
        pool=[p['id'] for p in standings(e)]
        if len(pool)%2:
            previous={m['white'] for m in e['matches'] if m['result']=='bye'}
            bye=next((x for x in reversed(pool) if x not in previous),pool[-1]);pool.remove(bye);match(e,bye,None)
        seen={frozenset((m['white'],m['black'])) for m in e['matches'] if m['black']}
        while pool:
            a=pool.pop(0);i=next((i for i,b in enumerate(pool) if frozenset((a,b)) not in seen),0);b=pool.pop(i);match(e,*color_pair(e,a,b))
    else:
        if e['round']==1:
            pool=[p['id'] for p in sorted(e['players'],key=lambda p:-p['rating'])]
            size=1<<(len(pool)-1).bit_length()
            # Top seeds receive a bye; remaining seeds play high vs low.
            for _ in range(size-len(pool)):match(e,pool.pop(0),None)
        else:
            prev=[m for m in e['matches'] if m['round']==e['round']-1 and m['result'] not in (None,'1/2-1/2')]
            pool=[m['white'] if m['result'] in ('bye','1-0') else m['black'] for m in prev]
        while len(pool)>=2:match(e,*color_pair(e,pool.pop(0),pool.pop(-1)))
        if pool:match(e,pool[0],None)

def start(e):
    n=len(e['players'])
    if e['status']!='open' or n<2:raise ValueError('At least two players are required.')
    if e['format']=='round_robin':e['rounds']=n-1 if n%2==0 else n
    elif e['format']=='knockout':e['rounds']=(n-1).bit_length()
    else:e['rounds']=min(e['rounds'],n-1)
    e['status']='running';next_round(e)

def record(e,gid,result):
    if result not in RESULTS:return False
    m=next((m for m in e['matches'] if m['game_id']==gid),None)
    if not m or m['result'] is not None:return False
    m['result']=result
    if e['status']!='running':return True
    if e['format']=='knockout' and result=='1/2-1/2':
        match(e,m['black'],m['white']);return True
    if any(m['round']==e['round'] and m['result'] is None for m in e['matches']):return True
    if e['round']>=e['rounds']:
        e['status']='finished'
        if e['format']=='knockout':
            e['winner']=m['white'] if result=='1-0' else m['black']
    else:next_round(e)
    return True

def finish(conn,gid,result,postgres=False):
    ref=conn.execute('SELECT tournament_id FROM arena_tournament_games WHERE game_id=?',(gid,)).fetchone()
    if not ref:return
    e=load(conn,ref['tournament_id'],postgres)
    if e:
        old_round=e['round'];old_status=e['status'];old_count=len(e['matches'])
        if record(e,gid,result):
            save(conn,e)
            if (e['round'],e['status'],len(e['matches']))!=(old_round,old_status,old_count):return e

def public_view(e,token,owner=False):
    names={p['id']:p['name'] for p in e['players']}
    me=next((p for p in e['players'] if p['id']==token),None)
    rows=standings(e)
    matches=[]
    for m in e['matches']:
        mine=token in (m['white'],m['black'])
        matches.append({'id':m['id'],'round':m['round'],'white':names[m['white']],'black':names.get(m['black'],'Bye'),'result':m['result'],'mine':mine,'ready':mine and token in m['ready'],'both_ready':len(m['ready'])==2,'game_id':m['game_id'] if mine else None})
    return {**{k:e[k] for k in ('id','title','format','control','private','max_players','rounds','status','round')},'joined':bool(me),'count':len(e['players']),'owner':owner,'winner':names.get(e.get('winner')),'standings':[{k:p[k] for k in ('name','rating','score','wins','played','buchholz')}|{'me':p['id']==token} for p in rows],'matches':matches}
