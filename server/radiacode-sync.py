#!/usr/bin/env python3
"""RadiaCode 103 -> Umwelt-Server: liest Dosisrate (+ stuendlich Spektrum)
per Bluetooth/USB und pusht sie an die /push-API des Hetzner-Servers.

Vorbereitung (einmalig):
    pip3 install --user radiacode
    (Bluetooth: Geraet vorher koppeln, siehe README)

Start:
    python3 radiacode-sync.py

Konfiguration: die drei Werte unten anpassen (SERVER, TOKEN)."""
import json
import sys
import time
import urllib.request
from datetime import datetime, timezone

# ============ KONFIGURATION ============
SERVER = "http://2.31.160.82"   # spaeter: https://umwelt.hupu.lu
TOKEN = "HIER-DEIN-PUSH-TOKEN-EINFUEGEN"
INTERVAL = 60                   # Sekunden zwischen Dosisrate-Messungen
SPECTRUM_EVERY = 3600           # Sekunden zwischen Spektrum-Uebertragungen
BT_ADDR = None                  # z.B. "AB:CD:12:34:EF:56", oder None fuer USB/automatisch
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


def main():
    from radiacode import RadiaCode  # Erst nach pip-install verfuegbar
    rc = RadiaCode()
    if BT_ADDR:
        rc.connect_bt_serial(BT_ADDR)
    else:
        rc.connect()  # USB oder bereits gekoppeltes Bluetooth-Geraet
    print(f"Verbunden mit RadiaCode: {rc.serial_number() if hasattr(rc, 'serial_number') else 'OK'}")
    print(f"Pushe alle {INTERVAL}s an {SERVER}, Spektrum alle {SPECTRUM_EVERY}s")

    last_spec = 0.0
    while True:
        try:
            dose = rc.dose_rate()            # uSv/h
            cps = rc.count_rate() if hasattr(rc, "count_rate") else None
            spectrum = None
            now = time.time()
            if now - last_spec >= SPECTRUM_EVERY:
                s = rc.spectrum_accum() if hasattr(rc, "spectrum_accum") else rc.spectrum()
                counts = list(s.counts())
                spectrum = [[i, c] for i, c in enumerate(counts)]
                last_spec = now
            resp = push(dose, cps, spectrum)
            extra = " + Spektrum" if spectrum else ""
            print(f"[{utc_ts()}] {dose:.3f} uSv/h gepusht{extra}: {resp}")
        except urllib.error.URLError as e:
            print(f"Server nicht erreichbar: {e}", file=sys.stderr)
        except Exception as e:
            print(f"Fehler beim Lesen/Senden: {e}", file=sys.stderr)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
