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

Danach läuft alles automatisch, auch nach Neustarts.

## Was installiert wird

| Baustein | Zweck |
|---|---|
| `logger.py` | Holt einmal pro Stunde Luftqualität (AQI, PM2.5, PM10, NO₂, O₃, UV) und Wetter (Temp, Regen, Feuchte, Wind) von Open-Meteo und speichert sie in SQLite |
| `api.py` | Mini-Webdienst auf Port 80: `/history?days=N` liefert die Historie als JSON, `/health` zeigt Status |
| `umwelt-logger.timer` | Systemd-Timer, startet den Logger zu jeder vollen Stunde |
| `umwelt-api.service` | Systemd-Dienst, hält die API dauerhaft am Laufen |
| UFW-Firewall | SSH (22) und API (80) offen, Rest zu |

## Standort ändern

Der Standard ist Luxemburg Stadt (49.6116, 6.1319). Für einen anderen Ort:

```bash
echo '{"lat": 49.5, "lon": 5.9, "name": "Mein Ort"}' > /opt/umwelt/server/config.json
systemctl restart umwelt-api.service
```

## Nützliche Befehle

```bash
systemctl status umwelt-api.service      # API-Status
systemctl list-timers umwelt-logger.timer  # wann läuft der Logger
journalctl -u umwelt-logger.service -n 20    # letzte Logger-Ausgaben
curl http://localhost/health                 # Selbsttest
python3 /opt/umwelt/server/logger.py         # manuelle Messung
```

## Daten

Liegen in `/opt/umwelt/server/data/umwelt.sqlite`. Sichern kann man sie
per `scp` auf den eigenen Rechner:
```bash
scp root@SERVER_IP:/opt/umwelt/server/data/umwelt.sqlite .
```
