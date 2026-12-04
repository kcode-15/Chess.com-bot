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

# In-memory store of active games (includes a sample game so /dash is populated immediately)
active_games = {
    "demo-game-1": {
        "id": "demo-game-1",
        "opponent": "LocalTester",
        "color": "White",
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
  <style>
    body { font-family: system-ui, sans-serif; background: #161512; color: #e6e6e6; margin: 0; padding: 24px; }
    .container { max-width: 900px; margin: 0 auto; display: grid; grid-template-columns: 1fr 1.4fr; gap: 20px; }
    .card { background: #262421; border-radius: 10px; padding: 20px; border: 1px solid #383531; }
    h1 { margin-top: 0; font-size: 1.4rem; color: #fff; }
    h2 { margin-top: 0; font-size: 1.1rem; color: #bababa; }
    .game-item { padding: 12px; border-radius: 8px; background: #302e2c; margin-bottom: 10px; cursor: pointer; border: 2px solid transparent; }
    .game-item:hover { background: #3a3734; }
    .game-item.active { border-color: #81b64c; background: #33382e; }
    .badge { display: inline-block; padding: 2px 8px; border-radius: 12px; font-size: 0.75rem; background: #81b64c; color: #111; font-weight: bold; }
    .slider-wrap { margin: 20px 0; }
    input[type=range] { width: 100%; accent-color: #81b64c; cursor: pointer; }
    .elo-display { font-size: 2rem; font-weight: bold; color: #81b64c; }
    .board-box { font-family: monospace; background: #1b1a17; padding: 14px; border-radius: 6px; white-space: pre; line-height: 1.25; font-size: 1rem; overflow-x: auto; }
    button { background: #81b64c; color: #111; border: none; padding: 10px 16px; border-radius: 6px; font-weight: bold; cursor: pointer; margin-top: 10px; }
    button:hover { background: #95cb5e; }
    .meta { font-size: 0.85rem; color: #a0a0a0; margin-top: 6px; }
  </style>
</head>
<body>
  <div style="max-width:900px;margin:0 auto 16px auto;display:flex;justify-content:space-between;align-items:center;">
    <h1>🤖 ThatOneBotAccount Control Panel</h1>
    <span class="badge" id="statusBadge">Engine Ready</span>
  </div>

  <div class="container">
    <div class="card">
      <h2>Active Games</h2>
      <div id="gameList">Loading games...</div>
      <button onclick="createTestGame()">+ Spawn Test Game</button>
    </div>

    <div class="card">
      <h2 id="selectedTitle">Select a Game</h2>
      <div class="slider-wrap">
        <div style="display:flex;justify-content:space-between;align-items:baseline;">
          <span>Target Engine Elo</span>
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

      <div id="gameDetails">
        <div class="board-box" id="asciiBoard">Click a game on the left to inspect its board.</div>
        <div class="meta" id="fenText"></div>
        <button id="stepBtn" style="display:none;" onclick="playBotTurn()">▶ Play Bot Move</button>
      </div>
    </div>
  </div>

  <script>
    let games = {};
    let selectedId = null;

    async function loadGames() {
      const res = await fetch('/api/games');
      const data = await res.json();
      games = data.games;
      document.getElementById('eloVal').innerText = data.target_elo;
      document.getElementById('eloSlider').value = data.target_elo;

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
        div.onclick = () => { selectedId = id; renderSelected(); loadGames(); };
        div.innerHTML = `<strong>vs ${g.opponent}</strong> <span style="float:right;color:#81b64c;">${g.color}</span>
                         <div class="meta">${g.status} • Last: ${g.last_move}</div>`;
        list.appendChild(div);
      });
      renderSelected();
    }

    function renderSelected() {
      const g = games[selectedId];
      if (!g) return;
      document.getElementById('selectedTitle').innerText = `Game: ${g.id} (vs ${g.opponent})`;
      document.getElementById('asciiBoard').innerText = g.ascii_board;
      document.getElementById('fenText').innerText = `FEN: ${g.fen}`;
      document.getElementById('stepBtn').style.display = 'inline-block';
    }

    async function updateElo(val) {
      const badge = document.getElementById('statusBadge');
      badge.innerText = 'Updating Elo...';
      await fetch('/api/elo', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ elo: Number(val) })
      });
      badge.innerText = `Elo Set: ${val}`;
    }

    async function createTestGame() {
      const id = 'test-' + Math.floor(Math.random() * 9000 + 1000);
      await fetch('/api/games', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ id: id, opponent: 'PracticeOpponent' })
      });
      selectedId = id;
      loadGames();
    }

    async function playBotTurn() {
      if (!selectedId) return;
      await fetch(`/api/games/${selectedId}/move`, { method: 'POST' });
      loadGames();
    }

    loadGames();
    setInterval(loadGames, 4000);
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
    enriched = {}
    for gid, g in active_games.items():
        board = chess.Board(g["fen"])
        enriched[gid] = {**g, "ascii_board": str(board)}
    return jsonify({"games": enriched, "target_elo": bot_config["target_elo"]})


@app.route("/api/games", methods=["POST"])
def add_game():
    data = request.get_json(silent=True) or {}
    gid = data.get("id", f"game-{len(active_games) + 1}")
    active_games[gid] = {
        "id": gid,
        "opponent": data.get("opponent", "Challenger"),
        "color": data.get("color", "White"),
        "fen": data.get("fen", chess.STARTING_FEN),
        "status": "In Progress",
        "last_move": "None",
    }
    return jsonify({"ok": True, "game": active_games[gid]}), 201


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
