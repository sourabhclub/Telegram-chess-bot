"""Chess Arena independent, post-game server-side screening. No enforcement code.
Requires python-chess and a configured local UCI executable or existing SF19 JS/WASM + node.
Only completed server-authored games enter a durable screening queue.
"""
import json, math, os, shutil, statistics, time, queue, re, subprocess, threading
from pathlib import Path

VERSION = 'arena-screen-v1'
# Conservative resource envelope; tuning requires separate labeled data.
MAX_PLIES = 600
MOVE_SECONDS = .40
MIN_POSITIONS = 12

def engine_command(root=None):
    """No shell or remote client input. Configured executable is owner-controlled."""
    path = os.environ.get('ARENA_STOCKFISH_PATH', '').strip()
    if path:
        exe = shutil.which(path)
        return [exe] if exe else None
    root = Path(root or Path(__file__).resolve().parent)
    node = shutil.which('node')
    for folder in (root, root/'web', root/'assets'):
        js=folder/'stockfish-19-lite-single.js'
        if node and js.is_file() and js.with_suffix('.wasm').is_file():
            return [node,str(js)]
    return None

def schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS arena_fairplay_jobs(
        game_id TEXT NOT NULL, player_token TEXT NOT NULL, color TEXT NOT NULL,
        control TEXT NOT NULL, rating INTEGER NOT NULL, timing_json TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
        lease_until DOUBLE PRECISION NOT NULL DEFAULT 0,
        created DOUBLE PRECISION NOT NULL, metrics_json TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(game_id,player_token))""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_arena_fairplay_pending ON arena_fairplay_jobs(status,lease_until,created)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_arena_fairplay_player ON arena_fairplay_jobs(player_token,created)")

def enqueue(conn,game_id,game,white_rating,black_rating,is_owner):
    """Called in the committed history transaction; no analysis or extra checkout."""
    times=game.get('fairplay_times',[])
    for color,rating in (('w',white_rating),('b',black_rating)):
        token=game['white_token' if color=='w' else 'black_token']
        if is_owner(token):
            continue
        # Only keep this player's timing; never record exempt owner's timing.
        timing=[(t if (i%2==0)==(color=='w') else None) for i,t in enumerate(times[:MAX_PLIES])]
        conn.execute("""INSERT INTO arena_fairplay_jobs(game_id,player_token,color,control,rating,timing_json,created)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(game_id,player_token) DO NOTHING""",
            (game_id,token,color,game['control'],int(rating),json.dumps(timing),time.time()))

def claim(conn,is_owner):
    """Atomic lease. A process crash returns unfinished work after the lease."""
    now=time.time()
    conn.execute("UPDATE arena_fairplay_jobs SET status='error' WHERE status='running' AND lease_until<=? AND attempts>=3",(now,))
    candidates=conn.execute("""SELECT j.*,h.pgn FROM arena_fairplay_jobs j
        JOIN history h ON h.game_id=j.game_id
        WHERE (j.status='pending' OR (j.status='running' AND j.lease_until<?))
        AND j.lease_until<=? AND j.attempts<3 ORDER BY j.created LIMIT 8""",(now,now)).fetchall()
    for raw in candidates:
        row=dict(raw)
        if is_owner(row['player_token']):
            conn.execute("DELETE FROM arena_fairplay_jobs WHERE game_id=? AND player_token=?",(row['game_id'],row['player_token']))
            continue
        cur=conn.execute("""UPDATE arena_fairplay_jobs SET status='running',attempts=attempts+1,lease_until=?
            WHERE game_id=? AND player_token=? AND lease_until<=?
            AND status IN ('running','pending')""",(now+900,row['game_id'],row['player_token'],now))
        if cur.rowcount==1:
            row['attempts']+=1
            return row
    return None

def longitudinal(conn,row,metrics):
    recent=conn.execute("""SELECT metrics_json FROM arena_fairplay_jobs
        WHERE player_token=? AND control=? AND game_id<>?
        AND status IN ('screened','review') AND rating BETWEEN ? AND ?
        ORDER BY created DESC LIMIT 20""",(row['player_token'],row['control'],row['game_id'],row['rating']-200,row['rating']+200)).fetchall()
    prior=[]
    for r in recent:
        try:
            m=json.loads(r['metrics_json'])
            if m.get('version')==VERSION and m.get('search_ms',400)==metrics.get('search_ms',400) and m.get('positions',0)>=MIN_POSITIONS and m.get('coverage',0)>=.7:
                prior.append(m)
        except (TypeError,ValueError):pass
    if len(prior)>=5 and metrics.get('coverage',0)>=.7 and metrics.get('positions',0)>=MIN_POSITIONS:
        base=statistics.median(x['matches']/x['positions'] for x in prior)
        current=metrics['matches']/metrics['positions']
        metrics['prior_games']=len(prior)
        metrics['historical_match_delta']=round(current-base,3)
        metrics['summary']+=f' Compared with {len(prior)} similar previous screened games.'
    return metrics

