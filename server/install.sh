#!/usr/bin/env bash
# Installation des Umwelt-Backends auf Ubuntu. Idempotent (mehrfach ausfuehrbar).
# Mit Domain-Argument: API lokal + Caddy mit automatischem Let's-Encrypt-HTTPS.
#   sudo bash server/install.sh umwelt.meinedomain.de
# Ohne Argument: API direkt auf Port 80 (nur HTTP).
#   sudo bash server/install.sh
set -euo pipefail
APP_DIR="/opt/umwelt"
REPO="https://github.com/Crl191/Luxemburg-Umwelt.git"
DOMAIN="${1:-}"

echo "== 1/6 System aktualisieren =="
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq && apt-get install -y -qq python3 git ufw > /dev/null

echo "== 2/6 Code holen =="
mkdir -p "$APP_DIR"
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" pull --ff-only || echo "  (Pull uebersprungen, nutze vorhandenen Code)"
else
  git clone -q "$REPO" "$APP_DIR"
fi
mkdir -p "$APP_DIR/server/data"

if [ -n "$DOMAIN" ]; then
  echo "== 3/6 Caddy (HTTPS) installieren fuer: $DOMAIN =="
  apt-get install -y -qq caddy > /dev/null
  API_PORT=8080
  API_BIND=127.0.0.1
else
  echo "== 3/6 Keine Domain angegeben -> API direkt auf Port 80 =="
  API_PORT=80
  API_BIND=0.0.0.0
fi

echo "== 4/6 Erste Messung (falls DB leer) =="
[ -s "$APP_DIR/server/data/umwelt.sqlite" ] || python3 "$APP_DIR/server/logger.py" || true

echo "== 5/6 Systemd-Dienste einrichten =="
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
cat > /etc/systemd/system/umwelt-api.service <<EOF
[Unit]
Description=Umwelt-API (Messwert-Historie)
After=network-online.target

[Service]
WorkingDirectory=/opt/umwelt/server
Environment=API_PORT=${API_PORT}
Environment=API_BIND=${API_BIND}
ExecStart=/usr/bin/python3 /opt/umwelt/server/api.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now umwelt-logger.timer umwelt-api.service
systemctl restart umwelt-api.service

if [ -n "$DOMAIN" ]; then
  echo "== 6/6 Caddy-Konfiguration (Zertifikat kommt automatisch) =="
  cat > /etc/caddy/Caddyfile <<EOF
${DOMAIN} {
    reverse_proxy 127.0.0.1:8080
}
EOF
  systemctl enable caddy > /dev/null 2>&1 || true
  systemctl restart caddy
  echo "  Caddy laeuft, Zertifikat wird in ~1 Minute von Let's Encrypt geholt."
  HEALTH="https://${DOMAIN}/health"
else
  echo "== 6/6 Firewall (UFW) =="
  if ! ufw status | grep -q "Status: active"; then
    ufw default deny incoming
    ufw default allow outgoing
  fi
  ufw allow 22/tcp comment SSH > /dev/null
  ufw allow 80/tcp comment API > /dev/null
  ufw --force enable > /dev/null
  HEALTH="http://localhost:80/health"
fi

echo ""
echo "================ INSTALLATION FERTIG ================="
if [ -n "$DOMAIN" ]; then
  echo " Domain:   https://$DOMAIN"
  echo " Test:     curl https://$DOMAIN/health"
else
  echo " Test:     curl http://localhost:80/health"
fi
echo " Timer:    systemctl list-timers umwelt-logger.timer"
echo "======================================================="
echo " Hinweis: $HEALTH"
