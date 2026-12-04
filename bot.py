import os
import random
import threading
import chess
import chess.engine
from flask import Flask, jsonify, render_template_string, request

app = Flask(__name__)

STOCKFISH_PATH = os.environ.get("STOCKFISH_PATH", "/usr/games/stockfish")
engine_lock = threading.Lock()

# Global bot configuration (adjustable live from /dash)
bot_config = {
    "target_elo": 1500,
    "blunder_rate": 0.10,
}

# In-memory store of active games
active_games = {
    "demo-game-1": {
        "id": "demo-game-1",
        "opponent": "You (Human)",
        "bot_color": "black",
        "fen": chess.STARTING_FEN,
        "status": "In Progress",
        "last_move": "None",
    }
}

engine = chess.engine.SimpleEngine.popen_uci(STOCKFISH_PATH)
engine.configure({
    "Hash": 32,
    "Threads": 1,
    "UCI_LimitStrength": True,
    "UCI_Elo": bot_config["target_elo"],
})


def set_engine_elo(elo: int):
    clamped = max(1320, min(3190, int(elo)))
    bot_config["target_elo"] = clamped
    with engine_lock:
        engine.configure({
            "UCI_LimitStrength": True,
            "UCI_Elo": clamped,
        })
    return clamped


def choose_move(board: chess.Board) -> tuple[chess.Move, str]:
    legal_moves = list(board.legal_moves)
    if len(legal_moves) == 1:
        return legal_moves[0], "forced"

    if random.random() < bot_config["blunder_rate"]:
        return random.choice(legal_moves), "blunder"

    with engine_lock:
        result = engine.play(board, chess.engine.Limit(time=0.1))
    return result.move, f"stockfish_{bot_config['target_elo']}"


