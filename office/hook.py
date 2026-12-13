#!/usr/bin/env python3
"""Traduce los eventos de hooks de Claude Code a la oficina virtual (solo biblioteca estandar).

Nunca bloquea ni imprime nada en stdout (en UserPromptSubmit el stdout se inyectaria en el contexto).
Los fallos se registran en office/hook.log (maximo 50 lineas).
"""
import datetime
import json
import os
import sys
import urllib.request

URL = "http://127.0.0.1:4167/api/hook"
TIMEOUT = 0.4
HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(HERE, "hook.log")
LOG_MAX = 50

ALIASES = {
    "ops-auditor": "ops-auditor",
    "api-worker-auditor": "api-worker-auditor",
    "ux-perf-auditor": "ux-perf-auditor",
    "programador": "programador",
    "jefe": "jefe",
}
SUBAGENTS = {"ops-auditor", "api-worker-auditor", "ux-perf-auditor"}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}

# Sin ProxyHandler, urllib usaria un proxy del entorno tambien para 127.0.0.1.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def log(msg):
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        lines = []
        if os.path.exists(LOG_PATH):
            with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        lines.append(f"{stamp} {msg}")
        with open(LOG_PATH, "w", encoding="utf-8") as f:
            f.write("\n".join(lines[-LOG_MAX:]) + "\n")
    except OSError:
        pass


def short(text, n=120):
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[: n - 1] + "..."


def base(path):
    return os.path.basename(str(path or "").replace("\\", "/"))


def norm_agent(name):
    return ALIASES.get(str(name or "").strip().lower())


def build_events(data):
    ev = str(data.get("hook_event_name") or "")
    tool = str(data.get("tool_name") or "")
    tin = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    sub = norm_agent(data.get("agent_type") or data.get("subagent_type"))

    if ev == "UserPromptSubmit":
        return [{"agent": "jefe", "state": "planificando", "detail": short(data.get("prompt"), 120), "status": "ok"}]

    if ev == "SubagentStart":
        if sub in SUBAGENTS:
            return [{"agent": sub, "state": "auditando", "detail": "inicio", "status": "ok"}]
        return []

    if ev == "SubagentStop":
        return [{"agent": sub, "state": "libre", "detail": ""}] if sub else []

    if ev == "Stop":
        return [{"agent": "*", "state": "libre", "detail": ""}]

    if ev == "PreToolUse":
        if tool in ("Agent", "Task"):
            target = norm_agent(tin.get("subagent_type"))
            if target in SUBAGENTS:
                return [{"agent": target, "state": "auditando",
                         "detail": short(tin.get("description") or tin.get("prompt"), 100), "status": "ok"}]
            return []
        if tool in ("Read", "Grep", "Glob"):
            target = tin.get("file_path") or tin.get("path") or tin.get("pattern")
            return [{"agent": sub or "ops-auditor", "state": "leyendo",
                     "detail": base(target) or short(target, 60), "status": "ok"}]
        if tool in EDIT_TOOLS:
            target = tin.get("file_path") or tin.get("notebook_path")
            return [{"agent": "programador", "state": "editando", "detail": base(target), "status": "ok"}]
        if tool == "Bash":
            return [{"agent": "programador", "state": "ejecutando",
                     "detail": short(tin.get("command"), 80), "status": "ok"}]
        return []

    if ev == "PostToolUse":
        resp = data.get("tool_response")
        failed = isinstance(resp, dict) and bool(resp.get("is_error") or resp.get("error"))
        if failed and tool in EDIT_TOOLS | {"Bash"}:
            return [{"agent": "programador", "state": "error", "detail": "fallo en " + tool, "status": "error"}]
        return []

    return []


def post(payload):
    req = urllib.request.Request(
        URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with OPENER.open(req, timeout=TIMEOUT) as resp:
        resp.read()


def main():
    ev_name = "?"
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", "replace") if sys.stdin else ""
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            data = {}
        ev_name = str(data.get("hook_event_name") or "?")
        for payload in build_events(data):
            post(payload)
    except Exception as e:  # nunca frenar a Claude Code
        log(f"{ev_name}: {type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
