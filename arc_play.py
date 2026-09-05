"""ARC-AGI-3 local game console: pick a game in the browser and play it.

Run with:
    .venv/Scripts/python.exe arc_play.py          (opens browser automatically)
    .venv/Scripts/python.exe arc_play.py --port 9000 --no-browser

Serves a TUI-styled single page; every action is a real step of the
arcengine environment (OFFLINE mode, games cached under environment_files/).
"""

from __future__ import annotations

import argparse
import json
import threading
import time
import webbrowser
from typing import Any, Optional

from flask import Flask, jsonify, request

import arc_agi
from arc_agi.rendering import COLOR_MAP
from arcengine import FrameDataRaw, GameAction, GameState

ROOT_DIR = "environment_files"
PORT = 8765

app = Flask(__name__)
lock = threading.Lock()


class Session:
    """Holds one active game environment."""

    def __init__(self, game_id: str, env: Any) -> None:
        self.game_id = game_id
        self.env = env
        self.action_count = 0
        self.last_action = "—"


session: Optional[Session] = None


def _init_arcade() -> arc_agi.Arcade:
    return arc_agi.Arcade(operation_mode=arc_agi.OperationMode.OFFLINE)


arcade = _init_arcade()


# --------------------------------------------------------------------------
# payload helpers
# --------------------------------------------------------------------------

MAX_ANIM_FRAMES = 12


def payload(raw: FrameDataRaw, last_action: Optional[str] = None) -> dict:
    frames = raw.frame
    anim = []
    if frames:
        # keep only the tail for the browser animation, always ending on final
        anim = [f.tolist() for f in frames[-MAX_ANIM_FRAMES:]]
    data = {
        "frame": anim[-1] if anim else None,
        "anim": anim,
        "state": raw.state.value,
        "levels_completed": raw.levels_completed,
        "win_levels": raw.win_levels,
        "full_reset": raw.full_reset,
        "available_actions": raw.available_actions,
        "action_count": session.action_count if session else 0,
        "last_action": last_action if last_action is not None else "—",
        "game_id": session.game_id if session else "",
    }
    if last_action:
        data["last_action"] = last_action
        if session:
            session.last_action = last_action
    return data


def _convert(raw: FrameDataRaw, last_action: Optional[str] = None) -> dict:
    data = payload(raw, last_action)
    if raw.state is GameState.NOT_PLAYED and data["frame"] is None and session:
        # environment starts empty until the first action
        raw2 = session.env.step(GameAction.RESET, data={}, reasoning="ui-init")
        return payload(raw2, "RESET")
    return data


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------


@app.get("/")
def index():
    return PAGE_HTML, 200, {"Content-Type": "text/html; charset=utf-8"}


@app.get("/api/games")
def api_games():
    games = []
    for e in arcade.get_environments():
        games.append(
            {
                "id": e.game_id.split("-")[0],
                "title": getattr(e, "title", None) or e.game_id,
            }
        )
    games.sort(key=lambda g: g["id"])
    return jsonify({"games": games})


@app.post("/api/start")
def api_start():
    global session
    body = request.get_json(silent=True) or {}
    game_id = str(body.get("game_id", "")).strip()
    with lock:
        if session:
            session.env = None
            session = None
        env = arcade.make(game_id)
        if env is None:
            return jsonify({"error": f"game {game_id!r} not available"}), 404
        session = Session(game_id, env)
        raw = env.observation_space
        return jsonify({"ok": True, **_convert(raw, "START")})


