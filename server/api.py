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
# Blockliste: Diese IPs bekommen jegliche Anfrage verweigert (403).
# Pflege per Umgebungsvariable BLOCK_IPS (kommagetrennt), Standard: der Bot-Scanner.
BLOCK_IPS = {ip.strip() for ip in os.environ.get("BLOCK_IPS", "205.147.26.11").split(",") if ip.strip()}
# Auto-Ban: IPs, die an einem Kalendertag mehr als BOT_MAX_DAY Anfragen
# stellen, werden automatisch fuer 24 Stunden gesperrt (Selbstheilung gegen
# Hammer-Bots, ohne dass jemand hinsehen muss). Eigene Nutzung liegt weit
# darunter: RadiaCode-Pusher ~1.460/Tag, offene App ~2.300/Tag.
BOT_MAX_DAY = int(os.environ.get("BOT_MAX_DAY", "4000"))
_AUTOCOUNT = {}   # ip -> [tag, anzahl]
_AUTOGEBANNT = {}  # ip -> Unix-Zeit der Sperrung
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


# --- Aktive Sonnenregionen: NOAA SWPC Solar Region Summary (SRS, taeglich 00:30 UTC) ---
_SRS_URL = "https://services.swpc.noaa.gov/text/srs.txt"
_SRS_TTL = 21600  # 6 h Cache
_SRS_CACHE = {"t": 0.0, "data": None}
_SRS_LOCK = threading.Lock()


def _srs_loc(wert):
    """'N19E37' -> (Breite, Laenge) in Grad (N/E positiv, Stonyhurst auf der Scheibe)."""
    try:
        i = wert.index("E") if "E" in wert else wert.index("W")
        br = int(wert[1:i]); lo = int(wert[i + 1:])
        if wert[0] == "S": br = -br
        if wert[i] == "W": lo = -lo
        return br, lo
    except (ValueError, IndexError):
        return None, None


