import base64
import json
import os
import queue
import random
import threading
import time
from functools import wraps

import chess
import chess.engine
from flask import Flask, Response, jsonify, redirect, render_template_string, request, session, url_for
from playwright.sync_api import sync_playwright

# Initialize Flask application and security/environment configuration
app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "thatonebot-secret-session-key-change-me")
DASH_PIN = os.environ.get("DASH_PIN", "1234")
STOCKFISH_PATH = os.environ.get("STOCKFISH_PATH", "/usr/games/stockfish")
CHESSCOM_SESSION_B64 = os.environ.get("CHESSCOM_SESSION_B64", "")
UNRATED_ONLY = os.environ.get("UNRATED_ONLY", "true").lower() == "true"

# Thread-safe synchronization locks and command queues
engine_lock = threading.Lock()
browser_cmd_queue: queue.Queue = queue.Queue()
latest_screenshot = {"bytes": b"", "ts": 0.0, "url": "about:blank"}
screenshot_lock = threading.Lock()
frame_updated_event = threading.Event()

# Live runtime configuration (editable from /dash)
bot_config = {
    "target_elo": 1500,
    "blunder_rate": 0.12,
    "unrated_only": UNRATED_ONLY,
    "auto_accept": True,
    "manual_control": False,  # When True, pauses automated moves so you can solve CAPTCHAs cleanly
    "browser_enabled": False,  # On-demand Chromium toggle to stay under 512MB RAM
}

# Telemetry status shared between Playwright worker and /dash UI
worker_status = {
    "state": "STANDBY",
    "detail": "Browser stopped (Click 'Start Browser' on /dash to save RAM)",
    "current_game_id": None,
    "games_played": 0,
    "exported_session_b64": "",
}

# Pre-loaded sample positions for testing Elo and blunder behavior in /dash
SAMPLE_GAMES = {
    "demo-sicilian": {
        "id": "demo-sicilian",
        "opponent": "Demo • Sicilian Najdorf",
        "fen": "rnbqkb1r/1p2pppp/p2p1n2/8/3NP3/2N5/PPP2PPP/R1BQKB1R w KQkq - 0 6",
        "status": "SANDBOX",
        "last_move": "5...a6 (Book)",
        "history": ["1. e4", "c5", "2. Nf3", "d6", "3. d4", "cxd4", "4. Nxd4", "Nf6", "5. Nc3", "a6"],
        "eval_cp": 35,
        "eval_text": "+0.4",
    },
    "demo-standard": {
        "id": "demo-standard",
        "opponent": "Sandbox • Test Board",
        "fen": chess.STARTING_FEN,
        "status": "SANDBOX",
        "last_move": "Ready",
        "history": [],
        "eval_cp": 20,
        "eval_text": "+0.2",
    },
}

active_games = {k: dict(v, history=list(v["history"])) for k, v in SAMPLE_GAMES.items()}

# Boot Stockfish UCI chess engine with a compact 16MB hash to conserve Render RAM
engine = chess.engine.SimpleEngine.popen_uci(STOCKFISH_PATH)
engine.configure({
    "Hash": 16,
    "Threads": 1,
    "UCI_LimitStrength": True,
    "UCI_Elo": 1500,
})


