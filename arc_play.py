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
import os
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
    # RESET then always means "restart the current level" (engine: level_reset
    # unless WIN/fresh). Identical outcomes to the default flow, but lets the
    # level-jump in /api/level land on the target level without a full reset.
    os.environ.setdefault("ONLY_RESET_LEVELS", "true")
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


@app.post("/api/level")
def api_level():
    """Jump one level up/down (sandbox navigation, not part of the official API)."""
    body = request.get_json(silent=True) or {}
    delta = int(body.get("delta", 0))
    with lock:
        if session is None:
            return jsonify({"error": "no active game"}), 409
        env = session.env
        game = env._game
        levels = game._clean_levels
        idx = game._current_level_index + delta
        if idx < 0 or idx >= len(levels):
            at = "第一关" if idx < 0 else "最后一关"
            return jsonify({"ok": True, "message": f"已经是{at}", "edge": True})
        game._state = GameState.NOT_FINISHED
        game._current_level_index = idx
        game._score = idx
        game._levels[idx] = levels[idx].clone()
        raw = env.step(GameAction.RESET, data={}, reasoning="ui:level-jump")
        return jsonify({"ok": True, **_convert(raw, f"第{idx + 1}关")})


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
/* TUI-style scrollbars: square thumbs on the panel track, green on hover */
::-webkit-scrollbar {{ width: 10px; height: 10px; }}
::-webkit-scrollbar-track {{ background: var(--panel); }}
::-webkit-scrollbar-thumb {{ background: #2c2c40; }}
::-webkit-scrollbar-thumb:hover {{ background: var(--acc); }}
::-webkit-scrollbar-corner {{ background: var(--panel); }}
* {{ scrollbar-width: thin; scrollbar-color: #2c2c40 var(--panel); }}
body {{
  background: var(--bg); color: var(--fg);
  font-family: "Cascadia Mono", Consolas, "Courier New", monospace;
  font-size: 15px; line-height: 1.45;
  height: 100vh; overflow-y: auto;
  display: flex; flex-direction: column; padding: 10px; gap: 8px;
}}
header {{ border: 1px solid var(--line); background: var(--panel); padding: 8px 12px; }}
header h1 {{ font-size: 18px; color: var(--acc); letter-spacing: 1px; }}
header .sub {{ color: var(--dim); font-size: 13px; margin-top: 3px; }}
#banner {{ display: none; padding: 7px 12px; font-weight: bold; font-size: 16px; }}
#banner.win {{ display: block; color: #04160a; background: var(--acc); }}
#banner.over {{ display: block; color: #fff; background: var(--err); }}
main {{ flex: 1; display: flex; gap: 10px; min-height: 0; flex-wrap: nowrap; }}
#sidebar {{
  width: clamp(170px, 22vw, 290px); flex-shrink: 1;
  border: 1px solid var(--line); background: var(--panel);
  display: flex; flex-direction: column; overflow: hidden;
}}
#sidebar h2 {{ font-size: 13px; color: var(--dim); padding: 8px 10px; }}
#gamelist {{ flex: 1; overflow-y: auto; }}
.game {{
  padding: 8px 10px; cursor: pointer; display: flex; gap: 10px;
  border-left: 3px solid transparent; font-size: 14px;
}}
.game .gid {{ color: var(--acc); }}
.game .gtitle {{ color: var(--dim); }}
.game:hover {{ outline: 1px solid var(--acc); outline-offset: -1px; }}
.game.sel {{ outline: 1px solid var(--acc); outline-offset: -1px; background: #16161f; }}
.game.playing {{ background: #1d2a1f; border-left-color: var(--acc); outline: none; }}
.game.playing:hover {{ outline: 1px solid var(--acc); outline-offset: -1px; }}
#play {{
  flex: 1; border: 1px solid var(--line); background: var(--panel);
  display: flex; flex-direction: column; min-width: 0;
}}
#playbody {{ flex: 1; display: flex; min-height: 0; min-width: 0; }}
#statusbar {{
  display: flex; gap: 18px; padding: 7px 12px; font-size: 13px;
  color: var(--dim); border-bottom: 1px solid var(--line); flex-wrap: wrap;
}}
#statusbar b {{ color: var(--fg); font-weight: normal; }}
#statusbar .acc {{ color: var(--acc); }}
#controls {{
  width: 215px; flex-shrink: 0; border-right: 1px solid var(--line);
  display: flex; flex-direction: column; align-items: center; justify-content: flex-start;
  gap: 14px; padding: 12px 8px; overflow-y: auto;
}}
#actions {{ display: flex; flex-direction: column; align-items: center; gap: 14px; width: 100%; }}
.aux {{ display: flex; flex-direction: column; align-items: center; gap: 8px; width: 100%; }}
#stage {{ flex: 1; display: flex; align-items: center; justify-content: center; padding: 12px; min-height: 0; min-width: 0; overflow: auto; }}
#gridwrap {{ position: relative; display: flex; }}
#grid {{
  display: grid; gap: 0; border: 1px solid #33334d;
  box-shadow: 0 0 0 1px #000, 0 4px 24px rgba(0,0,0,.6);
}}
.cell {{ aspect-ratio: 1; width: var(--cell, 8px); outline: 1px solid rgba(0,0,0,.28); outline-offset: -1px; }}
#grid.playable {{ cursor: crosshair; }}
#grid.playable .cell:hover {{ outline: 2px solid #ffffff; position: relative; z-index: 2; }}
.dpad {{
  display: grid; grid-template-columns: repeat(3, 48px); grid-template-rows: repeat(3, 48px); gap: 4px;
}}
.dpad .btn {{ min-width: 0; width: 48px; height: 48px; padding: 0; font-size: 17px; }}
.dpad .btn small {{ display: block; font-size: 10px; color: var(--dim); line-height: 1; margin-top: 2px; }}
#btn-1 {{ grid-area: 1 / 2; }}
#btn-2 {{ grid-area: 3 / 2; }}
#btn-3 {{ grid-area: 2 / 1; }}
#btn-4 {{ grid-area: 2 / 3; }}
.face {{
  display: grid; grid-template-columns: repeat(2, 72px); grid-template-rows: repeat(2, 56px); gap: 6px;
}}
.face .btn {{ height: 56px; padding: 6px 8px; font-size: 15px; }}
.face .btn small {{ display: block; font-size: 10px; color: var(--dim); line-height: 1.4; }}
#btn-5 {{ grid-area: 1 / 1; }}
#btn-6 {{ grid-area: 1 / 2; }}
#btn-7 {{ grid-area: 2 / 1; }}
.btn6chip {{ grid-area: 2 / 2; font-size: 11px; color: var(--warn); display: flex; align-items: center; justify-content: center; text-align: center; white-space: pre-line; }}
#btn-r {{
  min-width: 132px; padding: 12px 18px; font-size: 15px;
  border: 1px solid #4d3a1a;
}}
#btn-r small {{ display: block; font-size: 10px; color: var(--dim); margin-top: 2px; }}

