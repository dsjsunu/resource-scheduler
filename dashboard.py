#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""调度器的内存看板：看清谁占着内存，关掉它让排队的任务开跑。

问题：队列卡在"内存不足"，但资源管理器按进程列、看不出是哪个应用占的，也不知道差多少；
修改时间：2026-12-01

做法：按进程名聚合（5 个 chrome 只算一条），只显示占用前 N 名；
     直接读调度器的 state.json，显示队列在等什么、还差多少；
     点一下结束整个应用，worker 会在下一轮轮询时自动开跑。

只监听 127.0.0.1，不对外网开放。

用法：
  python dashboard.py [--port 8770] [--state .scheduler/state.json] [--no-kill]
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None

ROOT = Path(__file__).resolve().parent
DEFAULT_STATE = ROOT / ".scheduler" / "state.json"
MEM_FLOOR_MB = int(os.environ.get("SCHED_MEM_FLOOR_MB", os.environ.get("DSH_SCHED_MEM_FLOOR_MB", "1200")))

# 结束这些会让系统或桌面出问题
BLOCKED = {
    "system", "idle", "registry", "memory compression", "csrss", "wininit", "winlogon",
    "services", "lsass", "smss", "dwm", "fontdrvhost", "svchost", "msmpeng", "sppsvc",
    "audiodg", "wmiprvse", "memcompression", "secure system", "system idle process", "searchhost", "shellexperiencehost", "startmenuexperiencehost",
    "textinputhost", "securityhealthservice", "lsaiso", "nissrv", "deepseek harness",
}
# 结束这些可能丢未保存内容，或会打断正在跑的调度任务
CAUTION = {"explorer", "code", "devenv", "idea64", "pycharm64", "sublime_text", "notepad",
           "windowsterminal", "powershell", "pwsh", "cmd", "python", "pythonw", "node",
           "java", "javafop", "java_x", "jrun", "msedgewebview2"}