def save(conn,row,metrics,error=False):
    status=('error' if row['attempts']>=3 else 'pending') if error else ('review' if metrics.get('review') else 'insufficient' if 'coverage' in metrics and (metrics['coverage']<.70 or metrics.get('positions',0)<MIN_POSITIONS) else 'screened')
    # Lease ownership prevents a late worker overwriting a newer attempt.
    conn.execute("""UPDATE arena_fairplay_jobs SET status=?,lease_until=?,metrics_json=?
           WHERE game_id=? AND player_token=? AND status='running' AND attempts=?""",
        (status,time.time()+120 if error else 0,json.dumps(metrics),row['game_id'],row['player_token'],row['attempts']))

def summarize(observations):
    n=len(observations)
    if not n:
        return {'positions':0,'matches':0,'complex_positions':0,'complex_matches':0,'mean_cp_loss':0,'version':VERSION,'review':False,'summary':'Insufficient non-forced positions.'}
    preferred=sum(bool(x['match']) for x in observations)
    strong=[x for x in observations if x['gap']>=70 and x['choices']>=6]
    strong_matches=sum(bool(x['match']) for x in strong)
    losses=[max(0,x['loss']) for x in observations]
    timed=[x for x in observations if isinstance(x.get('seconds'),(int,float)) and math.isfinite(x['seconds']) and x['seconds']>=0]
    # Timing is secondary, descriptive only: latency and clock state can confound it.
    timing_cv=None
    if len(timed)>=8:
        t=[x['seconds'] for x in timed]; mean=statistics.mean(t)
        if mean>0.05: timing_cv=round(statistics.pstdev(t)/mean,3)
    # Exploratory review candidate, NOT calibrated probability or disciplinary threshold.
    # Strong matching across non-obvious options plus small regret warrants review only.
    review=n>=MIN_POSITIONS and len(strong)>=5 and strong_matches/len(strong)>=.9 and statistics.mean(losses)<=25
    return {'positions':n,'matches':preferred,'complex_positions':len(strong),'complex_matches':strong_matches,
            'mean_cp_loss':round(statistics.mean(losses),1),'timing_cv':timing_cv,'timed_positions':len(timed),
            'review':review,'version':VERSION,
            'summary':f'{len(strong)} harder-choice positions · {strong_matches} preferred · {statistics.mean(losses):.0f} average cp loss. Uncalibrated screening; not proof.'}

class UCIEngine:
    """Independent local engine transport. No network, no client-controlled command."""
    def __init__(self,command,move_seconds=MOVE_SECONDS):
        self.move_seconds=move_seconds
        # Lower the engine process OS priority where supported; never change the web process.
        if os.name=='posix' and shutil.which('nice'):
            command=[shutil.which('nice'),'-n','10',*command]
        self.child=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                                    text=True,bufsize=1)
        self.lines=queue.Queue(maxsize=2048)
        def read():
            for line in self.child.stdout:
                try:self.lines.put(line.strip(),timeout=1)
                except queue.Full:break
            try:self.lines.put_nowait(None)
            except queue.Full:pass
        self.reader=threading.Thread(target=read,daemon=True);self.reader.start()
        try:
            self.send('uci');self.wait('uciok',15)
            self.send('setoption name Threads value 1');self.send('setoption name Hash value 16')
            self.send('isready');self.wait('readyok',10)
        except BaseException:
            self.close();raise
    def send(self,line):
        self.child.stdin.write(line+'\n');self.child.stdin.flush()
    def line(self,deadline):
        try:line=self.lines.get(timeout=max(0.01,deadline-time.monotonic()))
        except queue.Empty:raise TimeoutError('UCI engine timeout')
        if line is None:raise RuntimeError('UCI engine terminated')
        if time.monotonic()>deadline:raise TimeoutError('UCI engine timeout')
        return line
    def wait(self,target,seconds):
        deadline=time.monotonic()+seconds
        while self.line(deadline)!=target: pass
    def analyse(self,position,legal,multi=2,played=None):
        self.send('setoption name MultiPV value '+str(multi))
        self.send('isready');self.wait('readyok',8)
        self.send('position '+position)
        self.send('go movetime '+str(round(self.move_seconds*1000))+(' searchmoves '+played if played else ''))
        depths={};deadline=time.monotonic()+10
        while True:
            line=self.line(deadline)
            if line.startswith('bestmove '):
                best=line.split()[1]
                if best not in legal or (played and best!=played):raise ValueError('Invalid engine bestmove')
                # Compare same-depth, exact (not bound) scores.
                for depth,rows in sorted(depths.items(),reverse=True):
                    if len(rows)>=multi and rows.get(1,{}).get('move')==best:
                        return [rows[i] for i in range(1,multi+1)]
                return []
            if not line.startswith('info ') or ' lowerbound' in line or ' upperbound' in line:continue
            d=re.search(r'\bdepth (\d+)',line);rank=re.search(r'\bmultipv (\d+)',line)
            score=re.search(r'\bscore (cp|mate) (-?\d+)',line);pv=re.search(r'\bpv ([a-h][1-8][a-h][1-8][qrbn]?)\b',line)
            if not (d and score and pv and pv[1] in legal):continue
            dep=int(d[1]);r=int(rank[1]) if rank else 1
            if dep<8 or not 1<=r<=multi or (played and pv[1]!=played):continue
            val=int(score[2])
            cp=val if score[1]=='cp' else (10000-min(999,abs(val)) if val>0 else -10000+min(999,abs(val)))
            depths.setdefault(dep,{})[r]={'move':pv[1],'score':cp,'depth':dep}
    def close(self):
        try:self.send('quit');self.child.wait(timeout=2)
        except Exception:
            self.child.kill()
            try:self.child.wait(timeout=2)
            except Exception:pass
        self.reader.join(timeout=1)
        for pipe in (self.child.stdin,self.child.stdout):
            try:pipe.close()
            except Exception:pass

