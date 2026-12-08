#!/usr/bin/env python3
"""RadiaCode 103 -> Umwelt-Server: liest Dosisrate (+ stuendlich Spektrum)
per USB/Bluetooth und pusht sie an die /push-API des Servers.

Vorbereitung (einmalig):
    python3 -m pip install --user --break-system-packages radiacode
    (USB: udev-Regel siehe server/README.md)

Start:
    python3 radiacode-sync.py

Konfiguration: die Werte unten anpassen (SERVER, TOKEN, optional BT_ADDR).

Hinweise zur Datenquelle:
    data_buf() liefert die Dosisrate in R/h und schreibt nur periodisch
    neue Messpunkte in den internen Puffer (alle paar Sekunden bis Minuten).
    Wir warten deshalb kurz auf den naechsten Punkt, statt uns zu reconnecten.

Rueckwirkende Uebernahme (Backfill):
    Beim Start wird die im Geraet gespeicherte Mess-Historie ausgelesen
    und alle noch nicht auf dem Server vorhandenen Zeitstempel nachgeliefert.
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
BACKFILL = True                 # Geraet-Historie beim Start nachladen
# =======================================

# data_buf() liefert R/h; 1 R ~ 0,01 Sv => R/h * 10000 = uSv/h
DOSE_FACTOR = 10000.0
WAIT_EMPTY_S = 90               # max. so lange auf den naechsten Geraete-Punkt warten


def utc_ts():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")


def push(dose, cps, spectrum=None, ts=None):
    payload = {"ts": ts or utc_ts(), "dose_rate": dose, "count_rate": cps}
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


def stored_timestamps():
    """Bereits auf dem Server vorhandene Messzeitstempel (Set) abrufen."""
    known = set()
    try:
        with urllib.request.urlopen(SERVER + "/radiacode?days=30", timeout=15) as r:
            j = json.loads(r.read().decode())
        for row in j.get("rows", []):
            known.add(row[0])
    except Exception as e:
        print(f"Hinweis: Server-Historie nicht abrufbar ({e}), pushe alles")
    return known


def backfill(rc):
    """Im Geraet gespeicherte Messpunkte nachliefern, die der Server noch nicht hat."""
    buf = rc.data_buf()
    if not buf:
        print("Keine gespeicherte Historie im Geraet gefunden")
        return 0
    known = stored_timestamps()
    sent = 0
    for entry in buf:
        try:
            dt = entry.dt
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")
        except Exception:
            continue
        if ts in known:
            continue
        try:
            push(entry.dose_rate * DOSE_FACTOR, entry.count_rate, ts=ts)
            known.add(ts)
            sent += 1
        except Exception as e:
            print(f"Backfill: Punkt {ts} fehlgeschlagen: {e}")
    return sent


def read_now(rc):
    """Aktuelle Dosisrate (uSv/h) und Count-Rate (cps) lesen.
    Das Geraet schreibt data_buf-Punkte nur periodisch: kurz warten,
    bis ein neuer Punkt da ist. Liefert None, wenn der Puffer leer bleibt."""
    deadline = time.time() + WAIT_EMPTY_S
    while time.time() < deadline:
        buf = rc.data_buf()
        if buf:
            last = buf[-1]
            return last.dose_rate * DOSE_FACTOR, last.count_rate
        time.sleep(5)
    return None, None


def main():
    from radiacode import RadiaCode

    # Der Konstruktor oeffnet die Verbindung selbst (USB, oder Bluetooth
    # bei gesetztem BT_ADDR).
    rc = RadiaCode(bluetooth_mac=BT_ADDR) if BT_ADDR else RadiaCode()
    print(f"Verbunden mit RadiaCode: {rc.serial_number()}")
    print(f"Pushe alle {INTERVAL}s an {SERVER}, Spektrum alle {SPECTRUM_EVERY}s")

    if BACKFILL:
        try:
            n = backfill(rc)
            if n:
                print(f"Backfill: {n} gespeicherte Messpunkte vom Geraet nachgeliefert")
            else:
                print("Backfill: Server ist bereits auf dem neuesten Stand")
        except Exception as e:
            print(f"Backfill fehlgeschlagen (weiter im Live-Modus): {e}", file=sys.stderr)

    last_spec = 0.0
    while True:
        try:
            dose, cps = read_now(rc)
            if dose is None:
                print(f"[{utc_ts()}] Geraet-Puffer leer, warte auf naechsten Messpunkt...", file=sys.stderr)
            else:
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
            # Bei echten Verbindungsabbruechen zum Geraet: neu verbinden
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
