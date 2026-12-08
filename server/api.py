#!/usr/bin/env python3
"""Mini-API: liefert die aufgezeichnete Messwert-Historie als JSON.
Port/Bindung ueber Umgebungsvariablen steuerbar:
  API_PORT (Standard 8080), API_BIND (Standard 127.0.0.1)
Nur Python-Standardbibliothek, CORS offen fuer die App."""
import json
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE = Path(__file__).resolve().parent
DB = BASE / "data" / "umwelt.sqlite"

PORT = int(os.environ.get("API_PORT", "8080"))
BIND = os.environ.get("API_BIND", "127.0.0.1")

COLS = ["ts", "aqi", "pm2_5", "pm10", "no2", "o3", "uv_index",
        "temp", "rain", "humidity", "wind"]


def ensure_db():
    """DB anlegen, falls sie fehlt, damit /health nie abstuerzt."""
    DB.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB) as con:
        con.execute("""CREATE TABLE IF NOT EXISTS measurements (
            ts TEXT PRIMARY KEY,
            aqi REAL, pm2_5 REAL, pm10 REAL, no2 REAL, o3 REAL, uv_index REAL,
            temp REAL, rain REAL, humidity REAL, wind REAL
        )""")


class Handler(BaseHTTPRequestHandler):
    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/health":
            with sqlite3.connect(DB) as con:
                n = con.execute("SELECT COUNT(*) FROM measurements").fetchone()[0]
            return self._json({"ok": True, "measurements": n})
        if u.path == "/history":
            q = parse_qs(u.query)
            days = min(int(q.get("days", ["7"])[0]), 3650)
            with sqlite3.connect(DB) as con:
                rows = con.execute(
                    f"SELECT {','.join(COLS)} FROM measurements "
                    f"ORDER BY ts DESC LIMIT ?", (days * 24,)
                ).fetchall()
            return self._json({"cols": COLS, "rows": rows})
        self._json({"error": "not found", "paths": ["/health", "/history?days=N"]}, 404)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    ensure_db()
    print(f"API laeuft auf http://{BIND}:{PORT}  (Pfade: /health, /history)")
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()
