"""
Anti_conver Web UI — SSE streaming backend with paper-texture analytical UI.

Architecture:
- ThreadingHTTPServer (matches WriteFLow pattern)
- SSE /api/tasks/{id}/stream for per-dimension live events
- REST fallback: POST /api/tasks, GET /api/tasks/{id}, POST /api/tasks/{id}/revise
- WebTaskManager: in-memory task store + background asyncio runner
- Inline HTML SPA — event delegation only (no inline onclick), localStorage draft save
- Per-criticism status (resolved/disputed/ignored) persisted in task state
"""
from __future__ import annotations

import asyncio
import json
import os
import queue
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

from anti_conver import __version__
from anti_conver.config import get_settings, validate_runtime_settings
from anti_conver.core.engine import AntiConver
from anti_conver.core.scoring import SCORING_DIMENSIONS, MIN_PASSING_SCORE


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "to_dict"):
        return json_safe(value.to_dict())
    return value


# ---------------------------------------------------------------------------
# SSE Event — carries a single streaming event to the browser
# ---------------------------------------------------------------------------

@dataclass
class SSEEvent:
    """A single streaming event pushed to the client."""
    event: str
    data: Dict[str, Any]

    def to_sse_bytes(self) -> bytes:
        payload = json.dumps(json_safe(self.data), ensure_ascii=False)
        return f"event: {self.event}\ndata: {payload}\n\n".encode("utf-8")


# ---------------------------------------------------------------------------
# WebTask — one analysis session
# ---------------------------------------------------------------------------

@dataclass
class WebTask:
    task_id: str
    topic: str = ""
    content: str = ""
    status: str = "queued"
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)
    events: List[Dict[str, Any]] = field(default_factory=list)
    sse_queue: queue.Queue = field(default_factory=queue.Queue)
    result: Optional[Dict[str, Any]] = None
    error: str = ""
    traceback_str: str = ""
    # Persisted user interactions across rounds
    novelty_assets: List[Dict[str, Any]] = field(default_factory=list)
    materials: List[Dict[str, Any]] = field(default_factory=list)
    # Per-criticism status + note — keyed by criticism_id (round_dim_question hash)
    crit_statuses: Dict[str, Dict[str, str]] = field(default_factory=dict)
    # Multi-round state
    current_round: int = 0
    rounds_completed: int = 0
    round_records: List[Dict[str, Any]] = field(default_factory=list)

    def push_sse(self, event: str, data: Dict[str, Any]) -> None:
        self.sse_queue.put(SSEEvent(event=event, data=data))

    def add_event(self, event: Dict[str, Any]) -> None:
        self.events.append(json_safe(event))
        self.updated_at = utc_now()

    def set_crit_status(self, crit_id: str, status: str, note: str = "") -> None:
        self.crit_statuses[crit_id] = {"status": status, "note": note}

    def get_crit_status(self, crit_id: str) -> Dict[str, str]:
        return self.crit_statuses.get(crit_id, {"status": "none", "note": ""})

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "topic": self.topic,
            "content": self.content,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "current_round": self.current_round,
            "rounds_completed": self.rounds_completed,
            "round_records": self.round_records,
            "event_count": len(self.events),
            "events": self.events,
            "result": self.result,
            "error": self.error,
            "crit_statuses": self.crit_statuses,
        }


# ---------------------------------------------------------------------------
# WebTaskManager
# ---------------------------------------------------------------------------

class WebTaskManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tasks: Dict[str, WebTask] = {}

    def create_task(self, topic: str, content: str,
                    novelty_assets: Optional[List[Dict]] = None,
                    materials: Optional[List[Dict]] = None) -> WebTask:
        task_id = f"ac-{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        task = WebTask(
            task_id=task_id,
            topic=topic,
            content=content,
            novelty_assets=novelty_assets or [],
            materials=materials or [],
        )
        with self._lock:
            self._tasks[task_id] = task
        return task

    def get(self, task_id: str) -> Optional[WebTask]:
        with self._lock:
            return self._tasks.get(task_id)

    def list_tasks(self) -> List[Dict[str, Any]]:
        with self._lock:
            tasks = sorted(self._tasks.values(), key=lambda t: t.created_at)
        return [t.to_public_dict() for t in tasks]

    def start_analysis(self, task: WebTask) -> None:
        task.status = "running"
        task.add_event({"type": "task_started", "topic": task.topic})

        thread = threading.Thread(
            target=self._run_in_thread,
            args=(task,),
            daemon=True,
        )
        thread.start()

    def submit_revision(self, task: WebTask, revised_content: str,
                        novelty_assets: Optional[List[Dict]] = None,
                        materials: Optional[List[Dict]] = None) -> None:
        """Mark task for next round with revised content + preserved assets."""
        task.content = revised_content
        task.status = "running"
        if novelty_assets is not None:
            task.novelty_assets = novelty_assets
        if materials is not None:
            task.materials = materials
        task.add_event({
            "type": "revision_submitted",
            "round": task.current_round,
            "content_length": len(revised_content),
        })

    # ── background runner ──────────────────────────────────────────

    def _run_in_thread(self, task: WebTask) -> None:
        asyncio.run(self._run_engine(task))

    async def _run_engine(self, task: WebTask) -> None:
        try:
            settings = get_settings()
            issues = validate_runtime_settings(settings)
            if issues:
                raise ValueError("; ".join(issues))

            engine = AntiConver(
                max_rounds=settings.max_rounds,
                min_rounds=settings.min_rounds,
                max_concurrency=3,
            )

            result = await engine.analyze(
                topic=task.topic,
                content=task.content,
                novelty_assets=task.novelty_assets,
                materials=task.materials,
                progress_callback=lambda p: self._on_progress(task, p),
                dimension_score_callback=lambda r, d, s, rs: self._on_dim_score(task, r, d, s, rs),
                dimension_criticism_callback=lambda r, d, cs: self._on_dim_crit(task, r, d, cs),
            )

            # Carry forward crit statuses from previous round
            if result.criticisms and task.crit_statuses:
                for c in result.criticisms:
                    cid = self._make_crit_id(c)
                    c["user_status"] = task.crit_statuses.get(cid, {})

            # Push final result
            task.result = result.to_dict()
            task.rounds_completed = result.rounds
            task.round_records = [rr.to_dict() for rr in result.round_records]

            if result.passed or result.converged:
                task.push_sse("converged", {
                    "passed": result.passed,
                    "reason": result.convergence_reason or result.pass_reason,
                    "final_scores": result.scores,
                    "total_score": result.total_score,
                    "rounds": result.rounds,
                })

            task.push_sse("done", {
                "passed": result.passed,
                "rounds": result.rounds,
                "total_score": result.total_score,
            })

            task.status = "completed"
            task.add_event({"type": "task_completed", "passed": result.passed})

        except Exception as exc:
            task.status = "failed"
            task.error = str(exc)
            task.traceback_str = traceback.format_exc()
            task.push_sse("error", {"message": str(exc)})
            task.add_event({"type": "task_failed", "error": str(exc)})

    def _make_crit_id(self, c: Dict[str, Any]) -> str:
        """Stable ID for a criticism across rounds."""
        raw = f"{c.get('dimension','')}:{c.get('question','')[:50]}"
        return str(abs(hash(raw)))

    # ── Callbacks fired from engine ────────────────────────────────

    def _on_progress(self, task: WebTask, p: Dict[str, Any]) -> None:
        step = p.get("step", "")
        label = p.get("label", "")
        status = p.get("status", "")
        message = p.get("message", "")
        round_num = p.get("round_number", 0)

        if step == "judge" and status == "started":
            task.current_round = round_num
            task.push_sse("phase", {
                "phase": "judge",
                "round": round_num,
                "label": f"第 {round_num} 轮 · Judge 判浅评估",
            })

        elif step == "devil_advocate" and status == "started":
            task.push_sse("phase", {
                "phase": "devil_advocate",
                "round": round_num,
                "label": f"第 {round_num} 轮 · Devil Advocate 对抗质疑",
            })

        task.add_event({
            "type": "progress",
            "step": step,
            "label": label,
            "status": status,
            "message": message,
            "round": round_num,
        })

    def _on_dim_score(self, task: WebTask, round_num: int,
                      dim: str, score: float, reasoning: str) -> None:
        task.push_sse("score_item", {
            "round": round_num,
            "dimension": dim,
            "score": score,
            "reasoning": reasoning[:200],
        })

    def _on_dim_crit(self, task: WebTask, round_num: int,
                     dim: str, criticisms: List[Dict]) -> None:
        for c in criticisms:
            cid = self._make_crit_id(c)
            # Preserve prior user interaction if this criticism appeared before
            prior = task.crit_statuses.get(cid, {})
            task.push_sse("criticism_item", {
                "round": round_num,
                "dimension": dim,
                "crit_id": cid,
                "question": c.get("question", ""),
                "analysis": c.get("analysis", ""),
                "consequence": c.get("consequence", ""),
                "threat_level": c.get("threat_level", ""),
                "track": c.get("track", ""),
                "anchor": c.get("anchor", ""),
                "user_status": prior.get("status", "none"),
                "user_note": prior.get("note", ""),
            })


# ---------------------------------------------------------------------------
# HTTP Request Handler
# ---------------------------------------------------------------------------

