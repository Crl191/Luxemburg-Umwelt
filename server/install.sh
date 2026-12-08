#!/usr/bin/env bash
# Ein-Klick-Installation des Umwelt-Backends auf einem frischen Ubuntu-Server.
# Ausfuehren mit:  sudo bash server/install.sh
set -euo pipefail
APP_DIR="/opt/umwelt"
REPO="https://github.com/Crl191/Luxemburg-Umwelt.git"

echo "== 1/5 System aktualisieren =="
apt-get update -qq && apt-get install -y -qq python3 python3-venv git ufw

echo "== 2/5 Code holen =="
mkdir -p "$APP_DIR"
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" pull --ff-only
else
  git clone "$REPO" "$APP_DIR"
fi
mkdir -p "$APP_DIR/server/data"

echo "== 3/5 Erste Messung =="
python3 "$APP_DIR/server/logger.py" || true

echo "== 4/5 Systemd-Dienste einrichten =="
# Stduendlicher Logger
cat > /etc/systemd/system/umwelt-logger.service <<'EOF'
[Unit]
Description=Umwelt-Datenlogger (einmalig pro Stunde)
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=/opt/umwelt/server
ExecStart=/usr/bin/python3 /opt/umwelt/server/logger.py
EOF
cat > /etc/systemd/system/umwelt-logger.timer <<'EOF'
[Unit]
Description=Umwelt-Logger stuendlich ausfuehren

[Timer]
OnCalendar=hourly
Persistent=true

[Install]
WantedBy=timers.target
EOF
# API-Server auf Port 80
cat > /etc/systemd/system/umwelt-api.service <<'EOF'
[Unit]
Description=Umwelt-API (Messwert-Historie)
After=network-online.target

[Service]
WorkingDirectory=/opt/umwelt/server
ExecStart=/usr/bin/python3 /opt/umwelt/server/api.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now umwelt-logger.timer umwelt-api.service

echo "== 5/5 Firewall (UFW) =="
if ufw status | grep -q "Status: active"; then
  echo "UFW laeuft bereits, Regeln werden nur ergaenzt"
else
  ufw default deny incoming
  ufw default allow outgoing
fi
ufw allow 22/tcp comment SSH
ufw allow 80/tcp comment API
ufw --force enable

echo ""
echo "================ INSTALLATION FERTIG ================"
echo " Logger (staendlich):   systemctl list-timers umwelt-logger.timer"
echo " API:                   curl http://localhost:80/health"
echo " Naechster Log-Lauf:    systemctl start umwelt-logger.service"
echo "======================================================="
