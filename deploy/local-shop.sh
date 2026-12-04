#!/usr/bin/env bash
# Stars Mağaza'yı (tek mağaza, mevcut .env) Docker olmadan, bu bilgisayardan Cloudflare hızlı tüneliyle yayınlar.
# Kullanım:  cd ~/code/stars && bash deploy/local-shop.sh
# Durdurmak için: Ctrl+C (sunucu ve tünel birlikte kapanır).
#
# Not: Hızlı tünel (trycloudflare.com) her başlatmada yeni bir adres verir. Betik her seferinde
# WEBAPP_URL'i günceller ve `app.cli setup` ile botun webhook'unu ve Mağaza butonunu yeni adrese taşır.
set -euo pipefail
cd "$(dirname "$0")/.."

say() { printf "\n\033[1m%s\033[0m\n" "$*"; }
PORT="${PORT:-8000}"
mkdir -p data/logs

# 1) Araçlar
command -v python3 >/dev/null || { echo "python3 bulunamadı."; exit 1; }
if ! command -v cloudflared >/dev/null; then
  if command -v brew >/dev/null; then say "cloudflared kuruluyor…"; brew install cloudflared
  else echo "cloudflared bulunamadı: brew install cloudflared"; exit 1; fi
fi

# 2) Python ortamı (bir kez)
if [ ! -d .venv ]; then
  say "Python ortamı hazırlanıyor (bir kez)…"
  python3 -m venv .venv
  .venv/bin/pip install --quiet --upgrade pip
  .venv/bin/pip install --quiet -r requirements.txt
fi
PY=.venv/bin/python

set_kv() { # .env içinde KEY=VALUE yazar, değeri ekrana basmaz
  "$PY" - "$1" "$2" <<'PYEOF'
import sys, re, pathlib
key, value = sys.argv[1], sys.argv[2]
p = pathlib.Path(".env"); text = p.read_text()
line = f"{key}={value}"
if re.search(rf"^{key}=", text, re.M):
    text = re.sub(rf"^{key}=.*$", lambda _m: line, text, flags=re.M)
else:
    text = text.rstrip("\n") + "\n" + line + "\n"
p.write_text(text)
PYEOF
}

[ -f .env ] || { echo ".env bulunamadı: önce tek mağaza kurulumunu yap (README)."; exit 1; }
[ -f products.json ] || cp products.example.json products.json
mkdir -p data

# 4) Tünel
say "Cloudflare tüneli açılıyor…"
TUNNEL_LOG=data/logs/tunnel.log; : > "$TUNNEL_LOG"
cloudflared tunnel --no-autoupdate --url "http://127.0.0.1:$PORT" >"$TUNNEL_LOG" 2>&1 &
TUNNEL_PID=$!
APP_PID=""
cleanup() { say "Kapatılıyor…"; [ -n "$APP_PID" ] && kill "$APP_PID" 2>/dev/null || true; kill "$TUNNEL_PID" 2>/dev/null || true; }
trap cleanup EXIT INT TERM

URL=""
for _ in $(seq 1 60); do
  URL=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$TUNNEL_LOG" | head -1 || true)
  [ -n "$URL" ] && break
  sleep 1
done
[ -n "$URL" ] || { echo "Tünel adresi alınamadı. Ayrıntı: $TUNNEL_LOG"; exit 1; }
set_kv WEBAPP_URL "$URL"
echo "Adres: $URL"

# 5) Uygulama
while IFS= read -r line || [ -n "$line" ]; do  # boşluklu değerler için `source` yerine satır satır
  k="${line%%=*}"; v="${line#*=}"; v="${v%\"}"; v="${v#\"}"
  if [[ "$line" == *=* && "$k" =~ ^[A-Z_][A-Z0-9_]*$ ]]; then export "$k=$v"; fi
done < .env
"$PY" -m app.cli check
say "Mağaza başlatılıyor…"
"$PY" -m uvicorn app.main:app --factory --host 127.0.0.1 --port "$PORT" --proxy-headers \
  >data/logs/shop.log 2>&1 &
APP_PID=$!
for _ in $(seq 1 30); do
  curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null || { echo "Mağaza açılmadı. Ayrıntı: data/logs/shop.log"; exit 1; }

# Tünelin dışarıdan erişilebilir olmasını bekle
for _ in $(seq 1 30); do
  curl -fsS "$URL/health" >/dev/null 2>&1 && break
  sleep 2
done

# 6) Telegram'a bağla (webhook + Mağaza butonu + komutlar)
say "Telegram'a bağlanıyor…"
"$PY" -m app.cli setup

say "Yayında: $URL"
echo "Telegram'da botuna /start yaz ve Mağaza butonuna bas. Satış .env içinde SALES_ENABLED=true olana kadar kapalıdır."
echo "Loglar: data/logs/shop.log, data/logs/tunnel.log"
echo "Bu pencere açık kaldığı sürece çalışır. Mac uykuya geçmesin diye caffeinate devrede. Durdurmak için Ctrl+C."
caffeinate -dims -w "$APP_PID" &
wait "$APP_PID"
