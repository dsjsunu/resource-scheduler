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
    "audiodg", "wmiprvse", "searchhost", "shellexperiencehost", "startmenuexperiencehost",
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


def queue(state: dict) -> dict:
    jobs = state.get("jobs", [])
    active = [job for job in jobs if job.get("status") in ("queued", "running")]
    need = 0
    for job in active:
        expect = (job.get("expect") or {}).get("peak_mem_mb") or 0
        need = max(need, int(expect * 1.15) + MEM_FLOOR_MB)
    return {
        "worker": bool(state.get("worker_pid")),
        "jobs": [{"id": job.get("id"), "name": job.get("name"), "status": job.get("status"),
                  "stage": job.get("stage_name") or job.get("stage"),
                  "pages": (job.get("live") or {}).get("pages", 0),
                  "peak_mb": (job.get("live") or {}).get("peak_mb", 0),
                  "waiting_for": job.get("waiting_for", ""),
                  "expect_mb": (job.get("expect") or {}).get("peak_mem_mb")}
                 for job in active],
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
    --bg:#f7f7f5; --card:#fff; --line:#e3e1dc; --ink:#111; --dim:#6b6760;
    --accent:#002FA7; --warn:#b4552c; --ok:#2e6b4f; --bar:#e9e7e2;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--ink);
    font-family:"Inter","PingFang SC","Microsoft YaHei",system-ui,sans-serif;
    font-size:14px;line-height:1.5;-webkit-font-smoothing:antialiased}
  .wrap{max-width:1080px;margin:0 auto;padding:40px 24px 64px}
  header{display:flex;align-items:baseline;justify-content:space-between;margin-bottom:26px}
  h1{margin:0;font-size:19px;letter-spacing:.02em;font-weight:650}
  .stamp{color:var(--dim);font-size:12px;font-variant-numeric:tabular-nums}
  .big{display:grid;grid-template-columns:auto 1fr;gap:36px;align-items:end;
    background:var(--card);border:1px solid var(--line);border-radius:14px;padding:26px 28px;margin-bottom:18px}
  .num{font-size:56px;line-height:1;font-weight:600;font-variant-numeric:tabular-nums;letter-spacing:-.02em}
  .num small{font-size:16px;font-weight:500;color:var(--dim);margin-left:6px;letter-spacing:0}
  .sub{color:var(--dim);font-size:12.5px;margin-top:10px}
  .meter{width:100%}
  .track{height:10px;border-radius:6px;background:var(--bar);overflow:hidden;display:flex}
  .seg{height:100%;flex:0 0 auto}
  .seg.others{background:#b9b4aa}
  .seg.floor{background:#dcd8d0}
  .seg.ours{background:var(--accent)}
  .legend{display:flex;gap:18px;margin-top:10px;font-size:11.5px;color:var(--dim);flex-wrap:wrap}
  .dot{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:6px;vertical-align:1px}
  .cols{display:grid;grid-template-columns:340px 1fr;gap:18px}
  @media (max-width:820px){.cols{grid-template-columns:1fr}.big{grid-template-columns:1fr;gap:18px}}
  .card{background:var(--card);border:1px solid var(--line);border-radius:14px;overflow:hidden}
  .card h2{margin:0;padding:16px 20px;font-size:12px;letter-spacing:.14em;text-transform:uppercase;
    color:var(--dim);font-weight:600;border-bottom:1px solid var(--line);font-family:ui-monospace,monospace}
  .job{padding:16px 20px;border-bottom:1px solid var(--line)}
  .job:last-child{border-bottom:0}
  .job .name{font-weight:600;margin-bottom:4px;word-break:break-all}
  .job .why{color:var(--warn);font-size:12.5px;margin-top:6px}
  .job .meta{color:var(--dim);font-size:12px;font-variant-numeric:tabular-nums}
  .empty{padding:22px 20px;color:var(--dim);font-size:13px}
  table{width:100%;border-collapse:collapse}
  td{padding:10px 14px;border-bottom:1px solid var(--line);vertical-align:middle}
  tr:last-child td{border-bottom:0}
  .rname{font-weight:550;white-space:nowrap}
  .cnt{color:var(--dim);font-size:11.5px;margin-left:6px;font-variant-numeric:tabular-nums}
  .mb{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap;width:86px;font-weight:550}
  .barcell{width:38%}
  .minibar{height:6px;background:var(--bar);border-radius:3px;overflow:hidden}
  .minibar span{display:block;height:100%;background:#b9b4aa}
  .act{text-align:right;width:104px;white-space:nowrap}
  button{font:inherit;font-size:12px;padding:5px 12px;border-radius:7px;border:1px solid var(--line);
    background:#fff;color:var(--ink);cursor:pointer;transition:.15s;white-space:nowrap}
  button:hover{border-color:var(--accent);color:var(--accent)}
  button:disabled{opacity:.35;cursor:not-allowed;border-color:var(--line);color:var(--dim)}
  .tag{font-family:ui-monospace,monospace;font-size:10px;letter-spacing:.08em;color:var(--dim);
    border:1px solid var(--line);border-radius:4px;padding:1px 5px;margin-left:8px;white-space:nowrap}
  .tag.warn{color:var(--warn);border-color:#e3c9bb}
  footer{margin-top:22px;color:var(--dim);font-size:12px;display:flex;justify-content:space-between;gap:20px;flex-wrap:wrap}
  dialog{border:1px solid var(--line);border-radius:14px;padding:24px 26px;max-width:380px;background:#fff}
  dialog::backdrop{background:rgba(0,0,0,.25)}
  dialog h3{margin:0 0 10px;font-size:15px}
  dialog p{margin:0 0 18px;color:var(--dim);font-size:13px;line-height:1.6}
  .row{display:flex;gap:10px;justify-content:flex-end}
  .danger{background:var(--warn);border-color:var(--warn);color:#fff}
  .danger:hover{background:#9c4522;color:#fff}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>调度器 · 内存看板</h1>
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
        <span><i class="dot" style="background:#b9b4aa"></i>已用</span>
        <span><i class="dot" style="background:#dcd8d0"></i>保留地板（留给系统和你）</span>
        <span><i class="dot" style="background:#efede8;border:1px solid var(--line)"></i>可分配</span>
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
    <span id="mode"></span>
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
  const m = data.memory;
  const used = m.total_mb - m.available_mb;
  $('avail').textContent = fmt(m.available_mb);
  $('sub').textContent = `共 ${(m.total_mb / 1024).toFixed(1)} GB · 已用 ${fmt(used)} MB · ${m.percent}%`
    + (data.queue.need_mb ? ` · 排队任务要 ${fmt(data.queue.need_mb)} MB` : '');
  $('track').innerHTML = bar(m.total_mb, m.available_mb, data.floor_mb);
  $('stamp').textContent = `刷新 ${data.time}`;
  $('mode').textContent = data.can_kill ? '' : '只读模式（--no-kill）';

  const jobs = data.queue.jobs || [];
  $('jobs').innerHTML = jobs.length ? jobs.map((j) => `
    <div class="job">
      <div class="name">${j.name}</div>
      <div class="meta">${j.status}${j.stage ? ' · ' + j.stage : ''}${j.pages ? ' · ' + j.pages + ' 页' : ''}${j.peak_mb ? ' · 峰值 ' + j.peak_mb + 'MB' : ''}</div>
      ${j.waiting_for ? `<div class="why">${j.waiting_for}</div>` : ''}
      ${j.expect_mb ? `<div class="meta">预期峰值 ${j.expect_mb}MB</div>` : ''}
    </div>`).join('') : '<div class="empty">队列空闲，没有等待中的任务。</div>';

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
