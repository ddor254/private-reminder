#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

# Sanity checks
command -v node >/dev/null || { echo "❌ node not installed. Run: brew install node"; exit 1; }

if [ ! -d node_modules ]; then
  echo "📦 Installing whatsapp-web.js dependencies (one-time, ~30s)..."
  npm install --silent
fi

echo ""
echo "✅ Starting WhatsApp bridge on http://127.0.0.1:3000"
echo ""
echo "   On first run, scan the QR code that appears below with WhatsApp on"
echo "   your phone:  Settings → Linked Devices → Link a Device."
echo "   Session is saved to ./session/ — you'll only need to scan once."
echo ""

exec node bridge.js
