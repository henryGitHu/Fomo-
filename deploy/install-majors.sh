#!/usr/bin/env bash
# Installs the optional "majors" paper bot (Freqtrade) next to the scanner.
# PAPER TRADING ONLY: it runs with --dry-run and has no exchange keys.
# Run with:  scanner majors-install     (safe to run again - it keeps your results)
set -euo pipefail
cd /

DIR=/opt/crypto-scanner
VENV="$DIR/.venv-majors"
UD="$DIR/majors/user_data"

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run this with sudo (or use: scanner majors-install)."; exit 1
fi
if [ ! -f "$DIR/majors/config.json" ]; then
  echo "The majors files aren't there yet - run 'scanner update' first."; exit 1
fi

# Freqtrade + the scanner on a 1 GB server: swap stops it running out of memory.
if [ "$(swapon --show --noheadings | wc -l)" -eq 0 ]; then
  echo "==> Adding 2 GB of swap space (extra memory on disk)..."
  if [ ! -f /swapfile ]; then
    fallocate -l 2G /swapfile
    chmod 600 /swapfile
    mkswap -q /swapfile
  fi
  swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "==> Installing Freqtrade in its own folder (this takes 5-10 minutes)..."
[ -x "$VENV/bin/python" ] || sudo -u scanner python3 -m venv "$VENV"
sudo -u scanner "$VENV/bin/python" -m pip install -q --upgrade pip
sudo -u scanner "$VENV/bin/python" -m pip install -q -r "$DIR/majors/requirements.txt"

sudo -u scanner mkdir -p "$UD"

if [ ! -f "$UD/api.json" ]; then
  echo "==> Creating a private login for the bot's local web API..."
  sudo -u scanner "$VENV/bin/python" - "$UD/api.json" <<'PY'
import json, os, secrets, sys
cfg = {"api_server": {
    "enabled": True, "listen_ip_address": "127.0.0.1", "listen_port": 8080,
    "verbosity": "error", "enable_openapi": False, "CORS_origins": [],
    "username": "scanner", "password": secrets.token_urlsafe(24),
    "jwt_secret_key": secrets.token_hex(32), "ws_token": secrets.token_urlsafe(24)}}
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(cfg, f, indent=2)
PY
fi
chmod 600 "$UD/api.json"

if [ ! -f "$UD/local.json" ]; then
  echo '{"strategy": "TrendRider"}' | sudo -u scanner tee "$UD/local.json" >/dev/null
fi

echo "==> Saving the last 30 days of Kraken candles..."
sudo -u scanner bash -c "cd '$DIR' && '$VENV/bin/python' majors/lab.py collect" \
  || echo "   (couldn't download candles right now - the daily job will try again)"

echo "==> Setting it up to run all the time..."
install -m 644 "$DIR/deploy/crypto-majors.service" /etc/systemd/system/crypto-majors.service
install -m 644 "$DIR/deploy/crypto-majors-lab.service" /etc/systemd/system/crypto-majors-lab.service
install -m 644 "$DIR/deploy/crypto-majors-lab.timer" /etc/systemd/system/crypto-majors-lab.timer
install -m 755 "$DIR/deploy/scanner" /usr/local/bin/scanner
systemctl daemon-reload
systemctl enable -q --now crypto-majors-lab.timer
systemctl enable -q crypto-majors
systemctl restart crypto-majors

echo "==> Waiting for it to start..."
sleep 30
if systemctl is-active -q crypto-majors; then
  echo
  echo "=============================================================="
  echo " The majors paper bot is running (paper money only)."
  echo "   scanner majors         its balance, open and recent trades"
  echo "   scanner majors-test    backtest both strategies now"
  echo "   scanner majors-logs    watch it live (Ctrl+C to stop watching)"
  echo " Its results also appear in your hourly Telegram digest."
  echo "=============================================================="
else
  echo "It didn't start. Showing the last lines of its log:"
  journalctl -u crypto-majors -n 30 --no-pager
  exit 1
fi
