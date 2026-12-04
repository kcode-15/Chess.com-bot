import os
import random
import threading
import chess
import chess.engine
from flask import Flask, jsonify, render_template_string, request

app = Flask(__name__)

STOCKFISH_PATH = os.environ.get("STOCKFISH_PATH", "/usr/games/stockfish")
engine_lock = threading.Lock()

# Global bot configuration (adjustable live from /dash from 100 to 3190)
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
        "status": "LIVE",
        "last_move": "None",
    }
}

engine = chess.engine.SimpleEngine.popen_uci(STOCKFISH_PATH)
engine.configure({
    "Hash": 32,
    "Threads": 1,
    "UCI_LimitStrength": True,
    "UCI_Elo": 1500,
})

def set_engine_elo(elo: int) -> int:
    clamped = max(100, min(3190, int(elo)))
    bot_config["target_elo"] = clamped

    native_elo = max(1320, clamped)
    with engine_lock:
        engine.configure({
            "UCI_LimitStrength": True,
            "UCI_Elo": native_elo,
        })
    return clamped

def choose_move(board: chess.Board) -> tuple[chess.Move, str]:
    legal_moves = list(board.legal_moves)
    if len(legal_moves) == 1:
        return legal_moves[0], "forced"

    elo = bot_config["target_elo"]

    if elo < 1320:
        weakness = 0.90 - ((elo - 100) / (1320 - 100)) * 0.80
        if random.random() < weakness:
            if elo < 500 and random.random() < 0.5:
                with engine_lock:
                    info = engine.analyse(
                        board,
                        chess.engine.Limit(time=0.05),
                        multipv=min(5, len(legal_moves)),
                    )
                candidates = [entry["pv"][0] for entry in info if "pv" in entry and entry["pv"]]
                if candidates:
                    return candidates[-1], f"weak_move_{elo}"
            return random.choice(legal_moves), f"beginner_random_{elo}"

    if random.random() < bot_config["blunder_rate"]:
        return random.choice(legal_moves), "blunder"

    with engine_lock:
        result = engine.play(board, chess.engine.Limit(time=0.1))
    return result.move, f"stockfish_{elo}"

