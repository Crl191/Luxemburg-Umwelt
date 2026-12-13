#!/usr/bin/env python3
"""Umwelt-API: Messwert-Historie als JSON + Push-Endpunkt fuer den RadiaCode.
Laeuft hinter Caddy (HTTPS) oder direkt (HTTP). Nur Python-Standardbibliothek."""
import json
import urllib.request
import xml.etree.ElementTree as ET
import os
import secrets
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone, timedelta
from collections import defaultdict, deque
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE = Path(__file__).resolve().parent
DB = BASE / "data" / "umwelt.sqlite"
TOKEN_FILE = BASE / "push_token.txt"

PORT = int(os.environ.get("API_PORT", "8080"))
BIND = os.environ.get("API_BIND", "127.0.0.1")
TRAFFIC_LIMIT_BYTES = int(os.environ.get("TRAFFIC_LIMIT_BYTES", str(500 * 1024**3)))
VIEW_TOKEN = os.environ.get("VIEW_TOKEN", "").strip()
RL_WINDOW = int(os.environ.get("RL_WINDOW", "60"))        # Sekunden
RL_MAX = int(os.environ.get("RL_MAX", "120"))             # max. Requests pro IP im Fenster
_rl_hits = defaultdict(deque)
_rl_lock = threading.Lock()


# --- Open-Meteo-Proxy: eigene IP statt Heimanschluss, 5 Minuten im Speicher cachen ---
_METEO_HOSTS = ("api.open-meteo.com", "air-quality-api.open-meteo.com",
                "archive-api.open-meteo.com", "historical-forecast-api.open-meteo.com")
_METEO_TTL = 300  # Sekunden
_METEO_CACHE = {}
_METEO_LOCK = threading.Lock()


def meteo_fetch(url):
    """Whitelisted Open-Meteo-Anfrage holen (oder aus dem Cache). Liefert (body, fehler)."""
    p = urlparse(url)
    if p.scheme != "https" or p.netloc not in _METEO_HOSTS or not p.path:
        return None, "host nicht erlaubt"
    now = datetime.now(timezone.utc).timestamp()
    with _METEO_LOCK:
        eintrag = _METEO_CACHE.get(url)
        if eintrag and now - eintrag[0] < _METEO_TTL:
            return eintrag[1], None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "hupu-meteo-proxy/1.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            if r.status != 200:
                return None, f"upstream HTTP {r.status}"
            body = r.read()
    except Exception as ex:
        # Fallback: zuletzt gecachte (aeltere) Antwort, damit die App nicht leer bleibt
        with _METEO_LOCK:
            alt = _METEO_CACHE.get(url)
        if alt:
            return alt[1], None
        return None, str(ex)
    with _METEO_LOCK:
        _METEO_CACHE[url] = (now, body)
        if len(_METEO_CACHE) > 500:
            aeltestes = min(_METEO_CACHE, key=lambda k: _METEO_CACHE[k][0])
            _METEO_CACHE.pop(aeltestes, None)
    return body, None


# --- CITA-Verkehrszähler: DATEX-II-Echtdaten der Autobahnen um Luxemburg-Stadt ---
# Quelle: cita.lu (Centre de gestion de la circulation), Lizenz CC0 (data.public.lu)
_CITA_FEEDS = ("a1", "a3", "a4", "a6", "a7", "a13", "b40")
_CITA_TTL = 120  # Sekunden Speicher-Cache
_CITA_CACHE = {"t": 0.0, "data": None}
_CITA_LOCK = threading.Lock()


def verkehr_logger():
    """Daemon-Thread: einmal pro Stunde die CITA-Autobahnwerte in die DB loggen
    (Grundlage fuer eigene Jahres-/Wochenstatistiken)."""
    import time as _t
    while True:
        try:
            daten, _ = cita_data()
            if daten and daten.get("strassen"):
                ts = daten["stand"][:13] + ":00:00"
                with closing(sqlite3.connect(DB)) as con, con:
                    for st in daten["strassen"]:
                        if st.get("speed") is not None:
                            con.execute(
                                "INSERT OR REPLACE INTO verkehr_log (ts, strasse, speed, flow) VALUES (?, ?, ?, ?)",
                                (ts, st["id"], st["speed"], st.get("flow")))
        except Exception:
            pass
        _t.sleep(3600)


