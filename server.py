import staff_permissions as sp
from gateway_peer import verified_peer, wsgi_peer
import math
import copy
import os
import sys
import json
import hmac
import hashlib
import secrets
import sqlite3
from game_outbox import GameOutbox
import threading
import time
import queue
import re
from functools import wraps
from inspect import signature
from urllib.parse import urlsplit
from contextlib import contextmanager, nullcontext
from io import StringIO

import chess
import chess.pgn
import account_intelligence as ai
import fairplay
import inline_gateway
import arena_v77
from flask import Flask, Response, jsonify, request
from flask_socketio import SocketIO, emit, join_room, leave_room

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', secrets.token_hex(32))

# Browser/WebView origins are an additional boundary, never an authentication mechanism.
def _origin(url):
    try:
        p = urlsplit(url)
        if p.scheme in ('https', 'http') and p.netloc and not p.username and not p.password:
            return p.scheme + '://' + p.netloc
    except (ValueError, TypeError):
        pass
    return ''


ALLOWED_ORIGINS = {'https://sourabhclub.github.io', 'https://telegram-chess-bot-7qtq.onrender.com'}
for _url in (os.environ.get('MINI_APP_URL', ''), os.environ.get('SITE_URL', ''),
             os.environ.get('RENDER_EXTERNAL_URL', ''), *os.environ.get('CHESS_ALLOWED_ORIGINS', '').split(',')):
    if _origin(_url.strip()):
        ALLOWED_ORIGINS.add(_origin(_url.strip()))
app.config.update(MAX_CONTENT_LENGTH=256 * 1024, DEBUG=False, PROPAGATE_EXCEPTIONS=False)

# Bounded, process-local fixed-window abuse controls; no external service required.
RATE_LOCK = threading.Lock()
RATE_BUCKETS = {}
RATE_MAX_KEYS = 20000
RATE_NEXT_SWEEP = 0.0
# Limits are per process. The immediate peer may be a shared Render proxy.
# Do not trust arbitrary forwarding headers or ban a shared proxy address.
HTTP_AUTH_SLOTS = threading.BoundedSemaphore(4)
HTTP_DATA_SLOTS = threading.BoundedSemaphore(8)
SOCKET_READ_SLOTS = threading.BoundedSemaphore(4)
SOCKET_CONNECTION_LOCK = threading.Lock()
SOCKET_CONNECTIONS = {}
SOCKET_CONNECTION_MAX = 200
SOCKET_PENDING_MAX = 50
SOCKET_PENDING_TTL = 120
ABUSE_LOG_LOCK = threading.Lock()
ABUSE_LOG_NEXT = 0.0


def abuse_notice(kind):
    """Sample operational warnings without recording IPs, tokens or payloads."""
    global ABUSE_LOG_NEXT
    now = time.monotonic()
    with ABUSE_LOG_LOCK:
        if now < ABUSE_LOG_NEXT:
            return
        ABUSE_LOG_NEXT = now + 30
    app.logger.warning('Abuse or capacity control activated: %s', kind)


def rate_allowed(key, limit, window=60):
    global RATE_NEXT_SWEEP
    now = time.monotonic()
    with RATE_LOCK:
        if now >= RATE_NEXT_SWEEP:
            for stale in [k for k, v in RATE_BUCKETS.items() if now >= v[0]]:
                RATE_BUCKETS.pop(stale, None)
            RATE_NEXT_SWEEP = now + 5
        entry = RATE_BUCKETS.get(key)
        if entry is None or now >= entry[0]:
            if key not in RATE_BUCKETS and len(RATE_BUCKETS) >= RATE_MAX_KEYS:
                return False
            RATE_BUCKETS[key] = (now + window, 1)
            return True
        if entry[1] >= limit:
            return False
        RATE_BUCKETS[key] = (entry[0], entry[1] + 1)
        return True


def _peer():
    # Do not trust a caller-controlled X-Forwarded-For header. Behind a reverse
    # proxy this may be shared, hence generous aggregate limits.
    return verified_peer(os.environ.get('GATEWAY_PEER_KEY'), request.method, request.path, request.headers) or request.remote_addr or 'unknown'


@app.before_request
def protect_http():
    origin = request.headers.get('Origin')
    # Limit even invalid/preflight traffic before parsing a request body.
    # Root health probes from Render and signed webhooks remain separate.
    if request.path.startswith('/telegram/') and request.path != '/telegram/webhook':
        if not rate_allowed(('http-ingress', _peer()), 1800):
            abuse_notice('http_ingress')
            return jsonify({'error': 'rate_limited'}), 429, {'Retry-After': '60'}
    if origin and origin not in ALLOWED_ORIGINS:
        return jsonify({'error': 'origin_not_allowed'}), 403
    if request.method == 'OPTIONS':
        return '', 204
    if request.path == '/telegram/webhook':
        return None  # authenticated and bounded separately in launcher
    if request.path.startswith('/telegram/'):
        if not rate_allowed(('http', _peer()), 600):
            return jsonify({'error': 'rate_limited'}), 429, {'Retry-After': '60'}
        if request.path == '/telegram/auth':
            if request.content_length is not None and request.content_length > 16384:
                return jsonify({'error': 'request_too_large'}), 413
            if not rate_allowed(('auth-peer', _peer()), 180):
                abuse_notice('auth_ingress')
                return jsonify({'error': 'rate_limited'}), 429, {'Retry-After': '60'}
            slots = HTTP_AUTH_SLOTS
        else:
            slots = HTTP_DATA_SLOTS
        if not slots.acquire(blocking=False):
            abuse_notice('http_capacity')
            return jsonify({'error': 'server_busy'}), 503, {'Retry-After': '1'}
        # Flask teardown releases admission even if the route raises an exception.
        request.environ['chess.admission'] = slots
    return None


@app.teardown_request
def release_http_admission(_error):
    slots = request.environ.pop('chess.admission', None)
    if slots is not None:
        slots.release()


@app.after_request
def add_http_cors_headers(response):
    origin = request.headers.get('Origin')
    if origin in ALLOWED_ORIGINS:
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Max-Age'] = '600'
    response.vary.add('Origin')
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=()'
    if request.is_secure:
        response.headers['Strict-Transport-Security'] = 'max-age=31536000'
    return response


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify({'error': 'request_too_large'}), 413


@app.errorhandler(500)
def generic_server_error(_error):
    return jsonify({'error': 'internal_server_error'}), 500


socketio = SocketIO(app, cors_allowed_origins=sorted(ALLOWED_ORIGINS), cors_credentials=False,
                    manage_session=False, ping_interval=25, ping_timeout=90,
                    async_mode='threading', max_http_buffer_size=16384)


# Engine.IO handshakes happen before the Socket.IO connect callback. Bound new
# handshakes at the WSGI boundary; do not throttle established polling or upgrades.
_socket_wsgi = app.wsgi_app


def protect_engine_handshake(environ, start_response):
    if (environ.get('PATH_INFO', '').rstrip('/') == '/socket.io' and
            environ.get('REQUEST_METHOD') == 'GET'):
        from urllib.parse import parse_qs
        try:
            query = environ.get('QUERY_STRING', '')
            if len(query) > 4096:
                raise ValueError('query_too_large')
            args = parse_qs(query, max_num_fields=32)
        except ValueError:
            start_response('400 Bad Request', [('Content-Type', 'text/plain'), ('Content-Length', '11')])
            return [b'Bad request']
        if not args.get('sid'):
            reason = None
            if len(socketio.server.eio.sockets) >= SOCKET_CONNECTION_MAX + SOCKET_PENDING_MAX:
                reason = 'capacity'
            elif not rate_allowed(('engine-handshake', wsgi_peer(os.environ.get('GATEWAY_PEER_KEY'), environ)), 600):
                reason = 'peer_limit'
            elif not rate_allowed(('engine-handshake-total',), 900):
                reason = 'global_limit'
            if reason:
                abuse_notice('engine_handshake_' + reason)
                headers = [('Content-Type', 'text/plain'), ('Retry-After', '60'), ('Content-Length', '12'), ('X-Arena-Limit', reason)]
                origin = environ.get('HTTP_ORIGIN')
                if origin in ALLOWED_ORIGINS:
                    headers.extend([('Access-Control-Allow-Origin', origin), ('Vary', 'Origin')])
                start_response('429 Too Many Requests', headers)
                return [b'Rate limited']
    return _socket_wsgi(environ, start_response)


app.wsgi_app = protect_engine_handshake

STATE_LOCK = threading.RLock()
FINISH_LOCK = threading.RLock()
WAITING = {}       # token -> {control, side, rated}
LOBBY = {}         # request_id -> {owner, control, side, rated, created}
GAMES = {}         # game_id -> in-memory active/finished game
SESSIONS = {}      # token -> current Socket.IO SID
SID_TOKENS = {}    # SID -> token
SID_EXPIRES = {}   # signed Telegram session expiry; guest credentials are separate
SID_V10_REVISION = set()  # registered modern clients must include position revision
V71_OWNER_ID = os.environ.get('CHESS_OWNER_TELEGRAM_ID', '').strip()
V77_FEATURED = None
V71_VIEWERS = {}  # connected sid -> watched game id
V71_VIEW_COUNTS = {}
V71_BOT_PLAYERS = set()  # connected sid only; no bot game storage
V71_VIEW_LOCK = threading.RLock()

def v71_is_owner(token):
    return bool(re.fullmatch(r'[1-9][0-9]{0,19}', V71_OWNER_ID) and token == 'tg:' + V71_OWNER_ID)

def v71_spectator_count(game_id):
    with V71_VIEW_LOCK:
        return V71_VIEW_COUNTS.get(game_id,0)

def v71_set_spectator(sid, game_id=None):
    with V71_VIEW_LOCK:
        old = V71_VIEWERS.get(sid)
        if old == game_id:
            return
        if old:
            V71_VIEWERS.pop(sid,None)
            count=V71_VIEW_COUNTS.get(old,1)-1
            if count>0: V71_VIEW_COUNTS[old]=count
            else: V71_VIEW_COUNTS.pop(old,None)
        if game_id:
            V71_VIEWERS[sid]=game_id
            V71_VIEW_COUNTS[game_id]=V71_VIEW_COUNTS.get(game_id,0)+1
        affected={g for g in (old,game_id) if g}
    if old and old != game_id:
        try: leave_room(old,sid=sid,namespace='/')
        except Exception: pass
    for gid in affected:
        socketio.emit('v71_spectator_count', {'game_id': gid, 'count': v71_spectator_count(gid)}, to=gid)

GUEST_TOKEN_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}')
SESSION_TOKEN_RE = re.compile(r'(?:ts:)?[A-Za-z0-9_-]{43}')
# One-use, process-local shortcut for freshly committed signed Telegram sessions.
# Never accept an identity or profile from the client. Reconnect/expired cache -> DB.
V76_AUTH_CACHE = {}
V76_AUTH_LOCK = threading.Lock()
def v76_auth_remember(session_token, token, expires, player):
    now=time.monotonic()
    with V76_AUTH_LOCK:
        for key,entry in list(V76_AUTH_CACHE.items()):
            if entry[0]<=now: V76_AUTH_CACHE.pop(key,None)
        if len(V76_AUTH_CACHE)>=512:
            return
        V76_AUTH_CACHE[session_digest(session_token)]=(now+30,{'player_token':token,'expires':expires,
          **{key:player[key] for key in ('username','rating','avatar','games','wins','losses','draws')}})

def v76_auth_consume(session_token):
    with V76_AUTH_LOCK:
        entry=V76_AUTH_CACHE.pop(session_digest(session_token),None)
    if entry and entry[0]>time.monotonic() and entry[1]['expires']>time.time():
        return entry[1]
    return None

EVENT_LIMITS = {'arena_link_probe': 20, 'resume_saved_match': 12, 'register_player': 12, 'game_chat': 24, 'set_profile': 8,
                'create_lobby_game': 8, 'join_lobby_game': 20, 'get_history': 30,
                'get_public_games': 30, 'get_history_game': 30, 'get_lobby_games': 60,
                'join_private_invite': 40, 'start_private_invite': 20, 'challenge_action': 20, 'v10_leaderboard': 12, 'v10_lounge': 12, 'v75_takeback_request': 6, 'v75_takeback_response': 12}


def socket_payload_valid(args, event=None):
    if not args:
        return True
    if len(args) != 1 or not isinstance(args[0], dict) or len(args[0]) > 16:
        return False
    for k, v in args[0].items():
        if not isinstance(k, str) or len(k) > 64:
            return False
        if isinstance(v, str):
            if len(v) > 1024:
                return False
        elif event == 'arena_staff' and k == 'rights' and args[0].get('action') == 'permissions_set':
            if not isinstance(v,list) or len(v)>32 or any(not isinstance(x,str) or x not in sp.KEYS for x in v): return False
        elif v is not None and type(v) not in (bool, int, float):
            return False
    # Identifiers used as dict keys and SQL parameters must have expected types.
    for k in ('game_id', 'resume_game_id', 'request_id', 'invite_id', 'player_token', 'move', 'control', 'side'):
        if k == 'game_id' and event == 'arena_link_probe' and args[0].get(k) is None: continue
        if k in args[0] and (not isinstance(args[0][k], str) or len(args[0][k]) > 200):
            return False
    if event == 'arena_staff' and 'id' in args[0]:
        return isinstance(args[0]['id'],str) and len(args[0]['id'])==16
    if 'id' in args[0] and (type(args[0]['id']) is not int or not 0 < args[0]['id'] < 2**63):
        return False
    return True


def secure_event(event):
    def decorate(fn):
        fn_signature = signature(fn)
        @wraps(fn)
        def guarded(*args):
            sid = request.sid
            token = SID_TOKENS.get(sid)
            # Count malformed events before producing any error broadcasts.
            if (not rate_allowed(('socket-peer', _peer()), 6000) or
                    not rate_allowed(('socket-ingress', sid), 480)):
                abuse_notice('socket_ingress')
                return {'ok': False, 'message': 'Too many requests. Try again shortly.'}
            if event != 'register_player':
                if not token or SESSIONS.get(token) != sid or SID_EXPIRES.get(sid, float('inf')) <= time.time():
                    emit('error_message', {'message': 'Session expired or unavailable. Reopen Chess Arena.'})
                    if token:
                        emit('session_invalid', {'message': 'Session expired. Reopen Chess Arena.'})
                        socketio.server.disconnect(sid, namespace='/')
                    return {'ok': False, 'message': 'Session unavailable.'}
            try:
                fn_signature.bind(*args)
                valid_arity = True
            except TypeError:
                valid_arity = False
            if not valid_arity or not socket_payload_valid(args, event):
                abuse_notice('invalid_event_'+event)
                emit('action_error', {'action': event, 'message': 'Invalid request: '+event})
                return {'ok': False, 'message': 'Invalid request.'}
            identity = token or sid
            if (not rate_allowed(('socket-total', identity), 360) or
                    not rate_allowed(('socket-event', identity, event), (min(EVENT_LIMITS.get(event, 120), 20) if event.startswith(('v6_','v7_','v71_','v77_','v103_','arena_staff')) else EVENT_LIMITS.get(event, 120))) or
                    (event == 'register_player' and not rate_allowed(('register-ip', _peer()), 300))):
                if event != 'game_chat':
                    emit('action_error', {'action': event, 'message': 'Too many requests. Try again shortly.'})
                return {'ok': False, 'message': 'Too many requests. Try again shortly.'}
            # A suspended account can authenticate to read notices and appeal.
            # Existing matches may finish; their handlers still verify ownership.
            if token and event != 'register_player' and not staff_account_event_allowed(event, args):
                try:
                    blocked = staff_account_blocked(token)
                except Exception:
                    return {'ok':False,'message':'Account status temporarily unavailable. Retry.'}
                if blocked:
                    if rate_allowed(('account-suspension-notice',token),4):
                        emit('action_error',{'action':event,'message':'Account suspended. Open Arena Notices to appeal.'})
                    return {'ok':False,'message':'Account suspended. Open Arena Notices to appeal.'}
            # Isolate expensive reads and registration from gameplay events.
            if event.startswith(('v77_','v84_','v10_','v103_','arena_staff')) or event in ('register_player', 'resume_saved_match', 'get_history', 'get_history_game',
                         'get_public_games', 'get_current_games', 'analysis_link', 'get_profile',
                         'watch_game', 'join_private_invite', 'start_private_invite', 'v6_profile_stats', 'v6_social_get', 'v6_social_action', 'v6_friend_challenge', 'v6_share_game', 'v7_invite_create', 'v71_profile', 'v71_owner_dashboard', 'v76_fairplay', 'v71_analysis_used', 'v71_card_link', 'arena_review', 'arena_appearance'):
                if not SOCKET_READ_SLOTS.acquire(blocking=False):
                    abuse_notice('socket_read_capacity')
                    if event == 'resume_saved_match':
                        emit('v71_resume_error', {'game_id': (args[0] or {}).get('game_id')})
                    elif event == 'register_player':
                        emit('session_retry', {'message': 'Server busy. Retrying connection.'})
                    else:
                        emit('action_error', {'action': event, 'message': 'Server busy. Try again shortly.'})
                    return {'ok': False, 'message': 'Server busy. Try again shortly.'}
                try:
                    return fn(*args)
                finally:
                    SOCKET_READ_SLOTS.release()
            try:
                return fn(*args)
            except GameWriteError as exc:
                message = str(exc)
                emit('error_message' if event == 'make_move' else 'action_error',
                     {'action': event, 'message': message})
                return {'ok': False, 'message': message}
        socketio.on(event)(guarded)
        return guarded
    return decorate


@socketio.on('connect')
def socket_connected(auth=None):
    if not rate_allowed(('connect-ip', _peer()), 600):
        return False
    with SOCKET_CONNECTION_LOCK:
        pending = sum(1 for sid in SOCKET_CONNECTIONS if sid not in SID_TOKENS)
        if len(SOCKET_CONNECTIONS) >= SOCKET_CONNECTION_MAX or pending >= SOCKET_PENDING_MAX:
            abuse_notice('socket_capacity')
            return False
        SOCKET_CONNECTIONS[request.sid] = time.monotonic()
    return True


def expired_pending_sockets(now=None):
    now = time.monotonic() if now is None else now
    with SOCKET_CONNECTION_LOCK:
        return [sid for sid, started in SOCKET_CONNECTIONS.items()
                if sid not in SID_TOKENS and now - started >= SOCKET_PENDING_TTL]

REMATCH_REQUESTS = {}  # finished_game_id -> set(player tokens)
PLAYER_CACHE = {}
PLAYER_CACHE_LOCK = threading.RLock()
TIMER_HEARTBEAT = time.monotonic()
FINISHED_TTL = 1800


def queue_snapshot(game_id, snapshot):
    try:
        OUTBOX.put(game_id, snapshot)
    except sqlite3.Error:
        # The in-memory entry is still retried. Surface degraded durability in health.
        app.logger.exception('Local game journal unavailable')

def parse_control(control):
    try:
        minutes, increment = str(control).split('+', 1)
        minutes, increment = int(minutes), int(increment)
        if not 1 <= minutes <= 90 or not 0 <= increment <= 60:
            return None
        return minutes * 60, increment
    except (TypeError, ValueError):
        return None

DATABASE_URL = os.environ.get('DATABASE_URL', '').strip()
DB_PATH = os.environ.get('CHESS_DB', 'chess_data.sqlite3')
USE_POSTGRES = bool(DATABASE_URL)
# PostgreSQL is the journal. Only finalization retries need in-process scheduling.
OUTBOX = GameOutbox(None if USE_POSTGRES else os.environ.get("ARENA_JOURNAL", DB_PATH + ".outbox.sqlite3"))
# Render's ordinary filesystem is ephemeral. Never silently fall back to a local
# SQLite file in production: that makes player ratings/history appear to reset
# after a service restart or redeploy. Local development may still use SQLite.
if os.environ.get('RENDER_EXTERNAL_URL') and not USE_POSTGRES:
    raise RuntimeError('DATABASE_URL is required on Render. Configure the Neon PostgreSQL connection; refusing ephemeral SQLite storage.')
app.logger.info('Chess Arena database mode: %s', 'PostgreSQL' if USE_POSTGRES else 'local SQLite (development only)')


class PostgresConnection:
    """Translate SQLite qmark parameters for psycopg 3."""
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=()):
        return self.raw.execute(sql.replace('?', '%s'), params)


# Bounded, lazy connection reuse; no additional dependency required.
# Each checkout belongs to exactly one transaction/thread. Never retry writes.
PG_POOL_SIZE = 6
PG_IDLE_MAX = 60.0
PG_IDLE_CHECK = 20.0
PG_SLOTS = threading.BoundedSemaphore(PG_POOL_SIZE)
PG_IDLE = queue.LifoQueue(maxsize=PG_POOL_SIZE)


def _close_pg(raw):
    try:
        raw.close()
    except Exception:
        app.logger.warning('Could not close PostgreSQL connection', exc_info=True)


def _checkout_pg():
    import psycopg
    from psycopg.rows import dict_row
    while True:
        try:
            raw, returned = PG_IDLE.get_nowait()
        except queue.Empty:
            kwargs = {'row_factory': dict_row, 'connect_timeout': 15}
            if os.environ.get('RENDER_EXTERNAL_URL'):
                # Preserve stronger verification options already set by the owner.
                from psycopg.conninfo import conninfo_to_dict
                sslmode = conninfo_to_dict(DATABASE_URL).get('sslmode', '')
                if sslmode not in ('require', 'verify-ca', 'verify-full'):
                    kwargs['sslmode'] = 'require'
            return psycopg.connect(DATABASE_URL, **kwargs)
        age = time.monotonic() - returned
        if raw.closed or raw.broken or age >= PG_IDLE_MAX:
            _close_pg(raw)
            continue
        if age >= PG_IDLE_CHECK:
            try:
                raw.execute('SELECT 1')
                raw.rollback()
            except Exception:
                _close_pg(raw)
                continue
        return raw


@contextmanager
def db_connect(*, pipeline=False):
    if not USE_POSTGRES:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()
        return
    if not PG_SLOTS.acquire(timeout=20):
        raise TimeoutError('Database connection pool busy')
    raw = None
    reusable = False
    try:
        raw = _checkout_pg()
        try:
            # Transaction-local settings work with direct and transaction-pooled PostgreSQL.
            # Do not change DATABASE_URL, SSL settings or persistent server configuration.
            # Snapshot statements have no intermediate results. Pipeline the
            # transaction so a normal move need not wait for each SQL command.
            with (raw.pipeline() if pipeline else nullcontext()):
                raw.execute("SELECT set_config('statement_timeout','30000',true), "
                            "set_config('lock_timeout','5000',true)")
                yield PostgresConnection(raw)
                raw.commit()
            reusable = True
        except BaseException:
            try:
                raw.rollback()
                reusable = True
            except Exception:
                pass
            raise
    finally:
        try:
            if raw is not None:
                if reusable and not raw.closed and not raw.broken:
                    try:
                        PG_IDLE.put_nowait((raw, time.monotonic()))
                    except queue.Full:
                        _close_pg(raw)
                else:
                    _close_pg(raw)
        finally:
            PG_SLOTS.release()


# V6 social, category ratings and opt-in sharing. All new database access is
# outside the move loop; registered socket identity is the only authority.
V6_CATEGORIES = ('Bullet', 'Blitz', 'Rapid', 'Classical')
V6_CHALLENGES = {}
V6_SOCIAL_KEY = secrets.token_bytes(32)

def v6_category(control):
    parsed = parse_control(control)
    if not parsed:
        return 'Rapid'
    initial, increment = parsed
    total = initial + 40 * increment
    return 'Bullet' if total < 180 else 'Blitz' if total < 600 else 'Rapid' if total < 1800 else 'Classical'

def v6_schema(conn, existing=None):
    definitions = {
        'arena_category_ratings': '''CREATE TABLE IF NOT EXISTS arena_category_ratings (
          player_token TEXT NOT NULL, category TEXT NOT NULL, rating INTEGER NOT NULL DEFAULT 1200,
          games INTEGER NOT NULL DEFAULT 0, wins INTEGER NOT NULL DEFAULT 0,
          losses INTEGER NOT NULL DEFAULT 0, draws INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(player_token,category))''',
        'arena_category_games': '''CREATE TABLE IF NOT EXISTS arena_category_games (
          game_id TEXT PRIMARY KEY, category TEXT NOT NULL)''',
        'arena_friend_codes': '''CREATE TABLE IF NOT EXISTS arena_friend_codes (
          player_token TEXT PRIMARY KEY, public_code TEXT NOT NULL UNIQUE)''',
        'arena_friends': '''CREATE TABLE IF NOT EXISTS arena_friends (
          player_a TEXT NOT NULL, player_b TEXT NOT NULL, requested_by TEXT NOT NULL,
          accepted INTEGER NOT NULL DEFAULT 0, created DOUBLE PRECISION NOT NULL,
          PRIMARY KEY(player_a,player_b))''',
        'arena_referrals': '''CREATE TABLE IF NOT EXISTS arena_referrals (
          invited_token TEXT PRIMARY KEY, inviter_token TEXT NOT NULL,
          created DOUBLE PRECISION NOT NULL, CHECK(invited_token <> inviter_token))''',
        'arena_analysis_users': '''CREATE TABLE IF NOT EXISTS arena_analysis_users (
          player_token TEXT PRIMARY KEY)''',
        'arena_shared_replays': '''CREATE TABLE IF NOT EXISTS arena_shared_replays (
          share_code TEXT PRIMARY KEY, history_id BIGINT NOT NULL, owner_token TEXT NOT NULL,
          created DOUBLE PRECISION NOT NULL, UNIQUE(history_id,owner_token))'''
    }
    for table, sql in definitions.items():
        if existing is None or table not in existing:
            conn.execute(sql)
    if existing is None or 'arena_referrals' not in existing:
        conn.execute('CREATE INDEX IF NOT EXISTS idx_arena_referrals_inviter ON arena_referrals(inviter_token)')
    if existing is None or 'arena_friends' not in existing:
        conn.execute('CREATE INDEX IF NOT EXISTS idx_arena_friend_b ON arena_friends(player_b)')

def v6_rate_completed(game_id, game, result, conn):
    if not game.get('rated', True) or result not in ('1-0', '0-1', '1/2-1/2'):
        return
    cat = v6_category(game.get('control'))
    w, b = game['white_token'], game['black_token']
    score = 1.0 if result == '1-0' else 0.0 if result == '0-1' else .5
    marker = conn.execute('INSERT INTO arena_category_games(game_id,category) VALUES(?,?) ON CONFLICT(game_id) DO NOTHING', (game_id,cat))
    if marker.rowcount != 1:
        return
    values = {}
    for token in sorted((w,b)):
        conn.execute('INSERT INTO arena_category_ratings(player_token,category) VALUES(?,?) ON CONFLICT(player_token,category) DO NOTHING',(token,cat))
        suffix = ' FOR UPDATE' if USE_POSTGRES else ''
        row = conn.execute('SELECT rating FROM arena_category_ratings WHERE player_token=? AND category=?'+suffix,(token,cat)).fetchone()
        values[token] = int(row['rating'])
    delta = round(24*(score-1/(1+10**((values[b]-values[w])/400))))
    for token, sc, change in [(w,score,delta),(b,1-score,-delta)]:
        conn.execute('UPDATE arena_category_ratings SET rating=rating+?,games=games+1,wins=wins+?,losses=losses+?,draws=draws+? WHERE player_token=? AND category=?',
                     (change,int(sc==1),int(sc==0),int(sc==.5),token,cat))

def v6_public_code(conn, token):
    row=conn.execute('SELECT public_code FROM arena_friend_codes WHERE player_token=?',(token,)).fetchone()
    if row:
        return row['public_code']
    code=secrets.token_urlsafe(9)
    conn.execute('INSERT INTO arena_friend_codes(player_token,public_code) VALUES(?,?) ON CONFLICT(player_token) DO NOTHING',(token,code))
    row=conn.execute('SELECT public_code FROM arena_friend_codes WHERE player_token=?',(token,)).fetchone()
    return row['public_code']

def v6_pair(a,b):
    return tuple(sorted((a,b)))

def v6_online(token):
    return bool(SESSIONS.get(token))

def v6_membership(conn, a, b):
    x,y=v6_pair(a,b)
    return conn.execute('SELECT requested_by,accepted FROM arena_friends WHERE player_a=? AND player_b=?',(x,y)).fetchone()

def v6_cleanup_challenges():
    now=time.monotonic()
    for cid in list(V6_CHALLENGES):
        if V6_CHALLENGES[cid]['expires']<=now:
            V6_CHALLENGES.pop(cid,None)



# ---- Arena staff governance (persistent, server-authorized) ----
def staff_schema(conn):
    sp.schema(conn)
    import moderation_delivery as md
    md.schema(conn)
    for sql in (
        """CREATE TABLE IF NOT EXISTS arena_staff_roles(player_token TEXT PRIMARY KEY, role TEXT NOT NULL, updated DOUBLE PRECISION NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS arena_staff_actions(id TEXT PRIMARY KEY, actor TEXT NOT NULL, actor_role TEXT NOT NULL, target TEXT, kind TEXT NOT NULL, reason TEXT NOT NULL, created DOUBLE PRECISION NOT NULL, expires DOUBLE PRECISION NOT NULL DEFAULT 0, reversed DOUBLE PRECISION NOT NULL DEFAULT 0, reversed_by TEXT)""",
        """CREATE INDEX IF NOT EXISTS arena_staff_target_idx ON arena_staff_actions(target,kind,expires)""",
        """CREATE INDEX IF NOT EXISTS arena_staff_created_idx ON arena_staff_actions(created)""",
        """CREATE TABLE IF NOT EXISTS arena_staff_seen(player_token TEXT NOT NULL, action_id TEXT NOT NULL, PRIMARY KEY(player_token,action_id))"""
    ): conn.execute(sql)

def staff_role(token, conn=None):
    if v71_is_owner(token): return 'founder'
    if not token or not token.startswith('tg:'): return 'player'
    if conn is None:
        with db_connect() as db: return staff_role(token,db)
    row=conn.execute('SELECT role FROM arena_staff_roles WHERE player_token=?',(token,)).fetchone()
    return row['role'] if row and row['role'] in ('admin','moderator') else 'player'

def staff_allowed(token, conn=None):
    return staff_role(token,conn) in ('founder','admin','moderator')

def staff_has(token, permission, conn=None):
    if conn is None:
        with db_connect() as db:return staff_has(token,permission,db)
    return permission in sp.effective(conn,token,staff_role(token,conn))

def staff_restricted(tokens, kind='match_ban', conn=None):
    tokens=tuple(dict.fromkeys(t for t in tokens if t))
    if not tokens:return False
    if conn is None:
        with db_connect() as db:return staff_restricted(tokens,kind,db)
    kinds=(kind,'account_ban') if kind in ('match_ban','chat_mute') else (kind,)
    return bool(conn.execute('SELECT 1 FROM arena_staff_actions WHERE target IN ('+','.join('?' for _ in tokens)+') AND kind IN ('+','.join('?' for _ in kinds)+') AND expires>? AND reversed=0 LIMIT 1',(*tokens,*kinds,time.time())).fetchone())

STAFF_ACCOUNT_CACHE={}
STAFF_ACCOUNT_CACHE_LOCK=threading.Lock()
STAFF_ACCOUNT_GENERATION=0