DASHBOARD_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>ThatOneBotAccount • Control Plane</title>

  <!-- Fonts: Inter + JetBrains Mono (Render Dashboard Aesthetic) -->
  <link rel="preconnect" href="https://googleapis.com">
  <link rel="preconnect" href="https://gstatic.com" crossorigin>
  <link href="https://googleapis.com" rel="stylesheet">

  <!-- Chessboard.js CSS -->
  <link rel="stylesheet"
        href="https://unpkg.com" />

  <style>
    :root {
      --bg-canvas: #09090b;
      --bg-surface: #111114;
      --bg-elevated: #18181c;
      --border-subtle: #242429;
      --border-focus: #3f3f46;
      --text-primary: #fafafa;
      --text-secondary: #a1a1aa;
      --text-muted: #71717a;
      --accent-emerald: #10b981;
      --accent-emerald-dim: rgba(16, 185, 129, 0.12);
      --accent-indigo: #6366f1;
    }

    * { box-sizing: border-box; }

    body {
      font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
      background-color: var(--bg-canvas);
      background-image: radial-gradient(#1f1f24 1px, transparent 1px);
      background-size: 24px 24px;
      color: var(--text-primary);
      margin: 0;
      padding: 0;
      min-height: 100vh;
    }

    /* Top Navbar */
    .topbar {
      background: rgba(9, 9, 11, 0.85);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--border-subtle);
      padding: 14px 28px;
      position: sticky;
      top: 0;
      z-index: 50;
    }
    .topbar-inner {
      max-width: 1080px;
      margin: 0 auto;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
      font-weight: 600;
      font-size: 0.95rem;
      letter-spacing: -0.01em;
    }
    .brand-icon {
      width: 24px;
      height: 24px;
      border-radius: 6px;
      background: linear-gradient(135deg, #fafafa 0%, #71717a 100%);
      color: #09090b;
      display: grid;
      place-items: center;
      font-family: 'JetBrains Mono', monospace;
      font-weight: 700;
      font-size: 0.8rem;
    }
    .slash { color: var(--text-muted); font-weight: 400; }
    .service-tag {
      font-family: 'JetBrains Mono', monospace;
      font-size: 0.78rem;
      color: var(--text-secondary);
      background: var(--bg-elevated);
      border: 1px solid var(--border-subtle);
      padding: 2px 8px;
      border-radius: 5px;
    }

    /* Live Status Pill */
    .status-pill {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      font-family: 'JetBrains Mono', monospace;
      font-size: 0.75rem;
      font-weight: 500;
      padding: 5px 11px;
      border-radius: 999px;
      background: var(--accent-emerald-dim);
      color: var(--accent-emerald);
      border: 1px solid rgba(16, 185, 129, 0.28);
    }
    .pulse-dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--accent-emerald);
      box-shadow: 0 0 8px var(--accent-emerald);
    }

    /* Main Grid Layout */
    .main {
      max-width: 1080px;
      margin: 28px auto;
      padding: 0 24px;
      display: grid;
      grid-template-columns: 340px 1fr;
      gap: 20px;
      align-items: start;
    }
    @media (max-width: 860px) {
      .main { grid-template-columns: 1fr; }
    }

    .panel {
      background: var(--bg-surface);
      border: 1px solid var(--border-subtle);
      border-radius: 8px;
      overflow: hidden;
    }
    .panel-header {
      padding: 14px 18px;
      border-bottom: 1px solid var(--border-subtle);
      display: flex;
      justify-content: space-between;
      align-items: center;
      background: rgba(24, 24, 28, 0.45);
    }
    .panel-title {
      font-size: 0.82rem;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--text-secondary);
      margin: 0;
    }
    .panel-body {
      padding: 18px;
    }

    /* Game List Items */
    .game-item {
      padding: 12px 14px;
      border-radius: 6px;
      background: var(--bg-elevated);
      border: 1px solid var(--border-subtle);
      margin-bottom: 10px;
      cursor: pointer;
      transition: border-color 0.15s ease, background 0.15s ease;
    }
    .game-item:hover {
      border-color: var(--border-focus);
      background: #1f1f24;
    }
    .game-item.active {
      border-color: var(--accent-emerald);
      background: rgba(16, 185, 129, 0.06);
    }
    .game-row-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 6px;
    }
    .game-opp {
      font-size: 0.9rem;
      font-weight: 600;
      color: var(--text-primary);
    }
    .game-badge {
      font-family: 'JetBrains Mono', monospace;
      font-size: 0.68rem;
      padding: 2px 6px;
      border-radius: 4px;
      background: #27272a;
      color: var(--accent-emerald);
      border: 1px solid #3f3f46;
    }
    .game-sub {
      font-family: 'JetBrains Mono', monospace;
      font-size: 0.74rem;
      color: var(--text-muted);
    }

    /* Elo Slider Module */
    .elo-card {
      background: var(--bg-elevated);
      border: 1px solid var(--border-subtle);
      border-radius: 6px;
      padding: 16px;
      margin-bottom: 20px;
    }
    .elo-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 12px;
    }
    .elo-label {
      font-size: 0.85rem;
      font-weight: 500;
      color: var(--text-secondary);
    }
    .elo-readout {
      font-family: 'JetBrains Mono', monospace;
      font-size: 1.45rem;
      font-weight: 600;
      color: var(--text-primary);
      background: var(--bg-canvas);
      border: 1px solid var(--border-subtle);
      padding: 3px 12px;
      border-radius: 6px;
    }
    .elo-tier {
      font-size: 0.72rem;
      color: var(--accent-emerald);
      margin-left: 8px;
      font-weight: 500;
    }

    /* Custom Range Input */
    input[type=range] {
      -webkit-appearance: none;
      width: 100%;
      height: 6px;
      background: #27272a;
      border-radius: 999px;
      outline: none;
      cursor: pointer;
    }
    input[type=range]::-webkit-slider-thumb {
      -webkit-appearance: none;
      width: 18px;
      height: 18px;
      border-radius: 50%;
      background: #fafafa;
      border: 2px solid var(--accent-emerald);
      box-shadow: 0 0 10px rgba(16, 185, 129, 0.45);
      cursor: pointer;
      transition: transform 0.1s ease;
    }
    input[type=range]::-webkit-slider-thumb:hover {
      transform: scale(1.12);
    }
    .scale-ticks {
      display: flex;
      justify-content: space-between;
      font-family: 'JetBrains Mono', monospace;
      font-size: 0.7rem;
      color: var(--text-muted);
      margin-top: 8px;
    }

    /* Chessboard Wrapper */
    .board-container {
      display: flex;
      flex-direction: column;
      align-items: center;
    }
    #board {
      width: 100%;
      max-width: 410px;
      border-radius: 6px;
      overflow: hidden;
      border: 1px solid var(--border-focus);
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.55);
    }

    /* Buttons */
    .btn-row {
      display: flex;
      gap: 10px;
      flex-wrap: wrap;
      margin-top: 18px;
      width: 100%;
      justify-content: center;
    }
    button {
      font-family: 'Inter', sans-serif;
      font-size: 0.82rem;
      font-weight: 500;
      padding: 8px 14px;
      border-radius: 6px;
      cursor: pointer;
      transition: all 0.15s ease;
      border: 1px solid transparent;
    }
    .btn-primary {
      background: #fafafa;
      color: #09090b;
      font-weight: 600;
    }
    .btn-primary:hover {
      background: #e4e4e7;
    }
    .btn-secondary {
      background: var(--bg-elevated);
      color: var(--text-primary);
      border-color: var(--border-subtle);
    }
    .btn-secondary:hover {
      border-color: var(--border-focus);
      background: #222227;
    }
    .btn-full {
      width: 100%;
      margin-top: 6px;
    }

    /* Telemetry Footer Bar */
    .telemetry-box {
      margin-top: 16px;
      width: 100%;
      background: var(--bg-canvas);
      border: 1px solid var(--border-subtle);
      border-radius: 6px;
      padding: 10px 12px;
      font-family: 'JetBrains Mono', monospace;
      font-size: 0.72rem;
      color: var(--text-secondary);
      word-break: break-all;
      line-height: 1.5;
    }
    .telemetry-label {
      color: var(--text-muted);
      user-select: none;
    }
  </style>