def scan_positions(positions,command,idle=lambda:True,move_seconds=MOVE_SECONDS):
    obs=[]
    engine=UCIEngine(command,move_seconds)
    try:
        for pos in positions:
            end=time.monotonic()+25
            while not idle():
                if time.monotonic()>end:raise InterruptedError('Gameplay prioritized')
                time.sleep(.5)
            lines=engine.analyse(pos['command'],pos['legal'])
            if len(lines)<2:continue
            best,second=lines
            played=next((v for v in lines if v['move']==pos['played']),None)
            if played is None:
                extra=engine.analyse(pos['command'],pos['legal'],multi=1,played=pos['played'])
                played=extra[0] if extra else None
            if played is None or abs(played['depth']-best['depth'])>3:continue
            # A large depth mismatch is not evidence of engine assistance.
            if abs(best['score'])>=9000 and abs(played['score'])>=9000 and best['score']*played['score']>0:
                loss=0
            else:loss=max(0,min(2000,best['score']-played['score']))
            obs.append({'ply':pos['ply'],'match':pos['played']==best['move'],
                        'gap':max(0,best['score']-second['score']),'loss':loss,
                        'choices':len(pos['legal']),'seconds':pos.get('seconds'),
                        'played':pos['played'],'best':best['move'],'alternative':second['move'],
                        'best_cp':best['score'],'played_cp':played['score'],'depth':best['depth']})
    finally:engine.close()
    return obs

def scan(row,command,idle=lambda:True):
    import chess
    import chess.pgn
    from io import StringIO
    game=chess.pgn.read_game(StringIO(row['pgn']))
    if game is None or game.errors:raise ValueError('Invalid server PGN')
    moves=list(game.mainline_moves())
    if len(moves)>MAX_PLIES:raise ValueError('Game exceeds screening bound')
    board=game.board()
    initial='fen '+board.fen()
    history=[];positions=[]
    timings=json.loads(row['timing_json'])
    target=row['color']=='w'
    for ply,move in enumerate(moves):
        if move not in board.legal_moves:raise ValueError('Invalid PGN move')
        if board.turn==target and ply>=10 and board.legal_moves.count()>1:
            positions.append({'ply':ply,'command':initial+(' moves '+' '.join(history) if history else ''),
                              'legal':{m.uci() for m in board.legal_moves},'played':move.uci(),
                              'seconds':timings[ply] if ply<len(timings) else None})
        board.push(move);history.append(move.uci())
    prior=json.loads(row.get('metrics_json') or '{}')
    budget=.85 if prior.get('deep_requested') is True else MOVE_SECONDS
    obs=scan_positions(positions,command,idle,budget) if positions else []
    metrics=summarize(obs)
    metrics['evidence']=obs
    metrics['search_ms']=round(budget*1000)
    metrics['top2_matches']=sum(x['played'] in (x['best'],x['alternative']) for x in obs)
    metrics['median_cp_loss']=round(statistics.median([x['loss'] for x in obs]),1) if obs else None
    metrics['rating']=row['rating']
    metrics['control']=row['control']
    metrics['eligible_positions']=len(positions)
    metrics['coverage']=round(len(obs)/len(positions),3) if positions else 0
    if metrics['coverage']<.70:
        metrics['review']=False
        metrics['summary']+=' Insufficient engine coverage for review.'
    # Optional owner-supplied reference generated from vetted disjoint human samples.
    # No claimed population rarity without real reference data.
    ref_path=os.environ.get('ARENA_FAIRPLAY_REFERENCE','').strip()
    if ref_path and budget==MOVE_SECONDS:
        try:
            from fairplay_benchmark import assess
            path=Path(ref_path)
            if path.stat().st_size>16*1024*1024:raise ValueError('Reference too large')
            reference=json.loads(path.read_text())
            if reference.get('version')!=VERSION:raise ValueError('Reference version mismatch')
            tail=assess(metrics,reference)
            if tail is not None:
                metrics['reference_tail']=round(tail,5)
                metrics['review']=bool(metrics['review'] and tail<=.01)
                metrics['summary']+=f' Matched human-reference joint tail: {tail:.1%}.'
        except Exception:
            metrics['summary']+=' Reference unavailable; uncalibrated.'
    return metrics
