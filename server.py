import os
import secrets
import threading
import time

import chess
from flask import Flask, jsonify, request
from flask_socketio import SocketIO, emit, join_room

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", secrets.token_hex(32))

socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    manage_session=False,
    ping_interval=25,
    ping_timeout=60,
    async_mode="threading",
)

state_lock = threading.RLock()
waiting_players = {}  # token -> {"minutes": int, "increment": int, "side": "white"/"black"/"random"}
games = {}
player_sessions = {}
sid_to_player = {}

TIME_CONTROLS = {
    "2+0": (120, 0), "3+0": (180, 0), "3+2": (180, 2),
    "5+0": (300, 0), "5+3": (300, 3), "10+0": (600, 0),
    "10+5": (600, 5), "15+10": (900, 10), "30+0": (1800, 0),
}


def game_for_player(token):
    for game_id, game in games.items():
        if token in (game["white_token"], game["black_token"]):
            return game_id, game
    return None, None


def player_color(game, token):
    if token == game["white_token"]:
        return "white"
    if token == game["black_token"]:
        return "black"
    return None


def clock_values(game, now=None):
    now = time.monotonic() if now is None else now
    white = game["white_time"]
    black = game["black_time"]
    if not game["board"].is_game_over() and not game.get("terminal_result") and game.get("active_started") is not None:
        elapsed = max(0.0, now - game["active_started"])
        if game["board"].turn == chess.WHITE:
            white = max(0.0, white - elapsed)
        else:
            black = max(0.0, black - elapsed)
    return white, black


def clock_payload(game, now=None):
    white, black = clock_values(game, now)
    return {
        "white_time": white,
        "black_time": black,
        "increment": game["increment"],
        "clock_running": not game["board"].is_game_over() and not game.get("terminal_result"),
    }


def game_payload(game_id, game, token=None):
    board = game["board"]
    payload = {
        "game_id": game_id,
        "fen": board.fen(),
        "turn": "white" if board.turn else "black",
        "game_over": board.is_game_over() or bool(game.get("terminal_result")),
        "result": board.result() if board.is_game_over() else game.get("terminal_result"),
        **clock_payload(game),
    }
    if token:
        payload["color"] = player_color(game, token)
    return payload


def send_game_state(game_id, game):
    socketio.emit("game_state", game_payload(game_id, game), to=game_id)


def finish_timeout(game_id, game, losing_color):
    if game["board"].is_game_over() or game.get("terminal_result"):
        return
    losing_side = chess.WHITE if losing_color == "white" else chess.BLACK
    winning_side = not losing_side
    # FIDE timeout rule: if the opponent cannot possibly checkmate, the result is draw.
    if game["board"].has_insufficient_material(winning_side):
        game["terminal_result"] = "1/2-1/2"
    else:
        game["terminal_result"] = "1-0" if winning_side else "0-1"
    game["active_started"] = None
    game["white_time"] = max(0.0, game.get("white_time", 0)) if losing_color == "white" else game["white_time"]
    game["black_time"] = max(0.0, game.get("black_time", 0)) if losing_color == "black" else game["black_time"]
    send_game_state(game_id, game)


def timer_worker():
    while True:
        time.sleep(0.2)
        with state_lock:
            now = time.monotonic()
            for game_id, game in list(games.items()):
                if game["board"].is_game_over() or game.get("terminal_result") or game.get("active_started") is None:
                    continue
                white, black = clock_values(game, now)
                if white <= 0:
                    game["white_time"] = 0
                    finish_timeout(game_id, game, "white")
                elif black <= 0:
                    game["black_time"] = 0
                    finish_timeout(game_id, game, "black")


def compatible(a, b):
    if a["control"] != b["control"]:
        return False
    # Two players insisting on the same color cannot be paired.
    return not (a["side"] == b["side"] and a["side"] in ("white", "black"))


def assign_colors(a, b):
    sa, sb = a["side"], b["side"]
    if sa == "white":
        return "white", "black"
    if sa == "black":
        return "black", "white"
    if sb == "white":
        return "black", "white"
    if sb == "black":
        return "white", "black"
    return ("white", "black") if secrets.randbelow(2) == 0 else ("black", "white")


def start_game(token_a, token_b, prefs_a, prefs_b, sid_a, sid_b):
    game_id = secrets.token_urlsafe(8)
    board = chess.Board()
    white_token, black_token = (token_a, token_b) if assign_colors(prefs_a, prefs_b) == ("white", "black") else (token_b, token_a)
    initial_seconds, increment = TIME_CONTROLS[prefs_a["control"]]
    game = {
        "board": board,
        "white_token": white_token,
        "black_token": black_token,
        "white_time": float(initial_seconds),
        "black_time": float(initial_seconds),
        "increment": increment,
        "active_started": time.monotonic(),
    }
    games[game_id] = game
    join_room(game_id, sid=sid_a)
    join_room(game_id, sid=sid_b)
    socketio.emit("match_found", game_payload(game_id, game, token_a), to=sid_a)
    socketio.emit("match_found", game_payload(game_id, game, token_b), to=sid_b)


