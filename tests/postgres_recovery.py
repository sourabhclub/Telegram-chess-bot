"""Cold-start tests with a disposable PostgreSQL cluster. Requires initdb and pg_ctl."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def cluster_test():
    with tempfile.TemporaryDirectory() as directory:
        data = directory + '/pg'
        subprocess.run(['initdb','-D',data,'-A','trust','-U','arena','--encoding=UTF8','--locale=C'],check=True)
        ctl = ['pg_ctl','-D',data]
        # Only a private Unix socket is exposed. Never touch an inherited database.
        subprocess.run(ctl+['-o',f"-k {directory} -h ''",'-l',directory+'/pg.log','start'],check=True)
        try:
            for phase in ('move', 'finish', 'recover', 'verify', 'private'):
                env = dict(os.environ, DATABASE_URL=f'postgresql://arena@/postgres?host={directory}',
                           ARENA_JOURNAL=directory+'/unavailable/path', TELEGRAM_BOT_TOKEN='',
                           RENDER_EXTERNAL_URL='https://test.onrender.com', ARENA_FAIRPLAY_ENABLED='0')
                subprocess.run([sys.executable, __file__, phase], cwd=ROOT, env=env, check=True)
        finally:
            subprocess.run(ctl+['stop'],check=True)


def check(phase):
    sys.path.insert(0,str(ROOT))
    # Simulate losing the process before background rating writes run.
    with patch('flask_socketio.SocketIO.start_background_task'):
        import server as s
        assert s.OUTBOX.db is None
        white='ff433998-4266-4671-89b7-e74f55778cab'
        black='ecc7bf79-f9d0-4943-abb4-affe86d897d3'

        def client(key):
            player=s.socketio.test_client(s.app)
            player.emit('register_player',{'player_token':key,'protocol':10})
            return player

        if phase=='move':
            a,b=client(white),client(black)
            a.emit('find_match',dict(side='white',control='5+0'))
            b.emit('find_match',dict(side='black',control='5+0'))
            gid,game=s.game_for_player(white)
            a.emit('make_move',dict(game_id=gid,revision=0,move='e2e4'))
            assert game['revision']==1
            assert not s.OUTBOX.pending
        elif phase=='finish':
            gid,game=s.game_for_player(white)
            assert game['started'] is None and s.game_moves(game)==['e4']
            stale=s.active_game_snapshot(game)
            a,b=client(white),client(black)
            a.emit('draw_offer')
            b.emit('draw_response',{'accept':False})
            assert game['state_seq']==3
            try:
                s.persist_game_snapshot(gid,stale)
            except RuntimeError:
                pass
            else:
                raise AssertionError('Stale write accepted')
            b.emit('resign')
            assert s.OUTBOX.pending[gid]['result']=='1-0'
            assert s.v71_finished_resume(white,gid) is None
        elif phase=='recover':
            gid,game=next(iter(s.GAMES.items()))
            assert game['result']=='1-0' and game['revision']==1
            assert s.OUTBOX.step(s.persist_pending)
            assert s.v71_finished_resume(white,gid)['moves']==['e4']
        elif phase=='verify':
            assert not s.GAMES and not s.OUTBOX.pending
            assert s.get_player(white)['games']==s.get_player(black)['games']==1
            with s.db_connect() as conn:
                assert len(conn.execute('SELECT 1 FROM history').fetchall())==1
        elif phase=='private':
            import json
            invite=s.create_telegram_invite_for_user(112,anonymous_inline=True)
            def telegram(uid):
                s.ensure_telegram_player(uid)
                token='ts:'+s.secrets.token_urlsafe(32)
                with s.db_connect() as conn:
                    conn.execute('INSERT INTO telegram_sessions VALUES(?,?,?)',
                                 (s.session_storage_key(token),'tg:'+str(uid),s.time.time()+300))
                return client(token)
            a,b=telegram(112),telegram(113)
            for actor,action in [(a,'settings'),(a,'ready'),(b,'ready')]:
                response=actor.emit('challenge_action',dict(invite_id=invite,action=action,
                                   control='5+0',side='white'),callback=True)
                assert response['status']==200,response
            gid=s.invite_row(invite)['game_id']
            mover=a if s.GAMES[gid]['white_token']=='tg:112' else b
            mover.emit('make_move',dict(game_id=gid,move='e2e4',revision=0))
            with s.db_connect() as conn:
                row=conn.execute('SELECT a.state_json AS state,p.state_json AS mirror FROM active_games a '
                                 'JOIN private_game_state p ON a.game_id=p.game_id WHERE a.game_id=?',(gid,)).fetchone()
            assert row['state']==row['mirror'] and json.loads(row['state'])['revision']==1
    print('PASS',phase)


if __name__=='__main__':
    if len(sys.argv)==1:
        cluster_test()
    else:
        # Child phases only run with the temporary Unix socket created above.
        if not os.environ.get('DATABASE_URL','').startswith('postgresql://arena@/postgres?host=/'):
            raise SystemExit('Run without arguments')
        check(sys.argv[1])