</head>
<body>
  <!-- Render-style Sticky Top Header -->
  <header class="topbar">
    <div class="topbar-inner">
      <div class="brand">
        <div class="brand-icon">♞</div>
        <span>ThatOneBotAccount</span>
        <span class="slash">/</span>
        <span class="service-tag">stockfish-worker</span>
      </div>
      <div class="status-pill">
        <span class="pulse-dot"></span>
        <span id="statusBadge">Engine Ready</span>
      </div>
    </div>
  </header>

  <main class="main">
    <!-- Left Sidebar: Active Instances / Games -->
    <section class="panel">
      <div class="panel-header">
        <h2 class="panel-title">Active Sessions</h2>
        <span class="service-tag" id="gameCount">1</span>
      </div>
      <div class="panel-body">
        <div id="gameList">Loading sessions...</div>
        <button class="btn-primary btn-full" onclick="createTestGame()">+ New Instance</button>
      </div>
    </section>

    <!-- Right Workspace: Elo Calibration + Interactive Board -->
    <section class="panel">
      <div class="panel-header">
        <h2 class="panel-title" id="selectedTitle">Session Inspector</h2>
        <span class="service-tag">UCI_LimitStrength</span>
      </div>
      <div class="panel-body">
        <div class="elo-card">
          <div class="elo-header">
            <div>
              <span class="elo-label">Target Engine Rating</span>
              <span class="elo-tier" id="eloTierLabel">Club Player</span>
            </div>
            <div class="elo-readout" id="eloVal">{{ elo }}</div>
          </div>

          <input type="range" id="eloSlider" min="100" max="3190" step="10" value="{{ elo }}"
                 oninput="previewElo(this.value)"
                 onchange="updateElo(this.value)" />

          <div class="scale-ticks">
            <span>100 • Beginner</span>
            <span>1320 • UCI Min</span>
            <span>2200 • Master</span>
            <span>3190 • Max</span>
          </div>
        </div>

        <div class="board-container">
          <div id="board"></div>

          <div class="btn-row">
            <button class="btn-primary" onclick="forceBotMove()">▶ Step Bot Move</button>
            <button class="btn-secondary" onclick="board.flip()">⇅ Flip Orientation</button>
            <button class="btn-secondary" onclick="resetSelectedGame()">↺ Reset FEN</button>
          </div>

          <div class="telemetry-box" id="fenText">
            <span class="telemetry-label">FEN:</span> waiting...
          </div>
        </div>
      </div>
    </section>
  </main>

  <!-- jQuery, chess.js, and chessboard.js -->
  <script src="https://jquery.com"></script>
  <script src="https://cloudflare.com"></script>
  <script src="https://unpkg.com"></script>

  <script>
    let games = {};
    let selectedId = null;
    let board = null;
    let chessGame = new Chess();

    board = Chessboard('board', {
      draggable: true,
      position: 'start',
      pieceTheme: 'https://chessboardjs.com{piece}.png',
      onDragStart: onDragStart,
      onDrop: onDrop,
      onSnapEnd: () => board.position(chessGame.fen())
    });

    function getTierName(elo) {
      elo = Number(elo);
      if (elo < 500) return 'Novice / Blunder Mode';
      if (elo < 1000) return 'Casual Beginner';
      if (elo < 1320) return 'Intermediate';
      if (elo < 1800) return 'Club Player';
      if (elo < 2300) return 'Tournament / CM';
      if (elo < 2700) return 'Grandmaster';
      return 'Superhuman Engine';
    }

    function previewElo(val) {
      document.getElementById('eloVal').innerText = val;
      document.getElementById('eloTierLabel').innerText = getTierName(val);
    }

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

      if (selectedId) {
        document.getElementById('statusBadge').innerText = 'Computing Move...';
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
      document.getElementById('fenText').innerHTML =
        `<span class="telemetry-label">LAST:</span> ${g.last_move}<br>` +
        `<span class="telemetry-label">FEN:</span> ${g.fen}`;
    }

    function renderGameList() {
      const list = document.getElementById('gameList');
      list.innerHTML = '';
      const ids = Object.keys(games);
      document.getElementById('gameCount').innerText = ids.length;

      if (!ids.length) {
        list.innerHTML = '<p style="color:#71717a;font-size:0.85rem;">No active sessions.</p>';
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
        div.innerHTML = `
          <div class="game-row-top">
            <span class="game-opp">vs ${g.opponent}</span>
            <span class="game-badge">${g.status}</span>
          </div>
          <div class="game-sub">${g.id} • ${g.last_move}</div>
        `;
        list.appendChild(div);
      });
    }

    async function loadGames() {
      const res = await fetch('/api/games');
      const data = await res.json();
      games = data.games;
      previewElo(data.target_elo);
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
      badge.innerText = 'Syncing Elo...';
      await fetch('/api/elo', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ elo: Number(val) })
      });
      badge.innerText = `Elo: ${val}`;
    }

    async function createTestGame() {
      const id = 'session-' + Math.floor(Math.random() * 9000 + 1000);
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
      document.getElementById('statusBadge').innerText = 'Computing Move...';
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
    gid = data.get("id", f"session-{len(active_games) + 1}")
    active_games[gid] = {
        "id": gid,
        "opponent": data.get("opponent", "Challenger"),
        "bot_color": data.get("bot_color", "black"),
        "fen": data.get("fen", chess.STARTING_FEN),
        "status": "LIVE",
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
        game["status"] = f"DONE ({board.result()})"
        return jsonify({"ok": True, "game": game})

    bot_move, decision = choose_move(board)
    san = board.san(bot_move)
    board.push(bot_move)

    game["fen"] = board.fen()
    game["last_move"] = f"{san} ({decision})"
    if board.is_game_over():
        game["status"] = f"DONE ({board.result()})"

    return jsonify({"ok": True, "game": game})

@app.route("/api/games/<game_id>/move", methods=["POST"])
def trigger_game_move(game_id):
    game = active_games.get(game_id)
    if not game:
        return jsonify({"error": "Game not found"}), 404

    board = chess.Board(game["fen"])
    if board.is_game_over():
        game["status"] = f"DONE ({board.result()})"
        return jsonify({"ok": True, "game": game})

    move, decision = choose_move(board)
    san = board.san(move)
    board.push(move)

    game["fen"] = board.fen()
    game["last_move"] = f"{san} ({decision})"
    if board.is_game_over():
        game["status"] = f"DONE ({board.result()})"

    return jsonify({"ok": True, "game": game})

@app.route("/api/games/<game_id>/reset", methods=["POST"])
def reset_game(game_id):
    game = active_games.get(game_id)
    if not game:
        return jsonify({"error": "Game not found"}), 404
    game["fen"] = chess.STARTING_FEN
    game["status"] = "LIVE"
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
