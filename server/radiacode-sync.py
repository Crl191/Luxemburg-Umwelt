#!/usr/bin/env python3
"""RadiaCode 103 -> Umwelt-Server: liest Dosisrate (+ stuendlich Spektrum)
per USB/Bluetooth und pusht sie an die /push-API des Servers.

Vorbereitung (einmalig):
    python3 -m pip install --user --break-system-packages radiacode
    (USB: udev-Regel siehe server/README.md)

Start:
    python3 radiacode-sync.py

Konfiguration: die Werte unten anpassen (SERVER, TOKEN, optional BT_ADDR).
"""
import json
import sys
import time
import urllib.request
from datetime import datetime, timezone

# ============ KONFIGURATION ============
SERVER = "https://umwelt.hupu.lu"
TOKEN = "HIER-DEIN-PUSH-TOKEN-EINFUEGEN"
INTERVAL = 60                   # Sekunden zwischen Dosisrate-Messungen
SPECTRUM_EVERY = 3600           # Sekunden zwischen Spektrum-Uebertragungen
BT_ADDR = None                  # z.B. "AB:CD:12:34:EF:56", oder None fuer USB
# =======================================


def utc_ts():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")


def push(dose, cps, spectrum=None):
    payload = {"ts": utc_ts(), "dose_rate": dose, "count_rate": cps}
    if spectrum is not None:
        payload["spectrum"] = spectrum
    req = urllib.request.Request(
        SERVER + "/push",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-Token": TOKEN},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())


def read_now(rc):
    """Aktuelle Dosisrate (uSv/h) und Count-Rate (cps) aus dem Geraet lesen.
    data_buf() liefert die letzten Messpunkte; der letzte ist der aktuelle."""
    buf = rc.data_buf()
    if not buf:
        raise RuntimeError("Geraet liefert keine Daten (data_buf leer)")
    last = buf[-1]
    return last.dose_rate, last.count_rate


def main():
    from radiacode import RadiaCode

    # Der Konstruktor oeffnet die Verbindung selbst (USB, oder Bluetooth
    # bei gesetztem BT_ADDR) -- connect() existiert in neueren Version nicht mehr.
    rc = RadiaCode(bluetooth_mac=BT_ADDR) if BT_ADDR else RadiaCode()
    print(f"Verbunden mit RadiaCode: {rc.serial_number()}")
    print(f"Pushe alle {INTERVAL}s an {SERVER}, Spektrum alle {SPECTRUM_EVERY}s")

    last_spec = 0.0
    while True:
        try:
            dose, cps = read_now(rc)
            spectrum = None
            now = time.time()
            if now - last_spec >= SPECTRUM_EVERY:
                s = rc.spectrum()          # aktuelles Spektrum (Kanalsummen)
                spectrum = [[i, c] for i, c in enumerate(s.counts)]
                last_spec = now
            resp = push(dose, cps, spectrum)
            extra = " + Spektrum" if spectrum else ""
            print(f"[{utc_ts()}] {dose:.3f} uSv/h gepusht{extra}: {resp}")
        except urllib.error.URLError as e:
            print(f"Server nicht erreichbar: {e}", file=sys.stderr)
        except Exception as e:
            print(f"Fehler beim Lesen/Senden: {e}", file=sys.stderr)
            # Bei Verbindungsabbruch zum Geraet: neu verbinden
            try:
                rc.close()
            except Exception:
                pass
            try:
                rc = RadiaCode(bluetooth_mac=BT_ADDR) if BT_ADDR else RadiaCode()
                print("Verbindung zum Geraet neu aufgebaut")
            except Exception as e2:
                print(f"Wiederverbindung fehlgeschlagen: {e2}", file=sys.stderr)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
