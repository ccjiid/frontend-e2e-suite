#!/usr/bin/env bash
set -u
cd "$(dirname "$0")"

if ! python3 -c "import requests" >/dev/null 2>&1; then
  echo "[$(date)] Installing Python dependencies..."
  pip3 install -r requirements.txt || pip install -r requirements.txt || true
fi

while true; do
  echo "[$(date)] Starting Blogger -> Telegram Auto-Uploader..."
  python3 bot.py
  echo "[$(date)] Script stopped. Auto-restarting in 5s..."
  sleep 5
done
