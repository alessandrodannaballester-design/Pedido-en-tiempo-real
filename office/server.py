#!/usr/bin/env python3
"""Oficina virtual de CARGOPULSE: servidor HTTP local (solo biblioteca estandar).

Rutas:
  GET  /               sirve office/index.html
  POST /api/hook       recibe { agent, state, detail, status } (hooks de Claude Code y index.html)
  GET  /api/events     SSE: emite el estado de los 5 puestos al instante
  GET  /api/state      estado actual en JSON
  GET  /api/backlog    items de BACKLOG.md para la pizarra
  POST /api/demo       coreografia de demostracion
"""
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HOST = "127.0.0.1"
PORT = 4167
IDLE_SECONDS = 18.0
MAX_BODY = 64 * 1024
LOG_MAX = 60

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
INDEX_PATH = os.path.join(HERE, "index.html")
BACKLOG_PATH = os.path.join(ROOT, "BACKLOG.md")

SEATS = [
    ("jefe", "Jefe de Control"),
    ("ops-auditor", "ops-auditor"),
    ("api-worker-auditor", "api-worker-auditor"),
    ("ux-perf-auditor", "ux-perf-auditor"),
    ("programador", "Programador"),
]
LABELS = dict(SEATS)
ALIASES = {
    "jefe": "jefe", "jefe de control": "jefe", "control": "jefe", "lead": "jefe",
    "ops-auditor": "ops-auditor", "ops": "ops-auditor",
    "api-worker-auditor": "api-worker-auditor", "api": "api-worker-auditor",
    "ux-perf-auditor": "ux-perf-auditor", "ux": "ux-perf-auditor",
    "programador": "programador", "programmer": "programador", "developer": "programador",
}
STATES = {"libre", "planificando", "auditando", "leyendo", "editando", "ejecutando", "esperando", "error"}
ITEM_RE = re.compile(r"^\s*[-*]\s*\[( |x|X)\]\s*(.+?)\s*$")

DEMO_STEPS = [
    (0.0, "jefe", "planificando", "Plan: revisar OPS-02 y SLA", "ok"),
    (1.6, "ops-auditor", "auditando", "Estancamiento entre hitos", "ok"),
    (3.2, "ops-auditor", "leyendo", "index.html - parseEta", "ok"),
    (4.8, "api-worker-auditor", "auditando", "Contratos del Worker", "ok"),
    (6.4, "api-worker-auditor", "esperando", "Respuesta lenta de airplanes.live", "waiting"),
    (8.0, "ux-perf-auditor", "leyendo", "index.html - render del mapa", "ok"),
    (9.6, "programador", "editando", "office/index.html - render", "ok"),
    (11.2, "programador", "ejecutando", "py_compile office/server.py", "ok"),
    (12.8, "ux-perf-auditor", "error", "Timeout al cargar tiles", "error"),
    (17.0, "*", "libre", "", "ok"),
]


class Office:
    """Estado de los 5 puestos. Todas las mutaciones pasan por self.cond."""

    def __init__(self):
        self.cond = threading.Condition()
        self.version = 0
        self.seats = {sid: {"state": "libre", "detail": "", "status": "ok", "updated": 0.0, "started_at": 0.0} for sid, _ in SEATS}
        self.log = []

    @staticmethod
    def resolve(name):
        return ALIASES.get(str(name or "").strip().lower())

    def _log(self, label, state, detail):
        self.log.append({"t": int(time.time() * 1000), "agent": label, "state": state, "detail": detail})
        del self.log[:-LOG_MAX]

    def apply(self, sid, state, detail="", status="ok"):
        detail = str(detail or "")[:160]
        with self.cond:
            seat = self.seats[sid]
            if state == "libre":
                seat.update(state="libre", detail="", status="ok", updated=0.0, started_at=0.0)
            else:
                if state == "error":
                    status = "error"
                elif state == "esperando":
                    status = "waiting"
                elif status not in ("ok", "waiting", "error"):
                    status = "ok"
                # started_at = inicio del estado actual; se conserva si solo cambia el detalle
                same = seat["state"] == state and seat["state"] != "libre" and seat["started_at"]
                started = seat["started_at"] if same else time.time()
                seat.update(state=state, detail=detail, status=status, updated=time.time(), started_at=started)
            self._log(LABELS[sid], state, detail)
            self.version += 1
            self.cond.notify_all()

    def free_all(self):
        with self.cond:
            busy = [sid for sid, seat in self.seats.items() if seat["state"] != "libre"]
            for sid in busy:
                self.seats[sid].update(state="libre", detail="", status="ok", updated=0.0, started_at=0.0)
            if busy:
                self._log("Oficina", "libre", "fin de actividad")
                self.version += 1
                self.cond.notify_all()

    def apply_hook(self, data):
        """Devuelve False si el agente no existe (el handler responde 400)."""
        agent = str(data.get("agent") or "").strip().lower()
        if agent in ("*", "all"):
            self.free_all()
            return True
        sid = self.resolve(agent)
        if sid is None:
            return False
        state = str(data.get("state") or "auditando").strip().lower()
        if state in ("idle", "done", "fin"):
            state = "libre"
        if state not in STATES:
            state = "auditando"
        if state == "libre":
            self.apply(sid, "libre")
        else:
            self.apply(sid, state, data.get("detail") or "", str(data.get("status") or "ok").strip().lower())
        return True

    def reap(self):
        """Libera cualquier puesto sin actividad durante IDLE_SECONDS."""
        now = time.time()
        with self.cond:
            changed = False
            for sid, seat in self.seats.items():
                if seat["state"] != "libre" and now - seat["updated"] >= IDLE_SECONDS:
                    seat.update(state="libre", detail="", status="ok", updated=0.0, started_at=0.0)
                    self._log(LABELS[sid], "libre", "sin actividad 18 s")
                    changed = True
            if changed:
                self.version += 1
                self.cond.notify_all()

    def snapshot(self):
        """Llamar con self.cond adquirido."""
        now = time.time()
        seats = []
        for sid, label in SEATS:
            seat = self.seats[sid]
            remain = 0.0 if seat["state"] == "libre" else max(0.0, IDLE_SECONDS - (now - seat["updated"]))
            seats.append({
                "id": sid, "label": label, "state": seat["state"], "detail": seat["detail"],
                "status": seat["status"], "remain_s": round(remain, 2),
                "started_at": int(seat["started_at"] * 1000) if seat["started_at"] else None,
            })
        return {"seats": seats, "log": list(self.log), "ts": int(now * 1000)}


