"""Durable, best-effort Telegram delivery. In-app notices are authoritative."""
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

log = logging.getLogger(__name__)
_start_lock = threading.Lock()
_worker = None
MAX_ATTEMPTS = 8

def schema(c):
    c.execute('CREATE TABLE IF NOT EXISTS arena_moderation_delivery (id TEXT PRIMARY KEY, target TEXT NOT NULL, body TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_at DOUBLE PRECISION NOT NULL, status TEXT NOT NULL)')

def enqueue(c, aid, target, kind, reason, expires):
    if not target or not target.startswith('tg:') or not target[3:].isdigit(): return
    labels={'warning':'Warning','chat_mute':'Chat muted','match_ban':'Matchmaking restricted','account_ban':'Account suspended','reversal':'Moderation action reversed','appeal_response':'Appeal response'}
    body='Chess Arena · '+labels[kind]+'\nCase: '+aid+'\nReason: '+reason
    if expires: body+='\nUntil: '+('Permanent' if expires>=253402300799 else time.strftime('%Y-%m-%d %H:%M UTC',time.gmtime(expires)))
    body+='\nOpen Arena Notices for current restrictions and appeals.'
    c.execute('INSERT INTO arena_moderation_delivery(id,target,body,next_at,status) VALUES(?,?,?,?,?) ON CONFLICT(id) DO NOTHING',(aid,target,body,time.time(),'pending'))

def cancel(c, aid):
    c.execute("UPDATE arena_moderation_delivery SET status='cancelled' WHERE id=? AND status='pending'",(aid,))

def notices_url(url):
    p=urlsplit(url)
    if p.scheme!='https' or not p.hostname or p.username or p.password:raise ValueError('invalid mini app URL')
    return urlunsplit((p.scheme,p.netloc,p.path,urlencode([(k,v) for k,v in parse_qsl(p.query,keep_blank_values=True) if k!='view']+[('view','notices')]),''))

def deliver_once(db,token,url):
    with db() as c:
        # Do not send obsolete restrictions after an outage.
        c.execute("UPDATE arena_moderation_delivery SET status='cancelled' WHERE status='pending' AND id IN (SELECT id FROM arena_staff_actions WHERE reversed<>0 OR (kind IN ('match_ban','account_ban','chat_mute') AND expires<=?))",(time.time(),))
        rows=c.execute("SELECT * FROM arena_moderation_delivery WHERE status='pending' AND next_at<=? ORDER BY next_at LIMIT 10",(time.time(),)).fetchall()
    for r in rows:
        with db() as c:
            claim=c.execute("UPDATE arena_moderation_delivery SET next_at=?,attempts=attempts+1 WHERE id=? AND status='pending' AND next_at<=?",(time.time()+120,r['id'],time.time()))
            if claim.rowcount!=1:continue
        status='pending'; delay=min(3600,30*2**min(r['attempts'],7))
        try:
            payload={'chat_id':int(r['target'][3:]),'text':r['body'],'reply_markup':{'inline_keyboard':[[{'text':'Notices / Submit appeal','web_app':{'url':url}}]]}}
            req=urllib.request.Request('https://api.telegram.org/bot'+token+'/sendMessage',data=json.dumps(payload).encode(),headers={'Content-Type':'application/json'})
            with urllib.request.urlopen(req,timeout=10) as response:
                if json.load(response).get('ok'):status='sent'
        except urllib.error.HTTPError as e:
            if e.code==403:status='permission_required'
            elif e.code==400:
                # A user who has never started the bot often yields "chat not found".
                try:desc=str(json.load(e).get('description','')).lower()
                except Exception:desc=''
                status='permission_required' if 'chat not found' in desc else 'failed'
            elif e.code==429:
                try:delay=max(delay,min(86400,int(json.load(e).get('parameters',{}).get('retry_after',0))))
                except Exception:pass
        except Exception:pass
        if status=='pending' and r['attempts']+1>=MAX_ATTEMPTS:status='failed'
        with db() as c:
            # Reversal can cancel a pending notice while a network request is in flight.
            c.execute("UPDATE arena_moderation_delivery SET status=?,next_at=? WHERE id=? AND status='pending'",(status,time.time()+delay,r['id']))

def deliver(db,token,url):
    while True:
        try:deliver_once(db,token,url)
        except Exception as e:log.warning('Moderation delivery batch unavailable (%s)',type(e).__name__)
        time.sleep(5)

def start(db,token,url):
    global _worker
    if not token:
        log.warning('Moderation Telegram delivery disabled: bot credential unavailable')
        return
    try:url=notices_url(url)
    except ValueError:
        log.warning('Moderation Telegram delivery disabled: invalid Mini App URL')
        return
    with _start_lock:
        if _worker is not None and _worker.is_alive():return
        _worker=threading.Thread(target=deliver,args=(db,token,url),daemon=True,name='moderation-delivery')
        _worker.start()

def retry_after_start(db, telegram_user_id):
    target='tg:'+str(telegram_user_id)
    with db() as c:
        c.execute("""UPDATE arena_moderation_delivery SET status='pending',next_at=?,attempts=0
            WHERE target=? AND status IN ('permission_required','unreachable') AND id IN
            (SELECT id FROM arena_staff_actions WHERE target=? AND reversed=0 AND
             (expires>? OR (kind IN ('reversal','appeal_response','warning') AND created>?)))""",
            (time.time(),target,target,time.time(),time.time()-7*86400))
