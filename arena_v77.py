"""V7.7 moderation and account statistics. No automatic penalties."""
import json, time, re, secrets
from datetime import datetime, timezone

def schema(conn, postgres=False):
    statements=[
      """CREATE TABLE IF NOT EXISTS arena_v77_cases (
      game_id TEXT NOT NULL, player_token TEXT NOT NULL, decision TEXT NOT NULL,
      note TEXT NOT NULL, updated DOUBLE PRECISION NOT NULL,
      PRIMARY KEY(game_id,player_token))""",
      """CREATE TABLE IF NOT EXISTS arena_v77_case_log (
      id TEXT PRIMARY KEY, game_id TEXT NOT NULL, player_token TEXT NOT NULL,
      decision TEXT NOT NULL, note TEXT NOT NULL, created DOUBLE PRECISION NOT NULL)""",
      """CREATE TABLE IF NOT EXISTS arena_v77_reports (
      game_id TEXT NOT NULL, reporter TEXT NOT NULL, target TEXT NOT NULL,
      reason TEXT NOT NULL, created DOUBLE PRECISION NOT NULL,
      PRIMARY KEY(game_id,reporter))""",
      """CREATE TABLE IF NOT EXISTS arena_v77_training (
      player_token TEXT NOT NULL, attempt TEXT NOT NULL, lesson TEXT NOT NULL,
      category TEXT NOT NULL, level TEXT NOT NULL, solved INTEGER NOT NULL,
      clean INTEGER NOT NULL, created DOUBLE PRECISION NOT NULL,
      PRIMARY KEY(player_token,attempt))""",
      """CREATE TABLE IF NOT EXISTS arena_v77_registration (
      player_token TEXT PRIMARY KEY, created DOUBLE PRECISION NOT NULL)""",
      """CREATE TABLE IF NOT EXISTS arena_v77_live_links (
      game_id TEXT PRIMARY KEY, code TEXT NOT NULL UNIQUE, created DOUBLE PRECISION NOT NULL)""",
      """CREATE TABLE IF NOT EXISTS arena_v77_inline (
      invite_id TEXT PRIMARY KEY, inline_id TEXT NOT NULL, animated INTEGER NOT NULL,
      stage TEXT NOT NULL DEFAULT 'waiting', updated DOUBLE PRECISION NOT NULL)""",
      """CREATE TABLE IF NOT EXISTS arena_v77_featured (
      slot INTEGER PRIMARY KEY, game_id TEXT NOT NULL)""",
      "CREATE INDEX IF NOT EXISTS idx_v77_reports_target ON arena_v77_reports(target,created)",
      "CREATE INDEX IF NOT EXISTS idx_v77_registration_created ON arena_v77_registration(created)",
      "CREATE INDEX IF NOT EXISTS idx_v77_history_created ON history(created)",
    ]
    for sql in statements: conn.execute(sql)
    if postgres:
        exists=conn.execute("SELECT 1 FROM pg_trigger WHERE tgname='arena_v77_registration_insert' AND tgrelid='players'::regclass").fetchone()
        if not exists:
            conn.execute("""CREATE OR REPLACE FUNCTION arena_v77_record_registration() RETURNS trigger LANGUAGE plpgsql AS $$
              BEGIN INSERT INTO arena_v77_registration(player_token,created) VALUES(NEW.token,EXTRACT(EPOCH FROM CURRENT_TIMESTAMP))
              ON CONFLICT(player_token) DO NOTHING; RETURN NEW; END; $$""")
            conn.execute("CREATE TRIGGER arena_v77_registration_insert AFTER INSERT ON players FOR EACH ROW EXECUTE FUNCTION arena_v77_record_registration()")
    else:
        conn.execute("""CREATE TRIGGER IF NOT EXISTS arena_v77_registration_insert AFTER INSERT ON players
          BEGIN INSERT OR IGNORE INTO arena_v77_registration(player_token,created) VALUES(NEW.token,CAST(strftime('%s','now') AS REAL)); END""")

def safe_history(row):
    r=dict(row)
    return {k:r[k] for k in ('id','game_id','white_name','black_name','result','pgn','control','created','final_fen','white_rating','black_rating','rated') if k in r}

def training_summary(conn, token):
    rows=conn.execute("""SELECT category,COUNT(*) AS attempts,SUM(solved) AS completed,
      SUM(clean) AS clean,COUNT(DISTINCT CASE WHEN solved=1 THEN lesson END) AS unique_solved
      FROM arena_v77_training WHERE player_token=? GROUP BY category""",(token,)).fetchall()
    totals={k:sum(int(r[k] or 0) for r in rows) for k in ('attempts','completed','clean','unique_solved')}
    totals['groups']=[dict(r) for r in rows]
    levels=conn.execute("SELECT level,COUNT(*) AS attempts,SUM(solved) AS completed FROM arena_v77_training WHERE player_token=? GROUP BY level",(token,)).fetchall()
    totals['levels']=[dict(r) for r in levels]
    recent=conn.execute("SELECT clean FROM arena_v77_training WHERE player_token=? ORDER BY created DESC,attempt DESC LIMIT 500",(token,)).fetchall()
    run=best=0
    for r in reversed(recent):
        run=run+1 if r['clean'] else 0;best=max(run,best)
    totals['clean_streak']=run;totals['recent_best_streak']=best
    return totals

