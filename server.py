import os
import secrets
import sqlite3
import threading
import time
from io import StringIO

import chess
import chess.pgn
from flask import Flask, jsonify, request
from flask_socketio import SocketIO, emit, join_room

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', secrets.token_hex(32))
socketio = SocketIO(app, cors_allowed_origins='*', manage_session=False,
                    ping_interval=25, ping_timeout=60, async_mode='threading')

STATE_LOCK = threading.RLock()
WAITING = {}       # token -> {control, side}
GAMES = {}         # game_id -> in-memory active/finished game
SESSIONS = {}      # token -> current Socket.IO SID
SID_TOKENS = {}    # SID -> token
TIME_CONTROLS = {
    '2+0': (120, 0), '3+0': (180, 0), '3+2': (180, 2),
    '5+0': (300, 0), '5+3': (300, 3), '10+0': (600, 0),
    '10+5': (600, 5), '15+10': (900, 10), '30+0': (1800, 0),
}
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
            if not active_only or not game.get('result'):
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


def game_payload(game_id, game, token=None):
    board = game['board']
    white_time, black_time = clock_values(game)
    data = {
        'game_id': game_id,
        'fen': board.fen(),
        'turn': 'white' if board.turn == chess.WHITE else 'black',
        'game_over': bool(game.get('result')) or board.is_game_over(),
        'result': game.get('result') or (board.result() if board.is_game_over() else None),
        'white_time': white_time,
        'black_time': black_time,
        'increment': game['increment'],
        'clock_running': not bool(game.get('result')) and not board.is_game_over(),
        'moves': game_moves(game),
        'last_move': board.peek().uci() if board.move_stack else None,
        'white_name': get_player(game['white_token'])['username'],
        'black_name': get_player(game['black_token'])['username'],
    }
    if token:
        data['color'] = player_color(game, token)
    return data


def make_pgn(game):
    pgn_game = chess.pgn.Game()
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
    delta = round(24 * (score - expected_white))
    with db_connect() as conn:
        conn.execute('''UPDATE players SET games=games+1, wins=wins+?, losses=losses+?,
                        draws=draws+?, rating=rating+? WHERE token=?''',
                     (int(score == 1), int(score == 0), int(score == 0.5), delta, white_token))
        conn.execute('''UPDATE players SET games=games+1, wins=wins+?, losses=losses+?,
                        draws=draws+?, rating=rating+? WHERE token=?''',
                     (int(score == 0), int(score == 1), int(score == 0.5), -delta, black_token))
        conn.execute('''INSERT INTO history(game_id,white_token,black_token,white_name,black_name,
                        result,pgn,control,created) VALUES(?,?,?,?,?,?,?,?,?)''',
                     (game_id, white_token, black_token, white_player['username'],
                      black_player['username'], result, make_pgn(game), game.get('control', ''), time.time()))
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
    return a['control'] == b['control'] and not (a['side'] == b['side'] and a['side'] in ('white', 'black'))


def assigned_colors(a, b):
    if a['side'] == 'white': return 'white', 'black'
    if a['side'] == 'black': return 'black', 'white'
    if b['side'] == 'white': return 'black', 'white'
    if b['side'] == 'black': return 'white', 'black'
    return ('white', 'black') if secrets.randbelow(2) == 0 else ('black', 'white')


def start_game(token_a, token_b, prefs_a, prefs_b, sid_a, sid_b):
    game_id = secrets.token_urlsafe(8)
    white_token, black_token = (token_a, token_b) if assigned_colors(prefs_a, prefs_b) == ('white', 'black') else (token_b, token_a)
    initial, increment = TIME_CONTROLS[prefs_a['control']]
    game = {
        'board': chess.Board(), 'white_token': white_token, 'black_token': black_token,
        'white_time': float(initial), 'black_time': float(initial), 'increment': increment,
        'started': time.monotonic(), 'control': prefs_a['control'], 'chat': [],
        'draw_offer': None, 'saved': False,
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
            'control': game['control'], 'turn': 'White' if game['board'].turn else 'Black',
            'moves': len(game['board'].move_stack),
        })
    return items


@socketio.on('register_player')
def register_player(data):
    token = (data or {}).get('player_token', '')
    if not isinstance(token, str) or not token or len(token) > 200:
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
        game_id, game = game_for_player(token)
        if game_id:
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
        if game_id:
            emit('resume_game', game_payload(game_id, game, token))
            return
        control, side = data.get('control', '5+0'), data.get('side', 'random')
        if control not in TIME_CONTROLS or side not in ('white', 'black', 'random'):
            emit('error_message', {'message': 'Invalid time control or side.'})
            return
        WAITING[token] = {'control': control, 'side': side}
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
    message = str((data or {}).get('message', '')).strip()[:300]
    if not message:
        return
    with STATE_LOCK:
        token = SID_TOKENS.get(sid)
        game_id, game = game_for_player(token) if token else (None, None)
        if not game:
            emit('action_error', {'action': 'game_chat', 'message': 'No active game chat.'})
            return
        entry = {'username': get_player(token)['username'], 'message': message,
                 'color': player_color(game, token), 'time': time.time()}
        game['chat'].append(entry)
        socketio.emit('chat_message', entry, to=game_id)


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
        rows = conn.execute('''SELECT id,game_id,white_name,black_name,result,pgn,control,created
                               FROM history WHERE white_token=? OR black_token=?
                               ORDER BY id DESC LIMIT 50''', (token, token)).fetchall()
    emit('history_data', [dict(row) for row in rows])


@socketio.on('get_public_games')
def get_public_games():
    with STATE_LOCK:
        emit('public_games_data', public_games_list())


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
