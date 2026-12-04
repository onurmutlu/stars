#!/usr/bin/env bash
# Stars Mağaza Hub'ı Docker olmadan, bu bilgisayardan Cloudflare hızlı tüneliyle yayınlar.
# Kullanım:  cd ~/code/stars && bash deploy/local-hub.sh
# Durdurmak için: Ctrl+C (sunucu ve tünel birlikte kapanır).
#
# Not: Hızlı tünel (trycloudflare.com) her başlatmada yeni bir adres verir. Betik her seferinde
# HUB_BASE_URL'i günceller ve `hubcli setup` ile platform botunu ve bağlı tüm mağazaları yeni adrese taşır.
set -euo pipefail
cd "$(dirname "$0")/.."

say() { printf "\n\033[1m%s\033[0m\n" "$*"; }
PORT="${PORT:-8000}"
mkdir -p data/hub data/logs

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

set_kv() { # .env.hub içinde KEY=VALUE yazar, değeri ekrana basmaz
  "$PY" - "$1" "$2" <<'PYEOF'
import sys, re, pathlib
key, value = sys.argv[1], sys.argv[2]
p = pathlib.Path(".env.hub"); text = p.read_text()
line = f"{key}={value}"
if re.search(rf"^{key}=", text, re.M):
    text = re.sub(rf"^{key}=.*$", lambda _m: line, text, flags=re.M)
else:
    text = text.rstrip("\n") + "\n" + line + "\n"
p.write_text(text)
PYEOF
}

# 3) Ayarlar (bir kez)
if [ ! -f .env.hub ]; then
  say "Hub ayarları (.env.hub) oluşturuluyor. Değerler sadece bu bilgisayarda kalır."
  cp hub.env.example .env.hub
  chmod 600 .env.hub
  read -rsp "Platform botunun token'ı (@BotFather, ekranda görünmez): " T; echo
  read -rp  "Platform botunun kullanıcı adı (@ olmadan): " U
  read -rp  "Senin Telegram kullanıcı ID'n (admin; @userinfobot'tan öğrenebilirsin): " A
  set_kv HUB_BOT_TOKEN "$T"; unset T
  set_kv HUB_BOT_USERNAME "$U"
  set_kv HUB_ADMIN_IDS "$A"
  while IFS= read -r line; do
    k="${line%%=*}"; v="${line#*=}"
    case "$k" in HUB_MASTER_KEY|HUB_WEBHOOK_SECRET) set_kv "$k" "$v" ;; esac
  done < <("$PY" -m app.hubcli keys)
  set_kv HUB_SUPPORT_TEXT "Plan ve ödeme desteği: @SiyahKare"
  set_kv HUB_DATA_DIR "data/hub"
  echo "HUB_MASTER_KEY .env.hub içinde. Bu dosyayı yedekle: kaybolursa bağlı mağazaların botları yeniden bağlanmalı."
fi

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
set_kv HUB_BASE_URL "$URL"
echo "Adres: $URL"

# 5) Uygulama
while IFS= read -r line || [ -n "$line" ]; do  # boşluklu değerler için `source` yerine satır satır
  k="${line%%=*}"; v="${line#*=}"
  if [[ "$line" == *=* && "$k" =~ ^[A-Z_][A-Z0-9_]*$ ]]; then export "$k=$v"; fi
done < .env.hub
"$PY" -m app.hubcli check
say "Hub başlatılıyor…"
"$PY" -m uvicorn app.hub:app --factory --host 127.0.0.1 --port "$PORT" --proxy-headers \
  >data/logs/hub.log 2>&1 &
APP_PID=$!
for _ in $(seq 1 30); do
  curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null || { echo "Hub açılmadı. Ayrıntı: data/logs/hub.log"; exit 1; }

# Tünelin dışarıdan erişilebilir olmasını bekle
for _ in $(seq 1 30); do
  curl -fsS "$URL/health" >/dev/null 2>&1 && break
  sleep 2
done

# 6) Telegram'a bağla (platform botu + bağlı tüm mağazalar yeni adrese)
say "Telegram'a bağlanıyor…"
"$PY" -m app.hubcli setup

say "Yayında: $URL"
echo "Satıcı paneli: Telegram'da @${HUB_BOT_USERNAME} → /start → Panel"
echo "Loglar: data/logs/hub.log, data/logs/tunnel.log"
echo "Bu pencere açık kaldığı sürece çalışır. Mac uykuya geçmesin diye caffeinate devrede. Durdurmak için Ctrl+C."
caffeinate -dims -w "$APP_PID" &
wait "$APP_PID"