OFFICE = Office()
DEMO_LOCK = threading.Lock()


def _run_demo():
    try:
        start = time.time()
        for at, agent, state, detail, status in DEMO_STEPS:
            pause = start + at - time.time()
            if pause > 0:
                time.sleep(pause)
            OFFICE.apply_hook({"agent": agent, "state": state, "detail": detail, "status": status})
    finally:
        DEMO_LOCK.release()


def start_demo():
    if not DEMO_LOCK.acquire(blocking=False):
        return False
    threading.Thread(target=_run_demo, daemon=True).start()
    return True


def read_backlog():
    items = []
    try:
        with open(BACKLOG_PATH, encoding="utf-8") as f:
            for line in f:
                m = ITEM_RE.match(line)
                if m:
                    items.append({"text": m.group(2)[:140], "done": m.group(1).lower() == "x"})
    except OSError:
        pass
    return {"items": items[:30], "source": "BACKLOG.md" if items else None}


def _reaper():
    while True:
        time.sleep(0.5)
        OFFICE.reap()


class Handler(BaseHTTPRequestHandler):
    server_version = "CargoPulseOffice/1.0"

    def log_message(self, fmt, *args):
        pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "600")

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if n < 0 or n > MAX_BODY:
            return None
        raw = self.rfile.read(n) if n else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            try:
                with open(INDEX_PATH, "rb") as f:
                    body = f.read()
            except OSError:
                return self._json(500, {"ok": False, "error": "falta office/index.html"})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self._cors()
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/events":
            self._sse()
        elif path == "/api/state":
            with OFFICE.cond:
                snap = OFFICE.snapshot()
            self._json(200, snap)
        elif path == "/api/backlog":
            self._json(200, read_backlog())
        elif path == "/favicon.ico":
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._json(404, {"ok": False, "error": "no encontrado"})

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/hook":
            data = self._read_json()
            if data is None:
                return self._json(400, {"ok": False, "error": "JSON invalido"})
            if not OFFICE.apply_hook(data):
                return self._json(400, {"ok": False, "error": "agente desconocido"})
            return self._json(200, {"ok": True})
        if path == "/api/demo":
            started = start_demo()
            return self._json(200 if started else 409, {"ok": started})
        self._json(404, {"ok": False, "error": "no encontrado"})

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self._cors()
        self.end_headers()
        last = -1
        try:
            self.wfile.write(b"retry: 2000\n\n")
            self.wfile.flush()
            while True:
                with OFFICE.cond:
                    if OFFICE.version == last:
                        OFFICE.cond.wait(timeout=15)
                    changed = OFFICE.version != last
                    payload = OFFICE.snapshot() if changed else None
                    last = OFFICE.version
                if payload is None:
                    self.wfile.write(b": ping\n\n")
                else:
                    self.wfile.write(("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.flush()
        except OSError:
            return


class OfficeServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def main():
    try:
        httpd = OfficeServer((HOST, PORT), Handler)
    except OSError as e:
        print(f"No se pudo abrir {HOST}:{PORT}: {e}", file=sys.stderr)
        return 1
    threading.Thread(target=_reaper, daemon=True).start()
    print(f"Oficina virtual CARGOPULSE en http://{HOST}:{PORT}  (Ctrl+C para salir)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