.btn {{
  border: 1px solid var(--line); background: #1a1a26; color: var(--fg);
  font-family: inherit; font-size: 14px; padding: 7px 14px; cursor: pointer;
  min-width: 46px; text-align: center; user-select: none;
}}
.btn:hover {{ border-color: var(--acc); color: var(--acc); }}
.btn.disabled {{ opacity: .3; cursor: not-allowed; }}
.btn.reset {{ border-color: #4d3a1a; color: var(--warn); }}
#kbd {{ font-size: 12px; color: var(--dim); margin-top: 4px; text-align: center; line-height: 1.65; width: 100%; }}
#logpanel {{ border: 1px solid var(--line); background: var(--panel); height: clamp(80px, 15vh, 150px); flex-shrink: 0; overflow-y: auto; padding: 7px 12px; }}
#logpanel .ln {{ font-size: 13px; white-space: pre-wrap; }}
#logpanel .ts {{ color: #3d4a5c; }}
#logpanel .act {{ color: var(--acc); }}
#logpanel .bad {{ color: var(--err); }}
#logpanel .ok {{ color: var(--warn); }}

/* ---- media queries must stay LAST: later same-specificity rules win ---- */
/* compact clusters when the viewport is squeezed (browser zoom shrinks CSS px) */
@media (max-width: 920px) {{
  #controls {{ width: 180px; padding: 10px 6px; }}
  .dpad {{ grid-template-columns: repeat(3, 38px); grid-template-rows: repeat(3, 38px); }}
  .dpad .btn {{ width: 38px; height: 38px; font-size: 15px; }}
  .dpad .btn small {{ font-size: 8px; }}
  .face {{ grid-template-columns: repeat(2, 58px); grid-template-rows: repeat(2, 46px); }}
  .face .btn {{ height: 46px; font-size: 13px; }}
  .face .btn small, .btn6chip {{ font-size: 9px; }}
  #btn-r {{ min-width: 84px; padding: 11px 14px; font-size: 14px; }}
  #controls {{ gap: 10px; }}
  #actions {{ gap: 14px; }}
  #kbd {{ font-size: 11px; }}
}}
/* shorter viewports (100% zoom on 768px laptops): give the board height first */
@media (max-height: 800px) {{
  .dpad {{ grid-template-columns: repeat(3, 38px); grid-template-rows: repeat(3, 38px); }}
  .dpad .btn {{ width: 38px; height: 38px; font-size: 15px; }}
  .dpad .btn small {{ font-size: 8px; }}
  .face {{ grid-template-columns: repeat(2, 58px); grid-template-rows: repeat(2, 46px); }}
  .face .btn {{ height: 46px; font-size: 13px; }}
  .face .btn small, .btn6chip {{ font-size: 9px; }}
  #btn-r {{ min-width: 84px; padding: 10px 12px; font-size: 13px; }}
  #controls {{ padding: 7px 10px; gap: 10px; }}
  #actions {{ gap: 14px; }}
  #kbd {{ margin-top: 5px; font-size: 11px; }}
  #logpanel {{ height: 64px; }}
  #statusbar {{ padding: 4px 10px; }}
}}
@media (max-height: 640px) {{
  #logpanel {{ height: 52px; }}
  .game {{ padding: 6px 10px; }}
  #controls {{ padding: 6px 10px; }}
  #stage {{ padding: 6px; }}
  header {{ padding: 5px 10px; }}
}}
</style>
</head>
<body>
<header>
  <h1>ARC-AGI-3 · 本地游戏终端</h1>
  <div class="sub">离线引擎 · WASD/方向键 移动 · 空格 交互 · Z 撤销 · 点击画面 坐标动作 · [ ] 切关 · R 重置 · Q 返回</div>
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
    <div id="playbody">
      <div id="controls">
        <div id="actions"></div>
        <div id="kbd"></div>
      </div>
      <div id="stage">
        <div id="gridwrap">
          <div id="grid"></div>
        </div>
      </div>
    </div>
  </div>
</main>
<div id="logpanel"></div>
<script>
const $ = (s) => document.querySelector(s);
const state = {{ current: null, selIndex: 0, games: [], playing: false, playingGame: null, animating: false }};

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
  try {{
    const r = await fetch(path, {{
      method: body === undefined ? 'GET' : 'POST',
      headers: body === undefined ? undefined : {{ 'Content-Type': 'application/json' }},
      body: body === undefined ? undefined : JSON.stringify(body),
    }});
    return await r.json();
  }} catch (err) {{
    return {{ error: '请求失败: ' + err }};
  }}
}}