def require_pin(fn):
    """Decorator enforcing PIN authentication on dashboard and API routes."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("authenticated"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Unauthorized"}), 401
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper


def set_engine_elo(elo: int) -> int:
    """Updates target Elo and configures Stockfish's UCI_Elo limit."""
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
    """Returns centipawn evaluation and formatted score text from White's perspective."""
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
    """Selects a move at target Elo with occasional human-like blunders."""
    legal_moves = list(board.legal_moves)
    if len(legal_moves) == 1:
        return legal_moves[0], "forced"

    elo = bot_config["target_elo"]

    # 1. Occasional realistic blunder (picks from weaker MultiPV candidate lines)
    if random.random() < bot_config["blunder_rate"]:
        with engine_lock:
            lines = engine.analyse(
                board,
                chess.engine.Limit(time=0.06),
                multipv=min(6, len(legal_moves)),
            )
        candidates = [entry["pv"][0] for entry in lines if entry.get("pv")]
        if len(candidates) >= 3:
            slip_pool = candidates[len(candidates) // 2 :]
            return random.choice(slip_pool), "BLUNDER"
        return random.choice(legal_moves), "BLUNDER"

    # 2. Sub-1320 Elo scaling (below Stockfish's native UCI_Elo floor)
    if elo < 1320:
        weakness = 0.85 - ((elo - 100) / (1320 - 100)) * 0.75
        if random.random() < weakness:
            with engine_lock:
                lines = engine.analyse(
                    board,
                    chess.engine.Limit(time=0.05),
                    multipv=min(5, len(legal_moves)),
                )
            candidates = [entry["pv"][0] for entry in lines if entry.get("pv")]
            if candidates:
                return random.choice(candidates[1:] or candidates), f"soft_{elo}"
            return random.choice(legal_moves), f"rand_{elo}"

    # 3. Standard target-Elo Stockfish move
    with engine_lock:
        result = engine.play(board, chess.engine.Limit(time=0.08))
    return result.move, f"sf_{elo}"


def apply_move_and_record(game: dict, move: chess.Move, tag: str):
    """Pushes a chosen move onto a game record, updates history, and refreshes evaluation."""
    board = chess.Board(game["fen"])
    move_num = board.fullmove_number
    is_white = board.turn == chess.WHITE
    san = board.san(move)
    board.push(move)

    prefix = f"{move_num}. " if is_white else (f"{move_num}... " if not game["history"] else "")
    marker = " ??" if tag == "BLUNDER" else ""
    game["history"].append(f"{prefix}{san}{marker}")
    game["fen"] = board.fen()
    game["last_move"] = f"{san}{marker} [{tag}]"

    cp, label = evaluate_position(board)
    game["eval_cp"] = cp
    game["eval_text"] = label

    if board.is_game_over():
        game["status"] = f"DONE ({board.result()})"


# --- LOW-MEMORY INTERACTIVE PLAYWRIGHT BROWSER WORKER ---

def load_session_data():
    """Decodes CHESSCOM_SESSION_B64 into cookies or Playwright storage state."""
    if not CHESSCOM_SESSION_B64:
        return None

    try:
        decoded = base64.b64decode(CHESSCOM_SESSION_B64).decode("utf-8")
        data = json.loads(decoded)
    except Exception:
        return None

    # Accept a raw cookies array or a full Playwright storage-state object.
    if isinstance(data, list) and all(isinstance(cookie, dict) for cookie in data):
        return data
    if (
        isinstance(data, dict)
        and isinstance(data.get("cookies"), list)
        and isinstance(data.get("origins", []), list)
    ): 
        return data
    return None


def parse_dom_board(page) -> tuple[chess.Board | None, chess.Color]:
    """Reads Chess.com <wc-chess-board> / <chess-board> DOM classes into a python-chess Board."""
    data = page.evaluate("""() => {
        const boardEl = document.querySelector('wc-chess-board, chess-board');
        if (!boardEl) return null;
        const flipped = boardEl.classList.contains('flipped');
        const pieces = Array.from(boardEl.querySelectorAll('.piece')).map(el => el.className);
        return { flipped, pieces };
    }""")
    if not data or not data["pieces"]:
        return None, chess.WHITE

    bot_color = chess.BLACK if data["flipped"] else chess.WHITE
    board = chess.Board.empty()
    piece_map = {
        "p": chess.PAWN, "n": chess.KNIGHT, "b": chess.BISHOP,
        "r": chess.ROOK, "q": chess.QUEEN, "k": chess.KING,
    }

    for cls in data["pieces"]:
        tokens = cls.split()
        p_tok = next((t for t in tokens if len(t) == 2 and t[0] in ("w", "b") and t[1] in piece_map), None)
        s_tok = next((t for t in tokens if t.startswith("square-") and len(t) == 9), None)
        if p_tok and s_tok:
            color = chess.WHITE if p_tok[0] == "w" else chess.BLACK
            ptype = piece_map[p_tok[1]]
            file_idx = int(s_tok[7]) - 1
            rank_idx = int(s_tok[8]) - 1
            if 0 <= file_idx <= 7 and 0 <= rank_idx <= 7:
                board.set_piece_at(chess.square(file_idx, rank_idx), chess.Piece(ptype, color))

    board.turn = bot_color
    return board, bot_color


def execute_dom_move(page, move: chess.Move):
    """Translates a python-chess move into screen coordinates and clicks source & target squares."""
    def sq_to_xy(sq: int):
        f = chess.square_file(sq) + 1
        r = chess.square_rank(sq) + 1
        return page.evaluate(f"""() => {{
            const boardEl = document.querySelector('wc-chess-board, chess-board');
            const rect = boardEl.getBoundingClientRect();
            const flipped = boardEl.classList.contains('flipped');
            const col = flipped ? (8 - {f}) : ({f} - 1);
            const row = flipped ? ({r} - 1) : (8 - {r});
            const sqSize = rect.width / 8;
            return {{
                x: rect.left + (col + 0.5) * sqSize,
                y: rect.top + (row + 0.5) * sqSize
            }};
        }}""")

    src = sq_to_xy(move.from_square)
    dst = sq_to_xy(move.to_square)
    page.mouse.click(src["x"], src["y"])
    time.sleep(0.14)
    page.mouse.click(dst["x"], dst["y"])

    if move.promotion:
        time.sleep(0.25)
        promo_char = chess.piece_symbol(move.promotion).lower()
        promo_btn = page.locator(f".promotion-piece.{promo_char}, [data-piece='{promo_char}']").first
        if promo_btn.count() > 0:
            promo_btn.click()


def capture_viewport(page):
    """Captures a compressed JPEG snapshot of the 960x640 Chromium viewport and signals waiting clients."""
    try:
        jpg = page.screenshot(type="jpeg", quality=52)
        with screenshot_lock:
            latest_screenshot["bytes"] = jpg
            latest_screenshot["ts"] = time.time()
            latest_screenshot["url"] = page.url
        frame_updated_event.set()
    except Exception:
        pass


def process_manual_commands(page, context) -> bool:
    """Executes user clicks, typing, scrolling, keys, navigation, or session exports from /dash."""
    handled_any = False
    while not browser_cmd_queue.empty():
        cmd = browser_cmd_queue.get_nowait()
        action = cmd.get("action")
        handled_any = True
        try:
            if action == "click":
                x = float(cmd["x"])
                y = float(cmd["y"])
                page.mouse.move(x, y, steps=5)
                time.sleep(0.05)
                page.mouse.down()
                time.sleep(0.06)
                page.mouse.up()
            elif action == "scroll":
                dy = int(cmd.get("dy", 260))
                page.mouse.wheel(0, dy)
            elif action == "type":
                text = cmd.get("text", "")
                if text:
                    page.keyboard.type(text, delay=25)
                if cmd.get("enter"):
                    page.keyboard.press("Enter")
            elif action == "key":
                page.keyboard.press(cmd.get("key", "Enter"))
            elif action == "goto":
                url = cmd.get("url", "").strip()
                if url:
                    if not url.startswith("http"):
                        url = "https://" + url
                    page.goto(url, wait_until="domcontentloaded", timeout=15000)
            elif action == "export_session":
                tmp_path = "/tmp/exported_state.json"
                context.storage_state(path=tmp_path)
                with open(tmp_path, "rb") as f:
                    worker_status["exported_session_b64"] = base64.b64encode(f.read()).decode("utf-8")
        except Exception as exc:
            worker_status["detail"] = f"Remote action note: {str(exc)[:70]}"

    if handled_any:
        time.sleep(0.12)
        capture_viewport(page)
    return handled_any


def run_browser_session():
    """Runs a single low-memory Chromium session while bot_config['browser_enabled'] is True."""
    session_data = load_session_data()
    worker_status["state"] = "BOOTING"
    worker_status["detail"] = "Launching low-RAM Chromium instance..."
    session_loaded = False

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-software-rasterizer",
                "--disable-extensions",
                "--disable-background-networking",
                "--disable-default-apps",
                "--disable-sync",
                "--metrics-recording-only",
                "--mute-audio",
                "--no-first-run",
                "--renderer-process-limit=1",
                "--js-flags=--max-old-space-size=192",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        try:
            ctx_kwargs = {
                "viewport": {"width": 960, "height": 640},
                "device_scale_factor": 1,
                "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            }
            if isinstance(session_data, dict):
                ctx_kwargs["storage_state"] = session_data

            context = browser.new_context(**ctx_kwargs)
            if isinstance(session_data, dict):
                session_loaded = True
            elif isinstance(session_data, list) and session_data:
                try:
                    context.add_cookies(session_data)
                    session_loaded = True
                    worker_status["detail"] = "Chess.com cookies loaded"
                except Exception as exc:
                    worker_status["detail"] = f"Cookie load failed: {str(exc)[:70]}"

            page = context.new_page()

            # Block heavy media/fonts to prevent Render 512MB OOM crashes
            page.route(
                "**/*",
                lambda route: route.abort()
                if route.request.resource_type in ("media", "font")
                else route.continue_(),
            )

            start_url = (
                "https://www.chess.com/play/online"
                if session_loaded
                else "https://www.chess.com/login"
            )
            page.goto(start_url, wait_until="domcontentloaded", timeout=25000)
            worker_status["state"] = "ONLINE"
            worker_status["detail"] = "Browser ready (Click preview below to interact)"
            capture_viewport(page)

            last_capture = 0.0
            while bot_config["browser_enabled"]:
                did_cmd = process_manual_commands(page, context)

                now = time.time()
                if did_cmd:
                    last_capture = now
                elif now - last_capture >= 1.1:
                    capture_viewport(page)
                    last_capture = now

                if bot_config["manual_control"]:
                    worker_status["state"] = "MANUAL"
                    worker_status["detail"] = "Manual Remote Control active (Bot moves paused)"
                    time.sleep(0.12)
                    continue

                if bot_config["auto_accept"]:
                    accept_btn = page.locator("button:has-text('Accept')").first
                    if accept_btn.is_visible():
                        modal_loc = page.locator(".challenge-modal, .incoming-challenge, [class*='challenge']").first
                        modal_text = modal_loc.inner_text() if modal_loc.count() > 0 else ""
                        if bot_config["unrated_only"] and "Rated" in modal_text and "Unrated" not in modal_text:
                            decline_btn = page.locator("button:has-text('Decline')").first
                            if decline_btn.is_visible():
                                decline_btn.click()
                                worker_status["detail"] = "Declined rated challenge (Unrated-only guardrail)"
                        else:
                            accept_btn.click()
                            worker_status["detail"] = "Accepted challenge, entering game..."
                            time.sleep(1.2)

                if "/game/live/" in page.url:
                    game_id = page.url.split("/game/live/")[-1].split("?")[0]
                    worker_status["state"] = "IN_GAME"
                    worker_status["current_game_id"] = game_id
                    worker_status["detail"] = f"Playing live game #{game_id}"

                    board, _ = parse_dom_board(page)
                    if board and len(board.piece_map()) > 2:
                        if game_id not in active_games:
                            active_games[game_id] = {
                                "id": game_id,
                                "opponent": f"Chess.com • #{game_id}",
                                "fen": board.fen(),
                                "status": "LIVE",
                                "last_move": "Synced",
                                "history": [],
                                "eval_cp": 0,
                                "eval_text": "0.0",
                            }

                        is_my_turn = page.evaluate("""() => {
                            const bottomClock = document.querySelector('.board-player-bottom .clock-component, .player-bottom .clock-component');
                            return bottomClock ? bottomClock.classList.contains('clock-player-turn') : false;
                        }""")

                        if is_my_turn and not board.is_game_over():
                            time.sleep(random.uniform(0.6, 1.5))
                            move, tag = choose_move(board)
                            execute_dom_move(page, move)
                            active_games[game_id]["fen"] = board.fen()
                            apply_move_and_record(active_games[game_id], move, tag)
                else:
                    if worker_status["state"] == "IN_GAME":
                        worker_status["games_played"] += 1
                    worker_status["state"] = "ONLINE"
                    worker_status["current_game_id"] = None
                    worker_status["detail"] = "Listening on Chess.com (Click preview to interact)"

                time.sleep(0.2)
        finally:
            try:
                browser.close()
            except Exception:
                pass
            with screenshot_lock:
                latest_screenshot["bytes"] = b""
                latest_screenshot["url"] = "about:blank"


def chesscom_worker():
    """Supervisor loop starting or stopping Chromium on demand without crashing Flask."""
    while True:
        if not bot_config["browser_enabled"]:
            worker_status["state"] = "STANDBY"
            worker_status["current_game_id"] = None
            worker_status["detail"] = "Browser stopped (Click 'Start Browser' to launch)"
            time.sleep(0.6)
            continue

        try:
            run_browser_session()
        except Exception as exc:
            worker_status["state"] = "RECOVERING"
            worker_status["detail"] = f"Browser restarted after error: {str(exc)[:75]}"
            time.sleep(2.5)


# --- WEB ROUTES & REDESIGNED DASHBOARD ---

LOGIN_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>ThatOneBotAccount • Unlock</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 20px;
      font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: radial-gradient(circle at top, #18181b 0%, #09090b 65%);
      color: #f4f4f5;
    }
    .card {
      width: 100%; max-width: 360px; background: rgba(24, 24, 27, 0.85);
      border: 1px solid #27272a; border-radius: 14px; padding: 28px;
      box-shadow: 0 24px 60px rgba(0,0,0,0.6);
    }
    .badge {
      display: inline-flex; align-items: center; gap: 8px; font-size: 0.78rem;
      font-weight: 600; color: #34d399; background: rgba(16,185,129,0.12);
      border: 1px solid rgba(16,185,129,0.25); padding: 4px 10px; border-radius: 999px;
      margin-bottom: 14px;
    }
    h1 { font-size: 1.2rem; margin: 0 0 6px; }
    p { font-size: 0.85rem; color: #a1a1aa; margin: 0 0 20px; }
    input {
      width: 100%; background: #09090b; border: 1px solid #3f3f46; border-radius: 8px;
      padding: 12px; color: #fff; font-size: 1.15rem; letter-spacing: 0.3em;
      text-align: center; outline: none; margin-bottom: 14px;
    }
    input:focus { border-color: #34d399; }
    button {
      width: 100%; background: #10b981; color: #052e16; border: none; border-radius: 8px;
      padding: 11px; font-weight: 700; font-size: 0.9rem; cursor: pointer;
    }
    .err {
      background: rgba(239,68,68,0.15); border: 1px solid rgba(239,68,68,0.35);
      color: #fca5a5; font-size: 0.8rem; padding: 8px; border-radius: 8px;
      margin-bottom: 12px; text-align: center;
    }
  </style>
</head>
<body>
  <form class="card" method="POST" action="/login">
    <div class="badge">♞ THATONEBOTACCOUNT</div>
    <h1>Bot Control Plane</h1>
    <p>Enter your dashboard PIN to manage engine strength, blunders, and the live browser.</p>
    {% if error %}<div class="err">{{ error }}</div>{% endif %}
    <input type="password" name="pin" placeholder="••••" autofocus required />
    <button type="submit">Unlock Control Plane</button>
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
  <title>ThatOneBotAccount • Live Command</title>
  <style>
    :root {
      --bg: #09090b;
      --panel: #121215;
      --panel-2: #18181c;
      --border: #27272a;
      --text: #f4f4f5;
      --muted: #a1a1aa;
      --accent: #10b981;
      --warn: #f59e0b;
      --danger: #ef4444;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; background: var(--bg); color: var(--text);
      font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    header {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 12px; padding: 14px 24px; border-bottom: 1px solid var(--border);
      background: var(--panel);
    }
    .brand { display: flex; align-items: center; gap: 12px; }
    .brand-icon {
      width: 34px; height: 34px; border-radius: 8px; background: var(--accent);
      color: #052e16; display: grid; place-items: center; font-weight: 800; font-size: 1.1rem;
    }
    .pill {
      display: inline-flex; align-items: center; gap: 8px; padding: 6px 12px;
      border-radius: 999px; font-size: 0.78rem; font-weight: 600;
      background: var(--panel-2); border: 1px solid var(--border);
    }
    .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--accent); }
    .dot.manual { background: var(--warn); }
    .layout {
      max-width: 1320px; margin: 20px auto; padding: 0 20px;
      display: grid; grid-template-columns: 350px 1fr; gap: 20px;
    }
    @media (max-width: 960px) { .layout { grid-template-columns: 1fr; } }
    .stack { display: flex; flex-direction: column; gap: 20px; }
    .card {
      background: var(--panel); border: 1px solid var(--border);
      border-radius: 12px; padding: 18px;
    }
    h2 {
      font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.08em;
      color: var(--muted); margin: 0 0 14px; display: flex; justify-content: space-between; align-items: center;
    }
    .control-group { margin-bottom: 16px; }
    .control-header {
      display: flex; justify-content: space-between; font-size: 0.86rem;
      margin-bottom: 6px; font-weight: 500;
    }
    .val-tag { color: var(--accent); font-family: monospace; font-weight: 700; }
    input[type="range"] { width: 100%; accent-color: var(--accent); cursor: pointer; }
    .toggle-row {
      display: flex; align-items: center; justify-content: space-between;
      padding: 9px 12px; background: var(--panel-2); border-radius: 8px;
      border: 1px solid var(--border); margin-bottom: 8px; font-size: 0.84rem;
    }
    .btn {
      width: 100%; padding: 9px 12px; border-radius: 8px; border: none;
      font-weight: 600; font-size: 0.83rem; cursor: pointer; margin-top: 6px;
    }
    .btn-primary { background: var(--accent); color: #052e16; }
    .btn-danger { background: rgba(239, 68, 68, 0.18); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.4); }
    .btn-secondary { background: var(--panel-2); color: var(--text); border: 1px solid var(--border); }
    .btn-secondary:hover { border-color: #52525b; }
    .btn-inline { width: auto; margin-top: 0; padding: 7px 11px; font-size: 0.8rem; }

    /* Interactive Browser Viewport */
    .browser-toolbar {
      display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; align-items: center;
    }
    .text-input {
      flex: 1; min-width: 160px; background: #09090b; border: 1px solid var(--border);
      color: var(--text); border-radius: 8px; padding: 7px 10px; font-size: 0.82rem;
    }
    .viewport-frame {
      position: relative; width: 100%; min-height: 300px; background: #09090b;
      border: 2px solid var(--border); border-radius: 8px; overflow: hidden; cursor: crosshair;
      display: grid; place-items: center; outline: none;
    }
    .viewport-frame:focus {
      border-color: var(--accent);
      box-shadow: 0 0 0 2px rgba(16, 185, 129, 0.25);
    }
    .viewport-frame img {
      display: block; width: 100%; height: auto; user-select: none; pointer-events: none;
    }
    .viewport-placeholder {
      color: var(--muted); font-size: 0.85rem; text-align: center; padding: 40px 20px;
    }
    .click-ripple {
      position: absolute; width: 18px; height: 18px; border-radius: 50%;
      border: 2px solid #10b981; background: rgba(16,185,129,0.35);
      transform: translate(-50%, -50%); pointer-events: none;
      animation: fadeRipple 0.55s ease-out forwards;
    }
    @keyframes fadeRipple {
      from { opacity: 1; transform: translate(-50%, -50%) scale(0.6); }
      to { opacity: 0; transform: translate(-50%, -50%) scale(1.8); }
    }

    /* Board & Telemetry */
    .board-wrap { display: flex; flex-wrap: wrap; gap: 18px; align-items: flex-start; }
    .chessboard {
      width: 280px; height: 280px; display: grid; grid-template-columns: repeat(8, 1fr);
      border: 2px solid var(--border); border-radius: 8px; overflow: hidden; flex-shrink: 0;
    }
    .sq { display: grid; place-items: center; font-size: 1.4rem; user-select: none; line-height: 1; }
    .sq.light { background: #d6d3d1; color: #18181b; }
    .sq.dark { background: #57534e; color: #18181b; }
    .telemetry { flex: 1; min-width: 220px; }
    .stat-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 10px; }
    .stat-box {
      background: var(--panel-2); border: 1px solid var(--border);
      border-radius: 8px; padding: 8px 10px;
    }
    .stat-label { font-size: 0.7rem; color: var(--muted); text-transform: uppercase; }
    .stat-val { font-size: 0.92rem; font-weight: 700; margin-top: 2px; font-family: monospace; }
    .moves-box {
      background: #09090b; border: 1px solid var(--border); border-radius: 8px;
      padding: 10px; height: 125px; overflow-y: auto; font-family: monospace;
      font-size: 0.8rem; line-height: 1.55; color: #d4d4d8;
    }
    .blunder-hit { color: #fbbf24; font-weight: 700; }
    select, textarea {
      width: 100%; background: var(--panel-2); color: var(--text);
      border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px;
      font-size: 0.82rem;
    }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <div class="brand-icon">♞</div>
      <div>
        <div style="font-weight:700;font-size:0.96rem;">ThatOneBotAccount</div>
        <div style="font-size:0.75rem;color:var(--muted);" id="worker-detail">Syncing status...</div>
      </div>
    </div>
    <div style="display:flex;align-items:center;gap:10px;">
      <div class="pill">
        <span class="dot" id="worker-dot"></span>
        <span id="worker-state">LOADING</span>
      </div>
      <a href="/logout" style="color:var(--muted);font-size:0.8rem;text-decoration:none;">Lock</a>
    </div>
  </header>

  <main class="layout">
    <div class="stack">
      <section class="card">
        <h2>Browser Power & Session</h2>
        <div style="display:flex;gap:8px;margin-bottom:10px;">
          <button class="btn btn-primary" style="margin-top:0;" onclick="toggleBrowser(true)">Start Browser</button>
          <button class="btn btn-danger" style="margin-top:0;" onclick="toggleBrowser(false)">Stop Browser</button>
        </div>
        <div class="toggle-row" style="border-color: rgba(245, 158, 11, 0.4);">
          <span><strong>Manual Mode</strong> (Pause bot for CAPTCHA)</span>
          <input type="checkbox" id="manual-toggle" onchange="saveConfig()" />
        </div>
        <button class="btn btn-secondary" onclick="exportSession()">Export Session Cookie (Base64)</button>
        <textarea id="session-out" rows="2" placeholder="Click 'Export Session Cookie' after logging in to copy CHESSCOM_SESSION_B64..." style="margin-top:8px;font-family:monospace;font-size:0.72rem;" readonly></textarea>
      </section>

      <section class="card">
        <h2>Engine & Humanizer</h2>
        <div class="control-group">
          <div class="control-header">
            <span>Target Elo</span>
            <span class="val-tag" id="elo-val">1500</span>
          </div>
          <input type="range" id="elo-slider" min="100" max="3000" step="25" value="1500" />
        </div>

        <div class="control-group">
          <div class="control-header">
            <span>Occasional Blunder Rate</span>
            <span class="val-tag" id="blunder-val">12%</span>
          </div>
          <input type="range" id="blunder-slider" min="0" max="50" step="1" value="12" />
        </div>

        <div class="toggle-row">
          <span>Unrated Challenges Only</span>
          <input type="checkbox" id="unrated-toggle" checked />
        </div>

        <div class="toggle-row">
          <span>Auto-Accept Challenges</span>
          <input type="checkbox" id="accept-toggle" checked />
        </div>

        <button class="btn btn-primary" onclick="saveConfig()">Apply Live Settings</button>
      </section>

      <section class="card">
        <h2>Sandbox & Move Log</h2>
        <select id="game-select" onchange="refreshState()" style="margin-bottom:12px;"></select>
        <div class="board-wrap">
          <div class="chessboard" id="board"></div>
          <div class="telemetry">
            <div class="stat-grid">
              <div class="stat-box">
                <div class="stat-label">Eval</div>
                <div class="stat-val" id="eval-text">+0.2</div>
              </div>
              <div class="stat-box">
                <div class="stat-label">Last Move</div>
                <div class="stat-val" id="last-move" style="font-size:0.8rem;">Ready</div>
              </div>
            </div>
            <div class="moves-box" id="move-log"></div>
          </div>
        </div>
        <div style="display:flex;gap:8px;margin-top:10px;">
          <button class="btn btn-secondary" onclick="stepSandbox()">Test Move</button>
          <button class="btn btn-secondary" onclick="resetSandbox()">Reset</button>
        </div>
      </section>
    </div>

    <section class="card">
      <h2>
        <span>Interactive Chromium Preview (Click & Type Directly)</span>
        <span id="browser-url" style="font-family:monospace;font-size:0.72rem;color:#34d399;text-transform:none;"></span>
      </h2>

      <div class="browser-toolbar">
        <input type="text" id="nav-url" class="text-input" placeholder="https://www.chess.com/play/online" onkeydown="if(event.key==='Enter') browserGoto()" />
        <button class="btn btn-secondary btn-inline" onclick="browserGoto()">Go</button>
        <button class="btn btn-secondary btn-inline" onclick="browserGoto('https://www.chess.com/login')">Login</button>
        <button class="btn btn-secondary btn-inline" onclick="browserGoto('https://www.chess.com/play/online')">Lobby</button>
        <button class="btn btn-secondary btn-inline" onclick="browserScroll(-280)" title="Scroll Up">↑ Scroll</button>
        <button class="btn btn-secondary btn-inline" onclick="browserScroll(280)" title="Scroll Down">↓ Scroll</button>
      </div>

      <div class="browser-toolbar">
        <input type="text" id="type-input" class="text-input" placeholder="Type text into focused input (or click preview & type directly)..." onkeydown="if(event.key==='Enter') browserType(true)" />
        <button class="btn btn-primary btn-inline" onclick="browserType(false)">Type</button>
        <button class="btn btn-secondary btn-inline" onclick="browserType(true)">Enter</button>
        <button class="btn btn-secondary btn-inline" onclick="browserKey('Backspace')">⌫</button>
        <button class="btn btn-secondary btn-inline" onclick="browserKey('Tab')">Tab</button>
        <button class="btn btn-secondary btn-inline" onclick="browserKey('Escape')">Esc</button>
      </div>

      <div class="viewport-frame" id="viewport-frame" tabindex="0" onclick="handleViewportClick(event)" onwheel="handleViewportWheel(event)" onkeydown="handleViewportKeydown(event)">
        <div class="viewport-placeholder" id="viewport-placeholder">Browser is in Standby mode. Click <strong>Start Browser</strong> on the left to launch Chromium.</div>
        <img id="browser-screen" style="display:none;" alt="Live Browser Stream" />
      </div>
      <div style="font-size:0.74rem;color:var(--muted);margin-top:8px;">
        Tip: Click inside the preview frame (green outline) to type directly with your keyboard or scroll with your mouse wheel.
      </div>
    </section>
  </main>

  <script>
    const PIECES = {
      P: "♙", N: "♘", B: "♗", R: "♖", Q: "♕", K: "♔",
      p: "♟", n: "♞", b: "♝", r: "♜", q: "♛", k: "♚"
    };

    let browserRunning = false;
    let screenLoading = false;
    const eloSlider = document.getElementById("elo-slider");
    const blunderSlider = document.getElementById("blunder-slider");
    eloSlider.oninput = () => document.getElementById("elo-val").textContent = eloSlider.value;
    blunderSlider.oninput = () => document.getElementById("blunder-val").textContent = blunderSlider.value + "%";

    async function sendBrowserCmd(payload) {
      if (!browserRunning) return;
      await fetch("/api/browser/action", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      refreshScreen();
    }

    async function toggleBrowser(enabled) {
      await fetch("/api/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ browser_enabled: enabled })
      });
      refreshState();
    }

    // Translates clicks to 960x640 Playwright viewport coordinates
    async function handleViewportClick(e) {
      const frame = document.getElementById("viewport-frame");
      frame.focus();
      if (!browserRunning) return;
      const rect = frame.getBoundingClientRect();
      const relX = (e.clientX - rect.left) / rect.width;
      const relY = (e.clientY - rect.top) / rect.height;
      const targetX = Math.round(relX * 960);
      const targetY = Math.round(relY * 640);

      const ripple = document.createElement("div");
      ripple.className = "click-ripple";
      ripple.style.left = (e.clientX - rect.left) + "px";
      ripple.style.top = (e.clientY - rect.top) + "px";
      frame.appendChild(ripple);
      setTimeout(() => ripple.remove(), 550);

      await sendBrowserCmd({ action: "click", x: targetX, y: targetY });
    }

    let wheelTimer = null;
    function handleViewportWheel(e) {
      if (!browserRunning) return;
      e.preventDefault();
      clearTimeout(wheelTimer);
      wheelTimer = setTimeout(() => {
        sendBrowserCmd({ action: "scroll", dy: Math.round(e.deltaY) });
      }, 80);
    }

    // Direct keyboard forwarding when viewport frame is focused
    function handleViewportKeydown(e) {
      if (!browserRunning) return;
      const special = ["Backspace", "Tab", "Enter", "Escape", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Delete"];
      if (special.includes(e.key)) {
        e.preventDefault();
        sendBrowserCmd({ action: "key", key: e.key });
      } else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey) {
        e.preventDefault();
        sendBrowserCmd({ action: "type", text: e.key, enter: false });
      }
    }

    async function browserScroll(dy) {
      await sendBrowserCmd({ action: "scroll", dy });
    }

    async function browserKey(key) {
      await sendBrowserCmd({ action: "key", key });
    }

    async function browserType(pressEnter) {
      const box = document.getElementById("type-input");
      const text = box.value;
      box.value = "";
      await sendBrowserCmd({ action: "type", text, enter: pressEnter });
    }

    async function browserGoto(presetUrl) {
      const url = presetUrl || document.getElementById("nav-url").value;
      if (!url) return;
      await sendBrowserCmd({ action: "goto", url });
    }

    async function exportSession() {
      await sendBrowserCmd({ action: "export_session" });
      setTimeout(refreshState, 500);
    }

    function refreshScreen() {
      if (!browserRunning || screenLoading) return;
      screenLoading = true;
      const img = document.getElementById("browser-screen");
      const placeholder = document.getElementById("viewport-placeholder");
      const nextImg = new Image();
      nextImg.onload = () => {
        img.src = nextImg.src;
        img.style.display = "block";
        placeholder.style.display = "none";
        screenLoading = false;
      };
      nextImg.onerror = () => { screenLoading = false; };
      nextImg.src = "/api/browser/screen?t=" + Date.now();
    }

    function renderBoard(fen) {
      const boardEl = document.getElementById("board");
      boardEl.innerHTML = "";
      const rows = fen.split(" ")[0].split("/");
      for (let r = 0; r < 8; r++) {
        let col = 0;
        for (const ch of rows[r]) {
          if (/\\d/.test(ch)) {
            const empty = parseInt(ch, 10);
            for (let i = 0; i < empty; i++) addSquare(boardEl, r, col++, "");
          } else {
            addSquare(boardEl, r, col++, PIECES[ch] || "");
          }
        }
      }
    }

    function addSquare(parent, r, c, symbol) {
      const sq = document.createElement("div");
      sq.className = "sq " + ((r + c) % 2 === 0 ? "light" : "dark");
      sq.textContent = symbol;
      parent.appendChild(sq);
    }

    async function saveConfig() {
      await fetch("/api/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          target_elo: parseInt(eloSlider.value, 10),
          blunder_rate: parseInt(blunderSlider.value, 10) / 100,
          unrated_only: document.getElementById("unrated-toggle").checked,
          auto_accept: document.getElementById("accept-toggle").checked,
          manual_control: document.getElementById("manual-toggle").checked,
        browser_engine: document.getElementById("browser-engine").value
        })
      });
      refreshState();
    }

    async function stepSandbox() {
      const id = document.getElementById("game-select").value;
      await fetch(`/api/games/${id}/step`, { method: "POST" });
      refreshState();
    }

    async function resetSandbox() {
      const id = document.getElementById("game-select").value;
      await fetch(`/api/games/${id}/reset`, { method: "POST" });
      refreshState();
    }

    let initializedControls = false;

    async function refreshState() {
      try {
        const res = await fetch("/api/state");
        if (!res.ok) return;
        const data = await res.json();

        browserRunning = Boolean(data.config.browser_enabled);
        if (!browserRunning) {
          document.getElementById("browser-screen").style.display = "none";
          document.getElementById("viewport-placeholder").style.display = "block";
        }

        document.getElementById("worker-state").textContent = data.worker.state;
        document.getElementById("worker-detail").textContent = data.worker.detail;
        document.getElementById("browser-url").textContent = data.browser_url || "";
        if (data.worker.exported_session_b64) {
          document.getElementById("session-out").value = data.worker.exported_session_b64;
        }

        const dot = document.getElementById("worker-dot");
        dot.className = "dot" + (data.worker.state === "MANUAL" || data.worker.state === "STANDBY" ? " manual" : "");

        if (!initializedControls) {
          eloSlider.value = data.config.target_elo;
          document.getElementById("elo-val").textContent = data.config.target_elo;
          const pct = Math.round(data.config.blunder_rate * 100);
          blunderSlider.value = pct;
          document.getElementById("blunder-val").textContent = pct + "%";
          document.getElementById("unrated-toggle").checked = data.config.unrated_only;
          document.getElementById("accept-toggle").checked = data.config.auto_accept;
          document.getElementById("manual-toggle").checked = data.config.manual_control;
          initializedControls = true;
        }

        const sel = document.getElementById("game-select");
        const prev = sel.value;
        const ids = Object.keys(data.games);
        sel.innerHTML = ids.map(id => `<option value="${id}">${data.games[id].opponent} (${data.games[id].status})</option>`).join("");
        if (prev && data.games[prev]) sel.value = prev;
        else if (data.worker.current_game_id && data.games[data.worker.current_game_id]) sel.value = data.worker.current_game_id;

        const g = data.games[sel.value] || Object.values(data.games)[0];
        if (g) {
          renderBoard(g.fen);
          document.getElementById("eval-text").textContent = g.eval_text;
          document.getElementById("last-move").textContent = g.last_move;
          document.getElementById("move-log").innerHTML = g.history.map(m =>
            m.includes("??") ? `<span class="blunder-hit">${m}</span>` : m
          ).join(" ");
        }
      } catch (e) {}
    }

    refreshState();
    setInterval(refreshState, 2500);
    setInterval(refreshScreen, 1200);
  </script>
</body>
</html>
"""


@app.route("/")
def index():
    return redirect(url_for("dashboard"))


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        if request.form.get("pin", "") == DASH_PIN:
            session["authenticated"] = True
            return redirect(url_for("dashboard"))
        error = "Invalid PIN"
    return render_template_string(LOGIN_HTML, error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/dash")
@require_pin
def dashboard():
    return render_template_string(DASHBOARD_HTML)


@app.route("/api/browser/screen")
@require_pin
def api_browser_screen():
    with screenshot_lock:
        img = latest_screenshot["bytes"]
    if not img:
        return Response(status=204)
    return Response(img, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


@app.route("/api/browser/action", methods=["POST"])
@require_pin
def api_browser_action():
    payload = request.get_json(silent=True) or {}
    frame_updated_event.clear()
    browser_cmd_queue.put(payload)
    # Wait briefly for Playwright to execute the action and capture an updated frame
    frame_updated_event.wait(timeout=1.2)
    return jsonify({"ok": True})


@app.route("/api/state")
@require_pin
def api_state():
    with screenshot_lock:
        current_url = latest_screenshot["url"]
    return jsonify({
        "config": bot_config,
        "worker": worker_status,
        "games": active_games,
        "browser_url": current_url,
    })


@app.route("/api/config", methods=["POST"])
@require_pin
def api_config():
    payload = request.get_json(silent=True) or {}
    if "target_elo" in payload:
        set_engine_elo(payload["target_elo"])
    if "blunder_rate" in payload:
        bot_config["blunder_rate"] = max(0.0, min(0.8, float(payload["blunder_rate"])))
    if "unrated_only" in payload:
        bot_config["unrated_only"] = bool(payload["unrated_only"])
    if "auto_accept" in payload:
        bot_config["auto_accept"] = bool(payload["auto_accept"])
    if "manual_control" in payload:
        bot_config["manual_control"] = bool(payload["manual_control"])
    if "browser_engine" in payload:
        engine = str(payload["browser_engine"]).lower()
        if engine in ("chromium", "firefox"):
            bot_config["browser_engine"] = engine
            bot_config["browser_enabled"] = False
    if "browser_enabled" in payload:
        bot_config["browser_enabled"] = bool(payload["browser_enabled"])
    return jsonify({"ok": True, "config": bot_config})


@app.route("/api/games/<game_id>/step", methods=["POST"])
@require_pin
def api_step_game(game_id):
    game = active_games.get(game_id)
    if not game:
        return jsonify({"error": "Game not found"}), 404
    board = chess.Board(game["fen"])
    if not board.is_game_over():
        move, tag = choose_move(board)
        apply_move_and_record(game, move, tag)
    return jsonify({"ok": True, "game": game})


@app.route("/api/games/<game_id>/reset", methods=["POST"])
@require_pin
def api_reset_game(game_id):
    if game_id in SAMPLE_GAMES:
        active_games[game_id] = dict(SAMPLE_GAMES[game_id], history=list(SAMPLE_GAMES[game_id]["history"]))
    return jsonify({"ok": True})


if __name__ == "__main__":
    threading.Thread(target=chesscom_worker, daemon=True).start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