def srs_regionen():
    """Aktive Fleckengruppen mit heliografischer Position, Carrington-Laenge, Flaeche,
    McIntosh- und Magnetklasse; dazu H-Alpha-Plagen und rueckerwartete Regionen."""
    jetzt = datetime.now(timezone.utc).timestamp()
    with _SRS_LOCK:
        if _SRS_CACHE["data"] and jetzt - _SRS_CACHE["t"] < _SRS_TTL:
            return _SRS_CACHE["data"]
    req = urllib.request.Request(_SRS_URL, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0", "Accept": "text/plain,*/*"})   # Bot-UA wurde ab 1.1.2027 mit 403 geblockt
    with urllib.request.urlopen(req, timeout=20) as r:
        text = r.read().decode("utf-8", "replace")
    regionen, plagen, rueckkehr = [], [], []
    issued, teil = "", None
    for z in text.splitlines():
        z = z.strip()
        if not z:
            continue
        if z.startswith(":Issued:"):
            issued = z.split(":", 2)[2].strip()
            continue
        if z.startswith("IA."):
            teil = "IA"; continue
        if z.startswith("I."):
            teil = "I"; continue
        if z.startswith("II."):
            teil = "II"; continue
        if z.startswith("#") or z.startswith(":") or z.startswith("SRS Number") or z.startswith("Report"):
            continue
        f = z.split()
        if teil == "I" and len(f) >= 3 and f[0].isdigit():
            br, lo = _srs_loc(f[1])
            try:
                flaeche = int(f[3])
            except ValueError:
                flaeche = None
            regionen.append({
                "nr": f[0], "loc": f[1], "breite": br, "laenge": lo, "lo": f[2],
                "flaeche": flaeche,
                "zklasse": f[4] if len(f) > 4 else None,
                "ll": int(f[5]) if len(f) > 5 and f[5].isdigit() else None,
                "nn": int(f[6]) if len(f) > 6 and f[6].isdigit() else None,
                "mag": " ".join(f[7:]) if len(f) > 7 else None,
            })
        elif teil == "IA" and len(f) >= 3 and f[0].isdigit():
            plagen.append({"nr": f[0], "loc": f[1], "lo": f[2]})
        elif teil == "II" and len(f) >= 3 and f[0].isdigit():
            rueckkehr.append({"nr": f[0], "lat": f[1], "lo": f[2]})
    daten = {"issued": issued, "regionen": regionen, "plagen": plagen,
             "rueckkehr": rueckkehr}
    with _SRS_LOCK:
        _SRS_CACHE["t"] = jetzt
        _SRS_CACHE["data"] = daten
    return daten


# --- Sonnenflecken: SILSO-Uccle (offizielle internationale Sonnenfleckenzahl) ---
_SONNE_TTL = 43200  # 12 h Cache
_SONNE_CACHE = {"t": 0.0, "data": None}
_SONNE_LOCK = threading.Lock()


def _silso_zeilen(datei):
    req = urllib.request.Request("https://www.sidc.be/SILSO/DATA/" + datei,
                                 headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0", "Accept": "text/plain,*/*"})   # Bot-UA wurde ab 1.1.2027 mit 403 geblockt
    with urllib.request.urlopen(req, timeout=20) as r:
        text = r.read().decode("utf-8", "replace")
    aus = []
    for z in text.splitlines():
        f = z.split()
        if len(f) >= 5:
            aus.append(f)
    return aus


def sonne_daten():
    """Tages-, Monats- und Jahreswerte der Sonnenfleckenzahl (SILSO, Uccle)."""
    jetzt = datetime.now(timezone.utc).timestamp()
    with _SONNE_LOCK:
        if _SONNE_CACHE["data"] and jetzt - _SONNE_CACHE["t"] < _SONNE_TTL:
            return _SONNE_CACHE["data"]
    tage = []
    for f in _silso_zeilen("SN_d_tot_V2.0.txt"):
        try:
            sn = int(f[4])
        except ValueError:
            continue
        if sn >= 0:
            tage.append({"datum": f[0] + "-" + f[1].zfill(2) + "-" + f[2].zfill(2), "sn": sn})
    monate = []
    for f in _silso_zeilen("SN_m_tot_V2.0.txt"):
        try:
            sn = float(f[3])
        except ValueError:
            continue
        monate.append({"jahr": int(f[0]), "monat": int(f[1]), "sn": round(sn, 1)})
    jahre = {}
    for m in monate:
        jahre.setdefault(m["jahr"], []).append(m["sn"])
    jahresliste = [{"jahr": j, "sn": round(sum(w) / len(w), 1)}
                   for j, w in jahre.items() if len(w) >= 12]
    daten = {"tage": tage[-14:], "monate": monate[-36:], "jahre": jahresliste[-16:]}
    with _SONNE_LOCK:
        _SONNE_CACHE["t"] = jetzt
        _SONNE_CACHE["data"] = daten
    return daten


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
    if ip in BLOCK_IPS:
        return True
    # Auto-Ban pruefen (24 h Sperre, danach automatisch aufgehoben)
    import time as _bt
    gebannt_seit = _AUTOGEBANNT.get(ip)
    if gebannt_seit:
        if _bt.time() - gebannt_seit < 86400:
            return True
        _AUTOGEBANNT.pop(ip, None)
    heute = _bt.strftime("%Y-%m-%d")
    eintrag = _AUTOCOUNT.get(ip)
    if not eintrag or eintrag[0] != heute:
        eintrag = [heute, 0]
        _AUTOCOUNT[ip] = eintrag
    eintrag[1] += 1
    if len(_AUTOCOUNT) > 20000:
        alt = [k for k, v in _AUTOCOUNT.items() if v[0] != heute]
        for k in alt[:10000]:
            _AUTOCOUNT.pop(k, None)
    if eintrag[1] > BOT_MAX_DAY:
        _AUTOGEBANNT[ip] = _bt.time()
        return True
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
        con.execute("""CREATE TABLE IF NOT EXISTS flug_log (
            tag TEXT, kat TEXT, zeit TEXT, n INTEGER DEFAULT 0,
            PRIMARY KEY (tag, kat, zeit)
        )""")
        # Feed-Abdeckung: 1 = ADS-B-Feed in dieser Stunde frisch, 0 = ausgefallen
        con.execute("""CREATE TABLE IF NOT EXISTS feed_log (
            stunde TEXT PRIMARY KEY, ok INTEGER
        )""")
        # Einsatzflug-Logbuch: welche Militaer-/Rettungs-/Polizeifluege (Rufzeichen, Typ)
        con.execute("""CREATE TABLE IF NOT EXISTS sonder_log (
            ts TEXT, kat TEXT, call TEXT, typ TEXT, hex TEXT
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS flug_stunde (
            stunde TEXT, kat TEXT, n INTEGER,
            PRIMARY KEY (stunde, kat)
        )""")
        # Aufbewahrung 90 Tage (Datensparsamkeit)
        cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d")
        con.execute("DELETE FROM sonder_log WHERE ts < ?", (cutoff,))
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
_FLUG_BILD = {}   # hex -> (zeit, json) Foto-Cache, 24 h
_FLUG_ROUTE = {}  # callsign -> (zeit, json) Routen-Cache, 6 h
_FLIGHTS_LOCK = threading.Lock()
_FLIGHTS_TTL = 120
FLIGHTS_URL = "https://api.adsb.lol/v2/lat/49.6116/lon/6.1319/dist/60"


_ADSB_KEY = os.environ.get("ADSB_KEY", "").strip()
_FLUG_KOPF = {"User-Agent": "hupu-flights/1.0"}
if _ADSB_KEY:
    _FLUG_KOPF["x-api-key"] = _ADSB_KEY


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
        req = urllib.request.Request(FLIGHTS_URL, headers=dict(_FLUG_KOPF))
        with urllib.request.urlopen(req, timeout=8) as r:
            body = r.read()
        _FLIGHTS_CACHE["body"], _FLIGHTS_CACHE["ts"] = body, now
        return body, None
    except Exception as ex:
        if _FLIGHTS_CACHE["body"]:
            return _FLIGHTS_CACHE["body"], str(ex)
        return None, str(ex)


# --- Flug-Statistik: Fluege ueber Luxemburg zaehlen (Start/Landung Findel vs. UEberflug, Tag/Nacht) ---
# Luxemburg als Polygon genaehert (Reihenfolge egal, Ray-Casting)
LU_POLY = [(49.45, 5.78), (49.72, 5.73), (50.12, 5.90), (50.19, 6.24),
           (50.17, 6.53), (49.87, 6.43), (49.62, 6.38), (49.45, 6.10)]
FINDEL = (49.6263, 6.2114)
_FLUG_SEEN = {}   # hex -> (ts, kat, im_flughafen, sonder, rufzeichen); neu = laenger 30 min unsichtbar (Terminal-Ereignisse ausgenommen)
_FLUG_LOCK = threading.Lock()


def _punkt_in_lu(lat, lon):
    """Ray-Casting: liegt der Punkt im Luxemburg-Polygon (genaehert)?"""
    innen = False
    n = len(LU_POLY)
    j = n - 1
    for i in range(n):
        yi, xi = LU_POLY[i][0], LU_POLY[i][1]
        yj, xj = LU_POLY[j][0], LU_POLY[j][1]
        if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / (yj - yi) + xi):
            innen = not innen
        j = i
    return innen


