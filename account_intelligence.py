"""Privacy-preserving account correlation; no automatic sanctions."""
import os, re, time, hmac, hashlib, ipaddress, queue, threading
Q=queue.Queue(256)
_lock=threading.Lock()
_worker=None

def schema(c):
    c.execute('CREATE TABLE IF NOT EXISTS arena_ai_obs (player TEXT NOT NULL, kind TEXT NOT NULL, digest TEXT NOT NULL, seen DOUBLE PRECISION NOT NULL, PRIMARY KEY(player,kind,digest))')
    c.execute('CREATE INDEX IF NOT EXISTS arena_ai_lookup ON arena_ai_obs(kind,digest,seen)')
    c.execute('CREATE INDEX IF NOT EXISTS arena_ai_expiry ON arena_ai_obs(seen)')
    c.execute('CREATE TABLE IF NOT EXISTS arena_ai_appeal (action_id TEXT PRIMARY KEY, player TEXT NOT NULL, message TEXT NOT NULL, created DOUBLE PRECISION NOT NULL, response TEXT, reviewer TEXT, resolved DOUBLE PRECISION)')

def signals(peer, forwarded, device):
    key=os.getenv('ACCOUNT_INTEL_HMAC_KEY','').encode()
    if len(key)<32:return []
    def digest(kind,value):return kind,hmac.new(key,(kind+':'+value).encode(),hashlib.sha256).hexdigest()
    out=[]
    # Forwarded IP disabled unless operator verifies proxy chain and configures hop count.
    try:
        hops=int(os.getenv('ACCOUNT_INTEL_TRUSTED_HOPS','0'))
        if hops>0 and os.getenv('RENDER_EXTERNAL_URL'):
            parts=forwarded.split(','); addr=ipaddress.ip_address(parts[-hops].strip())
            if getattr(addr,'ipv4_mapped',None):addr=addr.ipv4_mapped
            if addr.is_global:
                out.extend([digest('ip',str(addr)),digest('prefix',str(ipaddress.ip_network(f'{addr}/{24 if addr.version==4 else 64}',strict=False)))])
    except (ValueError,IndexError):pass
    if isinstance(device,str) and re.fullmatch('[a-f0-9]{32}',device):out.append(digest('device',device))
    return out

def submit(db,player,items):
    global _worker
    if not items or not player.startswith('tg:'):return
    with _lock:
        if _worker is None or not _worker.is_alive():
            _worker=threading.Thread(target=work,args=(db,),daemon=True);_worker.start()
    try:Q.put_nowait((player,items))
    except queue.Full:pass

def work(db):
    while True:
        player,items=Q.get()
        try:
            now=time.time()
            with db() as c:
                c.execute('DELETE FROM arena_ai_obs WHERE seen<?',(now-30*86400,))
                for kind,digest in items:c.execute('INSERT INTO arena_ai_obs(player,kind,digest,seen) VALUES(?,?,?,?) ON CONFLICT(player,kind,digest) DO UPDATE SET seen=excluded.seen',(player,kind,digest,now))
        except Exception:pass
        finally:Q.task_done()

def score(kinds):
    return min(15,12*('ip' in kinds)+6*('prefix' in kinds))+35*('device' in kinds)

def permissions(role):
    staff=role in ('founder','admin','moderator'); senior=role in ('founder','admin')
    return {'Player search, profiles and game history':staff,'Warnings and temporary chat mute':staff,'Temporary matchmaking restriction (5 minutes–7 days)':staff,'Fair Play review, decisions and re-screening':staff,'Account Intelligence evidence review':staff,'Appeal review and response':staff,'Resolve appeals':senior,'Reverse disciplinary actions (hierarchy applies)':senior,'Tournament viewing':staff,'Tournament creation, start and cancellation':senior,'Moderation activity log':staff,'Announcements':senior,'Staff appointments and system dashboard':role=='founder','Permanent ban, account deletion or direct Elo editing':False,'Raw IP, credentials or session secrets':False}

def pattern(wins,losses,draws):
    n=wins+losses
    return wins+losses+draws>=6 and n>=5 and max(wins,losses)/n>=.9

def cases(c):
    rows=c.execute('''SELECT a.player AS a,b.player AS b,a.kind AS kind,p.username AS first_name,q.username AS second_name FROM arena_ai_obs a JOIN arena_ai_obs b ON a.kind=b.kind AND a.digest=b.digest AND a.player<b.player JOIN players p ON p.token=a.player JOIN players q ON q.token=b.player WHERE a.seen>? AND b.seen>? GROUP BY a.player,b.player,a.kind,p.username,q.username LIMIT 600''',(time.time()-2592000,time.time()-2592000)).fetchall()
    pairs={}
    for r in rows:
        x=pairs.setdefault((r['a'],r['b']),{'players':[r['first_name'],r['second_name']],'signals':set()});x['signals'].add(r['kind'])
    # Bounded recent rated history; no gameplay-path queries.
    games=c.execute("SELECT white_token,black_token,white_name,black_name,result FROM history WHERE rated=1 AND created>? AND result IN ('1-0','0-1','1/2-1/2') ORDER BY id DESC LIMIT 3000",(time.time()-30*86400,)).fetchall()
    counts={}
    for g in games:
        a,b=g['white_token'],g['black_token']
        if not a or not b or a==b or not a.startswith('tg:') or not b.startswith('tg:'):continue
        k=tuple(sorted((a,b))); v=counts.setdefault(k,[0,0,0,g['white_name'] if a==k[0] else g['black_name'],g['black_name'] if a==k[0] else g['white_name']])
        winner=a if g['result']=='1-0' else b if g['result']=='0-1' else None
        v[2 if winner is None else int(winner!=k[0])]+=1
    for k,v in counts.items():
        if pattern(*v[:3]):pairs.setdefault(k,{'players':v[3:],'signals':set()})['signals'].add('one-sided rated results')
    restricted={r['target'] for r in c.execute("SELECT DISTINCT target FROM arena_staff_actions WHERE kind='match_ban' AND reversed=0 AND expires>?",(time.time(),)).fetchall()}
    out=[]
    for k,x in pairs.items():
        kinds=x['signals']; points=score(kinds)+20*('one-sided rated results' in kinds)
        if 'device' in kinds and any(t in restricted for t in k):kinds.add('possible restriction evasion');points+=30
        out.append(dict(players=x['players'],signals=sorted(kinds),score=min(100,points)))
    return sorted(out,key=lambda x:-x['score'])[:100]
