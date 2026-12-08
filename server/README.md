# 🖥️ Umwelt-Backend (für den Hetzner-Server)

Dieses Verzeichnis (`server/`) enthält das Backend, das auf deinem
Hetzner-Server läuft und stündlich Luftqualität + Wetter aufzeichnet.

## Installation (einmalig, auf dem Server)

Nach dem ersten SSH-Login (`ssh root@SERVER_IP`):

```bash
apt-get update && apt-get install -y git
git clone https://github.com/Crl191/Luxemburg-Umwelt.git
cd Luxemburg-Umwelt
sudo bash server/install.sh
```

Danach läuft alles automatisch, auch nach Neustarts. Das Skript kann
beliebig oft erneut ausgeführt werden (z. B. nach `git pull`).

## Was installiert wird

| Baustein | Zweck |
|---|---|
| `logger.py` | Holt einmal pro Stunde Luftqualität (AQI, PM2.5, PM10, NO₂, O₃, UV) und Wetter (Temp, Regen, Feuchte, Wind) von Open-Meteo und speichert sie in SQLite |
| `api.py` | Mini-Webdienst, lokal auf Port 8080: `/history?days=N` liefert die Historie als JSON, `/health` zeigt Status |
| Caddy | Webserver mit automatischem Let's-Encrypt-Zertifikat: HTTPS unter `https://SERVER-IP.sslip.io` ( sslip.io wandelt die IP in einen Zertifikats-fähigen Namen um, keine eigene Domain nötig) |
| `umwelt-logger.timer` | Systemd-Timer, startet den Logger zu jeder vollen Stunde |
| `umwelt-api.service` | Systemd-Dienst, hält die API dauerhaft am Laufen |
| UFW-Firewall | SSH (22), HTTP (80, nur Weiterleitung) und HTTPS (443) offen, Rest zu |

**Wichtig für die App:** Die App-Seite läuft unter HTTPS und darf deshalb
keine reinen `http://`-Adressen abrufen (Mixed-Content-Sperre des Browsers).
Deshalb in der App immer die Adresse `https://SERVER-IP.sslip.io` eintragen.

## Standort ändern

Der Standard ist Luxemburg Stadt (49.6116, 6.1319). Für einen anderen Ort:

```bash
echo '{"lat": 49.5, "lon": 5.9, "name": "Mein Ort"}' > /opt/umwelt/server/config.json
systemctl restart umwelt-api.service
```

## Nützliche Befehle

```bash
systemctl status umwelt-api.service         # API-Status
systemctl status caddy                      # HTTPS-Webserver-Status
systemctl list-timers umwelt-logger.timer   # wann läuft der Logger
journalctl -u umwelt-logger.service -n 20   # letzte Logger-Ausgaben
curl https://localhost/health               # Selbsttest (über Caddy)
python3 /opt/umwelt/server/logger.py        # manuelle Messung
```

## Daten

Liegen in `/opt/umwelt/server/data/umwelt.sqlite`. Sichern kann man sie
per `scp` auf den eigenen Rechner:
```bash
scp root@SERVER_IP:/opt/umwelt/server/data/umwelt.sqlite .
```
