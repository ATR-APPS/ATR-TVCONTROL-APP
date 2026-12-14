#!/usr/bin/env python3
"""Puente del Control TV.

Corre dentro de la TV (en Termux). Recibe órdenes del control web por HTTP
y se las pasa a Android por ADB (conectándose a la propia TV en 127.0.0.1:5555).

Seguridad:
  - Solo acepta clientes con IP privada (la misma red Wi-Fi).
  - Cada orden requiere el PIN que se genera al instalar.
  - Solo ejecuta acciones de una lista fija: nunca comandos arbitrarios.
"""
import ipaddress
import json
import os
import re
import secrets
import struct
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("TVC_PORT", "8765"))
ADB = os.environ.get("TVC_ADB", "adb")
DEVICE = os.environ.get("TVC_DEVICE", "127.0.0.1:5555")
ALLOWED_ORIGINS = {"https://atr-apps.github.io"}

with open(os.path.join(BASE_DIR, "pin")) as f:
    PIN = f.read().strip()

# Códigos de tecla de Linux (input-event-codes.h) que Android traduce con Generic.kl
KEYS = {
    "up": 103, "down": 108, "left": 105, "right": 106,
    "ok": 353,            # KEY_SELECT  -> DPAD_CENTER
    "back": 158,          # KEY_BACK
    "home": 172,          # KEY_HOMEPAGE -> HOME
    "menu": 139,          # KEY_MENU
    "volup": 115, "voldown": 114, "mute": 113,
    "playpause": 164,     # KEY_PLAYPAUSE
    "rewind": 168, "forward": 208,
    "power": 142,         # KEY_SLEEP (apaga la pantalla)
    "del": 14,            # KEY_BACKSPACE
    "enter": 28,
}

APPS = {
    "youtube": "com.google.android.youtube.tv/com.google.android.apps.youtube.tv.activity.ShellActivity",
    "netflix": "com.netflix.ninja/.MainActivity",
    "prime": "com.amazon.amazonvideo.livingroom/com.amazon.ignition.IgnitionActivity",
    "disney": "com.disney.disneyplus/com.bamtechmedia.dominguez.main.MainActivity",
}
APP_NAMES = {
    "com.google.android.youtube.tv": "YouTube",
    "com.netflix.ninja": "Netflix",
    "com.amazon.amazonvideo.livingroom": "Prime Video",
    "com.disney.disneyplus": "Disney+",
    "com.spocky.projengmenu": "Inicio",
}


def adb(*args, timeout=10):
    return subprocess.run([ADB, "-s", DEVICE, *args], capture_output=True, text=True, timeout=timeout)


def key_bytes(code):
    """4 eventos input_event de 32 bits: tecla abajo, sync, tecla arriba, sync."""
    ev = lambda t, c, v: struct.pack("<IIHHi", 0, 0, t, c, v)
    data = ev(1, code, 1) + ev(0, 0, 0) + ev(1, code, 0) + ev(0, 0, 0)
    return "".join("\\%03o" % b for b in data)


KEY_CMDS = {}  # se llena al detectar el dispositivo de entrada