# --- Cyber-/Infrastruktur-Meldungen (RTL-Luxembourg-RSS, gefiltert) ---
_CYBER_CACHE = {"zeit": 0.0, "daten": None}


def _cyber_parse(roh, quelle):
    """RSS-Rohtext in gefilterte Cyber-/Infrastruktur-Artikel umwandeln."""
    import re as _re
    def feld(block, tag):
        m = _re.search("<" + tag + "[^>]*>(.*?)</" + tag + ">", block, _re.S)
        if not m:
            return ""
        t = m.group(1).strip().replace("<![CDATA[", "").replace("]]>", "")
        return _re.sub(r"<[^>]+>", " ", t).strip()
    stark = ("cyber", "hack", "ransom", "phish", "malware", "ddos",
             "schadsoftware", "datenleck", "data breach", "data leak",
             "passwort", "password", "spyware", "scam", "cyberattack",
             "hackerangriff", "betrug", "fraud",
             "cyberattaque", "piratage", "rancongiciel", "ran\u00e7ongiciel",
             "hameconnage", "ham\u00e7onnage", "vol de donn\u00e9es",
             "fuite de donn\u00e9es", "arnaque")
    # Kein 'infrastructure'/'network' mehr: in Nachrichten fast immer Strassen/Bahn/Bus
    # (Kaerjeng-Bypass-Fehlalarm), nicht IT. Nur konkrete Technik-Ausfaelle:
    infra = ("ausfall", "outage", "st\u00f6rung", "stoerung", "panne", "server",
             "serveur", "stromnetz", "power grid", "internet down",
             "notfall-plan", "interruption", "coupure", "d\u00e9faillance",
             "systemausfall", "it-st\u00f6rung", "it-stoerung", "system failure")
    artikel = []
    for block in roh.split("<item")[1:]:
        titel = feld(block, "title")
        link = feld(block, "link")
        desc = feld(block, "description")
        datum = feld(block, "pubDate")
        text = (titel + " " + desc).lower()
        stufe = None
        # Wortgrenze am Anfang: 'server' soll in 'Server down' greifen,
        # aber NICHT in 'pr\u00e9server' (Weihnachtsartikel-Fehlalarm) -
        # Endungen bleiben erlaubt ('hack' -> 'Hackers', 'ransom' -> 'ransomware')
        if any(_re.search("\\b" + _re.escape(k), text) for k in stark):
            stufe = "cyber"
        elif any(_re.search("\\b" + _re.escape(k), text) for k in infra):
            stufe = "infra"
        if stufe and titel:
            artikel.append({"quelle": quelle, "stufe": stufe, "titel": titel,
                             "link": link, "datum": datum, "text": desc[:280]})
    return artikel


