import os
import random
import threading
from functools import wraps
import chess
import chess.engine
from flask import Flask, jsonify, redirect, render_template_string, request, session, url_for

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "thatonebot-secret-session-key-change-me")
DASH_PIN = os.environ.get("DASH_PIN", "1234")

STOCKFISH_PATH = os.environ.get("STOCKFISH_PATH", "/usr/games/stockfish")
engine_lock = threading.Lock()

# Global bot configuration (adjustable live from /dash)
bot_config = {
    "target_elo": 1500,
    "blunder_rate": 0.10,
}

# Pre-loaded sample demo games
SAMPLE_GAMES = {
    "demo-sicilian": {
        "id": "demo-sicilian",
        "opponent": "Demo • Sicilian Najdorf",
        "fen": "rnbqkb1r/1p2pppp/p2p1n2/8/3NP3/2N5/PPP2PPP/R1BQKB1R w KQkq - 0 6",
        "initial_fen": "rnbqkb1r/1p2pppp/p2p1n2/8/3NP3/2N5/PPP2PPP/R1BQKB1R w KQkq - 0 6",
        "status": "LIVE",
        "last_move": "5...a6 (Book)",
        "history": ["1. e4", "c5", "2. Nf3", "d6", "3. d4", "cxd4", "4. Nxd4", "Nf6", "5. Nc3", "a6"],
        "eval_cp": 35,
        "eval_text": "+0.4",
    },
    "demo-lucena": {
        "id": "demo-lucena",
        "opponent": "Demo • Rook Endgame",
        "fen": "1K1k4/1P6/8/8/8/8/r7/2R5 w - - 0 1",
        "initial_fen": "1K1k4/1P6/8/8/8/8/r7/2R5 w - - 0 1",
        "status": "LIVE",
        "last_move": "Setup (Lucena)",
        "history": [],
        "eval_cp": 650,
        "eval_text": "+6.5",
    },
    "demo-standard": {
        "id": "demo-standard",
        "opponent": "You (Standard Match)",
        "fen": chess.STARTING_FEN,
        "initial_fen": chess.STARTING_FEN,
        "status": "LIVE",
        "last_move": "None",
        "history": [],
        "eval_cp": 20,
        "eval_text": "+0.2",
    },
}

active_games = {k: dict(v, history=list(v["history"])) for k, v in SAMPLE_GAMES.items()}

engine = chess.engine.SimpleEngine.popen_uci(STOCKFISH_PATH)
engine.configure({
    "Hash": 32,
    "Threads": 1,
    "UCI_LimitStrength": True,
    "UCI_Elo": 1500,
})