/* ---------- game list ---------- */
async function loadGames() {{
  const {{ games }} = await api('/api/games');
  state.games = games;
  renderList();
  log('终端就绪 · 共 ' + games.length + ' 个游戏可玩');
}}

function renderList() {{
  const list = $('#gamelist');
  list.innerHTML = '';
  state.games.forEach((g, i) => {{
    const div = document.createElement('div');
    div.className = 'game'
      + (i === state.selIndex ? ' sel' : '')
      + (g.id === state.playingGame ? ' playing' : '');
    div.dataset.idx = String(i);
    div.innerHTML = '<span class="gid">' + g.id + '</span><span class="gtitle">' + g.title + '</span>';
    list.appendChild(div);
  }});
}}

/* One-time delegation. Never rebuild the list on hover: replacing the DOM node
   mid-press makes the browser dispatch the click at the container instead of
   the item, which looks like "clicking does nothing". */
(function initList() {{
  const list = $('#gamelist');
  list.addEventListener('mouseover', (e) => {{
    const item = e.target.closest('.game');
    if (!item) return;
    const i = Number(item.dataset.idx);
    if (i === state.selIndex) return;
    state.selIndex = i;
    list.querySelectorAll('.game').forEach((el, j) => el.classList.toggle('sel', j === i));
  }});
  list.addEventListener('click', (e) => {{
    const item = e.target.closest('.game');
    if (!item || !state.games.length) return;
    const g = state.games[Number(item.dataset.idx)];
    if (g) startGame(g.id);
  }});
}})();