def staff_account_blocked(token):
    # No shared lock while waiting for storage. Invalidate concurrent stale reads.
    for _ in range(2):
        now=time.time()
        with STAFF_ACCOUNT_CACHE_LOCK:
            hit=STAFF_ACCOUNT_CACHE.get(token)
            if hit and hit[0]>now:return hit[1]
            generation=STAFF_ACCOUNT_GENERATION
        with db_connect() as c:
            row=c.execute("SELECT MAX(expires) AS until FROM arena_staff_actions WHERE target=? AND kind='account_ban' AND reversed=0 AND expires>?",(token,now)).fetchone()
        until=row['until'] if row else None
        with STAFF_ACCOUNT_CACHE_LOCK:
            if generation!=STAFF_ACCOUNT_GENERATION:continue
            if len(STAFF_ACCOUNT_CACHE)>=10000:STAFF_ACCOUNT_CACHE.clear()
            STAFF_ACCOUNT_CACHE[token]=(min(now+15,until) if until else now+15,bool(until))
            return bool(until)
    raise RuntimeError('Account status changed while reading')

def staff_account_event_allowed(event,args):
    if event=='arena_staff':
        return bool(args and isinstance(args[0],dict) and args[0].get('action') in ('session','notices','seen','ai_appeal','ai_own_appeals','ai_permissions'))
    # Never interrupt clocks, force a loss, or trap a player in a running match.
    return event in ('arena_link_probe','resume_saved_match','make_move','resign','cancel_game','draw_offer','draw_response','cancel_draw_offer','v75_takeback_request','v75_takeback_response','cancel_search','v71_leave_watch')

def staff_account_invalidate(token):
    global STAFF_ACCOUNT_GENERATION
    with STAFF_ACCOUNT_CACHE_LOCK:
        STAFF_ACCOUNT_GENERATION+=1
        STAFF_ACCOUNT_CACHE.pop(token,None)

def staff_match_block(tokens, action):
    if not staff_restricted(tokens):return False
    emit('action_error',{'action':action,'message':'A player has an active matchmaking or account restriction.'})
    return True

def staff_log(conn, actor, role, target, kind, reason, expires=0):
    aid=secrets.token_urlsafe(12)
    conn.execute('INSERT INTO arena_staff_actions(id,actor,actor_role,target,kind,reason,created,expires) VALUES(?,?,?,?,?,?,?,?)',(aid,actor,role,target,kind,reason,time.time(),expires))
    if kind in ('warning','chat_mute','match_ban','account_ban','reversal','appeal_response'):
        import moderation_delivery as md
        md.enqueue(conn,aid,target,kind,reason,expires)
    return aid

def staff_can_reverse(role,row):
    return row['kind'] in ('warning','chat_mute','match_ban','account_ban') and not row['reversed'] and (not row['expires'] or row['expires']>time.time()) and (role=='founder' or (role=='admin' and row['actor_role']=='moderator'))

def staff_public_action(row,role):
    return {k:row[k] for k in ('id','actor_role','kind','reason','created','expires','reversed')}|{'actor_name':row['actor_name'] if 'actor_name' in row.keys() else None,'target_name':row['target_name'] if 'target_name' in row.keys() else None,'can_reverse':staff_can_reverse(role,row),'delivery_status':(row['delivery_status'] or 'not_applicable') if 'delivery_status' in row.keys() and row['kind'] in ('warning','chat_mute','match_ban','account_ban','reversal','appeal_response') else None}