def cita_data():
    """Autobahn-Echtdaten je Strasse aggregiert: O-Geschwindigkeit und Fahrzeuge/Stunde."""
    now = datetime.now(timezone.utc).timestamp()
    with _CITA_LOCK:
        if _CITA_CACHE["data"] and now - _CITA_CACHE["t"] < _CITA_TTL:
            return _CITA_CACHE["data"], None
    out = []
    for name in _CITA_FEEDS:
        try:
            req = urllib.request.Request(
                f"https://www.cita.lu/info_trafic/datex/trafficstatus_{name}",
                headers={"User-Agent": "hupu-verkehr/1.0"})
            with urllib.request.urlopen(req, timeout=8) as r:
                body = r.read()
            root = ET.fromstring(body)
            ns = "{http://datex2.eu/schema/2/2_0}"
            speeds, flows, punkte = [], [], []
            for sm in root.iter(ns + "siteMeasurements"):
                ref = sm.find(ns + "measurementSiteReference")
                sid = ref.get("id") if ref is not None else "?"
                lat = sm.find(".//" + ns + "latitude")
                lon = sm.find(".//" + ns + "longitude")
                spd = sm.find(".//" + ns + "speed")
                flw = sm.find(".//" + ns + "vehicleFlowRate")
                s = float(spd.text) if spd is not None and spd.text else None
                f = float(flw.text) if flw is not None and flw.text else None
                if s is not None:
                    speeds.append(s)
                if f is not None:
                    flows.append(f)
                if lat is not None and lon is not None and lat.text and lon.text:
                    try:
                        punkte.append({"id": sid, "str": name.upper(),
                                       "lat": float(lat.text), "lon": float(lon.text),
                                       "speed": s, "flow": int(f) if f is not None else None})
                    except ValueError:
                        pass
            out.append({"id": name.upper(),
                        "speed": round(sum(speeds) / len(speeds), 1) if speeds else None,
                        "flow": int(sum(flows)) if flows else None,
                        "stellen": len(speeds), "punkte": punkte})
        except Exception as ex:
            out.append({"id": name.upper(), "error": str(ex)})
    daten = {"stand": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "strassen": out,
             "punkte": [p for st in out for p in st.get("punkte", [])]}
    with _CITA_LOCK:
        _CITA_CACHE["t"] = now
        _CITA_CACHE["data"] = daten
    return daten, None


def rate_limited(ip):
    """Schlitten-Fenster pro IP. True = zu viele Requests (Bot/Scan)."""
    now = datetime.now(timezone.utc).timestamp()
    with _rl_lock:
        q = _rl_hits[ip]
        while q and now - q[0] > RL_WINDOW:
            q.popleft()
        if len(q) >= RL_MAX:
            return True
        q.append(now)
        # Speicher aufräumen: leere Warteschlangen vergessen
        if len(_rl_hits) > 10000:
            for k in [k for k, v in _rl_hits.items() if not v]:
                del _rl_hits[k]
        return False

COLS = ["ts", "aqi", "pm2_5", "pm10", "no2", "o3", "uv_index",
        "temp", "rain", "humidity", "wind"]
RC_COLS = ["ts", "dose_rate", "count_rate"]


