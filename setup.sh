#!/data/data/com.termux/files/usr/bin/bash
# Instala (o actualiza) el puente del Control TV dentro de Termux, en la propia TV.
# Uso:  curl -fsSL https://atr-apps.github.io/ATR-TVCONTROL-APP/setup.sh -o setup.sh && bash setup.sh
set -e
BASE="https://atr-apps.github.io/ATR-TVCONTROL-APP"
DIR="$HOME/tvcontrol"

echo "== 1/4 Instalando Python y ADB (puede tardar varios minutos)..."
if ! command -v python >/dev/null || ! command -v adb >/dev/null; then
  yes | pkg upgrade -y >/dev/null 2>&1 || true
  pkg install -y python android-tools >/dev/null
fi

echo "== 2/4 Descargando el control..."
mkdir -p "$DIR" "$HOME/.termux/boot"
for f in server.py index.html manifest.webmanifest icon.svg; do
  if [ -n "$TVC_SRC" ]; then cp "$TVC_SRC/$f" "$DIR/$f"   # instalación por ADB, sin internet
  else curl -fsSL "$BASE/$f?$(date +%s)" -o "$DIR/$f"; fi
done
[ -f "$DIR/pin" ] || python -c "import secrets; print('%06d' % secrets.randbelow(10**6))" > "$DIR/pin"

echo "== 3/4 Configurando el arranque automatico..."
cat > "$HOME/.termux/boot/tvcontrol.sh" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock
cd "$HOME/tvcontrol"
while true; do
  [ "$(wc -c < log.txt 2>/dev/null || echo 0)" -gt 200000 ] && : > log.txt
  python server.py >> log.txt 2>&1
  sleep 3
done
EOF
chmod +x "$HOME/.termux/boot/tvcontrol.sh"

# El firmware de TCL detiene Termux:Boot al encender, así que Projectivy abre Termux
# al encender o reanudar la TV: este bloque levanta el puente y cierra Termux solo.
# Para usar Termux a mano, crea antes (por ADB) el archivo /data/local/tmp/tvc-mantenimiento
BASHRC="$HOME/.bashrc"
touch "$BASHRC"
sed -i '/# >>> control-tv >>>/,/# <<< control-tv <<</d' "$BASHRC"
cat >> "$BASHRC" <<'EOF'
# >>> control-tv >>>
if [ ! -e /data/local/tmp/tvc-mantenimiento ]; then
  pgrep -f "boot/tvcontrol.sh" >/dev/null || (setsid nohup sh "$HOME/.termux/boot/tvcontrol.sh" >/dev/null 2>&1 &)
  sleep 1
  exit
fi
# <<< control-tv <<<
EOF

echo "== 4/4 Conectando con la TV. ACEPTA el aviso de depuracion en pantalla (Permitir siempre)."
adb connect 127.0.0.1:5555 >/dev/null 2>&1 || true
for i in $(seq 1 60); do
  [ "$(adb -s 127.0.0.1:5555 get-state 2>/dev/null)" = "device" ] && break
  sleep 2
done

# Que Android no cierre Termux en segundo plano para ahorrar energía.
adb -s 127.0.0.1:5555 shell "dumpsys deviceidle whitelist +com.termux" </dev/null >/dev/null 2>&1 || true

# Primero el ciclo que lo reinicia y después el puente, para no dejar dos a la vez.
pkill -f "boot/tvcontrol.sh" 2>/dev/null || true
pkill -f "python server.py" 2>/dev/null || true
sleep 1
nohup sh "$HOME/.termux/boot/tvcontrol.sh" >/dev/null 2>&1 &

IP=$(python -c "import socket; s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(('10.255.255.255', 1)); print(s.getsockname()[0])" 2>/dev/null)
echo
echo "================================================"
echo "  Control TV listo"
echo "  PIN:  $(cat "$DIR/pin")"
echo "  Red local:  http://${IP:-IP-DE-LA-TV}:8765"
echo "  Web:  $BASE/"
echo "================================================"
