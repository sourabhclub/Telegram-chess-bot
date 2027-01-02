"""Local SQLite/mocked Telegram tests exercising actual extracted server handlers.
No Telegram requests, live accounts, or production database are used."""
import ast
import io
import json
import secrets
import sqlite3
import threading
import time
import unittest
from pathlib import Path
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
import moderation_delivery as md
import staff_permissions as sp

ROOT=Path(__file__).resolve().parents[1]
class ModerationTest(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.db.row_factory=sqlite3.Row
        self.db.execute('CREATE TABLE players(token TEXT PRIMARY KEY,username TEXT,rating INTEGER)')
        self.db.executemany('INSERT INTO players VALUES(?,?,1200)',[(x,x) for x in ('tg:1','tg:2','tg:3','tg:4','tg:5','guest')])
        self.db.execute('CREATE TABLE arena_ai_appeal(action_id TEXT PRIMARY KEY,player TEXT,message TEXT,created REAL,response TEXT,reviewer TEXT,resolved REAL)')
        self.req=SimpleNamespace(sid='s')
        self.events=[]
        self.ns=dict(sp=sp,threading=threading,time=time,secrets=secrets,db_connect=lambda:self.db,STATE_LOCK=threading.RLock(),nullcontext=nullcontext,request=self.req,SID_TOKENS={'s':'tg:1'},SESSIONS={'tg:2':'p'},WAITING={'tg:2':{}},LOBBY={},v71_is_owner=lambda t:t=='tg:1',v77_code_token=lambda c,t:t if t in ('tg:1','tg:2','tg:3','tg:4','tg:5','guest') else None,socketio=SimpleNamespace(emit=lambda *a,**k:self.events.append((a,k))))
        wanted={'staff_schema','staff_role','staff_allowed','staff_has','staff_restricted','staff_account_blocked','staff_account_event_allowed','staff_account_invalidate','staff_log','staff_can_reverse','staff_public_action','arena_staff'}
        nodes=[]
        for n in ast.parse((ROOT/'server.py').read_text()).body:
            if isinstance(n,ast.FunctionDef) and n.name in wanted:
                n.decorator_list=[];nodes.append(n)
            elif isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id in ('STAFF_ACCOUNT_CACHE','STAFF_ACCOUNT_CACHE_LOCK','STAFF_ACCOUNT_GENERATION') for t in n.targets):nodes.append(n)
        exec(compile(ast.Module(body=nodes,type_ignores=[]),'server.py','exec'),self.ns)
        self.ns['staff_schema'](self.db)
        self.db.executemany('INSERT INTO arena_staff_roles VALUES(?,?,0)',[('tg:3','moderator'),('tg:4','admin')])
        self.db.commit()
    def tearDown(self):self.db.close()
    def actor(self,t):self.ns['SID_TOKENS']['s']=t
    def call(self,action,**data):return self.ns['arena_staff']({'action':action,**data})
    def ban(self,kind='account_ban',target='tg:2',minutes=30):
        return self.call('discipline',code=target,kind=kind,reason='Test reason',minutes=minutes)
    def actions(self):
        return self.db.execute('SELECT * FROM arena_staff_actions ORDER BY created').fetchall()
    def test_temp_account_and_cache_invalidation(self):
        self.assertFalse(self.ns['staff_account_blocked']('tg:2'))
        self.assertTrue(self.ban()['ok'])
        self.assertTrue(self.ns['staff_account_blocked']('tg:2'))
        self.assertTrue(self.ns['staff_restricted'](['tg:2'],'match_ban'))
        self.assertTrue(self.ns['staff_restricted'](['tg:2'],'chat_mute'))
        self.assertNotIn('tg:2',self.ns['WAITING'])
        self.assertTrue(self.call('reverse',id=self.actions()[0]['id'],reason='Review completed')['ok'])
        self.assertFalse(self.ns['staff_account_blocked']('tg:2'))
    def test_permanent_distinction(self):
        self.assertTrue(self.ban('permanent_ban')['ok'])
        self.assertEqual(self.actions()[0]['kind'],'match_ban')
        self.assertFalse(self.ns['staff_account_blocked']('tg:2'))
        self.assertTrue(self.ban('permanent_account_ban')['ok'])
        self.assertEqual(self.actions()[1]['expires'],253402300799)
        self.assertEqual(self.actions()[1]['kind'],'account_ban')
    def test_permissions_and_hierarchy(self):
        self.actor('tg:3')
        self.assertFalse(self.ban('permanent_account_ban')['ok'])
        self.assertFalse(self.ban(target='tg:1')['ok'])
        self.assertFalse(self.ban(target='tg:4')['ok'])
        self.assertFalse(self.ban(target='tg:3')['ok'])
        self.assertFalse(self.ban(minutes=1)['ok'])
        self.assertTrue(self.ban()['ok'])
        self.assertFalse(self.call('reverse',id=self.actions()[0]['id'],reason='reason')['ok'])
        self.actor('tg:4')
        self.assertTrue(self.call('reverse',id=self.actions()[0]['id'],reason='reason')['ok'])
    def test_permission_revocation(self):
        sp.replace(self.db,'tg:3','moderator',['players','permanent_ban'])
        self.actor('tg:3')
        self.assertTrue(self.ban('permanent_account_ban')['ok'])
        sp.replace(self.db,'tg:3','moderator',['players'])
        self.assertFalse(self.ban('permanent_account_ban')['ok'])
        self.assertFalse(self.ban()['ok'])
    def test_appeal_only_own_active_and_resolution(self):
        self.assertTrue(self.ban()['ok'])
        aid=self.actions()[0]['id']
        self.actor('tg:5');self.assertFalse(self.call('ai_appeal',id=aid,message='Not my sanction')['ok'])
        self.actor('tg:2');self.assertTrue(self.call('ai_appeal',id=aid,message='Please review this ban')['ok'])
        self.assertTrue(self.call('ai_appeal',id=aid,message='Please review again')['ok'])
        self.assertEqual(len(self.call('ai_own_appeals')['appeals']),1)
        self.actor('tg:3');self.assertFalse(self.call('ai_respond',id=aid,message='Denied',resolve=True)['ok'])
        self.actor('tg:1');self.assertTrue(self.call('ai_respond',id=aid,message='Review completed',resolve=True)['ok'])
        self.assertEqual(self.actions()[-1]['kind'],'appeal_response')
        self.assertTrue(self.call('reverse',id=aid,reason='Review completed')['ok'])
        self.actor('tg:2');self.assertFalse(self.call('ai_appeal',id=aid,message='Please review again')['ok'])
    def test_active_notices_even_outside_history_limit(self):
        self.ban('permanent_account_ban');aid=self.actions()[0]['id']
        for _ in range(31):self.ban('warning')
        self.assertEqual(self.call('player_actions',code='tg:2')['active_restrictions'][0]['id'],aid)
        self.actor('tg:2');data=self.call('session')
        self.assertEqual(data['account_ban']['id'],aid)
        self.assertIn(aid,[n['id'] for n in data['notices']])
    def test_direct_unban_and_delivery_status(self):
        self.ban();aid=self.actions()[0]['id']
        r=self.call('player_actions',code='tg:2')['active_restrictions'][0]
        self.assertEqual(r['delivery_status'],'pending')
        self.assertNotIn('target',r)
        self.assertTrue(self.call('reverse',id=aid,reason='Review done')['ok'])
        self.assertFalse(self.call('reverse',id=aid,reason='Review done')['ok'])
        self.assertEqual(self.db.execute('SELECT status FROM arena_moderation_delivery WHERE id=?',(aid,)).fetchone()['status'],'cancelled')
        self.assertEqual(self.actions()[-1]['kind'],'reversal')
    def test_account_event_allowlist(self):
        fn=self.ns['staff_account_event_allowed']
        for action in ('session','notices','ai_appeal','ai_own_appeals'):self.assertTrue(fn('arena_staff',({'action':action},)))
        for action in ('discipline','reverse','permissions_set','logs','ai_respond'):self.assertFalse(fn('arena_staff',({'action':action},)))
        for event in ('find_match','game_chat','arena_review','v84_tournament','v7_invite_create','challenge_action'):self.assertFalse(fn(event,({},)))
        self.assertTrue(fn('make_move',({},)))
    def test_expired_and_separate_chat_mute(self):
        self.ban('chat_mute')
        self.assertTrue(self.ns['staff_restricted'](['tg:2'],'chat_mute'))
        self.assertFalse(self.ns['staff_restricted'](['tg:2']))
        self.ban()
        self.db.execute('UPDATE arena_staff_actions SET expires=? WHERE kind=?',(time.time()-1,'account_ban'))
        self.assertFalse(self.ns['staff_account_blocked']('tg:2'))
        self.assertFalse(self.ns['staff_restricted'](['tg:2']))
    def test_guest_notices_in_app_only(self):
        self.assertTrue(self.ban(target='guest')['ok'])
        self.assertEqual(self.call('player_actions',code='guest')['active_restrictions'][0]['delivery_status'],'not_applicable')
    def delivery(self,code=None,desc='',retry=0):
        if code:
            error=HTTPError('https://api.telegram.org',code,'test',{},io.BytesIO(json.dumps({'description':desc,'parameters':{'retry_after':retry}}).encode()))
            cm=patch.object(md.urllib.request,'urlopen',side_effect=error)
        else:
            cm=patch.object(md.urllib.request,'urlopen',return_value=io.BytesIO(b'{"ok":true}'))
        with cm as mock:md.deliver_once(lambda:self.db,'fake-token','https://example.com/?view=notices')
        return mock
    def test_send_payload_and_sent(self):
        self.ban('permanent_account_ban');m=self.delivery()
        data=json.loads(m.call_args.args[0].data)
        self.assertEqual(data['chat_id'],2);self.assertIn('Permanent',data['text']);self.assertIn('Test reason',data['text'])
        self.assertEqual(self.db.execute('SELECT status FROM arena_moderation_delivery').fetchone()['status'],'sent')
        self.assertEqual(self.delivery().call_count,0)
    def test_permission_block_and_start_retry(self):
        self.ban();self.delivery(403)
        self.assertEqual(self.db.execute('SELECT status FROM arena_moderation_delivery').fetchone()['status'],'permission_required')
        md.retry_after_start(lambda:self.db,2);self.delivery()
        self.assertEqual(self.db.execute('SELECT status FROM arena_moderation_delivery').fetchone()['status'],'sent')
    def test_chat_not_found_and_invalid_parameters(self):
        self.ban();self.delivery(400,'Bad Request: chat not found')
        self.assertEqual(self.db.execute('SELECT status FROM arena_moderation_delivery').fetchone()['status'],'permission_required')
        self.ban('warning');self.delivery(400,'Bad Request: invalid payload')
        self.assertEqual(self.db.execute('SELECT status FROM arena_moderation_delivery ORDER BY rowid DESC').fetchone()['status'],'failed')
    def test_429_and_exhausted_retry(self):
        self.ban();self.delivery(429,retry=180)
        row=self.db.execute('SELECT * FROM arena_moderation_delivery').fetchone()
        self.assertEqual(row['status'],'pending');self.assertGreater(row['next_at'],time.time()+170)
        self.db.execute('UPDATE arena_moderation_delivery SET attempts=7,next_at=0')
        self.delivery(500);self.assertEqual(self.db.execute('SELECT status FROM arena_moderation_delivery').fetchone()['status'],'failed')
    def test_notices_url(self):
        self.assertEqual(md.notices_url('https://example.com/?x=1&view=old#ignored'),'https://example.com/?x=1&view=notices')
        with self.assertRaises(ValueError):md.notices_url('http://example.com')
    def test_socket_guard_blocks_authenticated_suspended_account(self):
        from functools import wraps
        from inspect import signature
        self.ban()
        fn=next(n for n in ast.parse((ROOT/'server.py').read_text()).body if isinstance(n,ast.FunctionDef) and n.name=='secure_event')
        invoked=[]
        actor='tg:2'
        ns=dict(self.ns,wraps=wraps,signature=signature,SID_TOKENS={'s':actor},SESSIONS={actor:'s'},SID_EXPIRES={'s':time.time()+3600},rate_allowed=lambda *a:True,_peer=lambda:'local',EVENT_LIMITS={},socket_payload_valid=lambda *a:True,emit=lambda *a:None,SOCKET_READ_SLOTS=threading.BoundedSemaphore(1),socketio=SimpleNamespace(on=lambda e:lambda f:f),GameWriteError=RuntimeError)
        exec(compile(ast.Module(body=[fn],type_ignores=[]),'server.py','exec'),ns)
        def target(data):invoked.append(data);return {'ok':True}
        call=ns['secure_event']('find_match')(target)
        self.assertFalse(call({})['ok']);self.assertEqual(invoked,[])
        appeal=ns['secure_event']('arena_staff')(target)
        self.assertTrue(appeal({'action':'ai_appeal'})['ok'])
        self.assertFalse(appeal({'action':'discipline'})['ok'])
        self.call('reverse',id=self.actions()[0]['id'],reason='Test reversal')
        self.assertTrue(call({})['ok'])
    def test_expired_pending_delivery_is_cancelled(self):
        self.ban()
        self.db.execute("UPDATE arena_staff_actions SET expires=0")
        self.assertEqual(self.delivery().call_count,0)
        self.assertEqual(self.db.execute('SELECT status FROM arena_moderation_delivery').fetchone()['status'],'cancelled')
    def test_production_launcher_starts_delivery(self):
        tree=ast.parse((ROOT/'server_telegram.py').read_text())
        fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='start_telegram')
        self.assertTrue(any(isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=='start' and len(n.args)==3 for n in ast.walk(fn)))
        self.assertIn('start_telegram()', (ROOT/'arena_web.py').read_text())

if __name__=='__main__':unittest.main()