class Shell:
    """Una sesión `adb shell` persistente: cada orden se escribe en su entrada."""

    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.evdev = None

    def _start(self):
        subprocess.run([ADB, "connect", DEVICE], capture_output=True, timeout=15)
        if self.evdev is None:
            out = adb("shell", "getevent -pl", timeout=15).stdout
            m = re.search(r'add device \d+: (\S+)\s+name:\s+"sim-kb"', out)
            if not m:
                raise RuntimeError("No encontré el teclado virtual sim-kb")
            self.evdev = m.group(1)
            for name, code in KEYS.items():
                KEY_CMDS[name] = "printf '%s' > %s" % (key_bytes(code), self.evdev)
        self.proc = subprocess.Popen(
            [ADB, "-s", DEVICE, "shell"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def run(self, cmd):
        with self.lock:
            for _ in range(2):
                try:
                    if self.proc is None or self.proc.poll() is not None:
                        self._start()
                    self.proc.stdin.write((cmd + "\n").encode())
                    self.proc.stdin.flush()
                    return True
                except Exception:
                    self.proc = None
            return False

    def key(self, name):
        if not KEY_CMDS:
            self.run(":")  # fuerza la detección del dispositivo
        cmd = KEY_CMDS.get(name)
        return bool(cmd) and self.run(cmd)


shell = Shell()
fails = {}  # ip -> (intentos, bloqueado_hasta)
status_cache = {"t": 0, "data": None}


def text_cmd(text):
    text = "".join(ch for ch in text if 32 <= ord(ch) < 127)[:200]
    text = text.replace("%", "").replace(" ", "%s").replace("'", "'\\''")
    return "input text '%s'" % text


def current_status():
    now = time.time()
    if now - status_cache["t"] < 3 and status_cache["data"]:
        return status_cache["data"]
    data = {"adb": False, "app": None}
    try:
        out = adb("shell", "dumpsys window windows | grep -m1 mCurrentFocus", timeout=6).stdout
        data["adb"] = True
        m = re.search(r"u0 ([\w.]+)/", out)
        if m:
            data["app"] = APP_NAMES.get(m.group(1), m.group(1))
    except Exception:
        pass
    status_cache.update(t=now, data=data)
    return data


class Handler(BaseHTTPRequestHandler):
    server_version = "ControlTV/1.0"

    def log_message(self, *args):
        pass

    # ---- utilidades ----
    def _cors(self):
        origin = self.headers.get("Origin")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-PIN")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Private-Network", "true")

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _client_ok(self):
        try:
            ip = ipaddress.ip_address(self.client_address[0])
            return ip.is_private or ip.is_loopback
        except ValueError:
            return False

    def _authorized(self):
        ip = self.client_address[0]
        count, until = fails.get(ip, (0, 0))
        if time.time() < until:
            return False
        if secrets.compare_digest(self.headers.get("X-PIN", ""), PIN):
            fails.pop(ip, None)
            return True
        count += 1
        fails[ip] = (count, time.time() + 60 if count >= 8 else 0)
        return False

    def _body(self):
        n = min(int(self.headers.get("Content-Length") or 0), 4096)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    # ---- rutas ----
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if not self._client_ok():
            return self._json(403, {"error": "solo red local"})
        path = self.path.split("?")[0]
        if path == "/api/ping":
            return self._json(200, {"ok": True, "auth": self._authorized()})
        if path == "/api/status":
            if not self._authorized():
                return self._json(401, {"error": "PIN incorrecto"})
            return self._json(200, current_status())
        static = {"/": "index.html", "/index.html": "index.html",
                  "/manifest.webmanifest": "manifest.webmanifest", "/icon.svg": "icon.svg"}
        if path in static:
            fp = os.path.join(BASE_DIR, static[path])
            if os.path.exists(fp):
                with open(fp, "rb") as f:
                    body = f.read()
                ctype = {"html": "text/html; charset=utf-8", "webmanifest": "application/manifest+json",
                         "svg": "image/svg+xml"}[static[path].rsplit(".", 1)[1]]
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        self._json(404, {"error": "no existe"})

    def do_POST(self):
        if not self._client_ok():
            return self._json(403, {"error": "solo red local"})
        if not self._authorized():
            return self._json(401, {"error": "PIN incorrecto"})
        data = self._body()
        path = self.path.split("?")[0]
        if path == "/api/key" and data.get("key") in KEYS:
            return self._json(200, {"ok": shell.key(data["key"])})
        if path == "/api/app" and data.get("app") in APPS:
            ok = shell.run("am start -n " + APPS[data["app"]])
            status_cache["t"] = 0
            return self._json(200, {"ok": ok})
        if path == "/api/text" and isinstance(data.get("text"), str):
            return self._json(200, {"ok": shell.run(text_cmd(data["text"]))})
        self._json(400, {"error": "orden no válida"})


if __name__ == "__main__":
    print("Control TV escuchando en el puerto %d" % PORT, flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