/* ---------- start / act ---------- */
async function startGame(id) {{
  if (state.busy) return;
  if (state.playing) await endGame();
  state.busy = true;
  log('启动游戏 ' + id + ' …');
  try {{
    const r = await api('/api/start', {{ game_id: id }});
    if (r.error) {{ log(r.error, 'bad'); return; }}
    state.playing = true;
    state.playingGame = id;
    log('开始游戏 ' + id + '（' + r.win_levels + ' 关）');
    applyFrame(r);
    renderList();
  }} catch (err) {{
    log('请求失败: ' + err, 'bad');
  }} finally {{
    state.busy = false;
  }}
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
  state.playing = false;
  state.playingGame = null;
  state.current = null;
  $('#grid').innerHTML = '';
  renderList();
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
function gridCellSize() {{
  const frame = state.current && state.current.frame;
  if (!frame || !frame.length) return 6;  // placeholder size before a game starts
  const w = frame[0].length || 64;
  const h = frame.length || 64;
  const stage = $('#stage');
  const availW = stage.clientWidth - 22;
  const availH = stage.clientHeight - 14;
  const wBound = Math.floor(availW / w);
  const hBound = Math.floor(availH / h);
  // normal case: fit the whole board in the stage (both dimensions)
  if (hBound >= 6) return Math.max(2, Math.min(wBound, hBound, 26));
  // extreme squeeze (cells would fall below readable size): keep width-fit
  // cells and let the stage scroll instead
  return Math.max(2, Math.min(wBound, 26));
}}

function renderGrid(frame) {{
  const grid = $('#grid');
  grid.innerHTML = '';
  if (!frame) return;
  const map = {PALETTE_JSON};
  const h = frame.length, w = frame[0].length;
  state.current = state.current || {{}};
  state.current.frame = frame;
  grid.style.gridTemplateColumns = 'repeat(' + w + ', var(--cell))';
  grid.style.setProperty('--cell', gridCellSize() + 'px');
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

/* browser zoom (Ctrl+wheel) / window resize: re-fit the grid to the stage */
window.addEventListener('resize', () => {{
  const frame = state.current && state.current.frame;
  if (frame) renderGrid(frame);
}});

/* ACTION6: click the play surface to fire at (x,y). */
$('#grid').addEventListener('click', (e) => {{
  if (!state.playing || !state.current || !state.current.frame) return;
  const cells = Array.from($('#grid').children);
  const i = cells.indexOf(e.target);
  if (i < 0) return;
  if (!(state.current.available_actions || []).includes(6)) return;
  const w = state.current.frame[0].length;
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
  $('#grid').classList.toggle('playable', (r.available_actions || []).includes(6));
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

/* ---------- action buttons: gamepad layout ---------- */
const DPADS = [
  {{ id: 1, icon: '↑', hint: '上' }}, {{ id: 2, icon: '↓', hint: '下' }},
  {{ id: 3, icon: '←', hint: '左' }}, {{ id: 4, icon: '→', hint: '右' }},
];
const FACES = [
  {{ id: 5, icon: '5', hint: '交互' }},
  {{ id: 6, icon: '6', hint: '点画面' }},
  {{ id: 7, icon: '7', hint: '撤销' }},
];

function renderActions(available) {{
  const wrap = $('#actions');
  wrap.innerHTML = '';

  const dpad = document.createElement('div');
  dpad.className = 'dpad';
  DPADS.forEach((d) => {{
    const b = document.createElement('button');
    b.id = 'btn-' + d.id;
    b.className = 'btn' + (available.includes(d.id) ? '' : ' disabled');
    b.innerHTML = d.icon + '<small>' + d.hint + '</small>';
    b.onclick = () => {{ if (!b.classList.contains('disabled')) doAction(d.id); }};
    dpad.appendChild(b);
  }});
  wrap.appendChild(dpad);

  const face = document.createElement('div');
  face.className = 'face';
  FACES.forEach((d) => {{
    const b = document.createElement('button');
    b.id = 'btn-' + d.id;
    b.className = 'btn' + (available.includes(d.id) ? '' : ' disabled');
    b.innerHTML = d.icon + '<small>' + d.hint + '</small>';
    if (d.id !== 6) {{
      b.onclick = () => {{ if (!b.classList.contains('disabled')) doAction(d.id); }};
    }}
    face.appendChild(b);
    if (d.id === 7) {{
      const chip = document.createElement('div');
      chip.className = 'btn6chip';
      chip.textContent = available.includes(6) ? '点击画面 → 发射A6' : '—';
      face.appendChild(chip);
    }}
  }});
  wrap.appendChild(face);

  const aux = document.createElement('div');
  aux.className = 'aux';

  const prev = document.createElement('button');
  prev.className = 'btn';
  prev.id = 'btn-prev';
  prev.innerHTML = '‹ 上一关';
  prev.onclick = () => jumpLevel(-1);
  aux.appendChild(prev);

  const next = document.createElement('button');
  next.className = 'btn';
  next.id = 'btn-next';
  next.innerHTML = '下一关 ›';
  next.onclick = () => jumpLevel(1);
  aux.appendChild(next);

  const r = document.createElement('button');
  r.id = 'btn-r';
  r.className = 'btn reset';
  r.innerHTML = 'R 重置<small>本关重试/整局重开</small>';
  r.onclick = resetGame;
  aux.appendChild(r);

  wrap.appendChild(aux);

  $('#kbd').textContent = 'WASD/方向键 移动 · 空格 交互 · Z 撤销 · 点击画面 坐标动作 · [ ] 切关 · R 重置 · Q 返回';
}}

async function jumpLevel(delta) {{
  if (!state.playing || state.animating) return;
  const r = await api('/api/level', {{ delta }});
  if (r.error) {{ log(r.error, 'bad'); return; }}
  if (r.edge) {{ log(r.message, 'ok'); return; }}
  log('切换至' + r.last_action);
  applyFrame(r);
}}

/* ---------- keyboard ---------- */
const KEYMAP = {{ 'W': 1, 'ARROWUP': 1, 'S': 2, 'ARROWDOWN': 2, 'A': 3, 'ARROWLEFT': 3, 'D': 4, 'ARROWRIGHT': 4, ' ': 5, 'Z': 7 }};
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
  if (k === '[') {{ jumpLevel(-1); return; }}
  if (k === ']') {{ jumpLevel(1); return; }}
  const mapped = KEYMAP[k];
  if (mapped !== undefined) {{ doAction(mapped); return; }}
  if ('1234567'.includes(k)) doAction(parseInt(k));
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