# 🖥️ Umwelt-Backend (für den Hetzner-Server)

Backend auf dem Hetzner-Server: zeichnet stündlich Luftqualität + Wetter auf
und nimmt Messwerte vom RadiaCode 103 entgegen.

## Installation (einmalig, auf dem Server)

Nach dem ersten SSH-Login (`ssh root@SERVER_IP`):

```bash
git clone https://github.com/Crl191/Luxemburg-Umwelt.git
cd Luxemburg-Umwelt
sudo bash server/install.sh              # HTTP auf Port 80
sudo bash server/install.sh umwelt.hupu.lu  # mit HTTPS + Zertifikat (sobald Domain aktiv)
```

## Bausteine

| Datei | Zweck |
|---|---|
| `logger.py` | Holt stündlich Luftqualität + Wetter von Open-Meteo in SQLite |
| `api.py` | Webdienst: `/history`, `/radiacode`, `/spectrum` (Abruf) und `POST /push` (RadiaCode-Empfang, token-geschützt) |
| `radiacode-sync.py` | Läuft auf dem Heim-PC: liest den RadiaCode 103 per Bluetooth/USB und pusht Dosisrate + Spektrum an den Server |
| `install.sh` | Idempotente Installation; mit Domain-Argument wird Caddy + Let's-Encrypt eingerichtet |

## RadiaCode 103 anbinden (auf dem Heim-PC, nicht auf dem Server)

1. Bluetooth-Gerät koppeln (Einmalig):
   ```bash
   bluetoothctl scan on        # MAC-Adresse des RadiaCode notieren (RC-...)
   bluetoothctl pair AB:CD:12:34:EF:56   # PIN des Geräts eingeben (steht in der RadiaCode-App)
   bluetoothctl trust AB:CD:12:34:EF:56
   ```
2. Bibliothek installieren: `pip3 install --user radiacode`
3. Push-Token vom Server holen (per SSH):
   `cat /opt/umwelt/server/push_token.txt`
4. In `radiacode-sync.py` oben `SERVER` und `TOKEN` eintragen, ggf. `BT_ADDR`.
5. Start: `python3 radiacode-sync.py` (Test) — für Dauerbetrieb siehe systemd-Unit unten.

### Dauerbetrieb auf dem PC (optional)

```bash
mkdir -p ~/.config/systemd/user && cat > ~/.config/systemd/user/radiacode-sync.service <<'EOF'
[Unit]
Description=RadiaCode -> Umwelt-Server
After=bluetooth.target

[Service]
ExecStart=/usr/bin/python3 /PFAD/ZU/radiacode-sync.py
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
EOF
systemctl --user enable --now radiacode-sync.service
journalctl --user -u radiacode-sync -f
```

## Nützliche Befehle (Server)

```bash
systemctl status umwelt-api.service
systemctl list-timers umwelt-logger.timer
journalctl -u umwelt-logger.service -n 20
curl http://localhost/health            # bzw. https://umwelt.hupu.lu/health
```

## Daten

`/opt/umwelt/server/data/umwelt.sqlite` (Wetter + RadiaCode-Messungen)
und `/opt/umwelt/server/push_token.txt` (Zugangs-Token).