def _cyber_rss_items():
    """Cyber-/Infrastruktur-Meldungen aus dem RTL-Luxembourg-RSS (15 Min Cache)."""
    import time as _time
    import urllib.request as _ur
    jetzt = _time.time()
    if _CYBER_CACHE["daten"] is not None and jetzt - _CYBER_CACHE["zeit"] < 900:
        return _CYBER_CACHE["daten"]
    artikel = []
    for quelle, url in (("RTL Today", "https://today.rtl.lu/rss/luxembourg"),
                        ("L'essentiel", "https://partner-feeds.lessentiel.lu/rss/lessentiel-fr/luxembourg")):
        try:
            req = _ur.Request(url, headers={"User-Agent": "umwelt-hupu-cyber/1.0"})
            roh = _ur.urlopen(req, timeout=10).read().decode("utf-8", "replace")
            artikel += _cyber_parse(roh, quelle)
        except Exception:
            continue
    _CYBER_CACHE["zeit"] = jetzt
    _CYBER_CACHE["daten"] = artikel[:40]
    return _CYBER_CACHE["daten"]

def _tag_oder_nacht(jetzt_utc):
    """True = Tag: Nacht gilt per Uhrzeit von 23:00 bis 05:59 Ortszeit
    Luxemburg (MEZ/MESZ), unabhaengig vom Sonnenstand."""
    try:
        from zoneinfo import ZoneInfo
        stunde = jetzt_utc.astimezone(ZoneInfo("Europe/Luxembourg")).hour
    except Exception:
        stunde = (jetzt_utc.hour + 1) % 24  # Notbehelf: MEZ
    return 6 <= stunde < 23


# Militaerfluege erkennen (Typ-Codes und Rufzeichen-Praefixe, wie in der App)
_MIL_TYP = {"F16", "F15", "F18", "F35", "EUFI", "EF2000", "TOR", "TORN", "A400M", "A4M",
            "C130", "C130J", "C17", "A33M", "KC30", "KC135", "CN235", "C295", "C212", "DH8M", "PC9"}
_MIL_CALL = ("GAF", "BAF", "RFR", "RRR", "MMF", "NATO", "RCH", "USAF", "CTM", "COTAM")


_RETT_TYP = set()   # KEINE Typklassifizierung mehr: H135/H145/EC45 sind meist zivile Maschinen
                    # (Business, Privat, Ausbildung) - Rettung nur noch per Rufzeichen oder Hex
_RETT_HEX = {"4d0286", "4d028c", "4d021b", "4d028b"}   # Air-Rescue-Flotte: LXHSL, AIRESC1-3 (29.12. live beobachtet)
_RETT_CALL = ("RESCUE", "AIRESC", "SAMU", "CHRISTOPH", "HEMS", "LIFEGUARD", "DRF", "AIREVAC")
_POL_CALL = ("POLICE", "POLIZEI", "LXFAA", "LXFAB")   # LXFAA/LXFAB: Polizeihubschrauber der Police Grand-Ducale (H145M, Armee-Doppelnutzung)
_POL_HEX = {"4d03f0", "4d03f1"}   # Transponder-Adressen von LX-FAA/LX-FAB (Police Grand-Ducale, H145M)


_HELI_TYP = {"R22", "R44", "R66", "B06", "B407", "B412", "B429", "EC35", "EC45",
              "H120", "H125", "H130", "H135", "H145", "H155", "H160", "H175", "H225",
              "A109", "A139", "AW139", "AS35", "AS55", "S76", "S92"}


def _sonder_kat(a):
    """'mil'/'police'/'rescue' fuer Sonderfluege, sonst None."""
    t = a.get("t") or ""
    flight = (a.get("flight") or "").strip()
    # Polizeihubschrauber per Transponder-Code: robust gegen wechselnde Missionsrufzeichen
    if (a.get("hex") or "").lower() in _POL_HEX:
        return "police"
    if t in _MIL_TYP or any(flight.startswith(p) for p in _MIL_CALL):
        return "mil"
    if any(flight.startswith(p) for p in _POL_CALL):
        return "police"
    if t in _RETT_TYP or any(flight.startswith(p) for p in _RETT_CALL) \
            or (a.get("hex") or "").lower() in _RETT_HEX:
        return "rescue"
    # zivile Hubschrauber: ADS-B-Kategorie A7 (Rotorcraft) oder Helikopter-Typ
    if a.get("category") in ("A7", "B1") or t in _HELI_TYP:
        return "heli"
    return None