def try_match(token):
    prefs = waiting_players.get(token)
    sid = player_sessions.get(token)
    if not prefs or not sid:
        return False
    for opponent_token, opponent_prefs in list(waiting_players.items()):
        if opponent_token == token:
            continue
        opponent_sid = player_sessions.get(opponent_token)
        if not opponent_sid or not compatible(prefs, opponent_prefs):
            continue
        waiting_players.pop(token, None)
        waiting_players.pop(opponent_token, None)
        start_game(token, opponent_token, prefs, opponent_prefs, sid, opponent_sid)
        return True
    return False


@app.get("/")
def home():
    return jsonify({"name": "Chess Arena", "status": "online", "message": "Multiplayer chess server is running"})


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


@socketio.on("register_player")
def register_player(data):
    token = (data or {}).get("player_token", "")
    if not isinstance(token, str) or not token or len(token) > 200:
        emit("error_message", {"message": "Player session is invalid. Refresh the page."})
        return
    sid = request.sid
    with state_lock:
        old_sid = player_sessions.get(token)
        if old_sid and old_sid != sid:
            sid_to_player.pop(old_sid, None)
        player_sessions[token] = sid
        sid_to_player[sid] = token
        game_id, game = game_for_player(token)
        emit("session_ready", {"player_token": token})
        if game_id and game:
            join_room(game_id, sid=sid)
            emit("resume_game", game_payload(game_id, game, token))
        elif token in waiting_players:
            emit("waiting", {"message": "Waiting for an opponent"})
            try_match(token)


@socketio.on("find_match")
def find_match(data=None):
    data = data or {}
    sid = request.sid
    with state_lock:
        token = sid_to_player.get(sid)
        if not token:
            emit("error_message", {"message": "Session is still initializing. Please tap Find Opponent again."})
            return
        existing_id, existing_game = game_for_player(token)
        if existing_id:
            emit("resume_game", game_payload(existing_id, existing_game, token))
            return
        control = data.get("control", "5+0")
        side = data.get("side", "random")
        if control not in TIME_CONTROLS or side not in ("white", "black", "random"):
            emit("error_message", {"message": "Invalid time control or color selection."})
            return
        waiting_players[token] = {"control": control, "side": side}
        if not try_match(token):
            emit("waiting", {"message": "Waiting for an opponent", "control": control, "side": side})


@socketio.on("join_game")
def join_game(data):
    sid = request.sid
    game_id = (data or {}).get("game_id", "")
    with state_lock:
        token = sid_to_player.get(sid)
        game = games.get(game_id)
        if not token or not game or token not in (game["white_token"], game["black_token"]):
            emit("error_message", {"message": "Game not found for this session. Try Reconnect."})
            return
        join_room(game_id)
        emit("game_state", game_payload(game_id, game, token))


@socketio.on("make_move")
def make_move(data):
    sid = request.sid
    data = data or {}
    game_id = data.get("game_id", "")
    move_text = data.get("move", "")
    with state_lock:
        token = sid_to_player.get(sid)
        game = games.get(game_id)
        if not game:
            emit("error_message", {"message": "Game not found. Reconnect to restore your game."})
            return
        if not token or token not in (game["white_token"], game["black_token"]):
            emit("error_message", {"message": "You are not in this game. Reconnect to restore your session."})
            return
        board = game["board"]
        color_name = player_color(game, token)
        color = chess.WHITE if color_name == "white" else chess.BLACK
        if board.is_game_over() or game.get("terminal_result"):
            emit("error_message", {"message": "This game is already over."})
            return
        now = time.monotonic()
        white, black = clock_values(game, now)
        if (color_name == "white" and white <= 0) or (color_name == "black" and black <= 0):
            finish_timeout(game_id, game, color_name)
            return
        if board.turn != color:
            emit("error_message", {"message": "Not your turn"})
            return
        try:
            move = chess.Move.from_uci(move_text)
        except (ValueError, TypeError):
            emit("error_message", {"message": "Invalid move format"})
            return
        if move not in board.legal_moves:
            emit("error_message", {"message": "Illegal chess move"})
            return

        # Save current clock values before applying the move.
        game["white_time"], game["black_time"] = white, black
        game["white_time"] = max(0.0, game["white_time"])
        game["black_time"] = max(0.0, game["black_time"])
        game["white_time" if color_name == "white" else "black_time"] += game["increment"]
        board.push(move)
        game["active_started"] = None if board.is_game_over() else time.monotonic()
        send_game_state(game_id, game)


@socketio.on("disconnect")
def handle_disconnect():
    sid = request.sid
    with state_lock:
        token = sid_to_player.pop(sid, None)
        if token and player_sessions.get(token) == sid:
            player_sessions.pop(token, None)
            waiting_players.pop(token, None)
        # Deliberately retain active games for reconnection.


threading.Thread(target=timer_worker, daemon=True).start()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    socketio.run(app, host="0.0.0.0", port=port, allow_unsafe_werkzeug=True)
            
