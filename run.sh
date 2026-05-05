#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f .env ]; then
  echo "❌ Missing .env file. Copy .env.example to .env and fill in your keys."
  exit 1
fi

# If a .venv exists but its python doesn't run (e.g. a stale venv built on
# another OS — the folder shipped with this project may contain one), rebuild.
if [ -d .venv ] && ! .venv/bin/python -c 'import sys' >/dev/null 2>&1; then
  echo "♻️  Existing .venv is broken or from another OS — rebuilding..."
  rm -rf .venv 2>/dev/null || {
    echo "   (Couldn't remove .venv — try: sudo rm -rf .venv  then re-run.)"
    exit 1
  }
fi

if [ ! -d .venv ]; then
  echo "📦 Creating virtualenv..."
  python3 -m venv .venv
fi

# shellcheck disable=SC1091
source .venv/bin/activate

echo "📦 Installing/updating dependencies..."
pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt

# Detect LAN IP on macOS so you know what to type on your phone.
PORT="${PORT:-5005}"
LAN_IP=$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo "your-mac-ip")

echo ""
echo "✅ Starting server"
echo "   On this Mac:  https://localhost:${PORT}"
echo "   On your phone (same WiFi):  https://${LAN_IP}:${PORT}"
echo ""
echo "   ⚠️  Your phone will warn 'Not Private' (self-signed cert)."
echo "       Tap 'Advanced' → 'visit anyway'. Mic only works over HTTPS."
echo ""

exec python server.py