def flug_logger():
    """Daemon-Thread: alle 3 Minuten den ADS-B-Feed sampeln und neue Fluege ueber
    Luxemburg zaehlen (kategorie: start/landung/ueberflug, zeit: tag/nacht).
    Ein Flug gilt als 'neu', wenn sein Transponder-Code laenger als 30 Minuten
    nicht gesehen wurde (gleiche Maschine am selben Tag = mehrere Fluege moeglich)."""
    import time as _t
    while True:
        try:
            body, fehler = flights_body()
            # Feed-Abdeckung pro Stunde festhalten: spaeter sichtbar machen,
            # welche Stunden keine Zaehldaten hatten (statt stiller Nullen)
            try:
                stunde_key = jetzt.strftime("%Y-%m-%dT%H:00:00")
                feed_ok = 1 if (body and not fehler) else 0
                with closing(sqlite3.connect(DB)) as con, con:
                    con.execute("INSERT OR REPLACE INTO feed_log (stunde, ok) VALUES (?, ?)", (stunde_key, feed_ok))
            except Exception:
                pass
            body, fehler = flights_body()
            if body and not fehler:   # nur frische Daten zaehlen, keine Stale-Relikte doppelt
                daten = json.loads(body)
                jetzt = datetime.now(timezone.utc)
                # Kalendertag nach Ortszeit Luxemburg fuehren (MEZ/MESZ), damit
                # Fluege zwischen 00:00 und 00:59 MEZ zum richtigen Tag zaehlen
                try:
                    from zoneinfo import ZoneInfo
                    jetzt_l = jetzt.astimezone(ZoneInfo("Europe/Luxembourg"))
                except Exception:
                    jetzt_l = jetzt + timedelta(hours=1)
                tag = jetzt_l.strftime("%Y-%m-%d")
                nacht = not _tag_oder_nacht(jetzt)
                neu = defaultdict(int)
                _sonder_puffer = []   # Logbuch-Zeilen dieses Zyklus sammeln (nur hier initialisieren!)
                for a in (daten.get("ac") or []):
                    lat, lon = a.get("lat"), a.get("lon")
                    hexid = a.get("hex")
                    if lat is None or lon is None or not hexid:
                        continue
                    if not _punkt_in_lu(lat, lon):
                        continue
                    alt = a.get("alt_baro")
                    rate = a.get("baro_rate") or 0
                    try:
                        alt_f = float(alt)
                    except (TypeError, ValueError):
                        alt_f = None
                    kat = "ueberflug"
                    im_flughafen = False   # letzte Sichtung im ENGEN Flughafenbereich (~4 km, <2400 ft)
                    if alt_f is not None and alt_f < 8000:
                        # Findel-Umkreis ~18 km und unter ~2400 m im Steig-/Sinkflug erkennen
                        # (groesser gewaehlt, weil der Logger nur alle 3 Minuten sampelt)
                        dlat = abs(lat - FINDEL[0])
                        dlon = abs(lon - FINDEL[1])
                        if dlat < 0.16 and dlon < 0.25:
                            kat = "landung" if rate < -250 else ("start" if rate > 250 else "ueberflug")
                            im_flughafen = dlat < 0.035 and dlon < 0.05 and alt_f < 2400
                    sonder = _sonder_kat(a)   # frueh: Heli-Feintuning braucht die Klasse vor der Zaehlung
                    # Heli-Feintuning 1: Hubschrauber, die nach >30 min Pause NIEDRIG im engen
                    # Flughafenbereich (~4 km) auftauchen, haben soeben vom Stuetzpunkt gestartet
                    # (der 3-Min-Sampler verpasst den kurzen Steigflug oft) -> Start zaehlen.
                    with _FLUG_LOCK:
                        vorh = _FLUG_SEEN.get(hexid)
                        bekannt = bool(vorh) and (jetzt.timestamp() - vorh[0]) < 30 * 60
                        # Heli-Feintuning 1: NUR FRISCHE Sichtung (nach >30 min Pause) niedrig im
                        # Flughafenbereich = Start. Ein BEKANNTER Heli, der nur zurueckkehrt,
                        # ist im Anflug - nicht im Start (Simulation Szenario 2).
                        if sonder in ("rescue", "police", "heli") and im_flughafen \
                                and kat == "ueberflug" and rate > -100 and not bekannt:
                            kat = "start"
                        if bekannt:
                            # Heli-Feintuning 2: Terminal-Ereignisse (Start/Landung) zaehlen
                            # auch INNERHALB des 30-Min-Fensters - ein Rundflug
                            # (Start -> Einsatz -> Landung) darf alle Ereignisse liefern.
                            if kat not in ("start", "landung") or kat == vorh[1]:
                                _FLUG_SEEN[hexid] = (jetzt.timestamp(), kat, im_flughafen, sonder,
                                                     (a.get("flight") or "").strip())
                                continue  # bekannter Flug, nicht doppelt zaehlen
                        _FLUG_SEEN[hexid] = (jetzt.timestamp(), kat, im_flughafen, sonder,
                                             (a.get("flight") or "").strip())
                    if sonder:
                        # Rettungs-/Polizeihubschrauber unter 3000 ft ohne Steig-/Sinkphase:
                        # Tiefflug-Einsatz (Krankentransport, Suchflug) statt blutuem Ueberflug
                        if sonder in ("rescue", "police") and kat == "ueberflug" \
                                and alt_f is not None and alt_f < 3000:
                            kat = "tief"
                        kat = sonder + "_" + kat   # Militaer/Rettung/Polizei separat zaehlen
                    neu[(kat, "nacht" if nacht else "tag")] += 1
                    if sonder:
                        _sonder_puffer.append((jetzt.strftime("%Y-%m-%dT%H:%M"), sonder + ("_tief" if kat.endswith("_tief") else ""), (a.get("flight") or "").strip() or "?", (a.get("t") or "").strip() or "?", hexid))
                # Heli-Feintuning 3: Landung bei Verschwinden - Hubschrauber, dessen letzte
                # Sichtung im engen Flughafenbereich (~4 km) lag und der seit >12 min weg ist
                # verschwunden ist, hat am Stuetzpunkt gelandet.
                try:
                    _jetzt_ts = jetzt.timestamp()
                    with _FLUG_LOCK:
                        _weg = [(hid, v) for hid, v in _FLUG_SEEN.items()
                                if v[3] in ("rescue", "police", "heli")
                                and _jetzt_ts - v[0] > 12 * 60 and v[2]]
                        for hid, _v in _weg:
                            _FLUG_SEEN.pop(hid, None)
                    for hid, v in _weg:
                        if v[1] in ("landung", "start"):
                            continue   # Start/Landung wurde in diesem Fenster schon gezaehlt
                        neu[(v[3] + "_landung", "nacht" if nacht else "tag")] += 1
                        _sonder_puffer.append((jetzt.strftime("%Y-%m-%dT%H:%M"), v[3] + "_landung",
                                               v[4] or hid, "", hid))
                except Exception:
                    pass
                _sonder_neu = list(_sonder_puffer)
                _sonder_puffer.clear()
                if neu:
                    with closing(sqlite3.connect(DB)) as con, con:
                        for (kat, zeit), anzahl in neu.items():
                            con.execute(
                                "INSERT INTO flug_log (tag, kat, zeit, n) VALUES (?, ?, ?, ?) "
                                "ON CONFLICT(tag, kat, zeit) DO UPDATE SET n = n + excluded.n",
                                (tag, kat, zeit, anzahl))
                            con.execute(
                                "INSERT INTO flug_stunde (stunde, kat, n) VALUES (?, ?, ?) "
                                "ON CONFLICT(stunde, kat) DO UPDATE SET n = n + excluded.n",
                                (jetzt.strftime("%Y-%m-%dT%H:00:00"), kat, anzahl))
                        for zeile in _sonder_neu:
                            con.execute("INSERT INTO sonder_log (ts, kat, call, typ, hex) VALUES (?, ?, ?, ?, ?)", zeile)
        except Exception:
            pass
        # Aufrauemen: gesehene Hex-Codes aelter als 24 h entfernen (Speicher begrenzen)
        try:
            now = datetime.now(timezone.utc).timestamp()
            with _FLUG_LOCK:
                for k in [k for k, v in _FLUG_SEEN.items() if now - v[0] > 86400]:
                    _FLUG_SEEN.pop(k, None)
        except Exception:
            pass
        _t.sleep(180)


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
        # Cloudflare (falls aktiv): echte Besucher-IP steht in CF-Connecting-IP
        cf = self.headers.get("CF-Connecting-IP", "").strip()
        if cf:
            return cf
        fwd = self.headers.get("X-Forwarded-For", "")
        if fwd:
            # WICHTIG: die LETZTE Eintragung nehmen - nur sie stammt garantiert
            # vom eigenen Caddy. Die erste kann der Client gefaelscht haben,
            # um Rate-Limit und Blockliste zu umgehen.
            return fwd.split(",")[-1].strip()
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
        if u.path == "/sonneregionen":
            if not self._access_ok(u):
                return self._json({"error": "Schluessel noetig (VIEW_TOKEN nicht gesetzt? key-Parameter falsch)"}, 403)
            try:
                return self._json(srs_regionen())
            except Exception as ex:
                return self._json({"error": "SWPC nicht erreichbar: " + str(ex)}, 502)
        if u.path == "/sonder-log":
            if not self._access_ok(u):
                return self._json({"error": "Schluessel noetig"}, 403)
            try:
                from zoneinfo import ZoneInfo
                tz_s = ZoneInfo("Europe/Luxembourg")
            except Exception:
                tz_s = timezone(timedelta(hours=1))
            def _lu_ts(s):
                try:
                    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc).astimezone(tz_s).strftime("%Y-%m-%dT%H:%M")
                except Exception:
                    return s
            with closing(sqlite3.connect(DB)) as con:
                zeilen = con.execute(
                    "SELECT ts, kat, call, typ, hex FROM sonder_log ORDER BY ts DESC LIMIT 100").fetchall()
            return self._json({"fluege": [{"ts": _lu_ts(z[0]), "kat": z[1], "call": z[2], "typ": z[3], "hex": z[4]} for z in zeilen]})
            if not self._access_ok(u):
                return self._json({"error": "Schluessel noetig"}, 403)
            with closing(sqlite3.connect(DB)) as con:
                zeilen = con.execute(
                    "SELECT ts, kat, call, typ, hex FROM sonder_log ORDER BY ts DESC LIMIT 100").fetchall()
            return self._json({"fluege": [{"ts": z[0], "kat": z[1], "call": z[2], "typ": z[3], "hex": z[4]} for z in zeilen]})
        if u.path == "/cyber-news":
            return self._json({"artikel": _cyber_rss_items()})
        if u.path == "/sonne":
            if not self._access_ok(u):
                return self._json({"error": "Schluessel noetig (VIEW_TOKEN nicht gesetzt? key-Parameter falsch)"}, 403)
            try:
                return self._json(sonne_daten())
            except Exception as ex:
                return self._json({"error": "SILSO nicht erreichbar: " + str(ex)}, 502)
        if u.path == "/verkehr-stats":
            q = parse_qs(u.query)
            tage = min(int(q.get("days", ["30"])[0]), 366)
            with closing(sqlite3.connect(DB)) as con, con:
                # Stundenprofil: erst pro Tag+Stunde summieren, dann ueber die Tage mitteln -
                # sonst summiert SUM(flow) alle Archivtage auf einen Haufen (6 Mio statt ~300 Tsd)
                profil = con.execute(
                    "SELECT h, AVG(sp), AVG(t) FROM ("
                    "SELECT substr(ts, 1, 10) AS d, substr(ts, 12, 2) AS h, AVG(speed) AS sp, SUM(flow) AS t "
                    "FROM verkehr_log WHERE ts >= datetime('now', ?) GROUP BY 1, 2"
                    ") GROUP BY 1 ORDER BY 1",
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
                                   "flow": round(r[2]) if r[2] is not None else None} for r in profil],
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
        if u.path == "/flugroute":
            q = parse_qs(u.query)
            call = (q.get("call") or [""])[0].strip().upper()
            if not call or not all(c.isalnum() for c in call):
                return self._json({"error": "call noetig"}, 400)
            import time as _t
            eintrag = _FLUG_ROUTE.get(call)
            if eintrag and _t.time() - eintrag[0] < 21600:
                return self._json(eintrag[1])
            body = {}
            try:
                # adsb.lol /routeset liefert von aussen leider nur leere Antworten;
                # adsbdb.com ist die freie Callsign-Routendatenbank (v0-Interface)
                req = urllib.request.Request(
                    "https://api.adsbdb.com/v0/callsign/" + call,
                    headers={"User-Agent": "hupu-flug/1.0"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    roh = json.loads(r.read().decode("utf-8", "replace"))
                fr = ((roh or {}).get("response") or {}).get("flightroute") or {}
                for seite in ("origin", "destination"):
                    o = fr.get(seite)
                    if o:
                        body[seite] = {"name": o.get("name") or o.get("municipality"),
                                       "iata": o.get("iata_code"), "icao": o.get("icao_code"),
                                       "city": o.get("municipality")}
                if (fr.get("airline") or {}).get("name"):
                    body["airline"] = fr["airline"]["name"]
            except Exception as ex:
                return self._json({"error": str(ex)})
            _FLUG_ROUTE[call] = (_t.time(), body)
            if len(_FLUG_ROUTE) > 2000:
                aeltestes = min(_FLUG_ROUTE, key=lambda k: _FLUG_ROUTE[k][0])
                _FLUG_ROUTE.pop(aeltestes, None)
            return self._json(body)
        if u.path == "/flugbild":
            q = parse_qs(u.query)
            hexid = (q.get("hex") or [""])[0].strip().lower()
            if not hexid or not all(c in "0123456789abcdef" for c in hexid):
                return self._json({"error": "hex noetig"}, 400)
            import time as _t
            eintrag = _FLUG_BILD.get(hexid)
            if eintrag and _t.time() - eintrag[0] < 86400:
                return self._json(eintrag[1])
            try:
                req = urllib.request.Request(
                    "https://api.planespotters.net/pub/photos/hex/" + hexid,
                    headers={"User-Agent": "hupu-flug/1.0"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    body = json.loads(r.read().decode("utf-8", "replace"))
            except Exception as ex:
                return self._json({"photos": [], "error": str(ex)})
            _FLUG_BILD[hexid] = (_t.time(), body)
            if len(_FLUG_BILD) > 500:
                aeltestes = min(_FLUG_BILD, key=lambda k: _FLUG_BILD[k][0])
                _FLUG_BILD.pop(aeltestes, None)
            return self._json(body)
        if u.path == "/flug-stats":
            q = parse_qs(u.query)
            tage = min(int(q.get("days", ["30"])[0]), 730)
            with closing(sqlite3.connect(DB)) as con, con:
                erste = con.execute("SELECT MIN(tag) FROM flug_log").fetchone()[0]
                zeilen = con.execute(
                    "SELECT tag, kat, zeit, n FROM flug_log WHERE tag >= date('now', ?) ORDER BY tag",
                    (f"-{tage} days",)).fetchall()
                # Stunden/Zeiten liegen als UTC vor - fuer die Anzeige in
                # Ortszeit Luxemburg (MEZ/MESZ) umrechnen, Stunde fuer Stunde.
                profil_roh = con.execute(
                    "SELECT stunde, kat, SUM(n) FROM flug_stunde GROUP BY 1, 2").fetchall()
                abd_roh = con.execute("SELECT stunde, ok FROM feed_log").fetchall()
                heutestunden_roh = con.execute(
                    "SELECT stunde, kat, n FROM flug_stunde "
                    "WHERE stunde >= strftime('%Y-%m-%dT00:00:00', 'now') ORDER BY 1").fetchall()
            try:
                from zoneinfo import ZoneInfo
                tz_lu = ZoneInfo("Europe/Luxembourg")
            except Exception:
                tz_lu = timezone(timedelta(hours=1))
            def _lu_stunde(s):
                try:
                    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc).astimezone(tz_lu)
                except Exception:
                    return None
            profil_agg = {}
            for stunde, kat, n in profil_roh:
                lz = _lu_stunde(stunde)
                if lz is None:
                    continue
                schl = "%02d" % lz.hour
                profil_agg[(schl, kat)] = profil_agg.get((schl, kat), 0) + n
            profil_sql = sorted(profil_agg.items())
            abd_map = {}
            for stunde, okn in abd_roh:
                lz = _lu_stunde(stunde)
                if lz is None:
                    continue
                d = lz.strftime("%Y-%m-%d")
                e = abd_map.setdefault(d, [0, 0])
                e[0] += okn
                e[1] += 1
            abdeckung = sorted(abd_map.items())
            heutestunden = []
            for stunde, kat, n in heutestunden_roh:
                lz = _lu_stunde(stunde)
                if lz is None:
                    continue
                heutestunden.append(("%02d" % lz.hour, kat, n))
            tage_map, monat_map = {}, {}
            for tag, kat, zeit, n in zeilen:
                t = tage_map.setdefault(tag, {"start": 0, "landung": 0, "ueberflug": 0,
                                               "nacht_start": 0, "nacht_landung": 0, "nacht_ueberflug": 0})
                t[kat] = t.get(kat, 0) + n
                if zeit == "nacht":
                    t["nacht_" + kat] = t.get("nacht_" + kat, 0) + n
                m = monat_map.setdefault(tag[:7], {"start": 0, "landung": 0, "ueberflug": 0})
                m[kat] = m.get(kat, 0) + n
            return self._json({
                "tage": tage,
                "seit": erste,
                "tageswerte": [{"tag": k, **v} for k, v in sorted(tage_map.items())],
                "monatswerte": [{"monat": k, **v} for k, v in sorted(monat_map.items())],
                "stundenprofil": [{"h": k[0], "kat": k[1], "n": v} for k, v in profil_sql],
                "abdeckung": [{"tag": a[0], "stunden_ok": a[1][0], "stunden_gesamt": a[1][1]} for a in abdeckung],
                "heutestunden": [{"h": r[0], "kat": r[1], "n": r[2]} for r in heutestunden],
            })
        self._json({"error": "not found",
                    "paths": ["/health", "/history?days=N", "/radiacode?days=N", "/spectrum", "/traffic?days=N", "/neo (JPL-Proxy)", "/meteo?url= (Open-Meteo-Proxy)", "/verkehr (CITA-Autobahn-Echtdaten)", "/flights (ADS-B-Proxy, 60 km um Luxemburg)", "/flug-stats?days=N (eigenes Flug-Archiv)", "/cyber-news (Cyber-/Infrastruktur-News)"]}, 404)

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
    threading.Thread(target=flug_logger, daemon=True).start()
    print(f"API laeuft auf http://{BIND}:{PORT}")
    print("Pfade: /, /health, /history?days=N, /radiacode?days=N, /spectrum, /neo, /meteo, POST /push")
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()