@app.post("/api/action")
def api_action():
    body = request.get_json(silent=True) or {}
    action_id = int(body.get("action_id", -1))
    with lock:
        if session is None:
            return jsonify({"error": "no active game"}), 409
        env = session.env
        action = GameAction.from_id(action_id)
        raw_state = env.observation_space.state
        if action is not GameAction.RESET and raw_state in (
            GameState.WIN,
            GameState.GAME_OVER,
        ):
            return jsonify({"error": f"游戏处于 {raw_state.value}，请先 R 重置"}), 409
        available = env.observation_space.available_actions
        if action is not GameAction.RESET and available and action_id not in available:
            return jsonify(
                {"error": f"ACTION{action_id} currently unavailable", "available_actions": available}
            ), 409
        data: dict[str, Any] = {}
        if action.is_complex():
            data["x"] = int(body.get("x", 0))
            data["y"] = int(body.get("y", 0))
        raw = env.step(action, data=data, reasoning=f"human:{action.name}")
        session.action_count += 1 if action is not GameAction.RESET else 0
        return jsonify({"ok": True, **_convert(raw, action.name)})


@app.post("/api/reset")
def api_reset():
    with lock:
        if session is None:
            return jsonify({"error": "no active game"}), 409
        raw = session.env.step(GameAction.RESET, data={}, reasoning="human:RESET")
        return jsonify({"ok": True, **_convert(raw, "RESET")})


@app.post("/api/end")
def api_end():
    global session
    with lock:
        if session is not None:
            session.env = None
            session = None
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# page
# --------------------------------------------------------------------------

_PALETTE_CSS = "\n".join(
    f".c{v} {{ background: {color.lower()}; }}" for v, color in sorted(COLOR_MAP.items())
)
PALETTE_JSON = json.dumps(COLOR_MAP)

PAGE_HTML = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>ARC-AGI-3 · 本地游戏终端</title>
<style>
:root {{
  --bg: #0b0b10; --panel: #12121a; --line: #26263a;
  --fg: #c9d1d9; --dim: #6e7a8a; --acc: #33ff66; --warn: #ffcc00; --err: #ff5f56;
}}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{
  background: var(--bg); color: var(--fg);
  font-family: "Cascadia Mono", Consolas, "Courier New", monospace;
  height: 100vh; display: flex; flex-direction: column; padding: 10px; gap: 8px;
}}
header {{ border: 1px solid var(--line); background: var(--panel); padding: 8px 12px; }}
header h1 {{ font-size: 15px; color: var(--acc); letter-spacing: 1px; }}
header .sub {{ color: var(--dim); font-size: 12px; margin-top: 2px; }}
#banner {{ display: none; padding: 6px 12px; font-weight: bold; font-size: 14px; }}
#banner.win {{ display: block; color: #04160a; background: var(--acc); }}
#banner.over {{ display: block; color: #fff; background: var(--err); }}
main {{ flex: 1; display: flex; gap: 10px; min-height: 0; }}
#sidebar {{
  width: 240px; border: 1px solid var(--line); background: var(--panel);
  display: flex; flex-direction: column; overflow: hidden;
}}
#sidebar h2 {{ font-size: 12px; color: var(--dim); padding: 8px 10px; }}
#gamelist {{ flex: 1; overflow-y: auto; }}
.game {{
  padding: 7px 10px; cursor: pointer; display: flex; gap: 10px;
  border-left: 3px solid transparent; font-size: 13px;
}}
.game .gid {{ color: var(--acc); }}
.game .gtitle {{ color: var(--dim); }}
.game:hover {{ background: #1b1b28; }}
.game.sel {{ background: #1d2a1f; border-left-color: var(--acc); }}
#play {{
  flex: 1; border: 1px solid var(--line); background: var(--panel);
  display: flex; flex-direction: column; min-width: 0;
}}
#statusbar {{
  display: flex; gap: 18px; padding: 6px 12px; font-size: 12px;
  color: var(--dim); border-bottom: 1px solid var(--line); flex-wrap: wrap;
}}
#statusbar b {{ color: var(--fg); font-weight: normal; }}
#statusbar .acc {{ color: var(--acc); }}
#stage {{ flex: 1; display: flex; align-items: center; justify-content: center; padding: 12px; min-height: 0; }}
#gridwrap {{ position: relative; }}
#grid {{
  display: grid; gap: 0; border: 1px solid #33334d;
  box-shadow: 0 0 0 1px #000, 0 4px 24px rgba(0,0,0,.6);
}}
.cell {{ aspect-ratio: 1; width: var(--cell, 8px); outline: 1px solid rgba(0,0,0,.28); outline-offset: -1px; }}
#grid.aim .cell:hover {{ outline: 2px solid #ffffff; position: relative; z-index: 2; }}
#grid.aim {{ cursor: crosshair; }}
#hint {{ position: absolute; left: 0; right: 0; top: -4px; transform: translateY(-100%);
  text-align: center; font-size: 12px; color: var(--warn); padding: 2px 8px; display: none; }}