def now() -> str:
    return datetime.now().strftime("%H:%M:%S")


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    """原子写：先写临时文件再替换，避免和调度器同时写时读到半份状态。"""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def memory() -> dict:
    if psutil is None:
        return {"total_mb": 0, "available_mb": 0}
    vm = psutil.virtual_memory()
    return {"total_mb": int(vm.total // 1048576), "available_mb": int(vm.available // 1048576),
            "percent": round(vm.percent, 1)}


def scheduler_pids(state: dict) -> set[int]:
    """调度器自己的 worker 和正在跑的作业，不能被当成"可关的程序"。"""
    pids = {int(state.get("worker_pid") or 0)}
    for job in state.get("jobs", []):
        if job.get("status") == "running":
            pids.add(int(job.get("pid") or 0))
    return {pid for pid in pids if pid}


def apps(limit: int, state: dict) -> list[dict]:
    if psutil is None:
        return []
    protected = scheduler_pids(state)
    # 看板自己的祖先链也要保护：结束它们等于把正在跑的会话一起关掉
    me = os.getpid()
    try:
        for parent in psutil.Process(me).parents():
            protected.add(parent.pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    grouped: dict[str, dict] = {}
    for proc in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            info = proc.info
            name = (info.get("name") or "?").strip()
            # 问题：进程名带 .exe，屏蔽名单里写的是不带后缀的名字，导致 svchost 被当成可关程序；
            # 修改时间：2026-12-01
            key = name.lower()
            if key.endswith(".exe"):
                key = key[:-4]
            mem = info.get("memory_info")
            mb = int(mem.rss // 1048576) if mem else 0
            entry = grouped.setdefault(key, {"name": name, "mb": 0, "count": 0, "pids": [],
                                             "protected": False, "self": False})
            entry["mb"] += mb
            entry["count"] += 1
            entry["pids"].append(info["pid"])
            if info["pid"] in protected:
                entry["protected"] = True
            if info["pid"] == me:
                entry["self"] = True
        except (psutil.NoSuchProcess, psutil.AccessDenied, KeyError):
            continue

    rows = []
    for key, entry in grouped.items():
        if entry["mb"] <= 0:
            continue
        if entry["self"]:
            tier = "self"
        elif entry["protected"]:
            tier = "protected"
        elif key in BLOCKED:
            tier = "blocked"
        elif key in CAUTION:
            tier = "caution"
        else:
            tier = "free"
        rows.append({"name": entry["name"], "key": key, "mb": entry["mb"], "count": entry["count"],
                     "pids": entry["pids"], "tier": tier})
    rows.sort(key=lambda row: row["mb"], reverse=True)
    return rows[:limit]


def order_key(job: dict):
    """和调度器一致的派发顺序：手动 rank 优先，其余按优先级和创建时间。"""
    rank = job.get("rank")
    if rank is None:
        return (1, 0, -int(job.get("priority", 50)), job.get("created", ""))
    return (0, int(rank), -int(job.get("priority", 50)), job.get("created", ""))


def queue(state: dict) -> dict:
    jobs = state.get("jobs", [])
    running = [job for job in jobs if job.get("status") == "running"]
    queued = sorted([job for job in jobs if job.get("status") == "queued"], key=order_key)

    def view(job: dict, index: int | None = None) -> dict:
        return {"id": job.get("id"), "name": job.get("name"), "status": job.get("status"),
                "stage": job.get("stage_name") or job.get("stage"),
                "pages": (job.get("live") or {}).get("pages", 0),
                "peak_mb": (job.get("live") or {}).get("peak_mb", 0),
                "waiting_for": job.get("waiting_for", ""),
                "expect_mb": (job.get("expect") or {}).get("peak_mem_mb"),
                "rank": job.get("rank"), "index": index}

    need = 0
    for job in running + queued:
        expect = (job.get("expect") or {}).get("peak_mem_mb") or 0
        need = max(need, int(expect * 1.15) + MEM_FLOOR_MB)
    return {
        "worker": bool(state.get("worker_pid")),
        "running": [view(job) for job in running],
        "queued": [view(job, i) for i, job in enumerate(queued)],
        "need_mb": need,
    }


class Handler(BaseHTTPRequestHandler):
    state_path: Path = DEFAULT_STATE
    allow_kill: bool = True

    def log_message(self, *args):  # 静音访问日志
        pass

    def _send(self, code: int, body: bytes, content_type: str):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/snapshot"):
            state = read_json(self.state_path, {})
            mem = memory()
            data = {"time": now(), "memory": mem, "floor_mb": MEM_FLOOR_MB,
                    "queue": queue(state), "apps": apps(12, state),
                    "can_kill": self.allow_kill}
            self._send(200, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")

    def do_POST(self):
        if self.path.startswith("/api/reorder"):
            length = int(self.headers.get("Content-Length") or 0)
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                payload = {}
            order = [str(x) for x in (payload.get("order") or [])]
            if not order:
                self._send(400, b'{"ok": false, "error": "empty order"}', "application/json")
                return
            state = read_json(self.state_path, {}) or {}
            by_id = {job.get("id"): job for job in state.get("jobs", [])}
            applied = 0
            for index, job_id in enumerate(order):
                job = by_id.get(job_id)
                if job and job.get("status") == "queued":
                    job["rank"] = index
                    applied += 1
            write_json(self.state_path, state)
            body = json.dumps({"ok": True, "applied": applied}, ensure_ascii=False).encode()
            self._send(200, body, "application/json; charset=utf-8")
            return
        if not self.path.startswith("/api/kill"):
            self._send(404, b"{}", "application/json")
            return
        if not self.allow_kill:
            self._send(403, json.dumps({"ok": False, "error": "看板以 --no-kill 启动，只读"}).encode(),
                       "application/json; charset=utf-8")
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            payload = {}
        key = str(payload.get("key") or "").lower()
        confirm = str(payload.get("confirm") or "")
        if psutil is None:
            self._send(500, json.dumps({"ok": False, "error": "psutil 不可用"}).encode(),
                       "application/json; charset=utf-8")
            return
        state = read_json(self.state_path, {})
        protected = scheduler_pids(state)
        # 结束请求不受"只显示前 N 名"的限制：按 key 在全量进程里找
        target = next((row for row in apps(10000, state) if row["key"] == key), None)
        if target is None:
            self._send(404, json.dumps({"ok": False, "error": "进程已退出"}).encode(),
                       "application/json; charset=utf-8")
            return
        if target["tier"] in ("blocked", "protected", "self"):
            self._send(403, json.dumps({"ok": False, "error": "该进程受保护，不能从这里结束"}).encode(),
                       "application/json; charset=utf-8")
            return
        if confirm != target["name"]:
            self._send(400, json.dumps({"ok": False, "error": "确认名称不匹配"}).encode(),
                       "application/json; charset=utf-8")
            return
        killed = 0
        for pid in target["pids"]:
            if pid in protected:
                continue
            try:
                proc = psutil.Process(pid)
                proc.terminate()
                killed += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        for pid in target["pids"]:
            if pid in protected:
                continue
            try:
                psutil.Process(pid).wait(timeout=3)
            except (psutil.TimeoutExpired, psutil.NoSuchProcess, psutil.AccessDenied):
                try:
                    psutil.Process(pid).kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        body = json.dumps({"ok": True, "killed": killed, "name": target["name"]}, ensure_ascii=False)
        self._send(200, body.encode("utf-8"), "application/json; charset=utf-8")


PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>调度器 · 内存看板</title>
<style>
  :root{
    --paper:#f1efea; --paper-2:#e8e5de; --ink:#0a0a0b;
    --body:#2c2b2c; --helper:#68625a;
    --line:#b7b5b2; --line-subtle:#d1cfcb; --strong:#7e7d7b;
    --accent:#111111; --accent-soft:#d8d2c6; --rust:#7a3f22;
    --serif:'Source Serif 4','Noto Serif SC','Songti SC','STSong',Georgia,serif;
    --display:'Playfair Display','Noto Serif SC','Songti SC',serif;
    --sans:'Noto Sans SC','PingFang SC','Microsoft YaHei',system-ui,sans-serif;
    --mono:'IBM Plex Mono',ui-monospace,'SF Mono',Menlo,monospace;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--paper);color:var(--body);font-family:var(--sans);
    font-size:14px;line-height:1.55;-webkit-font-smoothing:antialiased}
  .wrap{max-width:1040px;margin:0 auto;padding:56px 28px 80px}
  header{display:flex;align-items:flex-end;justify-content:space-between;
    padding-bottom:14px;border-bottom:3px double var(--line);margin-bottom:38px}
  .eyebrow{font-family:var(--mono);font-size:9.5px;letter-spacing:.34em;text-transform:uppercase;
    color:var(--helper)}
  h1{font-family:var(--display);font-size:31px;font-weight:600;letter-spacing:.01em;
    margin:10px 0 0;color:var(--ink)}
  .stamp{font-family:var(--mono);font-size:11px;color:var(--helper);font-variant-numeric:tabular-nums}
  .big{display:grid;grid-template-columns:auto 1fr;gap:44px;align-items:end;margin-bottom:40px}
  .num{font-family:var(--display);font-size:64px;line-height:.94;letter-spacing:-.02em;color:var(--ink);
    font-variant-numeric:tabular-nums}
  .num small{font-family:var(--sans);font-size:11px;font-weight:500;letter-spacing:.2em;
    text-transform:uppercase;color:var(--helper);margin-left:10px}
  .sub{font-family:var(--mono);font-size:11.5px;color:var(--helper);margin-top:12px;
    font-variant-numeric:tabular-nums}
  .meter{width:100%}
  .track{height:8px;background:var(--paper-2);border:1px solid var(--line-subtle);
    overflow:hidden;display:flex}
  .seg{height:100%;flex:0 0 auto}
  .seg.others{background:var(--ink)}
  .seg.floor{background:var(--accent-soft)}
  .legend{display:flex;gap:20px;margin-top:11px;font-size:11px;color:var(--helper);flex-wrap:wrap}
  .dot{display:inline-block;width:7px;height:7px;margin-right:6px;vertical-align:1px}
  .cols{display:grid;grid-template-columns:320px 1fr;gap:48px}
  @media (max-width:820px){.cols{grid-template-columns:1fr;gap:34px}.big{grid-template-columns:1fr;gap:20px}}
  .card{background:transparent}
  .card h2{margin:0;padding:0 0 10px;border-bottom:1px solid var(--line);
    font-family:var(--mono);font-size:9.5px;letter-spacing:.3em;text-transform:uppercase;
    color:var(--helper);font-weight:500}
  .job{padding:15px 0;border-bottom:1px solid var(--line-subtle)}
  .job:last-child{border-bottom:0}
  .job .name{font-family:var(--serif);font-size:15px;font-weight:600;color:var(--ink);
    margin-bottom:3px;word-break:break-all}
  .job .meta{font-family:var(--mono);font-size:10.5px;color:var(--helper);
    font-variant-numeric:tabular-nums;margin-top:5px}
  .job .why{font-size:12px;color:var(--rust);margin-top:7px;line-height:1.5}
  .empty{padding:18px 0;color:var(--helper);font-size:12.5px;font-style:italic;
    font-family:var(--serif)}
  .qrow{display:flex;gap:8px;align-items:flex-start;padding:12px 6px 12px 2px;
    border-bottom:1px solid var(--line-subtle);cursor:grab}
  .qrow:last-child{border-bottom:0}
  .qrow:hover{background:rgba(10,10,11,.03)}
  .qrow.dragging{opacity:.35}
  .qrow .idx{font-family:var(--mono);font-size:11px;color:var(--helper);width:16px;
    text-align:right;flex:0 0 auto;padding-top:2px}
  .qrow.next .idx{color:var(--ink);font-weight:600}
  .qrow .grip{color:var(--line);font-size:12px;line-height:1.4;flex:0 0 auto;user-select:none}
  .qrow .qbody{flex:1;min-width:0}
  .qrow .name{font-family:var(--serif);font-size:14px;font-weight:600;color:var(--ink);
    word-break:break-all}
  .qrow .meta{font-family:var(--mono);font-size:10px;color:var(--helper);margin-top:3px}
  .qrow .why{font-size:11.5px;color:var(--rust);margin-top:4px}
  .qrow .qmove{display:flex;flex-direction:column;gap:2px;flex:0 0 auto}
  .qrow .qmove button{padding:0 6px;line-height:1.3;font-size:9px;border-radius:2px}
  .qrun{padding:12px 0;border-bottom:1px solid var(--line-subtle)}
  .qrun .name{font-family:var(--serif);font-size:14px;font-weight:600;color:var(--ink)}
  .qrun .meta{font-family:var(--mono);font-size:10px;color:var(--green);margin-top:3px}
  .qhead{display:flex;justify-content:space-between;align-items:baseline;margin-top:14px;
    font-family:var(--mono);font-size:9px;letter-spacing:.16em;text-transform:uppercase;
    color:var(--helper)}
  table{width:100%;border-collapse:collapse}
  td{padding:11px 0;border-bottom:1px solid var(--line-subtle);vertical-align:middle}
  tr:last-child td{border-bottom:0}
  .rname{font-family:var(--serif);font-size:14px;color:var(--ink);white-space:nowrap}
  .cnt{font-family:var(--mono);font-size:10px;color:var(--helper);margin-left:8px;
    font-variant-numeric:tabular-nums}
  .mb{text-align:right;white-space:nowrap;width:92px;font-family:var(--mono);font-size:12px;
    color:var(--ink);font-variant-numeric:tabular-nums}
  .barcell{width:36%;padding-right:18px}
  .minibar{height:5px;background:var(--paper-2);border:1px solid var(--line-subtle);overflow:hidden}
  .minibar span{display:block;height:100%;background:var(--ink);opacity:.72}
  .act{text-align:right;width:104px;white-space:nowrap}
  button{font-family:var(--sans);font-size:12px;padding:5px 12px;border-radius:3px;
    border:1px solid var(--line);background:transparent;color:var(--ink);cursor:pointer;
    transition:background .15s,color .15s,border-color .15s;white-space:nowrap}
  button:hover{background:var(--ink);border-color:var(--ink);color:var(--paper)}
  button:disabled{opacity:.3;cursor:not-allowed;background:transparent;color:var(--helper);
    border-color:var(--line-subtle)}
  .tag{font-family:var(--mono);font-size:9px;letter-spacing:.1em;color:var(--helper);
    border:1px solid var(--line);border-radius:2px;padding:1px 5px;margin:0 10px 0 8px;white-space:nowrap}
  .tag.warn{color:var(--rust);border-color:#d6bfae}
  footer{margin-top:38px;padding-top:14px;border-top:1px solid var(--line);
    color:var(--helper);font-size:11.5px;display:flex;justify-content:space-between;
    gap:20px;flex-wrap:wrap}
  dialog{border:1px solid var(--line);border-radius:3px;padding:26px 28px;max-width:380px;
    background:var(--paper);box-shadow:0 24px 60px -30px rgba(10,10,11,.5)}
  dialog::backdrop{background:rgba(10,10,11,.28)}
  dialog h3{margin:0 0 10px;font-family:var(--display);font-size:17px;font-weight:600;color:var(--ink)}
  dialog p{margin:0 0 20px;color:var(--helper);font-size:12.5px;line-height:1.6}
  .row{display:flex;gap:10px;justify-content:flex-end}
  .danger{background:var(--rust);border-color:var(--rust);color:#fff}
  .danger:hover{background:#63321b;border-color:#63321b;color:#fff}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <div class="eyebrow">Scheduler · Memory</div>
      <h1>谁在占着内存</h1>
    </div>
    <div class="stamp" id="stamp">连接中…</div>
  </header>

  <section class="big">
    <div>
      <div class="num"><span id="avail">—</span><small>MB 可用</small></div>
      <div class="sub" id="sub">共 — GB</div>
    </div>
    <div class="meter">
      <div class="track" id="track"></div>
      <div class="legend">
        <span><i class="dot" style="background:var(--ink)"></i>已用</span>
        <span><i class="dot" style="background:var(--accent-soft)"></i>保留地板（留给系统和你）</span>
        <span><i class="dot" style="background:var(--paper-2);border:1px solid var(--line-subtle)"></i>可分配</span>
      </div>
    </div>
  </section>

  <div class="cols">
    <section class="card">
      <h2>队列</h2>
      <div id="jobs"><div class="empty">读取中…</div></div>
    </section>

    <section class="card">
      <h2>谁在占内存</h2>
      <table><tbody id="rows"><tr><td class="empty">读取中…</td></tr></tbody></table>
    </section>
  </div>

  <footer>
    <span>按应用聚合，只显示前 12 名；结束应用后队列会在 5–10 秒内自动重试。</span>
    <span><a href="http://127.0.0.1:8771/" style="color:inherit">会话状态 →</a> <span id="mode"></span></span>
  </footer>
</div>

<dialog id="confirm">
  <h3 id="cTitle">结束应用</h3>
  <p id="cText"></p>
  <div class="row">
    <button id="cCancel">取消</button>
    <button id="cOk" class="danger">结束它</button>
  </div>
</dialog>

<script>
let pending = null;
const $ = (id) => document.getElementById(id);
const fmt = (n) => Math.round(n).toLocaleString();

function seg(cls, pct) {
  return `<div class="seg ${cls}" style="width:${pct}%"></div>`;
}

function bar(total, avail, floor) {
  // 用「总量 = 已用 + 可分配」来画：地板属于可分配里被预定的那一段，不是已用。
  const p = (v) => Math.max(0, Math.min(100, (v / total) * 100));
  const used = total - avail;
  const reserved = Math.min(floor, avail);
  return seg('others', p(used)) + seg('floor', p(reserved));
}

function render(data) {
  if (typeof DRAGGING !== 'undefined' && DRAGGING) return;  // 拖动时别被自动刷新打断
  const m = data.memory;
  const used = m.total_mb - m.available_mb;
  $('avail').textContent = fmt(m.available_mb);
  $('sub').textContent = `共 ${(m.total_mb / 1024).toFixed(1)} GB · 已用 ${fmt(used)} MB · ${m.percent}%`
    + (data.queue.need_mb ? ` · 排队任务要 ${fmt(data.queue.need_mb)} MB` : '');
  $('track').innerHTML = bar(m.total_mb, m.available_mb, data.floor_mb);
  $('stamp').textContent = `刷新 ${data.time}`;
  $('mode').textContent = data.can_kill ? '' : '只读模式（--no-kill）';

  const running = data.queue.running || [];
  const queued = data.queue.queued || [];
  const runHtml = running.map((j) => `
    <div class="qrun">
      <div class="name">${j.name}</div>
      <div class="meta">正在跑 · ${j.stage || ''}${j.pages ? ' · ' + j.pages + ' 页' : ''}${j.peak_mb ? ' · 峰值 ' + j.peak_mb + 'MB' : ''}</div>
    </div>`).join('');
  const queuedHtml = queued.length ? `
    <div class="qhead"><span>等待指派</span><span>拖动或点箭头改顺序</span></div>
    ${queued.map((j) => `
      <div class="qrow ${j.index === 0 ? 'next' : ''}" draggable="true" data-id="${j.id}">
        <span class="idx">${j.index + 1}</span>
        <span class="grip">⠿</span>
        <div class="qbody">
          <div class="name">${j.name}</div>
          <div class="meta">${j.status}${j.stage ? ' · ' + j.stage : ''}${j.expect_mb ? ' · 预期 ' + j.expect_mb + 'MB' : ''}</div>
          ${j.waiting_for ? `<div class="why">${j.waiting_for}</div>` : ''}
        </div>
        <div class="qmove">
          <button class="up" data-id="${j.id}" ${j.index === 0 ? 'disabled' : ''}>▲</button>
          <button class="down" data-id="${j.id}" ${j.index === queued.length - 1 ? 'disabled' : ''}>▼</button>
        </div>
      </div>`).join('')}` : '';
  $('jobs').innerHTML = (runHtml + queuedHtml)
    || '<div class="empty">队列空闲，没有等待中的任务。</div>';
  bindQueue();

  const top = Math.max(1, ...data.apps.map((a) => a.mb));
  $('rows').innerHTML = data.apps.map((a) => {
    const tag = a.tier === 'blocked' ? '<span class="tag">受保护</span>'
      : a.tier === 'protected' ? '<span class="tag">调度中</span>'
      : a.tier === 'caution' ? '<span class="tag warn">谨慎</span>' : '';
    const disabled = ['blocked', 'protected', 'self'].includes(a.tier) || !data.can_kill;
    return `<tr>
      <td class="rname">${a.name}${a.count > 1 ? `<span class="cnt">${a.count} 个进程</span>` : ''}${tag}</td>
      <td class="barcell"><div class="minibar"><span style="width:${(a.mb / top) * 100}%"></span></div></td>
      <td class="mb">${fmt(a.mb)} MB</td>
      <td class="act"><button ${disabled ? 'disabled' : ''} data-key="${a.key}" data-name="${a.name}" data-mb="${a.mb}" data-count="${a.count}">结束</button></td>
    </tr>`;
  }).join('') || '<tr><td class="empty">读不到进程列表</td></tr>';

  document.querySelectorAll('button[data-key]').forEach((btn) => {
    btn.onclick = () => {
      pending = { key: btn.dataset.key, name: btn.dataset.name };
      const count = Number(btn.dataset.count || 1);
      $('cTitle').textContent = `结束 ${btn.dataset.name}`;
      $('cText').textContent = `将结束 ${count} 个进程，约释放 ${fmt(btn.dataset.mb)} MB。未保存的内容会丢失。`;
      $('confirm').showModal();
    };
  });
}

async function tick() {
  try {
    const res = await fetch('/api/snapshot', { cache: 'no-store' });
    render(await res.json());
  } catch (e) {
    $('stamp').textContent = '连接断开，重试中…';
  }
}

$('cCancel').onclick = () => $('confirm').close();
$('cOk').onclick = async () => {
  if (!pending) return;
  $('confirm').close();
  await fetch('/api/kill', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ key: pending.key, confirm: pending.name })
  });
  pending = null;
  setTimeout(tick, 800);
};

let DRAGGING = false;

function queueIds() {
  return [...document.querySelectorAll('#jobs .qrow')].map((row) => row.dataset.id);
}

async function commitOrder(ids) {
  DRAGGING = false;
  await fetch('/api/reorder', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ order: ids })
  });
  setTimeout(tick, 400);
}

