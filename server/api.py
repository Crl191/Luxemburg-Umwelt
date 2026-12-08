#!/usr/bin/env python3
"""Mini-API: liefert die aufgezeichnete Messwert-Historie als JSON.
Laeuft lokal auf 127.0.0.1:8080; Caddy davor besorgt HTTPS auf 443.
Nur Python-Standardbibliothek, CORS offen fuer die App."""
import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE = Path(__file__).resolve().parent
DB = BASE / "data" / "umwelt.sqlite"

COLS = ["ts", "aqi", "pm2_5", "pm10", "no2", "o3", "uv_index",
        "temp", "rain", "humidity", "wind"]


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
    print("API laeuft auf http://127.0.0.1:8080  (Pfade: /health, /history)")
    ThreadingHTTPServer(("127.0.0.1", 8080), Handler).serve_forever()