@secure_event('arena_staff')
def arena_staff(data):
    token=SID_TOKENS.get(request.sid)
    action=data.get('action')
    if not isinstance(action,str):return {'ok':False,'message':'Invalid action.'}
    mutation=action in ('role','permissions_set','discipline','reverse','announce','ai_respond','edit_elo')
    notify_target=None; broadcast=False
    if action=='permissions_set':
        with STATE_LOCK:
            with db_connect() as conn:
                if staff_role(token,conn)!='founder':return {'ok':False,'message':'Founder access required.'}
                target=v77_code_token(conn,data.get('code'))
                target_role=staff_role(target,conn)
                if not target or target_role not in ('admin','moderator') or not sp.replace(conn,target,target_role,data.get('rights')):
                    return {'ok':False,'message':'Invalid staff or permissions.'}
                staff_log(conn,token,'founder',target,'permissions_change','Individual permissions updated: '+', '.join(sorted(set(data['rights']))))
            sid=SESSIONS.get(target)
        if sid:socketio.emit('arena_staff_changed',{},to=sid)
        return {'ok':True}
    if action=='ai_respond':
        with STATE_LOCK:
            with db_connect() as conn:
                role=staff_role(token,conn)
                rights=sp.effective(conn,token,role)
                if 'appeals' not in rights:return {'ok':False,'message':'Permission denied.'}
                aid=data.get('id'); msg=data.get('message'); resolve=data.get('resolve',False)
                if role=='player' or (resolve and 'resolve_appeals' not in rights):return {'ok':False,'message':'Permission denied.'}
                if not isinstance(aid,str) or not isinstance(msg,str) or not 3<=len(msg.strip())<=1000 or type(resolve) is not bool:return {'ok':False,'message':'Invalid response.'}
                row=conn.execute('SELECT player FROM arena_ai_appeal WHERE action_id=? AND resolved IS NULL',(aid,)).fetchone()
                if not row:return {'ok':False,'message':'Appeal unavailable.'}
                cur=conn.execute('UPDATE arena_ai_appeal SET response=?,reviewer=?,resolved=? WHERE action_id=? AND resolved IS NULL',(msg.strip(),token,time.time() if resolve else None,aid))
                if cur.rowcount!=1:return {'ok':False,'message':'Appeal already resolved.'}
                staff_log(conn,token,role,row['player'],'appeal_response',('Resolved: ' if resolve else 'Response: ')+msg.strip())
                notify_target=row['player']
        sid=SESSIONS.get(notify_target)
        if sid:socketio.emit('arena_staff_changed',{},to=sid)
        return {'ok':True}
    live_stats={}
    if action=='overview':
        with STATE_LOCK:
            live_stats={'online':len(SESSIONS),'active_matches':sum(not g.get('result') and not g['board'].is_game_over() for g in GAMES.values())}
        with V71_VIEW_LOCK:
            live_stats.update(spectators=len(V71_VIEWERS),bot_sessions=len(V71_BOT_PLAYERS))
    with (STATE_LOCK if mutation else nullcontext()):
        with db_connect() as conn:
            role=staff_role(token,conn)
            rights=sp.effective(conn,token,role)
            required={'ai_appeals':'appeals','ai_respond':'appeals','ai_cases':'intelligence','logs':'logs','player_actions':'players','reverse':'reverse','announce':'announce','restrictions':'restrict'}
            if action in required and required[action] not in rights:return {'ok':False,'message':'Permission denied.'}
            if action in ('session','notices'):
                rows=conn.execute("""SELECT a.id,a.kind,a.reason,a.created,a.expires,s.action_id AS seen FROM arena_staff_actions a
                    LEFT JOIN arena_staff_seen s ON s.action_id=a.id AND s.player_token=?
                    WHERE a.reversed=0 AND ((a.target=? AND a.kind IN ('warning','chat_mute','match_ban','account_ban','reversal','appeal_response')) OR (a.kind='announcement' AND a.expires>?))
                    ORDER BY a.created DESC LIMIT 30""",(token,token,time.time())).fetchall()
                active=conn.execute("SELECT id,kind,reason,created,expires FROM arena_staff_actions WHERE target=? AND kind IN ('match_ban','account_ban') AND reversed=0 AND expires>? ORDER BY created DESC",(token,time.time())).fetchall()
                notices=[dict(r)|{'seen':bool(r['seen'])} for r in rows]
                known={n['id'] for n in notices}
                notices.extend(dict(r)|{'seen':True} for r in active if r['id'] not in known)
                return {'ok':True,'role':role,'rights':sorted(rights),'notices':notices,'account_ban':next((dict(r) for r in active if r['kind']=='account_ban'),None)}
            if action=='seen':
                aid=data.get('id')
                if not isinstance(aid,str) or len(aid)!=16:return {'ok':False,'message':'Invalid notice.'}
                row=conn.execute("SELECT id FROM arena_staff_actions WHERE id=? AND reversed=0 AND ((target=? AND kind IN ('warning','chat_mute','match_ban','account_ban','reversal','appeal_response')) OR kind='announcement')",(aid,token)).fetchone()
                if not row:return {'ok':False,'message':'Notice unavailable.'}
                conn.execute('INSERT INTO arena_staff_seen(player_token,action_id) VALUES(?,?) ON CONFLICT(player_token,action_id) DO NOTHING',(token,aid))
                return {'ok':True}
            if action=='ai_appeal':
                aid=data.get('id'); msg=data.get('message')
                if not isinstance(aid,str) or not isinstance(msg,str) or not 10<=len(msg.strip())<=1000:return {'ok':False,'message':'Invalid appeal.'}
                row=conn.execute("SELECT id FROM arena_staff_actions WHERE id=? AND target=? AND kind IN ('match_ban','account_ban') AND reversed=0 AND expires>?",(aid,token,time.time())).fetchone()
                if not row:return {'ok':False,'message':'Restriction not found.'}
                conn.execute('INSERT INTO arena_ai_appeal(action_id,player,message,created) VALUES(?,?,?,?) ON CONFLICT(action_id) DO NOTHING',(aid,token,msg.strip(),time.time()))
                return {'ok':True}
            if action=='ai_own_appeals':
                return {'ok':True,'appeals':[dict(r) for r in conn.execute('SELECT action_id,message,created,response,resolved FROM arena_ai_appeal WHERE player=? ORDER BY created DESC LIMIT 30',(token,)).fetchall()]}
            if action=='ai_permissions':
                return {'ok':True,'role':role,'permissions':ai.permissions(role),'rights':sorted(rights)}
            if action=='ai_appeals':
                if role=='player':return {'ok':False,'message':'Staff access required.'}
                rows=conn.execute('SELECT a.action_id,a.message,a.created,a.response,a.resolved,p.username,s.reason,s.expires FROM arena_ai_appeal a JOIN arena_staff_actions s ON s.id=a.action_id JOIN players p ON p.token=a.player ORDER BY a.created DESC LIMIT 100').fetchall()
                return {'ok':True,'appeals':[dict(r) for r in rows]}
            if action=='ai_cases':
                if role not in ('founder','admin','moderator'):return {'ok':False,'message':'Staff access required.'}
                return {'ok':True,'cases':ai.cases(conn)}
            if role=='player':return {'ok':False,'message':'Staff access required.'}
            if action=='restrictions':
                rows=conn.execute("SELECT a.*,p.username AS actor_name,t.username AS target_name,d.status AS delivery_status FROM arena_staff_actions a LEFT JOIN players p ON p.token=a.actor LEFT JOIN players t ON t.token=a.target LEFT JOIN arena_moderation_delivery d ON d.id=a.id WHERE a.kind IN ('match_ban','chat_mute','account_ban') AND a.reversed=0 AND a.expires>? ORDER BY a.created DESC LIMIT 100",(time.time(),)).fetchall()
                return {'ok':True,'actions':[staff_public_action(r,role)|{'can_reverse':'reverse' in rights and staff_can_reverse(role,r)} for r in rows]}
            if action=='overview':
                started=time.monotonic()
                totals=conn.execute("""SELECT (SELECT COUNT(*) FROM players) AS players,
                    (SELECT COUNT(*) FROM arena_staff_actions WHERE kind IN ('chat_mute','match_ban','account_ban') AND reversed=0 AND expires>?) AS restrictions,
                    (SELECT COUNT(*) FROM arena_staff_roles WHERE role='admin') AS admins,
                    (SELECT COUNT(*) FROM arena_staff_roles WHERE role='moderator') AS moderators,
                    (SELECT COUNT(*) FROM arena_v77_reports) AS reports,
                    (SELECT COUNT(*) FROM history WHERE result IN ('1-0','0-1','1/2-1/2')) AS completed_games""",(time.time(),)).fetchone()
                response={'ok':True,'role':role,'rights':sorted(rights),**dict(totals),**live_stats}
                # Moderation metrics are drawn from recorded rows, not mock statistics.
                if 'appeals' in rights:
                    response['appeals']=conn.execute('SELECT COUNT(*) AS n FROM arena_ai_appeal WHERE resolved IS NULL').fetchone()['n']
                if 'fairplay' in rights:
                    response['pending_reports']=conn.execute("SELECT COUNT(*) AS n FROM arena_v77_reports r LEFT JOIN arena_v77_cases c ON c.game_id=r.game_id AND c.player_token=r.target WHERE c.decision IS NULL OR c.decision IN ('under_review','monitoring')").fetchone()['n']
                    response['alerts']=conn.execute("SELECT COUNT(*) AS n FROM arena_fairplay_jobs j LEFT JOIN arena_v77_cases c ON c.game_id=j.game_id AND c.player_token=j.player_token WHERE j.status='review' AND (c.decision IS NULL OR c.decision IN ('under_review','monitoring'))").fetchone()['n']
                    rr=conn.execute("SELECT r.game_id,r.reason,r.created,p.username,p.avatar,r.target,c.decision FROM arena_v77_reports r JOIN players p ON p.token=r.target LEFT JOIN arena_v77_cases c ON c.game_id=r.game_id AND c.player_token=r.target ORDER BY r.created DESC LIMIT 5").fetchall()
                    codes=v77_codes(conn,[r['target'] for r in rr])
                    response['recent_reports']=[{k:r[k] for k in ('game_id','reason','created','username','decision')}|{'avatar':safe_avatar(r['avatar']),'code':codes[r['target']]} for r in rr]
                    response['recent_cases']=[r for r in v77_case_rows(conn)['cases'] if r['status']=='review' and r['decision'] in (None,'under_review','monitoring')][:4]
                else:response.pop('reports',None)
                if 'logs' in rights:
                    from datetime import datetime, timezone
                    start=int(time.time()//86400)*86400-6*86400
                    entries=conn.execute('SELECT created FROM arena_staff_actions WHERE created>=?',(start,)).fetchall()
                    counts=[0]*7
                    for row in entries:
                        i=int((row['created']-start)//86400)
                        if 0<=i<7:counts[i]+=1
                    response['activity']=[{'day':datetime.fromtimestamp(start+i*86400,timezone.utc).strftime('%a'),'count':n} for i,n in enumerate(counts)]
                    rr=conn.execute('SELECT a.*,p.username AS actor_name,t.username AS target_name,d.status AS delivery_status FROM arena_staff_actions a LEFT JOIN players p ON p.token=a.actor LEFT JOIN players t ON t.token=a.target LEFT JOIN arena_moderation_delivery d ON d.id=a.id ORDER BY a.created DESC LIMIT 4').fetchall()
                    response['recent_activity']=[staff_public_action(r,role) for r in rr]
                if 'tournaments' in rights:
                    es=conn.execute('SELECT state_json FROM arena_tournaments ORDER BY created DESC LIMIT 100').fetchall()
                    response['events']=[{k:e[k] for k in ('id','title','status','format','control')}|{'count':len(e['players'])} for e in (json.loads(r['state_json']) for r in es) if e['status'] in ('open','running')][:4]

                if role=='founder':
                    # Existing analytics is date-bucketed from stored game and registration records.
                    # Do not fabricate online history or historical registration data.
                    days=data.get('days',7)
                    if type(days) is not int or days not in (7,30):days=7
                    response['analytics']=arena_v77.analytics(conn,days)
                    response['database']='PostgreSQL' if USE_POSTGRES else 'SQLite'
                    response['database_query_ms']=round((time.monotonic()-started)*1000)
                return response
            if action=='roster':
                if role!='founder':return {'ok':False,'message':'Founder access required.'}
                rows=conn.execute('SELECT s.player_token,s.role,s.updated,p.username,p.rating FROM arena_staff_roles s JOIN players p ON p.token=s.player_token ORDER BY s.updated DESC LIMIT 100').fetchall()
                codes=v77_codes(conn,[r['player_token'] for r in rows])
                return {'ok':True,'staff':[{k:r[k] for k in ('role','updated','username','rating')}|{'code':codes[r['player_token']]} for r in rows]}
            if action in ('logs','player_actions'):
                offset=data.get('offset',0)
                if type(offset) is not int or not 0<=offset<=100000:return {'ok':False,'message':'Invalid page.'}
                params=()
                q='SELECT a.*,p.username AS actor_name,t.username AS target_name,d.status AS delivery_status FROM arena_staff_actions a LEFT JOIN players p ON p.token=a.actor LEFT JOIN players t ON t.token=a.target LEFT JOIN arena_moderation_delivery d ON d.id=a.id'
                if action=='player_actions':
                    target=v77_code_token(conn,data.get('code'))
                    if not target:return {'ok':False,'message':'Player not found.'}
                    q+=' WHERE a.target=?';params=(target,)
                rows=conn.execute(q+' ORDER BY a.created DESC,a.id LIMIT 21 OFFSET ?',(*params,offset)).fetchall()
                active=[]
                if action=='player_actions':
                    active=conn.execute(q+" AND a.kind IN ('match_ban','account_ban','chat_mute') AND a.reversed=0 AND a.expires>? ORDER BY a.created DESC",(*params,time.time())).fetchall()
                return {'ok':True,'active_restrictions':[staff_public_action(r,role)|{'can_reverse':'reverse' in rights and staff_can_reverse(role,r)} for r in active],'actions':[staff_public_action(r,role)|{'can_reverse':'reverse' in rights and staff_can_reverse(role,r)} for r in rows[:20]],'more':len(rows)>20,**({'target_role':staff_role(target,conn),'can_appoint':target.startswith('tg:') and not v71_is_owner(target),'rights':sorted(sp.effective(conn,target,staff_role(target,conn))) if role=='founder' else []} if action=='player_actions' else {})}
            if action=='role':
                if role!='founder' and 'staff_appointments' not in rights:return {'ok':False,'message':'Permission denied.'}
                target=v77_code_token(conn,data.get('code')); new=data.get('role')
                if role!='founder' and (role!='admin' or new not in ('moderator','player') or staff_role(target,conn) not in ('player','moderator') or target==token):return {'ok':False,'message':'Staff hierarchy protected.'}
                if not target or not target.startswith('tg:') or v71_is_owner(target) or new not in ('admin','moderator','player'):return {'ok':False,'message':'Select a registered Telegram player and valid role.'}
                if new=='player':conn.execute('DELETE FROM arena_staff_roles WHERE player_token=?',(target,))
                else:conn.execute('INSERT INTO arena_staff_roles(player_token,role,updated) VALUES(?,?,?) ON CONFLICT(player_token) DO UPDATE SET role=excluded.role,updated=excluded.updated',(target,new,time.time()))
                conn.execute('DELETE FROM arena_staff_denials WHERE player_token=?',(target,))
                conn.execute('DELETE FROM arena_staff_grants WHERE player_token=?',(target,))
                staff_log(conn,token,role,target,'role_change','Role set to '+new)
                notify_target=target
            elif action=='edit_elo':
                if 'edit_elo' not in rights:return {'ok':False,'message':'Permission denied.'}
                target=v77_code_token(conn,data.get('code')); rating=data.get('rating'); reason=data.get('reason')
                if not target or target==token or staff_role(target,conn)!='player':return {'ok':False,'message':'Protected account.'}
                if data.get('confirm') is not True or type(rating) is not int or not 100<=rating<=4000 or not isinstance(reason,str) or not 3<=len(reason.strip())<=500:return {'ok':False,'message':'Confirm a rating (100–4000) and reason.'}
                if game_for_player(target)[0] or target in WAITING:return {'ok':False,'message':'Player is playing or searching. Try later.'}
                row=conn.execute('SELECT rating FROM players WHERE token=?',(target,)).fetchone()
                if not row:return {'ok':False,'message':'Player not found.'}
                cur=conn.execute('UPDATE players SET rating=? WHERE token=? AND rating=?',(rating,target,row['rating']))
                if cur.rowcount!=1:return {'ok':False,'message':'Rating changed. Retry.'}
                staff_log(conn,token,role,target,'elo_edit',str(row['rating'])+' → '+str(rating)+' · '+reason.strip())
                notify_target=target
            elif action=='discipline':
                target=v77_code_token(conn,data.get('code')); kind=data.get('kind'); reason=data.get('reason'); minutes=data.get('minutes',0)
                if not target or target==token or v71_is_owner(target) or (role!='founder' and staff_role(target,conn)!='player'):return {'ok':False,'message':'You cannot moderate this account.'}
                if not isinstance(kind,str) or {'warning':'warning','chat_mute':'mute','match_ban':'restrict','permanent_ban':'permanent_ban','account_ban':'restrict','permanent_account_ban':'permanent_ban'}.get(kind) not in rights:return {'ok':False,'message':'Permission denied.'}
                if kind not in ('warning','chat_mute','match_ban','permanent_ban','account_ban','permanent_account_ban') or not isinstance(reason,str) or not 3<=len(reason.strip())<=500 or type(minutes) is not int or (kind in ('chat_mute','match_ban','account_ban') and not 5<=minutes<=10080):return {'ok':False,'message':'Choose an action, reason and valid duration (5 minutes–7 days).'}
                if kind in ('permanent_ban','permanent_account_ban'):
                    kind='account_ban' if kind=='permanent_account_ban' else 'match_ban'
                    staff_log(conn,token,role,target,kind,reason.strip(),253402300799)
                else:
                    staff_log(conn,token,role,target,kind,reason.strip(),0 if kind=='warning' else time.time()+minutes*60)
                notify_target=target
            elif action=='reverse':
                aid=data.get('id');reason=data.get('reason')
                if not isinstance(aid,str) or len(aid)!=16 or not isinstance(reason,str) or not 3<=len(reason.strip())<=500:return {'ok':False,'message':'A reversal reason is required.'}
                row=conn.execute('SELECT * FROM arena_staff_actions WHERE id=?',(aid,)).fetchone()
                if not row or not staff_can_reverse(role,row):return {'ok':False,'message':'You cannot reverse this action.'}
                cur=conn.execute('UPDATE arena_staff_actions SET reversed=?,reversed_by=? WHERE id=? AND reversed=0',(time.time(),token,aid))
                if cur.rowcount!=1:return {'ok':False,'message':'Action already reversed.'}
                import moderation_delivery as md
                md.cancel(conn,aid)
                labels={'account_ban':'Account suspension','match_ban':'Matchmaking restriction','chat_mute':'Chat mute','warning':'Warning'}
                staff_log(conn,token,role,row['target'],'reversal',labels[row['kind']]+' reversed · '+reason.strip());notify_target=row['target']
            elif action=='announce':
                if role not in ('founder','admin'):return {'ok':False,'message':'Admin access required.'}
                reason=data.get('message');hours=data.get('hours',24)
                if not isinstance(reason,str) or not 3<=len(reason.strip())<=500 or type(hours) is not int or not 1<=hours<=168:return {'ok':False,'message':'Enter a message and duration (1–168 hours).'}
                staff_log(conn,token,role,None,'announcement',reason.strip(),time.time()+hours*3600);broadcast=True
            else:return {'ok':False,'message':'Unknown action.'}
        if action in ('discipline','reverse') and notify_target:
            staff_account_invalidate(notify_target)
        if action=='discipline' and kind in ('match_ban','account_ban'):
            WAITING.pop(notify_target,None)
            for rid,item in list(LOBBY.items()):
                if item['owner']==notify_target:LOBBY.pop(rid,None)
    if notify_target:
        if action=='edit_elo':
            with PLAYER_CACHE_LOCK:PLAYER_CACHE.pop(notify_target,None)
        sid=SESSIONS.get(notify_target)
        if sid:
            socketio.emit('arena_staff_changed',{},to=sid)
            if action=='discipline' and kind in ('match_ban','account_ban'):socketio.emit('search_cancelled',{'message':'Active matchmaking or account restriction.'},to=sid)
    if broadcast:socketio.emit('arena_staff_changed',{})
    return {'ok':True}


def init_db():
    with db_connect() as conn:
        staff_schema(conn)
        ai.schema(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS arena_shared_review (game_id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL, total INTEGER NOT NULL, progress INTEGER NOT NULL DEFAULT 0, records TEXT NOT NULL DEFAULT '[]', updated DOUBLE PRECISION NOT NULL, revision INTEGER NOT NULL DEFAULT 0)")
        conn.execute("CREATE TABLE IF NOT EXISTS arena_review_claim (game_id TEXT PRIMARY KEY, lease TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS arena_appearance (token TEXT PRIMARY KEY, board TEXT NOT NULL, pieces TEXT NOT NULL)")
        if USE_POSTGRES:
            # Inspect existing objects once and skip no-op DDL that can still take locks.
            existing_columns = {}
            for row in conn.execute('SELECT table_name,column_name FROM information_schema.columns '
                                    'WHERE table_schema=current_schema()').fetchall():
                existing_columns.setdefault(row['table_name'], set()).add(row['column_name'])
            statements = [
                '''CREATE TABLE IF NOT EXISTS players (
                    token TEXT PRIMARY KEY, username TEXT NOT NULL, rating INTEGER NOT NULL DEFAULT 1200,
                    avatar TEXT DEFAULT '', games INTEGER NOT NULL DEFAULT 0,
                    wins INTEGER NOT NULL DEFAULT 0, losses INTEGER NOT NULL DEFAULT 0,
                    draws INTEGER NOT NULL DEFAULT 0)''',
                '''CREATE TABLE IF NOT EXISTS history (
                    id BIGSERIAL PRIMARY KEY, game_id TEXT, white_token TEXT, black_token TEXT,
                    white_name TEXT, black_name TEXT, result TEXT, pgn TEXT, control TEXT, created DOUBLE PRECISION,
                    final_fen TEXT DEFAULT '', white_rating INTEGER DEFAULT 1200,
                    black_rating INTEGER DEFAULT 1200, rated INTEGER DEFAULT 1)''',
                '''CREATE TABLE IF NOT EXISTS telegram_invites (
                    invite_id TEXT PRIMARY KEY, owner_token TEXT NOT NULL, opponent_token TEXT,
                    settings_json TEXT, settings_setter TEXT, inline_sender_token TEXT, owner_ready INTEGER NOT NULL DEFAULT 0,
                    opponent_ready INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'waiting',
                    game_id TEXT, created DOUBLE PRECISION NOT NULL)''',
                '''CREATE TABLE IF NOT EXISTS private_game_state (
                    game_id TEXT PRIMARY KEY, invite_id TEXT UNIQUE NOT NULL, state_json TEXT NOT NULL,
                    updated DOUBLE PRECISION NOT NULL)''',
                '''CREATE TABLE IF NOT EXISTS private_game_chat (
                    id BIGSERIAL PRIMARY KEY, game_id TEXT NOT NULL, username TEXT NOT NULL,
                    message TEXT NOT NULL, color TEXT, time DOUBLE PRECISION NOT NULL, avatar TEXT DEFAULT '')''',
                '''CREATE TABLE IF NOT EXISTS telegram_sessions (
                    session_token TEXT PRIMARY KEY, player_token TEXT NOT NULL, expires DOUBLE PRECISION NOT NULL)''',
                '''CREATE TABLE IF NOT EXISTS active_games (
                    game_id TEXT PRIMARY KEY, state_json TEXT NOT NULL, updated DOUBLE PRECISION NOT NULL)'''
            ]
            created_tables = set()
            for statement in statements:
                table = statement.split()[5]
                if table not in existing_columns:
                    conn.execute(statement)
                    created_tables.add(table)
            for statement in (
                "ALTER TABLE history ADD COLUMN IF NOT EXISTS final_fen TEXT DEFAULT ''",
                "ALTER TABLE history ADD COLUMN IF NOT EXISTS white_rating INTEGER DEFAULT 1200",
                "ALTER TABLE history ADD COLUMN IF NOT EXISTS black_rating INTEGER DEFAULT 1200",
                "ALTER TABLE history ADD COLUMN IF NOT EXISTS rated INTEGER DEFAULT 1",
                "ALTER TABLE private_game_chat ADD COLUMN IF NOT EXISTS avatar TEXT DEFAULT ''",
                "ALTER TABLE telegram_invites ADD COLUMN IF NOT EXISTS settings_setter TEXT",
                "ALTER TABLE telegram_invites ADD COLUMN IF NOT EXISTS inline_sender_token TEXT",
            ):
                fields = statement.split()
                table, column = fields[2], fields[8]
                if table not in created_tables and column not in existing_columns.get(table, set()):
                    conn.execute(statement)
            existing_indexes = {row['indexname'] for row in conn.execute(
                'SELECT indexname FROM pg_indexes WHERE schemaname=current_schema()').fetchall()}
        else:
            existing_indexes = set()
            conn.execute('''CREATE TABLE IF NOT EXISTS players (
                token TEXT PRIMARY KEY, username TEXT NOT NULL, rating INTEGER NOT NULL DEFAULT 1200,
                avatar TEXT DEFAULT '', games INTEGER NOT NULL DEFAULT 0,
                wins INTEGER NOT NULL DEFAULT 0, losses INTEGER NOT NULL DEFAULT 0,
                draws INTEGER NOT NULL DEFAULT 0)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, game_id TEXT, white_token TEXT,
                black_token TEXT, white_name TEXT, black_name TEXT, result TEXT,
                pgn TEXT, control TEXT, created REAL, final_fen TEXT DEFAULT '',
                white_rating INTEGER DEFAULT 1200, black_rating INTEGER DEFAULT 1200,
                rated INTEGER DEFAULT 1)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS telegram_invites (
                invite_id TEXT PRIMARY KEY, owner_token TEXT NOT NULL, opponent_token TEXT,
                settings_json TEXT, settings_setter TEXT, inline_sender_token TEXT, owner_ready INTEGER NOT NULL DEFAULT 0,
                opponent_ready INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'waiting',
                game_id TEXT, created REAL NOT NULL)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS private_game_state (
                game_id TEXT PRIMARY KEY, invite_id TEXT UNIQUE NOT NULL, state_json TEXT NOT NULL,
                updated REAL NOT NULL)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS private_game_chat (
                id INTEGER PRIMARY KEY AUTOINCREMENT, game_id TEXT NOT NULL, username TEXT NOT NULL,
                message TEXT NOT NULL, color TEXT, time REAL NOT NULL, avatar TEXT DEFAULT '')''')
            conn.execute('''CREATE TABLE IF NOT EXISTS telegram_sessions (
                session_token TEXT PRIMARY KEY, player_token TEXT NOT NULL, expires REAL NOT NULL)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS active_games (
                game_id TEXT PRIMARY KEY, state_json TEXT NOT NULL, updated REAL NOT NULL)''')
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(history)').fetchall()}
            for name, definition in (('final_fen', "TEXT DEFAULT ''"), ('white_rating', 'INTEGER DEFAULT 1200'),
                                     ('black_rating', 'INTEGER DEFAULT 1200'), ('rated', 'INTEGER DEFAULT 1')):
                if name not in columns:
                    conn.execute(f'ALTER TABLE history ADD COLUMN {name} {definition}')
            chat_columns = {row['name'] for row in conn.execute('PRAGMA table_info(private_game_chat)').fetchall()}
            if 'avatar' not in chat_columns:
                conn.execute("ALTER TABLE private_game_chat ADD COLUMN avatar TEXT DEFAULT ''")
            invite_columns = {row['name'] for row in conn.execute('PRAGMA table_info(telegram_invites)').fetchall()}
            if 'inline_sender_token' not in invite_columns:
                conn.execute('ALTER TABLE telegram_invites ADD COLUMN inline_sender_token TEXT')
            if 'settings_setter' not in invite_columns:
                conn.execute('ALTER TABLE telegram_invites ADD COLUMN settings_setter TEXT')
        conn.execute('''CREATE TABLE IF NOT EXISTS arena_analysis_links (
            code TEXT PRIMARY KEY, history_id BIGINT NOT NULL, owner_token TEXT NOT NULL,
            UNIQUE(history_id,owner_token))''')
        v6_schema(conn, existing_columns if USE_POSTGRES else None)
        fairplay.schema(conn)
        if USE_POSTGRES:conn.execute('SELECT pg_advisory_xact_lock(774121)')
        arena_v77.schema(conn, USE_POSTGRES)
        for statement in (
            'CREATE INDEX IF NOT EXISTS idx_history_white_id ON history(white_token,id)',
            'CREATE INDEX IF NOT EXISTS idx_history_black_id ON history(black_token,id)',
            'CREATE INDEX IF NOT EXISTS idx_history_game_id ON history(game_id)',
            'CREATE INDEX IF NOT EXISTS idx_private_chat_game_id ON private_game_chat(game_id,id)',
            'CREATE INDEX IF NOT EXISTS idx_invites_game_id ON telegram_invites(game_id)',
        ):
            if statement.split()[5] not in existing_indexes:
                conn.execute(statement)


def safe_avatar(value):
    if not isinstance(value, str) or len(value) > 500 or any(ord(c) < 32 for c in value):
        return ''
    try:
        parsed = urlsplit(value)
        if parsed.scheme == 'https' and parsed.hostname and not parsed.username and not parsed.password:
            return value
    except ValueError:
        pass
    return ''


def _upsert_telegram_player(conn, telegram_id, first_name='', avatar='', last_name='', username=''):
    token = 'tg:' + str(telegram_id)
    label = (' '.join(x for x in (str(first_name or '').strip(), str(last_name or '').strip()) if x) or str(username or '').strip())[:32]
    label = label or None
    # Preserve rating, game counters and existing avatar when none is supplied.
    row = conn.execute(
        "INSERT INTO players(token,username,rating,avatar) VALUES(?,?,1200,?) "
        "ON CONFLICT(token) DO UPDATE SET username=CASE WHEN excluded.username=? THEN players.username ELSE excluded.username END, "
        "avatar=CASE WHEN excluded.avatar != '' THEN excluded.avatar ELSE players.avatar END "
        "RETURNING *", (token, label or "Telegram player", safe_avatar(avatar), "Telegram player")).fetchone()
    return token, dict(row)


def ensure_telegram_player(telegram_id, username='', first_name='', avatar='', last_name=''):
    with db_connect() as conn:
        token, _ = _upsert_telegram_player(conn, telegram_id, first_name, avatar, last_name, username)
    with PLAYER_CACHE_LOCK:
        PLAYER_CACHE.pop(token, None)
    return token


def session_digest(raw):
    return 'sha256:' + hashlib.sha256(raw.encode()).hexdigest()


def maintain_sessions():
    # Additive only. Old processes and rollback builds still query the raw key.
    with db_connect() as conn:
        conn.execute('CREATE INDEX IF NOT EXISTS telegram_session_expiry ON telegram_sessions(expires)')
        conn.execute('DELETE FROM telegram_sessions WHERE expires<=?', (time.time(),))


def session_storage_key(raw):
    # Keep the existing key format during the rollback window. The digest-only
    # cutover is opt-in after all readers support both formats.
    return session_digest(raw) if os.getenv('ARENA_DIGEST_ONLY') == '1' else raw


def telegram_auth_token(conn=None):
    auth = request.headers.get('Authorization', '')
    raw = auth[7:] if auth.startswith('Bearer ') else ''
    if not SESSION_TOKEN_RE.fullmatch(raw):
        return ''
    if conn is None:
        with db_connect() as connection:
            return telegram_auth_token(connection)
    row = conn.execute('SELECT player_token FROM telegram_sessions WHERE session_token IN (?,?) AND expires>?',
                       (session_digest(raw), raw, time.time())).fetchone()
    return row['player_token'] if row else ''


def invite_row(invite_id, conn=None):
    if not isinstance(invite_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16}', invite_id):
        return None
    if conn is None:
        with db_connect() as connection:
            return invite_row(invite_id, connection)
    row = conn.execute('SELECT i.*,p.username AS setter_username,o.username AS owner_username,o.rating AS owner_rating FROM telegram_invites i LEFT JOIN players p ON p.token=i.settings_setter LEFT JOIN players o ON o.token=i.owner_token WHERE i.invite_id=?', (invite_id,)).fetchone()
    return dict(row) if row else None


def active_game_snapshot(game):
    """Create an immutable JSON-ready snapshot while the game state lock is held."""
    white_time, black_time = clock_values(game)
    board = game['board']
    return {
        'moves': [move.uci() for move in board.move_stack],
        'state_seq': game.get('state_seq', 0),
        'fen': board.fen(),
        'white_token': game['white_token'],
        'black_token': game['black_token'],
        'white_time': white_time,
        'black_time': black_time,
        'increment': game['increment'],
        'control': game.get('control', '5+0'),
        'rated': bool(game.get('rated', True)),
        'created_at': game.get('created_at', time.time()),
        'result': game.get('result'), 'termination': game.get('termination'),
        'draw_offer': game.get('draw_offer'),
        'saved': bool(game.get('saved')),
        'chat': list(game.get('chat', [])),
        'private_invite_id': game.get('private_invite_id'),
        'tournament_id': game.get('tournament_id'), 'tournament_private': bool(game.get('tournament_private')),
        'v7_series': json.loads(json.dumps(game.get('v7_series'))),
        'started': game.get('started') is not None,
        'revision': game.get('revision', len(board.move_stack)),
        'move_clocks': [list(pair) for pair in game.get('move_clocks', [])],
        'fairplay_times': list(game.get('fairplay_times', [])),
    }


def persist_game_snapshot(game_id, snapshot, connection=None, create=False):
    """Store both views atomically. A cancelled game cannot be recreated by an update."""
    encoded, now = json.dumps(snapshot), time.time()
    invite_id = snapshot.get('private_invite_id')
    if create:
        with (db_connect() if connection is None else nullcontext(connection)) as conn:
            conn.execute('INSERT INTO active_games(game_id,state_json,updated) VALUES(?,?,?)',
                         (game_id, encoded, now))
            if invite_id:
                conn.execute('INSERT INTO private_game_state(game_id,invite_id,state_json,updated) VALUES(?,?,?,?)',
                             (game_id, invite_id, encoded, now))
        return

    params = (encoded, now, game_id)
    sql = 'UPDATE active_games SET state_json=?,updated=? WHERE game_id=?'
    if USE_POSTGRES:
        # state_seq also orders same-ply draws, chat, and resignation. Only an
        # identical write can be repeated after a lost commit acknowledgement.
        sql += """ AND ((COALESCE((state_json::jsonb->>'state_seq')::bigint,0)=?
                  AND COALESCE((state_json::jsonb->>'revision')::bigint,0)<=?
                  AND state_json::jsonb->>'result' IS NULL) OR state_json=?)"""
        params += (snapshot['state_seq']-1, snapshot['revision'], encoded)
        if invite_id:
            sql = 'WITH changed AS (' + sql + """ RETURNING game_id,state_json,updated)
                INSERT INTO private_game_state(game_id,invite_id,state_json,updated)
                SELECT game_id,?,state_json,updated FROM changed
                ON CONFLICT(game_id) DO UPDATE SET state_json=excluded.state_json,updated=excluded.updated"""
            params += (invite_id,)
        with (db_connect(pipeline=True) if connection is None else nullcontext(connection)) as conn:
            cursor = conn.execute(sql, params)
        if cursor.rowcount != 1:
            raise RuntimeError('Game changed or no longer active')
        return

    sql += """ AND COALESCE(json_extract(state_json,'$.revision'),0)<=?
              AND COALESCE(json_extract(state_json,'$.state_seq'),0)<=?"""
    params += (snapshot['revision'], snapshot.get('state_seq',0))
    with (db_connect() if connection is None else nullcontext(connection)) as conn:
        if conn.execute(sql, params).rowcount and invite_id:
            conn.execute('UPDATE private_game_state SET state_json=?,updated=? WHERE game_id=? AND invite_id=?',
                         (encoded, now, game_id, invite_id))


def persist_pending(game_id, snapshot):
    if snapshot.get('result'):
        # Wait for the result preview to leave the critical section before
        # emitting the final rating refresh. Never do database I/O under it.
        with STATE_LOCK:
            game = GAMES.get(game_id)
        if game is None:
            raise RuntimeError('Result awaiting game restoration')
        if not game.get('saved'):
            finish_game(game_id, game, snapshot['result'])
    else:
        persist_game_snapshot(game_id, snapshot)


def persistence_worker():
    next_cleanup = time.monotonic() + 3600
    while True:
        try:
            if time.monotonic() >= next_cleanup:
                next_cleanup = time.monotonic() + 3600
                with db_connect() as conn:
                    conn.execute('DELETE FROM telegram_sessions WHERE expires<=?', (time.time(),))
            if not OUTBOX.step(persist_pending):
                OUTBOX.wake.wait(1)
        except Exception:
            app.logger.exception('Game persistence failed, pending writes retained')
            socketio.sleep(0.1)


def restore_active_games():
    try:
        with db_connect() as conn:
            # Ignore old snapshots that were already committed to history or
            # belong to a cancelled invitation. Keep all legitimate live games.
            rows = conn.execute('''SELECT a.game_id,a.state_json FROM active_games a
                WHERE NOT EXISTS (SELECT 1 FROM history h WHERE h.game_id=a.game_id)
                AND NOT EXISTS (SELECT 1 FROM telegram_invites i WHERE i.game_id=a.game_id AND i.status IN ('cancelled','finished'))''').fetchall()
            chats = {}
            for chat in conn.execute('SELECT game_id,username,message,color,time,avatar FROM (SELECT c.game_id,c.username,c.message,c.color,c.time,c.avatar,c.id,ROW_NUMBER() OVER (PARTITION BY c.game_id ORDER BY c.id DESC) AS rn FROM private_game_chat c JOIN active_games g ON g.game_id=c.game_id) ranked WHERE rn<=200 ORDER BY id').fetchall():
                item = dict(chat)
                chats.setdefault(item.pop('game_id'), []).append(item)
        restore_rows(rows, chats)
    except Exception as exc:
        app.logger.error('Could not restore persistent active games (%s)', type(exc).__name__)
        raise RuntimeError('Active game restoration failed') from None


def valid_pending(candidate, stored):
    """Only promote a newer, replayable snapshot for the same two players."""
    try:
        if any(candidate[k] != stored[k] for k in ('white_token', 'black_token')):
            return False
        if stored.get('result') or candidate.get('saved') or candidate.get('result') not in (None,'1-0','0-1','1/2-1/2'):
            return False
        moves = candidate['moves']
        if not isinstance(moves, list) or candidate['revision'] < len(moves):
            return False
        old = stored.get('revision', len(stored.get('moves', [])))
        if candidate.get('state_seq',0) < stored.get('state_seq',0):
            return False
        if candidate['revision'] < old:
            return False
        if candidate['revision'] == old:
            if moves != stored.get('moves', []):
                return False
            if candidate.get('state_seq',0) <= stored.get('state_seq',0) and not candidate.get('result'):
                return False
        board = chess.Board()
        for uci in moves:
            board.push_uci(uci)
        if candidate.get('private_invite_id') != stored.get('private_invite_id') and 'private_invite_id' in stored:
            return False
        return (candidate['fen'] == board.fen() and isinstance(candidate.get('chat'),list)
                and isinstance(candidate.get('fairplay_times',[]),list)
                and isinstance(candidate.get('move_clocks',[]),list)
                and all(isinstance(pair,list) and len(pair)==2 for pair in candidate.get('move_clocks',[]))
                and type(candidate['increment']) is int and type(candidate.get('state_seq',0)) is int
                and all(math.isfinite(candidate[k]) and candidate[k] >= 0 for k in ('white_time','black_time')))
    except (TypeError, KeyError, AttributeError, ValueError, OverflowError):
        return False


def restore_rows(rows, chats, private=False):
    for row in rows:
        if row['game_id'] in GAMES:
            continue
        try:
            data = json.loads(row['state_json'])
            candidate = OUTBOX.pending.get(row['game_id'])
            if candidate is not None and not USE_POSTGRES:
                if not valid_pending(candidate, data):
                    OUTBOX.quarantine(row['game_id'])
                else:
                    data = candidate
            if not all(isinstance(data.get(k), str) and data[k] for k in ('white_token','black_token')):
                raise ValueError('Missing players')
            if data.get('result') not in (None,'1-0','0-1','1/2-1/2'):
                raise ValueError('Invalid game outcome')
            board = chess.Board()
            for uci in data.get('moves', []):
                board.push_uci(uci)
            game = {
                'state_seq': int(data.get('state_seq',0)), 'board': board, 'white_token': data['white_token'], 'black_token': data['black_token'],
                'white_time': float(data.get('white_time', 0)), 'black_time': float(data.get('black_time', 0)),
                'increment': int(data.get('increment', 0)), 'started': None,
                'created_at': data.get('created_at', time.time()), 'control': data.get('control', '10+0'),
                'chat': data.get('chat', []), 'draw_offer': data.get('draw_offer'),
                'saved': bool(data.get('saved')), 'rated': bool(data.get('rated', True)),
                'result': data.get('result'), 'tournament_id': data.get('tournament_id'), 'tournament_private': bool(data.get('tournament_private')), 'private_invite_id': data.get('private_invite_id'), 'v7_series': data.get('v7_series'),
                'revision': max(len(board.move_stack), int(data.get('revision', len(board.move_stack)))), 'move_clocks': data.get('move_clocks', []), 'fairplay_times': data.get('fairplay_times', [])
            }
            if not all(math.isfinite(game[k]) and game[k] >= 0 for k in ('white_time','black_time')):
                raise ValueError('Invalid clock')
            if private:
                game['private_invite_id'] = row['invite_id']
            if game.get('private_invite_id'):
                if chats.get(row['game_id']):
                    game['chat'] = chats[row['game_id']][-200:]
            if data.get('termination'):
                game['termination'] = data['termination']
            if not game.get('result') and board.is_game_over():
                game['result'] = board.result()
            if private and USE_POSTGRES:
                # Repair legacy private games with no primary active_games row.
                with db_connect() as conn:
                    conn.execute('INSERT INTO active_games(game_id,state_json,updated) VALUES(?,?,?) ON CONFLICT(game_id) DO NOTHING',
                                 (row['game_id'], json.dumps(active_game_snapshot(game)), time.time()))
            if game.get('result') and not game.get('saved'):
                game['_finish_queued'] = True
                queue_snapshot(row['game_id'], active_game_snapshot(game))
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            app.logger.error('Skipping malformed game %s', row['game_id'])
            continue
        GAMES[row['game_id']] = game


def restore_private_games():
    try:
        with db_connect() as conn:
            rows = conn.execute('''SELECT p.game_id,p.state_json,p.invite_id
                    FROM private_game_state p
                    WHERE NOT EXISTS (SELECT 1 FROM history h WHERE h.game_id=p.game_id)
                    AND NOT EXISTS (SELECT 1 FROM telegram_invites i
                        WHERE i.invite_id=p.invite_id AND i.status IN ('cancelled','finished'))''').fetchall()
            chats = {}
            for chat in conn.execute('SELECT game_id,username,message,color,time,avatar FROM (SELECT c.game_id,c.username,c.message,c.color,c.time,c.avatar,c.id,ROW_NUMBER() OVER (PARTITION BY c.game_id ORDER BY c.id DESC) AS rn FROM private_game_chat c JOIN private_game_state g ON g.game_id=c.game_id WHERE NOT EXISTS (SELECT 1 FROM history h WHERE h.game_id=g.game_id)) ranked WHERE rn<=200 ORDER BY id').fetchall():
                item = dict(chat)
                chats.setdefault(item.pop('game_id'), []).append(item)
        restore_rows(rows, chats, private=True)
    except Exception as exc:
        app.logger.error('Could not restore persistent private games (%s)', type(exc).__name__)
        raise RuntimeError('Private game restoration failed') from None


def invite_row_by_game(game_id):
    with db_connect() as conn:
        row = conn.execute('SELECT invite_id FROM telegram_invites WHERE game_id=?', (game_id,)).fetchone()
    return row['invite_id'] if row else None




import arena_tournaments as at84

def v84_tournament_schema():
    with db_connect() as conn: at84.schema(conn)

def initialize_storage():
    started = time.monotonic()
    for label, action in (('schema check', init_db), ('session maintenance', maintain_sessions), ('tournament schema', v84_tournament_schema), ('active game restore', restore_active_games),
                          ('private game restore', restore_private_games)):
        app.logger.warning('Chess Arena startup: %s started', label)
        step = time.monotonic()
        try:
            action()
        except Exception as exc:
            app.logger.error('Chess Arena startup: %s failed (%s)', label, type(exc).__name__)
            raise RuntimeError('Chess Arena storage startup failed: ' + label) from None
        app.logger.warning('Chess Arena startup: %s completed in %.3fs', label, time.monotonic() - step)
    app.logger.warning('Chess Arena storage ready in %.3fs', time.monotonic() - started)


def get_player(token):
    # Player identity/rating changes infrequently; cache avoids two PostgreSQL
    # connections and SELECTs on every move-state broadcast.
    with PLAYER_CACHE_LOCK:
        cached = PLAYER_CACHE.get(token)
        if cached is not None:
            return dict(cached)
    with db_connect() as conn:
        row = conn.execute('SELECT * FROM players WHERE token=?', (token,)).fetchone()
        if row is None:
            conn.execute('INSERT INTO players(token,username,rating) VALUES(?,?,1200) ON CONFLICT(token) DO NOTHING',
                         (token, 'Player-' + token[-5:].upper()))
            row = conn.execute('SELECT * FROM players WHERE token=?', (token,)).fetchone()
        player = dict(row)
    with PLAYER_CACHE_LOCK:
        if len(PLAYER_CACHE) >= 4096:
            PLAYER_CACHE.pop(next(iter(PLAYER_CACHE)))
        PLAYER_CACHE[token] = player
    return dict(player)


def profile_data(token):
    p = get_player(token)
    result = {key: p[key] for key in ('username', 'rating', 'avatar', 'games', 'wins', 'losses', 'draws')}
    result['avatar'] = safe_avatar(result['avatar'])
    result['founder'] = v71_is_owner(token)
    return result


MAX_BOARDS = 3


def player_boards(token):
    return [(gid,g) for gid,g in GAMES.items() if token in (g['white_token'],g['black_token'])
            and not g.get('result') and not g['board'].is_game_over()]


def selected_board(token, data=None):
    boards = player_boards(token)
    gid = (data or {}).get('game_id')
    if not gid and len(boards)==1:return boards[0]
    return next(((key,g) for key,g in boards if key==gid),(None,None))


def may_add_board(token):
    boards=player_boards(token)
    return len(boards)<MAX_BOARDS and not any(g.get('tournament_id') for _,g in boards)


@secure_event('select_board')
def select_board(data):
    with STATE_LOCK:
        token=SID_TOKENS.get(request.sid)
        gid,game=selected_board(token,data)
        if not game:return {'ok':False,'message':'This match is no longer active.'}
        join_room(gid)
        resume_game_clock(game)
        return {'ok':True,'game':game_payload(gid,game,token),'chat':list(game['chat'])}


def game_for_player(token, active_only=True):
    for game_id, game in GAMES.items():
        if token in (game['white_token'], game['black_token']):
            if not active_only or (not game.get('result') and not game['board'].is_game_over()):
                return game_id, game
    return None, None


def resume_game_clock(game):
    # Startup restores the last saved clocks, paused during server downtime.
    # Only an authenticated participant rejoining can restart a restored clock.
    if not game.get('result') and not game['board'].is_game_over() and game.get('started') is None:
        game['started'] = time.monotonic()
        game['_fairplay_skip_next_time']=True


def player_color(game, token):
    if token == game['white_token']:
        return 'white'
    if token == game['black_token']:
        return 'black'
    return None


def clock_values(game, now=None):
    now = time.monotonic() if now is None else now
    white, black = game['white_time'], game['black_time']
    if not game.get('result') and game.get('started') is not None:
        elapsed = max(0.0, now - game['started'])
        if game['board'].turn == chess.WHITE:
            white = max(0.0, white - elapsed)
        else:
            black = max(0.0, black - elapsed)
    return white, black


def game_moves(game):
    board = game['board']
    key = (game.get('revision'), len(board.move_stack), board.peek() if board.move_stack else None)
    if game.get('_notation_key') != key:
        replay = chess.Board()
        result = []
        for move in board.move_stack:
            result.append(replay.san(move))
            replay.push(move)
        game['_notation'] = result
        game['_notation_key'] = key
    return list(game['_notation'])


def move_counts(game):
    # Multiplayer games always start from the initial white-to-move position.
    plies = len(game['board'].move_stack)
    return (plies + 1) // 2, plies // 2


def game_payload(game_id, game, token=None):
    board = game['board']
    white_time, black_time = clock_values(game)
    white_player = get_player(game['white_token'])
    black_player = get_player(game['black_token'])
    white_moves, black_moves = move_counts(game)
    outcome = board.outcome()
    terminal = bool(game.get('result') or outcome)
    data = {
        'game_id': game_id,
        'tournament_id': game.get('tournament_id'),
        'fen': board.fen(),
        'turn': 'white' if board.turn == chess.WHITE else 'black',
        'game_over': terminal,
        'result': game.get('result') or (outcome.result() if outcome else None),
        'white_time': white_time,
        'black_time': black_time,
        'increment': game['increment'],
        'control': game.get('control', '5+0'), 'rated': bool(game.get('rated', True)),
        'white_rating': white_player['rating'],
        'black_rating': black_player['rating'],
        'rating_delta': game.get('rating_delta', 0),
        'termination': game.get('termination', 'Checkmate' if outcome and outcome.winner is not None else 'Draw' if outcome else ''),
        'created_at': game.get('created_at', time.time()),
        'clock_running': not terminal and game.get('started') is not None,
        'moves': game_moves(game), 'white_moves': white_moves, 'black_moves': black_moves,
        'cancel_allowed': not game.get('tournament_id') and white_moves <= 4 and black_moves <= 4,
        'last_move': board.peek().uci() if board.move_stack else None,
        'revision': game.get('revision', len(board.move_stack)),
        'takeback_available': not game.get('tournament_id') and not game.get('rated', True) and bool(board.move_stack) and len(game.get('move_clocks', [])) == len(board.move_stack) and not game.get('result') and not board.is_game_over(),
        'takeback_offer': v75_takeback_view(game),
        'white_name': white_player['username'],
        'black_name': black_player['username'],
        'white_founder': v71_is_owner(game['white_token']),
        'black_founder': v71_is_owner(game['black_token']),
        'spectator_count': v71_spectator_count(game_id),
        'white_avatar': white_player.get('avatar', ''),
        'black_avatar': black_player.get('avatar', ''),
    }
    if game.get('v7_series'):
        data['series'] = v7_series_view(game, {game['white_token']: white_player['username'], game['black_token']: black_player['username']})
    if game.get('private_invite_id') and token in (game['white_token'], game['black_token']):
        data['private_invite_id'] = game['private_invite_id']
    if token:
        data['color'] = player_color(game, token)
        data['draw_state'] = ('sent' if game['draw_offer']==token else 'received') if game.get('draw_offer') else None
    return data


def make_pgn(game):
    pgn_game = chess.pgn.Game()
    pgn_game.headers['Event'] = 'Chess Arena'
    pgn_game.headers['Site'] = os.environ.get('SITE_URL', 'https://sourabhclub.github.io/Telegram-chess-bot/').rstrip('/')
    pgn_game.headers['Date'] = time.strftime('%Y.%m.%d', time.localtime(game.get('created_at', time.time())))
    pgn_game.headers['Round'] = '1'
    pgn_game.headers['White'] = get_player(game['white_token'])['username']
    pgn_game.headers['Black'] = get_player(game['black_token'])['username']
    pgn_game.headers['TimeControl'] = game.get('control', '?')
    pgn_game.headers['Result'] = game.get('result') or game['board'].result()
    node = pgn_game
    replay = chess.Board()
    for move in game['board'].move_stack:
        node = node.add_variation(move)
        replay.push(move)
    exporter = chess.pgn.StringExporter(headers=True, variations=False, comments=False)
    return pgn_game.accept(exporter)


class GameWriteError(Exception):
    pass


def require_available(game):
    if game and game.get('_saving'):
        raise GameWriteError('Match update in progress. Please retry.')


def staged_game(game, *, position=False):
    """Keep the last committed position visible to readers during a Neon write."""
    require_available(game)
    staged = dict(game)
    if position:
        staged['board'] = game['board'].copy()
        staged['move_clocks'] = list(game.get('move_clocks', []))
        staged['fairplay_times'] = list(game.get('fairplay_times', []))
    return staged


def commit_game(game_id, staged):
    """Called under STATE_LOCK. Serialize writes per match, never across matches."""
    live = GAMES[game_id]
    require_available(live)
    staged['state_seq'] = live.get('state_seq', 0) + 1
    snapshot = active_game_snapshot(staged)
    if USE_POSTGRES:
        # Release the single event-handler lock while the candidate is private.
        # The timer and other mutations skip this match until commit completes.
        live['_saving'] = True
        before = time.monotonic()
        STATE_LOCK.release()
        try:
            try:
                persist_game_snapshot(game_id, snapshot)
            except Exception:
                # A transport failure may happen after COMMIT. Confirm the
                # exact snapshot on a fresh transaction before reporting failure.
                with db_connect() as conn:
                    row = conn.execute('SELECT state_json FROM active_games WHERE game_id=?', (game_id,)).fetchone()
                if not row or row['state_json'] != json.dumps(snapshot):
                    raise
        except Exception as exc:
            app.logger.warning('Game write failed for %s (%s)', game_id, type(exc).__name__)
            raise GameWriteError('Match update could not be confirmed. Reconnect and retry.') from exc
        finally:
            STATE_LOCK.acquire()
            live.pop('_saving', None)
        if staged.get('started') is not None and staged['revision'] != live.get('revision',0):
            # Do not charge the next player for the database round trip.
            staged['started'] += time.monotonic() - before
    for key in live.keys() - staged.keys():
        live.pop(key, None)
    live.update(staged)
    if not USE_POSTGRES or snapshot.get('result'):
        # In PostgreSQL the active row itself survives a lost worker. Startup
        # requeues terminal rows until history and ratings commit together.
        queue_snapshot(game_id, snapshot)
    return live


def broadcast_state(game_id, game):
    # Legal nonterminal moves and takebacks share one ordered journal.
    game = commit_game(game_id, game)
    payload = game_payload(game_id, game)
    socketio.emit('game_state', payload, to=game_id)
    arena23_gallery_push(game_id, game, payload)


def finish_game_fast(game_id, game, result):
    '''Notify both players immediately; persist ratings/history off the game event path.'''
    if game.get('saved') or game.get('_finish_queued'):
        return
    game['_finish_queued'] = True
    if game.get('v7_series'):
        game['v7_series'] = copy.deepcopy(game['v7_series'])
    v7_series_finish(game, result)
    game['result'] = result
    game['started'] = None
    game['draw_offer'] = None
    game.pop('takeback_offer', None)

    game = commit_game(game_id, game)
    # Compute the expected rating delta from the already-cached player records.
    # This keeps the result popup immediate; the durable transaction follows in a worker.
    try:
        white = get_player(game['white_token'])
        black = get_player(game['black_token'])
        score = 1.0 if result == '1-0' else 0.0 if result == '0-1' else 0.5
        expected = 1 / (1 + 10 ** ((black['rating'] - white['rating']) / 400))
        game['rating_delta'] = round(24 * (score - expected)) if game.get('rated', True) else 0
    except Exception:
        game['rating_delta'] = 0
        app.logger.exception('Could not calculate immediate rating preview for %s', game_id)

    for player_token in (game['white_token'], game['black_token']):
        player_sid = SESSIONS.get(player_token)
        if player_sid:
            payload = game_payload(game_id, game, player_token)
            payload['game_over'] = True
            payload['result'] = result
            socketio.emit('game_finished', payload, to=player_sid)

    arena23_gallery_push(game_id, game, game_payload(game_id, game))
    # Only spectators receive the room terminal state; players already received their personal result.
    viewers = [sid for sid, gid in list(V71_VIEWERS.items()) if gid == game_id]
    if viewers:
        payload = game_payload(game_id, game)
        for sid in viewers:
            socketio.emit('game_state', payload, to=sid)


def finish_game(game_id, game, result):
    # Durable completion is serialized independently of the real-time game event path.
    with FINISH_LOCK:
        if game.get('saved'):
            return
        white_token, black_token = game['white_token'], game['black_token']
        white_player, black_player = get_player(white_token), get_player(black_token)
        score = 1.0 if result == '1-0' else 0.0 if result == '0-1' else 0.5
        expected_white = 1 / (1 + 10 ** ((black_player['rating'] - white_player['rating']) / 400))
        delta = round(24 * (score - expected_white)) if game.get('rated', True) else 0

        tournament_notice = None
        # One transaction prevents duplicate rating/stat updates for a game id.
        with db_connect() as conn:
            existing = conn.execute('SELECT id FROM history WHERE game_id=? LIMIT 1', (game_id,)).fetchone()
            if existing is None:
                conn.execute('''UPDATE players SET games=games+1, wins=wins+?, losses=losses+?,
                                draws=draws+?, rating=rating+? WHERE token=?''',
                             (int(score == 1), int(score == 0), int(score == 0.5), delta, white_token))
                conn.execute('''UPDATE players SET games=games+1, wins=wins+?, losses=losses+?,
                                draws=draws+?, rating=rating+? WHERE token=?''',
                             (int(score == 0), int(score == 1), int(score == 0.5), -delta, black_token))
                conn.execute('''INSERT INTO history(game_id,white_token,black_token,white_name,black_name,
                                result,pgn,control,created,final_fen,white_rating,black_rating,rated)
                                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                             (game_id, white_token, black_token, white_player['username'],
                              black_player['username'], result, make_pgn(game), game.get('control', ''),
                              game.get('created_at', time.time()), game['board'].fen(),
                              white_player['rating'] + delta, black_player['rating'] - delta,
                              int(bool(game.get('rated', True)))) )
                conn.execute('SAVEPOINT fairplay_enqueue')
                try:
                    fairplay.enqueue(conn,game_id,game,white_player['rating'],black_player['rating'],v71_is_owner)
                except Exception:
                    conn.execute('ROLLBACK TO SAVEPOINT fairplay_enqueue')
                    app.logger.warning('Fair Play queue unavailable; game history retained')
                finally:
                    conn.execute('RELEASE SAVEPOINT fairplay_enqueue')
            else:
                delta = 0

            v6_rate_completed(game_id, game, result, conn)
            conn.execute('DELETE FROM active_games WHERE game_id=?', (game_id,))
            if game.get('private_invite_id'):
                completed = active_game_snapshot(game)
                completed['saved'] = True
                conn.execute('UPDATE private_game_state SET state_json=?,updated=? WHERE game_id=?',
                             (json.dumps(completed), time.time(), game_id))
                conn.execute("UPDATE telegram_invites SET status='finished' WHERE invite_id=?", (game['private_invite_id'],))
            if game.get('tournament_id'):
                tournament_notice=at84.finish(conn,game_id,result,USE_POSTGRES)

        if game.get('private_invite_id'):
            worker = sys.modules.get('bot')
            if worker and hasattr(worker, 'wake_card_worker'):
                worker.wake_card_worker()
        if tournament_notice:
            try:v84_notify_tournament(tournament_notice)
            except Exception:app.logger.warning('Tournament notification unavailable')

        with PLAYER_CACHE_LOCK:
            PLAYER_CACHE.pop(white_token, None)
            PLAYER_CACHE.pop(black_token, None)

        game['result'] = result
        game['rating_delta'] = delta
        game['started'] = None
        game['draw_offer'] = None
        game['saved'] = True
        game['_finished_at'] = time.monotonic()

        # Send final authoritative rating values after the durable transaction.
        for player_token in (white_token, black_token):
            player_sid = SESSIONS.get(player_token)
            if player_sid:
                payload = game_payload(game_id, game, player_token)
                payload['game_over'] = True
                payload['result'] = result
                socketio.emit('game_finished', payload, to=player_sid)


def expire_in_background(game_id, game):
    with STATE_LOCK:
        try:
            if GAMES.get(game_id) is game and not game.get('result') and not game.get('_saving'):
                expire_clock(game_id, game)
        except GameWriteError:
            game['_retry_timeout'] = time.monotonic() + 2
        finally:
            game.pop('_expiring', None)


def expire_clock(game_id, game):
    game = staged_game(game)
    white, black = clock_values(game)
    game['white_time'], game['black_time'] = (0.0, black) if game['board'].turn == chess.WHITE else (white, 0.0)
    winner = not game['board'].turn
    game['termination'] = 'Time expired'
    result = '1/2-1/2' if game['board'].has_insufficient_material(winner) else ('1-0' if winner else '0-1')
    finish_game_fast(game_id, game, result)


def evict_finished(now):
    for gid, game in list(GAMES.items()):
        if game.get('saved') and now - game.setdefault('_finished_at', now) >= FINISHED_TTL:
            GAMES.pop(gid, None)
            REMATCH_REQUESTS.pop(gid, None)
            socketio.close_room(gid, namespace='/')
            for sid, viewed in list(V71_VIEWERS.items()):
                if viewed == gid:
                    v71_set_spectator(sid)


def timer_worker():
    global TIMER_HEARTBEAT
    next_expiry_check = 0.0
    while True:
        socketio.sleep(0.2)
        TIMER_HEARTBEAT = time.monotonic()
        try:
            next_expiry_check = timer_tick(next_expiry_check)
        except Exception:
            app.logger.exception('Clock tick interrupted, retrying')
            socketio.sleep(1)


def timer_tick(next_expiry_check):
    if time.monotonic() >= next_expiry_check:
        next_expiry_check = time.monotonic() + 30
        with STATE_LOCK:
            evict_finished(TIMER_HEARTBEAT)
            expired = [sid for sid, expires in SID_EXPIRES.items() if expires <= time.time()]
        for sid in set(expired + expired_pending_sockets()):
            # Recheck pending status before disconnecting to avoid expiring a new login.
            if sid in expired or sid not in SID_TOKENS:
                socketio.server.disconnect(sid, namespace='/')
    with STATE_LOCK:
        now = time.monotonic()
        for game_id, game in list(GAMES.items()):
            if game.get('_saving'):
                continue
            offer = game.get('takeback_offer')
            if offer and offer['expires'] <= time.time():
                game.pop('takeback_offer', None)
                socketio.emit('v75_takeback_state', {'game_id': game_id, 'offer': None, 'message': 'Takeback request expired.'}, to=game_id)
            if game.get('result') or game.get('started') is None:
                continue
            white_time, black_time = clock_values(game, now)
            if (white_time if game['board'].turn else black_time) <= 0:
                if not USE_POSTGRES:
                    expire_clock(game_id, game)
                elif not game.get('_expiring') and now >= game.get('_retry_timeout',0):
                    game['_expiring'] = True
                    socketio.start_background_task(expire_in_background, game_id, game)
    return next_expiry_check


def compatible(a, b):
    return a['control'] == b['control'] and a.get('rated', True) == b.get('rated', True) and not (a['side'] == b['side'] and a['side'] in ('white', 'black'))


def assigned_colors(a, b):
    if a['side'] == 'white': return 'white', 'black'
    if a['side'] == 'black': return 'black', 'white'
    if b['side'] == 'white': return 'black', 'white'
    if b['side'] == 'black': return 'white', 'black'
    return ('white', 'black') if secrets.randbelow(2) == 0 else ('black', 'white')


def v7_new_series(a, b, length):
    if type(length) is not int or length not in (3, 5, 7, 10):
        return None
    return {'limit': length, 'players': [a,b], 'scores': [0.0,0.0], 'round': 1,
            'counted': False, 'complete': False, 'next_started': False}

def v7_series_finish(game, result):
    series = game.get('v7_series')
    if not series or series.get('counted') or result not in ('1-0','0-1','1/2-1/2'):
        return
    white_score = 1.0 if result == '1-0' else 0.0 if result == '0-1' else 0.5
    i = series['players'].index(game['white_token'])
    series['scores'][i] += white_score
    series['scores'][1-i] += 1-white_score
    series['counted'] = True
    series['complete'] = max(series['scores']) > series['limit']/2 or series['round'] >= series['limit']

def v7_series_view(game, names):
    s = game.get('v7_series')
    if not s:
        return None
    return {'limit': s['limit'], 'round': s['round'], 'complete': bool(s['complete']),
            'scores': [{'name': names[t], 'score': s['scores'][i], 'color': 'white' if t == game['white_token'] else 'black'}
                       for i,t in enumerate(s['players'])]}

def start_game(token_a, token_b, prefs_a, prefs_b, sid_a, sid_b, private_invite_id=None, v7_series=None):
    game_id = secrets.token_urlsafe(8)
    white_token, black_token = (token_a, token_b) if assigned_colors(prefs_a, prefs_b) == ('white', 'black') else (token_b, token_a)
    parsed_control = parse_control(prefs_a['control'])
    if not parsed_control:
        raise ValueError('Invalid time control')
    initial, increment = parsed_control
    game = {
        'board': chess.Board(), 'white_token': white_token, 'black_token': black_token,
        'white_time': float(initial), 'black_time': float(initial), 'increment': increment,
        'started': time.monotonic(), 'created_at': time.time(), 'control': prefs_a['control'], 'chat': [],
        'draw_offer': None, 'saved': False, 'private_invite_id': private_invite_id,
        'rated': bool(prefs_a.get('rated', True)), 'revision': 0, 'move_clocks': [],
    }
    if v7_series:
        game['v7_series'] = v7_series
    if private_invite_id:
        # Publish the match only after the invitation and both snapshots commit.
        with db_connect() as conn:
            cur = conn.execute("UPDATE telegram_invites SET status='started',game_id=? WHERE invite_id=? "
                               "AND status='waiting' AND game_id IS NULL AND owner_ready=1 AND opponent_ready=1 AND created>=?",
                               (game_id, private_invite_id, time.time()-86400))
            if cur.rowcount != 1:
                raise ValueError('challenge_already_started')
            persist_game_snapshot(game_id, active_game_snapshot(game), connection=conn, create=True)
        GAMES[game_id] = game
    else:
        persist_game_snapshot(game_id, active_game_snapshot(game), create=True)
        GAMES[game_id] = game
    # Do not charge either player for the database commit before delivery.
    game['started'] = time.monotonic()
    v71_set_spectator(sid_a)
    v71_set_spectator(sid_b)
    join_room(game_id, sid=sid_a)
    join_room(game_id, sid=sid_b)
    socketio.emit('match_found', game_payload(game_id, game, token_a), to=sid_a)
    socketio.emit('match_found', game_payload(game_id, game, token_b), to=sid_b)
    return game_id


def try_match(token):
    prefs = WAITING.get(token)
    sid = SESSIONS.get(token)
    if not prefs or not sid:
        return False
    for opponent_token, opponent_prefs in list(WAITING.items()):
        opponent_sid = SESSIONS.get(opponent_token)
        if opponent_token != token and opponent_sid and compatible(prefs, opponent_prefs):
            if not may_add_board(token) or not may_add_board(opponent_token):continue
            if any(opponent_token in (g['white_token'],g['black_token']) for _,g in player_boards(token)):continue
            if staff_restricted([token,opponent_token]):continue
            WAITING.pop(token, None)
            WAITING.pop(opponent_token, None)
            start_game(token, opponent_token, prefs, opponent_prefs, sid, opponent_sid)
            return True
    return False


@app.get('/')
def home():
    return jsonify({'name': 'Chess Arena', 'status': 'online'})


HEALTH_LOCK = threading.Lock()
HEALTH_RESULT = None
HEALTH_UNTIL = 0.0


@app.get('/public/pgn/<game_id>')
def public_pgn_download(game_id):
    # Completed public games only; no player tokens or chat data returned.
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', game_id):
        return jsonify({'error': 'Invalid game ID'}), 400
    with db_connect() as conn:
        row = conn.execute('SELECT pgn FROM history WHERE game_id=? ORDER BY id DESC LIMIT 1', (game_id,)).fetchone()
    pgn = row['pgn'] if row else None
    if not pgn:
        # The finish notification precedes the durable history transaction. The
        # committed terminal game is already public; permit export during that
        # short window without allowing the public route to expose live games.
        with STATE_LOCK:
            game = GAMES.get(game_id)
            if game and game.get('result') in ('1-0', '0-1', '1/2-1/2'):
                pgn = make_pgn(game)
    if not pgn:
        return jsonify({'error': 'PGN unavailable'}), 404
    return Response(pgn, content_type='application/x-chess-pgn; charset=utf-8', headers={'Content-Disposition': f'attachment; filename="Chess_Arena_{game_id}.pgn"', 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


@app.get('/health')
def health():
    global HEALTH_RESULT, HEALTH_UNTIL
    # Cache only a short-lived health result, never an authentication decision.
    # A flood cannot make each probe consume another PostgreSQL connection.
    if HEALTH_RESULT is not None and time.monotonic() < HEALTH_UNTIL:
        body, code = HEALTH_RESULT
        return jsonify(body), code
    if not HEALTH_LOCK.acquire(blocking=False):
        return jsonify({'status': 'checking'}), 503, {'Retry-After': '1'}
    try:
        if HEALTH_RESULT is not None and time.monotonic() < HEALTH_UNTIL:
            body, code = HEALTH_RESULT
            return jsonify(body), code
        body = {'database': 'postgresql' if USE_POSTGRES else 'sqlite',
                'persistent_storage': bool(USE_POSTGRES)}
        try:
            with db_connect() as conn:
                conn.execute('SELECT 1').fetchone()
            body['storage'] = status = OUTBOX.status()
            body['timer_alive'] = time.monotonic() - TIMER_HEARTBEAT < 30
            body['fairplay_configured'] = bool(fairplay.engine_command()) and os.getenv('ARENA_FAIRPLAY_ENABLED','1') != '0'
            healthy = status['alive'] and body['timer_alive'] and not status['journal_errors']
            body['status'], code = ('ok', 200) if healthy else ('degraded', 503)
            if status['retrying'] and healthy:
                body['status'] = 'retrying'
        except Exception as exc:
            app.logger.warning('Health check failed (%s)', type(exc).__name__)
            body.update(status='error', database_connected=False)
            code = 503
        HEALTH_RESULT = (body, code)
        HEALTH_UNTIL = time.monotonic() + 3
        return jsonify(body), code
    finally:
        HEALTH_LOCK.release()


def is_public_live_game(game):
    return not game.get('result') and not game['board'].is_game_over()


def public_games_list():
    items = []
    for game_id, game in GAMES.items():
        if not is_public_live_game(game):
            continue
        white = get_player(game['white_token'])
        black = get_player(game['black_token'])
        wt, bt = clock_values(game)
        board = game['board']
        last_san = ''
        if board.move_stack:
            previous = board.copy(stack=1)
            last = previous.pop()
            last_san = previous.san(last)
        items.append({
            'fen': board.fen(), 'white_time': wt, 'black_time': bt, 'last_san': last_san,
            'revision': game.get('revision', len(board.move_stack)), 'clock_running': game.get('started') is not None,
            'game_id': game_id, 'white': white['username'], 'black': black['username'],
            'white_rating': white['rating'], 'black_rating': black['rating'],
            'white_avatar': white.get('avatar', ''), 'black_avatar': black.get('avatar', ''),
            'control': game['control'], 'rated': bool(game.get('rated', True)),
            'turn': 'White' if game['board'].turn else 'Black',
            'moves': len(game['board'].move_stack),
            'spectator_count': v71_spectator_count(game_id), 'featured': V77_FEATURED==game_id,
            'white_founder': v71_is_owner(game['white_token']), 'black_founder': v71_is_owner(game['black_token']),
        })
    return sorted(items,key=lambda x:not x.get("featured"))


def arena_repeat_registration(data):
    sid=request.sid
    current=SID_TOKENS.get(sid)
    if not current or SESSIONS.get(current)!=sid or SID_EXPIRES.get(sid,0)<=time.time():
        emit('session_invalid',{'message':'Session expired. Reopen Chess Arena.'})
        return
    try:
        player_profile=profile_data(current)
    except Exception:
        emit('session_retry',{'message':'Session storage temporarily unavailable.'})
        return
    with STATE_LOCK:
        if SID_TOKENS.get(sid)!=current or SESSIONS.get(current)!=sid:return
        emit('session_ready',{'board_count':len(player_boards(current)),'profile':player_profile,'challenge_action_v1':True,'challenge_push_v72':True,'v71':True,'v75':True,'arena_link_v1':True})
        gid,g=selected_board(current,{'game_id':data.get('resume_game_id')})
        if not gid:gid,g=game_for_player(current)
        if gid:
            join_room(gid,sid=sid)
            emit('resume_game',game_payload(gid,g,current))
            emit('chat_history',list(g.get('chat',[])))
        elif current in WAITING:
            emit('waiting',{'message':'Waiting for an opponent'})

@secure_event('arena_link_probe')
def arena_link_probe(data):
    # Probe reads only the requesting player's revision. No database or board rebuild.
    gid = data.get('game_id') if isinstance(data, dict) else None
    if not isinstance(gid, str) or not gid:
        return {'ok': True}
    with STATE_LOCK:
        g = GAMES.get(gid)
        token = SID_TOKENS.get(request.sid)
        if not token or not g:
            return {'ok': True, 'missing': True}
        if token not in (g['white_token'], g['black_token']):
            with V71_VIEW_LOCK:
                if V71_VIEWERS.get(request.sid) != gid:
                    return {'ok': True, 'missing': True}
        return {'ok': True, 'refresh': bool(g.get('result')) or
                data.get('revision') != g.get('revision', len(g['board'].move_stack))}


@secure_event('register_player')
def register_player(data):
    token = (data or {}).get('player_token', '')
    if not isinstance(token, str) or not (GUEST_TOKEN_RE.fullmatch(token) or SESSION_TOKEN_RE.fullmatch(token)):
        emit('error_message', {'message': 'Invalid player session. Reopen Chess Arena.'})
        return
    if request.sid in SID_TOKENS:
        return arena_repeat_registration(data)
    started = time.monotonic()
    try:
        tg_session = None
        if SESSION_TOKEN_RE.fullmatch(token):
            tg_session=v76_auth_consume(token)
            if tg_session is None:
                with db_connect() as conn:
                    tg_session = conn.execute(
                        'SELECT s.player_token,s.expires,p.username,p.rating,p.avatar,p.games,p.wins,p.losses,p.draws '
                        'FROM telegram_sessions s JOIN players p ON p.token=s.player_token '
                        'WHERE s.session_token IN (?,?) AND s.expires>?', (session_digest(token), token, time.time())).fetchone()
        if tg_session:
            token = tg_session['player_token']
            expires = float(tg_session['expires'])
            player_profile = {key: tg_session[key] for key in ('username', 'rating', 'avatar', 'games', 'wins', 'losses', 'draws')}
            player_profile['avatar'] = safe_avatar(player_profile['avatar'])
        elif GUEST_TOKEN_RE.fullmatch(token):
            expires = float('inf')
            player_profile = profile_data(token)
        else:
            emit('session_invalid', {'message': 'Telegram session expired. Reopen Chess Arena.'})
            return
    except Exception:
        app.logger.exception('Player registration storage unavailable')
        emit('session_retry', {'message': 'Session storage is temporarily unavailable.'})
        return
    sid = request.sid
    app.logger.info('Player registration storage completed in %.3fs', time.monotonic() - started)
    v76_ensure_fairplay_worker()
    with STATE_LOCK:
        # Storage may complete after the transport disappeared. Never let a
        # stale registration replace a newly reconnected player.
        if not socketio.server.manager.is_connected(sid, '/'):
            return
        if sid in SID_TOKENS:
            # Another registration on this same transport already completed.
            # First request emits the session and authoritative game snapshot.
            return
        old_sid = SESSIONS.get(token)
        if old_sid and old_sid != sid:
            # An older pending transport may finish its DB lookup after a newer
            # transport has already registered. Do not kick the newer session.
            if SOCKET_CONNECTIONS.get(sid, 0) < SOCKET_CONNECTIONS.get(old_sid, 0):
                emit('session_replaced', {})
                socketio.server.disconnect(sid, namespace='/')
                return
            SID_TOKENS.pop(old_sid, None)
            SID_EXPIRES.pop(old_sid, None)
            SID_V10_REVISION.discard(old_sid)
            # Explicit replacement differs from a transient network failure.
            socketio.emit('session_replaced', {}, to=old_sid)
            socketio.server.disconnect(old_sid, namespace='/')
        SESSIONS[token] = sid
        SID_TOKENS[sid] = token
        SID_EXPIRES[sid] = expires
        if type(data.get('protocol')) is int and data['protocol'] == 10:
            SID_V10_REVISION.add(sid)
        player_profile['founder'] = v71_is_owner(token)
        boards=player_boards(token)
        emit('session_ready', {'board_count':len(boards),'profile': player_profile, 'challenge_action_v1': True, 'challenge_push_v72': True, 'v71': True, 'v75': True, 'arena_link_v1': True})
        requested_game_id = (data or {}).get('resume_game_id', '')
        for board_id, active in boards:
            join_room(board_id,sid=sid)
            resume_game_clock(active)
        game_id,game=next(((gid,g) for gid,g in boards if gid==requested_game_id),boards[0] if boards else (None,None))
        if game_id:
            emit('resume_game', game_payload(game_id, game, token))
            emit('chat_history', list(game['chat']))
        elif requested_game_id and requested_game_id in GAMES and token in (GAMES[requested_game_id]['white_token'], GAMES[requested_game_id]['black_token']):
            finished = GAMES[requested_game_id]
            emit('resume_game', game_payload(requested_game_id, finished, token))
            emit('chat_history', list(finished.get('chat', [])))
        elif token in WAITING:
            emit('waiting', {'message': 'Waiting for an opponent'})
            try_match(token)
            return
        elif not requested_game_id:
            return
        elif requested_game_id in GAMES:
            emit('v71_resume_missing',{'game_id':requested_game_id})
            return
        # Resume active/queued/in-memory games entirely under the state lock.
        if game_id or token in WAITING or requested_game_id in GAMES:
            return
    send_saved_match(sid, token, requested_game_id)


@secure_event('resume_saved_match')
def resume_saved_match(data):
    sid = request.sid
    token = SID_TOKENS.get(sid)
    gid = (data or {}).get('game_id')
    if token and isinstance(gid, str) and 0 < len(gid) <= 96:
        send_saved_match(sid, token, gid)


def send_saved_match(sid, token, requested_game_id):
    # Read history without holding up moves. Recheck identity after the query.
    try:
        restored=v71_finished_resume(token,requested_game_id)
        with STATE_LOCK:
            if SID_TOKENS.get(sid)!=token or SESSIONS.get(token)!=sid or selected_board(token,{'game_id':requested_game_id})[0]:
                return
            if restored:
                emit('resume_game',restored)
            else:
                emit('v71_resume_missing',{'game_id':requested_game_id})
    except Exception:
        emit('v71_resume_error',{'game_id':requested_game_id})



@secure_event('find_match')
def find_match(data=None):
    data = data or {}
    sid = request.sid
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        if not token:
            emit('error_message', {'message': 'Session is still initializing.'})
            return
        game_id, game = game_for_player(token)
        requested_game_id = data.get('resume_game_id', '')
        if game_id and data.get('additional') is True:
            if not may_add_board(token):
                emit('action_error',{'action':'find_match','message':'Up to three boards, excluding tournaments.'})
                return
        elif game_id:
            if requested_game_id == game_id:
                resume_game_clock(game)
                join_room(game_id, sid=sid)
                emit('resume_game', game_payload(game_id, game, token))
            else:
                emit('error_message', {'message': 'You have an active game in another tab. Return to that tab to reconnect, or finish that game first.'})
            return
        if staff_match_block([token],'find_match'):return
        control, side = data.get('control', '5+0'), data.get('side', 'random')
        rated = bool(data.get('rated', True))
        if not parse_control(control) or side not in ('white', 'black', 'random'):
            emit('error_message', {'message': 'Invalid time control or side.'})
            return
        WAITING[token] = {'control': control, 'side': side, 'rated': rated}
        if not try_match(token):
            emit('waiting', {'message': 'Waiting for an opponent', 'control': control, 'side': side})


@secure_event('join_game')
def join_game(data):
    sid = request.sid
    game_id = (data or {}).get('game_id')
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game = GAMES.get(game_id)
        if not token or not game or token not in (game['white_token'], game['black_token']):
            if token and not game:
                emit('v71_resume_missing', {'game_id': game_id})
            else:
                emit('error_message', {'message': 'Game not found for this player.'})
            return
        resume_game_clock(game)
        join_room(game_id)
        emit('game_state', game_payload(game_id, game, token))
        emit('chat_history', list(game['chat']))


def v10_revision_valid(data, current, required=False):
    if 'revision' not in data:
        return not required
    return type(data['revision']) is int and data['revision'] == current


@secure_event('make_move')
def make_move(data):
    data = data or {}
    sid = request.sid
    game_id = data.get('game_id')
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game = GAMES.get(game_id)
        if not game or not token or token not in (game['white_token'], game['black_token']):
            emit('error_message', {'message': 'Game/session unavailable. Reconnect.'})
            return
        board = game['board']
        side = player_color(game, token)
        if game.get('result') or board.is_game_over():
            emit('error_message', {'message': 'This game is already over.'})
            return
        white_time, black_time = clock_values(game)
        if (white_time if board.turn else black_time) <= 0:
            expire_clock(game_id, game)
            return
        expected_turn = chess.WHITE if side == 'white' else chess.BLACK
        if board.turn != expected_turn:
            emit('error_message', {'message': 'Not your turn.'})
            return
        try:
            move = chess.Move.from_uci(data.get('move', ''))
        except (ValueError, TypeError):
            emit('error_message', {'message': 'Invalid move format.'})
            return
        if move not in board.legal_moves:
            emit('error_message', {'message': 'Illegal move.'})
            return
        if not v10_revision_valid(data, game.get('revision', len(board.move_stack)), sid in SID_V10_REVISION):
            emit('error_message', {'message': 'Position changed. Reconnect to the current position.'})
            return
        game = staged_game(game, position=True)
        board = game['board']
        if not game.get('rated', True):
            clocks = game.setdefault('move_clocks', [])
            # Existing pre-V7.5 games cannot restore clocks for old moves.
            if len(clocks) == len(board.move_stack):
                clocks.append([white_time, black_time])
        times=game.setdefault('fairplay_times',[])
        if len(times)==len(board.move_stack) and len(times)<fairplay.MAX_PLIES:
            # Missing / resumed positions and exempt owner move timings are never inferred.
            elapsed=None
            if not game.pop('_fairplay_skip_next_time',False) and not v71_is_owner(token) and game.get('started') is not None:
                elapsed=max(0.0,game[side+'_time']-(white_time if side=='white' else black_time))
            times.append(round(elapsed,3) if elapsed is not None else None)
        game['revision'] = game.get('revision', len(board.move_stack)) + 1
        game['white_time'], game['black_time'] = white_time, black_time
        if side == 'white': game['white_time'] += game['increment']
        else: game['black_time'] += game['increment']
        board.push(move)
        cleared_takeback = game.pop('takeback_offer', None)
        cleared_draw = game.get('draw_offer')
        game['draw_offer'] = None
        outcome = board.outcome()
        game['started'] = None if outcome else time.monotonic()
        if outcome:
            finish_game_fast(game_id, game, outcome.result())
        elif len(board.move_stack) >= 8 and board.is_repetition(3):
            game['termination'] = 'Threefold repetition'
            finish_game_fast(game_id, game, '1/2-1/2')
        else:
            broadcast_state(game_id, game)
        if cleared_takeback:
            socketio.emit('v75_takeback_state', {'game_id': game_id, 'offer': None, 'message': 'Takeback request cleared by a move.'}, to=game_id)
        if cleared_draw:
            socketio.emit('draw_offer_cancelled', {'game_id':game_id, 'message': 'Draw offer cleared after a move.'}, to=game_id)


def v75_takeback_view(game):
    offer = game.get('takeback_offer')
    if not offer or offer['expires'] <= time.time() or game.get('result'):
        return None
    return {key: offer[key] for key in ('id', 'color', 'plies', 'expires')}


def v75_takeback_error(action, message):
    emit('action_error', {'action': action, 'message': message})
    return {'ok': False, 'message': message}


@secure_event('v75_takeback_request')
def v75_takeback_request(data):
    data = data if isinstance(data, dict) else {}
    token = SID_TOKENS.get(request.sid)
    game_id = data.get('game_id')
    with STATE_LOCK:
        game = GAMES.get(game_id)
        require_available(game)
        side = player_color(game, token) if game and token and SESSIONS.get(token)==request.sid else None
        if not side or game.get('result') or game['board'].is_game_over() or game.get('rated', True) or game.get('tournament_id'):
            return v75_takeback_error('v75_takeback_request', 'Takeback is available only in active casual matches.')
        board = game['board']
        revision = game.get('revision', len(board.move_stack))
        if type(data.get('revision')) is not int or data['revision'] != revision:
            return v75_takeback_error('v75_takeback_request', 'Position changed. Try again.')
        if not board.move_stack or len(game.get('move_clocks', [])) != len(board.move_stack):
            return v75_takeback_error('v75_takeback_request', 'No supported previous move to take back.')
        # Rewind to just before the requester's most recent move: one ply if
        # the opponent is to move, otherwise two plies (only with consent).
        plies = 2 if board.turn == (side == 'white') else 1
        if len(board.move_stack) < plies:
            return v75_takeback_error('v75_takeback_request', 'You have not made a move yet.')
        now = time.time()
        if v75_takeback_view(game):
            return v75_takeback_error('v75_takeback_request', 'A takeback request is already pending.')
        last = game.setdefault('takeback_request_times', {})
        if now - last.get(side, 0) < 15:
            return v75_takeback_error('v75_takeback_request', 'Wait a few seconds before requesting again.')
        opponent = game['black_token'] if side == 'white' else game['white_token']
        if not SESSIONS.get(opponent):
            return v75_takeback_error('v75_takeback_request', 'Your opponent is offline.')
        last[side] = now
        game['takeback_offer'] = {'id': secrets.token_urlsafe(9), 'color': side, 'plies': plies, 'expires': now+25, 'revision': revision}
        socketio.emit('v75_takeback_state', {'game_id': game_id, 'offer': v75_takeback_view(game)}, to=game_id)
        return {'ok': True}


@secure_event('v75_takeback_response')
def v75_takeback_response(data):
    data = data if isinstance(data, dict) else {}
    token = SID_TOKENS.get(request.sid)
    game_id = data.get('game_id')
    with STATE_LOCK:
        game = GAMES.get(game_id)
        require_available(game)
        side = player_color(game, token) if token and game and SESSIONS.get(token)==request.sid else None
        if not side or game.get('result') or game['board'].is_game_over() or game.get('rated', True) or game.get('tournament_id'):
            return v75_takeback_error('v75_takeback_response', 'Takeback unavailable.')
        offer = game.get('takeback_offer')
        board = game['board']
        revision = game.get('revision', len(board.move_stack))
        if not offer or offer['id'] != data.get('offer_id') or offer['expires'] <= time.time() or offer['revision'] != revision:
            return v75_takeback_error('v75_takeback_response', 'Takeback request expired or position changed.')
        if side == offer['color'] or type(data.get('accept')) is not bool:
            return v75_takeback_error('v75_takeback_response', 'Only the opponent can accept or decline.')
        if not data['accept']:
            game.pop('takeback_offer', None)
            socketio.emit('v75_takeback_state', {'game_id': game_id, 'offer': None, 'message': 'Takeback declined.'}, to=game_id)
            return {'ok': True}
        now_clocks = clock_values(game)
        if min(now_clocks) <= 0:
            return v75_takeback_error('v75_takeback_response', 'Time has expired.')
        clocks = game.get('move_clocks', [])
        plies = offer['plies']
        if plies not in (1,2) or len(board.move_stack) < plies or len(clocks) != len(board.move_stack):
            return v75_takeback_error('v75_takeback_response', 'Previous clocks are unavailable.')
        game = staged_game(game, position=True)
        board, clocks = game['board'], game['move_clocks']
        white, black = clocks[-plies]
        for _ in range(plies):
            board.pop()
        del clocks[-plies:]
        game['white_time'], game['black_time'] = float(white), float(black)
        game['started'] = time.monotonic()
        game['fairplay_times'] = game.get('fairplay_times', [])[:len(board.move_stack)]
        game['revision'] = revision + 1
        game.pop('takeback_offer', None)
        cleared_draw = game.get('draw_offer')
        game['draw_offer'] = None
        broadcast_state(game_id, game)
        if cleared_draw:
            socketio.emit('draw_offer_cancelled', {'game_id':game_id, 'message': 'Draw offer cleared.'}, to=game_id)
        socketio.emit('v75_takeback_state', {'game_id': game_id, 'offer': None, 'message': 'Takeback accepted.'}, to=game_id)
        return {'ok': True}


@secure_event('cancel_game')
def cancel_game(data=None):
    sid = request.sid
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game_id, game = selected_board(token,data) if token else (None, None)
        require_available(game)
        if not game or game.get('result'):
            emit('action_error', {'action': 'cancel_game', 'message': 'No active game to cancel.'})
            return
        requested = (data or {}).get('game_id')
        if requested and requested != game_id:
            emit('action_error', {'action': 'cancel_game', 'message': 'This game is no longer active.'})
            return
        if game.get('tournament_id'):
            emit('action_error', {'action':'cancel_game','message':'Tournament games cannot be cancelled. Resign or finish the game.'})
            return
        white_moves, black_moves = move_counts(game)
        if white_moves > 4 or black_moves > 4:
            emit('action_error', {'action': 'cancel_game', 'message': 'Cancellation is available only through each player’s first 4 moves.'})
            return
        # Persist cancellation atomically BEFORE confirming it. Queued and
        # concurrent writes use UPDATE, so neither snapshot can reappear.
        try:
            with db_connect() as conn:
                conn.execute('DELETE FROM active_games WHERE game_id=?', (game_id,))
                conn.execute('DELETE FROM private_game_state WHERE game_id=?', (game_id,))
                if game.get('private_invite_id'):
                    conn.execute("UPDATE telegram_invites SET status='cancelled' WHERE invite_id=? AND game_id=?",
                                 (game['private_invite_id'], game_id))
        except Exception:
            app.logger.exception('Game cancellation storage failed')
            emit('action_error', {'action': 'cancel_game', 'message': 'Could not save cancellation. Please retry.'})
            return
        GAMES.pop(game_id, None)
        REMATCH_REQUESTS.pop(game_id, None)
        cancelled = {'game_id': game_id, 'message': 'Game cancelled by a player.'}
        notified = []
        for player_token in (game['white_token'], game['black_token']):
            player_sid = SESSIONS.get(player_token)
            if player_sid:
                socketio.emit('game_cancelled', cancelled, to=player_sid)
                notified.append(player_sid)
                leave_room(game_id, sid=player_sid)
        socketio.emit('game_cancelled', cancelled, to=game_id, skip_sid=notified or None)
        emit('action_confirmed', {'action': 'cancel_game', 'game_id': game_id, 'message': 'Game cancelled.'})
        if game.get('private_invite_id'):
            _notify_invite_changed(game['private_invite_id'])


@secure_event('resign')
def resign(data=None):
    sid = request.sid
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game_id, game = selected_board(token,data) if token else (None, None)
        require_available(game)
        if not game or game.get('result'):
            emit('action_error', {'action': 'resign', 'message': 'No active game to resign.'})
            return
        game = staged_game(game)
        game['termination'] = 'Resignation'
        finish_game_fast(game_id, game, '0-1' if player_color(game, token) == 'white' else '1-0')
        emit('action_confirmed', {'action': 'resign', 'message': 'You resigned.'})


@secure_event('draw_offer')
def draw_offer(data=None):
    sid = request.sid
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game_id, game = selected_board(token,data) if token else (None, None)
        require_available(game)
        if not game or game.get('result'):
            emit('action_error', {'action': 'draw_offer', 'message': 'No active game.'})
            return
        if game.get('draw_offer'):
            emit('action_error', {'action': 'draw_offer', 'message': 'A draw offer is already pending.'})
            return
        game = commit_game(game_id, dict(game, draw_offer=token))
        opponent = game['black_token'] if token == game['white_token'] else game['white_token']
        opponent_sid = SESSIONS.get(opponent)
        emit('draw_offer_sent', {'game_id':game_id, 'message': 'Draw offer sent.'})
        if opponent_sid:
            socketio.emit('draw_offered', {'game_id':game_id, 'by': get_player(token)['username']}, to=opponent_sid)


@secure_event('draw_response')
def draw_response(data):
    sid = request.sid
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game_id, game = selected_board(token,data) if token else (None, None)
        require_available(game)
        offerer = game.get('draw_offer') if game else None
        if not game or not offerer or offerer == token:
            emit('action_error', {'action': 'draw_response', 'message': 'No opponent draw offer is pending.'})
            return
        if (data or {}).get('accept'):
            game = staged_game(game)
            game['termination'] = 'Draw agreed'
            finish_game_fast(game_id, game, '1/2-1/2')
            socketio.emit('draw_accepted', {'game_id':game_id, 'message': 'Draw accepted.'}, to=game_id)
        else:
            commit_game(game_id, dict(game, draw_offer=None))
            socketio.emit('draw_declined', {'game_id':game_id, 'message': 'Draw offer declined.'}, to=game_id)


@secure_event('cancel_draw_offer')
def cancel_draw_offer(data=None):
    sid = request.sid
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game_id, game = selected_board(token,data) if token else (None, None)
        require_available(game)
        if not game or game.get('draw_offer') != token:
            emit('action_error', {'action': 'cancel_draw_offer', 'message': 'No outgoing draw offer to cancel.'})
            return
        commit_game(game_id, dict(game, draw_offer=None))
        socketio.emit('draw_offer_cancelled', {'game_id':game_id, 'message': 'Draw offer cancelled.'}, to=game_id)


@secure_event('cancel_search')
def cancel_search():
    sid = request.sid
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        if token and token in WAITING:
            WAITING.pop(token, None)
            emit('search_cancelled', {'message': 'Search cancelled.'})
        else:
            emit('action_error', {'action': 'cancel_search', 'message': 'You are not searching.'})


@secure_event('game_chat')
def game_chat(data):
    sid = request.sid
    data = data or {}
    raw_message = data.get('message', '')
    if not isinstance(raw_message, str):
        return {'ok': False, 'message': 'Invalid message.'}
    message = raw_message.strip()[:300]
    if not message:
        return {'ok': False, 'message': 'Type a message first.'}
    try:
        with STATE_LOCK:
            token = SID_TOKENS.get(sid)
            game_id = data.get('game_id')
            game = GAMES.get(game_id)
            if not game or (game.get('result') and not game.get('private_invite_id')):
                return {'ok': False, 'message': 'Game chat is unavailable.'}
            if not token:
                return {'ok': False, 'message': 'Reconnect to chat.'}
            if staff_restricted([token],'chat_mute'):return {'ok':False,'message':'Chat is temporarily muted.'}
            color = player_color(game, token)
            if color is None:
                if V71_VIEWERS.get(sid) != game_id or game_id not in socketio.server.rooms(sid, namespace='/'):
                    return {'ok': False, 'message': 'Spectator chat is unavailable.'}
                color = 'spectator'
            if not rate_allowed(('chat-user',token),12,30):
                return {'ok':False,'message':'Please wait before sending another message.'}
            player = get_player(token)
            entry = {'username': player['username'], 'avatar': player.get('avatar', ''), 'message': message,
                     'color': color, 'time': time.time()}
            private_invite_id = game.get('private_invite_id')
            if not private_invite_id:
                commit_game(game_id, dict(game, chat=(game['chat'] + [entry])[-200:]))

        # Persist outside STATE_LOCK so a database round-trip cannot block moves,
        # clock updates, reconnects, or other chat events.
        if private_invite_id:
            with db_connect() as conn:
                conn.execute('INSERT INTO private_game_chat(game_id,username,message,color,time,avatar) VALUES(?,?,?,?,?,?)',
                             (game_id, entry['username'], message, entry['color'], entry['time'], entry['avatar']))
            with STATE_LOCK:
                # Private chat has its own durable table. Keep the list shared
                # with any staged position update to avoid overwriting messages.
                game['chat'].append(entry)
                del game['chat'][:-200]

        socketio.emit('chat_message', {**entry, 'game_id': game_id}, to=game_id, skip_sid=sid)
        return {'ok': True, 'message': 'Message delivered.', 'entry': entry}
    except Exception:
        app.logger.exception('Chat message processing failed for game %s', game_id)
        return {'ok': False, 'message': 'Chat could not be saved. Please retry when connected.'}


@secure_event('request_rematch')
def request_rematch(data):
    data = data or {}
    old_game_id = data.get('game_id')
    token = SID_TOKENS.get(request.sid)
    with STATE_LOCK:
        old = GAMES.get(old_game_id)
        if not token or not old or old.get('tournament_id') or token not in (old['white_token'], old['black_token']) or not (old.get('result') or old['board'].is_game_over()):
            emit('action_error', {'action': 'request_rematch', 'message': 'Rematch is unavailable for this game.'})
            return
        other = old['black_token'] if token == old['white_token'] else old['white_token']
        if staff_match_block([token,other],'request_rematch'):return
        REMATCH_REQUESTS[old_game_id] = {'requester': token, 'opponent': other}
        opponent_sid = SESSIONS.get(other)
        emit('rematch_waiting', {'message': 'Request sent. Waiting for your opponent.'}, to=request.sid)
        if opponent_sid:
            socketio.emit('rematch_offer', {'game_id': old_game_id, 'message': get_player(token)['username'] + ' wants a rematch.'}, to=opponent_sid)
        else:
            emit('action_error', {'action': 'request_rematch', 'message': 'Opponent is offline.'}, to=request.sid)
            REMATCH_REQUESTS.pop(old_game_id, None)


@secure_event('accept_rematch')
def accept_rematch(data):
    data = data or {}
    old_game_id = data.get('game_id')
    token = SID_TOKENS.get(request.sid)
    with STATE_LOCK:
        old = GAMES.get(old_game_id)
        pending = REMATCH_REQUESTS.get(old_game_id)
        if not old or old.get('tournament_id') or not pending or token != pending.get('opponent'):
            emit('action_error', {'action': 'accept_rematch', 'message': 'This rematch request is no longer available.'})
            return
        sid_requester = SESSIONS.get(pending['requester'])
        sid_opponent = SESSIONS.get(pending['opponent'])
        if not sid_requester or not sid_opponent:
            REMATCH_REQUESTS.pop(old_game_id, None)
            emit('action_error', {'action': 'accept_rematch', 'message': 'Both players must be online.'})
            return
        a,b = pending['requester'], pending['opponent']
        if staff_match_block([a,b],'accept_rematch'):return
        if game_for_player(a)[0] or game_for_player(b)[0]:
            REMATCH_REQUESTS.pop(old_game_id,None)
            emit('action_error', {'action':'accept_rematch','message':'Finish the active match first.'})
            return
        prefs_a = {'control': old.get('control', '10+0'), 'rated': bool(old.get('rated', True)), 'side': 'black'}
        prefs_b = {'control': old.get('control', '10+0'), 'rated': bool(old.get('rated', True)), 'side': 'white'}
        series = old.get('v7_series')
        next_series = None
        if series and not series.get('complete'):
            if not series.get('counted') or series.get('next_started'):
                REMATCH_REQUESTS.pop(old_game_id,None)
                emit('action_error', {'action':'accept_rematch','message':'The next series game is not available.'})
                return
            next_series = {**series, 'scores':list(series['scores']), 'players':list(series['players']),
                           'round':series['round']+1, 'counted':False, 'next_started':False}
            prefs_a['side'] = 'black' if a == old['white_token'] else 'white'
            prefs_b['side'] = 'white' if prefs_a['side'] == 'black' else 'black'
        WAITING.pop(a,None);WAITING.pop(b,None)
        REMATCH_REQUESTS.pop(old_game_id, None)
        start_game(a,b,prefs_a,prefs_b,sid_requester,sid_opponent,v7_series=next_series)
        if next_series:
            series['next_started'] = True


@secure_event('get_profile')
def get_profile():
    token = SID_TOKENS.get(request.sid)
    if token:
        emit('profile_data', profile_data(token))


@secure_event('set_profile')
def set_profile(data):
    token = SID_TOKENS.get(request.sid)
    if not token:
        return
    data = data or {}
    avatar = safe_avatar(data.get('avatar', ''))
    if 'avatar' in data:
        with db_connect() as conn:
            conn.execute('UPDATE players SET avatar=? WHERE token=?', (avatar, token))
        with PLAYER_CACHE_LOCK:
            PLAYER_CACHE.pop(token, None)
    emit('profile_data', profile_data(token))


@secure_event('get_history')
def get_history():
    token = SID_TOKENS.get(request.sid)
    if not token:
        return
    with db_connect() as conn:
        rows = conn.execute('''SELECT h.id,h.game_id,h.white_name,h.black_name,h.result,h.pgn,h.control,h.created,h.final_fen,h.white_rating,h.black_rating,h.rated,h.white_token,h.black_token,COALESCE(wp.avatar,'') AS white_avatar,COALESCE(bp.avatar,'') AS black_avatar
                               FROM history h LEFT JOIN players wp ON wp.token=h.white_token LEFT JOIN players bp ON bp.token=h.black_token
                               WHERE h.white_token=? OR h.black_token=? ORDER BY h.id DESC LIMIT 50''', (token, token)).fetchall()
    result=[]
    for row in rows:
        item=dict(row);w=item.pop('white_token');b=item.pop('black_token')
        item['white_founder']=v71_is_owner(w); item['black_founder']=v71_is_owner(b)
        item['my_color']='w' if w==token else 'b'
        opponent=b if w==token else w
        item['opponent_key']=hmac.new(V6_SOCIAL_KEY,opponent.encode(),hashlib.sha256).hexdigest()[:24] if isinstance(opponent,str) and opponent else None
        result.append(item)
    emit('history_data',result)


def arena23_gallery_push(game_id, game, payload):
    room = 'gallery23:' + game_id
    if not socketio.server.manager.rooms.get('/', {}).get(room):
        return
    board = game['board']
    san = ''
    if board.move_stack:
        previous = board.copy(stack=1)
        san = previous.san(previous.pop())
    socketio.emit('arena23_position', {**{k: payload.get(k) for k in
        ('game_id','fen','white_time','black_time','turn','game_over','revision','clock_running')},
        'last_san': san}, to=room)


@secure_event('arena23_subscribe')
def arena23_subscribe(data):
    raw = data.get('ids', '')
    if not isinstance(raw, str):
        return {'ok': False}
    ids = set(raw.split(',')) - {''}
    if len(ids) > 12:
        return {'ok': False}
    with STATE_LOCK:
        desired = {'gallery23:' + gid for gid in ids if gid in GAMES and is_public_live_game(GAMES[gid])}
        existing = {r for r in socketio.server.rooms(request.sid, namespace='/') if r.startswith('gallery23:')}
        for room in existing - desired:
            leave_room(room)
        for room in desired - existing:
            join_room(room)
    return {'ok': True}


@secure_event('get_public_games')
def get_public_games(data=None):
    # The new client polls the live list without querying completed history.
    # Old clients still get the existing combined event.
    tab = (data or {}).get('tab')
    if tab not in (None, 'live', 'completed'):
        return {'ok': False, 'message': 'Invalid public games tab.'}
    if tab == 'completed' and (data or {}).get('compact') is True:
        before = data.get('before')
        if before is not None and (type(before) is not int or before <= 0):
            return {'ok': False, 'message': 'Invalid cursor.'}
        sql = '''SELECT h.id, h.game_id, h.white_name, h.black_name, h.result, h.control, h.created, h.white_rating, h.black_rating, h.rated, COALESCE(wp.avatar,'') AS white_avatar, COALESCE(bp.avatar,'') AS black_avatar FROM history h LEFT JOIN players wp ON wp.token=h.white_token LEFT JOIN players bp ON bp.token=h.black_token'''
        with db_connect() as conn:
            rows = conn.execute(sql + (' WHERE h.id < ?' if before is not None else '') +
                                ' ORDER BY h.id DESC LIMIT 21', (before,) if before is not None else ()).fetchall()
        items = [dict(r) for r in rows[:20]]
        return {'ok': True, 'completed': items, 'next_cursor': items[-1]['id'] if len(rows)>20 else None}
    if tab == 'completed' and (data or {}).get('replay_id') is not None:
        rid = data['replay_id']
        if type(rid) is not int or rid <= 0:
            return {'ok': False, 'message': 'Invalid game.'}
        with db_connect() as conn:
            row = conn.execute('''SELECT h.id, h.game_id, h.white_name, h.black_name, h.result, h.control, h.created, h.white_rating, h.black_rating, h.rated, h.pgn, h.final_fen, COALESCE(wp.avatar,'') AS white_avatar, COALESCE(bp.avatar,'') AS black_avatar FROM history h LEFT JOIN players wp ON wp.token=h.white_token LEFT JOIN players bp ON bp.token=h.black_token WHERE h.id=?''', (rid,)).fetchone()
        return {'ok': True, 'game': dict(row)} if row else {'ok': False, 'message': 'Game not found.'}
    live = []
    if tab != 'completed':
        with STATE_LOCK:
            live = public_games_list()
    if tab == 'live':
        return {'ok': True, 'live': live}
    with db_connect() as conn:
        featured=conn.execute('SELECT game_id FROM arena_v77_featured WHERE slot=1').fetchone()
        for item in live:item['featured']=bool(featured and item['game_id']==featured['game_id'])
        live.sort(key=lambda x:not x['featured'])
        rows = conn.execute('''SELECT h.id, h.game_id, h.white_name, h.black_name, h.result, h.control, h.created, h.white_rating, h.black_rating, h.rated, h.pgn, COALESCE(wp.avatar,'') AS white_avatar, COALESCE(bp.avatar,'') AS black_avatar FROM history h LEFT JOIN players wp ON wp.token=h.white_token LEFT JOIN players bp ON bp.token=h.black_token ORDER BY h.id DESC LIMIT 30''').fetchall()
    completed = []
    for row in rows:
        item = dict(row)
        item.update({'white': item.get('white_name'), 'black': item.get('black_name')})
        completed.append(item)
    if tab == 'completed':
        return {'ok': True, 'completed': completed}
    emit('public_games_data', {'live': live, 'completed': completed})
    return {'ok': True, 'live': live, 'completed': completed}


def arena_last_completed():
    """Fetch only the newest saved public match. No player tokens or full PGN in response."""
    with db_connect() as conn:
        row = conn.execute("""SELECT h.id,h.game_id,h.white_name,h.black_name,h.result,h.control,
            h.created,h.final_fen,h.white_rating,h.black_rating,h.rated,
            CASE WHEN COALESCE(h.final_fen,'')='' THEN h.pgn ELSE '' END AS legacy_pgn,
            COALESCE(wp.avatar,'') AS white_avatar,COALESCE(bp.avatar,'') AS black_avatar
            FROM history h LEFT JOIN players wp ON wp.token=h.white_token
            LEFT JOIN players bp ON bp.token=h.black_token ORDER BY h.id DESC LIMIT 1""").fetchone()
    if row is None:
        return None
    item = dict(row)
    legacy = item.pop('legacy_pgn', '')
    try:
        if item.get('final_fen'):
            item['final_fen'] = chess.Board(item['final_fen']).fen()
        elif legacy:
            import io
            game = chess.pgn.read_game(io.StringIO(legacy))
            if game and not game.errors:
                item['final_fen'] = game.end().board().fen()
    except (ValueError, TypeError):
        item['final_fen'] = ''
    for side in ('white', 'black'):
        item[side+'_avatar'] = safe_avatar(item[side+'_avatar'])
    return item


@secure_event('v10_lounge')
def v10_lounge(data):
    """Read-only compact public snapshot. Never joins a game or spectator room."""
    token = SID_TOKENS.get(request.sid)
    live = []
    challenges = []
    with STATE_LOCK:
        # Featured first, then a bounded set of other active public games.
        candidates = []
        for gid, g in GAMES.items():
            if is_public_live_game(g):
                if gid == V77_FEATURED:
                    candidates.insert(0, (gid, g))
                elif len(candidates) < 4:
                    candidates.append((gid, g))
        for gid, g in candidates[:4]:
            white, black = get_player(g['white_token']), get_player(g['black_token'])
            wt, bt = clock_values(g)
            live.append({'live': True, 'game_id': gid, 'fen': g['board'].fen(),
                         'white': white['username'], 'black': black['username'],
                         'white_rating': white['rating'], 'black_rating': black['rating'],
                         'white_avatar': safe_avatar(white.get('avatar', '')), 'black_avatar': safe_avatar(black.get('avatar', '')),
                         'white_time': wt, 'black_time': bt, 'clock_running': g.get('started') is not None,
                         'revision': g.get('revision', len(g['board'].move_stack)),
                         'turn': 'White' if g['board'].turn else 'Black',
                         'control': g['control'], 'rated': bool(g.get('rated', True))})
        for rid, item in LOBBY.items():
            if len(challenges) >= 3:
                break
            if not SESSIONS.get(item['owner']):
                continue
            p = get_player(item['owner'])
            challenges.append({'request_id': rid, 'username': p['username'], 'rating': p['rating'],
                               'avatar': safe_avatar(p.get('avatar', '')), 'control': item['control'],
                               'rated': item['rated'], 'mine': item['owner'] == token})
    # Never hold the gameplay lock while querying PostgreSQL. Live games take priority.
    last_completed, history_status = None, 'not_requested'
    if not live:
        try:
            last_completed = arena_last_completed()
            history_status = 'available' if last_completed else 'empty'
        except Exception:
            app.logger.warning('Lounge history preview unavailable')
            history_status = 'unavailable'
    return {'ok': True, 'preview': live[0] if live else None, 'live': live,
            'challenges': challenges, 'last_completed': last_completed, 'history_status': history_status}


@secure_event('arena21_watch_snapshot')
def arena21_watch_snapshot(data):
    # Read only: never joins rooms, changes player session, or touches clocks.
    gid = (data or {}).get('game_id')
    if not isinstance(gid, str):
        return {'ok': False, 'message': 'Invalid game.'}
    with STATE_LOCK:
        game = GAMES.get(gid)
        if not game:
            return {'ok': False, 'message': 'Game no longer available.'}
        payload = game_payload(gid, game)
        keys = ('game_id','fen','turn','game_over','result','white_time','black_time','clock_running','white_name','black_name','white_rating','black_rating','control','rated','moves','termination','white_avatar','black_avatar','revision','created_at')
        return {'ok': True, 'game': {k: payload[k] for k in keys}}


@secure_event('watch_game')
def watch_game(data):
    game_id = (data or {}).get('game_id')
    sid = request.sid
    with STATE_LOCK:
        game = GAMES.get(game_id)
        if not game:
            emit('action_error', {'action': 'watch_game', 'message': 'This game is no longer available.'})
            return
        join_room(game_id, sid=sid)
        token=SID_TOKENS.get(sid)
        if token in (game['white_token'],game['black_token']):
            v71_set_spectator(sid)
            emit('resume_game',game_payload(game_id,game,token))
            emit('chat_history',list(game.get('chat',[])))
            return
        v71_set_spectator(sid,game_id)
        payload=game_payload(game_id,game)
        payload['spectator']=True
        emit('watch_game_data',payload)
        emit('chat_history',list(game.get('chat',[]))[-200:])


@secure_event('create_lobby_game')
def create_lobby_game(data):
    data = data or {}
    token = SID_TOKENS.get(request.sid)
    control, side = data.get('control', '5+0'), data.get('side', 'random')
    if not token or not parse_control(control) or side not in ('white', 'black', 'random'):
        emit('action_error', {'action': 'create_lobby_game', 'message': 'Invalid lobby settings.'})
        return
    with STATE_LOCK:
        if game_for_player(token)[0]:
            emit('action_error', {'action': 'create_lobby_game', 'message': 'Finish your current game first.'})
            return
        if staff_match_block([token],'create_lobby_game'):return
        # One outstanding public request per account.
        for rid in [rid for rid, item in LOBBY.items() if item['owner'] == token]:
            LOBBY.pop(rid, None)
        request_id = secrets.token_urlsafe(8)
        LOBBY[request_id] = {'owner': token, 'control': control, 'side': side,
                             'rated': bool(data.get('rated', True)),
                             'rank_filter': str(data.get('rank_filter', 'any')),
                             'greeting': str(data.get('greeting', '')).strip()[:100],
                             'created': time.time()}
        emit('lobby_created', {'request_id': request_id})
        socketio.emit('lobby_games_data', lobby_games_list())


def lobby_games_list():
    result = []
    for rid, item in LOBBY.items():
        player = get_player(item['owner'])
        result.append({'request_id': rid, 'username': player['username'], 'rating': player['rating'],
                       'control': item['control'], 'side': item['side'], 'rated': item['rated'],
                       'rank_filter': item.get('rank_filter', 'any'),
                       'greeting': item.get('greeting', '')})
    return result


@secure_event('get_lobby_games')
def get_lobby_games():
    with STATE_LOCK:
        emit('lobby_games_data', lobby_games_list())


@secure_event('join_lobby_game')
def join_lobby_game(data):
    data = data or {}
    token = SID_TOKENS.get(request.sid)
    rid = data.get('request_id')
    with STATE_LOCK:
        item = LOBBY.get(rid)
        if not token or not item or item['owner'] == token or not SESSIONS.get(item['owner']):
            emit('action_error', {'action': 'join_lobby_game', 'message': 'Lobby request is no longer available.'})
            return
        if game_for_player(token)[0] or game_for_player(item['owner'])[0]:
            emit('action_error', {'action': 'join_lobby_game', 'message': 'A player is already in a game.'})
            return
        if staff_match_block([token,item['owner']],'join_lobby_game'):return
        rank_filter = str(item.get('rank_filter', 'any'))
        joiner = get_player(token)
        joiner_rating = int(joiner.get('rating', 1200))
        if rank_filter != 'any':
            try:
                floor = int(rank_filter)
            except ValueError:
                floor = 0
            ceiling = floor + 199
            if floor == 1200:
                floor, ceiling = 0, 1199
            elif floor >= 2600:
                ceiling = 10000
            if not floor <= joiner_rating <= ceiling:
                emit('action_error', {'action': 'join_lobby_game', 'message': 'This request is restricted to a different rating range.'})
                return
        LOBBY.pop(rid, None)
        owner_prefs = {'control': item['control'], 'side': item['side'], 'rated': item['rated']}
        joiner_prefs = {'control': item['control'], 'side': data.get('side', 'random'), 'rated': item['rated']}
        if joiner_prefs['side'] not in ('white', 'black', 'random') or not compatible(owner_prefs, joiner_prefs):
            emit('action_error', {'action': 'join_lobby_game', 'message': 'Choose a compatible side.'})
            LOBBY[rid] = item
            return
        start_game(item['owner'], token, owner_prefs, joiner_prefs,
                   SESSIONS[item['owner']], request.sid)
        socketio.emit('lobby_games_data', lobby_games_list())


@secure_event('get_current_games')
def get_current_games():
    token = SID_TOKENS.get(request.sid)
    if not token:
        emit('current_games_data', [])
        return
    items = []
    with STATE_LOCK:
        for game_id, game in list(GAMES.items()):
            if token not in (game['white_token'], game['black_token']):
                continue
            if game.get('result') or game['board'].is_game_over():
                continue
            white = get_player(game['white_token'])
            black = get_player(game['black_token'])
            items.append({
                'game_id': game_id,
                'invite_id': game.get('private_invite_id'),
                'white_name': white['username'],
                'black_name': black['username'],
                'control': game.get('control'),
                'rated': bool(game.get('rated', True)),
                'status': 'started','tournament':bool(game.get('tournament_id')),
                'color':player_color(game,token),'turn':'white' if game['board'].turn else 'black',
                'clocks':clock_values(game),'revision':game.get('revision',0),
            })
    emit('current_games_data', items)


@secure_event('get_history_game')
def get_history_game(data):
    token = SID_TOKENS.get(request.sid)
    row_id = (data or {}).get('id')
    if not token:
        return
    with db_connect() as conn:
        row = conn.execute('SELECT h.*, COALESCE(wp.avatar,\'\') AS white_avatar, COALESCE(bp.avatar,\'\') AS black_avatar FROM history h LEFT JOIN players wp ON wp.token=h.white_token LEFT JOIN players bp ON bp.token=h.black_token WHERE h.id=? AND (h.white_token=? OR h.black_token=?)',
                           (row_id, token, token)).fetchone()
    if row:
        item = dict(row)
        try:
            parsed = chess.pgn.read_game(StringIO(item.get('pgn') or ''))
            if parsed is None: parsed = chess.pgn.Game()
            headers = parsed.headers
            headers['Event'] = 'Chess Arena'
            headers['Site'] = os.environ.get('SITE_URL', 'https://sourabhclub.github.io/Telegram-chess-bot/').rstrip('/')
            stamp = item.get('created') or time.time()
            headers['Date'] = time.strftime('%Y.%m.%d', time.localtime(stamp))
            headers['Round'] = '1'
            headers['White'] = item.get('white_name') or headers.get('White', 'White')
            headers['Black'] = item.get('black_name') or headers.get('Black', 'Black')
            headers['Result'] = item.get('result') or headers.get('Result', '*')
            headers['TimeControl'] = item.get('control') or headers.get('TimeControl', '?')
            item['pgn'] = parsed.accept(chess.pgn.StringExporter(headers=True, variations=True, comments=True))
        except Exception:
            pass
        # Player tokens are credentials, not public history fields.
        item['white_founder']=v71_is_owner(item.get('white_token')); item['black_founder']=v71_is_owner(item.get('black_token'))
        item['my_color']='w' if item.get('white_token')==token else 'b'
        item.pop('white_token', None)
        item.pop('black_token', None)
        emit('history_game_data', item)
    else:
        emit('action_error', {'action': 'get_history_game', 'message': 'Game record not found.'})


@secure_event('get_pgn')
def get_pgn(data):
    token = SID_TOKENS.get(request.sid)
    game_id = (data or {}).get('game_id')
    game = GAMES.get(game_id)
    if token and game and (token in (game['white_token'], game['black_token']) or
            (bool(game.get('result') or game['board'].is_game_over()) and V71_VIEWERS.get(request.sid) == game_id)):
        emit('pgn_data', {'game_id': game_id, 'pgn': make_pgn(game)})
        return
    emit('action_error', {'action': 'get_pgn', 'message': 'PGN unavailable for this game.'})


@socketio.on('disconnect')
def disconnect(reason=None):
    app.logger.info("Socket disconnect reason=%s", str(reason)[:80])
    sid = request.sid
    v71_set_spectator(sid)
    with V71_VIEW_LOCK:
        V71_BOT_PLAYERS.discard(sid)
    with SOCKET_CONNECTION_LOCK:
        SOCKET_CONNECTIONS.pop(sid, None)
    with STATE_LOCK:
        token = SID_TOKENS.pop(sid, None)
        SID_EXPIRES.pop(sid, None)
        SID_V10_REVISION.discard(sid)
        if token and SESSIONS.get(token) == sid:
            SESSIONS.pop(token, None)
            WAITING.pop(token, None)
        # Active games are intentionally retained for same-token reconnection.



def v76_fairplay_idle():
    with STATE_LOCK:
        return not any(not g.get('result') and not g['board'].is_game_over() for g in GAMES.values())

def v76_fairplay_worker():
    command=fairplay.engine_command()
    if not command or os.environ.get('ARENA_FAIRPLAY_ENABLED','1')=='0':
        app.logger.warning('Fair Play screening queued; configure local UCI engine to process')
        return
    while True:
        try:
            if not v76_fairplay_idle():
                socketio.sleep(3)
                continue
            with db_connect() as conn:
                row=fairplay.claim(conn,v71_is_owner)
            if not row:
                socketio.sleep(25)
                continue
            try:
                metrics=fairplay.scan(row,command,v76_fairplay_idle)
                with db_connect() as conn:
                    fairplay.save(conn,row,fairplay.longitudinal(conn,row,metrics))
            except InterruptedError:
                # Defer if a game began; don't exhaust retries due to legitimate gameplay.
                with db_connect() as conn:
                    conn.execute("UPDATE arena_fairplay_jobs SET status='pending',attempts=attempts-1,lease_until=? WHERE game_id=? AND player_token=? AND status='running' AND attempts=?",
                                 (time.time()+30,row['game_id'],row['player_token'],row['attempts']))
            except Exception:
                with db_connect() as conn:
                    fairplay.save(conn,row,{'summary':'Engine screening unavailable; retry queued.','deep_requested':json.loads(row.get('metrics_json') or '{}').get('deep_requested') is True},error=True)
                app.logger.warning('Fair Play engine screening failed')
        except Exception:
            app.logger.warning('Fair Play worker unavailable; retrying')
            socketio.sleep(10)

V76_WORKER_LOCK=threading.Lock()
V76_WORKER_STARTED=False
def v76_ensure_fairplay_worker():
    global V76_WORKER_STARTED
    with V76_WORKER_LOCK:
        if V76_WORKER_STARTED:return
        V76_WORKER_STARTED=True
        socketio.start_background_task(v76_fairplay_worker)

@secure_event('v6_profile_stats')
def v6_profile_stats():
    token=SID_TOKENS.get(request.sid)
    with db_connect() as conn:
        rows=conn.execute('SELECT category,rating,games,wins,losses,draws FROM arena_category_ratings WHERE player_token=?',(token,)).fetchall()
    return {'ok':True,'ratings':[dict(r) for r in rows]}

@secure_event('v6_social_get')
def v6_social_get():
    token=SID_TOKENS.get(request.sid)
    with db_connect() as conn:
        own_code=v6_public_code(conn,token)
        rows=conn.execute('''SELECT f.player_a,f.player_b,f.requested_by,f.accepted,f.created,
            p.username,p.rating,c.public_code
            FROM arena_friends f JOIN players p ON p.token=CASE WHEN f.player_a=? THEN f.player_b ELSE f.player_a END
            JOIN arena_friend_codes c ON c.player_token=p.token
            WHERE f.player_a=? OR f.player_b=? ORDER BY f.created DESC LIMIT 100''',(token,token,token)).fetchall()
    friends=[]
    for row in rows:
        other=row['player_b'] if row['player_a']==token else row['player_a']
        friends.append({'code':row['public_code'],'name':row['username'],'rating':row['rating'],'online':v6_online(other),
                        'status':'accepted' if row['accepted'] else 'outgoing' if row['requested_by']==token else 'incoming'})
    with STATE_LOCK:
        v6_cleanup_challenges()
        offers=[{'id':cid,'name':offer['name'],'control':offer['prefs']['control'],'rated':offer['prefs']['rated'],'side':offer['prefs']['side']}
                for cid,offer in V6_CHALLENGES.items() if offer['to']==token]
    return {'ok':True,'code':own_code,'friends':friends,'offers':offers}

@secure_event('v6_social_action')
def v6_social_action(data):
    token=SID_TOKENS.get(request.sid)
    code=data.get('code','')
    action=data.get('action')
    if not isinstance(code,str) or not re.fullmatch(r'[A-Za-z0-9_-]{12}',code) or action not in ('add','accept','remove'):
        return {'ok':False,'message':'Invalid friend request.'}
    with db_connect() as conn:
        v6_public_code(conn,token)
        row=conn.execute('SELECT player_token FROM arena_friend_codes WHERE public_code=?',(code,)).fetchone()
        if not row or row['player_token']==token:
            return {'ok':False,'message':'Friend code is invalid.'}
        other=row['player_token']
        a,b=v6_pair(token,other)
        current=v6_membership(conn,token,other)
        if action=='add':
            if current:
                return {'ok':True,'message':'Friend request already exists.'}
            for person in (token,other):
                count=conn.execute('SELECT COUNT(*) AS n FROM arena_friends WHERE player_a=? OR player_b=?',(person,person)).fetchone()['n']
                if count>=100:
                    return {'ok':False,'message':'Friend limit reached.'}
            conn.execute('INSERT INTO arena_friends(player_a,player_b,requested_by,created) VALUES(?,?,?,?) ON CONFLICT(player_a,player_b) DO NOTHING',(a,b,token,time.time()))
        elif action=='accept':
            if not current or current['requested_by']==token:
                return {'ok':False,'message':'No incoming friend request.'}
            conn.execute('UPDATE arena_friends SET accepted=1 WHERE player_a=? AND player_b=? AND requested_by<>?',(a,b,token))
        else:
            conn.execute('DELETE FROM arena_friends WHERE player_a=? AND player_b=?',(a,b))
    return {'ok':True,'message':'Friend list updated.'}

def v103_referral_summary(conn, token):
    row=conn.execute('SELECT COUNT(*) AS n FROM arena_referrals WHERE inviter_token=?',(token,)).fetchone()
    accepted=conn.execute('SELECT 1 FROM arena_referrals WHERE invited_token=?',(token,)).fetchone()
    return {'invited_accounts':int(row['n']), 'claimed':bool(accepted)}

def v103_referral_claim(conn, token, code):
    if not isinstance(code,str) or not re.fullmatch(r'[A-Za-z0-9_-]{12}',code):
        return {'ok':False,'message':'Invalid invitation code.'}
    row=conn.execute('SELECT c.player_token FROM arena_friend_codes c JOIN players p ON p.token=c.player_token WHERE c.public_code=?',(code,)).fetchone()
    if not row or row['player_token']==token:
        return {'ok':False,'message':'Invalid invitation or your own code.'}
    if not conn.execute('SELECT 1 FROM players WHERE token=?',(token,)).fetchone():
        return {'ok':False,'message':'Account unavailable.'}
    # Attribution only; no monetary, Elo or premium rewards. One claim per account.
    conn.execute('INSERT INTO arena_referrals(invited_token,inviter_token,created) VALUES(?,?,?) ON CONFLICT(invited_token) DO NOTHING',(token,row['player_token'],time.time()))
    stored=conn.execute('SELECT inviter_token FROM arena_referrals WHERE invited_token=?',(token,)).fetchone()
    if stored['inviter_token']!=row['player_token']:
        return {'ok':False,'message':'This account already accepted another invitation.'}
    return {'ok':True,'message':'Invitation accepted.',**v103_referral_summary(conn,token)}

@secure_event('v103_referral')
def v103_referral(data):
    token=SID_TOKENS.get(request.sid)
    if data.get('action') not in ('summary','claim'):
        return {'ok':False,'message':'Invalid invitation action.'}
    with db_connect() as conn:
        if data['action']=='claim':
            return v103_referral_claim(conn,token,data.get('code'))
        return {'ok':True,**v103_referral_summary(conn,token)}

@secure_event('v6_friend_challenge')
def v6_friend_challenge(data):
    token=SID_TOKENS.get(request.sid)
    action=data.get('action')
    if action=='send':
        code=data.get('code','')
        prefs=_challenge_settings(data)
        if not prefs or not isinstance(code,str) or not re.fullmatch(r'[A-Za-z0-9_-]{12}',code):
            return {'ok':False,'message':'Invalid challenge settings.'}
        with db_connect() as conn:
            row=conn.execute('SELECT player_token FROM arena_friend_codes WHERE public_code=?',(code,)).fetchone()
            if not row:
                return {'ok':False,'message':'Friend unavailable.'}
            other=row['player_token']
            member=v6_membership(conn,token,other)
            if not member or not member['accepted']:
                return {'ok':False,'message':'Accept the friend request first.'}
        name=get_player(token)['username']
        with STATE_LOCK:
            v6_cleanup_challenges()
            if staff_restricted([token,other]):return {'ok':False,'message':'A player has an active matchmaking or account restriction.'}
            if not v6_online(other) or game_for_player(token)[0] or game_for_player(other)[0]:
                return {'ok':False,'message':'Both players must be online and available.'}
            if token in WAITING or other in WAITING or len(V6_CHALLENGES)>=200 or any(o['from']==token for o in V6_CHALLENGES.values()):
                return {'ok':False,'message':'A challenge or search is already pending.'}
            cid=secrets.token_urlsafe(12)
            V6_CHALLENGES[cid]={'from':token,'to':other,'prefs':prefs,'name':name,'expires':time.monotonic()+120}
        return {'ok':True,'message':'Challenge sent. Ask your friend to open Friends and refresh within two minutes.'}
    if action not in ('accept','decline'):
        return {'ok':False,'message':'Invalid challenge action.'}
    cid=data.get('id','')
    if not isinstance(cid,str) or not re.fullmatch(r'[A-Za-z0-9_-]{16}',cid):
        return {'ok':False,'message':'Invalid challenge.'}
    with STATE_LOCK:
        v6_cleanup_challenges()
        offer=V6_CHALLENGES.get(cid)
        if not offer or offer['to']!=token:
            return {'ok':False,'message':'Challenge expired or unavailable.'}
        if action=='decline':
            V6_CHALLENGES.pop(cid,None)
            return {'ok':True,'message':'Challenge declined.'}
        sender=offer['from']
        if staff_restricted([token,sender]):return {'ok':False,'message':'A player has an active matchmaking or account restriction.'}
        if not v6_online(sender) or not v6_online(token) or game_for_player(sender)[0] or game_for_player(token)[0] or sender in WAITING or token in WAITING:
            return {'ok':False,'message':'A player is no longer available.'}
        with db_connect() as conn:
            member=v6_membership(conn,sender,token)
            if not member or not member['accepted']:
                V6_CHALLENGES.pop(cid,None)
                return {'ok':False,'message':'Friendship no longer active.'}
        prefs=offer['prefs']
        opposite={'white':'black','black':'white','random':'random'}[prefs['side']]
        start_game(sender,token,prefs,{**prefs,'side':opposite},SESSIONS[sender],SESSIONS[token])
        V6_CHALLENGES.pop(cid,None)
    return {'ok':True,'message':'Match started.'}

@secure_event('analysis_link')
def analysis_link(data):
    token=SID_TOKENS[request.sid]
    gid=data.get('game_id')
    if not isinstance(gid,str) or not gid:
        return {'ok':False,'message':'Choose a saved game.'}
    with db_connect() as conn:
        row=conn.execute('SELECT id FROM history WHERE game_id=? AND (white_token=? OR black_token=?)',
                         (gid,token,token)).fetchone()
        if not row:return {'ok':False,'message':'Only a participant can share this review.'}
        if data.get('revoke') is True:
            conn.execute('DELETE FROM arena_analysis_links WHERE history_id=? AND owner_token=?',(row['id'],token))
            return {'ok':True}
        if not conn.execute('SELECT 1 FROM arena_shared_review WHERE game_id=? AND progress=100',(gid,)).fetchone():
            return {'ok':False,'message':'Finish syncing the review before sharing it.'}
        conn.execute('INSERT INTO arena_analysis_links(code,history_id,owner_token) VALUES(?,?,?) '
                     'ON CONFLICT(history_id,owner_token) DO NOTHING',(secrets.token_urlsafe(24),row['id'],token))
        code=conn.execute('SELECT code FROM arena_analysis_links WHERE history_id=? AND owner_token=?',(row['id'],token)).fetchone()
        return {'ok':True,'code':code['code']}


@app.get('/telegram/analysis/<code>')
def shared_analysis(code):
    if not re.fullmatch(r'[A-Za-z0-9_-]{32}',code):
        return jsonify(error='Unavailable'),404
    with db_connect() as conn:
        row=conn.execute('SELECT h.white_name,h.black_name,h.control,h.rated,h.pgn,h.result,h.created,h.white_rating,h.black_rating,'
                         'r.records,r.total,r.revision FROM arena_analysis_links l JOIN history h ON h.id=l.history_id '
                         'JOIN arena_shared_review r ON r.game_id=h.game_id WHERE l.code=? AND r.progress=100',(code,)).fetchone()
    if not row:return jsonify(error='Unavailable'),404
    item=dict(row)
    item['shared']=True
    item['report']=dict(records=json.loads(item.pop('records')),total=item.pop('total'),revision=item.pop('revision'),
                        name='Shared analysis',progress=100,exists=True)
    return jsonify(item)


@secure_event('v6_share_game')
def v6_share_game(data):
    token=SID_TOKENS.get(request.sid)
    row_id=data.get('id')
    if type(row_id) is not int or row_id<1:
        return {'ok':False,'message':'Invalid game record.'}
    with db_connect() as conn:
        item=conn.execute('SELECT id FROM history WHERE id=? AND (white_token=? OR black_token=?)',(row_id,token,token)).fetchone()
        if not item:
            return {'ok':False,'message':'Game not available.'}
        if data.get('revoke') is True:
            conn.execute('DELETE FROM arena_shared_replays WHERE history_id=? AND owner_token=?',(row_id,token))
            return {'ok':True,'message':'Share link revoked.'}
        code=secrets.token_urlsafe(18)
        conn.execute('INSERT INTO arena_shared_replays(share_code,history_id,owner_token,created) VALUES(?,?,?,?) ON CONFLICT(history_id,owner_token) DO NOTHING',(code,row_id,token,time.time()))
        row=conn.execute('SELECT share_code FROM arena_shared_replays WHERE history_id=? AND owner_token=?',(row_id,token)).fetchone()
    return {'ok':True,'code':row['share_code']}

@app.get('/telegram/shared/<code>')
def v6_shared_replay(code):
    if not re.fullmatch(r'[A-Za-z0-9_-]{24}',code):
        return jsonify({'error':'Replay not found'}),404
    with db_connect() as conn:
        row=conn.execute('''SELECT h.white_name,h.black_name,h.result,h.pgn,h.control,h.created,h.final_fen,h.rated,h.white_rating,h.black_rating,h.white_token,h.black_token
          FROM arena_shared_replays s JOIN history h ON h.id=s.history_id WHERE s.share_code=?''',(code,)).fetchone()
    if not row:
        return jsonify({'error':'Replay not found'}),404
    item=dict(row);item['shared']=True
    item['white_founder']=v71_is_owner(item.pop('white_token',None));item['black_founder']=v71_is_owner(item.pop('black_token',None))
    return jsonify(item)



def v71_finished_resume(token, game_id):
    with db_connect() as conn:
        row = conn.execute('SELECT * FROM history WHERE game_id=? AND (white_token=? OR black_token=?) LIMIT 1',
                           (game_id,token,token)).fetchone()
    if not row:
        return None
    g=dict(row)
    with db_connect() as conn:
        tour=conn.execute('SELECT tournament_id FROM arena_tournament_games WHERE game_id=?',(game_id,)).fetchone()
    parsed=chess.pgn.read_game(StringIO(g.get('pgn') or ''))
    b=parsed.board() if parsed else chess.Board()
    moves=[]; last=None
    if parsed:
        for m in parsed.mainline_moves():
            moves.append(b.san(m));last=m.uci();b.push(m)
    return {'game_id':game_id,'tournament_id':tour['tournament_id'] if tour else None,'fen':g.get('final_fen') or b.fen(),'turn':'white' if b.turn else 'black',
            'moves':moves,'last_move':last,'game_over':True,'result':g['result'],'clock_running':False,
            'control':g['control'],'rated':bool(g['rated']),'cancel_allowed':False,
            'white_name':g['white_name'],'black_name':g['black_name'],'white_rating':g['white_rating'],'black_rating':g['black_rating'],
            'white_founder':v71_is_owner(g['white_token']),'black_founder':v71_is_owner(g['black_token']),
            'color':'white' if g['white_token']==token else 'black'}

def v71_profile_payload(token):
    info=profile_data(token)
    with db_connect() as conn:
        categories=conn.execute('SELECT category,rating,games,wins,losses,draws FROM arena_category_ratings WHERE player_token=?',(token,)).fetchall()
        training=arena_v77.training_summary(conn,token)
        rows=conn.execute("""SELECT id, created, rated, result, control, CASE WHEN white_token=? THEN 'w' ELSE 'b' END AS color,
                    CASE WHEN white_token=? THEN white_rating ELSE black_rating END AS rating
                    FROM history WHERE white_token=? OR black_token=? ORDER BY id DESC LIMIT 100""",
                    (token,token,token,token)).fetchall()
        best=conn.execute("""SELECT MAX(CASE WHEN white_token=? THEN white_rating ELSE black_rating END) AS best
                    FROM history WHERE rated=1 AND (white_token=? OR black_token=?)""",(token,token,token)).fetchone()
    points=[{'rating':int(r['rating']),'created':r['created']} for r in reversed(rows) if r['rated'] and r['rating'] is not None]
    recent=[]
    for r in rows[:8]:
        outcome='Draw' if r['result']=='1/2-1/2' else 'Win' if (r['color']=='w' and r['result']=='1-0') or (r['color']=='b' and r['result']=='0-1') else 'Loss'
        recent.append({'outcome':outcome,'category':v6_category(r['control'])})
    best_rating=max(int(info['rating']), int(best['best']) if best and best['best'] is not None else int(info['rating']))
    return {'ok':True,'profile':info,'ratings':[dict(r) for r in categories],'progression':points,
            'best':best_rating,'training':training,'recent':recent,'milestones':[x for x in (1400,1600,1800,2000,2200,2400) if best_rating>=x]}

@secure_event('v71_profile')
def v71_profile(data):
    token=SID_TOKENS.get(request.sid)
    if not token:
        return {'ok':False,'message':'Reconnect first.'}
    if data.get('self') is True:
        return v71_profile_payload(token)
    if 'rank' in data:
        category, rank = data.get('category'),data['rank']
        if not isinstance(category,str) or category not in RANK_CATEGORIES or type(rank) is not int or not 1<=rank<=50:
            return {'ok':False,'message':'Invalid rank.'}
        ranked,params=rank_query(category)
        with db_connect() as conn:
            row=conn.execute(ranked+'SELECT token,name FROM ranked WHERE rank_no=?',params+(rank,)).fetchone()
        if not row or row['name'][:64]!=data.get('name'):
            return {'ok':False,'message':'Rankings changed. Refresh the leaderboard.'}
        out=v71_profile_payload(row['token'])
        out['training']={}
        with db_connect() as conn:out['h2h']=arena_v77.h2h(conn,token,row['token'])
        return out
    with STATE_LOCK:
        gid=data.get('game_id')
        g=GAMES.get(gid)
        color=data.get('color')
        if not g or color not in ('white','black') or (token not in (g['white_token'],g['black_token']) and V71_VIEWERS.get(request.sid)!=gid):
            return {'ok':False,'message':'Player profile unavailable for this match.'}
        target=g[color+'_token']
    out=v71_profile_payload(target)
    with db_connect() as conn: out['h2h']=arena_v77.h2h(conn,token,target)
    return out

@secure_event('v71_leave_watch')
def v71_leave_watch():
    v71_set_spectator(request.sid)

@secure_event('v71_bot_activity')
def v71_bot_activity(data):
    with V71_VIEW_LOCK:
        if data.get('playing') is True:
            V71_BOT_PLAYERS.add(request.sid)
        else:
            V71_BOT_PLAYERS.discard(request.sid)
    return {'ok':True}

@secure_event('v71_analysis_used')
def v71_analysis_used():
    token=SID_TOKENS.get(request.sid)
    if not token:
        return {'ok':False}
    with db_connect() as conn:
        conn.execute('INSERT INTO arena_analysis_users(player_token) VALUES(?) ON CONFLICT(player_token) DO NOTHING',(token,))
    return {'ok':True}

@secure_event('v71_owner_dashboard')
def v71_owner_dashboard(data):
    actor=SID_TOKENS.get(request.sid)
    if not staff_has(actor,'system_dashboard'):
        return {'ok':False,'message':'Permission denied.'}
    offset=data.get('offset',0)
    if type(offset) is not int or not 0<=offset<=100000:
        return {'ok':False,'message':'Invalid page.'}
    with STATE_LOCK:
        active=sum(not g.get('result') and not g['board'].is_game_over() for g in GAMES.values())
        online=len(SESSIONS)
    with V71_VIEW_LOCK:
        viewers=len(V71_VIEWERS); bots=len(V71_BOT_PLAYERS)
    started=time.monotonic()
    with db_connect() as conn:
        users=int(conn.execute('SELECT COUNT(*) AS n FROM players').fetchone()['n'])
        completed=int(conn.execute('SELECT COUNT(*) AS n FROM history').fetchone()['n'])
        growth=conn.execute('SELECT COUNT(*) AS total, SUM(CASE WHEN created>=? THEN 1 ELSE 0 END) AS recent FROM arena_referrals',(time.time()-7*86400,)).fetchone()
        activity=conn.execute("SELECT COUNT(*) AS n FROM history WHERE created>=? AND result IN ('1-0','0-1','1/2-1/2')",(time.time()-7*86400,)).fetchone()
        names=conn.execute('SELECT p.username FROM arena_analysis_users a JOIN players p ON p.token=a.player_token ORDER BY p.username,a.player_token LIMIT 51 OFFSET ?',(offset,)).fetchall()
    return {'ok':True,'online':online,'active_matches':active,'spectators':viewers,'bot_sessions':bots,
            'players':users,'completed_games':completed,'database':'PostgreSQL' if USE_POSTGRES else 'SQLite',
            'status':'OK','database_query_ms':round((time.monotonic()-started)*1000),
            'growth':{'invited_accounts':int(growth['total']),'invites_7d':int(growth['recent'] or 0),'finished_7d':int(activity['n'])},
            'analysis_users':[r['username'] for r in names[:50]] if v71_is_owner(actor) else [],'more':len(names)>50 if v71_is_owner(actor) else False,'offset':offset}


@secure_event('v76_fairplay')
def v76_fairplay(data):
    if not staff_has(SID_TOKENS.get(request.sid),'fairplay'):
        return {'ok':False,'message':'Staff access required.'}
    if not rate_allowed(('fairplay-dashboard',SID_TOKENS.get(request.sid)),15):
        return {'ok':False,'message':'Try again shortly.'}
    offset=data.get('offset',0)
    if type(offset) is not int or not 0<=offset<=100000:
        return {'ok':False,'message':'Invalid page.'}
    with db_connect() as conn:
        counts={r['status']:r['n'] for r in conn.execute('SELECT status,COUNT(*) AS n FROM arena_fairplay_jobs GROUP BY status').fetchall()}
        rows=conn.execute('''SELECT j.game_id,j.player_token,j.control,j.status,j.metrics_json,p.username FROM arena_fairplay_jobs j
            JOIN players p ON p.token=j.player_token WHERE j.status IN ('review','screened','insufficient')
            ORDER BY CASE WHEN j.status='review' THEN 0 ELSE 1 END,j.created DESC LIMIT 21 OFFSET ?''',(offset,)).fetchall()
    cases=[]
    for r in rows[:20]:
        if v71_is_owner(r['player_token']): continue
        m=json.loads(r['metrics_json'] or '{}')
        cases.append({'game_id':r['game_id'],'name':r['username'],'control':r['control'],'status':r['status'],
                      'positions':m.get('positions',0),'matches':m.get('matches',0),'coverage':m.get('coverage',0),'summary':m.get('summary','')})
    return {'ok':True,'engine':bool(fairplay.engine_command()) and os.environ.get('ARENA_FAIRPLAY_ENABLED','1')!='0',
            'pending':counts.get('pending',0)+counts.get('running',0),'screened':counts.get('screened',0),
            'review':counts.get('review',0),'insufficient':counts.get('insufficient',0),'errors':counts.get('error',0),'cases':cases,'more':len(rows)>20}

V71_CARD_LOCK=threading.Lock()
V71_CARDS={}
V71_CARD_LIMIT=32
V71_CARD_BYTES=250*1024

def v71_card_sweep(now):
    for k in list(V71_CARDS):
        if V71_CARDS[k]['expires']<=now:
            V71_CARDS.pop(k,None)

@secure_event('v71_card_link')
def v71_card_link():
    token=SID_TOKENS.get(request.sid)
    if not token or not rate_allowed(('result-card',token),4,60):
        return {'ok':False,'message':'Try again in a minute.'}
    with V71_CARD_LOCK:
        now=time.monotonic();v71_card_sweep(now)
        if len(V71_CARDS)>=V71_CARD_LIMIT:
            return {'ok':False,'message':'Sharing is temporarily busy. Use local download.'}
        code=secrets.token_urlsafe(24)
        V71_CARDS[code]={'expires':now+120,'png':None}
    return {'ok':True,'code':code}

@app.post('/telegram/result-card/<code>')
def v71_card_upload(code):
    if not re.fullmatch(r'[A-Za-z0-9_-]{32}',code):
        return jsonify({'error':'invalid_link'}),404
    if request.content_length is None or not 24<=request.content_length<=V71_CARD_BYTES or request.mimetype!='image/png':
        return jsonify({'error':'invalid_image'}),400
    payload=request.get_data(cache=False)
    if len(payload)>V71_CARD_BYTES or payload[:8]!=b'\x89PNG\r\n\x1a\n' or payload[12:16]!=b'IHDR' or int.from_bytes(payload[16:20],'big')!=900 or int.from_bytes(payload[20:24],'big')!=560:
        return jsonify({'error':'invalid_image'}),400
    with V71_CARD_LOCK:
        now=time.monotonic();v71_card_sweep(now)
        entry=V71_CARDS.get(code)
        if entry is None or entry['png'] is not None:
            return jsonify({'error':'link_expired'}),404
        entry['png']=payload;entry['expires']=now+600
    return jsonify({'ok':True})

@app.get('/telegram/result-card/<code>')
def v71_card_download(code):
    if not re.fullmatch(r'[A-Za-z0-9_-]{32}',code):return jsonify({'error':'not_found'}),404
    with V71_CARD_LOCK:
        v71_card_sweep(time.monotonic())
        data=V71_CARDS.get(code,{}).get('png')
    if data is None:return jsonify({'error':'not_found'}),404
    return Response(data,mimetype='image/png',headers={'Content-Disposition':'attachment; filename="Chess_Arena_Result.png"','Cache-Control':'no-store'})

# ---------------- Telegram private invitation / persistent game API ----------------
def _telegram_user_from_init_data(init_data):
    from urllib.parse import parse_qsl
    if not isinstance(init_data, str) or not init_data or len(init_data) > 12000 or not os.environ.get('TELEGRAM_BOT_TOKEN'):
        raise ValueError('telegram_auth_required')
    pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True, max_num_fields=32)
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError('invalid_telegram_data')
    supplied_hash = values.pop('hash', '')
    if not re.fullmatch(r'[0-9a-f]{64}', supplied_hash):
        raise ValueError('invalid_telegram_data')
    check_string = '\n'.join(f'{k}={v}' for k, v in sorted(values.items()))
    secret_key = hmac.new(b'WebAppData', os.environ['TELEGRAM_BOT_TOKEN'].encode(), hashlib.sha256).digest()
    expected = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, supplied_hash):
        raise ValueError('invalid_telegram_signature')
    auth_date = int(values.get('auth_date', '0'))
    age = time.time() - auth_date
    if age > 3600 or age < -60:
        raise ValueError('telegram_auth_expired')
    user = json.loads(values.get('user', '{}'))
    if not isinstance(user, dict) or type(user.get('id')) is not int or not 0 < user['id'] < 2**63:
        raise ValueError('telegram_user_missing')
    return user


@app.post('/telegram/gateway-sync')
def gateway_sync():
    raw = request.get_data()
    if len(raw)>2048 or not inline_gateway.valid_signature(b'sync/'+raw,request.headers.get('X-Arena-Signature')):
        return jsonify(ok=False),403
    body=request.get_json(silent=True)
    if not isinstance(body,dict) or not isinstance(body.get('inline_id'),str) or len(body['inline_id'])>512:
        return jsonify(ok=False),400
    try:
        inline_gateway.verify(body.get('ticket'))
        with db_connect() as conn:
            inline_gateway.materialize(conn, body.get('ticket'), body['inline_id'],
                                       legacy_proof=body.get('legacy_proof'))
    except inline_gateway.ExpiredTicket:
        return jsonify(ok=False),410
    except TimeoutError:
        return jsonify(ok=False),503
    except ValueError:
        return jsonify(ok=False),400
    worker=sys.modules.get('bot')
    if worker and hasattr(worker,'wake_card_worker'):
        worker.wake_card_worker()
    return jsonify(ok=True)


@app.post('/telegram/auth')
def telegram_auth():
    try:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ValueError('invalid_payload')
        user = _telegram_user_from_init_data(body.get('initData', ''))
    except (ValueError, TypeError, AttributeError):
        return jsonify({'error': 'telegram_verification_failed'}), 401
    try:
        if not rate_allowed(('telegram-login', user['id']), 12):
            return jsonify({'error': 'rate_limited'}), 429, {'Retry-After': '60'}
        session_token = 'ts:' + secrets.token_urlsafe(32)
        session_expires=time.time()+86400
        invite_id = body.get('invite_id', '')
        invite = None
        view = None
        invite_error = None
        claimed = False
        with db_connect() as conn:
            token, player = _upsert_telegram_player(conn, user['id'], user.get('first_name', ''), user.get('photo_url', ''), user.get('last_name', ''), user.get('username', ''))
            conn.execute('INSERT INTO telegram_sessions(session_token,player_token,expires) VALUES(?,?,?)',
                         (session_storage_key(session_token), token, session_expires))
            if isinstance(invite_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{16}', invite_id) and not staff_restricted([token],conn=conn) and rate_allowed(('invite-read', token), 45):
                # An unavailable challenge must not prevent a valid sign-in.
                conn.execute('SAVEPOINT arena_launch_invite')
                try:
                    ticket = body.get('gateway_ticket')
                    if ticket:
                        try:
                            signed_id, _, _ = inline_gateway.verify(ticket)
                            if signed_id == invite_id:
                                inline_gateway.materialize(conn,ticket)
                        except (ValueError,inline_gateway.ExpiredTicket):
                            # Ignore a bad ticket without breaking an independent Telegram login.
                            pass
                    invite = invite_row(invite_id, conn)
                    if invite and invite.get('status') != 'cancelled' and not v7_invite_expired(invite):
                        # A gateway preview cannot reserve the opponent seat.
                        if not (invite.get('inline_sender_token') or '').startswith(('gw:', 'g2:')):
                            invite, claimed = _claim_invite_in_transaction(conn, invite, token)
                        view = _invite_view(invite, token, conn)
                    else:
                        invite_error = 'invitation_not_found_or_expired'
                except Exception:
                    conn.execute('ROLLBACK TO SAVEPOINT arena_launch_invite')
                    invite = view = invite_error = None
                    claimed = False
                    app.logger.info('Initial challenge lookup unavailable; continuing login')
                finally:
                    conn.execute('RELEASE SAVEPOINT arena_launch_invite')
        ai.submit(db_connect,token,ai.signals(request.remote_addr,request.headers.get("X-Forwarded-For", ""),body.get("device_id")))
        v76_auth_remember(session_token,token,session_expires,player)
        if claimed:
            try:
                v72_publish_invite_state(invite, view)
            except Exception:
                app.logger.info('Initial challenge state push unavailable')
        with PLAYER_CACHE_LOCK:
            PLAYER_CACHE.pop(token, None)
        profile = {key: player[key] for key in ('username', 'rating', 'avatar', 'games', 'wins', 'losses', 'draws')}
        profile['avatar'] = safe_avatar(profile['avatar'])
        profile['founder']=v71_is_owner(token)
        response = {'player_token': session_token, 'profile': profile, 'telegram_id': user['id']}
        if view is not None:
            response['invite_state'] = view
        elif invite_error:
            response['invite_error'] = invite_error
        return jsonify(response)
    except Exception:
        app.logger.warning('Telegram login storage unavailable')
        return jsonify({'error': 'database_temporarily_unavailable'}), 503


@app.post('/telegram/invites/create')
def telegram_invite_create():
    token = telegram_auth_token()
    if not token.startswith('tg:'):
        return jsonify({'error': 'telegram_auth_required'}), 401
    if not rate_allowed(('invite-create', token), 20):
        return jsonify({'error': 'rate_limited'}), 429
    invite_id = secrets.token_urlsafe(12)
    with db_connect() as conn:
        if staff_restricted([token],conn=conn):return jsonify({'error':'matchmaking_restricted'}),403
        conn.execute('INSERT INTO telegram_invites(invite_id,owner_token,created) VALUES(?,?,?)',
                     (invite_id, token, time.time()))
    return jsonify({'invite_id': invite_id, 'status': 'waiting'})


def _notify_invite_changed(invite_id, skip_sid=None):
    # Only a refresh hint; no identity, session or game data is broadcast.
    socketio.emit('private_invite_changed', {'invite_id': invite_id}, to='invite:' + invite_id, skip_sid=skip_sid)
    # The combined Render launcher shares the card worker. Wake it on committed
    # invitation changes, without a new DB read or blocking a gameplay event.
    worker_module = sys.modules.get('bot')
    wake = getattr(worker_module, 'wake_card_worker', None)
    if wake is not None:
        wake()


def v72_publish_invite_state(invite, view, skip_sid=None):
    """Send committed, role-correct state to the other player without a new DB read.

    Spectators only receive the original refresh hint. Identities and session
    tokens remain server-side. Use the same authenticated session registry.
    """
    skipped = [skip_sid] if skip_sid else []
    for key, owner in (('owner_token', True), ('opponent_token', False)):
        token = invite.get(key)
        if not token:
            continue
        sid = SESSIONS.get(token)
        if (not sid or sid in skipped or SID_TOKENS.get(sid) != token
                or SID_EXPIRES.get(sid, 0) <= time.time()):
            continue
        payload = {**view, 'role': 'player', 'is_owner': owner, 'is_opponent': not owner, 'can_join': False}
        try:
            socketio.emit('private_invite_state', payload, to=sid)
            skipped.append(sid)
        except Exception:
            # Preserve the original refresh hint if a direct emit failed.
            app.logger.info('Challenge state push unavailable')
    _notify_invite_changed(invite['invite_id'], skip_sid=skipped or None)


def v7_invite_expired(invite):
    if not invite or invite.get('status') != 'waiting':
        return False
    try:
        return time.time() - float(invite['created']) > 86400
    except (ValueError, TypeError, KeyError):
        return False

def _claim_invite_in_transaction(conn, invite, token):
    """Claim an empty seat atomically. Notify only after the transaction commits."""
    if token != invite['owner_token'] and not invite['opponent_token'] and invite['status'] == 'waiting':
        row = conn.execute(
            "UPDATE telegram_invites SET opponent_token=? WHERE invite_id=? "
            "AND opponent_token IS NULL AND owner_token<>? AND settings_json IS NOT NULL AND status='waiting' AND created>=? RETURNING *, "
            "(SELECT username FROM players WHERE token=telegram_invites.settings_setter) AS setter_username",
            (token, invite['invite_id'], token, time.time()-86400)).fetchone()
        if row is not None:
            return dict(row), True
        current = invite_row(invite['invite_id'], conn)
        if current is None:
            raise ValueError('invitation_not_found')
        return current, False
    return invite, False


def _invite_view(invite, token, conn):
    anonymous = bool(invite.get('inline_sender_token') and not invite.get('settings_json'))
    sender = invite.get('inline_sender_token') or ''
    gateway = sender.startswith(('g2:', 'gw:'))
    creator = gateway and sender == inline_gateway.creator_marker(invite['invite_id'], token)
    is_owner = creator if anonymous else token == invite['owner_token']
    is_opponent = token == invite.get('opponent_token')
    settings = json.loads(invite['settings_json']) if invite.get('settings_json') else None
    # The UI needs only the display name; avoid loading or invalidating a full player profile.
    if 'setter_username' in invite:
        name = invite['setter_username']
    else:
        setter = conn.execute('SELECT username FROM players WHERE token=?',
                              (invite['settings_setter'],)).fetchone() if invite.get('settings_setter') else None
        name = setter['username'] if setter else None
    setter_profile = {'username': name} if name is not None else None
    can_join = invite['status'] == 'waiting' and not invite.get('opponent_token') and not is_owner
    role = 'player' if is_owner or is_opponent or can_join else 'spectator'
    # Never expose the anonymous sender on an unconfigured inline challenge.
    owner_name, owner_rating = invite.get('owner_username'), invite.get('owner_rating')
    if not anonymous and ('owner_username' not in invite or 'owner_rating' not in invite):
        owner = conn.execute('SELECT username,rating FROM players WHERE token=?', (invite['owner_token'],)).fetchone()
        owner_name, owner_rating = (owner['username'], owner['rating']) if owner else (None, None)
    return {'invite_id': invite['invite_id'], 'status': invite['status'], 'role': role,
            'owner_username': None if anonymous else owner_name,
            'owner_rating': None if anonymous else owner_rating,
            'is_owner': is_owner, 'is_opponent': is_opponent, 'can_join': can_join, 'settings_locked': bool(settings),
            'can_configure': not settings and (not gateway or creator),
            'settings': settings, 'settings_setter': setter_profile, 'owner_ready': bool(invite['owner_ready']),
            'opponent_ready': bool(invite['opponent_ready']), 'opponent_joined': bool(invite.get('opponent_token')),
            'game_id': invite.get('game_id'), 'expires_at': float(invite['created'])+86400 if invite['status']=='waiting' else None}


def _challenge_response(invite_id, action, settings=None, socket_token=None, socket_sid=None, auto_start=False):
    """One checkout/commit per HTTP operation. Keep the existing auth and rate limits."""
    started = time.monotonic()
    changed = False
    error = None
    if not isinstance(invite_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16}', invite_id):
        return jsonify({'error': 'invitation_not_found'}), 404
    try:
        with db_connect() as conn:
            token = telegram_auth_token(conn) if socket_token is None else socket_token
            if not token or (socket_token is None and not token.startswith('tg:')):
                return jsonify({'error': 'telegram_auth_required'}), 401
            if not rate_allowed(('invite-read' if action == 'read' else 'invite-write', token),
                                45 if action == 'read' else 20):
                return jsonify({'error': 'rate_limited'}), 429
            if action!='read' and staff_restricted([token],conn=conn):
                return jsonify({'error':'matchmaking_restricted'}),403
            # Common path: confirm an existing player's settings/readiness in one SQL
            # statement. The seat, waiting status and lock predicates are atomic.
            # RETURNING includes only a display name from the player table; never a token in the response.
            fast = None
            if action == 'settings':
                fast = conn.execute(
                    "UPDATE telegram_invites SET owner_token=?,settings_json=?,settings_setter=?,opponent_token=NULL,owner_ready=1,opponent_ready=0 "
                    "WHERE invite_id=? AND (substr(inline_sender_token,1,3)='tg:' OR inline_sender_token=?) "
                    "AND settings_json IS NULL AND status='waiting' AND created>=? "
                    "RETURNING *, (SELECT username FROM players WHERE token=?) AS setter_username, "
                    "(SELECT username FROM players WHERE token=?) AS owner_username, (SELECT rating FROM players WHERE token=?) AS owner_rating",
                    (token,json.dumps(settings),token,invite_id,inline_gateway.creator_marker(invite_id,token),
                     time.time()-86400,token,token,token)).fetchone()
            if action == 'settings' and fast is None:
                fast = conn.execute(
                    "UPDATE telegram_invites SET settings_json=?,settings_setter=? WHERE invite_id=? "
                    "AND inline_sender_token IS NULL AND (owner_token=? OR opponent_token=?) AND settings_json IS NULL AND status='waiting' AND created>=? "
                    "RETURNING *, (SELECT username FROM players WHERE token=?) AS setter_username, "
                    "(SELECT username FROM players WHERE token=telegram_invites.owner_token) AS owner_username, "
                    "(SELECT rating FROM players WHERE token=telegram_invites.owner_token) AS owner_rating",
                    (json.dumps(settings), token, invite_id, token, token, time.time()-86400, token)).fetchone()
            elif action == 'ready':
                # Claim an open opponent seat and confirm it atomically; existing
                # owners and opponents retain their established seat. No optimistic
                # readiness or parallel writes from the browser.
                fast = conn.execute(
                    "UPDATE telegram_invites SET "
                    "opponent_token=CASE WHEN opponent_token IS NULL AND owner_token<>? THEN ? ELSE opponent_token END, "
                    "owner_ready=CASE WHEN owner_token=? THEN 1 ELSE owner_ready END, "
                    "opponent_ready=CASE WHEN opponent_token=? OR (opponent_token IS NULL AND owner_token<>?) THEN 1 ELSE opponent_ready END "
                    "WHERE invite_id=? AND status='waiting' AND settings_json IS NOT NULL AND created>=? "
                    "AND ((owner_token=? AND owner_ready=0) OR (opponent_token=? AND opponent_ready=0) OR (opponent_token IS NULL AND owner_token<>?)) "
                    "RETURNING *, (SELECT username FROM players WHERE token=telegram_invites.settings_setter) AS setter_username, "
                    "(SELECT username FROM players WHERE token=telegram_invites.owner_token) AS owner_username, "
                    "(SELECT rating FROM players WHERE token=telegram_invites.owner_token) AS owner_rating",
                    (token,token,token,token,token,invite_id,time.time()-86400,token,token,token)).fetchone()
            if fast is not None:
                if v7_invite_expired(dict(fast)):
                    return jsonify({'error': 'invitation_not_found_or_expired'}), 404
                changed = True
                invite = dict(fast)
                view = _invite_view(invite, token, conn)
            else:
                invite = invite_row(invite_id, conn)
                if not invite or invite.get('status') == 'cancelled' or v7_invite_expired(invite):
                    return jsonify({'error': 'invitation_not_found_or_expired'}), 404
                if (action == 'settings' and not invite.get('settings_json')
                        and (invite.get('inline_sender_token') or '').startswith(('g2:', 'gw:'))):
                    return jsonify({'error': 'creator_required'}), 403
                # Opening or configuring a challenge must not reserve its seat.
                if action == 'ready' and invite.get('settings_json'):
                    invite, changed = _claim_invite_in_transaction(conn, invite, token)
                eligible = token in (invite['owner_token'], invite.get('opponent_token')) or (not invite.get('opponent_token') and invite['status'] == 'waiting' and (action == 'settings' or (action == 'ready' and not invite.get('settings_json'))))
                if action != 'read' and not eligible:
                    return jsonify({'error': 'spectators_cannot_change_settings' if action == 'settings' else 'spectators_cannot_ready'}), 403
                if action == 'settings':
                    row = conn.execute("UPDATE telegram_invites SET settings_json=?,settings_setter=? WHERE invite_id=? "
                                       "AND settings_json IS NULL AND status='waiting' AND created>=? "
                                       "AND inline_sender_token IS NULL AND (owner_token=? OR opponent_token=? OR opponent_token IS NULL) RETURNING *",
                                       (json.dumps(settings), token, invite_id, time.time()-86400, token, token)).fetchone()
                    if row is None:
                        invite = invite_row(invite_id, conn)
                        # Return the authoritative state even if another player won the race.
                        error = 'settings_already_locked'
                    else:
                        invite = dict(row)
                        changed = True
                elif action == 'ready':
                    if not invite.get('settings_json'):
                        error = 'settings_not_saved'
                    else:
                        col = 'owner_ready' if token == invite['owner_token'] else 'opponent_ready'
                        if not invite[col] and invite['status'] == 'waiting':
                            row = conn.execute(f"UPDATE telegram_invites SET {col}=1 WHERE invite_id=? AND status='waiting' AND created>=? RETURNING *", (invite_id, time.time()-86400)).fetchone()
                            invite = dict(row) if row is not None else invite_row(invite_id, conn)
                            changed = changed or row is not None
                if not invite:
                    return jsonify({'error': 'invitation_not_found'}), 404
                view = _invite_view(invite, token, conn)
        # The authenticated second Ready uses the just-committed row. An
        # explicit start event remains a fallback after connection loss.
        if auto_start and socket_sid and not error and action == 'ready' and view['status'] == 'waiting' and view['owner_ready'] and view['opponent_ready'] and view['role'] == 'player':
            gid = v75_start_ready_invite(invite_id, invite, automatic=True)
            if gid:
                view.update(status='started', game_id=gid, expires_at=None)
                invite = {**invite, 'status':'started', 'game_id':gid}
        if changed:
            v72_publish_invite_state(invite, view, skip_sid=socket_sid)
        if error:
            return jsonify({'error': error, **view}), 409
        return jsonify(view if action == 'read' else {'ok': True, 'both_ready': bool(view['owner_ready'] and view['opponent_ready']), **view})
    except Exception:
        app.logger.warning('Challenge %s storage temporarily unavailable', action)
        return jsonify({'error': 'challenge_temporarily_unavailable'}), 503
    finally:
        app.logger.info('Challenge %s completed in %.3fs', action, time.monotonic() - started)


@app.get('/telegram/invites/<invite_id>')
def telegram_invite_get(invite_id):
    return _challenge_response(invite_id, 'read')


def _challenge_settings(data):
    if not isinstance(data, dict):
        return None
    control = str(data.get('control', ''))
    side = str(data.get('side', 'random'))
    rated = data.get('rated', True)
    if not parse_control(control) or side not in ('white', 'black', 'random') or type(rated) is not bool:
        return None
    length=data.get('series',1)
    if type(length) is not int or length not in (1,3,5,7,10):return None
    settings={'control':control,'rated':rated,'side':side}
    if length>1: settings['series']=length
    return settings


@app.post('/telegram/invites/<invite_id>/settings')
def telegram_invite_settings(invite_id):
    settings = _challenge_settings(request.get_json(silent=True))
    if settings is None:
        return jsonify({'error': 'invalid_settings'}), 400
    return _challenge_response(invite_id, 'settings', settings)


@app.post('/telegram/invites/<invite_id>/ready')
def telegram_invite_ready(invite_id):
    return _challenge_response(invite_id, 'ready')


@secure_event('v7_invite_create')
def v7_invite_create(data):
    token = SID_TOKENS.get(request.sid)
    if not token or SESSIONS.get(token) != request.sid:
        return {'ok':False,'message':'Connect before creating a challenge.'}
    settings = _challenge_settings(data)
    length = data.get('series',1)
    if not settings or type(length) is not int or length not in (1,3,5,7,10):
        return {'ok':False,'message':'Invalid challenge settings.'}
    if not rate_allowed(('invite-create',token),20):
        return {'ok':False,'message':'Too many invitations. Try again later.'}
    with STATE_LOCK:
        if game_for_player(token)[0]:
            return {'ok':False,'message':'Finish your current match first.'}
    settings.update(v7_web=True,series=length)
    invite_id=secrets.token_urlsafe(12)
    with db_connect() as conn:
        conn.execute('INSERT INTO telegram_invites(invite_id,owner_token,created,settings_json,settings_setter) VALUES(?,?,?,?,?)',
                     (invite_id,token,time.time(),json.dumps(settings),token))
    return {'ok':True,'invite_id':invite_id}

@secure_event('challenge_action')
def challenge_action(data):
    # The same registered, signed Telegram session used by multiplayer. No
    # client-supplied identity; enforce expiry and shared invitation write budget.
    sid = request.sid
    token = SID_TOKENS.get(sid, '')
    if (not token or SID_EXPIRES.get(sid, 0) <= time.time()
            or SESSIONS.get(token) != sid):
        return {'status': 401, 'data': {'error': 'telegram_auth_required'}}
    action = data.get('action')
    if action not in ('read', 'settings', 'ready'):
        return {'status': 400, 'data': {'error': 'invalid_action'}}
    settings = _challenge_settings(data) if action == 'settings' else None
    if action == 'settings' and settings is None:
        return {'status': 400, 'data': {'error': 'invalid_settings'}}
    # Share HTTP capacity so a new transport cannot bypass DB resource limits.
    if not HTTP_DATA_SLOTS.acquire(blocking=False):
        return {'status': 503, 'data': {'error': 'server_busy'}}
    try:
        response = app.make_response(_challenge_response(data.get('invite_id'), action, settings,
                                                        socket_token=token, socket_sid=sid, auto_start=True))
        return {'status': response.status_code, 'data': response.get_json()}
    finally:
        HTTP_DATA_SLOTS.release()


@secure_event('start_private_invite')
def start_private_invite(data):
    invite_id = (data or {}).get('invite_id')
    return v75_start_ready_invite(invite_id)


def v75_start_ready_invite(invite_id, invite=None, automatic=False):
    token = SID_TOKENS.get(request.sid)
    try:
        if invite is None:
            invite = invite_row(invite_id)
    except Exception:
        emit('action_error', {'action': 'start_private_invite', 'invite_id': invite_id, 'message': 'Challenge storage temporarily unavailable. Retry connection.'})
        return
    with STATE_LOCK:
        if not token or SID_TOKENS.get(request.sid) != token or SESSIONS.get(token) != request.sid or not invite or invite.get('status') == 'cancelled' or v7_invite_expired(invite) or token not in (invite['owner_token'], invite.get('opponent_token')):
            emit('action_error', {'action': 'start_private_invite', 'invite_id': invite_id, 'message': 'You are not a player in this invitation.'})
            return
        existing_id = invite.get('game_id') or next((gid for gid, g in GAMES.items() if g.get('private_invite_id') == invite_id), None)
        if existing_id:
            if automatic:
                return existing_id
            game = GAMES.get(existing_id)
            if game:
                if token in (game['white_token'], game['black_token']):
                    resume_game_clock(game)
                join_room(existing_id)
                emit('resume_game' if token in (game['white_token'], game['black_token']) else 'watch_game_data',
                     game_payload(existing_id, game, token if token in (game['white_token'], game['black_token']) else None))
                emit('chat_history', list(game['chat']))
            return
        if not invite['settings_json'] or not invite['owner_ready'] or not invite['opponent_ready']:
            emit('action_error', {'action': 'start_private_invite', 'invite_id': invite_id, 'message': 'Both players must save settings and confirm Ready.'})
            return
        owner_sid = SESSIONS.get(invite['owner_token'])
        opponent_sid = SESSIONS.get(invite['opponent_token'])
        if not owner_sid or not opponent_sid or any(SID_TOKENS.get(sid) != t or SID_EXPIRES.get(sid, 0) <= time.time() for sid, t in ((owner_sid, invite['owner_token']), (opponent_sid, invite['opponent_token']))):
            emit('action_error', {'action': 'start_private_invite', 'invite_id': invite_id, 'message': 'Both players must be connected to start.'})
            return
        if any(game_for_player(t)[0] for t in (invite['owner_token'], invite['opponent_token'])):
            emit('action_error', {'action': 'start_private_invite', 'invite_id': invite_id, 'message': 'Finish your active match before starting this challenge.'})
            return
        if staff_match_block([invite['owner_token'],invite['opponent_token']],'start_private_invite'):return
        settings = json.loads(invite['settings_json'])
        setter = invite.get('settings_setter') or invite['owner_token']
        owner_side = settings['side'] if setter == invite['owner_token'] else 'random'
        opponent_side = settings['side'] if setter == invite['opponent_token'] else 'random'
        owner_prefs = {'control': settings['control'], 'rated': settings['rated'], 'side': owner_side}
        opponent_prefs = {'control': settings['control'], 'rated': settings['rated'], 'side': opponent_side}
        try:
            WAITING.pop(invite['owner_token'],None);WAITING.pop(invite['opponent_token'],None)
            series=v7_new_series(invite['owner_token'], invite['opponent_token'], settings.get('series'))
            game_id = start_game(invite['owner_token'], invite['opponent_token'], owner_prefs, opponent_prefs,
                                 owner_sid, opponent_sid, private_invite_id=invite_id, v7_series=series)
        except Exception:
            app.logger.warning('Challenge start temporarily unavailable')
            emit('action_error', {'action': 'start_private_invite', 'invite_id': invite_id, 'message': 'Could not start match yet. Retrying when connected.'})
            return
        socketio.emit('private_game_started', {'invite_id': invite_id, 'game_id': game_id}, to='invite:' + invite_id)
        return game_id


@secure_event('join_private_invite')
def join_private_invite(data):
    token = SID_TOKENS.get(request.sid)
    invite_id = (data or {}).get('invite_id')
    if not token or SESSIONS.get(token) != request.sid:
        emit('action_error', {'action': 'join_private_invite', 'invite_id': invite_id, 'message': 'Invitation unavailable.'})
        return
    try:
        with db_connect() as conn:
            invite = invite_row(invite_id, conn)
            if not invite or invite.get('status') == 'cancelled' or v7_invite_expired(invite):
                emit('action_error', {'action': 'join_private_invite', 'invite_id': invite_id, 'message': 'Invitation unavailable.'})
                return
            view = _invite_view(invite, token, conn)
        if (view['status'] == 'waiting' and view['owner_ready'] and view['opponent_ready']):
            v72_publish_invite_state(invite, view, skip_sid=request.sid)
    except Exception:
        emit('action_error', {'action': 'join_private_invite', 'invite_id': invite_id, 'message': 'Challenge temporarily unavailable. Retry connection.'})
        return
    game_id = invite.get('game_id')
    # Recover a committed pair of Ready confirmations on authenticated rejoin.
    # Existing start routine checks both sessions and atomically claims the game.
    if not game_id and view['status'] == 'waiting' and (view['is_owner'] or view['is_opponent']) and view['owner_ready'] and view['opponent_ready']:
        recovered = v75_start_ready_invite(invite_id, automatic=True)
        if recovered:
            game_id = recovered
    if not game_id:
        join_room('invite:' + invite_id)
        emit('private_invite_state', view)
        return
    if invite.get('status')=='finished':
        with db_connect() as conn:
            completed=conn.execute('SELECT * FROM history WHERE game_id=?',(game_id,)).fetchone()
        if completed:
            item=arena_v77.safe_history(completed)
            if token in (completed['white_token'],completed['black_token']):
                item['my_color']='w' if token==completed['white_token'] else 'b'
            emit('v77_link_replay',item);return
    game = GAMES.get(game_id)
    if not game:
        emit('action_error', {'action': 'join_private_invite', 'invite_id': invite_id, 'message': 'Saved game could not be restored.'})
        return
    if view['role']!='player' and game_for_player(token)[0]:
        emit('action_error',{'action':'join_private_invite','message':'Finish your active match first.'});return
    old_watch=V71_VIEWERS.get(request.sid)
    if old_watch and old_watch!=game_id:leave_room(old_watch,sid=request.sid)
    join_room(game_id)
    if view['role'] == 'player':
        with STATE_LOCK:
            if GAMES.get(game_id) is not game:
                emit('action_error', {'action': 'join_private_invite', 'invite_id': invite_id, 'message': 'Invitation unavailable.'})
                return
            resume_game_clock(game)
        v71_set_spectator(request.sid)
        emit('resume_game', game_payload(game_id, game, token))
    else:
        v71_set_spectator(request.sid, game_id)
        payload = game_payload(game_id, game)
        payload['spectator'] = True
        emit('watch_game_data', payload)
    emit('chat_history', list(game.get('chat', [])))


def create_telegram_invite_for_user(telegram_user_id, username='', first_name='', last_name='', anonymous_inline=False):
    if not rate_allowed(('invite-create', 'tg:' + str(telegram_user_id)), 20):
        raise ValueError('invitation_rate_limit')
    invite_id = secrets.token_urlsafe(12)
    with db_connect() as conn:
        if staff_restricted(['tg:'+str(telegram_user_id)],conn=conn):raise ValueError('matchmaking_restricted')
        if USE_POSTGRES:
            token = 'tg:' + str(telegram_user_id)
            label = (' '.join(x for x in (str(first_name or '').strip(), str(last_name or '').strip()) if x) or str(username or '').strip() or 'Telegram player')[:32]
            conn.execute('''WITH player_ready AS (
                INSERT INTO players(token,username,rating,avatar) VALUES(?,?,1200,'')
                ON CONFLICT(token) DO UPDATE SET username=CASE WHEN excluded.username='Telegram player' THEN players.username ELSE excluded.username END RETURNING token
                )
                INSERT INTO telegram_invites(invite_id,owner_token,created,inline_sender_token)
                SELECT ?,token,?,? FROM player_ready''',
                (token,label,invite_id,time.time(),token if anonymous_inline else None))
        else:
            token, _ = _upsert_telegram_player(conn, telegram_user_id, first_name, '', last_name, username)
            conn.execute('INSERT INTO telegram_invites(invite_id,owner_token,created,inline_sender_token) VALUES(?,?,?,?)',
                         (invite_id, token, time.time(), token if anonymous_inline else None))
    with PLAYER_CACHE_LOCK:
        PLAYER_CACHE.pop(token, None)
    return invite_id


def telegram_welcome_ratings(telegram_user_id):
    token = 'tg:' + str(telegram_user_id)
    with db_connect() as conn:
        player = conn.execute('SELECT rating,games,wins FROM players WHERE token=?', (token,)).fetchone()
        rows = conn.execute('SELECT category,rating,games FROM arena_category_ratings WHERE player_token=?', (token,)).fetchall() if player else []
    return {'rating': player['rating'] if player else 1200, 'games': player['games'] if player else 0,
            'wins': player['wins'] if player else 0,
            'ratings': {r['category']: {'rating': r['rating'], 'games': r['games']} for r in rows}}


def create_private_invite(telegram_user_id, username='', first_name=''):
    """Backward-compatible name used by earlier Telegram bot builds."""
    return create_telegram_invite_for_user(telegram_user_id, username, first_name)

# ---- V7.7 moderation, account progress and public match sharing ----
def v77_page(data):
    offset=data.get('offset',0)
    return offset if type(offset) is int and 0<=offset<=100000 else None

def v77_code_token(conn,code):
    if not isinstance(code,str) or not re.fullmatch(r'[A-Za-z0-9_-]{12}',code):return None
    row=conn.execute('SELECT player_token FROM arena_friend_codes WHERE public_code=?',(code,)).fetchone()
    return row['player_token'] if row else None

def v77_codes(conn,tokens):
    tokens=list(dict.fromkeys(tokens))
    if not tokens:return {}
    marks=','.join('?' for _ in tokens)
    q='SELECT player_token,public_code FROM arena_friend_codes WHERE player_token IN ('+marks+')'
    found={r['player_token']:r['public_code'] for r in conn.execute(q,tuple(tokens)).fetchall()}
    missing=[t for t in tokens if t not in found]
    if missing:
        values=','.join('(?,?)' for _ in missing)
        params=tuple(v for t in missing for v in (t,secrets.token_urlsafe(9)))
        conn.execute('INSERT INTO arena_friend_codes(player_token,public_code) VALUES '+values+' ON CONFLICT(player_token) DO NOTHING',params)
        found={r['player_token']:r['public_code'] for r in conn.execute(q,tuple(tokens)).fetchall()}
    return found

def v77_case_rows(conn,target=None,offset=0):
    q="""SELECT j.game_id,j.player_token,j.control,j.status,j.metrics_json,j.created,p.username,c.decision,
         c.note FROM arena_fairplay_jobs j JOIN players p ON p.token=j.player_token
         LEFT JOIN arena_v77_cases c ON c.game_id=j.game_id AND c.player_token=j.player_token"""
    rows=conn.execute(q+(" WHERE j.player_token=?" if target else "")+
        " ORDER BY CASE WHEN j.status='review' AND (c.decision IS NULL OR c.decision IN ('under_review','monitoring')) THEN 0 ELSE 1 END,j.created DESC LIMIT 21 OFFSET ?",
        (target,offset) if target else (offset,)).fetchall()
    cases=[]
    codes=v77_codes(conn,[r['player_token'] for r in rows[:20] if not v71_is_owner(r['player_token'])])
    for r in rows[:20]:
        if v71_is_owner(r['player_token']):continue
        m=json.loads(r['metrics_json'] or '{}');m.pop('evidence',None)
        cases.append({'game_id':r['game_id'],'code':codes[r['player_token']],'name':r['username'],
            'control':r['control'],'status':r['status'],'created':r['created'],'decision':r['decision'],'metrics':m})
    return {'cases':cases,'more':len(rows)>20}

@secure_event('v77_owner')
def v77_owner(data):
    token=SID_TOKENS.get(request.sid)
    action=data.get('action');offset=v77_page(data)
    if not isinstance(action,str):return {'ok':False,'message':'Invalid action.'}
    if not token or not token.startswith('tg:'):return {'ok':False,'message':'Staff access required.'}
    if offset is None:return {'ok':False,'message':'Invalid page.'}
    online=[]
    if action=='directory' and data.get('sort')=='online':
        with STATE_LOCK:online=list(SESSIONS)[:SOCKET_CONNECTION_MAX]
    with db_connect() as conn:
        role=staff_role(token,conn)
        if role=='player' or (action=='analytics' and role!='founder'):return {'ok':False,'message':'Access revoked.'}
        permission='players' if action in ('directory','player','game') else 'fairplay'
        if action!='analytics' and not staff_has(token,permission,conn):return {'ok':False,'message':'Permission denied.'}
        if action=='directory':
            q=data.get('q','');sort=data.get('sort','name')
            if not isinstance(q,str) or len(q)>80:return {'ok':False,'message':'Invalid search.'}
            order={'name':'LOWER(p.username),p.token','rating':'p.rating DESC,p.token','activity':'p.games DESC,p.token','recent':'CASE WHEN r.created IS NULL THEN 1 ELSE 0 END,r.created DESC,p.token','review':'p.games DESC,p.token','online':'LOWER(p.username),p.token'}.get(sort)
            if order is None:return {'ok':False,'message':'Invalid filter.'}
            sql="""SELECT p.token,p.username,p.rating,p.games,p.avatar,r.created,sr.role AS directory_role FROM players p
              LEFT JOIN arena_staff_roles sr ON sr.player_token=p.token LEFT JOIN arena_v77_registration r ON r.player_token=p.token WHERE LOWER(p.username) LIKE ? ESCAPE '!'"""
            params=['%'+q.lower().replace('!','!!').replace('%','!%').replace('_','!_')+'%']
            if sort=='review':sql+=" AND EXISTS (SELECT 1 FROM arena_fairplay_jobs j LEFT JOIN arena_v77_cases c ON c.game_id=j.game_id AND c.player_token=j.player_token WHERE j.player_token=p.token AND j.status='review' AND (c.decision IS NULL OR c.decision IN ('monitoring','under_review')))"
            if sort=='online':
                if not online:return {'ok':True,'players':[],'more':False}
                sql+=' AND p.token IN ('+','.join('?' for _ in online)+')';params+=online
            rows=conn.execute(sql+' ORDER BY '+order+' LIMIT 21 OFFSET ?',(*params,offset)).fetchall()
            codes=v77_codes(conn,[r['token'] for r in rows[:20]])
            return {'ok':True,'more':len(rows)>20,'players':[{**{k:r[k] for k in ('username','rating','games','created')},'avatar':safe_avatar(r['avatar']),'code':codes[r['token']],'online':v6_online(r['token']),'role':'founder' if v71_is_owner(r['token']) else r['directory_role'] if r['directory_role'] in ('admin','moderator') else 'player'} for r in rows[:20]]}
        if action=='analytics':return {'ok':True,**arena_v77.analytics(conn,data.get('days'))}
        if action=='cases':
            open_count=conn.execute("SELECT COUNT(*) AS n FROM arena_fairplay_jobs j LEFT JOIN arena_v77_cases c ON c.game_id=j.game_id AND c.player_token=j.player_token WHERE j.status='review' AND (c.decision IS NULL OR c.decision IN ('under_review','monitoring'))").fetchone()['n']
            return {'ok':True,'open_review':open_count,**v77_case_rows(conn,offset=offset)}
        if action=='reports':
            rows=conn.execute("""SELECT r.game_id,r.reason,r.created,p.username,r.target,c.decision FROM arena_v77_reports r JOIN players p ON p.token=r.target LEFT JOIN arena_v77_cases c ON c.game_id=r.game_id AND c.player_token=r.target ORDER BY r.created DESC LIMIT 21 OFFSET ?""",(offset,)).fetchall()
            codes=v77_codes(conn,[r['target'] for r in rows[:20]])
            return {'ok':True,'reports':[{**{k:r[k] for k in ('game_id','reason','created','username','decision')},'code':codes[r['target']]} for r in rows[:20]],'more':len(rows)>20}
        target=v77_code_token(conn,data.get('code'))
        if not target:return {'ok':False,'message':'Player not found.'}
        if action=='player':
            p=conn.execute('SELECT username,rating,games,wins,losses,draws,avatar FROM players WHERE token=?',(target,)).fetchone()
            if not p:return {'ok':False,'message':'Player not found.'}
            r=conn.execute('SELECT created FROM arena_v77_registration WHERE player_token=?',(target,)).fetchone()
            rows=conn.execute('SELECT id,game_id,white_name,black_name,result,control,created,white_rating,black_rating,rated,CASE WHEN white_token=? THEN white_rating ELSE black_rating END AS player_rating FROM history WHERE white_token=? OR black_token=? ORDER BY id DESC LIMIT 21 OFFSET ?',(target,target,target,offset)).fetchall()
            return {'ok':True,'profile':{**dict(p),'avatar':safe_avatar(p['avatar'])},'registered':r['created'] if r else None,'online':v6_online(target),'role':staff_role(target,conn),
                    'training':arena_v77.training_summary(conn,target),'games':[dict(x) for x in rows[:20]],'more':len(rows)>20,**{'screening':v77_case_rows(conn,target)['cases']}}
        gid=data.get('game_id')
        if not isinstance(gid,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,40}',gid):return {'ok':False,'message':'Invalid game.'}
        row=conn.execute('SELECT * FROM history WHERE game_id=? AND (white_token=? OR black_token=?)',(gid,target,target)).fetchone()
        if not row:return {'ok':False,'message':'Completed game not found.'}
        if action=='game':return {'ok':True,'game':arena_v77.safe_history(row)}
        if action=='decision':
            if role!='founder' and staff_role(target,conn)!='player':return {'ok':False,'message':'Staff account protected.'}
            ok=arena_v77.decision(conn,gid,target,data.get('decision'),data.get('note',''))
            if ok:staff_log(conn,token,role,target,'fairplay_decision',str(data.get('decision'))+' · '+gid)
            return {'ok':ok}
        j=conn.execute('SELECT * FROM arena_fairplay_jobs WHERE game_id=? AND player_token=?',(gid,target)).fetchone()
        if action=='rescreen':
            if role!='founder' and staff_role(target,conn)!='player':return {'ok':False,'message':'Staff account protected.'}
            if not rate_allowed(('v77-deep-review',gid,target),2,600):return {'ok':False,'message':'Please wait before re-screening this game.'}
            if v71_is_owner(target):return {'ok':False,'message':'Founder screening exempt.'}
            # Reuse timing only when recorded; never invent missing timing.
            if j:
                if j['status'] in ('running','pending'):return {'ok':True,'queued':True}
                old_metrics=json.loads(j['metrics_json'] or '{}');old_metrics['deep_requested']=True
                conn.execute("UPDATE arena_fairplay_jobs SET status='pending',attempts=0,lease_until=0,metrics_json=? WHERE game_id=? AND player_token=?",(json.dumps(old_metrics),gid,target))
            else:
                color='w' if row['white_token']==target else 'b'
                conn.execute('INSERT INTO arena_fairplay_jobs(game_id,player_token,color,control,rating,timing_json,created) VALUES(?,?,?,?,?,?,?) ON CONFLICT(game_id,player_token) DO NOTHING',
                    (gid,target,color,row['control'],row['white_rating'] if color=='w' else row['black_rating'],'[]',time.time()))
            return {'ok':True,'queued':True}
        if action=='case':
            c=conn.execute('SELECT decision,note,updated FROM arena_v77_cases WHERE game_id=? AND player_token=?',(gid,target)).fetchone()
            logs=conn.execute('SELECT decision,note,created FROM arena_v77_case_log WHERE game_id=? AND player_token=? ORDER BY created DESC LIMIT 20',(gid,target)).fetchall()
            recent=v77_case_rows(conn,target)['cases']
            return {'ok':True,'game':arena_v77.safe_history(row),'status':j['status'] if j else 'not_screened',
              'metrics':json.loads(j['metrics_json'] or '{}') if j else {},'decision':dict(c) if c else None,'log':[dict(x) for x in logs],'history':recent}
    return {'ok':False,'message':'Unknown action.'}

@secure_event('v77_training')
def v77_training(data):
    with db_connect() as conn:return {'ok':arena_v77.training_record(conn,SID_TOKENS[request.sid],data)}

@secure_event('v77_report')
def v77_report(data):
    gid=data.get('game_id')
    if not isinstance(gid,str) or len(gid)>40:return {'ok':False,'message':'Invalid game.'}
    with db_connect() as conn:
        return {'ok':arena_v77.report(conn,gid,SID_TOKENS[request.sid],data.get('reason')),
                'message':'Report already submitted or game unavailable.'}

@secure_event('v77_spectators')
def v77_spectators(data):
    gid=data.get('game_id');sid=request.sid; token=SID_TOKENS[sid]
    if not isinstance(gid,str) or len(gid)>40:return {'ok':False}
    with STATE_LOCK:
        g=GAMES.get(gid)
        if not g or (token not in (g['white_token'],g['black_token']) and V71_VIEWERS.get(sid)!=gid):return {'ok':False,'message':'Game unavailable.'}
        with V71_VIEW_LOCK: viewers=list({SID_TOKENS.get(s) for s,i in V71_VIEWERS.items() if i==gid and SID_TOKENS.get(s)})
    # No user credential, IP, private Telegram identifier or chat history returned.
    return {'ok':True,'names':[get_player(t)['username'] for t in viewers[:200]]}

@secure_event('v77_feature')
def v77_feature(data):
    if not v71_is_owner(SID_TOKENS.get(request.sid)):return {'ok':False,'message':'Founder access required.'}
    gid=data.get('game_id')
    if not isinstance(gid,str) or len(gid)>40:return {'ok':False}
    with STATE_LOCK:
        g=GAMES.get(gid)
        if not g or not is_public_live_game(g):return {'ok':False,'message':'Public live games only.'}
    with db_connect() as conn:conn.execute('INSERT INTO arena_v77_featured(slot,game_id) VALUES(1,?) ON CONFLICT(slot) DO UPDATE SET game_id=excluded.game_id',(gid,))
    global V77_FEATURED
    V77_FEATURED=gid
    return {'ok':True}

@secure_event('v77_share_live')
def v77_share_live(data):
    gid=data.get('game_id');sid=request.sid;token=SID_TOKENS[sid]
    if not isinstance(gid,str) or len(gid)>40:return {'ok':False}
    with STATE_LOCK:
        g=GAMES.get(gid)
        public_live=bool(g and not g.get('result') and not g['board'].is_game_over())
    with db_connect() as conn:
        if not public_live:
            row=conn.execute('SELECT game_id FROM history h WHERE game_id=?',(gid,)).fetchone()
            if not row:return {'ok':False,'message':'Game unavailable.'}
        code=arena_v77.live_code(conn,gid)
    return {'ok':True,'code':code}

@secure_event('v77_open_live')
def v77_open_live(data):
    code=data.get('code')
    if not isinstance(code,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{24}',code):return {'ok':False,'message':'Invalid spectator link.'}
    with db_connect() as conn:
        r=conn.execute('SELECT game_id FROM arena_v77_live_links WHERE code=?',(code,)).fetchone()
        if not r:return {'ok':False,'message':'Link not found.'}
        gid=r['game_id']
        row=conn.execute('SELECT h.*, COALESCE(wp.avatar,\'\') AS white_avatar, COALESCE(bp.avatar,\'\') AS black_avatar FROM history h LEFT JOIN players wp ON wp.token=h.white_token LEFT JOIN players bp ON bp.token=h.black_token WHERE h.game_id=?',(gid,)).fetchone()
        if row:return {'ok':True,'game':arena_v77.safe_history(row)}
    # Existing watcher checks remain authoritative.
    with STATE_LOCK:
        g=GAMES.get(gid)
        if not g:return {'ok':False,'message':'Game unavailable.'}
        token=SID_TOKENS[request.sid]
        if game_for_player(token)[0] and token not in (g['white_token'],g['black_token']):return {'ok':False,'message':'Finish your active match first.'}
        old=V71_VIEWERS.get(request.sid)
        if old and old!=gid:leave_room(old,sid=request.sid)
    watch_game.__wrapped__({'game_id':gid})
    return {'ok':True,'watching':True}

def v77_remember_inline(invite_id,inline_id,animated):
    if not isinstance(inline_id,str) or not 1<=len(inline_id)<=512:return
    with db_connect() as conn:
        conn.execute('INSERT INTO arena_v77_inline(invite_id,inline_id,animated,stage,updated) VALUES(?,?,?,?,?) ON CONFLICT(invite_id) DO NOTHING',(invite_id,inline_id,int(animated),'waiting',time.time()))


def v84_notify_tournament(e):
    msg='Tournament completed.' if e['status']=='finished' else 'Tournament updated.'
    for p in e['players']:
        sid=SESSIONS.get(p['id'])
        pending=any(p['id'] in (m['white'],m['black']) and m['result'] is None and not m['game_id'] and m['round']==e['round'] for m in e['matches'])
        if sid:socketio.emit('v84_tournament_notice',{'id':e['id'],'title':e['title'],'message':msg,'status':e['status'],'attention':pending},to=sid)

def vT_available():
    with STATE_LOCK:
        busy={t for g in GAMES.values() if not g.get('result') and not g['board'].is_game_over() for t in (g['white_token'],g['black_token'])}
        available=set(SESSIONS)-busy
    with db_connect() as conn:
        banned={r['target'] for r in conn.execute("SELECT DISTINCT target FROM arena_staff_actions WHERE kind IN ('match_ban','account_ban') AND reversed=0 AND expires>?",(time.time(),)).fetchall()}
    return available-banned

def vT_view(e,token,owner):
    out=at84.public_view(e,token,owner)
    out['live_games']=[]
    if e['private'] and not (out['joined'] or owner):return out
    names={p['id']:p for p in e['players']}
    with STATE_LOCK:
        for m in e['matches']:
            if not m['game_id'] or m['result'] is not None:continue
            g=GAMES.get(m['game_id'])
            if not g or g.get('result') or g['board'].is_game_over():continue
            w,b=clock_values(g)
            out['live_games'].append({'match_id':m['id'],'round':m['round'],'white':names[m['white']]['name'],'black':names[m['black']]['name'],'fen':g['board'].fen(),'white_time':w,'black_time':b,'turn':'white' if g['board'].turn else 'black'})
            if len(out['live_games'])>=16:break
    return out

def vT_worker():
    startup=time.time()
    while True:
        delay=10
        try:
            with db_connect() as conn:
                rows=conn.execute("SELECT id,state_json FROM arena_tournaments WHERE state_json LIKE ? OR state_json LIKE ? OR state_json LIKE ? OR state_json LIKE ?",('%"status":"running"%','%"status": "running"%','%"status":"open"%','%"status": "open"%')).fetchall()
            candidates=[]
            for row in rows:
                preview=json.loads(row['state_json'])
                if preview['status']=='running' or (preview['status']=='open' and preview.get('starts_at') and preview['starts_at']<=time.time()):candidates.append(row)
            available=vT_available() if candidates else set()
            for row in candidates:
                changed=None
                with db_connect() as conn:
                    if not USE_POSTGRES:conn.execute('BEGIN IMMEDIATE')
                    ev=at84.load(conn,row['id'],USE_POSTGRES)
                    if ev and (ev['status']=='running' or (ev['status']=='open' and ev.get('starts_at'))):
                        delay=3
                        grace=False
                        if time.time()-startup<45:
                            for m in ev['matches']:
                                if m['result'] is None and not m['game_id'] and m.get('ready_until') and m['ready_until']<startup:
                                    m['ready_until']=startup+45;grace=True
                        if at84.tick(ev,online=available) or grace:
                            at84.save(conn,ev);changed=ev
                if changed:v84_notify_tournament(changed)
        except Exception:
            app.logger.exception('Tournament scheduler temporarily unavailable')
        socketio.sleep(delay)

# Tournament operations are authenticated; only Founder can publish/start/cancel.
def v101_achievement_summary(conn, token):
    rows = conn.execute("""SELECT COUNT(*) AS games,
        COALESCE(SUM(CASE WHEN (white_token=? AND result='1-0') OR (black_token=? AND result='0-1') THEN 1 ELSE 0 END),0) AS wins,
        COALESCE(SUM(CASE WHEN result='1/2-1/2' THEN 1 ELSE 0 END),0) AS draws
        FROM history WHERE white_token=? OR black_token=?""", (token,token,token,token)).fetchone()
    games,wins,draws = (int(rows[k]) for k in ('games','wins','draws'))
    awards = [{'name': name, 'earned': value >= target, 'progress': min(value,target), 'target': target}
              for name,value,target in [('First match',games,1),('First victory',wins,1),('Ten victories',wins,10),('Veteran',games,50),('Centurion',games,100)]]
    return {'ok':True,'games':games,'wins':wins,'draws':draws,'awards':awards,
            'title':'Centurion' if games>=100 else 'Veteran' if games>=50 else 'Commander' if wins>=10 else 'Knight' if wins else 'Challenger'}

@secure_event('v101_achievements')
def v101_achievements(data):
    with db_connect() as conn:
        return v101_achievement_summary(conn,SID_TOKENS[request.sid])

RANK_CATEGORIES=('Overall','Bullet','Blitz','Rapid','Classical')


def rank_query(category):
    # Category games are server-confirmed rated games, aggregated without guest identifiers.
    # Overall uses the rating-bearing category counts, rather than all casual games.
    if category == 'Overall':
        base = """SELECT p.token AS token, p.username AS name, p.avatar AS avatar, p.rating AS rating, SUM(c.games) AS games
                  FROM players p JOIN arena_category_ratings c ON c.player_token=p.token
                  GROUP BY p.token,p.username,p.avatar,p.rating HAVING SUM(c.games)>=5"""
        params = ()
    else:
        base = """SELECT p.token AS token,p.username AS name,p.avatar AS avatar,c.rating AS rating,c.games AS games
                  FROM arena_category_ratings c JOIN players p ON p.token=c.player_token
                  WHERE c.category=? AND c.games>=5"""
        params = (category,)
    # Window rank is computed before limiting, so the player's own rank is accurate.
    ranked = "WITH eligible AS (" + base + "), ranked AS (SELECT *, ROW_NUMBER() OVER (ORDER BY rating DESC,games DESC,token ASC) AS rank_no FROM eligible) "
    return ranked,params


@secure_event('v10_leaderboard')
def v10_leaderboard(data):
    category = data.get('category', 'Overall')
    if not isinstance(category,str) or category not in RANK_CATEGORIES:
        return {'ok': False, 'message': 'Invalid rating category.'}
    token = SID_TOKENS.get(request.sid)
    ranked,params=rank_query(category)
    with db_connect() as conn:
        rows = conn.execute(ranked + "SELECT * FROM ranked ORDER BY rank_no LIMIT 50", params).fetchall()
        mine = conn.execute(ranked + "SELECT * FROM ranked WHERE token=?", params + (token,)).fetchone()
    def public(r):
        return {'rank': int(r['rank_no']), 'name': str(r['name'])[:64], 'rating': int(r['rating']),
                'games': int(r['games']), 'me': r['token'] == token, 'avatar': safe_avatar(r['avatar'])}
    return {'ok': True, 'rows': [public(r) for r in rows], 'mine': public(mine) if mine else None}


@secure_event('v84_tournament')
def v84_tournament(data):
    token=SID_TOKENS.get(request.sid)
    action=data.get('action','list')
    owner=False
    eid=data.get('tournament_id','')
    if not isinstance(eid,str) or len(eid)>40:return {'ok':False,'message':'Invalid tournament.'}
    if action=='list':
        with db_connect() as conn:
            owner=staff_has(token,'tournaments',conn)
            rows=conn.execute('SELECT state_json FROM arena_tournaments ORDER BY created DESC LIMIT 100').fetchall()
        items=[]
        for row in rows:
            e=json.loads(row['state_json'])
            if not e['private'] or owner or any(p['id']==token for p in e['players']):
                items.append({k:e[k] for k in ('id','title','format','control','status','private','round','rounds')}|{'count':len(e['players']),'max_players':e['max_players'],'joined':any(p['id']==token for p in e['players']),'owner':owner})
        return {'ok':True,'items':items,'owner':owner}
    if action=='mine':
        with db_connect() as conn:
            owner=staff_has(token,'tournaments',conn)
            rows=conn.execute("SELECT state_json FROM arena_tournaments WHERE state_json LIKE ? OR state_json LIKE ? ORDER BY created DESC LIMIT 100",('%"status":"running"%','%"status": "running"%')).fetchall()
        for row in rows:
            e=json.loads(row['state_json'])
            if e['status']=='running' and any(p['id']==token for p in e['players']):
                return {'ok':True,'event':vT_view(e,token,owner)}
        return {'ok':True,'event':None}
    if action=='watch':
        with db_connect() as conn:
            owner=staff_has(token,'tournaments',conn);e=at84.load(conn,eid)
        if not e or (e['private'] and not owner and not any(p['id']==token for p in e['players'])):return {'ok':False,'message':'Tournament unavailable.'}
        match=next((m for m in e['matches'] if m['id']==data.get('match_id') and m['game_id'] and not m['result']),None)
        if not match:return {'ok':False,'message':'Match unavailable.'}
        with STATE_LOCK:
            if game_for_player(token)[0]:return {'ok':False,'message':'Finish your active game first.'}
            gid=match['game_id'];g=GAMES.get(gid);sid=request.sid
            if not g or g.get('result'):return {'ok':False,'message':'Match finished.'}
            v71_set_spectator(sid,gid);join_room(gid,sid=sid)
            payload=game_payload(gid,g);payload['spectator']=True
            emit('watch_game_data',payload);emit('chat_history',list(g.get('chat',[]))[-200:])
        return {'ok':True}
    if action=='detail':
        with db_connect() as conn:
            owner=staff_has(token,'tournaments',conn);e=at84.load(conn,eid)
        if not e:return {'ok':False,'message':'Tournament not found.'}
        return {'ok':True,'event':vT_view(e,token,owner)}
    new_game=None
    available=vT_available()
    with (STATE_LOCK if action=='ready' else nullcontext()):
        with db_connect() as conn:
            if not USE_POSTGRES:conn.execute('BEGIN IMMEDIATE')
            owner=staff_has(token,'tournaments',conn)
            if action in ('create','start','cancel') and not staff_has(token,'manage_tournaments',conn):return {'ok':False,'message':'Staff access required.'}
            if action=='create':
                title=data.get('title','');fmt=data.get('format');control=data.get('control');cap=data.get('max_players',16);rounds=data.get('rounds',5)
                if not isinstance(title,str) or not 1<=len(title.strip())<=64 or fmt not in at84.FORMATS or not isinstance(control,str) or not parse_control(control) or type(cap) is not int or not 2<=cap<=32 or type(rounds) is not int or not 1<=rounds<=10 or type(data.get('private',False)) is not bool:
                    return {'ok':False,'message':'Check tournament name, format, time and size.'}
                duration=data.get('duration',30);starts_at=data.get('starts_at')
                if type(duration) is not int or not 5<=duration<=180 or (starts_at is not None and (type(starts_at) not in (int,float) or not time.time()+10<=starts_at<=time.time()+30*86400)):
                    return {'ok':False,'message':'Invalid duration or scheduled start.'}
                e=at84.create(conn,title.strip(),fmt,control,data.get('private',False),cap,rounds,duration,starts_at)
            else:
                e=at84.load(conn,eid,USE_POSTGRES)
                if not e:return {'ok':False,'message':'Tournament not found.'}
                # The random 144-bit link is an invitation to a private event.
                member=next((p for p in e['players'] if p['id']==token),None)
                if action=='join':
                    if staff_restricted([token],conn=conn):return {'ok':False,'message':'Matchmaking temporarily restricted.'}
                    if not member:
                        if e['status']!='open' or len(e['players'])>=e['max_players']:return {'ok':False,'message':'Registration closed or full.'}
                        p=conn.execute('SELECT username,rating FROM players WHERE token=?',(token,)).fetchone()
                        if not p:return {'ok':False,'message':'Player unavailable.'}
                        e['players'].append({'id':token,'name':p['username'],'rating':p['rating']})
                elif action=='leave':
                    if e['status']!='open':return {'ok':False,'message':'Tournament has started.'}
                    e['players']=[p for p in e['players'] if p['id']!=token]
                elif action=='start':
                    try:at84.start(e,online=available)
                    except ValueError as exc:return {'ok':False,'message':str(exc)}
                elif action in ('pause','rejoin'):
                    if not member or e['status']!='running' or e['format']!='arena':return {'ok':False,'message':'Arena only.'}
                    if any(token in (m['white'],m['black']) and m['result'] is None for m in e['matches']):return {'ok':False,'message':'Finish or wait for your current pairing.'}
                    paused=set(e.get('paused',[]))
                    if action=='pause':paused.add(token)
                    else:paused.discard(token)
                    e['paused']=list(paused)
                    at84.tick(e,online=available)
                elif action=='cancel':
                    if e['status'] not in ('open','running'):return {'ok':False,'message':'Tournament already closed.'}
                    if any(m['game_id'] and not m['result'] for m in e['matches']):return {'ok':False,'message':'Finish active tournament games before cancelling.'}
                    e['status']='cancelled'
                elif action=='ready':
                    mid=data.get('match_id');m=next((m for m in e['matches'] if m['id']==mid),None)
                    if e['status']!='running' or not m or m['round']!=e['round'] or m['result'] or token not in (m['white'],m['black']):return {'ok':False,'message':'Match unavailable.'}
                    if m['game_id']:
                        gid=m['game_id'];g=GAMES.get(gid)
                        if not g or g.get('result'):return {'ok':False,'message':'Result is being saved. Refresh shortly.'}
                        new_game=(gid,g,[token],False)
                    else:
                        w,b=m['white'],m['black']
                        if staff_restricted([w,b],conn=conn):return {'ok':False,'message':'A player has an active matchmaking or account restriction.'}
                        if not m.get('ready_until'):m['ready_until']=time.time()+at84.READY_SECONDS
                        if time.time()>=m['ready_until']:return {'ok':False,'message':'Ready time expired. Waiting for next pairing.'}
                        if e['format']=='arena' and time.time()>=e.get('ends_at',0):return {'ok':False,'message':'Tournament time ended.'}
                        if game_for_player(token)[0]:return {'ok':False,'message':'Finish your active game first.'}
                        if token not in m['ready']:m['ready'].append(token)
                        if len(m['ready'])==2 and all(SESSIONS.get(x) and not game_for_player(x)[0] for x in (w,b)):
                            gid=secrets.token_urlsafe(12);initial,inc=parse_control(e['control'])
                            g={'board':chess.Board(),'white_token':w,'black_token':b,'white_time':float(initial),'black_time':float(initial),'increment':inc,'started':None,'created_at':time.time(),'control':e['control'],'chat':[],'draw_offer':None,'saved':False,'rated':False,'revision':0,'move_clocks':[],'tournament_id':e['id'],'tournament_private':e['private']}
                            persist_game_snapshot(gid,active_game_snapshot(g),connection=conn,create=True)
                            conn.execute('INSERT INTO arena_tournament_games(game_id,tournament_id,private) VALUES(?,?,?)',(gid,e['id'],int(e['private'])))
                            m['game_id']=gid;new_game=(gid,g,[w,b],True)
                elif action!='detail':return {'ok':False,'message':'Unknown action.'}
                if action!='detail':at84.save(conn,e)
            if action in ('create','start','cancel'):staff_log(conn,token,staff_role(token,conn),None,'tournament_'+action,e['title'])
        if new_game:
            gid,g,players,new=new_game
            if new:
                GAMES[gid]=g;g['started']=time.monotonic()
            else:resume_game_clock(g)
            for player in players:
                sid=SESSIONS.get(player)
                if not sid:continue
                WAITING.pop(player,None)
                for rid in [rid for rid,item in LOBBY.items() if item['owner']==player]:LOBBY.pop(rid,None)
                v71_set_spectator(sid);join_room(gid,sid=sid)
                socketio.emit('match_found' if new else 'resume_game',game_payload(gid,g,player),to=sid)
    if action in ('start','ready','pause','rejoin','cancel'):
        try:v84_notify_tournament(e)
        except Exception:app.logger.warning('Tournament notification unavailable')
    return {'ok':True,'event':vT_view(e,token,owner)}



@secure_event('arena_appearance')
def arena_appearance(data):
    token=SID_TOKENS.get(request.sid)
    if not token or not token.startswith('tg:'): return {'ok':False,'message':'Account required'}
    with db_connect() as conn:
        if data.get('action')=='save':
            b,p=data.get('board'),data.get('pieces')
            if b not in ('emerald','classic','grey','graphite','brown','walnut','ivory','marble') or p not in ('maestro','chessnut','cburnett','merida','staunty','california','cardinal','graphite'): return {'ok':False,'message':'Invalid appearance'}
            conn.execute('INSERT INTO arena_appearance(token,board,pieces) VALUES(?,?,?) ON CONFLICT(token) DO UPDATE SET board=excluded.board,pieces=excluded.pieces',(token,b,p))
        row=conn.execute('SELECT board,pieces FROM arena_appearance WHERE token=?',(token,)).fetchone()
        return {'ok':True,'appearance':dict(row) if row else None}

def arena_review_score(raw, board):
    """Validate a bounded white-relative score and a legal principal variation."""
    if not isinstance(raw,list) or len(raw)!=4: raise ValueError()
    kind,value,depth,pv=raw
    if kind not in ('cp','mate','winner') or type(value)!=int or abs(value)>20000 or type(depth)!=int or not 0<=depth<=100: raise ValueError()
    if kind=='winner' and (not board.is_checkmate() or value!=(1 if not board.turn else -1)): raise ValueError()
    if kind=='mate' and not 0<abs(value)<=600: raise ValueError()
    if not isinstance(pv,list) or len(pv)>8: raise ValueError()
    copy=board.copy(stack=False)
    for u in pv:
        if not isinstance(u,str) or len(u)>5: raise ValueError()
        m=chess.Move.from_uci(u)
        if m not in copy.legal_moves: raise ValueError()
        copy.push(m)

@secure_event('arena_review')
def arena_review(data):
    token=SID_TOKENS.get(request.sid)
    gid=data.get('game_id'); action=data.get('action')
    if not isinstance(gid,str) or not gid or action not in ('read','status','start','publish','pause'): return {'ok':False,'message':'Invalid review request'}
    if action in ('start','publish') and game_for_player(token)[0]:return {'ok':False,'message':'Finish your active match before reviewing'}
    now=time.time()
    with db_connect() as conn:
        h=conn.execute('SELECT * FROM history WHERE game_id=? ORDER BY id DESC LIMIT 1',(gid,)).fetchone()
        if not h or h['result'] not in ('1-0','0-1','1/2-1/2'): return {'ok':False,'message':'Completed game required'}
        participant=token in (h['white_token'],h['black_token'])
        reviewer=participant or bool(token and token.startswith('tg:'))
        r=conn.execute('SELECT * FROM arena_shared_review WHERE game_id=?',(gid,)).fetchone()
        claim=conn.execute('SELECT lease FROM arena_review_claim WHERE game_id=?',(gid,)).fetchone()
        lease=None
        if action=='start' and reviewer:
            if r and r['progress']<100 and claim and r['owner']==token and secrets.compare_digest(claim['lease'],str(data.get('lease') or '')) and r['updated']>=now-120:
                lease=claim['lease']
            elif not r or (r['progress']<100 and (r['updated']<now-120 or not claim)):
                game=chess.pgn.read_game(StringIO(h['pgn'] or ''))
                total=sum(1 for _ in game.mainline_moves()) if game and not game.errors else 0
                if not 0<total<=600: return {'ok':False,'message':'Unsupported game length'}
                name=(h['white_name'] if token==h['white_token'] else h['black_name'] if token==h['black_token'] else None)
                if not name:
                    player=conn.execute('SELECT username FROM players WHERE token=?',(token,)).fetchone()
                    name=(player['username'] if player else 'Spectator')+' (spectator)'
                fresh=secrets.token_urlsafe(24)
                if not r:
                    cur=conn.execute('INSERT INTO arena_shared_review(game_id,owner,name,total,updated) VALUES(?,?,?,?,?) ON CONFLICT(game_id) DO NOTHING',(gid,token,name,total,now))
                else:
                    cur=conn.execute("UPDATE arena_shared_review SET owner=?,name=?,total=?,progress=0,records='[]',updated=?,revision=revision+1 WHERE game_id=? AND revision=? AND progress<100",(token,name,total,now,gid,r['revision']))
                if cur.rowcount==1:
                    conn.execute('INSERT INTO arena_review_claim(game_id,lease) VALUES(?,?) ON CONFLICT(game_id) DO UPDATE SET lease=excluded.lease',(gid,fresh))
                    lease=fresh
                r=conn.execute('SELECT * FROM arena_shared_review WHERE game_id=?',(gid,)).fetchone()
        if not r:return {'ok':True,'exists':False,'can_start':reviewer}
        if action in ('publish','pause'):
            if not claim or r['owner']!=token or not reviewer or r['progress']==100 or r['updated']<now-120 or not secrets.compare_digest(claim['lease'],str(data.get('lease') or '')):
                return {'ok':False,'message':'Review lease expired or read only'}
            if action=='pause':
                cur=conn.execute('UPDATE arena_shared_review SET updated=?,revision=revision+1 WHERE game_id=? AND revision=? AND progress<100',(now-121,gid,r['revision']))
                return {'ok':cur.rowcount==1}
            try:
                batch=json.loads(data.get('batch','[]')); offset=data.get('offset'); progress=data.get('progress')
                if type(offset)!=int or type(progress)!=int or not 0<=progress<=100 or not isinstance(batch,list) or len(batch)>12: raise ValueError()
                records=json.loads(r['records']); game=chess.pgn.read_game(StringIO(h['pgn'])); board=game.board(); moves=list(game.mainline_moves())
                if offset<0 or offset>len(records) or offset+len(batch)>r['total']: raise ValueError()
                for i,m in enumerate(moves):
                    if offset<=i<offset+len(batch):
                        v=batch[i-offset]
                        if not isinstance(v,list) or len(v)!=10 or v[0]!=m.uci() or v[1] not in ('Brilliant','Great','Best','Excellent','Good','Inaccuracy','Mistake','Missed Win','Blunder','Book'): raise ValueError()
                        if any(type(x) not in (int,float) or not math.isfinite(x) for x in v[2:5]) or abs(v[2])>20000 or not 0<=v[3]<=20000 or not 0<=v[4]<=1: raise ValueError()
                        if not isinstance(v[5],str) or type(v[6])!=int or not 0<=v[6]<=100 or type(v[7])!=bool or v[7]!=(board.legal_moves.count()==1): raise ValueError()
                        if v[5] and chess.Move.from_uci(v[5]) not in board.legal_moves: raise ValueError()
                        arena_review_score(v[8],board)
                        after=board.copy(stack=False);after.push(m);arena_review_score(v[9],after)
                    board.push(m)
                records[offset:offset+len(batch)]=batch
                if progress==100 and (len(records)!=r['total'] or any(len(v)!=10 for v in records)): raise ValueError()
                if progress<100 and progress>80*len(records)/r['total']+20: raise ValueError()
                cur=conn.execute('UPDATE arena_shared_review SET records=?,progress=?,updated=?,revision=revision+1 WHERE game_id=? AND owner=? AND revision=? AND progress<100',(json.dumps(records,separators=(',',':')),max(r['progress'],progress),now,gid,token,r['revision']))
                if cur.rowcount!=1: return {'ok':False,'message':'Review changed; retry'}
            except (ValueError,TypeError,KeyError,IndexError,AttributeError): return {'ok':False,'message':'Invalid review data'}
            return {'ok':True}
        paused=r['progress']<100 and (r['updated']<now-120 or not claim and not lease)
        response={'ok':True,'exists':True,'can_start':reviewer,'lease':lease,'name':r['name'],'total':r['total'],'progress':r['progress'],'paused':paused,'revision':r['revision']}
        if action=='status':
            if r['progress']==100:
                records=json.loads(r['records'])
                response['counts']={label:[sum(v[1]==label for v in records[c::2]) for c in (0,1)] for label in ('Brilliant','Great','Best','Excellent','Good','Inaccuracy','Mistake','Missed Win','Blunder')}
        elif action=='read' and data.get('revision')==r['revision']:
            response['unchanged']=True
        else:response['records']=json.loads(r['records'])
        return response


# All snapshot, clock and rating helpers must exist before cold-start replay.

initialize_storage()
# Drop stale journal entries only when cancellation or completion is confirmed.
for _gid, _snapshot in list(OUTBOX.pending.items()):
    if _gid not in GAMES:
        with db_connect() as _conn:
            if not _conn.execute('SELECT 1 FROM active_games WHERE game_id=?', (_gid,)).fetchone():
                OUTBOX.acknowledge(_gid, _snapshot)

socketio.start_background_task(timer_worker)
socketio.start_background_task(persistence_worker)
socketio.start_background_task(vT_worker)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', '5000'))
    socketio.run(app, host='0.0.0.0', port=port, allow_unsafe_werkzeug=True)


