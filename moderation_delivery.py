"""Persistent Telegram moderation notifications, independent of gameplay."""
import time, os, json, urllib.request, urllib.error, threading

def schema(c):
    c.execute('CREATE TABLE IF NOT EXISTS arena_moderation_delivery (id TEXT PRIMARY KEY, target TEXT NOT NULL, body TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_at DOUBLE PRECISION NOT NULL, status TEXT NOT NULL)')

def enqueue(c, aid, target, kind, reason, expires):
    if not target or not target.startswith('tg:') or not target[3:].isdigit(): return
    labels={'warning':'Warning','chat_mute':'Chat muted','match_ban':'Matchmaking restricted','reversal':'Restriction reversed','appeal_response':'Appeal response'}
    body='Chess Arena · '+labels[kind]+'\nCase: '+aid+'\n'+reason
    if expires: body+='\nUntil: '+('Permanent' if expires>=253402300799 else time.strftime('%Y-%m-%d %H:%M UTC',time.gmtime(expires)))
    c.execute('INSERT INTO arena_moderation_delivery(id,target,body,next_at,status) VALUES(?,?,?,?,?) ON CONFLICT(id) DO NOTHING',(aid,target,body,time.time(),'pending'))

def deliver(db):
    token=os.getenv('TELEGRAM_BOT_TOKEN',''); url=os.getenv('MINI_APP_URL','')
    if not token or not url.startswith('https://'): return
    while True:
        try:
            with db() as c:
                rows=c.execute("SELECT * FROM arena_moderation_delivery WHERE status='pending' AND next_at<=? ORDER BY next_at LIMIT 10",(time.time(),)).fetchall()
            for r in rows:
                with db() as c:
                    claim=c.execute("UPDATE arena_moderation_delivery SET next_at=?,attempts=attempts+1 WHERE id=? AND status='pending' AND next_at<=?",(time.time()+120,r['id'],time.time()))
                    if claim.rowcount!=1:continue
                status='pending'; delay=min(3600,30*2**min(r['attempts'],7))
                try:
                    payload={'chat_id':int(r['target'][3:]),'text':r['body'],'reply_markup':{'inline_keyboard':[[{'text':'Notices / Submit appeal','web_app':{'url':url+('&' if '?' in url else '?')+'view=notices'}}]]}}
                    req=urllib.request.Request('https://api.telegram.org/bot'+token+'/sendMessage',data=json.dumps(payload).encode(),headers={'Content-Type':'application/json'})
                    with urllib.request.urlopen(req,timeout=10) as response:
                        if json.load(response).get('ok'):status='sent'
                except urllib.error.HTTPError as e:
                    if e.code in (400,403):status='unreachable'
                except Exception:pass
                with db() as c:c.execute('UPDATE arena_moderation_delivery SET status=?,next_at=? WHERE id=?',(status,time.time()+delay,r['id']))
        except Exception:pass
        time.sleep(10)

def start(db):
    threading.Thread(target=deliver,args=(db,),daemon=True,name='moderation-delivery').start()