class AntiConverHandler(BaseHTTPRequestHandler):
    server_version = "AntiConverWeb/0.3"

    @property
    def manager(self) -> WebTaskManager:
        return self.server.manager  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/":
            self._send_html(INDEX_HTML)
            return
        if path == "/api/config":
            self._send_json(get_config_payload())
            return
        if path == "/api/tasks":
            self._send_json({"tasks": self.manager.list_tasks()})
            return

        # SSE stream
        if path.startswith("/api/tasks/") and path.endswith("/stream"):
            task_id = path.split("/")[-2]
            task = self.manager.get(task_id)
            if not task:
                self._send_json({"error": "task not found"}, status=HTTPStatus.NOT_FOUND)
                return
            self._handle_sse(task)
            return

        # Single task
        if path.startswith("/api/tasks/"):
            task_id = path.rsplit("/", 1)[-1]
            task = self.manager.get(task_id)
            if not task:
                self._send_json({"error": "task not found"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_json(task.to_public_dict())
            return

        self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        try:
            payload = self._read_json()

            if path == "/api/tasks":
                topic = str(payload.get("topic", "")).strip()
                content = str(payload.get("content", "")).strip()
                if not topic or not content:
                    raise ValueError("topic 和 content 是必填项")

                novelty_assets = payload.get("novelty_assets", [])
                materials = payload.get("materials", [])

                task = self.manager.create_task(topic, content, novelty_assets, materials)
                self.manager.start_analysis(task)

                self._send_json(task.to_public_dict(), status=HTTPStatus.CREATED)
                return

            if path.startswith("/api/tasks/") and path.endswith("/revise"):
                task_id = path.split("/")[-2]
                task = self.manager.get(task_id)
                if not task:
                    self._send_json({"error": "task not found"}, status=HTTPStatus.NOT_FOUND)
                    return

                revised_content = str(payload.get("content", "")).strip()
                if not revised_content:
                    raise ValueError("content 是必填项")

                novelty_assets = payload.get("novelty_assets")
                materials = payload.get("materials")
                self.manager.submit_revision(task, revised_content, novelty_assets, materials)
                self.manager.start_analysis(task)

                self._send_json(task.to_public_dict())
                return

            if path.startswith("/api/tasks/") and path.endswith("/crit-status"):
                task_id = path.split("/")[-2]
                task = self.manager.get(task_id)
                if not task:
                    self._send_json({"error": "task not found"}, status=HTTPStatus.NOT_FOUND)
                    return
                crit_id = str(payload.get("crit_id", "")).strip()
                status = str(payload.get("status", "none")).strip()
                note = str(payload.get("note", "")).strip()
                if not crit_id:
                    raise ValueError("crit_id 是必填项")
                task.set_crit_status(crit_id, status, note)
                self._send_json({"ok": True, "crit_id": crit_id, "status": status})
                return

            self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._send_json(
                {"error": str(exc), "traceback": traceback.format_exc()},
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    # ── SSE handler ────────────────────────────────────────────────

    def _handle_sse(self, task: WebTask) -> None:
        """Stream SSE events to the client."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        try:
            # Send initial state
            self.wfile.write(
                SSEEvent("init", task.to_public_dict()).to_sse_bytes()
            )
            self.wfile.flush()

            # Stream from queue
            while True:
                try:
                    sse_event = task.sse_queue.get(timeout=0.5)
                    self.wfile.write(sse_event.to_sse_bytes())
                    self.wfile.flush()

                    if sse_event.event in ("done", "error"):
                        self.wfile.write(b":close\n\n")
                        self.wfile.flush()
                        break

                except queue.Empty:
                    self.wfile.write(b":ping\n\n")
                    self.wfile.flush()

                    if task.status in ("completed", "failed"):
                        task.sse_queue.put(
                            SSEEvent("done", task.to_public_dict())
                        )

        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    # ── Helpers ────────────────────────────────────────────────────

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _send_html(self, html: str, *, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, data: Any, *, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(json_safe(data), ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        pass


# ---------------------------------------------------------------------------
# Config payload
# ---------------------------------------------------------------------------

def get_config_payload() -> Dict[str, Any]:
    try:
        settings = get_settings()
        issues = validate_runtime_settings(settings)
        return {
            "ok": not issues,
            "issues": issues,
            "provider": settings.provider,
            "model": settings.model,
            "base_url": settings.base_url,
            "version": __version__,
        }
    except Exception as exc:
        return {"ok": False, "issues": [str(exc)], "version": __version__}


# ---------------------------------------------------------------------------
# Server factory
# ---------------------------------------------------------------------------

class AntiConverServer(ThreadingHTTPServer):
    manager: WebTaskManager


def create_server(host: str = "127.0.0.1", port: int = 8765) -> AntiConverServer:
    server = AntiConverServer((host, port), AntiConverHandler)
    server.manager = WebTaskManager()
    return server


def serve(host: str = "127.0.0.1", port: int = 8765) -> None:
    import socket

    # Reuse address quickly to avoid "Address already in use" after kill
    ThreadingHTTPServer.allow_reuse_address = True

    # Try to kill any process already holding our port (best effort)
    _dispose_port(port)

    try:
        server = create_server(host, port)
    except OSError as e:
        if e.errno == 10048 or "Address already in use" in str(e):  # WSAEADDRINUSE
            # Port still occupied — try a different port automatically
            alt_port = port + 1
            print(f"[WARN] port {port} still in use, switching to {alt_port}")
            ThreadingHTTPServer.allow_reuse_address = False
            server = create_server(host, alt_port)
        else:
            raise

    # Graceful shutdown on SIGTERM / Ctrl+C
    def _shutdown_handler(signum, frame):
        print("\n关闭服务器...")
        server.shutdown()
        raise SystemExit(0)

    try:
        import signal
        signal.signal(signal.SIGTERM, _shutdown_handler)
        signal.signal(signal.SIGINT, _shutdown_handler)
    except (ValueError, OSError):
        pass  # signal handlers not available in this context

    print(f"Anti_conver Web UI: http://{host}:{server.server_port}")
    print("按 Ctrl+C 停止。")
    try:
        server.serve_forever()
    finally:
        server.server_close()


def _dispose_port(port: int) -> None:
    """Kill any process holding the given port so we can bind it."""
    import subprocess

    # Windows: find PID using netstat and taskkill
    try:
        result = subprocess.run(
            f'netstat -aon | findstr :{port}',
            shell=True, capture_output=True, text=True,
        )
        for line in result.stdout.strip().split("\n"):
            if "LISTENING" in line:
                parts = line.split()
                pid = parts[-1]
                try:
                    pid_int = int(pid)
                    print(f"[dispose] killing PID {pid_int} on port {port}")
                    subprocess.run(
                        ["taskkill", "/F", "/PID", str(pid_int)],
                        capture_output=True, timeout=5,
                    )
                except (ValueError, subprocess.TimeoutExpired):
                    pass
    except Exception:
        pass

    # Unix fallback: fuser
    try:
        subprocess.run(["fuser", "-k", f"{port}/tcp"], capture_output=True, timeout=5)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Inline HTML SPA
# ---------------------------------------------------------------------------

INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Anti_conver — 对抗性深度分析报告</title>
<style>
/* ============================================================
   ANTI_CONVER v2.1 — ARGUE 六维框架 · 报纸/纸质感基底
   Event delegation only — no inline onclick
   ============================================================ */

:root {
  --paper:      #fbf7f0;
  --paper-warm: #f5f1e8;
  --surface:    #fefdfb;
  --surface-alt:#f9f5ed;
  --ink:        #1a1a1a;
  --ink-soft:   #333333;
  --muted:      #6b6560;
  --dim:        #9c9690;
  --rule:       #e5e0d8;
  --rule-light: #efebe4;

  --red:        #d6242c;
  --red-bg:     #fdf0f0;
  --red-bd:     #f5c4c7;
  --orange:     #e0551f;
  --orange-bg:  #fef4ef;
  --orange-bd:  #f8d0be;
  --amber:      #b87a14;
  --amber-bg:   #fef9ee;
  --amber-bd:   #f0daa8;
  --green:      #1a7d4c;
  --green-bg:   #edf7f1;
  --green-bd:   #b8dcc8;
  --blue:       #2c5ea8;
  --blue-bg:    #eef4fb;
  --blue-bd:    #bcd0ea;
  --purple:     #6b3fa0;
  --purple-bg:  #f4eefb;
  --purple-bd:  #d4c2f0;
  --teal:       #2d7d82;
  --teal-bg:    #eaf5f6;
  --teal-bd:    #b8dbdd;

  --gap: 20px; --pad: 28px; --radius: 3px;
  font-family: "Georgia", "Noto Serif SC", "Source Han Serif SC", "STSong", serif;
}

* { box-sizing: border-box; margin: 0; padding: 0; }

body {
  font: 400 0.9375rem/1.7 "Georgia", "Noto Serif SC", serif;
  color: var(--ink); background: var(--paper);
  -webkit-font-smoothing: antialiased;
}

body::before {
  content: ''; position: fixed; inset: 0; pointer-events: none; z-index: 0;
  opacity: 0.03;
  background-image: url("data:image/svg+xml,%3Csvg width='60' height='60' xmlns='http://www.w3.org/2000/svg'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.9' numOctaves='4' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)'/%3E%3C/svg%3E");
}

.app {
  display: grid; grid-template-columns: 420px 1fr;
  min-height: 100vh; position: relative; z-index: 1;
}

/* ── 左侧输入栏 ── */
.sidebar {
  background: var(--surface); border-right: 1px solid var(--rule);
  padding: 36px var(--pad); display: flex; flex-direction: column; gap: 24px;
  max-height: 100vh; overflow-y: auto; position: sticky; top: 0;
}

/* ── 右侧主区域 ── */
.main {
  padding: 36px 44px; display: flex; flex-direction: column; gap: 28px;
  overflow-y: auto; max-height: 100vh;
}

/* ── 报头 ── */
.masthead {
  padding-bottom: 10px; border-bottom: 3px double var(--ink);
  display: flex; align-items: baseline; justify-content: space-between;
}
.masthead h1 {
  font-family: "Georgia", "Noto Serif SC", serif;
  font-size: 1.25rem; font-weight: 700; letter-spacing: 0.02em;
  color: var(--ink); font-style: italic;
}
.masthead .dateline { font-size: 0.6875rem; color: var(--muted); letter-spacing: 0.06em; font-family: system-ui, sans-serif; }
.kicker { font-family: system-ui, "PingFang SC", sans-serif; font-size: 0.6875rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.12em; color: var(--muted); }

/* ── 表单 ── */
.field { display: flex; flex-direction: column; gap: 6px; }
.field label { font-family: system-ui, "PingFang SC", sans-serif; font-size: 0.6875rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.10em; color: var(--muted); }
input, textarea {
  font: 400 0.875rem/1.6 "Georgia", "Noto Serif SC", serif;
  border: 1px solid var(--rule); border-radius: var(--radius);
  padding: 12px 14px; background: var(--paper-warm); color: var(--ink);
  resize: vertical; transition: border-color 150ms;
}
input::placeholder, textarea::placeholder { color: var(--dim); font-style: italic; }
input:focus, textarea:focus { outline: none; border-color: var(--blue); background: var(--surface); }
textarea { min-height: 180px; }

/* ── 按钮 ── */
.btn { font-family: system-ui, "PingFang SC", sans-serif; font-size: 0.75rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.08em; border: 1.5px solid var(--ink); padding: 11px 24px; border-radius: var(--radius); cursor: pointer; transition: all 150ms; }
.btn--primary { background: var(--ink); color: var(--paper); }
.btn--primary:hover { background: transparent; color: var(--ink); }
.btn--primary:disabled { opacity: 0.30; cursor: not-allowed; }
.btn--ghost { background: transparent; color: var(--muted); border-color: var(--rule); }
.btn--ghost:hover { color: var(--ink); border-color: var(--ink); }

/* ── 配置条 ── */
.config-rule {
  display: flex; align-items: center; gap: 10px;
  font-family: system-ui, sans-serif; font-size: 0.6875rem;
  color: var(--muted); padding: 8px 0; border-bottom: 1px solid var(--rule);
}
.config-rule .dot { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }
.config-rule .dot.ok { background: var(--green); }
.config-rule .dot.bad { background: var(--red); }

/* ── 门禁大色带 ── */
.gate-ribbon {
  margin: -12px -14px 0 -14px; padding: 14px 24px;
  display: flex; align-items: center; justify-content: space-between;
  font-family: system-ui, "PingFang SC", sans-serif;
}
.gate-ribbon.fail { background: var(--red-bg); border-bottom: 2px solid var(--red-bd); }
.gate-ribbon.pass { background: var(--green-bg); border-bottom: 2px solid var(--green-bd); }
.gate-ribbon .ribbon-label { font-size: 0.8125rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; }
.gate-ribbon.fail .ribbon-label { color: var(--red); }
.gate-ribbon.pass .ribbon-label { color: var(--green); }
.gate-ribbon .ribbon-detail { font-size: 0.8125rem; color: var(--ink-soft); }
.gate-ribbon .ribbon-round { font-size: 0.8125rem; font-weight: 600; }

/* ── 评分 ── */
.score-grid { display: grid; gap: 10px; }
.score-card {
  display: grid; grid-template-columns: 150px 1fr 72px; align-items: center;
  gap: 18px; padding: 16px 20px; border: 1px solid var(--rule);
  background: var(--surface); transition: border-color 150ms;
}
.score-card:hover { border-color: var(--dim); }
.score-card .dim-name { font-family: system-ui, "PingFang SC", sans-serif; font-size: 0.875rem; font-weight: 600; color: var(--ink); }
.score-card .dim-desc { font-size: 0.6875rem; color: var(--muted); margin-top: 2px; font-style: italic; }
.bar-wrap { height: 32px; background: var(--paper-warm); overflow: hidden; position: relative; }
.bar-fill { height: 100%; transition: width 700ms cubic-bezier(0.22, 0.61, 0.36, 1); position: relative; }
.bar-fill::after { content: ''; position: absolute; right: 0; top: 0; bottom: 0; width: 2px; background: rgba(0,0,0,0.15); }
.bar-fill.low  { background: var(--red);    box-shadow: inset 0 0 12px rgba(214,36,44,0.3); }
.bar-fill.mid  { background: var(--orange); box-shadow: inset 0 0 12px rgba(224,85,31,0.3); }
.bar-fill.high { background: var(--green);  box-shadow: inset 0 0 12px rgba(26,125,76,0.3); }
.score-num { text-align: right; font-family: "Georgia", serif; font-size: 2rem; font-weight: 700; font-variant-numeric: tabular-nums; }
.score-num.low  { color: var(--red); }
.score-num.mid  { color: var(--orange); }
.score-num.high { color: var(--green); }

.total-score {
  display: flex; align-items: center; justify-content: space-between;
  padding: 14px 20px; border: 1px solid var(--rule);
  border-top: 2px solid var(--ink); background: var(--surface);
}
.total-score .ts-label { font-family: system-ui, sans-serif; font-size: 0.75rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted); }
.total-score .ts-value { font-family: "Georgia", serif; font-size: 2rem; font-weight: 700; font-variant-numeric: tabular-nums; }

/* ── 节标题 ── */
.section { display: flex; flex-direction: column; gap: 12px; }
.section-head { display: flex; align-items: baseline; justify-content: space-between; padding-bottom: 8px; border-bottom: 1px solid var(--rule); }
.section-head h3 { font-family: system-ui, "PingFang SC", sans-serif; font-size: 0.6875rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.12em; color: var(--muted); }
.chip { font-family: system-ui, sans-serif; font-size: 0.6875rem; color: var(--dim); font-variant-numeric: tabular-nums; }

/* ── 深度追问 ── */
.dq-list { display: grid; gap: 8px; }
.dq-item { display: grid; grid-template-columns: 1fr auto; gap: 14px; align-items: start; padding: 14px 18px; border: 1px solid var(--rule); border-left: 5px solid var(--rule); background: var(--surface); }
.dq-item.missing  { border-left-color: var(--red);    background: var(--red-bg); }
.dq-item.shallow  { border-left-color: var(--orange); background: var(--orange-bg); }
.dq-item.answered { border-left-color: var(--green);  background: var(--green-bg); }
.dq-item .dq-target { font-family: system-ui, sans-serif; font-size: 0.625rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.10em; color: var(--dim); margin-bottom: 4px; }
.dq-item .dq-question { font-size: 0.875rem; color: var(--ink); line-height: 1.6; }
.dq-item .dq-revision { font-size: 0.8125rem; color: var(--muted); margin-top: 6px; font-style: italic; }
.dq-badge { font-family: system-ui, sans-serif; font-size: 0.625rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; padding: 4px 12px; white-space: nowrap; }
.dq-badge.missing  { color: var(--red);    background: #fff; border: 1px solid var(--red-bd); }
.dq-badge.shallow  { color: var(--orange); background: #fff; border: 1px solid var(--orange-bd); }
.dq-badge.answered { color: var(--green);  background: #fff; border: 1px solid var(--green-bd); }

/* ── 质疑卡 — 六维分色 ── */
.dim-block { border: 1px solid var(--rule); border-left: 5px solid var(--rule); margin-bottom: 8px; background: var(--surface); }
.dim-block.factual      { border-left-color: var(--red); }
.dim-block.logical      { border-left-color: var(--orange); }
.dim-block.evidential   { border-left-color: var(--amber); }
.dim-block.perspectival { border-left-color: var(--blue); }
.dim-block.implicit     { border-left-color: var(--purple); }
.dim-block.value        { border-left-color: var(--teal); }

.dim-block .dim-bar { display: flex; align-items: center; justify-content: space-between; padding: 10px 18px; cursor: pointer; user-select: none; }
.dim-block.factual      .dim-bar { background: var(--red-bg); }
.dim-block.logical      .dim-bar { background: var(--orange-bg); }
.dim-block.evidential   .dim-bar { background: var(--amber-bg); }
.dim-block.perspectival .dim-bar { background: var(--blue-bg); }
.dim-block.implicit     .dim-bar { background: var(--purple-bg); }
.dim-block.value        .dim-bar { background: var(--teal-bg); }

.dim-block .dim-name { font-family: system-ui, "PingFang SC", sans-serif; font-size: 0.8125rem; font-weight: 700; }
.dim-block.factual      .dim-name { color: var(--red); }
.dim-block.logical      .dim-name { color: var(--orange); }
.dim-block.evidential   .dim-name { color: var(--amber); }
.dim-block.perspectival .dim-name { color: var(--blue); }
.dim-block.implicit     .dim-name { color: var(--purple); }
.dim-block.value        .dim-name { color: var(--teal); }

.dim-block .dim-count { font-family: system-ui, sans-serif; font-size: 0.6875rem; color: var(--muted); }
.dim-block .dim-cards { padding: 10px 16px 14px; }

.crit-card { padding: 12px 16px; margin: 6px 0; border: 1px solid var(--rule-light); background: var(--surface-alt); }
.crit-card .crit-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; margin-bottom: 8px; }
.crit-card .crit-title { font-weight: 700; font-size: 0.875rem; color: var(--ink); line-height: 1.5; }

.threat-tag { font-family: system-ui, sans-serif; font-size: 0.625rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; padding: 3px 10px; border: 1px solid; white-space: nowrap; flex-shrink: 0; }
.threat-tag.fatal    { color: #fff; background: var(--red);    border-color: var(--red); }
.threat-tag.severe   { color: #fff; background: var(--orange); border-color: var(--orange); }
.threat-tag.moderate { color: #fff; background: var(--amber);  border-color: var(--amber); }
.threat-tag.minor    { color: var(--ink); background: var(--paper-warm); border-color: var(--rule); }
.track-tag { font-family: system-ui, sans-serif; font-size: 0.6rem; font-weight: 600; letter-spacing: 0.06em; padding: 2px 8px; border: 1px solid var(--rule); color: var(--muted); margin-left: 6px; white-space: nowrap; flex-shrink: 0; }

.crit-card .crit-body { font-size: 0.875rem; color: var(--ink-soft); margin-bottom: 4px; line-height: 1.6; }
.crit-card .crit-impact { font-size: 0.8125rem; color: var(--muted); font-style: italic; }
.crit-card .crit-anchor { font-size: 0.6875rem; color: var(--dim); margin-top: 4px; font-family: system-ui, sans-serif; }

/* ── 轮次时间线 ── */
.timeline { display: flex; gap: 1px; }
.tl-dot { flex: 1; min-width: 100px; padding: 14px 10px; text-align: center; border: 1px solid var(--rule); background: var(--surface); transition: all 150ms; cursor: pointer; }
.tl-dot:hover { border-color: var(--dim); }
.tl-dot.current { border-color: var(--ink); border-width: 2px; margin: -1px; }
.tl-dot.failed  { border-top: 4px solid var(--red); }
.tl-dot.passed  { border-top: 4px solid var(--green); }
.tl-dot.running { border-top: 4px solid var(--blue); }
.tl-dot .tl-round { font-family: system-ui, sans-serif; font-size: 0.8125rem; font-weight: 700; color: var(--ink); }
.tl-dot .tl-score { font-size: 0.6875rem; color: var(--muted); margin-top: 3px; font-family: system-ui, sans-serif; }
.tl-dot .tl-crits { font-size: 0.625rem; color: var(--dim); font-family: system-ui, sans-serif; }

/* ── 修订区 ── */
.revision-box { padding: 18px; border: 2px solid var(--red-bd); background: var(--red-bg); display: flex; flex-direction: column; gap: 12px; }
.revision-box .rev-head { font-family: system-ui, "PingFang SC", sans-serif; font-size: 0.75rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: var(--red); }
.revision-box .rev-info { font-size: 0.8125rem; color: var(--ink-soft); line-height: 1.6; }
.revision-box textarea { min-height: 120px; border-color: var(--red-bd); background: var(--surface); }
.revision-box .rev-btns { display: flex; gap: 8px; justify-content: flex-end; }

/* ── 收敛横幅 ── */
.converge-banner { padding: 18px 24px; border: 2px solid var(--green-bd); background: var(--green-bg); display: flex; align-items: center; gap: 16px; }
.converge-banner .cv-icon { font-family: "Georgia", serif; font-size: 1.5rem; color: var(--green); font-style: italic; }
.converge-banner .cv-title { font-family: system-ui, sans-serif; font-size: 0.8125rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: var(--green); }
.converge-banner .cv-detail { font-size: 0.8125rem; color: var(--ink-soft); margin-top: 2px; }

/* ── 空状态 ── */
.empty-page { display: flex; flex-direction: column; align-items: flex-start; justify-content: center; gap: 18px; padding: 80px 0 80px 8px; }
.empty-page .ep-decor { font-family: "Georgia", serif; font-size: 2.5rem; color: var(--dim); font-style: italic; opacity: 0.3; }
.empty-page .ep-title { font-family: "Georgia", "Noto Serif SC", serif; font-size: 1.25rem; font-weight: 700; color: var(--ink); font-style: italic; }
.empty-page .ep-desc { font-size: 0.9375rem; color: var(--muted); max-width: 460px; line-height: 1.8; }
.empty-page .ep-pills { display: flex; gap: 12px; margin-top: 6px; flex-wrap: wrap; }
.ep-pill { font-family: system-ui, sans-serif; font-size: 0.625rem; font-weight: 600; letter-spacing: 0.08em; text-transform: uppercase; padding: 6px 16px; border: 1px solid var(--rule); color: var(--muted); }

/* ── 加载 / 状态 ── */
@keyframes spin { to { transform: rotate(360deg); } }
@keyframes breathe { 0%, 100% { opacity: 0.4; } 50% { opacity: 0.8; } }
.spinner { width: 20px; height: 20px; border: 2px solid var(--rule); border-top-color: var(--ink); border-radius: 50%; animation: spin 0.7s linear infinite; }
.loading-bar { display: flex; align-items: center; gap: 12px; padding: 14px 20px; border: 1px solid var(--rule); background: var(--surface); font-family: system-ui, sans-serif; font-size: 0.75rem; color: var(--muted); }
.loading-bar span { animation: breathe 1.6s ease-in-out infinite; }
.toast { position: fixed; bottom: 24px; right: 24px; z-index: 100; padding: 12px 20px; font-family: system-ui, sans-serif; font-size: 0.75rem; border: 1px solid var(--red-bd); background: var(--red-bg); color: var(--red); }
.error-block { padding: 14px 18px; border: 2px solid var(--red-bd); background: var(--red-bg); color: var(--red); font-family: system-ui, sans-serif; font-size: 0.8125rem; }

/* ── 响应式 ── */
@media (max-width: 880px) {
  .app { grid-template-columns: 1fr; }
  .sidebar { max-height: none; position: static; border-right: 0; border-bottom: 1px solid var(--rule); padding: 24px 18px; gap: 18px; }
  .main { padding: 24px 18px; gap: 20px; }
  .score-card { grid-template-columns: 100px 1fr 48px; gap: 10px; padding: 10px 12px; }
  .score-card .score-num { font-size: 1.5rem; }
  .gate-ribbon { flex-direction: column; gap: 6px; align-items: flex-start; }
}

/* ============================================================
   批评卡片交互
   ============================================================ */
.crit-actions {
  display: flex; gap: 6px; margin-top: 10px; flex-wrap: wrap;
}
.crit-btn {
  font-family: system-ui, "PingFang SC", sans-serif;
  font-size: 0.6875rem; font-weight: 600;
  border: 1px solid var(--rule); background: var(--surface);
  color: var(--muted); padding: 4px 10px; border-radius: 2px;
  cursor: pointer; transition: all 120ms; white-space: nowrap;
}
.crit-btn:hover { border-color: var(--dim); color: var(--ink); }
.crit-btn.active { font-weight: 700; border-width: 1.5px; }
.crit-btn.crit-resolve.active { color: var(--green); border-color: var(--green-bd); background: var(--green-bg); }
.crit-btn.crit-dispute.active { color: var(--red); border-color: var(--red-bd); background: var(--red-bg); }
.crit-btn.crit-ignore.active { color: var(--dim); border-color: var(--rule); background: var(--paper-warm); }

/* Card tinted by status */
.crit-card.crit-resolved { border-color: var(--green-bd); background: var(--green-bg); }
.crit-card.crit-disputed  { border-color: var(--red-bd);   background: var(--red-bg);   }
.crit-card.crit-ignored  { opacity: 0.6; }

/* User note textarea on card */
.crit-note {
  width: 100%; margin-top: 8px; resize: vertical;
  font: 400 0.8125rem/1.6 "Georgia", "Noto Serif SC", serif;
  border: 1px solid var(--rule-light); border-radius: 2px;
  padding: 8px 10px; background: var(--surface); color: var(--ink);
  transition: border-color 150ms;
}
.crit-note:focus { outline: none; border-color: var(--blue); }

/* ============================================================
   修订模式
   ============================================================ */
.rev-modes {
  background: var(--surface-alt);
  border: 2px solid var(--rule);
  border-radius: 3px; padding: 18px;
  display: flex; flex-direction: column; gap: 14px;
}
.rev-mode-tabs {
  display: flex; gap: 1px; border-bottom: 1px solid var(--rule);
  padding-bottom: 12px; margin-bottom: 4px;
}
.rev-tab {
  font-family: system-ui, "PingFang SC", sans-serif;
  font-size: 0.75rem; font-weight: 600; border: 1px solid transparent;
  background: transparent; color: var(--muted); padding: 6px 16px;
  border-radius: 2px; cursor: pointer; transition: all 120ms;
}
.rev-tab:hover { color: var(--ink); border-color: var(--rule); }
.rev-tab.active { color: var(--ink); border-color: var(--rule); background: var(--surface); }

.rev-hint {
  font-size: 0.8125rem; color: var(--muted); line-height: 1.6;
  margin-bottom: 8px; font-style: italic;
}

/* Free revision */
.rev-free textarea, .rev-conv textarea {
  width: 100%; resize: vertical; min-height: 120px;
  font: 400 0.875rem/1.7 "Georgia", "Noto Serif SC", serif;
  border: 1px solid var(--rule); border-radius: 3px; padding: 12px 14px;
  background: var(--paper-warm); color: var(--ink); transition: border-color 150ms;
}
.rev-free textarea:focus, .rev-conv textarea:focus { outline: none; border-color: var(--blue); background: var(--surface); }
.rev-btns { display: flex; gap: 8px; justify-content: flex-end; margin-top: 10px; }

/* Per-crit revision */
.rev-crit-list { display: flex; flex-direction: column; gap: 10px; max-height: 480px; overflow-y: auto; }
.rev-crit-item {
  border: 1px solid var(--rule-light); border-radius: 3px; padding: 12px 14px;
  background: var(--surface-alt); display: flex; flex-direction: column; gap: 8px;
}
.rev-crit-item.resolved { border-color: var(--green-bd); }
.rev-crit-item.disputed  { border-color: var(--red-bd); }
.rev-crit-item.ignored  { opacity: 0.5; }
.rev-crit-item textarea {
  width: 100%; resize: vertical; min-height: 60px;
  font: 400 0.8125rem/1.6 "Georgia", "Noto Serif SC", serif;
  border: 1px solid var(--rule-light); border-radius: 2px; padding: 8px 10px;
  background: var(--surface); color: var(--ink); transition: border-color 150ms;
}
.rev-crit-item textarea:focus { outline: none; border-color: var(--blue); }
.rev-crit-q {
  display: flex; align-items: flex-start; gap: 8px; font-size: 0.875rem; line-height: 1.5;
}
.rev-crit-q span:last-child { flex: 1; color: var(--ink); }
.rev-crit-btns { display: flex; gap: 6px; }

/* ── 历史轮次浮层 ── */
.round-history-overlay {
  position: fixed; inset: 0; z-index: 200;
  background: rgba(0,0,0,0.4); display: flex; align-items: center; justify-content: center;
}
.round-history-panel {
  background: var(--surface); border: 2px solid var(--ink);
  border-radius: 4px; width: 90%; max-width: 700px; max-height: 80vh;
  overflow-y: auto; padding: 28px;
}
.round-history-panel .rh-head {
  display: flex; justify-content: space-between; align-items: baseline;
  border-bottom: 2px solid var(--ink); padding-bottom: 12px; margin-bottom: 20px;
}
.round-history-panel .rh-head h2 { font-family: system-ui, sans-serif; font-size: 0.875rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; }
.round-history-panel .rh-close { cursor: pointer; font-size: 1.2rem; color: var(--muted); background: none; border: none; }
.round-history-panel .rh-close:hover { color: var(--ink); }
</style>
</head>
<body>

<div class="app">

  <!-- ==================== 左侧：输入栏 ==================== -->
  <aside class="sidebar">
    <div class="masthead">
      <h1>anti_conver</h1>
      <span class="dateline">v2.1 · ARGUE</span>
    </div>

    <div class="config-rule" id="configLine">
      <span class="dot" id="configDot"></span>
      <span id="configText">读取配置中...</span>
    </div>

    <div class="field">
      <label for="topic">分析主题</label>
      <input id="topic" type="text" placeholder="例如：深圳电动车治理的结构性矛盾" data-action="input-autosave">
    </div>

    <div class="field">
      <label for="argument">你的论证</label>
      <textarea id="argument" placeholder="在此写下你的核心主张与论证逻辑。提交后将启动六维判浅 + 六维对抗分析。" data-action="input-autosave"></textarea>
    </div>

    <div class="field">
      <label for="novelties">补充材料（可选）</label>
      <textarea id="novelties" placeholder="任何你认为值得引用的案例、数据或背景材料。用自然语言写即可。" data-action="input-autosave"></textarea>
    </div>

    <button class="btn btn--primary" id="analyzeBtn" data-action="start-analysis">开始分析</button>

    <div id="revisionArea"></div>

    <button class="btn btn--ghost" id="resetBtn" data-action="reset-all" style="margin-top:auto;">重置</button>
  </aside>

  <!-- ==================== 右侧：分析报告区 ==================== -->
  <main class="main" id="mainContent">

    <!-- 空状态 -->
    <div class="empty-page" id="emptyState">
      <div class="ep-decor">Analysis Report</div>
      <div class="ep-title">对抗性深度分析报告</div>
      <div class="ep-desc">
        提交论证后，系统将启动多轮对抗分析。
        Judge Agent 从六维度（前提完备性、事实锚定度、逻辑链完整性、机制穿透力、反论覆盖度、结论节制性）逐条判浅评分；
        Devil Advocate Agent 从六维度（事实/逻辑/证据/视角/隐含/价值）双轨（理论分析 + 实例攻击）提出对抗性质疑。
        你在每一轮根据追问和质疑修订论证，循环持续至收敛或轮次殆尽。
      </div>
      <div class="ep-pills">
        <span class="ep-pill">六维 ARGUE 判浅</span>
        <span class="ep-pill">双轨对抗质疑</span>
        <span class="ep-pill">逐条流式推送</span>
        <span class="ep-pill">多轮修订循环</span>
      </div>
    </div>

    <!-- 分析内容 -->
    <div id="analysisContent" style="display:none;flex-direction:column;gap:28px;">

      <!-- 门禁大色带 -->
      <div class="gate-ribbon" id="gateRibbon">
        <div>
          <span class="ribbon-label" id="gateLabel"></span>
        </div>
        <div>
          <span class="ribbon-detail" id="gateDetail"></span>
        </div>
        <div>
          <span class="ribbon-round" id="gateRound"></span>
        </div>
      </div>

      <!-- 加载指示器 -->
      <div class="loading-bar" id="loadingBar">
        <div class="spinner"></div>
        <span id="loadingText">正在分析论证...</span>
      </div>

      <!-- 评分 -->
      <div class="section">
        <div class="section-head">
          <h3>深度评分</h3>
          <span class="chip" id="totalScoreChip"></span>
        </div>
        <div class="score-grid" id="scoreGrid"></div>
        <div class="total-score">
          <span class="ts-label">总分</span>
          <span class="ts-value" id="totalScoreValue">--/60</span>
        </div>
      </div>

      <!-- 深度追问 -->
      <div class="section" id="dqSection" style="display:none;">
        <div class="section-head">
          <h3>深度追问</h3>
          <span class="chip" id="dqCount"></span>
        </div>
        <div class="dq-list" id="dqList"></div>
      </div>

      <!-- 对抗质疑 -->
      <div class="section" id="critSection" style="display:none;">
        <div class="section-head">
          <h3>对抗质疑</h3>
          <span class="chip" id="critCount"></span>
        </div>
        <div id="criticismBlocks"></div>
      </div>

      <!-- 轮次时间线 -->
      <div class="section">
        <div class="section-head"><h3>分析轮次</h3></div>
        <div class="timeline" id="timeline"></div>
      </div>

      <!-- 收敛横幅 -->
      <div class="converge-banner" id="convergeBanner" style="display:none;">
        <div class="cv-icon">✓</div>
        <div>
          <div class="cv-title" id="convergeTitle"></div>
          <div class="cv-detail" id="convergeDetail"></div>
        </div>
      </div>

    </div>
  </main>
</div>

<!-- 历史轮次浮层 -->
<div class="round-history-overlay" id="roundHistoryOverlay" style="display:none;" data-action="close-round-history">
  <div class="round-history-panel" id="roundHistoryPanel">
    <div class="rh-head">
      <h2 id="rhTitle">第 N 轮分析</h2>
      <button class="rh-close" data-action="close-round-history">×</button>
    </div>
    <div id="rhContent"></div>
  </div>
</div>

<div id="toast" class="toast" style="display:none;"></div>

<!-- ============================================================
     JavaScript — SSE primary, polling fallback, event delegation
     ============================================================ -->
<script>
// Anti_conver v2.1 — Event delegation only, localStorage draft, crit status API
// =============================================================

const S = {
  taskId: "",
  round: 0,
  scores: {},
  reasonings: {},
  criticisms: [],
  depthQuestions: [],
  roundRecords: [],
  passed: false,
  converged: false,
  revisionMode: "free",
  pollingTimer: null,
  eventSource: null,
  collapsedDim: {},
  streamingPhase: "",
  critIdCounter: 0,
  // novelty preserved across revisions
  currentNoveltyAssets: [],
  // Historical round data for round-history panel
  allRoundData: {},
};

const $ = id => document.getElementById(id);
const DRAFT_KEY = "anti_conver_draft_v2";

const DIMS = {
  "前提完备性":   {tier:"基础层", desc:"隐含前提是否被显式化？边界条件和适用范围是否清晰？关键概念是否被准确定义？"},
  "事实锚定度":   {tier:"基础层", desc:"事实性主张是否可追溯到信息来源？数据是否被正确语境化并标注了口径？"},
  "逻辑链完整性": {tier:"结构层", desc:"推理链条的每一步是否都显式存在？因果关系是否被论证而不仅是断言？"},
  "机制穿透力":   {tier:"结构层", desc:"分析是否超越了现象描述，进入了因果机制、结构性驱动力、反馈循环的分析？"},
  "反论覆盖度":   {tier:"坚固层", desc:"是否正视并回应了最强有力的反驳？替代解释是否被论证排除？"},
  "结论节制性":   {tier:"坚固层", desc:"结论的断言强度是否与论据力度成比例？是否承认了局限性和不确定性？"},
};
const DIM_KEYS = Object.keys(DIMS);
const DIM_BLOCK_CLASS = {
  "事实层":"factual","逻辑层":"logical","证据层":"evidential",
  "视角层":"perspectival","隐含层":"implicit","价值层":"value",
};
const DIM_COLOR_MAP = {
  "前提完备性":"factual","事实锚定度":"factual",
  "逻辑链完整性":"logical","机制穿透力":"logical",
  "反论覆盖度":"evidential","结论节制性":"value",
  // fallback
  "事实层":"factual","逻辑层":"logical","证据层":"evidential",
  "视角层":"perspectival","隐含层":"implicit","价值层":"value",
};

function barClass(s)   { return s >= 8 ? "high" : s >= 5 ? "mid" : "low"; }
function numClass(s)   { return s >= 8 ? "high" : s >= 5 ? "mid" : "low"; }
function threatCn(lv)  { return lv==="致命"?"fatal":lv==="严重"?"severe":lv==="中等"?"moderate":"minor"; }
function dqStatusCn(s) { return s==="missing"?"missing":s==="not_deep_enough"?"shallow":"answered"; }
function dqStatusLabel(s){ return s==="missing"?"缺失":s==="not_deep_enough"?"不足":"已答"; }
function trackLabel(t) { return t==="theory"?"理论分析":t==="example"?"实例攻击":""; }
function h(s) {
  if (!s) return "";
  return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");
}
function uid() { return "c" + (++S.critIdCounter); }

// ── localStorage draft ──────────────────────────────────────────
function saveDraft() {
  try {
    localStorage.setItem(DRAFT_KEY, JSON.stringify({
      topic: $("topic").value,
      argument: $("argument").value,
      novelties: $("novelties").value,
      savedAt: Date.now(),
    }));
  } catch(e) {}
}

function loadDraft() {
  try {
    const d = JSON.parse(localStorage.getItem(DRAFT_KEY)||"null");
    if (d && d.topic) $("topic").value = d.topic;
    if (d && d.argument) $("argument").value = d.argument;
    if (d && d.novelties) $("novelties").value = d.novelties;
  } catch(e) {}
}

function clearDraft() {
  try { localStorage.removeItem(DRAFT_KEY); } catch(e) {}
}

// ── Autosave on input ───────────────────────────────────────────
document.addEventListener("input", e => {
  const el = e.target;
  if (el.dataset.action === "input-autosave") {
    saveDraft();
  }
});

// ── Event delegation — single root listener ─────────────────────
document.addEventListener("click", function(e) {
  const el = e.target.closest("[data-action]");
  if (!el) return;
  const action = el.dataset.action;
  const id = el.dataset.id || "";
  const mode = el.dataset.mode || "";
  const dim = el.dataset.dim || "";
  const round = el.dataset.round || "";

  switch (action) {
    case "start-analysis":      startAnalysis(); break;
    case "reset-all":           resetAll(); break;
    case "hide-revision":       hideRevision(); break;
    case "submit-revision":     submitRevision(); break;
    case "toggle-dim":          toggleDim(dim); break;
    case "show-round":          showRoundHistory(round ? parseInt(round) : 0); break;
    case "rev-mode":            switchRevMode(mode); break;
    case "crit-resolve":
    case "crit-resolve-render": setCritStatus(id, "resolved"); if (action.includes("render")) renderRevModeContent(); break;
    case "crit-dispute":
    case "crit-dispute-render": setCritStatus(id, "disputed"); if (action.includes("render")) renderRevModeContent(); break;
    case "crit-ignore":
    case "crit-ignore-render":  setCritStatus(id, "ignored"); if (action.includes("render")) renderRevModeContent(); break;
    case "close-round-history": closeRoundHistory(); break;
  }
});

// ── API ─────────────────────────────────────────────────────────
async function api(path, opts = {}) {
  const r = await fetch(path, {
    ...opts,
    headers: {"Content-Type":"application/json", ...(opts.headers||{})}
  });
  const d = await r.json();
  if (!r.ok) throw new Error(d.error || "HTTP "+r.status);
  return d;
}

// ── SSE ─────────────────────────────────────────────────────────
function connectSSE(taskId) {
  if (S.eventSource) S.eventSource.close();
  const es = new EventSource("/api/tasks/"+taskId+"/stream");
  S.eventSource = es;
  es.addEventListener("init", e => {
    const d = JSON.parse(e.data);
    // Restore crit statuses from task
    if (d.crit_statuses) {
      Object.entries(d.crit_statuses).forEach(([cid, info]) => {
        const c = S.criticisms.find(x => x.id === cid);
        if (c) { c.status = info.status || "none"; c.userNote = info.note || ""; }
      });
    }
  });
  es.addEventListener("phase", e => {
    const d = JSON.parse(e.data);
    S.round = d.round; S.streamingPhase = d.phase;
    showAnalysis(); showLoading(d.label); ensureScorePlaceholders();
  });
  es.addEventListener("score_item", e => {
    const d = JSON.parse(e.data);
    S.round = d.round;
    S.scores[d.dimension] = d.score;
    S.reasonings[d.dimension] = d.reasoning || "";
    patchScoreCard(d.dimension, d.score, d.reasoning || "...");
    updateTotal();
  });
  es.addEventListener("criticism_item", e => {
    const d = JSON.parse(e.data);
    S.round = d.round;
    const item = {
      id: d.crit_id || uid(),
      dimension: d.dimension,
      question: d.question,
      analysis: d.analysis||"",
      consequence: d.consequence||"",
      threat_level: d.threat_level||"",
      track: d.track||"",
      anchor: d.anchor||"",
      status: d.user_status || "none",
      userNote: d.user_note || "",
    };
    S.criticisms.push(item);
    appendCriticismCard(item);
  });
  es.addEventListener("converged", e => {
    const d = JSON.parse(e.data);
    S.passed = d.passed; S.converged = true;
    renderGate(); renderConverged(d);
  });
  es.addEventListener("done", e => {
    es.close(); S.eventSource = null;
    stopPolling(); loadTaskFinal();
  });
  es.onerror = () => {
    if (S.eventSource) { S.eventSource.close(); S.eventSource = null; }
    if (!S.pollingTimer) startPolling();
  };
}

// ── Polling ─────────────────────────────────────────────────────
function startPolling() {
  if (S.pollingTimer) return;
  S.pollingTimer = setInterval(async () => {
    if (!S.taskId) return;
    try {
      const task = await api("/api/tasks/"+S.taskId);
      if (task.status === "completed" || task.status === "failed") {
        stopPolling(); applyTaskState(task);
      }
    } catch(err) {}
  }, 1500);
}
function stopPolling() {
  if (S.pollingTimer) { clearInterval(S.pollingTimer); S.pollingTimer = null; }
  if (S.eventSource) { S.eventSource.close(); S.eventSource = null; }
}

async function loadTaskFinal() {
  if (!S.taskId) return;
  try { applyTaskState(await api("/api/tasks/"+S.taskId)); }
  catch(err) { showToast("读取任务结果失败"); }
}

function applyTaskState(task) {
  if (task.result) {
    const r = task.result;
    S.scores = r.scores||{};
    S.passed = r.passed; S.converged = r.converged;
    S.depthQuestions = r.depth_questions||[];
    S.roundRecords = r.round_records||[];
    // Build allRoundData for history panel
    S.allRoundData = {};
    (r.round_records||[]).forEach(rr => {
      S.allRoundData[rr.round_number] = rr;
    });
    if (r.criticisms?.length) {
      S.criticisms = r.criticisms.map(c => {
        const st = task.crit_statuses?.[c.id] || {};
        return {...c, id: c.id||uid(), status: st.status||"none", userNote: st.note||""};
      });
    }
  }
  S.round = task.rounds_completed || task.current_round || 1;
  if (task.error) showToast(task.error);
  hideLoading(); showAnalysis();
  renderGate(); renderScoresLive(); renderDQ();
  renderCriticisms(); renderTimeline();
  if (S.converged || S.passed) renderConverged(r||{});
  else if (task.status === "completed") showRevisionModes();
}

// ── Actions ─────────────────────────────────────────────────────
async function startAnalysis() {
  const topic = $("topic").value.trim();
  const content = $("argument").value.trim();
  if (!topic || !content) { showToast("请填写分析主题和论证内容"); return; }
  const supplement = $("novelties").value.trim();
  S.currentNoveltyAssets = supplement ? [{type:"supplement", content:supplement}] : [];
  resetState();
  clearDraft();
  $("analyzeBtn").disabled = true;
  $("analyzeBtn").textContent = "分析中...";
  hideRevision();
  try {
    const task = await api("/api/tasks", {
      method: "POST",
      body: JSON.stringify({topic, content, novelty_assets: S.currentNoveltyAssets}),
    });
    S.taskId = task.task_id;
    showAnalysis(); showLoading("启动分析引擎...");
    connectSSE(task.task_id); startPolling();
  } catch(err) {
    showToast("启动分析失败: " + err.message);
    $("analyzeBtn").disabled = false;
    $("analyzeBtn").textContent = "开始分析";
  }
}

async function submitRevision() {
  let content = "";
  if (S.revisionMode === "free" || S.revisionMode === "conversational") {
    const el = S.revisionMode === "free" ? $("revisionFreeText") : $("revisionInput");
    content = el ? el.value.trim() : "";
  } else {
    content = S.criticisms
      .filter(c => c.userNote.trim())
      .map(c => '[回应 "'+c.question.slice(0,30)+'..."]: '+c.userNote.trim())
      .join("\n\n");
  }
  if (!content.trim()) { showToast("请输入修订内容"); return; }

  // Persist all crit statuses to backend before submitting revision
  for (const c of S.criticisms) {
    try {
      await api("/api/tasks/"+S.taskId+"/crit-status", {
        method: "POST",
        body: JSON.stringify({crit_id: c.id, status: c.status, note: c.userNote||""}),
      });
    } catch(e) {}
  }

  S.scores={}; S.reasonings={}; S.depthQuestions=[];
  S.passed=false; S.converged=false;
  hideRevision(); showLoading("重新评估修订论证...");
  renderGate(); renderScoresLive(); renderCriticisms();
  try {
    const task = await api("/api/tasks/"+S.taskId+"/revise", {
      method: "POST",
      body: JSON.stringify({content, novelty_assets: S.currentNoveltyAssets}),
    });
    connectSSE(task.task_id);
  } catch(err) { showToast("提交修订失败: " + err.message); hideLoading(); }
}

function resetAll() {
  stopPolling(); resetState(); clearDraft();
  $("analyzeBtn").disabled = false;
  $("analyzeBtn").textContent = "开始分析";
  $("emptyState").style.display = "";
  $("analysisContent").style.display = "none";
  $("convergeBanner").style.display = "none";
  hideRevision();
  $("scoreGrid").innerHTML = ""; $("dqList").innerHTML = "";
  $("criticismBlocks").innerHTML = ""; $("timeline").innerHTML = "";
  $("totalScoreValue").textContent = "--/60"; $("totalScoreChip").textContent = "";
  $("topic").value = ""; $("argument").value = ""; $("novelties").value = "";
}

function resetState() {
  S.taskId=""; S.round=0; S.scores={}; S.reasonings={};
  S.criticisms=[]; S.depthQuestions=[]; S.roundRecords=[];
  S.passed=false; S.converged=false; S.revisionMode="free";
  S.streamingPhase=""; S.collapsedDim={}; S.critIdCounter=0;
  S.currentNoveltyAssets=[]; S.allRoundData={};
}

// ── Score streaming ─────────────────────────────────────────────
function ensureScorePlaceholders() {
  const el = $("scoreGrid");
  if (!el.children.length) {
    el.innerHTML = DIM_KEYS.map(d => {
      const mc = DIMS[d]||{tier:"",desc:""};
      return '<div class="score-card"><div><div class="dim-name">'+h(d)+'</div><div class="dim-desc">'+mc.tier+' · '+h(mc.desc.slice(0,20))+'</div></div><div class="bar-wrap"><div class="bar-fill low" style="width:0%"></div></div><div class="score-num low">--</div></div>';
    }).join("");
  }
}

function patchScoreCard(dim, score, reasoning) {
  const scoreNum = score > 0 ? score.toFixed(0) : "--";
  const cls = barClass(score);
  const ncls = numClass(score);
  const mc = DIMS[dim]||{tier:"",desc:""};
  const fillW = score * 10;
  const html = '<div class="score-card"><div><div class="dim-name">'+h(dim)+'</div><div class="dim-desc">'+mc.tier+' · '+h(mc.desc.slice(0,22))+'</div></div><div class="bar-wrap"><div class="bar-fill '+cls+'" style="width:'+fillW+'%"></div></div><div class="score-num '+ncls+'">'+scoreNum+'</div></div>';
  const cards = $("scoreGrid").querySelectorAll(".score-card");
  for (const card of cards) {
    if (card.querySelector(".dim-name")?.textContent === dim) {
      card.outerHTML = html; return;
    }
  }
}

function renderScoresLive() {
  $("scoreGrid").innerHTML = DIM_KEYS.map(d => {
    const s = S.scores[d]||0;
    const mc = DIMS[d]||{tier:"",desc:""};
    return '<div class="score-card"><div><div class="dim-name">'+h(d)+'</div><div class="dim-desc">'+mc.tier+' · '+h(mc.desc.slice(0,22))+'</div></div><div class="bar-wrap"><div class="bar-fill '+barClass(s)+'" style="width:'+(s*10)+'%"></div></div><div class="score-num '+numClass(s)+'">'+(s>0?s.toFixed(0):'--')+'</div></div>';
  }).join("");
  updateTotal(); showAnalysis(); hideLoading();
}
function renderScores() { renderScoresLive(); }

function updateTotal() {
  const keys = Object.keys(S.scores);
  if (!keys.length) { $("totalScoreValue").textContent="--/60"; $("totalScoreChip").textContent=""; return; }
  const total = keys.reduce((a,k) => a+(S.scores[k]||0), 0);
  $("totalScoreValue").textContent = total.toFixed(0)+"/60";
  $("totalScoreChip").textContent = (total/keys.length).toFixed(1)+" 均分";
}

// ── Gate ────────────────────────────────────────────────────────
function renderGate() {
  const r = $("gateRibbon");
  if (!S.scores || !Object.keys(S.scores).length) { r.style.display="none"; return; }
  r.style.display = "flex";
  const total = Object.values(S.scores).reduce((a,b)=>a+b,0);
  const allPass = Object.values(S.scores).every(s => s >= 5.0);
  const fails = Object.entries(S.scores).filter(([,s])=>s<5.0);
  if (S.converged) {
    r.className="gate-ribbon pass";
    $("gateLabel").textContent="已收敛 · 通过";
    $("gateDetail").textContent="本轮论证通过深度标准检测";
  } else if (allPass) {
    r.className="gate-ribbon pass";
    $("gateLabel").textContent="通过";
    $("gateDetail").textContent="全部六维达到深度标准";
  } else {
    r.className="gate-ribbon fail";
    $("gateLabel").textContent="门禁失败 · 需修订";
    $("gateDetail").textContent=fails.length ? "未达 5.0: "+fails.map(([n])=>n).join("、"):"存在未回答的关键追问";
  }
  $("gateRound").textContent="第 "+S.round+" 轮 · "+total.toFixed(0)+"/60";
}

// ── DQ ──────────────────────────────────────────────────────────
function renderDQ() {
  const dqs = S.depthQuestions;
  if (!dqs?.length) { $("dqSection").style.display="none"; return; }
  $("dqSection").style.display="";
  $("dqCount").textContent = dqs.length+" 条";
  $("dqList").innerHTML = dqs.map(q => {
    const sc = dqStatusCn(q.status||"");
    const dimTag = q.source_dimension ? " · "+h(q.source_dimension) : "";
    return '<div class="dq-item '+sc+'"><div><div class="dq-target">'+h(q.target||"mechanism")+dimTag+'</div><div class="dq-question">'+h(q.question||"")+'</div>'+(q.why_it_matters?'<div class="dq-revision">'+h(q.why_it_matters)+'</div>':"")+'</div><div class="dq-badge '+sc+'">'+dqStatusLabel(q.status||"")+'</div></div>';
  }).join("");
}

// ── Criticisms: streaming append ────────────────────────────────
function appendCriticismCard(item) {
  if ($("critSection").style.display === "none") {
    $("critSection").style.display = "";
    $("criticismBlocks").innerHTML = "";
  }
  const blockDim = DIM_COLOR_MAP[item.dimension] || "";
  let block = document.getElementById("block-"+item.dimension);
  if (!block) {
    block = document.createElement("div");
    block.className = "dim-block "+blockDim;
    block.id = "block-"+item.dimension;
    const blocks = [...$("criticismBlocks").querySelectorAll(".dim-block")];
    const order = ["事实层","逻辑层","证据层","视角层","隐含层","价值层"];
    // Also map dimension names to order
    const dimOrder = {"事实锚定度":0,"前提完备性":1,"逻辑链完整性":2,"机制穿透力":3,"反论覆盖度":4,"结论节制性":5};
    let inserted = false;
    for (let i=0; i<blocks.length; i++) {
      const ed = blocks[i].id.replace("block-","");
      const eo = dimOrder[ed] ?? 99;
      const io = dimOrder[item.dimension] ?? 99;
      if (eo < 0 || io < eo) { blocks[i].before(block); inserted = true; break; }
    }
    if (!inserted) $("criticismBlocks").appendChild(block);
    block.innerHTML = '<div class="dim-bar" data-action="toggle-dim" data-dim="'+item.dimension+'"><span class="dim-name" id="block-head-'+item.dimension+'">'+item.dimension+' — 1 条质疑</span><span class="dim-count" id="block-count-'+item.dimension+'">▼</span></div><div class="dim-cards" id="block-cards-'+item.dimension+'"></div>';
  }
  const cardsEl = document.getElementById("block-cards-"+item.dimension);
  cardsEl.insertAdjacentHTML("beforeend", makeCritCardHTML(item));
  const cnt = cardsEl.children.length;
  document.getElementById("block-head-"+item.dimension).textContent = item.dimension+" — "+cnt+" 条质疑";
  document.getElementById("block-count-"+item.dimension).textContent = "▼";
  cardsEl.style.display = "";
  updateCritSectionHeader();
}

function makeCritCardHTML(item) {
  const st = item.status || "none";
  const stCls = st==="resolved"?"crit-resolved":st==="disputed"?"crit-disputed":st==="ignored"?"crit-ignored":"";
  return '<div class="crit-card '+stCls+'" id="card-'+item.id+'">'+
    '<div class="crit-head">'+
      '<div class="crit-title">'+h(item.question||"")+'</div>'+
      '<span class="threat-tag '+threatCn(item.threat_level||"")+'">'+h(item.threat_level||"")+'</span>'+
      (item.track ? '<span class="track-tag">'+trackLabel(item.track)+'</span>' : "")+
    '</div>'+
    (item.analysis ? '<div class="crit-body">'+h(item.analysis)+'</div>' : "")+
    (item.consequence ? '<div class="crit-impact">后果: '+h(item.consequence)+'</div>' : "")+
    (item.anchor ? '<div class="crit-anchor">锚定: '+h(item.anchor)+'</div>' : "")+
    '<div class="crit-actions">'+
      '<button class="crit-btn crit-resolve '+(st==="resolved"?"active":"")+'" data-action="crit-resolve" data-id="'+item.id+'" title="已解决">✓ 已解决</button>'+
      '<button class="crit-btn crit-dispute '+(st==="disputed"?"active":"")+'" data-action="crit-dispute" data-id="'+item.id+'" title="反驳">✗ 反驳</button>'+
      '<button class="crit-btn crit-ignore '+(st==="ignored"?"active":"")+'" data-action="crit-ignore" data-id="'+item.id+'" title="暂不处理">− 忽略</button>'+
    '</div>'+
    (st !== "none" ? '<textarea class="crit-note" id="note-'+item.id+'" placeholder="你的回应..." data-action="crit-note" data-id="'+item.id+'">'+h(item.userNote||"")+'</textarea>' : "")+
  '</div>';
}

function setCritStatus(id, status) {
  const item = S.criticisms.find(c => c.id === id);
  if (!item) return;
  item.status = status;
  const card = document.getElementById("card-"+id);
  if (!card) return;
  card.className = "crit-card "+(status==="resolved"?"crit-resolved":status==="disputed"?"crit-disputed":status==="ignored"?"crit-ignored":"");
  card.querySelectorAll(".crit-btn").forEach(b => {
    const bs = b.classList.contains("crit-resolve")?"resolved":b.classList.contains("crit-dispute")?"disputed":b.classList.contains("crit-ignore")?"ignored":"none";
    b.classList.toggle("active", bs === status);
  });
  const noteEl = document.getElementById("note-"+id);
  if (status !== "none" && !noteEl) {
    card.insertAdjacentHTML("beforeend", '<textarea class="crit-note" id="note-'+id+'" placeholder="你的回应..." data-action="crit-note" data-id="'+id+'"></textarea>');
  } else if (status === "none" && noteEl) { noteEl.remove(); }
}

// Note input — delegated via input event
document.addEventListener("input", e => {
  const el = e.target;
  if (el.dataset.action === "crit-note") {
    const id = el.dataset.id;
    const item = S.criticisms.find(c => c.id === id);
    if (item) item.userNote = el.value;
  }
});

function renderCriticisms() {
  $("criticismBlocks").innerHTML = "";
  $("critSection").style.display = S.criticisms.length ? "" : "none";
  const groups = {};
  S.criticisms.forEach(c => {
    const d = c.dimension || "其他";
    if (!groups[d]) groups[d] = [];
    groups[d].push(c);
  });
  const dimOrder = {"事实锚定度":0,"前提完备性":1,"逻辑链完整性":2,"机制穿透力":3,"反论覆盖度":4,"结论节制性":5,"其他":6};
  Object.keys(groups).sort((a,b) => (dimOrder[a]??99)-(dimOrder[b]??99))
    .forEach(d => {
      const items = groups[d];
      const blockCls = DIM_COLOR_MAP[d]||"";
      const dimLabel = d;
      $("criticismBlocks").insertAdjacentHTML("beforeend",
        '<div class="dim-block '+blockCls+'" id="block-'+d+'">'+
          '<div class="dim-bar" data-action="toggle-dim" data-dim="'+d+'">'+
            '<span class="dim-name">'+dimLabel+' — '+items.length+' 条质疑</span>'+
            '<span class="dim-count" id="block-count-'+d+'">▼</span>'+
          '</div>'+
          '<div class="dim-cards" id="block-cards-'+d+'">'+
            items.map(c => makeCritCardHTML(c)).join("")+
          '</div>'+
        '</div>');
    });
  updateCritSectionHeader();
}

function updateCritSectionHeader() {
  const crits = S.criticisms;
  const fatal = crits.filter(c=>c.threat_level==="致命").length;
  const severe = crits.filter(c=>c.threat_level==="严重").length;
  $("critCount").textContent = crits.length+" 条 ("+fatal+"致命 "+severe+"严重)";
}

function toggleDim(dim) {
  const cards = document.getElementById("block-cards-"+dim);
  const count = document.getElementById("block-count-"+dim);
  if (!cards) return;
  const hidden = cards.style.display === "none";
  cards.style.display = hidden ? "" : "none";
  count.textContent = hidden ? "▼" : "▶";
}

// ── Timeline ────────────────────────────────────────────────────
function renderTimeline() {
  const records = S.roundRecords;
  const el = $("timeline");
  if (!records?.length) {
    el.innerHTML = '<div class="tl-dot current"><div class="tl-round">第 '+(S.round||1)+' 轮</div><div class="tl-score">进行中</div></div>';
    return;
  }
  el.innerHTML = records.map(r => {
    const st = r.passed ? "passed" : "failed";
    const isCur = r.round_number === S.round;
    return '<div class="tl-dot '+st+' '+(isCur?"current":"")+'" data-action="show-round" data-round="'+r.round_number+'">'+
      '<div class="tl-round">第 '+r.round_number+' 轮</div>'+
      '<div class="tl-score">'+(r.total_score?.toFixed(0)||0)+'/60</div>'+
      (r.criticisms?.length?'<div class="tl-crits">'+r.criticisms.length+' 条质疑</div>':"")+
    '</div>';
  }).join("");
}

// ── Round history panel ─────────────────────────────────────────
function showRoundHistory(roundNum) {
  const data = S.allRoundData[roundNum];
  if (!data) return;
  $("rhTitle").textContent = "第 "+roundNum+" 轮分析";
  let html = '<div style="margin-bottom:20px">';
  // Scores
  if (data.scores) {
    html += '<div class="section-head"><h3>深度评分</h3></div><div class="score-grid" style="margin-bottom:20px">';
    for (const [dim, score] of Object.entries(data.scores)) {
      const s = typeof score === "number" ? score : 0;
      html += '<div class="score-card"><div><div class="dim-name">'+h(dim)+'</div></div><div class="bar-wrap"><div class="bar-fill '+barClass(s)+'" style="width:'+(s*10)+'%"></div></div><div class="score-num '+numClass(s)+'">'+s.toFixed(0)+'</div></div>';
    }
    html += '</div>';
  }
  // Criticisms
  if (data.criticisms?.length) {
    html += '<div class="section-head"><h3>对抗质疑 ('+data.criticisms.length+' 条)</h3></div>';
    data.criticisms.forEach(c => {
      html += '<div class="crit-card" style="margin:6px 0">'+
        '<div class="crit-head"><div class="crit-title">'+h(c.question||"")+'</div>'+
        '<span class="threat-tag '+threatCn(c.threat_level||"")+'">'+h(c.threat_level||"")+'</span></div>'+
        (c.analysis?'<div class="crit-body">'+h(c.analysis)+'</div>':'')+
      '</div>';
    });
  }
  html += '</div>';
  $("rhContent").innerHTML = html;
  $("roundHistoryOverlay").style.display = "flex";
}

function closeRoundHistory() {
  $("roundHistoryOverlay").style.display = "none";
}

// ── Revision Modes ──────────────────────────────────────────────
function showRevisionModes() {
  const area = $("revisionArea");
  area.innerHTML = '<div class="rev-modes">'+
    '<div class="rev-mode-tabs">'+
      '<button class="rev-tab '+(S.revisionMode==="free"?"active":"")+'" data-action="rev-mode" data-mode="free">自由修订</button>'+
      '<button class="rev-tab '+(S.revisionMode==="per-crit"?"active":"")+'" data-action="rev-mode" data-mode="per-crit">逐条回应</button>'+
      '<button class="rev-tab '+(S.revisionMode==="conversational"?"active":"")+'" data-action="rev-mode" data-mode="conversational">对话辩护</button>'+
    '</div>'+
    '<div id="revModeContent"></div>'+
  '</div>';
  renderRevModeContent();
}

function switchRevMode(mode) {
  S.revisionMode = mode;
  const area = $("revisionArea");
  area.querySelectorAll(".rev-tab").forEach(t => {
    const labels = {free:"自由", "per-crit":"逐条", conversational:"对话"};
    t.classList.toggle("active", t.textContent.includes(labels[mode]));
  });
  renderRevModeContent();
}

function renderRevModeContent() {
  const el = $("revModeContent");
  if (!el) return;
  if (S.revisionMode === "free") {
    el.innerHTML = '<div class="rev-free">'+
      '<div class="rev-hint">直接修改论证。提交后系统将对比新旧版本，判断哪些批评被实质性解决。</div>'+
      '<textarea id="revisionFreeText" placeholder="在此修订你的论证..." rows="8">'+h($("argument")?.value||"")+'</textarea>'+
      '<div class="rev-btns">'+
        '<button class="btn btn--ghost" data-action="hide-revision">取消</button>'+
        '<button class="btn btn--primary" data-action="submit-revision">提交修订</button>'+
      '</div>'+
    '</div>';
  } else if (S.revisionMode === "per-crit") {
    el.innerHTML = '<div class="rev-percrit">'+
      '<div class="rev-hint">为每条质疑填写回应，然后提交。系统将检查哪些被实质性解决。</div>'+
      '<div class="rev-crit-list">'+
        S.criticisms.map(c => {
          const st = c.status||"none";
          const stCls = st==="resolved"?"resolved":st==="disputed"?"disputed":st==="ignored"?"ignored":"";
          return '<div class="rev-crit-item '+stCls+'">'+
            '<div class="rev-crit-q"><span class="threat-tag '+threatCn(c.threat_level||"")+'">'+h(c.threat_level||"")+'</span><span>'+h(c.question||"")+'</span></div>'+
            '<textarea rows="2" id="note-'+c.id+'" placeholder="你的回应..." data-action="crit-note" data-id="'+c.id+'">'+h(c.userNote||"")+'</textarea>'+
            '<div class="rev-crit-btns">'+
              '<button class="crit-btn crit-resolve '+(st==="resolved"?"active":"")+'" data-action="crit-resolve-render" data-id="'+c.id+'">✓ 已解决</button>'+
              '<button class="crit-btn crit-dispute '+(st==="disputed"?"active":"")+'" data-action="crit-dispute-render" data-id="'+c.id+'">✗ 反驳</button>'+
              '<button class="crit-btn crit-ignore '+(st==="ignored"?"active":"")+'" data-action="crit-ignore-render" data-id="'+c.id+'">− 忽略</button>'+
            '</div>'+
          '</div>';
        }).join("")+
      '</div>'+
      '<div class="rev-btns">'+
        '<button class="btn btn--ghost" data-action="hide-revision">取消</button>'+
        '<button class="btn btn--primary" data-action="submit-revision">提交修订</button>'+
      '</div>'+
    '</div>';
  } else {
    el.innerHTML = '<div class="rev-conv">'+
      '<div class="rev-hint">写一段辩护性回应，涵盖你需要为自己论证的部分。下一轮 Devil Advocate 将针对你的辩护继续追问。</div>'+
      '<textarea id="revisionInput" placeholder="写下你对质疑的回应或辩护..." rows="8">'+h($("argument")?.value||"")+'</textarea>'+
      '<div class="rev-btns">'+
        '<button class="btn btn--ghost" data-action="hide-revision">取消</button>'+
        '<button class="btn btn--primary" data-action="submit-revision">提交辩护</button>'+
      '</div>'+
    '</div>';
  }
}

// ── Converged ───────────────────────────────────────────────────
function renderConverged(data) {
  $("convergeBanner").style.display = "flex";
  $("convergeTitle").textContent = data.passed ? "论证已通过" : "对抗已收敛";
  $("convergeDetail").textContent = data.reason || "所有批评已解决或仅剩次要问题";
  hideLoading(); hideRevision();
  $("analyzeBtn").disabled = false;
  $("analyzeBtn").textContent = "开始新分析";
}

// ── Utilities ───────────────────────────────────────────────────
function showRevision() { showRevisionModes(); }
function hideRevision() { $("revisionArea").innerHTML = ""; }
function showLoading(text) { $("loadingBar").style.display="flex"; $("loadingText").textContent=text||"正在分析论证..."; }
function hideLoading() { $("loadingBar").style.display="none"; }
function showAnalysis() { $("emptyState").style.display="none"; $("analysisContent").style.display="flex"; }
function showToast(msg) { const t=$("toast"); t.textContent=msg; t.style.display="block"; setTimeout(()=>{t.style.display="none";},5000); }

// ── Init ────────────────────────────────────────────────────────
async function init() {
  try {
    const cfg = await api("/api/config");
    $("configDot").className = "dot "+(cfg.ok?"ok":"bad");
    $("configText").textContent = cfg.ok ? cfg.provider+" · "+cfg.model+" · 就绪" : (cfg.issues||[]).join("; ")||"配置异常";
    loadDraft();
  } catch(err) {
    $("configText").textContent = "无法连接服务";
  }
}
document.addEventListener("DOMContentLoaded", init);

</script>
</body>
</html>"""