def require_pin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("authenticated"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Unauthorized"}), 401
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper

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

def evaluate_position(board: chess.Board) -> tuple[int, str]:
    if board.is_checkmate():
        winner = "0-1" if board.turn == chess.WHITE else "1-0"
        return (-10000 if board.turn == chess.WHITE else 10000), f"Mate ({winner})"
    if board.is_game_over():
        return 0, "0.0 (Draw)"

    with engine_lock:
        info = engine.analyse(board, chess.engine.Limit(time=0.04))
    score = info["score"].white()
    if score.is_mate():
        m = score.mate()
        cp = 9500 if m > 0 else -9500
        return cp, f"M{abs(m)}" if m > 0 else f"-M{abs(m)}"
    cp = score.score(mate_score=9500) or 0
    return cp, f"{cp / 100:+.1f}"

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
                    return candidates[-1], f"weak_{elo}"
            return random.choice(legal_moves), f"random_{elo}"

    if random.random() < bot_config["blunder_rate"]:
        return random.choice(legal_moves), "blunder"

    with engine_lock:
        result = engine.play(board, chess.engine.Limit(time=0.08))
    return result.move, f"sf_{elo}"

def apply_move_and_record(game: dict, move: chess.Move, tag: str):
    board = chess.Board(game["fen"])
    move_num = board.fullmove_number
    is_white = board.turn == chess.WHITE
    san = board.san(move)
    board.push(move)

    prefix = f"{move_num}. " if is_white else (f"{move_num}... " if not game["history"] else "")
    game["history"].append(f"{prefix}{san}")
    game["fen"] = board.fen()
    game["last_move"] = f"{san} ({tag})"

    cp, label = evaluate_position(board)
    game["eval_cp"] = cp
    game["eval_text"] = label

    if board.is_game_over():
        game["status"] = f"DONE ({board.result()})"

LOGIN_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>ThatOneBotAccount • Authenticate</title>
  <style>
    * { box-sizing: border-box; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background-color: #09090b;
      background-image: radial-gradient(#1f1f24 1px, transparent 1px);
      background-size: 24px 24px;
      color: #fafafa;
      margin: 0;
      min-height: 100vh;
      display: grid;
      place-items: center;
      padding: 20px;
    }
    .auth-card {
      width: 100%; max-width: 380px; background: #111114;
      border: 1px solid #242429; border-radius: 10px; padding: 28px;
      box-shadow: 0 20px 50px rgba(0,0,0,0.65);
    }
    .logo-row { display: flex; align-items: center; gap: 10px; margin-bottom: 18px; }
    .logo-box {
      width: 28px; height: 28px; border-radius: 6px;
      background: linear-gradient(135deg, #fafafa 0%, #71717a 100%);
      color: #09090b; display: grid; place-items: center; font-weight: 700;
    }
    h1 { font-size: 1.15rem; margin: 0 0 6px 0; font-weight: 600; }
    p { font-size: 0.84rem; color: #a1a1aa; margin: 0 0 20px 0; line-height: 1.45; }
    input[type="password"] {
      width: 100%; background: #09090b; border: 1px solid #2e2e34; border-radius: 6px;
      padding: 11px 14px; color: #fafafa; font-family: ui-monospace, SFMono-Regular, monospace;
      font-size: 1.1rem; letter-spacing: 0.25em; text-align: center; outline: none; margin-bottom: 14px;
    }
    input[type="password"]:focus {
      border-color: #10b981;
      box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.15);
    }
    button {
      width: 100%; background: #fafafa; color: #09090b; border: none; border-radius: 6px;
      padding: 10px 16px; font-size: 0.88rem; font-weight: 600; cursor: pointer;
    }
    button:hover { background: #e4e4e7; }
    .err {
      background: rgba(239, 68, 68, 0.12); border: 1px solid rgba(239, 68, 68, 0.35);
      color: #f87171; font-size: 0.8rem; padding: 8px 12px; border-radius: 6px;
      margin-bottom: 14px; text-align: center;
    }
  </style>
</head>
<body>
  <form class="auth-card" method="POST" action="/login">
    <div class="logo-row">
      <div class="logo-box">♞</div>
      <span style="font-weight:600;font-size:0.9rem;">ThatOneBotAccount</span>
    </div>
    <h1>Control Plane Locked</h1>
    <p>Enter your <code style="color:#10b981;">DASH_PIN</code> to access the Stockfish worker dashboard.</p>
    {% if error %}
      <div class="err">{{ error }}</div>
    {% endif %}
    <input type="password" name="pin" placeholder="••••" autofocus required />
    <button type="submit">Unlock Dashboard →</button>
  </form>
</body>
</html>
"""

DASHBOARD_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>ThatOneBotAccount • Control Plane</title>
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
      --accent-amber: #f59e0b;
    }

    * { box-sizing: border-box; }

    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background-color: var(--bg-canvas);
      background-image: radial-gradient(#1f1f24 1px, transparent 1px);
      background-size: 24px 24px;
      color: var(--text-primary);
      margin: 0;
      padding: 0;
      min-height: 100vh;
    }

    .topbar {
      background: rgba(9, 9, 11, 0.88);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--border-subtle);
      padding: 14px 28px;
      position: sticky;
      top: 0;
      z-index: 50;
    }
    .topbar-inner {
      max-width: 1120px; margin: 0 auto; display: flex;
      justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap;
    }
    .brand { display: flex; align-items: center; gap: 10px; font-weight: 600; font-size: 0.95rem; }
    .brand-icon {
      width: 24px; height: 24px; border-radius: 6px;
      background: linear-gradient(135deg, #fafafa 0%, #71717a 100%);
      color: #09090b; display: grid; place-items: center; font-weight: 700; font-size: 0.85rem;
    }
    .slash { color: var(--text-muted); }
    .service-tag {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.75rem;
      color: var(--text-secondary); background: var(--bg-elevated);
      border: 1px solid var(--border-subtle); padding: 2px 8px; border-radius: 5px;
    }

    .right-nav { display: flex; align-items: center; gap: 10px; }
    .status-pill {
      display: inline-flex; align-items: center; gap: 7px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.75rem;
      font-weight: 500; padding: 5px 11px; border-radius: 999px;
      background: var(--accent-emerald-dim); color: var(--accent-emerald);
      border: 1px solid rgba(16, 185, 129, 0.28);
    }
    .pulse-dot {
      width: 7px; height: 7px; border-radius: 50%;
      background: var(--accent-emerald); box-shadow: 0 0 8px var(--accent-emerald);
    }
    .logout-link {
      font-size: 0.78rem; color: var(--text-muted); text-decoration: none;
      padding: 5px 10px; border-radius: 6px; border: 1px solid var(--border-subtle);
      background: var(--bg-surface);
    }
    .logout-link:hover { color: var(--text-primary); border-color: var(--border-focus); }

    .main {
      max-width: 1120px; margin: 26px auto; padding: 0 24px;
      display: grid; grid-template-columns: 330px 1fr; gap: 20px; align-items: start;
    }
    @media (max-width: 880px) { .main { grid-template-columns: 1fr; } }

    .panel {
      background: var(--bg-surface); border: 1px solid var(--border-subtle);
      border-radius: 8px; overflow: hidden;
    }
    .panel-header {
      padding: 13px 18px; border-bottom: 1px solid var(--border-subtle);
      display: flex; justify-content: space-between; align-items: center;
      background: rgba(24, 24, 28, 0.45);
    }
    .panel-title {
      font-size: 0.8rem; font-weight: 600; text-transform: uppercase;
      letter-spacing: 0.06em; color: var(--text-secondary); margin: 0;
    }
    .panel-body { padding: 18px; }

    .game-item {
      padding: 11px 13px; border-radius: 6px; background: var(--bg-elevated);
      border: 1px solid var(--border-subtle); margin-bottom: 10px; cursor: pointer;
      transition: border-color 0.15s ease, background 0.15s ease;
    }
    .game-item:hover { border-color: var(--border-focus); background: #1f1f24; }
    .game-item.active { border-color: var(--accent-emerald); background: rgba(16, 185, 129, 0.06); }
    .game-row-top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 5px; }
    .game-opp { font-size: 0.86rem; font-weight: 600; color: var(--text-primary); }
    .game-badge {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.68rem;
      padding: 2px 6px; border-radius: 4px; background: #27272a;
      color: var(--accent-emerald); border: 1px solid #3f3f46;
    }
    .game-sub { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.72rem; color: var(--text-muted); }

    .sliders-grid { display: grid; grid-template-columns: 1.4fr 1fr; gap: 12px; margin-bottom: 20px; }
    @media (max-width: 600px) { .sliders-grid { grid-template-columns: 1fr; } }

    .control-card {
      background: var(--bg-elevated); border: 1px solid var(--border-subtle);
      border-radius: 6px; padding: 14px;
    }
    .control-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }
    .control-label { font-size: 0.8rem; font-weight: 500; color: var(--text-secondary); }
    .control-readout {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 1.15rem; font-weight: 600;
      color: var(--text-primary); background: var(--bg-canvas); border: 1px solid var(--border-subtle);
      padding: 2px 9px; border-radius: 5px;
    }
    .tier-sub { font-size: 0.72rem; color: var(--accent-emerald); display: block; margin-top: 2px; }

    input[type=range] {
      -webkit-appearance: none; width: 100%; height: 5px;
      background: #27272a; border-radius: 999px; outline: none; cursor: pointer;
    }
    input[type=range]::-webkit-slider-thumb {
      -webkit-appearance: none; width: 16px; height: 16px; border-radius: 50%;
      background: #fafafa; border: 2px solid var(--accent-emerald);
      box-shadow: 0 0 8px rgba(16, 185, 129, 0.45); cursor: pointer;
    }
    .scale-ticks {
      display: flex; justify-content: space-between;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.66rem;
      color: var(--text-muted); margin-top: 7px;
    }

    .board-stage { display: flex; justify-content: center; align-items: stretch; gap: 14px; }
    .eval-wrapper { display: flex; flex-direction: column; align-items: center; gap: 6px; }
    .eval-bar {
      width: 22px; flex: 1; min-height: 360px; background: #1f1f24;
      border: 1px solid var(--border-focus); border-radius: 5px; overflow: hidden;
      display: flex; flex-direction: column; justify-content: flex-end;
    }
    .eval-fill { width: 100%; height: 50%; background: #fafafa; transition: height 0.35s ease; }
    .eval-score {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 0.72rem; color: var(--text-secondary); font-weight: 600;
    }

    #board {
      width: 100%;
      max-width: 392px;
      border-radius: 6px;
      overflow: hidden;
      border: 1px solid var(--border-focus);
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.55);
    }

    .btn-row { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 16px; justify-content: center; }
    button {
      font-size: 0.8rem; font-weight: 500; padding: 8px 13px; border-radius: 6px;
      cursor: pointer; transition: all 0.15s ease; border: 1px solid transparent;
    }
    .btn-primary { background: #fafafa; color: #09090b; font-weight: 600; }
    .btn-primary:hover { background: #e4e4e7; }
    .btn-accent {
      background: var(--accent-emerald-dim); color: var(--accent-emerald);
      border-color: rgba(16, 185, 129, 0.35);
    }
    .btn-accent.running {
      background: rgba(245, 158, 11, 0.14); color: var(--accent-amber);
      border-color: rgba(245, 158, 11, 0.4);
    }
    .btn-secondary {
      background: var(--bg-elevated); color: var(--text-primary);
      border-color: var(--border-subtle);
    }
    .btn-secondary:hover { border-color: var(--border-focus); background: #222227; }
    .btn-full { width: 100%; margin-top: 4px; }

    .pgn-box {
      margin-top: 14px; background: var(--bg-canvas); border: 1px solid var(--border-subtle);
      border-radius: 6px; padding: 10px 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.74rem;
      color: var(--text-primary); max-height: 76px; overflow-y: auto; line-height: 1.55;
    }
    .telemetry-box {
      margin-top: 8px; background: var(--bg-canvas); border: 1px solid var(--border-subtle);
      border-radius: 6px; padding: 8px 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.7rem;
      color: var(--text-secondary); word-break: break-all;
    }
    .muted-lbl { color: var(--text-muted); user-select: none; }
  </style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-inner">
      <div class="brand">
        <div class="brand-icon">♞</div>
        <span>ThatOneBotAccount</span>
        <span class="slash">/</span>
        <span class="service-tag">stockfish-worker</span>
      </div>
      <div class="right-nav">
        <div class="status-pill">
          <span class="pulse-dot"></span>
          <span id="statusBadge">Loading GUI...</span>
        </div>
        <a href="/logout" class="logout-link">Lock</a>
      </div>
    </div>
  </header>

  <main class="main">
    <section class="panel">
      <div class="panel-header">
        <h2 class="panel-title">Sessions & Demos</h2>
        <span class="service-tag" id="gameCount">3</span>
      </div>
      <div class="panel-body">
        <div id="gameList">Loading sessions...</div>
        <button class="btn-primary btn-full" onclick="createTestGame()">+ New Blank Match</button>
      </div>
    </section>

    <section class="panel">
      <div class="panel-header">
        <h2 class="panel-title" id="selectedTitle">Session Inspector</h2>
        <span class="service-tag" id="turnTag">WHITE TO MOVE</span>
      </div>
      <div class="panel-body">

        <div class="sliders-grid">
          <div class="control-card">
            <div class="control-header">
              <div>
                <span class="control-label">Target Engine Elo</span>
                <span class="tier-sub" id="eloTierLabel">Club Player</span>
              </div>
              <div class="control-readout" id="eloVal">{{ elo }}</div>
            </div>
            <input type="range" id="eloSlider" min="100" max="3190" step="10" value="{{ elo }}"
                   oninput="previewElo(this.value)"
                   onchange="updateConfig()" />
            <div class="scale-ticks">
              <span>100</span>
              <span>1320</span>
              <span>2200</span>
              <span>3190</span>
            </div>
          </div>

          <div class="control-card">
            <div class="control-header">
              <div>
                <span class="control-label">Blunder Chance</span>
                <span class="tier-sub" style="color:#a1a1aa;">Random override</span>
              </div>
              <div class="control-readout" id="blunderVal">{{ blunder_pct }}%</div>
            </div>
            <input type="range" id="blunderSlider" min="0" max="100" step="5" value="{{ blunder_pct }}"
                   oninput="document.getElementById('blunderVal').innerText = this.value + '%'"
                   onchange="updateConfig()" />
            <div class="scale-ticks">
              <span>0%</span>
              <span>25%</span>
              <span>50%</span>
              <span>100%</span>
            </div>
          </div>
        </div>

        <div class="board-stage">
          <div class="eval-wrapper" title="Stockfish Evaluation (White perspective)">
            <span class="eval-score" id="evalScore">+0.4</span>
            <div class="eval-bar">
              <div class="eval-fill" id="evalFill"></div>
            </div>
          </div>
          <div id="board"></div>
        </div>

        <div class="btn-row">
          <button class="btn-primary" onclick="forceBotMove()">▶ Step Bot Move</button>
          <button class="btn-accent" id="autoBtn" onclick="toggleAutoPlay()">⚡ Auto-Play Bot vs Bot</button>
          <button class="btn-secondary" onclick="if(board) board.flip()">⇅ Flip</button>
          <button class="btn-secondary" onclick="resetSelectedGame()">↺ Reset</button>
        </div>

        <div class="pgn-box" id="pgnBox">
          <span class="muted-lbl">MOVES:</span> —
        </div>
        <div class="telemetry-box" id="fenText">
          <span class="muted-lbl">FEN:</span> waiting...
        </div>
      </div>
    </section>
  </main>

  <script>
    let games = {};
    let selectedId = null;
    let board = null;
    let chessGame = null;
    let autoPlayTimer = null;

    // Takes SERVER.com and explicitly builds https://SERVER.com + "/" + WHATEVER
    function buildAssetUrl(serverDomain, whateverPath) {
      const cleanServer = serverDomain.replace(/^https?:\\/\\//, '').replace(/\\/+$/, '');
      const cleanPath = whateverPath.replace(/^\\/+/, '');
      return 'https://' + cleanServer + '/' + cleanPath;
    }

    function loadCSS(href) {
      const l = document.createElement('link');
      l.rel = 'stylesheet';
      l.href = href;
      document.head.appendChild(l);
    }

    function loadScript(src) {
      return new Promise((resolve, reject) => {
        const s = document.createElement('script');
        s.src = src;
        s.onload = resolve;
        s.onerror = reject;
        document.body.appendChild(s);
      });
    }

    async function bootChessGUI() {
      const SERVER = 'unpkg.com';
      const PIECE_SERVER = 'chessboardjs.com';

      loadCSS(buildAssetUrl(SERVER, '@chrisoakman/chessboardjs@1.0.0/dist/chessboard-1.0.0.min.css'));

      await loadScript(buildAssetUrl(SERVER, 'jquery@3.7.1/dist/jquery.min.js'));
      await loadScript(buildAssetUrl(SERVER, 'chess.js@0.10.3/chess.min.js'));
      await loadScript(buildAssetUrl(SERVER, '@chrisoakman/chessboardjs@1.0.0/dist/chessboard-1.0.0.min.js'));

      const pieceUrl = buildAssetUrl(PIECE_SERVER, 'img/chesspieces/wikipedia/{piece}.png');

      chessGame = new Chess();
      board = Chessboard('board', {
        draggable: true,
        position: 'start',
        pieceTheme: pieceUrl,
        onDragStart: onDragStart,
        onDrop: onDrop,
        onSnapEnd: () => board.position(chessGame.fen())
      });

      document.getElementById('statusBadge').innerText = 'Engine Ready';
      await loadGames();
    }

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
      if (!chessGame || chessGame.game_over()) return false;
      if ((chessGame.turn() === 'w' && piece.search(/^b/) !== -1) ||
          (chessGame.turn() === 'b' && piece.search(/^w/) !== -1)) {
        return false;
      }
    }

    async function onDrop(source, target) {
      const move = chessGame.move({ from: source, to: target, promotion: 'q' });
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

    function updateEvalBar(cp, text) {
      document.getElementById('evalScore').innerText = text || '0.0';
      const clamped = Math.max(-800, Math.min(800, cp || 0));
      const pct = 50 + (clamped / 800) * 45;
      document.getElementById('evalFill').style.height = `${pct}%`;
    }

    function syncBoardToGame(g) {
      if (!chessGame || !board) return;
      chessGame.load(g.fen);
      board.position(g.fen, false);
      document.getElementById('selectedTitle').innerText = `${g.opponent}`;
      document.getElementById('turnTag').innerText =
        chessGame.game_over() ? g.status : (chessGame.turn() === 'w' ? 'WHITE TO MOVE' : 'BLACK TO MOVE');

      updateEvalBar(g.eval_cp, g.eval_text);

      const movesStr = (g.history && g.history.length) ? g.history.join(' ') : '—';
      document.getElementById('pgnBox').innerHTML = `<span class="muted-lbl">MOVES:</span> ${movesStr}`;
      document.getElementById('fenText').innerHTML =
        `<span class="muted-lbl">LAST:</span> ${g.last_move} &nbsp;|&nbsp; <span class="muted-lbl">FEN:</span> ${g.fen}`;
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
            <span class="game-opp">${g.opponent}</span>
            <span class="game-badge">${g.eval_text || '0.0'}</span>
          </div>
          <div class="game-sub">${g.status} • ${g.last_move}</div>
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
      const bPct = Math.round(data.blunder_rate * 100);
      document.getElementById('blunderSlider').value = bPct;
      document.getElementById('blunderVal').innerText = bPct + '%';

      if (!selectedId && Object.keys(games).length > 0) {
        selectedId = Object.keys(games)[0];
      }
      renderGameList();
      if (selectedId && games[selectedId]) {
        syncBoardToGame(games[selectedId]);
      }
    }

    async function updateConfig() {
      const elo = Number(document.getElementById('eloSlider').value);
      const blunder = Number(document.getElementById('blunderSlider').value) / 100.0;
      const badge = document.getElementById('statusBadge');
      badge.innerText = 'Syncing Config...';
      await fetch('/api/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ elo: elo, blunder_rate: blunder })
      });
      badge.innerText = `Elo ${elo} • ${Math.round(blunder * 100)}% Blunder`;
    }

    async function createTestGame() {
      const id = 'match-' + Math.floor(Math.random() * 9000 + 1000);
      await fetch('/api/games', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: id, opponent: `Custom Match #${id.split('-')[1]}` })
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
        if (chessGame && chessGame.game_over() && autoPlayTimer) {
          toggleAutoPlay();
        }
      }
      document.getElementById('statusBadge').innerText = 'Engine Ready';
    }

    function toggleAutoPlay() {
      const btn = document.getElementById('autoBtn');
      if (autoPlayTimer) {
        clearInterval(autoPlayTimer);
        autoPlayTimer = null;
        btn.classList.remove('running');
        btn.innerText = '⚡ Auto-Play Bot vs Bot';
      } else {
        btn.classList.add('running');
        btn.innerText = '⏹ Stop Auto-Play';
        forceBotMove();
        autoPlayTimer = setInterval(forceBotMove, 1100);
      }
    }

    async function resetSelectedGame() {
      if (!selectedId) return;
      if (autoPlayTimer) toggleAutoPlay();
      const res = await fetch(`/api/games/${selectedId}/reset`, { method: 'POST' });
      const data = await res.json();
      if (data.game) {
        games[selectedId] = data.game;
        syncBoardToGame(data.game);
        renderGameList();
      }
    }

    bootChessGUI();
  </script>
</body>
</html>
"""

@app.route("/")
@app.route("/health")
def health_check():
    return jsonify({
        "status": "ok",
        "bot": "ThatOneBotAccount",
        "elo": bot_config["target_elo"],
        "blunder_rate": bot_config["blunder_rate"],
    }), 200

@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        if request.form.get("pin", "") == DASH_PIN:
            session["authenticated"] = True
            return redirect(url_for("dashboard"))
        error = "Invalid PIN. Try again."
    return render_template_string(LOGIN_HTML, error=error)

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/dash")
@require_pin
def dashboard():
    return render_template_string(
        DASHBOARD_HTML,
        elo=bot_config["target_elo"],
        blunder_pct=int(bot_config["blunder_rate"] * 100),
    )

@app.route("/api/games", methods=["GET"])
@require_pin
def list_games():
    return jsonify({
        "games": active_games,
        "target_elo": bot_config["target_elo"],
        "blunder_rate": bot_config["blunder_rate"],
    })

@app.route("/api/games", methods=["POST"])
@require_pin
def add_game():
    data = request.get_json(silent=True) or {}
    gid = data.get("id", f"session-{len(active_games) + 1}")
    start_fen = data.get("fen", chess.STARTING_FEN)
    active_games[gid] = {
        "id": gid,
        "opponent": data.get("opponent", "Challenger"),
        "fen": start_fen,
        "initial_fen": start_fen,
        "status": "LIVE",
        "last_move": "None",
        "history": [],
        "eval_cp": 20,
        "eval_text": "+0.2",
    }
    return jsonify({"ok": True, "game": active_games[gid]}), 201

@app.route("/api/games/<game_id>/human_move", methods=["POST"])
@require_pin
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

    apply_move_and_record(game, human_move, "human")

    board = chess.Board(game["fen"])
    if not board.is_game_over():
        bot_move, decision = choose_move(board)
        apply_move_and_record(game, bot_move, decision)

    return jsonify({"ok": True, "game": game})

@app.route("/api/games/<game_id>/move", methods=["POST"])
@require_pin
def trigger_game_move(game_id):
    game = active_games.get(game_id)
    if not game:
        return jsonify({"error": "Game not found"}), 404

    board = chess.Board(game["fen"])
    if board.is_game_over():
        game["status"] = f"DONE ({board.result()})"
        return jsonify({"ok": True, "game": game})

    move, decision = choose_move(board)
    apply_move_and_record(game, move, decision)
    return jsonify({"ok": True, "game": game})

@app.route("/api/games/<game_id>/reset", methods=["POST"])
@require_pin
def reset_game(game_id):
    game = active_games.get(game_id)
    if not game:
        return jsonify({"error": "Game not found"}), 404

    if game_id in SAMPLE_GAMES:
        template = SAMPLE_GAMES[game_id]
        active_games[game_id] = dict(template, history=list(template["history"]))
    else:
        game["fen"] = game.get("initial_fen", chess.STARTING_FEN)
        game["status"] = "LIVE"
        game["last_move"] = "None"
        game["history"] = []
        game["eval_cp"] = 20
        game["eval_text"] = "+0.2"
    return jsonify({"ok": True, "game": active_games[game_id]})

@app.route("/api/config", methods=["POST"])
@require_pin
def update_config():
    data = request.get_json(silent=True) or {}
    if "elo" in data:
        set_engine_elo(data["elo"])
    if "blunder_rate" in data:
        bot_config["blunder_rate"] = max(0.0, min(1.0, float(data["blunder_rate"])))
    return jsonify({
        "ok": True,
        "target_elo": bot_config["target_elo"],
        "blunder_rate": bot_config["blunder_rate"],
    })

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

