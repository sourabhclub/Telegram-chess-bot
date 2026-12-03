import os
import secrets
import sqlite3
import threading
import time
import json
import hashlib
import hmac
from urllib.parse import parse_qsl
from io import StringIO

import chess
import chess.pgn
from flask import Flask, jsonify, request
from flask_socketio import SocketIO, emit, join_room

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', secrets.token_hex(32))
@app.after_request
def add_api_cors_headers(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response.headers['Access-Control-Max-Age'] = '86400'
    return response

socketio = SocketIO(app, cors_allowed_origins='*', manage_session=False,
                    ping_interval=25, ping_timeout=60, async_mode='threading')

STATE_LOCK = threading.RLock()
WAITING = {}       # token -> {control, side, rated}
LOBBY = {}         # request_id -> {owner, control, side, rated, created}
GAMES = {}         # game_id -> in-memory active/finished game
SESSIONS = {}      # token -> current Socket.IO SID
SID_TOKENS = {}    # SID -> token
def parse_control(control):
    try:
        minutes, increment = str(control).split('+', 1)
        minutes, increment = int(minutes), int(increment)
        if not 1 <= minutes <= 90 or not 0 <= increment <= 60:
            return None
        return minutes * 60, increment
    except (TypeError, ValueError):
        return None

DB_PATH = os.environ.get('CHESS_DB', 'chess_data.sqlite3')


def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db_connect() as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS players (
            token TEXT PRIMARY KEY, username TEXT NOT NULL, rating INTEGER NOT NULL DEFAULT 1200,
            avatar TEXT DEFAULT '', games INTEGER NOT NULL DEFAULT 0,
            wins INTEGER NOT NULL DEFAULT 0, losses INTEGER NOT NULL DEFAULT 0,
            draws INTEGER NOT NULL DEFAULT 0)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, game_id TEXT, white_token TEXT,
            black_token TEXT, white_name TEXT, black_name TEXT, result TEXT,
            pgn TEXT, control TEXT, created REAL)''')
        conn.execute("CREATE TABLE IF NOT EXISTS telegram_private_invites (invite_id TEXT PRIMARY KEY, owner_tg_id TEXT NOT NULL, opponent_tg_id TEXT, settings_json TEXT, settings_locked INTEGER NOT NULL DEFAULT 0, owner_ready INTEGER NOT NULL DEFAULT 0, opponent_ready INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'open', game_id TEXT, created REAL NOT NULL, updated REAL NOT NULL)")
        # Backward-compatible additions for databases created by earlier versions.
        columns = {row['name'] for row in conn.execute('PRAGMA table_info(history)').fetchall()}
        for name, definition in (('final_fen', "TEXT DEFAULT ''"), ('white_rating', 'INTEGER DEFAULT 1200'),
                                 ('black_rating', 'INTEGER DEFAULT 1200'), ('rated', 'INTEGER DEFAULT 1')):
            if name not in columns:
                conn.execute(f'ALTER TABLE history ADD COLUMN {name} {definition}')


init_db()


def get_player(token):
    with db_connect() as conn:
        row = conn.execute('SELECT * FROM players WHERE token=?', (token,)).fetchone()
        if row is None:
            conn.execute('INSERT INTO players(token,username,rating) VALUES(?,?,1200)',
                         (token, 'Player-' + token[-5:].upper()))
            row = conn.execute('SELECT * FROM players WHERE token=?', (token,)).fetchone()
        return dict(row)


def profile_data(token):
    p = get_player(token)
    return {key: p[key] for key in ('username', 'rating', 'avatar', 'games', 'wins', 'losses', 'draws')}


def game_for_player(token, active_only=True):
    for game_id, game in GAMES.items():
        if token in (game['white_token'], game['black_token']):
            if not active_only or (not game.get('result') and not game['board'].is_game_over()):
                return game_id, game
    return None, None


def player_color(game, token):
    if token == game['white_token']:
        return 'white'
    if token == game['black_token']:
        return 'black'
    return None


def clock_values(game, now=None):
    now = time.monotonic() if now is None else now
    white, black = game['white_time'], game['black_time']
    if not game.get('result') and not game['board'].is_game_over() and game.get('started') is not None:
        elapsed = max(0.0, now - game['started'])
        if game['board'].turn == chess.WHITE:
            white = max(0.0, white - elapsed)
        else:
            black = max(0.0, black - elapsed)
    return white, black


def game_moves(game):
    board = game['board']
    replay = chess.Board()
    result = []
    for move in board.move_stack:
        result.append(replay.san(move))
        replay.push(move)
    return result



def move_counts(game):
    replay = chess.Board()
    white = black = 0
    for move in game['board'].move_stack:
        if replay.turn == chess.WHITE: white += 1
        else: black += 1
        replay.push(move)
    return white, black

def game_payload(game_id, game, token=None):
    board = game['board']
    white_time, black_time = clock_values(game)
    white_player = get_player(game['white_token'])
    black_player = get_player(game['black_token'])
    white_moves, black_moves = move_counts(game)
    data = {
        'game_id': game_id,
        'fen': board.fen(),
        'turn': 'white' if board.turn == chess.WHITE else 'black',
        'game_over': bool(game.get('result')) or board.is_game_over(),
        'result': game.get('result') or (board.result() if board.is_game_over() else None),
        'white_time': white_time,
        'black_time': black_time,
        'increment': game['increment'],
        'control': game.get('control', '5+0'), 'rated': bool(game.get('rated', True)),
        'white_rating': white_player['rating'],
        'black_rating': black_player['rating'],
        'clock_running': not bool(game.get('result')) and not board.is_game_over(),
        'moves': game_moves(game), 'white_moves': white_moves, 'black_moves': black_moves,
        'cancel_allowed': white_moves <= 4 and black_moves <= 4,
        'last_move': board.peek().uci() if board.move_stack else None,
        'white_name': white_player['username'],
        'black_name': black_player['username'],
        'white_avatar': white_player.get('avatar', ''),
        'black_avatar': black_player.get('avatar', ''),
    }
    if token:
        data['color'] = player_color(game, token)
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


def broadcast_state(game_id, game):
    socketio.emit('game_state', game_payload(game_id, game), to=game_id)


def finish_game(game_id, game, result):
    if game.get('result') or game.get('saved'):
        return
    game['result'] = result
    game['started'] = None
    game['draw_offer'] = None
    white_token, black_token = game['white_token'], game['black_token']
    white_player, black_player = get_player(white_token), get_player(black_token)
    score = 1.0 if result == '1-0' else 0.0 if result == '0-1' else 0.5
    expected_white = 1 / (1 + 10 ** ((black_player['rating'] - white_player['rating']) / 400))
    delta = round(24 * (score - expected_white)) if game.get('rated', True) else 0
    with db_connect() as conn:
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
                      int(bool(game.get('rated', True)))))
    game['saved'] = True
    broadcast_state(game_id, game)
    socketio.emit('game_finished', {'result': result}, to=game_id)


def timer_worker():
    while True:
        socketio.sleep(0.2)
        with STATE_LOCK:
            now = time.monotonic()
            for game_id, game in list(GAMES.items()):
                if game.get('result') or game['board'].is_game_over() or game.get('started') is None:
                    continue
                white_time, black_time = clock_values(game, now)
                if white_time <= 0:
                    finish_game(game_id, game, '1/2-1/2' if game['board'].has_insufficient_material(chess.BLACK) else '0-1')
                elif black_time <= 0:
                    finish_game(game_id, game, '1/2-1/2' if game['board'].has_insufficient_material(chess.WHITE) else '1-0')


def compatible(a, b):
    return a['control'] == b['control'] and a.get('rated', True) == b.get('rated', True) and not (a['side'] == b['side'] and a['side'] in ('white', 'black'))


def assigned_colors(a, b):
    if a['side'] == 'white': return 'white', 'black'
    if a['side'] == 'black': return 'black', 'white'
    if b['side'] == 'white': return 'black', 'white'
    if b['side'] == 'black': return 'white', 'black'
    return ('white', 'black') if secrets.randbelow(2) == 0 else ('black', 'white')


def start_game(token_a, token_b, prefs_a, prefs_b, sid_a, sid_b):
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
        'draw_offer': None, 'saved': False,
        'rated': bool(prefs_a.get('rated', True)),
    }
    GAMES[game_id] = game
    join_room(game_id, sid=sid_a)
    join_room(game_id, sid=sid_b)
    socketio.emit('match_found', game_payload(game_id, game, token_a), to=sid_a)
    socketio.emit('match_found', game_payload(game_id, game, token_b), to=sid_b)


def try_match(token):
    prefs = WAITING.get(token)
    sid = SESSIONS.get(token)
    if not prefs or not sid:
        return False
    for opponent_token, opponent_prefs in list(WAITING.items()):
        opponent_sid = SESSIONS.get(opponent_token)
        if opponent_token != token and opponent_sid and compatible(prefs, opponent_prefs):
            WAITING.pop(token, None)
            WAITING.pop(opponent_token, None)
            start_game(token, opponent_token, prefs, opponent_prefs, sid, opponent_sid)
            return True
    return False



def telegram_identity_token(user_id):
    secret = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    if not secret:
        raise ValueError('Telegram authentication is not configured')
    digest = hmac.new(secret.encode(), ('chess-arena-telegram:' + str(user_id)).encode(), hashlib.sha256).hexdigest()
    return 'tg_' + str(user_id) + '_' + digest


def validate_telegram_init_data(init_data):
    bot_token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    if not bot_token or not init_data or len(init_data) > 8192:
        return None
    try:
        values = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received = values.pop('hash', '')
        auth_date = int(values.get('auth_date', '0'))
        if not received or abs(time.time() - auth_date) > 86400:
            return None
        check = '\n'.join(f'{k}={v}' for k, v in sorted(values.items()))
        key = hmac.new(b'WebAppData', bot_token.encode(), hashlib.sha256).digest()
        expected = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, received):
            return None
        user = json.loads(values.get('user', '{}'))
        return user if isinstance(user, dict) and user.get('id') else None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def telegram_user_from_request():
    auth = request.headers.get('Authorization', '')
    if not auth.startswith('Bearer '):
        return None
    token = auth[7:].strip()
    parts = token.split('_', 2)
    if len(parts) != 3 or parts[0] != 'tg':
        return None
    try:
        valid = telegram_identity_token(parts[1])
    except ValueError:
        return None
    return parts[1] if hmac.compare_digest(valid, token) else None


def ensure_telegram_player(user):
    user_id = str(user['id'])
    token = telegram_identity_token(user_id)
    username = str(user.get('username') or '').strip()
    display = ('@' + username) if username else ' '.join(str(user.get('first_name') or 'Player').split())[:24]
    with db_connect() as conn:
        conn.execute("INSERT INTO players(token,username,rating,avatar) VALUES(?,?,1200,?) ON CONFLICT(token) DO UPDATE SET username=excluded.username, avatar=CASE WHEN excluded.avatar!='' THEN excluded.avatar ELSE players.avatar END", (token, display, str(user.get('photo_url') or '')[:500]))
    return token


@app.post('/telegram/auth')
def telegram_auth():
    user = validate_telegram_init_data((request.get_json(silent=True) or {}).get('initData', ''))
    if not user:
        return jsonify({'ok': False, 'error': 'invalid_telegram_auth'}), 401
    token = ensure_telegram_player(user)
    return jsonify({'ok': True, 'player_token': token, 'profile': profile_data(token)})


def create_private_invite(owner_tg_id):
    invite_id, now = secrets.token_urlsafe(12), time.time()
    with db_connect() as conn:
        conn.execute("INSERT INTO telegram_private_invites(invite_id,owner_tg_id,created,updated) VALUES(?,?,?,?)", (invite_id, str(owner_tg_id), now, now))
    return invite_id


@app.post('/telegram/invites')
def telegram_create_invite():
    tg_id = telegram_user_from_request()
    if not tg_id:
        return jsonify({'ok': False, 'error': 'unauthorized'}), 401
    return jsonify({'ok': True, 'invite_id': create_private_invite(tg_id)})


@app.get('/telegram/invites/<invite_id>')
def telegram_get_invite(invite_id):
    tg_id = telegram_user_from_request()
    if not tg_id:
        return jsonify({'ok': False, 'error': 'unauthorized'}), 401
    with db_connect() as conn:
        row = conn.execute('SELECT * FROM telegram_private_invites WHERE invite_id=?', (invite_id,)).fetchone()
        if not row:
            return jsonify({'ok': False, 'error': 'invite_not_found'}), 404
        item = dict(row)
        if item['status'] == 'started':
            return jsonify({'ok': True, 'invite_id': invite_id, 'status': 'started', 'game_id': item['game_id'], 'is_owner': tg_id == item['owner_tg_id']})
        if item['status'] != 'open':
            return jsonify({'ok': False, 'error': 'invite_unavailable'}), 410
        if tg_id != item['owner_tg_id']:
            if item['opponent_tg_id'] and item['opponent_tg_id'] != tg_id:
                return jsonify({'ok': False, 'error': 'invite_taken'}), 403
            if not item['opponent_tg_id']:
                conn.execute("UPDATE telegram_private_invites SET opponent_tg_id=?,updated=? WHERE invite_id=? AND opponent_tg_id IS NULL", (tg_id, time.time(), invite_id))
                item = dict(conn.execute('SELECT * FROM telegram_private_invites WHERE invite_id=?', (invite_id,)).fetchone())
                if item['opponent_tg_id'] != tg_id:
                    return jsonify({'ok': False, 'error': 'invite_taken'}), 403
    return jsonify({'ok': True, 'invite_id': invite_id, 'is_owner': tg_id == item['owner_tg_id'], 'settings': json.loads(item['settings_json']) if item['settings_json'] else None, 'settings_locked': bool(item['settings_locked']), 'owner_ready': bool(item['owner_ready']), 'opponent_ready': bool(item['opponent_ready'])})


@app.post('/telegram/invites/<invite_id>/settings')
def telegram_invite_settings(invite_id):
    tg_id = telegram_user_from_request()
    if not tg_id:
        return jsonify({'ok': False, 'error': 'unauthorized'}), 401
    data = request.get_json(silent=True) or {}
    control, side = str(data.get('control', '')), str(data.get('side', 'random'))
    if not parse_control(control) or side not in ('white', 'black', 'random'):
        return jsonify({'ok': False, 'error': 'invalid_settings'}), 400
    settings = json.dumps({'control': control, 'side': side, 'rated': bool(data.get('rated', True))})
    with db_connect() as conn:
        row = conn.execute('SELECT * FROM telegram_private_invites WHERE invite_id=?', (invite_id,)).fetchone()
        if not row:
            return jsonify({'ok': False, 'error': 'invite_not_found'}), 404
        if tg_id not in (row['owner_tg_id'], row['opponent_tg_id']):
            return jsonify({'ok': False, 'error': 'not_a_participant'}), 403
        cur = conn.execute("UPDATE telegram_private_invites SET settings_json=?,settings_locked=1,updated=? WHERE invite_id=? AND status='open' AND settings_locked=0", (settings, time.time(), invite_id))
        if cur.rowcount != 1:
            latest = conn.execute('SELECT settings_json FROM telegram_private_invites WHERE invite_id=?', (invite_id,)).fetchone()
            return jsonify({'ok': False, 'error': 'settings_already_locked', 'settings': json.loads(latest['settings_json']) if latest and latest['settings_json'] else None}), 409
    return jsonify({'ok': True, 'settings_locked': True, 'settings': json.loads(settings)})


@app.post('/telegram/invites/<invite_id>/ready')
def telegram_invite_ready(invite_id):
    tg_id = telegram_user_from_request()
    if not tg_id:
        return jsonify({'ok': False, 'error': 'unauthorized'}), 401
    with db_connect() as conn:
        row = conn.execute('SELECT * FROM telegram_private_invites WHERE invite_id=?', (invite_id,)).fetchone()
        if not row:
            return jsonify({'ok': False, 'error': 'invite_not_found'}), 404
        if tg_id not in (row['owner_tg_id'], row['opponent_tg_id']):
            return jsonify({'ok': False, 'error': 'not_a_participant'}), 403
        if not row['settings_locked'] or not row['opponent_tg_id']:
            return jsonify({'ok': False, 'error': 'waiting_for_settings_or_opponent'}), 409
        column = 'owner_ready' if tg_id == row['owner_tg_id'] else 'opponent_ready'
        conn.execute(f"UPDATE telegram_private_invites SET {column}=1,updated=? WHERE invite_id=? AND status='open'", (time.time(), invite_id))
        latest = conn.execute('SELECT owner_ready,opponent_ready FROM telegram_private_invites WHERE invite_id=?', (invite_id,)).fetchone()
    return jsonify({'ok': True, 'owner_ready': bool(latest['owner_ready']), 'opponent_ready': bool(latest['opponent_ready']), 'both_ready': bool(latest['owner_ready'] and latest['opponent_ready'])})


@socketio.on('start_private_invite')
def start_private_invite(data):
    token = SID_TOKENS.get(request.sid)
    invite_id = (data or {}).get('invite_id')
    if not token or not token.startswith('tg_'):
        emit('action_error', {'action': 'start_private_invite', 'message': 'Telegram authentication required.'})
        return
    with db_connect() as conn:
        row = conn.execute('SELECT * FROM telegram_private_invites WHERE invite_id=?', (invite_id,)).fetchone()
    if not row:
        emit('action_error', {'action': 'start_private_invite', 'message': 'Invite not found.'})
        return
    item = dict(row)
    tg_id = token.split('_', 2)[1]
    if tg_id not in (item['owner_tg_id'], item['opponent_tg_id']) or not item['settings_locked'] or not item['owner_ready'] or not item['opponent_ready']:
        emit('action_error', {'action': 'start_private_invite', 'message': 'Both players must be ready.'})
        return
    with STATE_LOCK:
        if item['status'] != 'open':
            emit('action_error', {'action': 'start_private_invite', 'message': 'This invitation has already been used.'})
            return
        owner_token = telegram_identity_token(item['owner_tg_id'])
        opponent_token = telegram_identity_token(item['opponent_tg_id'])
        sid_owner, sid_opponent = SESSIONS.get(owner_token), SESSIONS.get(opponent_token)
        if not sid_owner or not sid_opponent:
            emit('action_error', {'action': 'start_private_invite', 'message': 'Both players must be connected.'})
            return
        with db_connect() as conn:
            cur = conn.execute("UPDATE telegram_private_invites SET status='starting',updated=? WHERE invite_id=? AND status='open'", (time.time(), invite_id))
            if cur.rowcount != 1:
                emit('action_error', {'action': 'start_private_invite', 'message': 'Invitation already used.'})
                return
        if game_for_player(owner_token)[0] or game_for_player(opponent_token)[0]:
            with db_connect() as conn:
                conn.execute("UPDATE telegram_private_invites SET status='open' WHERE invite_id=? AND status='starting'", (invite_id,))
            emit('action_error', {'action': 'start_private_invite', 'message': 'One player is already in another game.'})
            return
        prefs = json.loads(item['settings_json'])
        other = dict(prefs); other['side'] = 'random'
        game_id = start_game(owner_token, opponent_token, prefs, other, sid_owner, sid_opponent)
        with db_connect() as conn:
            conn.execute("UPDATE telegram_private_invites SET status='started',game_id=?,updated=? WHERE invite_id=?", (game_id, time.time(), invite_id))


@app.get('/')
def home():
    return jsonify({'name': 'Chess Arena', 'status': 'online'})


@app.get('/health')
def health():
    return jsonify({'status': 'ok'})


def public_games_list():
    items = []
    for game_id, game in GAMES.items():
        if game.get('result') or game['board'].is_game_over():
            continue
        white = get_player(game['white_token'])
        black = get_player(game['black_token'])
        items.append({
            'game_id': game_id, 'white': white['username'], 'black': black['username'],
            'white_rating': white['rating'], 'black_rating': black['rating'],
            'control': game['control'], 'rated': bool(game.get('rated', True)),
            'turn': 'White' if game['board'].turn else 'Black',
            'moves': len(game['board'].move_stack),
        })
    return items


@socketio.on('register_player')
def register_player(data):
    token = (data or {}).get('player_token', '')
    if not isinstance(token, str) or not token or len(token) > 200 or (token.startswith('tg_') and (len(token.split('_', 2)) != 3 or not hmac.compare_digest(token, telegram_identity_token(token.split('_', 2)[1])))):
        emit('error_message', {'message': 'Invalid player session. Refresh the page.'})
        return
    sid = request.sid
    with STATE_LOCK:
        old_sid = SESSIONS.get(token)
        if old_sid and old_sid != sid:
            SID_TOKENS.pop(old_sid, None)
        SESSIONS[token] = sid
        SID_TOKENS[sid] = token
        emit('session_ready', {'player_token': token, 'profile': profile_data(token)})
        requested_game_id = (data or {}).get('resume_game_id', '')
        game_id, game = game_for_player(token)
        if game_id and requested_game_id == game_id:
            join_room(game_id, sid=sid)
            emit('resume_game', game_payload(game_id, game, token))
            emit('chat_history', list(game['chat']))
        elif token in WAITING:
            emit('waiting', {'message': 'Waiting for an opponent'})
            try_match(token)


@socketio.on('find_match')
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
        if game_id:
            if requested_game_id == game_id:
                join_room(game_id, sid=sid)
                emit('resume_game', game_payload(game_id, game, token))
            else:
                emit('error_message', {'message': 'You have an active game in another tab. Return to that tab to reconnect, or finish that game first.'})
            return
        control, side = data.get('control', '5+0'), data.get('side', 'random')
        rated = bool(data.get('rated', True))
        if not parse_control(control) or side not in ('white', 'black', 'random'):
            emit('error_message', {'message': 'Invalid time control or side.'})
            return
        WAITING[token] = {'control': control, 'side': side, 'rated': rated}
        if not try_match(token):
            emit('waiting', {'message': 'Waiting for an opponent', 'control': control, 'side': side})


@socketio.on('join_game')
def join_game(data):
    sid = request.sid
    game_id = (data or {}).get('game_id')
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game = GAMES.get(game_id)
        if not token or not game or token not in (game['white_token'], game['black_token']):
            emit('error_message', {'message': 'Game not found for this player.'})
            return
        join_room(game_id)
        emit('game_state', game_payload(game_id, game, token))
        emit('chat_history', list(game['chat']))


@socketio.on('make_move')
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
        if (side == 'white' and white_time <= 0) or (side == 'black' and black_time <= 0):
            finish_game(game_id, game, '0-1' if side == 'white' else '1-0')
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
        game['white_time'], game['black_time'] = white_time, black_time
        if side == 'white': game['white_time'] += game['increment']
        else: game['black_time'] += game['increment']
        board.push(move)
        if game.get('draw_offer'):
            game['draw_offer'] = None
            socketio.emit('draw_offer_cancelled', {'message': 'Draw offer cleared after a move.'}, to=game_id)
        game['started'] = None if board.is_game_over() else time.monotonic()
        if board.is_game_over():
            finish_game(game_id, game, board.result())
        else:
            broadcast_state(game_id, game)


@socketio.on('cancel_game')
def cancel_game():
    sid = request.sid
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game_id, game = game_for_player(token) if token else (None, None)
        if not game or game.get('result'):
            emit('action_error', {'action': 'cancel_game', 'message': 'No active game to cancel.'})
            return
        white_moves, black_moves = move_counts(game)
        if white_moves > 4 or black_moves > 4:
            emit('action_error', {'action': 'cancel_game', 'message': 'Cancellation is available only through each player’s first 4 moves.'})
            return
        GAMES.pop(game_id, None)
        for player_token in (game['white_token'], game['black_token']):
            player_sid = SESSIONS.get(player_token)
            if player_sid:
                socketio.emit('game_cancelled', {'game_id': game_id, 'message': 'Game cancelled by a player.'}, to=player_sid)
        emit('action_confirmed', {'action': 'cancel_game', 'message': 'Game cancelled.'})


@socketio.on('resign')
def resign():
    sid = request.sid
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game_id, game = game_for_player(token) if token else (None, None)
        if not game or game.get('result'):
            emit('action_error', {'action': 'resign', 'message': 'No active game to resign.'})
            return
        finish_game(game_id, game, '0-1' if player_color(game, token) == 'white' else '1-0')
        emit('action_confirmed', {'action': 'resign', 'message': 'You resigned.'})


@socketio.on('draw_offer')
def draw_offer():
    sid = request.sid
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game_id, game = game_for_player(token) if token else (None, None)
        if not game or game.get('result'):
            emit('action_error', {'action': 'draw_offer', 'message': 'No active game.'})
            return
        if game.get('draw_offer'):
            emit('action_error', {'action': 'draw_offer', 'message': 'A draw offer is already pending.'})
            return
        game['draw_offer'] = token
        opponent = game['black_token'] if token == game['white_token'] else game['white_token']
        opponent_sid = SESSIONS.get(opponent)
        emit('draw_offer_sent', {'message': 'Draw offer sent.'})
        if opponent_sid:
            socketio.emit('draw_offered', {'by': get_player(token)['username']}, to=opponent_sid)


@socketio.on('draw_response')
def draw_response(data):
    sid = request.sid
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game_id, game = game_for_player(token) if token else (None, None)
        offerer = game.get('draw_offer') if game else None
        if not game or not offerer or offerer == token:
            emit('action_error', {'action': 'draw_response', 'message': 'No opponent draw offer is pending.'})
            return
        if (data or {}).get('accept'):
            socketio.emit('draw_accepted', {'message': 'Draw accepted.'}, to=game_id)
            finish_game(game_id, game, '1/2-1/2')
        else:
            game['draw_offer'] = None
            socketio.emit('draw_declined', {'message': 'Draw offer declined.'}, to=game_id)


@socketio.on('cancel_draw_offer')
def cancel_draw_offer():
    sid = request.sid
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game_id, game = game_for_player(token) if token else (None, None)
        if not game or game.get('draw_offer') != token:
            emit('action_error', {'action': 'cancel_draw_offer', 'message': 'No outgoing draw offer to cancel.'})
            return
        game['draw_offer'] = None
        socketio.emit('draw_offer_cancelled', {'message': 'Draw offer cancelled.'}, to=game_id)


@socketio.on('cancel_search')
def cancel_search():
    sid = request.sid
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        if token and token in WAITING:
            WAITING.pop(token, None)
            emit('search_cancelled', {'message': 'Search cancelled.'})
        else:
            emit('action_error', {'action': 'cancel_search', 'message': 'You are not searching.'})


@socketio.on('game_chat')
def game_chat(data):
    sid = request.sid
    data = data or {}
    message = str(data.get('message', '')).strip()[:300]
    if not message:
        return {'ok': False, 'message': 'Type a message first.'}
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game_id, game = game_for_player(token) if token else (None, None)
        if not game or game.get('result') or game['board'].is_game_over():
            return {'ok': False, 'message': 'No active game chat is available.'}
        entry = {'username': get_player(token)['username'], 'message': message,
                 'color': player_color(game, token), 'time': time.time()}
        game['chat'].append(entry)
        # Send directly to both current sockets. This avoids silent room-membership
        # failures after reconnecting or switching browser tabs.
        for player_token in (game['white_token'], game['black_token']):
            player_sid = SESSIONS.get(player_token)
            if player_sid:
                socketio.emit('chat_message', entry, to=player_sid)
        return {'ok': True, 'message': 'Message delivered.'}


@socketio.on('get_profile')
def get_profile():
    token = SID_TOKENS.get(request.sid)
    if token:
        emit('profile_data', profile_data(token))


@socketio.on('set_profile')
def set_profile(data):
    token = SID_TOKENS.get(request.sid)
    if not token:
        return
    data = data or {}
    username = ' '.join(str(data.get('username', '')).split())[:24]
    avatar = str(data.get('avatar', '')).strip()[:500]
    if username:
        with db_connect() as conn:
            conn.execute('UPDATE players SET username=?, avatar=? WHERE token=?', (username, avatar, token))
    emit('profile_data', profile_data(token))


@socketio.on('get_history')
def get_history():
    token = SID_TOKENS.get(request.sid)
    if not token:
        return
    with db_connect() as conn:
        rows = conn.execute('''SELECT id,game_id,white_name,black_name,result,pgn,control,created,final_fen,white_rating,black_rating,rated
                               FROM history WHERE white_token=? OR black_token=?
                               ORDER BY id DESC LIMIT 50''', (token, token)).fetchall()
    emit('history_data', [dict(row) for row in rows])


@socketio.on('get_public_games')
def get_public_games():
    with STATE_LOCK:
        live = public_games_list()
    with db_connect() as conn:
        rows = conn.execute('''SELECT id, game_id, white_name, black_name, result, pgn,
                               control, created, white_rating, black_rating, rated
                               FROM history ORDER BY id DESC LIMIT 30''').fetchall()
    completed = []
    for row in rows:
        item = dict(row)
        item.update({'white': item.get('white_name'), 'black': item.get('black_name')})
        completed.append(item)
    emit('public_games_data', {'live': live, 'completed': completed})


@socketio.on('watch_game')
def watch_game(data):
    game_id = (data or {}).get('game_id')
    sid = request.sid
    with STATE_LOCK:
        game = GAMES.get(game_id)
        if not game:
            emit('action_error', {'action': 'watch_game', 'message': 'This game is no longer available.'})
            return
        join_room(game_id, sid=sid)
        payload = game_payload(game_id, game)
        payload['spectator'] = True
        emit('watch_game_data', payload)


@socketio.on('create_lobby_game')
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


@socketio.on('get_lobby_games')
def get_lobby_games():
    with STATE_LOCK:
        emit('lobby_games_data', lobby_games_list())


@socketio.on('join_lobby_game')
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


@socketio.on('get_history_game')
def get_history_game(data):
    token = SID_TOKENS.get(request.sid)
    row_id = (data or {}).get('id')
    if not token:
        return
    with db_connect() as conn:
        row = conn.execute('SELECT * FROM history WHERE id=? AND (white_token=? OR black_token=?)',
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
        emit('history_game_data', item)
    else:
        emit('action_error', {'action': 'get_history_game', 'message': 'Game record not found.'})


@socketio.on('get_pgn')
def get_pgn(data):
    token = SID_TOKENS.get(request.sid)
    game_id = (data or {}).get('game_id')
    game = GAMES.get(game_id)
    if token and game and token in (game['white_token'], game['black_token']):
        emit('pgn_data', {'game_id': game_id, 'pgn': make_pgn(game)})
        return
    emit('action_error', {'action': 'get_pgn', 'message': 'PGN unavailable for this game.'})


@socketio.on('disconnect')
def disconnect():
    sid = request.sid
    with STATE_LOCK:
        token = SID_TOKENS.pop(sid, None)
        if token and SESSIONS.get(token) == sid:
            SESSIONS.pop(token, None)
            WAITING.pop(token, None)
        # Active games are intentionally retained for same-token reconnection.


socketio.start_background_task(timer_worker)

if __name__ == '__main__':
    port = int(os.environ.get('PORT', '5000'))
    socketio.run(app, host='0.0.0.0', port=port, allow_unsafe_werkzeug=True)