def training_record(conn,token,data):
    attempt=data.get('attempt'); lesson=data.get('lesson'); category=data.get('category'); level=data.get('level')
    if not isinstance(attempt,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{12,64}',attempt):return False
    if not isinstance(lesson,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,70}',lesson):return False
    if category not in ('puzzles','tactics','calculation','endgames','openings','repertoire') or level not in ('Beginner','Intermediate','Advanced'): return False
    solved=int(data.get('solved') is True);clean=int(solved and data.get('clean') is True)
    if solved:
        conn.execute("UPDATE arena_v77_training SET solved=1,clean=? WHERE player_token=? AND attempt=? AND lesson=? AND category=? AND solved=0",(clean,token,attempt,lesson,category))
    else:
        conn.execute("""INSERT INTO arena_v77_training(player_token,attempt,lesson,category,level,solved,clean,created)
        VALUES(?,?,?,?,?,0,0,?) ON CONFLICT(player_token,attempt) DO NOTHING""",(token,attempt,lesson,category,level,time.time()))
    return True

def decision(conn,gid,target,decision,note):
    if decision not in ('under_review','dismissed','monitoring','resolved') or not isinstance(note,str) or len(note)>500: return False
    exists=conn.execute('SELECT 1 FROM history WHERE game_id=? AND (white_token=? OR black_token=?)',(gid,target,target)).fetchone()
    if not exists:return False
    now=time.time()
    conn.execute("""INSERT INTO arena_v77_cases(game_id,player_token,decision,note,updated) VALUES(?,?,?,?,?)
      ON CONFLICT(game_id,player_token) DO UPDATE SET decision=excluded.decision,note=excluded.note,updated=excluded.updated""",(gid,target,decision,note,now))
    conn.execute('INSERT INTO arena_v77_case_log(id,game_id,player_token,decision,note,created) VALUES(?,?,?,?,?,?)',(secrets.token_urlsafe(12),gid,target,decision,note,now))
    return True

def h2h(conn,a,b):
    r=conn.execute("""SELECT COUNT(*) AS games,
      SUM(CASE WHEN (white_token=? AND result='1-0') OR (black_token=? AND result='0-1') THEN 1 ELSE 0 END) AS wins,
      SUM(CASE WHEN result='1/2-1/2' THEN 1 ELSE 0 END) AS draws
      FROM history WHERE result IN ('1-0','0-1','1/2-1/2') AND
      ((white_token=? AND black_token=?) OR (white_token=? AND black_token=?))""",(a,a,a,b,b,a)).fetchone()
    g,w,d=(int(r[k] or 0) for k in ('games','wins','draws'))
    return {'games':g,'wins':w,'draws':d,'losses':g-w-d}

def report(conn,gid,reporter,reason):
    if reason not in ('suspected_assistance','other_fair_play'):return False
    r=conn.execute('SELECT white_token,black_token,result FROM history WHERE game_id=? AND (white_token=? OR black_token=?)',(gid,reporter,reporter)).fetchone()
    if not r or r['result'] not in ('1-0','0-1','1/2-1/2'):return False
    target=r['black_token'] if r['white_token']==reporter else r['white_token']
    return conn.execute('INSERT INTO arena_v77_reports(game_id,reporter,target,reason,created) VALUES(?,?,?,?,?) ON CONFLICT(game_id,reporter) DO NOTHING',(gid,reporter,target,reason,time.time())).rowcount==1

def analytics(conn,days):
    days=30 if days==30 else 7
    end=int(time.time()//86400)+1;start=end-days
    counts={}
    # DB aggregation; UTC day boundaries; no client analytics fingerprinting.
    for r in conn.execute("SELECT CAST(FLOOR(created/86400) AS INTEGER) AS day,COUNT(*) AS n FROM history WHERE created>=? GROUP BY CAST(FLOOR(created/86400) AS INTEGER)",(start*86400,)).fetchall():counts[int(r['day'])]=int(r['n'])
    regs={}
    for r in conn.execute("SELECT CAST(FLOOR(created/86400) AS INTEGER) AS day,COUNT(*) AS n FROM arena_v77_registration WHERE created>=? GROUP BY CAST(FLOOR(created/86400) AS INTEGER)",(start*86400,)).fetchall():regs[int(r['day'])]=int(r['n'])
    active=conn.execute("SELECT COUNT(*) AS n FROM (SELECT white_token AS token FROM history WHERE created>=? UNION SELECT black_token AS token FROM history WHERE created>=?) a",(start*86400,start*86400)).fetchone()['n']
    formats=[dict(r) for r in conn.execute('SELECT control,COUNT(*) AS n FROM history WHERE created>=? GROUP BY control ORDER BY COUNT(*) DESC LIMIT 20',(start*86400,)).fetchall()]
    return {'days':[{'date':datetime.fromtimestamp(i*86400,timezone.utc).strftime('%d %b'),'games':counts.get(i,0),'registrations':regs.get(i,0)} for i in range(start,end)],'active':int(active),'formats':formats}

def live_code(conn,gid):
    conn.execute('INSERT INTO arena_v77_live_links(game_id,code,created) VALUES(?,?,?) ON CONFLICT(game_id) DO NOTHING',(gid,secrets.token_urlsafe(18),time.time()))
    return conn.execute('SELECT code FROM arena_v77_live_links WHERE game_id=?',(gid,)).fetchone()['code']