def ensure_db():
    """Alle Tabellen anlegen, falls sie fehlen."""
    DB.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(DB)) as con, con:
        con.execute("""CREATE TABLE IF NOT EXISTS measurements (
            ts TEXT PRIMARY KEY,
            aqi REAL, pm2_5 REAL, pm10 REAL, no2 REAL, o3 REAL, uv_index REAL,
            temp REAL, rain REAL, humidity REAL, wind REAL
        )""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_ts ON measurements(ts)")
        con.execute("""CREATE TABLE IF NOT EXISTS radiacode (
            ts TEXT PRIMARY KEY,
            dose_rate REAL, count_rate REAL
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS radiacode_spectrum (
            ts TEXT PRIMARY KEY,
            spectrum TEXT
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS traffic (
            day TEXT, ip TEXT, requests INTEGER DEFAULT 0, bytes INTEGER DEFAULT 0,
            last_ts TEXT, PRIMARY KEY (day, ip)
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS verkehr_log (
            ts TEXT, strasse TEXT, speed REAL, flow INTEGER,
            PRIMARY KEY (ts, strasse)
        )""")
        # Aufbewahrung 90 Tage (Datensparsamkeit)
        cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d")
        con.execute("DELETE FROM traffic WHERE day < ?", (cutoff,))


def load_token():
    """Push-Token laden oder einmalig erzeugen (Datei bleibt danach fix)."""
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text().strip()
    tok = secrets.token_hex(16)
    TOKEN_FILE.write_text(tok + "\n")
    return tok


PUSH_TOKEN = load_token()


def rc_ts(now=None):
    """UTC-Zeitstempel auf die Minute gerundet."""
    dt = now or datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M")


# --- Flug-Proxy (adsb.lol, freier ADS-B-Feed): 60 km um Luxemburg, 12 s im Speicher cachen ---
_FLIGHTS_CACHE = {"ts": 0.0, "body": None}
_FLIGHTS_LOCK = threading.Lock()
_FLIGHTS_TTL = 12
FLIGHTS_URL = "https://api.adsb.lol/v2/lat/49.6116/lon/6.1319/dist/60"


def flights_body():
    """ADS-B-Rohdaten (JSON-Bytes) als Proxy: Browser holen ueber den eigenen
    Server, 12 s Cache (Feed updatet ~1x/s, App fragt alle 15 s). Bei Fehler:
    zuletzt bekannte Daten ausliefern (Stale-Fallback)."""
    import time
    now = time.time()
    with _FLIGHTS_LOCK:
        if _FLIGHTS_CACHE["body"] and now - _FLIGHTS_CACHE["ts"] < _FLIGHTS_TTL:
            return _FLIGHTS_CACHE["body"], None
    try:
        req = urllib.request.Request(FLIGHTS_URL, headers={"User-Agent": "hupu-flights/1.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            body = r.read()
        _FLIGHTS_CACHE["body"], _FLIGHTS_CACHE["ts"] = body, now
        return body, None
    except Exception as ex:
        if _FLIGHTS_CACHE["body"]:
            return _FLIGHTS_CACHE["body"], str(ex)
        return None, str(ex)


# --- NASA/JPL Close-Approach-Daten als Proxy (Browser duerfen JPL evtl. nicht direkt laden) ---
_NEO_CACHE = {"ts": 0.0, "body": None}
NEO_URL = "https://ssd-api.jpl.nasa.gov/cad.api?date-min=now&date-max=%2B7&dist-max=20LD&sort=dist"

def _neo_data():
    """JPL-Daten holen, 6 Stunden im Speicher cachen."""
    import time
    if _NEO_CACHE["body"] and (time.time() - _NEO_CACHE["ts"]) < 6 * 3600:
        return _NEO_CACHE["body"]
    req = urllib.request.Request(NEO_URL, headers={"User-Agent": "umwelt-api/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        body = json.loads(r.read().decode())
    _NEO_CACHE["body"], _NEO_CACHE["ts"] = body, time.time()
    return body


def _safe_days(q, maximum):
    """days-Parameter robust lesen: ungueltige Werte -> 7, immer auf maximum begrenzt."""
    try:
        d = int((q.get("days") or ["7"])[0])
    except (ValueError, TypeError):
        d = 7
    return max(1, min(d, maximum))


class Handler(BaseHTTPRequestHandler):
    def _client_ip(self):
        fwd = self.headers.get("X-Forwarded-For", "")
        if fwd:
            return fwd.split(",")[0].strip()
        return self.client_address[0] if self.client_address else "?"

    def _access_ok(self, u):
        """True, wenn Zugriff erlaubt: ohne VIEW_TOKEN offen, sonst Schluessel noetig."""
        if not VIEW_TOKEN:
            return True
        q = parse_qs(u.query)
        supplied = (self.headers.get("X-View-Token")
                    or (q.get("key") or [""])[0])
        return secrets.compare_digest(supplied, VIEW_TOKEN)

    def _track(self, path, nbytes):
        """Request zaehlen: pro Tag + IP aggregiert (Bytes ≈ Antwortgroesse)."""
        try:
            now = datetime.now(timezone.utc)
            with closing(sqlite3.connect(DB)) as con, con:
                con.execute("""INSERT INTO traffic (day, ip, requests, bytes, last_ts)
                    VALUES (?,?,1,?,?)
                    ON CONFLICT(day, ip) DO UPDATE SET
                      requests = requests + 1, bytes = bytes + excluded.bytes,
                      last_ts = excluded.last_ts""",
                    (now.strftime("%Y-%m-%d"), self._client_ip(),
                     max(int(nbytes), 0), now.strftime("%Y-%m-%dT%H:%M")))
        except Exception:
            pass

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self._track(urlparse(self.path).path, len(body))

    def do_GET(self):
        if rate_limited(self._client_ip()):
            return self._json({"error": "rate limit exceeded, bitte langsamer"}, 429)
        u = urlparse(self.path)
        if u.path in ("/history", "/radiacode", "/spectrum", "/traffic", "/neo", "/meteo") and not self._access_ok(u):
            return self._json({"error": "Schluessel noetig (VIEW_TOKEN nicht gesetzt? key-Parameter falsch)"}, 403)
        if u.path in ("/", "/index.html"):
            self.send_response(302)
            self.send_header("Location", "https://hupu.lu")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self._track("/", 0)
            return None
        if u.path == "/health":
            with closing(sqlite3.connect(DB)) as con, con:
                n = con.execute("SELECT COUNT(*) FROM measurements").fetchone()[0]
                r = con.execute("SELECT COUNT(*) FROM radiacode").fetchone()[0]
                s = con.execute("SELECT COUNT(*) FROM radiacode_spectrum").fetchone()[0]
            return self._json({"ok": True, "measurements": n,
                               "radiacode": r, "spectra": s})
        if u.path == "/history":
            q = parse_qs(u.query)
            days = _safe_days(q, 3650)
            with closing(sqlite3.connect(DB)) as con, con:
                if days <= 30:
                    rows = con.execute(
                        f"SELECT {','.join(COLS)} FROM measurements "
                        f"ORDER BY ts DESC LIMIT ?", (days * 24,)
                    ).fetchall()
                else:
                    # Lange Zeitraeume: Tagesmittelwerte, damit die Antwort klein bleibt
                    rows = con.execute(
                        "SELECT substr(ts,1,10) || 'T00:00', " +
                        ", ".join(f"AVG({c})" for c in COLS[1:]) +
                        " FROM measurements WHERE ts >= date('now', ?) "
                        "GROUP BY substr(ts,1,10) ORDER BY 1 DESC",
                        (f"-{days} days",)
                    ).fetchall()
            return self._json({"cols": COLS, "rows": rows})
        if u.path == "/radiacode":
            q = parse_qs(u.query)
            days = _safe_days(q, 3650)
            with closing(sqlite3.connect(DB)) as con, con:
                if days <= 30:
                    rows = con.execute(
                        f"SELECT {','.join(RC_COLS)} FROM radiacode "
                        f"ORDER BY ts DESC LIMIT ?", (days * 1440,)
                    ).fetchall()
                else:
                    # Lange Zeitraeume (90 Tage bis Max): stundenweise Mittelwerte,
                    # damit die Antwort klein bleibt (Minutenwerte wuerden viele MB ergeben)
                    rows = con.execute(
                        "SELECT substr(ts,1,13) || ':00:00', AVG(dose_rate), AVG(count_rate) "
                        "FROM radiacode WHERE ts >= date('now', ?) "
                        "GROUP BY substr(ts,1,13) ORDER BY 1 DESC",
                        (f"-{days} days",)
                    ).fetchall()
            return self._json({"cols": RC_COLS, "rows": rows})
        if u.path == "/traffic":
            q = parse_qs(u.query)
            days = min(int(q.get("days", ["30"])[0]), 90)
            with closing(sqlite3.connect(DB)) as con, con:
                by_ip = con.execute(
                    "SELECT ip, SUM(requests), SUM(bytes), MAX(last_ts) FROM traffic "
                    "GROUP BY ip ORDER BY SUM(bytes) DESC LIMIT 100").fetchall()
                by_day = con.execute(
                    "SELECT day, SUM(requests), SUM(bytes) FROM traffic "
                    "GROUP BY day ORDER BY day DESC LIMIT ?", (days,)).fetchall()
                month_day = datetime.now(timezone.utc).strftime("%Y-%m")
                month = con.execute(
                    "SELECT SUM(requests), SUM(bytes) FROM traffic WHERE day LIKE ?",
                    (month_day + "%",)).fetchone()
            total_month = month[1] or 0
            return self._json({
                "days": by_day,
                "by_ip": [{"ip": r[0], "requests": r[1], "bytes": r[2], "last": r[3]}
                          for r in by_ip],
                "month": {"requests": month[0] or 0, "bytes": total_month},
                "limit_bytes": TRAFFIC_LIMIT_BYTES,
                "pct": round(100.0 * total_month / TRAFFIC_LIMIT_BYTES, 2),
            })
        if u.path == "/neo":
            try:
                return self._json(_neo_data())
            except Exception as e:
                return self._json({"error": f"JPL nicht erreichbar: {e}"}, 502)
        if u.path == "/spectrum":
            with closing(sqlite3.connect(DB)) as con, con:
                row = con.execute(
                    "SELECT ts, spectrum FROM radiacode_spectrum ORDER BY ts DESC LIMIT 1"
                ).fetchone()
            if not row:
                return self._json({"ts": None, "channels": [], "counts": []})
            spec = json.loads(row[1])
            return self._json({"ts": row[0],
                               "channels": [c for c, _ in spec],
                               "counts": [n for _, n in spec]})
        if u.path == "/meteo":
            q = parse_qs(u.query)
            ziel = (q.get("url") or [""])[0]
            body, err = meteo_fetch(ziel)
            if err and body is None:
                return self._json({"error": "Meteo-Proxy: " + err}, 502)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self._track("/meteo", len(body))
            return None
        if u.path == "/verkehr-stats":
            q = parse_qs(u.query)
            tage = min(int(q.get("days", ["30"])[0]), 366)
            with closing(sqlite3.connect(DB)) as con, con:
                profil = con.execute(
                    "SELECT substr(ts, 12, 2), AVG(speed), SUM(flow) FROM verkehr_log "
                    "WHERE ts >= datetime('now', ?) GROUP BY 1 ORDER BY 1",
                    (f"-{tage} days",)).fetchall()
                tage_sql = con.execute(
                    "SELECT substr(ts, 1, 10), SUM(flow), AVG(speed) FROM verkehr_log "
                    "WHERE ts >= datetime('now', ?) GROUP BY 1 ORDER BY 1",
                    (f"-{tage} days",)).fetchall()
                erste = con.execute("SELECT MIN(ts) FROM verkehr_log").fetchone()[0]
                n_zeilen = con.execute("SELECT COUNT(*) FROM verkehr_log").fetchone()[0]
            return self._json({
                "tage": tage,
                "seit": erste,
                "zeilen": n_zeilen,
                "stundenprofil": [{"h": r[0], "speed": round(r[1], 1) if r[1] is not None else None,
                                   "flow": r[2]} for r in profil],
                "tageswerte": [{"tag": r[0], "flow": r[1],
                               "speed": round(r[2], 1) if r[2] is not None else None} for r in tage_sql],
            })
        if u.path == "/verkehr":
            daten, err = cita_data()
            if err and daten is None:
                return self._json({"error": "Verkehr: " + err}, 502)
            return self._json(daten)
        if u.path == "/flights":
            body, err = flights_body()
            if err and body is None:
                return self._json({"error": "Flights-Proxy: " + err}, 502)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self._track("/flights", len(body))
            return None
        self._json({"error": "not found",
                    "paths": ["/health", "/history?days=N", "/radiacode?days=N", "/spectrum", "/traffic?days=N", "/neo (JPL-Proxy)", "/meteo?url= (Open-Meteo-Proxy)", "/verkehr (CITA-Autobahn-Echtdaten)", "/flights (ADS-B-Proxy, 60 km um Luxemburg)"]}, 404)

    def do_POST(self):
        if rate_limited(self._client_ip()):
            return self._json({"error": "rate limit exceeded"}, 429)
        u = urlparse(self.path)
        if u.path != "/push":
            return self._json({"error": "not found"}, 404)
        if self.headers.get("X-Token") != PUSH_TOKEN:
            return self._json({"error": "unauthorized"}, 401)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(length))
            self._track("/push", length)
        except Exception:
            return self._json({"error": "bad json"}, 400)
        ts = data.get("ts") or rc_ts()
        dose = data.get("dose_rate")
        cps = data.get("count_rate")
        if dose is None or not isinstance(dose, (int, float)):
            return self._json({"error": "dose_rate missing"}, 400)
        with closing(sqlite3.connect(DB)) as con, con:
            con.execute("INSERT OR REPLACE INTO radiacode VALUES (?,?,?)",
                        (ts, dose, cps))
            spec = data.get("spectrum")
            if spec:
                hour = ts[:13] + ":00"
                con.execute("INSERT OR REPLACE INTO radiacode_spectrum VALUES (?,?)",
                            (hour, json.dumps(spec)))
        return self._json({"ok": True, "stored": ts})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    ensure_db()
    threading.Thread(target=verkehr_logger, daemon=True).start()
    print(f"API laeuft auf http://{BIND}:{PORT}")
    print("Pfade: /, /health, /history?days=N, /radiacode?days=N, /spectrum, /neo, /meteo, POST /push")
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()