#controls {{ border-top: 1px solid var(--line); padding: 10px 12px; }}
#actions {{ display: flex; gap: 8px; flex-wrap: wrap; }}
.btn {{
  border: 1px solid var(--line); background: #1a1a26; color: var(--fg);
  font-family: inherit; font-size: 13px; padding: 6px 12px; cursor: pointer;
  min-width: 42px; text-align: center; user-select: none;
}}
.btn:hover {{ border-color: var(--acc); color: var(--acc); }}
.btn.disabled {{ opacity: .3; cursor: not-allowed; }}
.btn.key {{ color: var(--dim); }}
.btn.key.active {{ color: var(--acc); }}
.btn.reset {{ border-color: #4d3a1a; color: var(--warn); }}
#kbd {{ font-size: 11px; color: var(--dim); margin-top: 8px; }}
#logpanel {{ border: 1px solid var(--line); background: var(--panel); height: 130px; overflow-y: auto; padding: 6px 12px; }}
#logpanel .ln {{ font-size: 12px; white-space: pre-wrap; }}
#logpanel .ts {{ color: #3d4a5c; }}
#logpanel .act {{ color: var(--acc); }}
#logpanel .bad {{ color: var(--err); }}
#logpanel .ok {{ color: var(--warn); }}
</style>
</head>
<body>
<header>
  <h1>ARC-AGI-3 · 本地游戏终端</h1>
  <div class="sub">离线引擎 · 数字键 1-7 出招 / R 重置 / Q 返回选单 / 菜单里 ↑↓+Enter 选游戏</div>
</header>
<div id="banner"></div>
<main>
  <div id="sidebar">
    <h2>选择游戏 ▾</h2>
    <div id="gamelist"></div>
  </div>
  <div id="play">
    <div id="statusbar">
      <span>游戏 <b id="s_game">—</b></span>
      <span>状态 <b id="s_state" class="acc">—</b></span>
      <span>关卡 <b id="s_levels">—</b></span>
      <span>动作 <b id="s_actions">0</b></span>
      <span>上一步 <b id="s_last">—</b></span>
    </div>
    <div id="stage">
      <div id="gridwrap">
        <div id="hint">ACTION6 需要坐标：点击网格中的目标单元格</div>
        <div id="grid"></div>
      </div>
    </div>
    <div id="controls">
      <div id="actions"></div>
      <div id="kbd"></div>
    </div>
  </div>
</main>
<div id="logpanel"></div>
<script>
const $ = (s) => document.querySelector(s);
const state = {{ current: null, selIndex: 0, games: [], playing: false, aiming: false, animating: false }};

function log(text, cls) {{
  const d = document.createElement('div');
  d.className = 'ln';
  const ts = new Date().toTimeString().slice(0,8);
  d.innerHTML = '<span class="ts">[' + ts + ']</span> ' + (cls ? '<span class="' + cls + '">' + text + '</span>' : text);
  const p = $('#logpanel');
  p.prepend(d);
  while (p.children.length > 60) p.lastChild.remove();
}}

async function api(path, body) {{
  const r = await fetch(path, {{
    method: body === undefined ? 'GET' : 'POST',
    headers: body === undefined ? undefined : {{ 'Content-Type': 'application/json' }},
    body: body === undefined ? undefined : JSON.stringify(body),
  }});
  return r.json();
}}

/* ---------- game list ---------- */
async function loadGames() {{
  const {{ games }} = await api('/api/games');
  state.games = games;
  renderList();
  log('终端就绪 · 共 ' + games.length + ' 个游戏可玩');
}}

function renderList() {{
  $('#gamelist').innerHTML = '';
  state.games.forEach((g, i) => {{
    const div = document.createElement('div');
    div.className = 'game' + (i === state.selIndex ? ' sel' : '');
    div.innerHTML = '<span class="gid">' + g.id + '</span><span class="gtitle">' + g.title + '</span>';
    div.onclick = () => startGame(g.id);
    div.onmouseenter = () => {{ state.selIndex = i; renderList(); }};
    $('#gamelist').appendChild(div);
  }});
}}

/* ---------- start / act ---------- */
async function startGame(id) {{
  const r = await api('/api/start', {{ game_id: id }});
  if (r.error) {{ log(r.error, 'bad'); return; }}
  state.playing = true;
  state.aiming = false;
  log('开始游戏 ' + id);
  applyFrame(r);
}}

async function doAction(actionId, x, y) {{
  if (state.animating || !state.playing) return;
  const r = await api('/api/action', {{ action_id: actionId, x: x ?? 0, y: y ?? 0 }});
  if (r.error) {{ log(r.error, 'bad'); return; }}
  log('发送 ACTION' + actionId + (actionId === 6 ? ' (' + x + ',' + y + ')' : ''));
  applyFrame(r);
}}

async function resetGame() {{
  if (!state.playing) return;
  const r = await api('/api/reset', {{}});
  applyFrame(r);
  log(r.full_reset ? '整局重开' : '重试当前关卡', 'ok');
}}

async function endGame() {{
  await api('/api/end', {{}});
  state.playing = false; state.aiming = false;
  state.current = null;
  $('#grid').innerHTML = '';
  $('#s_game').textContent = '—';
  $('#s_state').textContent = '—';
  $('#s_levels').textContent = '—';
  $('#s_actions').textContent = '0';
  $('#s_last').textContent = '—';
  $('#banner').className = '';
  $('#banner').style.display = 'none';
  renderActions([]);
  log('返回选单');
}}

/* ---------- frame rendering ---------- */
function renderGrid(frame) {{
  const grid = $('#grid');
  grid.innerHTML = '';
  if (!frame) return;
  const map = {PALETTE_JSON};
  const h = frame.length, w = frame[0].length;
  grid.style.gridTemplateColumns = 'repeat(' + w + ', var(--cell))';
  const avail = Math.min(Math.floor(560 / w), Math.floor(460 / h));
  grid.style.setProperty('--cell', avail + 'px');
  for (let y = 0; y < h; y++) {{
    const row = frame[y];
    for (let x = 0; x < w; x++) {{
      const c = document.createElement('div');
      c.className = 'cell c' + row[x];
      c.style.background = map[row[x]] || '#000000';
      grid.appendChild(c);
    }}
  }}
}}

/* ACTION6 targeting: single delegated listener; click on a cell fires A6 */
$('#grid').addEventListener('click', (e) => {{
  if (!state.aiming || !state.current || !state.current.frame) return;
  const cells = Array.from($('#grid').children);
  const i = cells.indexOf(e.target);
  if (i < 0) return;
  const w = state.current.frame[0].length;
  state.aiming = false;
  $('#grid').classList.remove('aim');
  $('#hint').style.display = 'none';
  doAction(6, i % w, Math.floor(i / w));
}});

function applyFrame(r) {{
  const cur = r.frame ? {{
    game_id: r.game_id, state: r.state, levels_completed: r.levels_completed,
    win_levels: r.win_levels, available_actions: r.available_actions,
    action_count: r.action_count, last_action: r.last_action,
    frame: r.frame,
  }} : state.current;
  state.current = cur;
  $('#s_game').textContent = r.game_id || '—';
  $('#s_state').textContent = r.state || '—';
  $('#s_levels').textContent = r.win_levels ? (r.levels_completed + '/' + r.win_levels) : String(r.levels_completed);
  $('#s_actions').textContent = r.action_count;
  $('#s_last').textContent = r.last_action;

  const banner = $('#banner');
  if (r.state === 'WIN') {{ banner.textContent = '你赢了 · 全关卡完成 · R 键重开整局'; banner.className = 'win'; }}
  else if (r.state === 'GAME_OVER') {{ banner.textContent = '游戏结束 · R 键重试本关'; banner.className = 'over'; }}
  else {{ banner.className = ''; banner.style.display = 'none'; }}

  renderActions((r.available_actions || []));
  renderGrid(r.frame);

  if ((r.anim || []).length > 1 && !state.animating) animateFrames(r.anim, r.frame);
}}

async function animateFrames(frames, finalFrame) {{
  state.animating = true;
  for (let i = 0; i < frames.length - 1; i++) {{
    renderGrid(frames[i]);
    await new Promise(res => setTimeout(res, 110));
  }}
  state.animating = false;
  renderGrid(finalFrame);
}}

/* ---------- action buttons ---------- */
function renderActions(available) {{
  const wrap = $('#actions');
  wrap.innerHTML = '';
  const names = {{ 1: 'ACTION1', 2: 'ACTION2', 3: 'ACTION3', 4: 'ACTION4', 5: 'ACTION5', 6: 'ACTION6', 7: 'ACTION7' }};
  for (const id of [1,2,3,4,5,6,7]) {{
    const b = document.createElement('button');
    b.className = 'btn' + (available.includes(id) ? '' : ' disabled');
    b.textContent = names[id];
    b.onclick = () => {{
      if (id === 6 && !b.classList.contains('disabled')) {{
        state.aiming = !state.aiming;
        $('#grid').classList.toggle('aim', state.aiming);
        $('#hint').style.display = state.aiming ? 'block' : 'none';
      }} else if (!b.classList.contains('disabled')) doAction(id);
    }};
    wrap.appendChild(b);
  }}
  const r = document.createElement('button');
  r.className = 'btn reset key active';
  r.textContent = 'R 重置';
  r.onclick = resetGame;
  wrap.appendChild(r);
  $('#kbd').textContent = '快捷键 1-7 出招 · R 重置 · Q 返回 · ACTION6 点击网格瞄准 (x,y) 自动发射';
}}

/* ---------- keyboard ---------- */
document.addEventListener('keydown', (e) => {{
  if (state.animating) return;
  const k = e.key.toUpperCase();
  if (!state.playing) {{
    if (k === 'ARROWDOWN' || k === 'J') {{ state.selIndex = (state.selIndex + 1) % state.games.length; renderList(); }}
    else if (k === 'ARROWUP' || k === 'K') {{ state.selIndex = (state.selIndex - 1 + state.games.length) % state.games.length; renderList(); }}
    else if (k === 'ENTER') {{ const g = state.games[state.selIndex]; if (g) startGame(g.id); }}
    return;
  }}
  if (k === 'Q') {{ endGame(); return; }}
  if (k === 'R') {{ resetGame(); return; }}
  if (k === '1' || k === '2' || k === '3' || k === '4' || k === '5' || k === '7') doAction(parseInt(k));
}});

loadGames();
renderActions([]);
</script>
</body>
</html>"""


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------


def main() -> None:
    global PORT
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--port", type=int, default=PORT, help=f"server port (default {PORT})")
    p.add_argument("--no-browser", action="store_true", help="do not auto-open a browser")
    args = p.parse_args()
    PORT = args.port

    url = f"http://127.0.0.1:{PORT}"
    print(f"ARC-AGI-3 console: {url}  (Ctrl+C to quit)")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()