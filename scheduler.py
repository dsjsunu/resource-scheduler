#!/usr/bin/env python3
"""A small single-machine scheduler for heavy, long-running jobs.

The problem it solves: a 10-minute render started inside an interactive session
gets killed when the caller times out, restarted from scratch, and competes with
other renders for memory until everything is slow. This tool moves such work out
of the caller: you submit a job, get an id back immediately, and collect the
result later.

What it does: queue, admission control (resource slots + free-memory floor),
detached execution, progress/peak-memory sampling, resource profiles, and a
signed manifest next to the artifacts.

What it does not do: judge whether the output is correct, or replace human
review. It only decides *when* and *how many* jobs run.

Job types live in a JSON file (see types.example.json); the engine knows nothing
about PDF, video or any particular toolchain.

Usage:
    python scheduler.py request --type example --name demo --param out=out/demo
    python scheduler.py status
    python scheduler.py result <job-id>
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

VERSION = 1
ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / ".scheduler"
STATE_PATH = STATE_DIR / "state.json"
PROFILE_PATH = STATE_DIR / "profiles.json"
CACHE_PATH = STATE_DIR / "cache.json"
LOG_DIR = STATE_DIR / "logs"

SLOT_LIMITS = {"heavy": 1, "light": 2, "batch": 2}
MEM_FLOOR_MB = int(os.environ.get("SCHED_MEM_FLOOR_MB", "1200"))
WAIT_DEGRADE_S = int(os.environ.get("SCHED_WAIT_DEGRADE_S", "600"))
MAX_ATTEMPTS = 3
POLL_S = int(os.environ.get("SCHED_POLL_S", "5"))


# ---------------------------------------------------------------- utilities

def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def log(message: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def available_mb() -> int:
    """Free physical memory in MB; 4096 when it cannot be read."""
    try:
        if os.name == "nt":
            class Status(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            status = Status()
            status.dwLength = ctypes.sizeof(Status)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
            return int(status.ullAvailPhys // (1024 * 1024))
        with open("/proc/meminfo", encoding="ascii") as stream:
            for line in stream:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 4096


def pid_alive(pid: int) -> bool:
    """True while the process exists.

    Uses the OS instead of parsing `tasklist`/`ps` output: on a UTF-8 console,
    decoding localized command output raises and a swallowed exception makes
    every running job look finished.
    """
    if not pid:
        return False
    try:
        if os.name == "nt":
            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


class _PMC(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


def peak_mem_mb(pid: int) -> int:
    """Peak resident memory of the child process in MB (0 when unknown)."""
    if not pid:
        return 0
    try:
        if os.name == "nt":
            kernel32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PMC), ctypes.c_ulong]
            psapi.GetProcessMemoryInfo.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = kernel32.OpenProcess(0x1000 | 0x0400, False, int(pid))
            if not handle:
                return 0
            try:
                counters = _PMC()
                counters.cb = ctypes.sizeof(_PMC)
                if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                    return 0
                return int(counters.PeakWorkingSetSize // (1024 * 1024))
            finally:
                kernel32.CloseHandle(handle)
        with open(f"/proc/{pid}/status", encoding="ascii") as stream:
            for line in stream:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 0


def median(values: list) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2


# ---------------------------------------------------------------- job types

def load_types(path: Path) -> dict:
    types = read_json(path, None)
    if not isinstance(types, dict) or not types:
        raise SystemExit(f"no job types in {path}")
    return types


def expand(template, ctx: dict):
    """Substitute {name} placeholders; unknown names are an error, not empty."""
    if isinstance(template, list):
        return [expand(item, ctx) for item in template]
    if not isinstance(template, str):
        return template

    def repl(match):
        key = match.group(1)
        if key not in ctx:
            raise SystemExit(f"unknown placeholder {{{key}}} in {template!r}")
        return str(ctx[key])

    return re.sub(r"\{([a-z_][a-z0-9_]*)\}", repl, template)


def stage_plan(spec: dict, params: dict) -> list[dict]:
    ctx = dict(params)
    ctx.setdefault("out", params.get("out", "."))
    # {python} keeps type definitions portable between Windows and POSIX.
    ctx.setdefault("python", sys.executable)
    stages = spec.get("stages") or []
    if not stages:
        raise SystemExit("job type has no stages")
    plan = []
    for stage in stages:
        plan.append({
            "name": stage.get("name", "stage"),
            "command": expand(stage["command"], ctx),
            "slot": stage.get("slot", "heavy"),
            "mem_mb": int(stage.get("mem_mb", 0)),
            "output": Path(expand(stage["output"], ctx)) if stage.get("output") else None,
            "verify": stage.get("verify", "exists"),
            "page_pattern": stage.get("page_pattern"),
        })
    return plan


def verify_output(stage: dict) -> tuple[bool, str]:
    """(ok, detail). 'exists' covers any artifact; 'pdf' also checks structure."""
    path = stage.get("output")
    if path is None:
        return True, "no output declared"
    path = Path(path)
    if not path.exists() or path.stat().st_size == 0:
        return False, f"missing output: {path}"
    if stage.get("verify") == "pdf":
        with path.open("rb") as stream:
            head = stream.read(5)
            stream.seek(max(0, path.stat().st_size - 4096))
            tail = stream.read()
        if head[:5] != b"%PDF-" or b"%%EOF" not in tail:
            return False, f"incomplete PDF: {path}"
        return True, "pdf ok"
    return True, "exists"


# ---------------------------------------------------------------- state

def load_state() -> dict:
    state = read_json(STATE_PATH, None) or {}
    state.setdefault("version", VERSION)
    state.setdefault("jobs", [])
    state.setdefault("worker_pid", 0)
    return state


def save_state(state: dict) -> None:
    on_disk = read_json(STATE_PATH, None) or {}
    known = {job["id"] for job in state["jobs"]}
    for job in on_disk.get("jobs", []):
        if job.get("id") and job["id"] not in known:
            state["jobs"].append(job)
    state["updated"] = now()
    write_json(STATE_PATH, state)


def find_job(state: dict, job_id: str) -> dict:
    for job in state["jobs"]:
        if job["id"] == job_id or job["id"].startswith(job_id):
            return job
    raise SystemExit(f"job not found: {job_id}")


def slots_in_use(state: dict) -> dict:
    counts = {slot: 0 for slot in SLOT_LIMITS}
    for job in state["jobs"]:
        if job["status"] == "running" and job.get("slot"):
            counts[job["slot"]] = counts.get(job["slot"], 0) + 1
    return counts


# ---------------------------------------------------------------- profiles

def profile_key(job: dict) -> str:
    return f"{job['type']}|{job.get('shape', 'default')}"


def estimate_for(job_type: str, spec: dict, params: dict) -> dict:
    key = f"{job_type}|{expand(spec.get('shape', 'default'), params)}"
    samples = (read_json(PROFILE_PATH, {}).get("shapes", {}).get(key, {}) or {}).get("samples", [])
    if samples:
        mem = max(sample["peak_mem_mb"] for sample in samples if sample.get("peak_mem_mb"))
        return {"peak_mem_mb": int(mem * 1.15) if mem else int(spec.get("mem_mb", 1024)),
                "duration_s": int(median([s["duration_s"] for s in samples])),
                "source": "profile", "samples": len(samples), "key": key}
    return {"peak_mem_mb": int(spec.get("mem_mb", 1024)),
            "duration_s": int(spec.get("duration_s", 120)),
            "source": "default", "samples": 0, "key": key}


def record_profile(job: dict, observed: dict) -> None:
    data = read_json(PROFILE_PATH, {})
    data.setdefault("shapes", {})
    key = profile_key(job)
    entry = data["shapes"].setdefault(key, {"samples": []})
    entry["samples"].append({
        "peak_mem_mb": int(observed.get("peak_mem_mb", 0)),
        "duration_s": int(observed.get("duration_s", 0)),
        "pages": int(observed.get("pages", 0)),
        "job": job["id"], "at": now(),
    })
    entry["samples"] = entry["samples"][-20:]
    write_json(PROFILE_PATH, data)


# ---------------------------------------------------------------- cache

def job_key(job: dict, spec: dict) -> str:
    digest = hashlib.sha256()
    digest.update(job["type"].encode())
    digest.update(json.dumps(job["params"], sort_keys=True).encode())
    for raw in spec.get("inputs") or []:
        path = Path(expand(raw, job["params"]))
        digest.update(str(path).encode())
        digest.update(sha256_file(path).encode() if path.is_file() else b"missing")
    return digest.hexdigest()


def cache_lookup(job: dict):
    entry = (read_json(CACHE_PATH, {}).get("entries", {}) or {}).get(job["key"])
    if not entry:
        return None
    for item in entry.get("outputs", {}).values():
        path = Path(item["path"])
        if not path.is_file() or sha256_file(path) != item["sha256"]:
            return None
    return entry


def cache_store(job: dict, outputs: dict) -> None:
    data = read_json(CACHE_PATH, {})
    data.setdefault("entries", {})
    stored = {name: {"path": str(Path(path)), "sha256": sha256_file(Path(path))}
              for name, path in outputs.items() if Path(path).is_file()}
    data["entries"][job["key"]] = {"outputs": stored, "job": job["id"], "at": now()}
    write_json(CACHE_PATH, data)


# ---------------------------------------------------------------- manifest

def manifest_path(job: dict) -> Path:
    out = Path(job["params"].get("out", "."))
    base = job["params"].get("basename") or job["id"]
    return (out / f"{base}.job.json").resolve()


def write_manifest(job: dict, spec: dict, status: str) -> Path:
    outputs = {name: expand(raw, job["params"]) for name, raw in (spec.get("outputs") or {}).items()}
    manifest = {
        "schema": 1, "scheduler": f"resource-scheduler/{VERSION}",
        "job_id": job["id"], "type": job["type"], "status": status,
        "params": job["params"], "expect": job.get("expect", {}),
        "expect_source": job.get("expect_source", ""),
        "observed": job.get("observed", {}),
        "outputs": [{"path": str(path), "sha256": sha256_file(Path(path)),
                     "bytes": Path(path).stat().st_size}
                    for path in outputs.values() if Path(path).is_file()],
        "created": job.get("created"), "finished": now(),
    }
    path = manifest_path(job)
    write_json(path, manifest)
    job["manifest"] = str(path)
    return path


# ---------------------------------------------------------------- execution

def spawn(job: dict, stage: dict) -> None:
    log_path = Path(job["log"])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if stage.get("output"):
        Path(stage["output"]).unlink(missing_ok=True)
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    with log_path.open("ab") as stream:
        stream.write(f"\n=== {now()} stage={stage['name']} ===\n".encode())
        stream.write(("command=" + subprocess.list2cmdline(stage["command"]) + "\n").encode())
        stream.flush()
        proc = subprocess.Popen(stage["command"], stdout=stream, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, creationflags=flags, cwd=str(ROOT))
    job.update(status="running", pid=proc.pid, slot=stage["slot"], stage=stage["name"],
               stage_started=now(), started=job.get("started") or now())
    job["live"] = {"peak_mb": 0, "pages": 0, "updated": now()}
    log(f"start {job['name']} stage={stage['name']} slot={stage['slot']} pid={proc.pid}")


def pages_from_log(path: Path, pattern: str) -> int:
    if not pattern or not path.exists():
        return 0
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - 262144))
        tail = stream.read().decode("utf-8", "replace")
    found = re.findall(pattern, tail)
    return int(found[-1]) if found else 0


def need_mb(job: dict, stage: dict) -> int:
    peak = int(job.get("expect", {}).get("peak_mem_mb") or stage.get("mem_mb") or 600)
    return int(peak * 1.15) + MEM_FLOOR_MB


def pick(state: dict, types: dict):
    counts = slots_in_use(state)
    queued = [j for j in state["jobs"] if j["status"] == "queued"]

    def order(job):
        # 手动顺位优先：界面上排过的按 rank 走，其余按优先级与创建时间
        rank = job.get("rank")
        if rank is None:
            return (1, 0, -int(job.get("priority", 50)), job.get("created", ""))
        return (0, int(rank), -int(job.get("priority", 50)), job.get("created", ""))

    queued.sort(key=order)
    for job in queued:
        spec = types[job["type"]]
        plan = stage_plan(spec, job["params"])
        index = min(job.get("stage_index", 0), len(plan) - 1)
        stage = plan[index]
        if counts.get(stage["slot"], 0) >= SLOT_LIMITS.get(stage["slot"], 1):
            job["waiting_for"] = f"{stage['slot']} slot full"
            continue
        need = need_mb(job, stage)
        have = available_mb()
        if have < need:
            job["waiting_for"] = f"need {need}MB, have {have}MB"
            job.setdefault("wait_since", now())
            waited = (datetime.now(timezone.utc).astimezone()
                      - datetime.fromisoformat(job["wait_since"])).total_seconds()
            if waited > WAIT_DEGRADE_S and int(job.get("degrade_count", 0)) < 2:
                new_peak = max(600, int(int(job["expect"].get("peak_mem_mb", need)) * 0.7))
                job["expect"]["peak_mem_mb"] = new_peak
                job["degrade_count"] = int(job.get("degrade_count", 0)) + 1
                job["wait_since"] = now()
                log(f"degrade {job['name']} expected peak -> {new_peak}MB")
            continue
        job.pop("waiting_for", None)
        job.pop("wait_since", None)
        return job, stage
    return None, None


def observe(state: dict, types: dict) -> None:
    for job in state["jobs"]:
        if job["status"] != "running" or not job.get("pid"):
            continue
        live = job.setdefault("live", {})
        if pid_alive(job["pid"]):
            live["peak_mb"] = max(int(live.get("peak_mb", 0)), peak_mem_mb(job["pid"]))
            live["updated"] = now()
            spec = types[job["type"]]
            plan = stage_plan(spec, job["params"])
            stage = plan[min(job.get("stage_index", 0), len(plan) - 1)]
            if stage.get("page_pattern"):
                pages = pages_from_log(Path(job["log"]), stage["page_pattern"])
                if pages > int(live.get("pages", 0)):
                    live["pages"] = pages
                    live["pages_at"] = now()
            continue

        spec = types[job["type"]]
        plan = stage_plan(spec, job["params"])
        index = min(job.get("stage_index", 0), len(plan) - 1)
        stage = plan[index]
        ok, detail = verify_output(stage)
        job["pid"] = 0
        if not ok:
            fail(job, f"{stage['name']}: {detail}")
            continue
        # The process is gone, but its log still holds the last progress line;
        # read it before moving on, otherwise short stages always report 0 pages.
        if stage.get("page_pattern"):
            pages = pages_from_log(Path(job["log"]), stage["page_pattern"])
            if pages:
                job.setdefault("observed", {})["pages"] = pages
        if index + 1 < len(plan):
            job["stage_index"] = index + 1
            job["status"] = "queued"
            continue
        succeed(job, spec)


def succeed(job: dict, spec: dict) -> None:
    observed = job.setdefault("observed", {})
    observed["duration_s"] = int((datetime.now(timezone.utc).astimezone()
                                  - datetime.fromisoformat(job["started"])).total_seconds())
    observed["peak_mem_mb"] = int(job.get("live", {}).get("peak_mb", 0))
    observed["pages"] = max(int(observed.get("pages", 0)), int(job.get("live", {}).get("pages", 0)))
    outputs = {name: expand(raw, job["params"]) for name, raw in (spec.get("outputs") or {}).items()}
    path = write_manifest(job, spec, "succeeded")
    record_profile(job, observed)
    cache_store(job, outputs)
    job.update(status="succeeded", finished=now(), pid=0)
    log(f"done {job['name']} {observed['duration_s']}s peak={observed['peak_mem_mb']}MB "
        f"manifest={Path(path).name}")


def fail(job: dict, reason: str) -> None:
    job["attempts"] = int(job.get("attempts", 0)) + 1
    job["error"] = reason
    if job["attempts"] < MAX_ATTEMPTS:
        job["status"] = "queued"
        log(f"retry {job['name']} stage_index={job.get('stage_index', 0)} ({reason})")
    else:
        job.update(status="failed", finished=now())
        log(f"FAILED {job['name']} ({reason})")


def worker(types: dict) -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    for job in state["jobs"]:
        if job["status"] == "running" and not pid_alive(job.get("pid", 0)):
            job.update(status="queued", pid=0)
    state["worker_pid"] = os.getpid()
    save_state(state)
    log(f"worker up pid={os.getpid()} avail={available_mb()}MB")
    while True:
        state = load_state()
        state["worker_pid"] = os.getpid()
        observe(state, types)
        job, stage = pick(state, types)
        if job:
            spawn(job, stage)
            # 采样发生在循环顶部；spawn 后立刻睡一小会儿，短阶段才有机会被采到峰值
            time.sleep(min(2.0, POLL_S))
        save_state(state)
        if not any(j["status"] in ("queued", "running") for j in state["jobs"]):
            state = load_state()
            state["worker_pid"] = 0
            save_state(state)
            log("queue empty; worker exiting")
            return 0
        time.sleep(POLL_S)


# ---------------------------------------------------------------- commands

def build_job(args, types: dict) -> dict:
    spec = types[args.type]
    params = {"out": ".", "basename": args.name or ""}
    for item in args.param or []:
        if "=" not in item:
            raise SystemExit(f"--param expects key=value, got {item!r}")
        key, value = item.split("=", 1)
        params[key] = value
    job_id = f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
    learned = estimate_for(args.type, spec, params)
    expect = {"peak_mem_mb": args.expect_mem or learned["peak_mem_mb"],
              "duration_s": args.expect_s or learned["duration_s"]}
    return {
        "id": job_id, "name": args.name or job_id, "type": args.type,
        "params": params, "expect": expect, "expect_source": learned["source"],
        "shape": expand(spec.get("shape", "default"), params),
        "priority": args.priority, "status": "queued", "stage_index": 0,
        "attempts": 0, "pid": 0, "created": now(),
        "log": str((LOG_DIR / f"{job_id}.log").resolve()),
    }


def cmd_request(args, types: dict) -> int:
    job = build_job(args, types)
    job["key"] = job_key(job, types[job["type"]])
    state = load_state()
    for other in state["jobs"]:
        if other["status"] in ("queued", "running") and other.get("key") == job["key"]:
            print(json.dumps({"job_id": other["id"], "state": other["status"], "dedup": True}))
            return 0
    state["jobs"].append(job)
    save_state(state)

    cached = cache_lookup(job)
    if cached:
        spec = types[job["type"]]
        for name, raw in (spec.get("outputs") or {}).items():
            item = cached["outputs"].get(name)
            if item and Path(item["path"]).is_file():
                target = Path(expand(raw, job["params"]))
                target.parent.mkdir(parents=True, exist_ok=True)
                if Path(item["path"]).resolve() != target.resolve():
                    target.write_bytes(Path(item["path"]).read_bytes())
        job["observed"] = {"pages": 0, "peak_mem_mb": 0, "duration_s": 0}
        write_manifest(job, types[job["type"]], "cached")
        job.update(status="cached", finished=now())
        save_state(state)
        print(json.dumps({"job_id": job["id"], "state": "cached", "manifest": job["manifest"]}))
        return 0

    if not args.no_start:
        ensure_worker()
    print(json.dumps({"job_id": job["id"], "state": "queued",
                      "estimate": job["expect"], "expect_source": job["expect_source"]},
                     ensure_ascii=False))
    return 0


def worker_alive() -> bool:
    state = load_state()
    return bool(state.get("worker_pid")) and pid_alive(state["worker_pid"])


def ensure_worker() -> int:
    if worker_alive():
        return int(load_state()["worker_pid"])
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    with (LOG_DIR / "worker.log").open("ab") as stream:
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "worker"],
                                stdout=stream, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, creationflags=flags, cwd=str(ROOT))
    time.sleep(1.0)
    return int(load_state().get("worker_pid") or proc.pid)


def order_key(job: dict):
    """Dispatch order: manual rank first, then priority and creation time."""
    rank = job.get("rank")
    if rank is None:
        return (1, 0, -int(job.get("priority", 50)), job.get("created", ""))
    return (0, int(rank), -int(job.get("priority", 50)), job.get("created", ""))


def cmd_status(args, types: dict) -> int:
    state = load_state()
    # 列表顺序必须和派发顺序一致，否则界面上看到的先后是骗人的
    rows = sorted([j for j in state["jobs"] if j["status"] in ("queued", "running")],
                  key=lambda j: (0 if j["status"] == "running" else 1,
                                 order_key(j) if j["status"] == "queued" else (-1, 0, 0, "")))
    if args.json:
        print(json.dumps({"worker": worker_alive(), "avail_mb": available_mb(),
                          "slots": SLOT_LIMITS, "jobs": rows}, ensure_ascii=False, indent=2))
        return 0
    print(f"worker: {'running' if worker_alive() else 'idle'}   avail={available_mb()}MB")
    for job in rows:
        live = job.get("live") or {}
        print(f"{job['id']:22} {job['status']:8} {job.get('stage', ''):10} "
              f"pages={live.get('pages', 0):>5} peak={live.get('peak_mb', 0):>5}MB  {job['name']}"
              + (f"  <- {job['waiting_for']}" if job.get("waiting_for") else ""))
    if not rows:
        print("(no queued or running job)")
    return 0


def cmd_result(args, types: dict) -> int:
    state = load_state()
    job = find_job(state, args.id) if args.id else next(
        (j for j in reversed(state["jobs"]) if j["status"] in ("succeeded", "cached", "failed")), None)
    if not job:
        raise SystemExit("no finished job")
    print(json.dumps({"job": job, "manifest": read_json(Path(job["manifest"]), None)
                      if job.get("manifest") else None}, ensure_ascii=False, indent=2))
    return 0 if job["status"] in ("succeeded", "cached") else 1


def cmd_cancel(args, types: dict) -> int:
    state = load_state()
    job = find_job(state, args.id)
    if job["status"] == "running" and pid_alive(job.get("pid", 0)):
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(job["pid"]), "/T", "/F"], capture_output=True)
        else:
            os.kill(job["pid"], 9)
    job.update(status="cancelled", finished=now(), pid=0)
    save_state(state)
    log(f"cancelled {job['name']}")
    return 0


def cmd_reorder(args, types: dict) -> int:
    """Set the queue order explicitly; only queued jobs are touched."""
    state = load_state()
    applied = 0
    for index, job_id in enumerate(args.ids):
        job = find_job(state, job_id)
        if job["status"] != "queued":
            raise SystemExit(f"only queued jobs can be reordered: {job['name']} is {job['status']}")
        job["rank"] = index
        applied += 1
    save_state(state)
    print(json.dumps({"ok": True, "applied": applied, "order": args.ids}, ensure_ascii=False))
    return 0


def cmd_profiles(args, types: dict) -> int:
    print(json.dumps(read_json(PROFILE_PATH, {}), ensure_ascii=False, indent=2))
    return 0


def cmd_estimate(args, types: dict) -> int:
    params = {"out": "."}
    for item in args.param or []:
        key, value = item.split("=", 1)
        params[key] = value
    print(json.dumps(estimate_for(args.type, types[args.type], params), ensure_ascii=False, indent=2))
    return 0


def cmd_verify(args, types: dict) -> int:
    manifest = read_json(Path(args.path), None)
    if not manifest:
        print(json.dumps({"ok": False, "detail": "manifest unreadable"}))
        return 1
    problems = []
    for output in manifest.get("outputs", []):
        path = Path(output["path"])
        if not path.is_file():
            problems.append(f"missing {path}")
        elif sha256_file(path) != output["sha256"]:
            problems.append(f"hash mismatch {path}")
    print(json.dumps({"ok": not problems, "job_id": manifest.get("job_id"),
                      "problems": problems}, ensure_ascii=False))
    return 0 if not problems else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="single-machine scheduler for heavy jobs")
    parser.add_argument("--types", default=str(ROOT / "types.json"))
    sub = parser.add_subparsers(dest="command", required=True)

    req = sub.add_parser("request")
    req.add_argument("--type", required=True)
    req.add_argument("--name", default="")
    req.add_argument("--param", action="append")
    req.add_argument("--priority", type=int, default=50)
    req.add_argument("--expect-mem", type=int, default=0)
    req.add_argument("--expect-s", type=int, default=0)
    req.add_argument("--no-start", action="store_true")

    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true")

    res = sub.add_parser("result")
    res.add_argument("id", nargs="?", default="")

    ca = sub.add_parser("cancel")
    ca.add_argument("id")

    ro = sub.add_parser("reorder")
    ro.add_argument("ids", nargs="+")

    sub.add_parser("profiles")
    sub.add_parser("start")

    es = sub.add_parser("estimate")
    es.add_argument("--type", required=True)
    es.add_argument("--param", action="append")

    vf = sub.add_parser("verify-manifest")
    vf.add_argument("path")

    sub.add_parser("worker")

    args = parser.parse_args()
    types = load_types(Path(args.types))
    if args.command == "request":
        return cmd_request(args, types)
    if args.command == "status":
        return cmd_status(args, types)
    if args.command == "result":
        return cmd_result(args, types)
    if args.command == "cancel":
        return cmd_cancel(args, types)
    if args.command == "reorder":
        return cmd_reorder(args, types)
    if args.command == "profiles":
        return cmd_profiles(args, types)
    if args.command == "estimate":
        return cmd_estimate(args, types)
    if args.command == "verify-manifest":
        return cmd_verify(args, types)
    if args.command == "start":
        print(json.dumps({"worker_pid": ensure_worker()}))
        return 0
    return worker(types)


if __name__ == "__main__":
    raise SystemExit(main())
