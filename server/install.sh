#!/usr/bin/env bash
# Ein-Klick-Installation des Umwelt-Backends auf einem frischen Ubuntu-Server.
# Ausfuehren mit:  sudo bash server/install.sh   (mehrfach ausfuehrbar)
set -euo pipefail
APP_DIR="/opt/umwelt"
REPO="https://github.com/Crl191/Luxemburg-Umwelt.git"

echo "== 1/6 System aktualisieren =="
apt-get update -qq && apt-get install -y -qq python3 git ufw caddy curl

echo "== 2/6 Code holen =="
mkdir -p "$APP_DIR"
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" pull --ff-only || true
else
  git clone "$REPO" "$APP_DIR"
fi
mkdir -p "$APP_DIR/server/data"

echo "== 3/6 Erste Messung =="
python3 "$APP_DIR/server/logger.py" || true

echo "== 4/6 Systemd-Dienste einrichten =="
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
cat > /etc/systemd/system/umwelt-api.service <<'EOF'
[Unit]
Description=Umwelt-API (Messwert-Historie, lokal auf 8080)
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
systemctl restart umwelt-api.service

echo "== 5/6 HTTPS per Caddy + sslip.io (Let's Encrypt) =="
PUBLIC_IP=$(curl -s -4 --max-time 10 https://api.ipify.org || hostname -I | awk '{print $1}')
DOMAIN="${PUBLIC_IP}.sslip.io"
cat > /etc/caddy/Caddyfile <<EOF
${DOMAIN} {
    encode gzip
    reverse_proxy 127.0.0.1:8080
}
EOF
systemctl enable --now caddy
systemctl restart caddy
# kurz warten, bis das Zertifikat besorgt ist
for i in $(seq 1 20); do
  sleep 3
  if curl -sf "https://${DOMAIN}/health" >/dev/null 2>&1; then break; fi
done

echo "== 6/6 Firewall (UFW) =="
if ufw status | grep -q "Status: active"; then
  echo "UFW laeuft bereits, Regeln werden nur ergaenzt"
else
  ufw default deny incoming
  ufw default allow outgoing
fi
ufw allow 22/tcp comment SSH
ufw allow 80/tcp comment HTTPS-Weiterleitung
ufw allow 443/tcp comment HTTPS
ufw --force enable

echo ""
echo "================ INSTALLATION FERTIG ================"
echo " HTTPS-Adresse:        https://${DOMAIN}/health"
echo " Browser-Test:         curl https://${DOMAIN}/health"
echo " Logger (stuendlich):  systemctl list-timers umwelt-logger.timer"
echo "======================================================="