function bindQueue() {
  const rows = [...document.querySelectorAll('#jobs .qrow')];
  rows.forEach((row) => {
    row.ondragstart = (e) => {
      DRAGGING = true;
      row.classList.add('dragging');
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', row.dataset.id);
    };
    row.ondragend = () => { row.classList.remove('dragging'); DRAGGING = false; };
    row.ondragover = (e) => {
      e.preventDefault();
      const box = row.getBoundingClientRect();
      const after = (e.clientY - box.top) > box.height / 2;
      const dragged = document.querySelector('.qrow.dragging');
      if (!dragged || dragged === row) return;
      row.parentNode.insertBefore(dragged, after ? row.nextSibling : row);
    };
    row.ondrop = (e) => { e.preventDefault(); commitOrder(queueIds()); };
  });

  document.querySelectorAll('#jobs .qmove button').forEach((btn) => {
    btn.onclick = (e) => {
      e.stopPropagation();
      const ids = queueIds();
      const at = ids.indexOf(btn.dataset.id);
      const to = btn.classList.contains('up') ? at - 1 : at + 1;
      if (at < 0 || to < 0 || to >= ids.length) return;
      [ids[at], ids[to]] = [ids[to], ids[at]];
      commitOrder(ids);
    };
  });
}

tick();
setInterval(tick, 2500);
</script>
</body>
</html>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="调度器内存看板")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--state", default=str(DEFAULT_STATE))
    parser.add_argument("--no-kill", action="store_true", help="只读模式，禁用结束进程")
    args = parser.parse_args()

    if psutil is None:
        print("psutil 不可用，只能显示队列；安装：pip install psutil", file=sys.stderr)

    Handler.state_path = Path(args.state).resolve()
    Handler.allow_kill = not args.no_kill

    port = args.port
    for _ in range(6):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            port += 1
    else:
        print("找不到可用端口", file=sys.stderr)
        return 1

    print(f"内存看板: http://127.0.0.1:{port}/  (Ctrl+C 退出)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