DASHBOARD_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>ThatOneBotAccount – Dashboard</title>

  <!-- Chessboard.js CSS -->
  <link rel="stylesheet"
        href="https://unpkg.com" />

  <style>
    body { font-family: system-ui, sans-serif; background: #161512; color: #e6e6e6; margin: 0; padding: 24px; }
    .header { max-width: 960px; margin: 0 auto 16px auto; display: flex; justify-content: space-between; align-items: center; }
    .container { max-width: 960px; margin: 0 auto; display: grid; grid-template-columns: 1fr 1.35fr; gap: 20px; }
    @media (max-width: 768px) { .container { grid-template-columns: 1fr; } }
    .card { background: #262421; border-radius: 10px; padding: 20px; border: 1px solid #383531; }
    h1 { margin: 0; font-size: 1.4rem; color: #fff; }
    h2 { margin-top: 0; font-size: 1.1rem; color: #bababa; }
    .game-item { padding: 12px; border-radius: 8px; background: #302e2c; margin-bottom: 10px; cursor: pointer; border: 2px solid transparent; }
    .game-item:hover { background: #3a3734; }
    .game-item.active { border-color: #81b64c; background: #33382e; }
    .badge { display: inline-block; padding: 4px 10px; border-radius: 12px; font-size: 0.8rem; background: #81b64c; color: #111; font-weight: bold; }
    .slider-wrap { margin: 16px 0 20px 0; padding: 14px; background: #1e1c1a; border-radius: 8px; }
    input[type=range] { width: 100%; accent-color: #81b64c; cursor: pointer; }
    .elo-display { font-size: 1.8rem; font-weight: bold; color: #81b64c; }
    #board { width: 100%; max-width: 420px; margin: 0 auto; }
    .controls { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 14px; justify-content: center; }
    button { background: #81b64c; color: #111; border: none; padding: 9px 14px; border-radius: 6px; font-weight: bold; cursor: pointer; }
    button:hover { background: #95cb5e; }
    button.secondary { background: #3c3934; color: #e6e6e6; }
    button.secondary:hover { background: #4d4943; }
    .meta { font-size: 0.82rem; color: #a0a0a0; margin-top: 10px; text-align: center; word-break: break-all; }
  </style>
</head>
<body>
  <div class="header">
    <h1>🤖 ThatOneBotAccount Control Panel</h1>
    <span class="badge" id="statusBadge">Engine Ready</span>
  </div>

  <div class="container">
    <!-- Left Column: Active Games List -->
    <div class="card">
      <h2>Active Games</h2>
      <div id="gameList">Loading games...</div>
      <button onclick="createTestGame()">+ New Visual Game</button>
    </div>

    <!-- Right Column: Elo Slider + Visual Chessboard -->
    <div class="card">
      <h2 id="selectedTitle">Select a Game</h2>

      <div class="slider-wrap">
        <div style="display:flex;justify-content:space-between;align-items:baseline;">
          <span>Target Bot Elo</span>
          <span class="elo-display" id="eloVal">{{ elo }}</span>
        </div>
        <input type="range" id="eloSlider" min="1320" max="3190" step="10" value="{{ elo }}"
               oninput="document.getElementById('eloVal').innerText = this.value"
               onchange="updateElo(this.value)" />
        <div style="display:flex;justify-content:space-between;font-size:0.75rem;color:#888;">
          <span>1320 (Casual)</span>
          <span>2000 (Club)</span>
          <span>3190 (Max)</span>
        </div>
      </div>

      <div id="board"></div>

      <div class="controls">
        <button onclick="forceBotMove()">▶ Bot Move Now</button>
        <button class="secondary" onclick="board.flip()">⇅ Flip Board</button>
        <button class="secondary" onclick="resetSelectedGame()">↺ Reset Game</button>
      </div>

      <div class="meta" id="fenText"></div>
    </div>
  </div>

  <!-- jQuery, chess.js, and chessboard.js -->
  <script src="https://jquery.com"></script>
  <script src="https://cloudflare.com"></script>
  <script src="https://unpkg.com"></script>

  <script>
    let games = {};
    let selectedId = null;
    let board = null;
    let chessGame = new Chess();

    // Initialize visual chessboard with CDN piece graphics
    board = Chessboard('board', {
      draggable: true,
      position: 'start',
      pieceTheme: 'https://chessboardjs.com{piece}.png',
      onDragStart: onDragStart,
      onDrop: onDrop,
      onSnapEnd: () => board.position(chessGame.fen())
    });

    function onDragStart(source, piece) {
      if (chessGame.game_over()) return false;
      if ((chessGame.turn() === 'w' && piece.search(/^b/) !== -1) ||
          (chessGame.turn() === 'b' && piece.search(/^w/) !== -1)) {
        return false;
      }
    }

    async function onDrop(source, target) {
      const move = chessGame.move({
        from: source,
        to: target,
        promotion: 'q'
      });

      if (move === null) return 'snapback';

      // Sync human move to backend and trigger automatic bot reply
      if (selectedId) {
        document.getElementById('statusBadge').innerText = 'Bot Thinking...';
        const res = await fetch(`/api/games/${selectedId}/human_move`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ uci: move.from + move.to + (move.promotion || '') })
        });
        const data = await res.json();
        if (data.game) {
          games[selectedId] = data.game;
          syncBoardToGame(data.game);
        }
        document.getElementById('statusBadge').innerText = 'Engine Ready';
        renderGameList();
      }
    }

    function syncBoardToGame(g) {
      chessGame.load(g.fen);
      board.position(g.fen, false);
      document.getElementById('selectedTitle').innerText = `${g.id} • ${g.status}`;
      document.getElementById('fenText').innerText = `Last: ${g.last_move} | FEN: ${g.fen}`;
    }

    function renderGameList() {
      const list = document.getElementById('gameList');
      list.innerHTML = '';
      const ids = Object.keys(games);
      if (!ids.length) {
        list.innerHTML = '<p style="color:#888;">No active games.</p>';
        return;
      }
      if (!selectedId || !games[selectedId]) selectedId = ids[0];

      ids.forEach(id => {
        const g = games[id];
        const div = document.createElement('div');
        div.className = 'game-item' + (id === selectedId ? ' active' : '');
        div.onclick = () => {
          selectedId = id;
          syncBoardToGame(games[selectedId]);
          renderGameList();
        };
        div.innerHTML = `<strong>vs ${g.opponent}</strong>
                         <div class="meta" style="text-align:left;margin-top:4px;">${g.status} • Last: ${g.last_move}</div>`;
        list.appendChild(div);
      });
    }

    async function loadGames() {
      const res = await fetch('/api/games');
      const data = await res.json();
      games = data.games;
      document.getElementById('eloVal').innerText = data.target_elo;
      document.getElementById('eloSlider').value = data.target_elo;

      if (!selectedId && Object.keys(games).length > 0) {
        selectedId = Object.keys(games)[0];
      }
      renderGameList();
      if (selectedId && games[selectedId]) {
        syncBoardToGame(games[selectedId]);
      }
    }

    async function updateElo(val) {
      const badge = document.getElementById('statusBadge');
      badge.innerText = 'Updating Elo...';
      await fetch('/api/elo', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ elo: Number(val) })
      });
      badge.innerText = `Elo Set: ${val}`;
    }

    async function createTestGame() {
      const id = 'game-' + Math.floor(Math.random() * 9000 + 1000);
      await fetch('/api/games', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: id, opponent: 'You (Human)' })
      });
      selectedId = id;
      await loadGames();
    }

    async function forceBotMove() {
      if (!selectedId) return;
      document.getElementById('statusBadge').innerText = 'Bot Thinking...';
      const res = await fetch(`/api/games/${selectedId}/move`, { method: 'POST' });
      const data = await res.json();
      if (data.game) {
        games[selectedId] = data.game;
        syncBoardToGame(data.game);
        renderGameList();
      }
      document.getElementById('statusBadge').innerText = 'Engine Ready';
    }

    async function resetSelectedGame() {
      if (!selectedId) return;
      const res = await fetch(`/api/games/${selectedId}/reset`, { method: 'POST' });
      const data = await res.json();
      if (data.game) {
        games[selectedId] = data.game;
        syncBoardToGame(data.game);
        renderGameList();
      }
    }

    loadGames();
  </script>
</body>
</html>
"""


@app.route("/")
@app.route("/health")
def health_check():
    return jsonify({"status": "ok", "bot": "ThatOneBotAccount", "elo": bot_config["target_elo"]}), 200


@app.route("/dash")
def dashboard():
    return render_template_string(DASHBOARD_HTML, elo=bot_config["target_elo"])


@app.route("/api/games", methods=["GET"])
def list_games():
    return jsonify({"games": active_games, "target_elo": bot_config["target_elo"]})


@app.route("/api/games", methods=["POST"])
def add_game():
    data = request.get_json(silent=True) or {}
    gid = data.get("id", f"game-{len(active_games) + 1}")
    active_games[gid] = {
        "id": gid,
        "opponent": data.get("opponent", "Challenger"),
        "bot_color": data.get("bot_color", "black"),
        "fen": data.get("fen", chess.STARTING_FEN),
        "status": "In Progress",
        "last_move": "None",
    }
    return jsonify({"ok": True, "game": active_games[gid]}), 201


@app.route("/api/games/<game_id>/human_move", methods=["POST"])
def human_move_and_reply(game_id):
    game = active_games.get(game_id)
    if not game:
        return jsonify({"error": "Game not found"}), 404

    data = request.get_json(silent=True) or {}
    uci = data.get("uci", "")
    board = chess.Board(game["fen"])

    try:
        human_move = chess.Move.from_uci(uci)
        if human_move not in board.legal_moves:
            return jsonify({"error": "Illegal move"}), 400
    except ValueError:
        return jsonify({"error": "Invalid UCI"}), 400

    board.push(human_move)
    game["fen"] = board.fen()

    if board.is_game_over():
        game["status"] = f"Finished ({board.result()})"
        return jsonify({"ok": True, "game": game})

    # Automatically trigger bot reply
    bot_move, decision = choose_move(board)
    san = board.san(bot_move)
    board.push(bot_move)

    game["fen"] = board.fen()
    game["last_move"] = f"{san} ({decision})"
    if board.is_game_over():
        game["status"] = f"Finished ({board.result()})"

    return jsonify({"ok": True, "game": game})


@app.route("/api/games/<game_id>/move", methods=["POST"])
def trigger_game_move(game_id):
    game = active_games.get(game_id)
    if not game:
        return jsonify({"error": "Game not found"}), 404

    board = chess.Board(game["fen"])
    if board.is_game_over():
        game["status"] = f"Finished ({board.result()})"
        return jsonify({"ok": True, "game": game})

    move, decision = choose_move(board)
    san = board.san(move)
    board.push(move)

    game["fen"] = board.fen()
    game["last_move"] = f"{san} ({decision})"
    if board.is_game_over():
        game["status"] = f"Finished ({board.result()})"

    return jsonify({"ok": True, "game": game})


@app.route("/api/games/<game_id>/reset", methods=["POST"])
def reset_game(game_id):
    game = active_games.get(game_id)
    if not game:
        return jsonify({"error": "Game not found"}), 404
    game["fen"] = chess.STARTING_FEN
    game["status"] = "In Progress"
    game["last_move"] = "None"
    return jsonify({"ok": True, "game": game})


@app.route("/api/elo", methods=["POST"])
def update_elo():
    data = request.get_json(silent=True) or {}
    if "elo" not in data:
        return jsonify({"error": "Missing 'elo' field"}), 400
    new_elo = set_engine_elo(data["elo"])
    return jsonify({"ok": True, "target_elo": new_elo})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
