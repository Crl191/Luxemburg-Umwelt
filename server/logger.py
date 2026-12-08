#!/usr/bin/env python3
"""Umwelt-Datenlogger: holt einmal pro Stunde Luftqualitaet + Wetter
und schreibt die Werte in eine SQLite-Datenbank. Nur Python-Standardbibliothek."""
import json
import sqlite3
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
DB = BASE / "data" / "umwelt.sqlite"
CFG = BASE / "config.json"

DEFAULTS = {"lat": 49.6116, "lon": 6.1319, "name": "Luxemburg (Stadt)"}


def load_config():
    cfg = dict(DEFAULTS)
    if CFG.exists():
        try:
            cfg.update(json.loads(CFG.read_text()))
        except Exception as e:
            print(f"config.json unlesbar ({e}), nutze Standardwerte", file=sys.stderr)
    return cfg


def fetch_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "umwelt-logger/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def ensure_db():
    DB.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB) as con:
        con.execute("""CREATE TABLE IF NOT EXISTS measurements (
            ts TEXT PRIMARY KEY,
            aqi REAL, pm2_5 REAL, pm10 REAL, no2 REAL, o3 REAL, uv_index REAL,
            temp REAL, rain REAL, humidity REAL, wind REAL
        )""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_ts ON measurements(ts)")


def log():
    cfg = load_config()
    lat, lon = cfg["lat"], cfg["lon"]
    aq = fetch_json(
        f"https://air-quality-api.open-meteo.com/v1/air-quality"
        f"?latitude={lat}&longitude={lon}"
        f"&current=european_aqi,pm2_5,pm10,nitrogen_dioxide,ozone,uv_index"
    )
    wx = fetch_json(
        f"https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat}&longitude={lon}"
        f"&current=temperature_2m,precipitation,relative_humidity_2m,wind_speed_10m"
    )
    a, w = aq["current"], wx["current"]
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00")
    with sqlite3.connect(DB) as con:
        con.execute(
            "INSERT OR REPLACE INTO measurements VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (ts, a.get("european_aqi"), a.get("pm2_5"), a.get("pm10"),
             a.get("nitrogen_dioxide"), a.get("ozone"), a.get("uv_index"),
             w.get("temperature_2m"), w.get("precipitation"),
             w.get("relative_humidity_2m"), w.get("wind_speed_10m")),
        )
    print(f"[{ts}] gespeichert: AQI={a.get('european_aqi')} "
          f"PM2.5={a.get('pm2_5')} Temp={w.get('temperature_2m')}")


if __name__ == "__main__":
    ensure_db()
    log()
