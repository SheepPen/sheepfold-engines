#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SheepFold 服务器引擎（单文件，仅标准库）。

设计目标（2026-12-08 用户要求）：
  稳定 > 高效 > 好看。手机端连得上、断了能续、出错说得清。

架构
  HTTP(S) 服务（ThreadingHTTPServer）
    ├─ /v1/*      JSON / SSE 接口（App 用）
    ├─ /          轻量可视化页面（会话列表 + 状态 + 日志尾巴）
    └─ 每轮对话一个后台线程；事件写入会话内存队列（seq 单调，可断点重放）

契约（App 已按这套实现）
  POST /v1/turn.start   {sessionId, requestId, text, images?, context?}
  GET  /v1/events?sessionId=&fromSeq=      SSE，事件带 seq
  GET  /v1/sessions                        会话列表（含 lastSeq/lastAt/preview/running）
  GET  /v1/history?sessionId=              历史回合
  GET  /v1/context?sessionId=              上下文摘要
  POST /v1/session.adopt                   把手机端回合推进来
  POST /v1/stop                            停止当前轮
  GET/POST /v1/models                      模型清单（App 推送）
  GET  /ping  /health

事件类型：reasoning / delta / tool.request / tool.result / turn.end(ok,error)
"""

import json
import os
import queue
import re
import shlex
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

VERSION = "0.2.0"
PORT = int(os.environ.get("SF_PORT", "8765"))
HOST = os.environ.get("SF_HOST", "0.0.0.0")
TOKEN = os.environ.get("SF_TOKEN", "")
DATA = os.environ.get("SF_DATA", "/var/lib/sheepfoldd")
WORKDIR = os.environ.get("SF_WORKDIR", "/root")
MAX_TURNS = int(os.environ.get("SF_MAX_TURNS", "24"))
TURN_TIMEOUT = int(os.environ.get("SF_TURN_TIMEOUT", "1800"))   # 单轮最长 30 分钟
SHELL_TIMEOUT = int(os.environ.get("SF_SHELL_TIMEOUT", "120"))
KEEP_EVENTS = int(os.environ.get("SF_KEEP_EVENTS", "4000"))

os.makedirs(DATA, exist_ok=True)
MODELS_PATH = os.path.join(DATA, "models.json")
SESS_DIR = os.path.join(DATA, "sessions")
os.makedirs(SESS_DIR, exist_ok=True)
START = time.time()

_lock = threading.RLock()
_sessions = {}      # sid -> Session


# ─────────────────────────── 会话与事件 ───────────────────────────

class Session:
    def __init__(self, sid):
        self.sid = sid
        self.events = []            # [{seq,type,data}]
        self.seq = 0
        self.running = False
        self.stop_flag = False
        self.started_at = 0.0
        self.last_at = 0.0
        self.preview = ""
        self.turns = []             # [{id,user,assistant}]
        self.subscribers = []       # list[queue.Queue]

    @property
    def title(self):
        for t in self.turns:
            u = (t.get("user") or "").strip().replace("\n", " ")
            if u:
                return u[:24]
        return self.sid[:8]

    def emit(self, etype, data=None):
        with _lock:
            self.seq += 1
            ev = {"seq": self.seq, "type": etype, "data": data or {}}
            self.events.append(ev)
            if len(self.events) > KEEP_EVENTS:
                self.events = self.events[-KEEP_EVENTS:]
            self.last_at = time.time()
            if etype == "delta":
                self.preview = (self.preview + str(ev["data"].get("text", "")))[-200:]
            if etype == "turn.end":
                threading.Thread(target=save_session, args=(self,), daemon=True).start()
            for q in list(self.subscribers):
                try:
                    q.put_nowait(ev)
                except Exception:
                    pass
            return ev

    def since(self, from_seq):
        with _lock:
            return [e for e in self.events if e["seq"] >= from_seq]


def _session_path(sid):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", sid)
    return os.path.join(SESS_DIR, safe + ".json")


def save_session(s):
    """把会话落盘（2026-12-08）：引擎重启后会话与事件还在，
    手机端重开能看到历史，不用靠"adopt"重新推一遍。"""
    try:
        data = {
            "sessionId": s.sid,
            "seq": s.seq,
            "turns": s.turns[-50:],
            "events": s.events[-800:],
            "lastAt": s.last_at,
            "preview": s.preview,
        }
        tmp = _session_path(s.sid) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, _session_path(s.sid))
    except Exception:
        pass


def load_sessions():
    for name in os.listdir(SESS_DIR):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(SESS_DIR, name), "r", encoding="utf-8") as f:
                d = json.load(f)
            sid = d.get("sessionId") or name[:-5]
            s = Session(sid)
            s.seq = int(d.get("seq") or 0)
            s.turns = d.get("turns") or []
            s.events = d.get("events") or []
            s.last_at = float(d.get("lastAt") or 0)
            s.preview = d.get("preview") or ""
            _sessions[sid] = s
        except Exception:
            continue


def get_session(sid):
    with _lock:
        s = _sessions.get(sid)
        if s is None:
            s = Session(sid)
            _sessions[sid] = s
        return s


# ─────────────────────────── 模型 ───────────────────────────

DEFAULT_MODEL = {
    "name": "deepseek",
    "url": "https://api.deepseek.com/v1",
    "key": "",
    "model": "deepseek-chat",
}


def load_models():
    try:
        with open(MODELS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and data.get("models"):
                return data
    except Exception:
        pass
    return {"models": [], "default": ""}


def save_models(payload):
    models = []
    for m in payload.get("models") or []:
        name = (m.get("name") or m.get("model") or "").strip()
        if not name:
            continue
        models.append({
            "name": name,
            "url": normalize_url(m.get("url") or ""),
            "key": m.get("key") or "",
            "model": (m.get("model") or name).strip(),
        })
    data = {"models": models, "default": payload.get("default") or (models[0]["name"] if models else "")}
    tmp = MODELS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, MODELS_PATH)
    return data


def normalize_url(u):
    u = (u or "").strip().rstrip("/")
    if u.endswith("/chat/completions"):
        u = u[: -len("/chat/completions")]
    if u and not u.endswith("/v1") and "/v1/" not in u:
        u += "/v1"
    return u


def pick_model(want=None):
    data = load_models()
    models = data.get("models") or []
    if not models:
        return dict(DEFAULT_MODEL)
    if want:
        for m in models:
            if m.get("name") == want:
                return m
    d = data.get("default")
    for m in models:
        if m.get("name") == d:
            return m
    return models[0]


# ─────────────────────────── 工具 ───────────────────────────

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "shell",
            "description": "在服务器上执行 shell 命令并返回输出（cwd=" + WORKDIR + "）",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string", "description": "要执行的命令"}},
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取服务器上的文本文件（最多 200KB）",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "把内容写到服务器上的文件（覆盖）",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
    },
]


def run_tool(name, args):
    try:
        if name == "shell":
            cmd = str(args.get("command") or "")
            if not cmd:
                return False, "缺少 command"
            p = subprocess.run(
                cmd, shell=True, cwd=WORKDIR, capture_output=True,
                timeout=SHELL_TIMEOUT, text=True, errors="replace",
            )
            out = (p.stdout or "") + (("\n" + p.stderr) if p.stderr else "")
            return p.returncode == 0, out[-8000:]
        if name == "read_file":
            path = str(args.get("path") or "")
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return True, f.read(200 * 1024)
        if name == "write_file":
            path = str(args.get("path") or "")
            content = str(args.get("content") or "")
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            return True, "已写入 %d 字节" % len(content)
        return False, "未知工具：" + name
    except subprocess.TimeoutExpired:
        return False, "命令超时（%ds）" % SHELL_TIMEOUT
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)


# ─────────────────────────── 一轮对话 ───────────────────────────

SYSTEM_PROMPT = (
    "你在一台 Linux 服务器上运行（用户不在旁边，手机端可能在后台）。"
    "能用工具就先动手确认环境，再给结论；命令输出要摘关键行。"
    "任务做完了要明确说结论；做不到要说清楚卡在哪一步。"
)


def stream_model(model_cfg, messages, session, on_reason=None, on_delta=None):
    """调 OpenAI 兼容接口，流式；返回 (assistant_text, tool_calls, error)。"""
    url = normalize_url(model_cfg.get("url")) + "/chat/completions"
    body = {
        "model": model_cfg.get("model") or "deepseek-chat",
        "messages": messages,
        "stream": True,
        "tools": TOOLS,
    }
    headers = {"Content-Type": "application/json"}
    if model_cfg.get("key"):
        headers["Authorization"] = "Bearer " + model_cfg["key"]
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    text, calls = "", {}
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            for raw in resp:
                if session.stop_flag:
                    return text, list(calls.values()), "用户停止"
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                chunk = line[5:].strip()
                if chunk == "[DONE]":
                    break
                try:
                    obj = json.loads(chunk)
                except Exception:
                    continue
                delta = (obj.get("choices") or [{}])[0].get("delta") or {}
                rc = delta.get("reasoning_content") or delta.get("reasoning")
                if rc:
                    text_reason = str(rc)
                    if on_reason:
                        on_reason(text_reason)
                piece = delta.get("content")
                if piece:
                    text += piece
                    if on_delta:
                        on_delta(piece)
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    slot = calls.setdefault(idx, {"id": "", "name": "", "args": ""})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["name"] += fn["name"]
                    if fn.get("arguments"):
                        slot["args"] += fn["arguments"]
        return text, list(calls.values()), ""
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:400]
        except Exception:
            pass
        return text, [], "模型接口 HTTP %s %s" % (e.code, detail)
    except Exception as e:
        return text, [], "%s: %s" % (type(e).__name__, e)


def run_turn(session, text, images, context, model_name):
    session.running = True
    session.stop_flag = False
    session.started_at = time.time()
    try:
        model_cfg = pick_model(model_name)
        if not model_cfg.get("key") and "localhost" not in (model_cfg.get("url") or ""):
            session.emit("turn.end", {"ok": False, "error": "引擎还没有可用的模型（缺 API Key）。请在 App 里推送模型。"})
            return
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        if context:
            messages.append({"role": "system", "content": "手机端带来的上下文：\n" + str(context)[:4000]})
        messages.append({"role": "user", "content": text})

        final_text = ""
        for turn in range(1, MAX_TURNS + 1):
            if session.stop_flag:
                session.emit("turn.end", {"ok": False, "error": "用户停止"})
                return
            if time.time() - session.started_at > TURN_TIMEOUT:
                session.emit("turn.end", {"ok": False, "error": "超过单轮时限 %ds" % TURN_TIMEOUT})
                return

            saw_reason = [False]

            def on_reason(piece):
                saw_reason[0] = True
                session.emit("reasoning", {"text": piece})

            def on_delta(piece):
                session.emit("delta", {"text": piece})

            assistant, calls, err = stream_model(model_cfg, messages, session, on_reason, on_delta)
            final_text += assistant
            if err:
                session.emit("turn.end", {"ok": False, "error": err})
                return
            if not calls:
                session.emit("turn.end", {"ok": True, "error": ""})
                return

            messages.append({
                "role": "assistant",
                "content": assistant or "",
                "tool_calls": [
                    {
                        "id": c["id"] or ("call_%d" % i),
                        "type": "function",
                        "function": {"name": c["name"], "arguments": c["args"] or "{}"},
                    }
                    for i, c in enumerate(calls)
                ],
            })
            for i, c in enumerate(calls):
                call_id = c["id"] or ("call_%d" % i)
                name = c["name"]
                try:
                    args = json.loads(c["args"] or "{}")
                except Exception:
                    args = {}
                session.emit("tool.request", {"callId": call_id, "tool": name, "args": args})
                ok, out = run_tool(name, args)
                session.emit("tool.result", {"callId": call_id, "ok": ok, "output": out[:4000]})
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": ("[OK]\n" if ok else "[FAILED]\n") + out[:6000],
                })
        session.emit("turn.end", {"ok": False, "error": "达到轮次上限（%d 轮）" % MAX_TURNS})
    except Exception:
        session.emit("turn.end", {"ok": False, "error": "引擎异常：" + traceback.format_exc()[-600:]})
    finally:
        session.running = False


# ─────────────────────────── HTTP ───────────────────────────

WEB_PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SheepFold 引擎</title>
<style>
 body{font:14px/1.6 -apple-system,system-ui,sans-serif;margin:0;background:#0f0f11;color:#e8e8e6}
 header{padding:14px 16px;border-bottom:1px solid #232327;display:flex;gap:10px;align-items:baseline}
 b{font-weight:600} .dim{color:#8a8f98} .ok{color:#4ED08A} .bad{color:#FF7B72}
 main{padding:12px 16px} .card{background:#17171a;border:1px solid #232327;border-radius:12px;
 padding:10px 12px;margin-bottom:10px} pre{white-space:pre-wrap;word-break:break-word;margin:0;
 font:12px/1.65 ui-monospace,Menlo,monospace;color:#c9ccd2;max-height:40vh;overflow:auto}
 .row{display:flex;gap:8px;align-items:center} .pill{border-radius:99px;padding:1px 8px;font-size:11px;
 background:#232327;color:#c9ccd2}
</style></head><body>
<header><b>SheepFold 引擎</b><span class="dim">__HOST__ · v__VER__</span>
<span class="dim" style="margin-left:auto">运行 __UP__</span></header>
<main id="m"></main>
<script>
async function load(){
  const r = await fetch('/v1/sessions', {headers:{'Authorization':'Bearer '+new URLSearchParams(location.search).get('token')}});
  const d = await r.json();
  let h='';
  for(const s of (d.sessions||[])){
    h += '<div class="card" onclick="openSession(\''+s.sessionId+'\')" style="cursor:pointer">'+
      '<div class="row"><b>'+(s.title||s.sessionId.slice(0,8))+'</b>'+
      '<span class="pill '+(s.running?'ok':'')+'">'+(s.running?'运行中':'空闲')+'</span>'+
      '<span class="dim">'+s.events+' 条事件 · seq '+s.lastSeq+'</span>'+
      '<span class="dim" style="margin-left:auto">点开 ›</span></div>'+
      '<pre>'+(s.preview||'（暂无内容）')+'</pre></div>';
  }
  document.getElementById('m').innerHTML = h || '<div class="card dim">还没有会话。手机端发一条就会出现在这里。</div>';
}
async function openSession(sid){
  const t = new URLSearchParams(location.search).get('token');
  const r = await fetch('/v1/session?sessionId='+encodeURIComponent(sid)+'&token='+t);
  const d = await r.json();
  let h = '<div class="card"><div class="row"><b>'+((d.title)||sid.slice(0,8))+'</b>'+
    '<span class="dim">seq '+d.seq+'</span>'+
    '<span class="dim" style="margin-left:auto" onclick="load()">‹ 返回列表</span></div>';
  for(const e of (d.events||[])){
    const txt = JSON.stringify(e.data||{}).slice(0,600);
    h += '<div style="margin-top:8px"><span class="pill">'+e.seq+' '+e.type+'</span>'+
      '<pre>'+(e.type==='delta'?((e.data&&e.data.text)||''):txt)+'</pre></div>';
  }
  h += '</div>';
  document.getElementById('m').innerHTML = h;
}
load(); setInterval(function(){ if(document.querySelector('.card')&&window.__detail) return; load(); }, 3000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "sheepfoldd/" + VERSION
    protocol_version = "HTTP/1.1"

    # ── 工具 ──
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization,Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _text(self, code, text, ctype="text/html; charset=utf-8"):
        body = text.encode("utf-8", "replace")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _authed(self, qs):
        if not TOKEN:
            return True
        hdr = self.headers.get("Authorization") or ""
        if hdr == "Bearer " + TOKEN:
            return True
        return (qs.get("token") or [""])[0] == TOKEN

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8", "replace") or "{}")
        except Exception:
            return {}

    # ── 路由 ──
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        path = unquote(u.path).rstrip("/") or "/"
        if path in ("/ping", "/health"):
            return self._json(200, {
                "ok": True, "name": "sheepfoldd", "version": VERSION,
                "os": sys.platform, "host": os.uname().nodename if hasattr(os, "uname") else "",
                "uptimeSec": int(time.time() - START),
                "sessions": len(_sessions),
                "maxTurns": MAX_TURNS,
            })
        if not self._authed(qs):
            return self._json(401, {"ok": False, "error": "unauthorized"})

        if path == "/":
            html = WEB_PAGE.replace("__HOST__", os.environ.get("HOSTNAME", "")).replace(
                "__VER__", VERSION).replace("__UP__", "%d 分钟" % ((time.time() - START) // 60))
            return self._text(200, html)

        if path == "/v1/models":
            return self._json(200, load_models())

        if path == "/v1/sessions":
            with _lock:
                out = [{
                    "sessionId": s.sid, "title": s.title, "events": len(s.events), "lastSeq": s.seq,
                    "lastAt": int(s.last_at), "preview": s.preview, "running": s.running,
                } for s in _sessions.values()]
            out.sort(key=lambda x: x["lastAt"], reverse=True)
            return self._json(200, {"ok": True, "sessions": out})

        if path == "/v1/session":
            sid = (qs.get("sessionId") or [""])[0]
            s = _sessions.get(sid)
            if s is None:
                return self._json(404, {"ok": False, "error": "no such session"})
            with _lock:
                evs = s.events[-200:]
            return self._json(200, {
                "ok": True, "sessionId": s.sid, "title": s.title,
                "running": s.running, "seq": s.seq, "turns": s.turns[-20:], "events": evs,
            })

        if path == "/v1/history":
            sid = (qs.get("sessionId") or [""])[0]
            s = _sessions.get(sid)
            return self._json(200, {"ok": True, "turns": (s.turns if s else [])})

        if path == "/v1/context":
            sid = (qs.get("sessionId") or [""])[0]
            s = _sessions.get(sid)
            hist = []
            if s:
                for t in s.turns[-6:]:
                    hist.append({"role": "user", "text": t.get("user", "")})
                    hist.append({"role": "assistant", "text": t.get("assistant", "")})
            return self._json(200, {"ok": True, "messages": hist})

        if path == "/v1/events":
            sid = (qs.get("sessionId") or [""])[0]
            try:
                from_seq = int((qs.get("fromSeq") or ["0"])[0])
            except Exception:
                from_seq = 0
            if not sid:
                return self._json(400, {"ok": False, "error": "缺少 sessionId"})
            return self._stream(sid, max(1, from_seq))

        return self._json(404, {"ok": False, "error": "not found: " + path})

    def do_POST(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        path = unquote(u.path).rstrip("/") or "/"
        if not self._authed(qs):
            return self._json(401, {"ok": False, "error": "unauthorized"})
        body = self._body()

        if path == "/v1/turn.start":
            sid = str(body.get("sessionId") or "").strip()
            text = str(body.get("text") or "")
            if not sid or not text.strip():
                return self._json(400, {"ok": False, "error": "缺少 sessionId 或 text"})
            s = get_session(sid)
            if s.running:
                return self._json(409, {"ok": False, "error": "BUSY"})
            s.turns.append({"id": len(s.turns) + 1, "user": text, "assistant": ""})
            save_session(s)
            threading.Thread(
                target=run_turn,
                args=(s, text, body.get("images") or [], body.get("context") or "", body.get("model")),
                daemon=True,
            ).start()
            return self._json(200, {"ok": True, "sessionId": sid, "seq": s.seq})

        if path == "/v1/stop":
            sid = str(body.get("sessionId") or "").strip()
            s = _sessions.get(sid)
            if s:
                s.stop_flag = True
            return self._json(200, {"ok": True})

        if path == "/v1/session.adopt":
            sid = str(body.get("sessionId") or "").strip()
            s = get_session(sid)
            for t in body.get("turns") or []:
                s.turns.append({"id": t.get("id") or len(s.turns) + 1,
                                "user": t.get("user") or "", "assistant": t.get("assistant") or ""})
            return self._json(200, {"ok": True, "adopted": len(body.get("turns") or [])})

        if path == "/v1/models":
            data = save_models(body)
            return self._json(200, {"ok": True, "models": data.get("models"), "default": data.get("default")})

        return self._json(404, {"ok": False, "error": "not found: " + path})

    def _stream(self, sid, from_seq):
        s = get_session(sid)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self._cors()
        self.end_headers()

        q = queue.Queue()
        with _lock:
            s.subscribers.append(q)
            backlog = s.since(from_seq)

        def write_ev(ev):
            payload = json.dumps(ev["data"], ensure_ascii=False)
            chunk = "id: %d\nevent: %s\ndata: %s\n\n" % (ev["seq"], ev["type"], payload)
            self.wfile.write(chunk.encode())
            self.wfile.flush()

        try:
            for ev in backlog:
                write_ev(ev)
            # 心跳 15s：手机端断线能及时发现；持续到 turn.end 或客户端断开
            while True:
                try:
                    ev = q.get(timeout=15)
                    write_ev(ev)
                    if ev["type"] == "turn.end":
                        break
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    if not s.running and not s.events:
                        break
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with _lock:
                if q in s.subscribers:
                    s.subscribers.remove(q)

    def log_message(self, fmt, *args):
        if os.environ.get("SF_QUIET"):
            return
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))


def main():
    global PORT, HOST, TOKEN
    load_sessions()
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a in ("--port", "-p") and i + 1 < len(args):
            PORT = int(args[i + 1])
        elif a == "--host" and i + 1 < len(args):
            HOST = args[i + 1]
        elif a in ("--token", "-t") and i + 1 < len(args):
            TOKEN = args[i + 1]
        elif a in ("--data", "-d") and i + 1 < len(args):
            global DATA
            DATA = args[i + 1]
        elif a in ("--version", "-v"):
            print("sheepfoldd " + VERSION)
            return
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    sys.stderr.write("sheepfoldd %s on %s:%d (token %s)\n" % (
        VERSION, HOST, PORT, "set" if TOKEN else "off"))
    srv.serve_forever()


if __name__ == "__main__":
    main()
