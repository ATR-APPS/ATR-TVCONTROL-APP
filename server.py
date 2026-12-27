#!/usr/bin/env python3
"""Puente del Control TV.

Corre dentro de la TV (en Termux). Recibe órdenes del control web por HTTP
y se las pasa a Android por ADB (conectándose a la propia TV en 127.0.0.1:5555).

Seguridad:
  - Solo acepta clientes con IP privada (la misma red Wi-Fi).
  - Cada orden requiere el PIN que se genera al instalar.
  - Solo ejecuta acciones de una lista fija: nunca comandos arbitrarios.
"""
import html
import ipaddress
import json
import os
import queue
import re
import secrets
import struct
import subprocess
import sys
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("TVC_PORT", "8765"))
ADB = os.environ.get("TVC_ADB", "adb")
DEVICE = os.environ.get("TVC_DEVICE", "127.0.0.1:5555")
ALLOWED_ORIGINS = {"https://atr-apps.github.io"}

with open(os.path.join(BASE_DIR, "pin")) as f:
    PIN = f.read().strip()

# Códigos de tecla de Linux (input-event-codes.h) que Android traduce con Generic.kl
# Códigos de Linux para "virtual-search" (/dev/input/event4), que usa Generic.kl.
# (sim-kb usa el mapa del control de TCL, sin letras ni teclas multimedia.)
KEYS = {
    "up": 103, "down": 108, "left": 105, "right": 106,
    "ok": 353,            # KEY_SELECT -> DPAD_CENTER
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


TV_IME = "com.tcl.inputmethod.international/.T_IME"

# Carácter -> (tecla de Linux, con Shift), para "sim-mouse" (event3): teclado completo con
# Generic.kl/US. Mientras se escribe desde el teléfono se desactiva el teclado de TCL.
CHARS = {" ": (57, False)}
for _row, _start in (("1234567890", 2), ("qwertyuiop", 16), ("asdfghjkl", 30), ("zxcvbnm", 44)):
    for _i, _ch in enumerate(_row):
        CHARS[_ch] = (_start + _i, False)
        if _ch.isalpha():
            CHARS[_ch.upper()] = (_start + _i, True)
for _ch, _code in zip("!@#$%^&*()", range(2, 12)):
    CHARS[_ch] = (_code, True)
for _plain, _shifted, _code in (("-", "_", 12), ("=", "+", 13), ("[", "{", 26), ("]", "}", 27),
                                (";", ":", 39), ("'", '"', 40), ("`", "~", 41), ("\\", "|", 43),
                                (",", "<", 51), (".", ">", 52), ("/", "?", 53)):
    CHARS[_plain] = (_code, False)
    CHARS[_shifted] = (_code, True)


def adb(*args, timeout=10):
    return subprocess.run([ADB, "-s", DEVICE, *args], capture_output=True, text=True, timeout=timeout)


def _ev(t, c, v):
    return struct.pack("<IIHHi", 0, 0, t, c, v)


def key_bytes(code, shift=False):
    """Eventos input_event de 32 bits: (Shift abajo), tecla abajo/arriba, (Shift arriba), con sync."""
    syn = _ev(0, 0, 0)
    data = _ev(1, code, 1) + syn + _ev(1, code, 0) + syn
    if shift:
        data = _ev(1, 42, 1) + syn + data + _ev(1, 42, 0) + syn
    return "".join("\\%03o" % b for b in data)


KEY_CMDS = {}  # se llena al detectar el dispositivo de entrada

# Teclas que el sistema de TCL ignora cuando vienen del teclado virtual: se mandan
# con `input keyevent` (más lento, ~2 s) en segundo plano para no bloquear la sesión.
SYSTEM_KEYS = {
    "home": "input keyevent 3 &",     # KEYCODE_HOME
    "power": "input keyevent 223 &",  # KEYCODE_SLEEP
}


ADB_LOCK = threading.Lock()  # una sola reconexión de ADB a la vez


class Shell:
    """Una sesión `adb shell` persistente.

    Cada orden se escribe en su entrada seguida de un marcador; se espera a que el
    marcador vuelva por la salida para confirmar que la orden realmente se ejecutó.
    """

    def __init__(self, detect_input=True):
        self.lock = threading.Lock()
        self.detect_input = detect_input
        self.proc = None
        self.lines = None
        self.evdev = None      # teclas del control
        self.typedev = None    # teclado para escribir
        self.count = 0
        self.last_error = ""

    def _reader(self, proc, lines):
        for raw in iter(proc.stdout.readline, b""):
            lines.put(raw.decode("utf-8", "replace").rstrip("\r\n"))
        lines.put(None)

    def _close(self):
        """Cierra la sesión de verdad: si solo se olvida, el proceso adb queda vivo en la TV."""
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass

    def _connect(self):
        with ADB_LOCK:
            state = adb("get-state").stdout.strip()
            if state == "device":
                return
            # Una conexión "offline" no se recupera con connect: primero hay que soltarla.
            subprocess.run([ADB, "disconnect", DEVICE], capture_output=True, timeout=5)
            subprocess.run([ADB, "connect", DEVICE], capture_output=True, timeout=15)
            state = adb("get-state").stdout.strip()
            if state != "device":
                raise RuntimeError("ADB no autorizado (%s): acepta el aviso en la TV" % (state or "sin conexión"))

    def _start(self):
        self._close()
        self._connect()
        if self.detect_input and self.evdev is None:
            out = adb("shell", "getevent -pl", timeout=15).stdout
            devs = dict((name, path) for path, name in
                        re.findall(r'add device \d+: (\S+)\s+name:\s+"([^"]+)"', out))
            if "virtual-search" not in devs or "sim-mouse" not in devs:
                raise RuntimeError("No encontré los dispositivos de entrada virtuales de la TV")
            self.typedev = devs["sim-mouse"]
            self.evdev = devs["virtual-search"]
            for name, code in KEYS.items():
                KEY_CMDS[name] = "printf '%s' > %s" % (key_bytes(code), self.evdev)
        self.proc = subprocess.Popen(
            [ADB, "-s", DEVICE, "shell"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        self.lines = queue.Queue()
        threading.Thread(target=self._reader, args=(self.proc, self.lines), daemon=True).start()

    def run(self, cmd, timeout=4, retry=True, wait=8):
        """Ejecuta una orden y espera su confirmación. Devuelve (ok, salida_o_error).

        retry=False: si no hubo confirmación no la repite (una tecla podría pulsarse dos veces).
        wait: cuánto esperar turno; pasado ese tiempo la orden se descarta en vez de llegar tarde.
        """
        if not self.lock.acquire(timeout=wait):
            return False, "la TV está ocupada"
        try:
            error = ""
            for _ in range(2):
                sent = False
                try:
                    if self.proc is None or self.proc.poll() is not None:
                        self._start()
                    while not self.lines.empty():
                        self.lines.get_nowait()
                    self.count += 1
                    mark = "__fin%d__" % self.count
                    self.proc.stdin.write(("%s 2>&1; echo %s\n" % (cmd, mark)).encode())
                    self.proc.stdin.flush()
                    sent = True
                    out, deadline = [], time.monotonic() + timeout
                    while True:
                        line = self.lines.get(timeout=max(0.05, deadline - time.monotonic()))
                        if line is None:
                            raise RuntimeError("la sesión ADB se cerró")
                        if line.endswith(mark):   # la salida pudo no terminar en salto de línea
                            if line[:-len(mark)]:
                                out.append(line[:-len(mark)])
                            self.last_error = ""
                            return True, "\n".join(out)
                        out.append(line)
                except queue.Empty:
                    error = "la TV no respondió a tiempo"
                except subprocess.TimeoutExpired:
                    error = "ADB no respondió a tiempo"
                except Exception as e:
                    error = str(e)
                self._close()
                if sent and not retry:
                    break
            self.last_error = error
            return False, error
        finally:
            self.lock.release()

    def ensure_device(self):
        if self.evdev is None:
            ok, err = self.run(":")  # fuerza la detección del dispositivo
            if not ok:
                return False, err
        return True, ""

    def key(self, name, times=1):
        if name in SYSTEM_KEYS:
            return self.run(SYSTEM_KEYS[name], retry=False, wait=3)
        ok, err = self.ensure_device()
        if not ok:
            return False, err
        cmd = KEY_CMDS.get(name)
        if not cmd:
            return False, "tecla desconocida"
        ok, out = self.run("; ".join([cmd] * max(1, min(int(times), 60))), retry=False, wait=3)
        if ok and out.strip():  # printf no imprime nada si todo salió bien
            self.evdev = None   # el dispositivo pudo cambiar: se vuelve a detectar
            self._close()
            return False, out.strip()
        return ok, ("" if ok else out)


shell = Shell()
fails = {}  # ip -> (intentos, bloqueado_hasta)


class Keyboard:
    """Modo teclado: desactiva el teclado de TCL mientras se escribe desde el teléfono."""

    IDLE_LIMIT = 120  # segundos sin escribir antes de restaurar el teclado de la TV

    def __init__(self):
        self.active = False
        self.last = 0.0
        self.lock = threading.Lock()
        threading.Thread(target=self._watchdog, daemon=True).start()

    def on(self):
        with self.lock:
            self.last = time.time()
            if self.active:
                return True, ""
            ok, out = shell.run("ime disable %s" % TV_IME, timeout=10)
            self.active = ok
            return ok, out

    def off(self):
        with self.lock:
            ok, out = shell.run("ime enable %s; ime set %s" % (TV_IME, TV_IME), timeout=15)
            if ok:
                self.active = False
            return ok, out

    def type(self, text):
        ok, err = self.on()
        if not ok:
            return False, err
        ok, err = shell.ensure_device()
        if not ok:
            return False, err
        # Quita acentos (á -> a, ñ -> n): la distribución US no los tiene.
        text = unicodedata.normalize("NFD", text)
        text = "".join(ch for ch in text if not unicodedata.combining(ch))[:200]
        cmds = []
        for ch in text:
            if ch in CHARS:
                code, shift = CHARS[ch]
                cmds.append("printf '%s' > %s" % (key_bytes(code, shift), shell.typedev))
        if not cmds:
            return True, ""
        return shell.run("; ".join(cmds), timeout=10, retry=False)

    def _press(self, *codes):
        """Pulsa en el teclado de escritura; varios códigos = combinación (Ctrl+A)."""
        syn = _ev(0, 0, 0)
        data = b"".join(_ev(1, c, 1) + syn for c in codes)
        data += b"".join(_ev(1, c, 0) + syn for c in reversed(codes))
        return "printf '%s' > %s" % ("".join("\\%03o" % b for b in data), shell.typedev)

    def read_field(self):
        """Texto del recuadro donde está la TV, para que el teléfono lo continúe.

        Deja el cursor al final. Si es una contraseña (no se puede leer), la borra.
        Devuelve {"found": bool, "text": str, "password": bool}.
        """
        ok, err = shell.ensure_device()
        if not ok:
            return {"found": False, "text": "", "password": False}
        dump = "/data/local/tmp/tvc-ui.xml"
        ok, out = shell.run("uiautomator dump %s >/dev/null 2>&1; cat %s; echo; rm -f %s" % (dump, dump, dump),
                            timeout=12)
        node = None
        if ok:
            for m in re.finditer(r"<node [^>]*>", out):
                tag = m.group(0)
                if 'focused="true"' in tag and "EditText" in tag:
                    node = tag
                    break
        if not node:
            return {"found": False, "text": "", "password": False}
        password = 'password="true"' in node
        text = html.unescape(re.search(r' text="([^"]*)"', node).group(1)) if not password else ""
        if password:
            shell.run("%s; %s" % (self._press(29, 30), self._press(14)))   # Ctrl+A, borrar
        else:
            shell.run(self._press(107))                                     # Fin
        return {"found": True, "text": text, "password": password}

    def restore_at_start(self):
        """Por si el puente se cerró con el modo teclado activo. Insiste hasta que ADB responda."""
        while not self.active and not self.off()[0]:
            time.sleep(30)
        start_guard()

    def _watchdog(self):
        while True:
            time.sleep(10)
            if self.active and time.time() - self.last > self.IDLE_LIMIT:
                self.off()


keyboard = Keyboard()


# Vigilante: el firmware de TCL fuerza el cierre de Termux (y con él, del puente). Este script
# corre con el usuario de ADB, fuera de Termux, así que sobrevive y vuelve a abrirlo.
# No sobrevive a un reinicio de la TV: el puente lo lanza de nuevo cada vez que arranca.
GUARD_PATH = "/data/local/tmp/tvc-guard.sh"
GUARD = r"""echo $$ > /data/local/tmp/tvc-guard.pid
miss=0; tries=0
while true; do
  sleep 15
  [ "$(cat /data/local/tmp/tvc-guard.pid)" = $$ ] || exit   # ya hay otro más nuevo
  [ -e /data/local/tmp/tvc-mantenimiento ] && continue
  if cat /proc/net/tcp /proc/net/tcp6 | grep -qi ":%04X [0]*:0000 0A"; then miss=0; tries=0; continue; fi
  miss=$((miss+1)); [ $miss -lt 2 ] && continue
  miss=0; tries=$((tries+1))
  echo "$(date) puente caido: abro Termux ($tries)" > /data/local/tmp/tvc-guard.log
  am start -n com.termux/.app.TermuxActivity >/dev/null 2>&1
  if [ $tries -ge 4 ]; then sleep 600; else sleep 45; fi
done
""" % PORT


def start_guard():
    """Instala el vigilante y reemplaza al anterior si lo había."""
    data = "".join("\\%03o" % b for b in GUARD.encode())
    pid = "/data/local/tmp/tvc-guard.pid"
    return shell.run("p=$(cat %s 2>/dev/null); [ -n \"$p\" ] && grep -q tvc-guard /proc/$p/cmdline 2>/dev/null && kill -9 $p; "
                     "printf '%s' > %s; (setsid sh %s </dev/null >/dev/null 2>&1 &)" % (pid, data, GUARD_PATH, GUARD_PATH),
                     timeout=8)


class Monitor:
    """Vigila la TV en su propia sesión ADB, sin estorbar a las teclas.

    /api/status responde con lo último que se sabe, así una consulta lenta de Android
    nunca parece una desconexión. También mantiene viva la sesión de las teclas y la
    reabre sola si se cae.
    """

    ACTIVE = 15      # segundos desde la última consulta de un teléfono para considerarlo en uso
    KEEPALIVE = 25   # cada cuánto se comprueba la sesión de las teclas

    def __init__(self):
        self.shell = Shell(detect_input=False)
        self.cond = threading.Condition()
        self.data = None
        self.gen = 0          # sube con invalidate(): descarta lecturas empezadas antes
        self.seen = 0.0
        self.wake = threading.Event()

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def invalidate(self):
        with self.cond:
            self.gen += 1
            self.data = None
        self.wake.set()

    def status(self):
        now = time.monotonic()
        idle = now - self.seen > self.ACTIVE
        self.seen = now
        if idle:
            self.invalidate()   # lo guardado es viejo: pide una lectura nueva
        with self.cond:
            self.cond.wait_for(lambda: self.data is not None, timeout=2.5)
            data = dict(self.data or {"adb": False, "app": None, "keyboard": False,
                                      "error": "Conectando con Android…"})
        data["kbdMode"] = keyboard.active
        return data

    def _read(self):
        data = {"adb": False, "app": None, "error": "", "keyboard": False}
        ok, out = self.shell.run("dumpsys window windows | grep -m1 mCurrentFocus; "
                                 "dumpsys input_method | grep -m1 -o 'mInputShown=[a-z]*'", timeout=8)
        data["adb"] = ok
        if ok:
            m = re.search(r"u0 ([\w.]+)/", out)
            if m:
                data["app"] = APP_NAMES.get(m.group(1), m.group(1))
            data["keyboard"] = "mInputShown=true" in out
        else:
            data["error"] = out
        return data

    def _loop(self):
        errors, checked = 0, 0.0
        while True:
            # Si ADB falla, reintenta cada vez más espaciado (hasta 30 s).
            self.wake.wait(timeout=min(30, 3 * 2 ** min(errors, 4)))
            self.wake.clear()
            try:
                now = time.monotonic()
                active = now - self.seen < self.ACTIVE
                if active:
                    gen = self.gen
                    data = self._read()
                    with self.cond:
                        if gen == self.gen:
                            self.data = data
                            self.cond.notify_all()
                        else:
                            self.wake.set()
                    errors = 0 if data["adb"] else errors + 1
                if now - checked > self.KEEPALIVE and (active or not shell.last_error):
                    checked = now
                    shell.run(":", wait=0.1)
            except Exception as e:
                errors += 1
                print("monitor: %s" % e, flush=True)


monitor = Monitor()


class Handler(BaseHTTPRequestHandler):
    server_version = "ControlTV/1.1"
    protocol_version = "HTTP/1.1"      # reutiliza la conexión: cada tecla no abre una nueva
    disable_nagle_algorithm = True     # sin esto, reutilizarla añade retraso a cada respuesta
    timeout = 60                       # suelta las conexiones de teléfonos que se fueron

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
            self.send_header("Access-Control-Max-Age", "7200")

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

    def _locked(self):
        return time.time() < fails.get(self.client_address[0], (0, 0))[1]

    def _authorized(self):
        ip = self.client_address[0]
        pin = self.headers.get("X-PIN", "")
        if not pin or self._locked():   # sin PIN no es un intento fallido
            return False
        if secrets.compare_digest(pin.encode(), PIN.encode()):
            fails.pop(ip, None)
            return True
        count, until = fails.get(ip, (0, 0))
        count = 1 if until else count + 1
        fails[ip] = (count, time.time() + 60 if count >= 8 else 0)
        return False

    def _deny(self):
        if self._locked():
            return self._json(429, {"error": "Demasiados intentos: espera un minuto"})
        return self._json(401, {"error": "PIN incorrecto"})

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 <= n <= 4096:
                self.close_connection = True   # no se lee entero: la conexión no se puede reutilizar
                return {}
            data = json.loads(self.rfile.read(n) or b"{}")
            return data if isinstance(data, dict) else {}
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
            return self._json(200, {"ok": True, "service": "control-tv",
                                    "auth": self._authorized(), "locked": self._locked()})
        if path == "/api/status":
            if not self._authorized():
                return self._deny()
            return self._json(200, monitor.status())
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
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)
                return
        self._json(404, {"error": "no existe"})

    def do_POST(self):
        data = self._body()   # se lee siempre: si quedara a medias dañaría la siguiente petición
        if not self._client_ok():
            return self._json(403, {"error": "solo red local"})
        if not self._authorized():
            return self._deny()
        path = self.path.split("?")[0]
        if path == "/api/key" and data.get("key") in KEYS:
            times = data.get("times", 1)
            ok, err = shell.key(data["key"], times if isinstance(times, int) else 1)
            if keyboard.active:
                keyboard.last = time.time()
            return self._json(200 if ok else 503, {"ok": ok, "error": err})
        if path == "/api/kbd" and isinstance(data.get("on"), bool):
            ok, out = keyboard.on() if data["on"] else keyboard.off()
            monitor.invalidate()
            reply = {"ok": ok, "error": "" if ok else out}
            if ok and data["on"] and data.get("read"):
                reply["field"] = keyboard.read_field()
            return self._json(200 if ok else 503, reply)
        if path == "/api/app" and data.get("app") in APPS:
            ok, out = shell.run("am start -n " + APPS[data["app"]], timeout=10)
            monitor.invalidate()
            return self._json(200 if ok else 503, {"ok": ok, "error": "" if ok else out})
        if path in ("/api/type", "/api/text") and isinstance(data.get("text"), str):
            ok, out = keyboard.type(data["text"])
            return self._json(200 if ok else 503, {"ok": ok, "error": "" if ok else out})
        self._json(400, {"error": "orden no válida"})


class Server(ThreadingHTTPServer):
    request_queue_size = 64
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):   # el teléfono cortó: no es un error
            super().handle_error(request, client_address)


if __name__ == "__main__":
    server = Server(("0.0.0.0", PORT), Handler)
    print("Control TV escuchando en el puerto %d" % PORT, flush=True)
    threading.Thread(target=keyboard.restore_at_start, daemon=True).start()
    monitor.start()
    server.serve_forever()
