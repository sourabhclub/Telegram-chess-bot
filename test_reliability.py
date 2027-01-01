"""Offline tests. Never use the developer's configured database or bot."""
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
import uuid
from urllib.parse import urlencode
from unittest.mock import patch

import chess
import flask_socketio
from game_outbox import GameOutbox

tmp = tempfile.TemporaryDirectory()
with patch.dict(os.environ, DATABASE_URL='', RENDER_EXTERNAL_URL='', TELEGRAM_BOT_TOKEN='',
                CHESS_DB=tmp.name+'/test.sqlite3', ARENA_JOURNAL=tmp.name+'/journal.sqlite3'), \
     patch.object(flask_socketio.SocketIO, 'start_background_task'):
    import server as s
    import bot
    import server_telegram as webhook


class Reliability(unittest.TestCase):
    def setUp(self):
        s.GAMES.clear()
        s.WAITING.clear()
        for gid, snap in list(s.OUTBOX.pending.items()):
            s.OUTBOX.acknowledge(gid, snap)
        with s.db_connect() as c:
            c.execute('DELETE FROM active_games')
        self.worker = patch.object(s.socketio, 'start_background_task')
        self.worker.start()
        self.addCleanup(self.worker.stop)

    def client(self, token, resume=''):
        c = s.socketio.test_client(s.app)
        self.addCleanup(lambda: c.disconnect() if c.is_connected() else None)
        c.emit('register_player', dict(player_token=token, protocol=10, resume_game_id=resume))
        return c

    def match(self):
        self.white, self.black = str(uuid.uuid4()), str(uuid.uuid4())
        self.a, self.b = self.client(self.white), self.client(self.black)
        self.a.emit('find_match', dict(control='5+0', side='white'))
        self.b.emit('find_match', dict(control='5+0', side='black'))
        self.gid, self.game = s.game_for_player(self.white)
        self.assertEqual(self.game['white_token'], self.white)
        return self.game

    def test_journal_replay_and_inflight_supersession(self):
        path = tmp.name+'/replay.sqlite3'
        q = GameOutbox(path)
        q.put('a', {'revision':1})
        q.step(lambda gid, state: q.put(gid, {'revision':2}))
        q.db.close()
        q = GameOutbox(path)
        self.assertEqual(q.pending['a']['revision'], 2)
        q.step(lambda *args: None)
        self.assertFalse(q.pending)
        q.db.close()

    def test_failed_write_does_not_block_other_games(self):
        q = GameOutbox(':memory:')
        q.put('first', {})
        q.put('second', {})
        with self.assertRaises(OSError):
            q.step(lambda *args: self.fail_write())
        q.step(lambda gid, state: self.assertEqual(gid,'second'))
        self.assertEqual(list(q.pending), ['first'])
        q.db.close()

    def fail_write(self):
        raise OSError('simulated storage outage')

    def test_legal_move_stale_revision_and_resume(self):
        g = self.match()
        self.a.emit('make_move', dict(game_id=self.gid, move='e2e4', revision=0))
        self.b.emit('make_move', dict(game_id=self.gid, move='e7e5', revision=0))
        self.assertEqual(s.game_moves(g), ['e4'])
        self.a.disconnect()
        c = self.client(self.white, self.gid)
        restored = next(e['args'][0] for e in c.get_received() if e['name']=='resume_game')
        self.assertEqual(restored['revision'],1)
        self.assertEqual(restored['fen'],g['board'].fen())

    def test_retry_rolls_back_ratings_and_replays_once(self):
        g = self.match()
        self.a.emit('resign')
        with patch.object(s,'v6_rate_completed',side_effect=OSError), self.assertRaises(OSError):
            s.OUTBOX.step(s.persist_pending)
        self.assertFalse(g['saved'])
        self.assertIsNone(s.v71_finished_resume(self.white,self.gid))
        s.OUTBOX.failures.clear()
        s.GAMES.clear()
        s.restore_active_games()
        self.assertEqual(s.GAMES[self.gid]['result'],'0-1')
        s.OUTBOX.step(s.persist_pending)
        s.finish_game(self.gid,g,'0-1')
        self.assertEqual(s.get_player(self.white)['games'],1)
        with s.db_connect() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM history WHERE game_id=?',(self.gid,)).fetchone()[0],1)
            self.assertIsNone(c.execute('SELECT 1 FROM active_games WHERE game_id=?',(self.gid,)).fetchone())

    def test_expired_game_history_is_private(self):
        g = self.match()
        self.a.emit('resign')
        s.OUTBOX.step(s.persist_pending)
        s.evict_finished(time.monotonic()+s.FINISHED_TTL+1)
        self.assertNotIn(self.gid,s.GAMES)
        self.a.emit('resume_saved_match',dict(game_id=self.gid))
        self.assertIn('resume_game',[e['name'] for e in self.a.get_received()])
        other = self.client(str(uuid.uuid4()))
        other.emit('resume_saved_match',dict(game_id=self.gid))
        self.assertNotIn('resume_game',[e['name'] for e in other.get_received()])

    def test_flag_against_bare_king_draws(self):
        g = self.match()
        g.update(board=chess.Board('7k/8/8/8/8/8/4R3/K7 w - - 0 1'),white_time=0)
        self.a.emit('make_move',dict(game_id=self.gid,move='e2e4',revision=0))
        self.assertEqual(g['result'],'1/2-1/2')

    def test_bad_row_does_not_hide_next_game(self):
        with s.db_connect() as c:
            c.execute("INSERT INTO active_games VALUES ('broken','{',0)")
        self.match()
        s.GAMES.clear()
        with self.assertLogs(s.app.logger, level='ERROR'):
            s.restore_active_games()
        self.assertIn(self.gid,s.GAMES)
        self.assertNotIn('broken',s.GAMES)
        self.assertIsNone(s.GAMES[self.gid]['started'])
        s.resume_game_clock(s.GAMES[self.gid])
        self.assertNotIn('_resume_by',s.GAMES[self.gid])

    def test_declined_draw_clears_snapshot(self):
        self.match()
        self.a.emit('draw_offer')
        self.b.emit('draw_response',{'accept':False})
        self.assertIsNone(s.OUTBOX.pending[self.gid]['draw_offer'])

    def test_cancelled_match_not_resurrected(self):
        self.match()
        self.a.emit('make_move',dict(game_id=self.gid,move='e2e4',revision=0))
        self.b.emit('cancel_game',dict(game_id=self.gid))
        s.OUTBOX.step(s.persist_pending)
        s.restore_active_games()
        self.assertNotIn(self.gid,s.GAMES)

    def test_telegram_signature_expiry_and_session_digest(self):
        def signed(age):
            fields={'user':json.dumps({'id':42,'first_name':'Test'}),'auth_date':str(int(time.time()-age))}
            key=hmac.digest(b'WebAppData',b'test-token','sha256')
            fields['hash']=hmac.new(key,'\n'.join(f'{k}={v}' for k,v in sorted(fields.items())).encode(),hashlib.sha256).hexdigest()
            return urlencode(fields)
        with patch.dict(os.environ,TELEGRAM_BOT_TOKEN='test-token',ARENA_DIGEST_ONLY='1'):
            client=s.app.test_client()
            for bad in [signed(3700), signed(0)+'&user=bad']:
                self.assertEqual(client.post('/telegram/auth',json={'initData':bad}).status_code,401)
            response=client.post('/telegram/auth',json={'initData':signed(0)})
            token=response.json['player_token']
        with s.db_connect() as c:
            self.assertIsNone(c.execute('SELECT 1 FROM telegram_sessions WHERE session_token=?',(token,)).fetchone())
        with s.app.test_request_context(headers={'Authorization':'Bearer '+token}):
            self.assertEqual(s.telegram_auth_token(),'tg:42')
        s.V76_AUTH_CACHE.clear()
        self.assertIn('session_ready',[e['name'] for e in self.client(token).get_received()])

    def test_session_migration_and_expiry(self):
        with s.db_connect() as c:
            for key, expires in [('old',0),('live',time.time()+60)]:
                c.execute('INSERT INTO telegram_sessions VALUES (?,?,?)',(key,'tg:1',expires))
        s.maintain_sessions()
        with s.db_connect() as c:
            rows=c.execute("SELECT session_token FROM telegram_sessions WHERE player_token='tg:1'").fetchall()
        self.assertEqual([row[0] for row in rows],['live'])

    def test_inline_ownership_and_duplicate_delivery(self):
        gid=s.create_telegram_invite_for_user(93,anonymous_inline=True)
        self.assertFalse(bot.remember_card(gid,'inline',94,'S'))
        self.assertTrue(bot.remember_card(gid,'inline',93,'S'))
        self.assertFalse(bot.remember_card(gid,'inline',93,'S'))
        self.assertIn(gid,[r['invite_id'] for r in bot.pending_cards()])

    def test_webhook_rejects_unsigned_request(self):
        with patch.object(webhook,'WEBHOOK_SECRET','a'*32):
            self.assertEqual(s.app.test_client().post('/telegram/webhook',json={'update_id':1}).status_code,403)

    def test_swiss_avoids_greedy_repeat(self):
        from arena_tournaments import swiss_pairs
        seen={frozenset('cd')}
        pairs=swiss_pairs(list('abcd'),seen)
        self.assertEqual(len(pairs),2)
        self.assertTrue(all(frozenset(pair) not in seen for pair in pairs))

    def test_challenge_photo_fallback_reuses_invite(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        message=SimpleNamespace(reply_photo=AsyncMock(side_effect=bot.BadRequest('image unavailable')),
                                reply_text=AsyncMock())
        user=SimpleNamespace(id=80,username=None,first_name='Player',last_name='')
        asyncio.run(bot.send_challenge(SimpleNamespace(effective_user=user,effective_message=message),'Caption'))
        self.assertIs(message.reply_photo.await_args.kwargs['reply_markup'],
                      message.reply_text.await_args.kwargs['reply_markup'])

    def test_checkmate_and_pgn(self):
        g=self.match()
        for i,move in enumerate(['f2f3','e7e5','g2g4','d8h4']):
            (self.a,self.b)[i%2].emit('make_move',dict(game_id=self.gid,move=move,revision=i))
        self.assertEqual(g['result'],'0-1')
        self.assertEqual(s.game_moves(g)[-1],'Qh4#')
        s.OUTBOX.step(s.persist_pending)
        self.assertEqual(s.v71_finished_resume(self.white,self.gid)['moves'],s.game_moves(g))

    def test_threefold_repetition(self):
        g=self.match()
        for i,move in enumerate(['g1f3','g8f6','f3g1','f6g8']*2):
            (self.a,self.b)[i%2].emit('make_move',dict(game_id=self.gid,move=move,revision=i))
        self.assertEqual(g['result'],'1/2-1/2')
        self.assertEqual(g['termination'],'Threefold repetition')

    def test_inline_challenge_ready_reconnect_and_replay(self):
        invite=s.create_telegram_invite_for_user(101,anonymous_inline=True)
        def telegram_client(uid):
            token='ts:'+s.secrets.token_urlsafe(32)
            s.ensure_telegram_player(uid)
            with s.db_connect() as c:
                c.execute('INSERT INTO telegram_sessions VALUES (?,?,?)',
                          (s.session_digest(token),'tg:'+str(uid),time.time()+600))
            return self.client(token)
        owner=telegram_client(101)
        guest=telegram_client(102)
        def action(c, name):
            return c.emit('challenge_action',dict(invite_id=invite,action=name,control='5+0'),callback=True)
        self.assertEqual(action(owner,'settings')['status'],200)
        self.assertEqual(action(guest,'settings')['status'],409)
        self.assertEqual(s.invite_row(invite)['owner_ready'],1)
        self.assertEqual(action(guest,'ready')['status'],200)
        gid=s.invite_row(invite)['game_id']
        self.assertIn(gid,s.GAMES)
        guest.disconnect()
        guest=telegram_client(102)
        guest.emit('join_private_invite',dict(invite_id=invite))
        self.assertIn('resume_game',[e['name'] for e in guest.get_received()])
        self.assertEqual(len(s.GAMES),1)
        guest.emit('resign')
        s.OUTBOX.step(s.persist_pending)
        self.assertEqual(s.invite_row(invite)['status'],'finished')
        s.GAMES.clear()
        s.restore_private_games()
        self.assertNotIn(gid,s.GAMES)
        owner.emit('join_private_invite',dict(invite_id=invite))
        self.assertIn('v77_link_replay',[e['name'] for e in owner.get_received()])

    def test_restart_pauses_until_player_rejoins(self):
        g=self.match()
        self.a.disconnect()
        self.b.disconnect()
        s.GAMES.clear()
        s.restore_active_games()
        g=s.GAMES[self.gid]
        with patch('server.time.monotonic',return_value=time.monotonic()+3600):
            s.timer_tick(time.monotonic()+30)
        self.assertIsNone(g['started'])
        self.assertIsNone(g['result'])
        self.client(self.white,self.gid)
        self.assertIsNotNone(g['started'])
        g['white_time']=0
        s.timer_tick(time.monotonic()+30)
        self.assertEqual(g['result'],'0-1')
        self.assertEqual(g['termination'],'Time expired')

    def test_timer_draw_matches_move_handler(self):
        g=self.match()
        g.update(board=chess.Board('7k/8/8/8/8/8/4R3/K7 w - - 0 1'),white_time=0)
        s.timer_tick(time.monotonic()+30)
        self.assertEqual(g['result'],'1/2-1/2')

    def test_rollback_and_mixed_session_formats(self):
        with patch.dict(os.environ, ARENA_DIGEST_ONLY='0'):
            raw='ts:'+s.secrets.token_urlsafe(32)
            self.assertEqual(s.session_storage_key(raw),raw)
        digest_token='ts:'+s.secrets.token_urlsafe(32)
        s.ensure_telegram_player(120)
        with s.db_connect() as c:
            for key in (raw,s.session_digest(digest_token)):
                c.execute('INSERT INTO telegram_sessions VALUES (?,?,?)',(key,'tg:120',time.time()+300))
        s.maintain_sessions()
        with s.db_connect() as c:
            self.assertEqual(c.execute('SELECT player_token FROM telegram_sessions WHERE session_token=?',(raw,)).fetchone()[0],'tg:120')
        for token in (raw,digest_token):
            with s.app.test_request_context(headers={'Authorization':'Bearer '+token}):
                self.assertEqual(s.telegram_auth_token(),'tg:120')
            client=self.client(token)
            self.assertIn('session_ready',[e['name'] for e in client.get_received()])
            client.disconnect()

    def test_malformed_journal_isolation(self):
        path=tmp.name+'/badrows.sqlite3'
        q=GameOutbox(path)
        for gid,value in [('bad','{'),('bad2','[]'),('bad3','{"revision":"x"}')]:
            q.db.execute('INSERT INTO pending VALUES(?,?)',(gid,value))
        q.put('ok',{'revision':2})
        q.db.close()
        q=GameOutbox(path)
        self.assertEqual(list(q.pending),['ok'])
        self.assertEqual(q.status()['quarantined'],3)
        self.assertEqual(q.db.execute('SELECT count(*) FROM quarantine').fetchone()[0],3)
        q.db.close()

    def test_hot_game_yields_after_inflight_replacement(self):
        q=GameOutbox()
        for gid in ('hot','other','third'):
            q.put(gid,{'revision':1})
        served=[]
        def persist(gid,snapshot):
            served.append(gid)
            if gid=='hot':
                q.put(gid,{'revision':snapshot['revision']+1})
        for _ in range(4):
            q.step(persist)
        self.assertEqual(served,['hot','other','third','hot'])

    def test_older_journal_cannot_overwrite_newer_position(self):
        game=self.match()
        old=s.active_game_snapshot(game)
        self.a.emit('make_move',dict(game_id=self.gid,move='e2e4',revision=0))
        s.OUTBOX.step(s.persist_pending)
        s.OUTBOX.put(self.gid,old)
        s.GAMES.clear()
        s.restore_active_games()
        self.assertEqual(s.game_moves(s.GAMES[self.gid]),['e4'])
        self.assertNotIn(self.gid,s.OUTBOX.pending)

    def test_bad_candidate_falls_back_to_database(self):
        game=self.match()
        candidate=dict(s.active_game_snapshot(game),moves=['e2e6'],revision=1)
        s.OUTBOX.put(self.gid,candidate)
        s.GAMES.clear()
        s.restore_active_games()
        self.assertEqual(s.game_moves(s.GAMES[self.gid]),[])
        self.assertNotIn(self.gid,s.OUTBOX.pending)

    def test_newer_journal_can_recover_takeback(self):
        game=self.match()
        old=s.active_game_snapshot(game)
        self.a.emit('make_move',dict(game_id=self.gid,move='e2e4',revision=0))
        s.OUTBOX.step(s.persist_pending)
        s.OUTBOX.put(self.gid,dict(old,revision=2,state_seq=2))
        s.GAMES.clear()
        s.restore_active_games()
        self.assertEqual(s.GAMES[self.gid]['revision'],2)
        self.assertEqual(s.game_moves(s.GAMES[self.gid]),[])

    def test_failed_remote_write_keeps_board_and_result_unpublished(self):
        game=self.match()
        self.a.get_received()
        with patch.object(s,'USE_POSTGRES',True), patch.object(s,'db_connect',side_effect=OSError), patch.object(s,'persist_game_snapshot',side_effect=OSError):
            self.a.emit('make_move',dict(game_id=self.gid,move='e2e4',revision=0))
            self.a.emit('resign')
        self.assertEqual(game['revision'],0)
        self.assertFalse(game.get('result'))
        self.assertNotIn('_saving',game)
        self.assertFalse({'game_state','game_finished','action_confirmed'} & {e['name'] for e in self.a.get_received()})

    def test_remote_write_releases_lock_and_hides_uncommitted_move(self):
        import threading
        game=self.match()
        observed=[]
        def slow_write(gid,snapshot):
            def reader():
                with s.STATE_LOCK:
                    observed.append((s.GAMES[gid]['revision'],snapshot['revision']))
            thread=threading.Thread(target=reader)
            thread.start()
            thread.join(timeout=1)
            if thread.is_alive():
                raise AssertionError('Other matches blocked by database write')
        with patch.object(s,'USE_POSTGRES',True), patch.object(s,'persist_game_snapshot',side_effect=slow_write), patch.object(s,'db_connect',side_effect=OSError):
            self.a.emit('make_move',dict(game_id=self.gid,move='e2e4',revision=0))
        self.assertEqual(observed,[(0,1)])
        self.assertEqual(game['revision'],1)

    def test_simultaneous_isolation_and_resume(self):
        self.match()
        other=self.client(str(uuid.uuid4()))
        self.a.emit('find_match',dict(additional=True,control='5+0',side='white'))
        other.emit('find_match',dict(control='5+0',side='black'))
        self.assertEqual(len(s.player_boards(self.white)),2)
        second=next(k for k in s.GAMES if k!=self.gid)
        self.a.emit('resign')
        self.assertEqual(len(s.player_boards(self.white)),2)
        self.assertFalse(self.b.emit('select_board',dict(game_id=second),callback=True)['ok'])
        self.a.emit('make_move',dict(game_id=second,move='e2e4',revision=0))
        self.assertEqual(s.GAMES[second]['revision'],1)
        self.assertEqual(s.GAMES[self.gid]['revision'],0)
        other.emit('draw_offer',dict(game_id=second))
        self.a.disconnect()
        a=self.client(self.white,second)
        resumed=next(e['args'][0] for e in a.get_received() if e['name']=='resume_game')
        self.assertEqual(resumed['game_id'],second)
        self.assertEqual(resumed['draw_state'],'received')
        self.assertFalse(a.emit('arena_link_probe',dict(game_id=second,revision=resumed['revision']),callback=True)['refresh'])
        self.assertTrue(a.emit('arena_link_probe',dict(game_id='gone'),callback=True)['missing'])
        a.emit('resign',dict(game_id=second))
        self.assertEqual(s.game_for_player(self.white)[0],self.gid)

    @patch.dict(os.environ,INVITE_KEY='x'*32)
    def test_gateway_launch_first_retry_and_expiry(self):
        import base64
        ticket='gw_9mMJ6BiAXl7GWOtU_1700000000_A4yNtp3oqoz5odmBZKroIQ'
        gid=ticket[3:19]
        client=s.app.test_client()
        body=json.dumps(dict(ticket=ticket,inline_id='telegram-message')).encode()
        sig=base64.urlsafe_b64encode(hmac.digest(b'x'*32,b'sync/'+body,'sha256')).decode().rstrip('=')
        def sync(signature):
            return client.post('/telegram/gateway-sync',data=body,content_type='application/json',
                               headers={'X-Arena-Signature':signature}).status_code
        with patch.object(bot,'wake_card_worker'),patch('time.time',return_value=1700000001):
            self.assertEqual(sync('wrong'),403)
            with self.assertRaises(ValueError):
                s.inline_gateway.verify(ticket[:-1]+'z')
            with patch.object(s,'_telegram_user_from_init_data',return_value={'id':882}):
                launch=client.post('/telegram/auth',json={'invite_id':gid,'gateway_ticket':ticket})
                self.assertEqual(launch.json['invite_state']['invite_id'],gid)
            self.assertFalse(launch.json['invite_state']['can_configure'])
            self.assertEqual(sync(sig),200)
            proof=s.inline_gateway.creator_marker(gid,'tg:882')[3:]
            body=json.dumps(dict(ticket=ticket,inline_id='telegram-message',legacy_proof=proof)).encode()
            sig=base64.urlsafe_b64encode(hmac.digest(b'x'*32,b'sync/'+body,'sha256')).decode().rstrip('=')
            self.assertEqual(sync(sig),200)
            self.assertEqual(sync(sig),200)
            self.assertEqual(s.invite_row(gid)['inline_sender_token'],'g2:'+proof)
            with s.db_connect() as c:
                self.assertEqual(c.execute('SELECT COUNT(*) FROM arena_v77_inline WHERE invite_id=?',(gid,)).fetchone()[0],1)
        self.assertEqual(sync(sig),410)

    def test_analysis_link_scope_and_revocation(self):
        self.match()
        data=dict(game_id=self.gid)
        self.a.emit('make_move',dict(**data,move='e2e4',revision=0))
        self.a.emit('resign',data)
        s.OUTBOX.step(s.persist_pending)
        self.assertFalse(self.a.emit('analysis_link',data,callback=True)['ok'])
        with s.db_connect() as c:
            c.execute('INSERT INTO arena_shared_review(game_id,owner,name,total,progress,records,updated) VALUES(?,?,?,?,?,?,?)',
                      (self.gid,self.white,'Tester',1,100,'[["e2e4"]]',time.time()))
        self.assertFalse(self.client(str(uuid.uuid4())).emit('analysis_link',data,callback=True)['ok'])
        code=self.a.emit('analysis_link',data,callback=True)['code']
        path='/telegram/analysis/'+code
        response=s.app.test_client().get(path)
        self.assertEqual(response.json['report']['records'],[['e2e4']])
        self.assertNotIn(self.white,response.get_data(as_text=True))
        self.assertNotIn('game_id',response.json)
        self.a.emit('analysis_link',dict(**data,revoke=True),callback=True)
        self.assertEqual(s.app.test_client().get(path).status_code,404)

    def test_rank_profiles_hide_identity_and_recheck_rank(self):
        self.match()
        with s.db_connect() as c:
            c.execute("INSERT INTO arena_category_ratings(player_token,category,games,rating) VALUES(?, 'Blitz', 5, 3100)",
                      (self.white,))
        row=self.b.emit('v10_leaderboard',dict(category='Blitz'),callback=True)['rows'][0]
        query=dict(category='Blitz',name=row['name'],rank=row['rank'])
        public=self.b.emit('v71_profile',query,callback=True)
        self.assertTrue(public['ok'])
        self.assertEqual(public['training'],{})
        self.assertNotIn(self.white,json.dumps(public))
        query['name']='stale'
        self.assertFalse(self.b.emit('v71_profile',query,callback=True)['ok'])

    def test_gateway_config_requires_distinct_secrets_and_https(self):
        with patch.dict(os.environ,INVITE_KEY='i'*32),patch.multiple(webhook,
                EDGE_SECRET='e'*32,WEBHOOK_SECRET='w'*32,BOT_TOKEN='test',
                PUBLIC_BASE_URL='https://origin.invalid',GATEWAY='https://edge.invalid'):
            self.assertTrue(webhook._valid_configuration())
            with patch.object(webhook,'EDGE_SECRET','w'*32):
                self.assertFalse(webhook._valid_configuration())
            with patch.object(webhook,'GATEWAY','http://edge.invalid'):
                self.assertFalse(webhook._valid_configuration())
            with patch.object(webhook,'GATEWAY',''):
                self.assertTrue(webhook._valid_configuration())

    @patch.dict(os.environ,INVITE_KEY='x'*32)
    @patch('time.time',return_value=1700000001)
    def test_gateway_creator_only_and_concurrent_opponents(self, now):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        ticket='g2_SUQJhXZqQGWJ_-EP_1700000000_DmkM2hqr4h0Z-jYbS41zrw_8MvBhqClNKEV9rrfSiXPOw'
        gid=ticket[3:19]
        with self.assertRaises(ValueError):
            s.inline_gateway.verify(ticket[:-22]+s.inline_gateway.creator_marker(gid,'tg:883')[3:])

        def launch(uid):
            with patch.object(s,'_telegram_user_from_init_data',return_value={'id':uid}):
                return s.app.test_client().post('/telegram/auth',json={
                    'gateway_ticket':ticket,'invite_id':gid,'sender_id':882}).json

        def request(user,action):
            return s.app.test_client().post('/telegram/invites/'+gid+'/'+action,
                headers={'Authorization':'Bearer '+user['player_token']},
                json={'control':'5+0','side':'white','owner_token':'tg:882'})

        guest=launch(883)
        self.assertFalse(guest['invite_state']['can_configure'])
        self.assertIsNone(guest['invite_state']['owner_username'])
        self.assertEqual(request(guest,'settings').status_code,403)
        attacker=self.client(guest['player_token'])
        forged=dict(invite_id=gid,action='settings',control='1+0',sender_id=882)
        self.assertEqual(attacker.emit('challenge_action',forged,callback=True)['status'],403)
        self.assertEqual(self.client(str(uuid.uuid4())).emit('challenge_action',forged,callback=True)['status'],403)
        self.assertIsNone(s.invite_row(gid)['settings_json'])
        owner=launch(882)
        self.assertTrue(owner['invite_state']['can_configure'])
        self.assertEqual(request(owner,'settings').status_code,200)
        with s.db_connect() as conn:
            s.inline_gateway.materialize(conn,ticket,'late-card')
        second=launch(884)
        self.assertIsNone(s.invite_row(gid)['opponent_token'])
        barrier=Barrier(2)
        def join(user):
            barrier.wait(timeout=5)
            return request(user,'ready').status_code
        with ThreadPoolExecutor(2) as pool:
            results=list(pool.map(join,[guest,second]))
        self.assertCountEqual(results,[200,403])
        row=s.invite_row(gid)
        self.assertEqual(row['owner_token'],'tg:882')
        self.assertEqual(row['settings_setter'],'tg:882')
        self.assertEqual(row['opponent_token'],['tg:883','tg:884'][results.index(200)])
        self.assertTrue(row['owner_ready'] and row['opponent_ready'])
