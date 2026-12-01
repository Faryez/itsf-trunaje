#!/usr/bin/env python3
"""Sber dat pro web "Turnaje stolniho fotbalu - mapa a vzdalenosti".

Zdroje turnaju:  ITSF (tablesoccer.org + app.tablesoccer.org), World Foosball Tour, P4P (players4players.de)
Dalsi data:      loga stolu (ITSF Partners / radky seznamu), zebricek hracu ITSF pro zvolenou zemi

Vystupy (adresar data/):
    tournaments.json   {updated, logos, meta, tournaments[]}
    players.json       {updated, country, season, default, categories{kategorie: [[svet, jmeno, body, turnaje, id], ...]}}
    geocache.json      cache Nominatimu (aby se kazda adresa geokodovala jen jednou)
    logos/             stazena loga stolu

Pouziti:  python scripts/scrape.py [--only itsf,wft,p4p,logos,players] [--country CZ] [--dry-run]
Zeme zebricku jde nastavit i promennou prostredi RANK_COUNTRY (vychozi CZ).

Zasady:
  * Selhani jednoho zdroje nikdy nesmaze jeho stara data - preberou se a v meta se oznaci jako neaktualni.
  * Vsechny soubory se zapisuji atomicky (temp soubor + prejmenovani), takze se nikdy neulozi napul zapsany JSON.
  * Proces skonci chybou (exit 1) jen kdyz nefunguje zadny zdroj turnaju.
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import math
import os
import pathlib
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request

import pycountry
from bs4 import BeautifulSoup
from pypdf import PdfReader
from playwright.sync_api import sync_playwright

# --------------------------------------------------------------------------------------
# Konfigurace
# --------------------------------------------------------------------------------------
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
NOMINATIM_UA = "itsf-turnaje-mapa/3.0 (GitHub Actions)"

ITSF_URL = "https://tablesoccer.org/tournaments/"
CORAL = "https://app.tablesoccer.org"
WFT_URL = "https://worldfoosballtour.com/pages/wft-tournament-schedule"
P4P_URL = "https://www.players4players.de/en/tournaments"
PARTNERS_URL = "https://tablesoccer.org/partners/"
RANK_URL = "https://tablesoccer.org/rankings/"

DATA = pathlib.Path("data")
OUT = DATA / "tournaments.json"
PLAYERS_OUT = DATA / "players.json"
CACHE = DATA / "geocache.json"
LOGO_DIR = DATA / "logos"

S_ITSF, S_WFT, S_P4P = "ITSF", "World Foosball Tour", "P4P"
SOURCE_ORDER = (S_ITSF, S_WFT, S_P4P)  # poradi = priorita pri konfliktu

BRANDS = ["rosengart", "leonhart", "garlando", "tornado", "ullrich", "bonzini", "roberto"]
RANK_DEFAULT_CATEGORY = "Open Doubles"
# kategorie zebricku, ktere se stahuji (poradi = poradi na webu); dalsi pridej sem
RANK_CATEGORIES = ("Open Doubles", "Open Singles", "Women Doubles", "Women Singles")
KEEP_PAST_DAYS = 7  # skoncene turnaje starsi nez tento pocet dni se z dat odstrani

MON3 = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"]
MON_RE = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"


# --------------------------------------------------------------------------------------
# Pomocne funkce
# --------------------------------------------------------------------------------------
def today() -> dt.date:
    return dt.date.today()


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def log(*a) -> None:
    print(*a, flush=True)


def warn(msg: str) -> None:
    """Varovani viditelne v GitHub Actions (zluta anotace u behu)."""
    print(f"::warning::{msg}", flush=True)


def http_get(url: str, *, headers: dict | None = None, timeout: int = 40, retries: int = 3) -> bytes:
    """GET s opakovanim a exponencialnim cekanim (docasne vypadky siti nejsou duvod ke ztrate dat)."""
    last: Exception | None = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers or {"User-Agent": BROWSER_UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001 - chceme zachytit vse sitove
            last = e
            if i < retries - 1:
                time.sleep(2 ** i)
    raise RuntimeError(f"GET {url} selhal: {last}")


def write_json_atomic(path: pathlib.Path, obj, **kw) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, **kw), encoding="utf-8")
    tmp.replace(path)


def read_json(path: pathlib.Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def norm_table(t: str) -> str:
    """'Tornado T-3000' -> 'Tornado' (zobrazuje se jen zkraceny nazev)."""
    t = (t or "").strip()
    return "Tornado" if re.match(r"tornado\b", t, re.I) else t


def country_name(cc: str) -> str:
    try:
        return pycountry.countries.get(alpha_3=cc).name
    except Exception:  # noqa: BLE001
        return cc


def ascii_lower(txt: str) -> str:
    return unicodedata.normalize("NFKD", txt).encode("ascii", "ignore").decode().lower()


def slug(k: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", k.lower()).strip("-")


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """a, b = (lat, lon)"""
    r = math.pi / 180
    dl, dn = (b[1] - a[1]) * r, (b[0] - a[0]) * r
    x = math.sin(dn / 2) ** 2 + math.cos(a[0] * r) * math.cos(b[0] * r) * math.sin(dl / 2) ** 2
    return 12742 * math.asin(math.sqrt(x))


# --------------------------------------------------------------------------------------
# Geokodovani (Nominatim, max. 1 dotaz za 1,1 s, trvala cache)
# --------------------------------------------------------------------------------------
STREET_RE = re.compile(r"[^\W\d_]{2,}\.?\s+\d+[a-zA-Z]?(?:[-/]\d+)?$")


def street_like(part: str) -> bool:
    """'Lilienthalgasse 6' -> True (ulice s cislem); '91555 Feuchtwangen' -> False"""
    return bool(STREET_RE.search(part.strip()))


class Geocoder:
    MIN_GAP = 1.1

    def __init__(self, path: pathlib.Path):
        self.path = path
        self.cache: dict = read_json(path, {})
        self._last = 0.0

    def _get(self, url: str):
        wait = self.MIN_GAP - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()
        return json.loads(http_get(url, headers={"User-Agent": NOMINATIM_UA}, timeout=30, retries=2))

    def search(self, q: str) -> dict | None:
        if q in self.cache:
            return self.cache[q]
        url = "https://nominatim.openstreetmap.org/search?format=json&limit=1&q=" + urllib.parse.quote(q)
        try:
            j = self._get(url)
        except Exception as e:  # noqa: BLE001
            log("geocode selhal:", q, "-", e)
            return None  # sitova chyba se necachuje
        self.cache[q] = {"lat": float(j[0]["lat"]), "lon": float(j[0]["lon"])} if j else None
        return self.cache[q]

    def loose(self, addr: str) -> dict | None:
        """Postupne zkracuje adresu zleva ('Stage 3, Ulice 5, Mesto' -> 'Ulice 5, Mesto' -> 'Mesto')."""
        parts = [p.strip() for p in addr.split(",") if p.strip()]
        for k in range(len(parts)):
            g = self.search(", ".join(parts[k:]))
            if g:
                # vynechani uvodniho nazvu mista polohu nezprecizni, pokud zbyva ulice s cislem
                return {**g, "approx": k > 0 and not street_like(parts[k])}
        return None

    @staticmethod
    def pick_city(address: dict) -> str:
        for k in ("city", "town", "village", "municipality", "city_district", "county"):
            if address.get(k):
                return address[k]
        return ""

    def reverse_city(self, lat: float, lon: float) -> str:
        key = f"rev:{lat:.2f},{lon:.2f}"
        if key in self.cache:
            return self.cache[key] or ""
        try:
            j = self._get(f"https://nominatim.openstreetmap.org/reverse?format=jsonv2&zoom=10&lat={lat}&lon={lon}")
            city = self.pick_city(j.get("address", {}))
        except Exception as e:  # noqa: BLE001
            log("reverse geocode selhal:", lat, lon, "-", e)
            return ""
        self.cache[key] = city
        return city

    def save(self) -> None:
        write_json_atomic(self.path, self.cache)


# --------------------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------------------
def to_range(s: str) -> tuple[dt.date, dt.date] | None:
    """'23 - 25 Oct', '15 - 18 Oct 2026', '29 Jul - 1 Aug 2027', '5 Dec' -> (zacatek, konec).
    Bez roku se doplni nejblizsi budouci vyskyt (konec starsi nez 14 dni = dalsi rok)."""
    try:
        t = today()
        ym = re.search(r"\b(20\d\d)\b", s)
        m = re.search(r"(?<!\d)(\d{1,2})\s*" + MON_RE + r"?[a-z]*\s*[-–]\s*(\d{1,2})\s*" + MON_RE, s, re.I)
        if m:
            d1, d2 = int(m.group(1)), int(m.group(3))
            m2 = MON3.index(m.group(4).capitalize())
            m1 = MON3.index(m.group(2).capitalize()) if m.group(2) else m2
        else:
            m = re.search(r"(?<!\d)(\d{1,2})\s*" + MON_RE, s, re.I)
            if not m:
                return None
            d1 = d2 = int(m.group(1))
            m1 = m2 = MON3.index(m.group(2).capitalize())
        y = int(ym.group(1)) if ym else t.year
        a = dt.date(y, m1 + 1, d1)
        b = dt.date(y + (1 if m2 < m1 else 0), m2 + 1, d2)
        if not ym and b < t - dt.timedelta(days=14):
            a, b = a.replace(year=a.year + 1), b.replace(year=b.year + 1)
        return a, b
    except Exception:  # noqa: BLE001 - nevalidni datum (napr. 30 Feb)
        return None


def add_year(date: str, year: str | int) -> str:
    """'8 - 10 Jan' + 2027 -> '8 - 10 Jan 2027'. Rozsah pres prelom roku necha bez roku."""
    if not date or re.search(r"\b20\d\d\b", date):
        return date
    ms = [MON3.index(m.capitalize()[:3]) for m in re.findall(MON_RE, date, re.I)]
    if len(ms) >= 2 and ms[1] < ms[0]:
        return date
    return f"{date} {year}"


# --------------------------------------------------------------------------------------
# Presna poloha ze stranky turnaje (ITSF / Coral)
# --------------------------------------------------------------------------------------
def find_coords(obj, out: list) -> None:
    """Projde JSON a vybere dvojice lat/lng (klice lat|latitude a lng|lon|long|longitude)."""
    if isinstance(obj, dict):
        low = {str(k).lower(): v for k, v in obj.items()}
        la = next((low[k] for k in ("lat", "latitude") if isinstance(low.get(k), (int, float))), None)
        lo = next((low[k] for k in ("lng", "lon", "long", "longitude") if isinstance(low.get(k), (int, float))), None)
        if la is not None and lo is not None and -90 <= la <= 90 and -180 <= lo <= 180 and (la or lo):
            out.append((float(la), float(lo)))
        for v in obj.values():
            find_coords(v, out)
    elif isinstance(obj, list):
        for v in obj:
            find_coords(v, out)


def coords_from_hrefs(hrefs: list[str], out: list) -> None:
    for h in hrefs:
        if not re.search(r"maps|geo:|mapbox|openstreetmap", h, re.I):
            continue
        for m in re.finditer(r"(-?\d{1,2}\.\d{3,})[,%2C ]+(-?\d{1,3}\.\d{3,})", h):
            la, lo = float(m.group(1)), float(m.group(2))
            if -90 <= la <= 90 and -180 <= lo <= 180:
                out.append((la, lo))


def best_pair(pairs: list, ref: dict) -> dict | None:
    """Dvojice souradnic nejblize orientacni poloze (mesto); musi byt do 60 km, jinak None."""
    best = None
    for la, lo in pairs:
        d = haversine_km((la, lo), (ref["lat"], ref["lon"]))
        if d < 60 and (best is None or d < best[0]):
            best = (d, la, lo)
    return {"lat": best[1], "lon": best[2], "approx": False} if best else None


# --------------------------------------------------------------------------------------
# Zdroj: ITSF
# --------------------------------------------------------------------------------------
LIST_JS = r"""() => {
 const txt=a=>a.textContent.trim().toUpperCase();
 const regs=[...document.querySelectorAll('a')].filter(a=>txt(a)==='REGISTER');
 const rowOf=a=>{let e=a;while(e.parentElement&&[...e.parentElement.querySelectorAll('a')].filter(x=>txt(x)==='REGISTER').length<2)e=e.parentElement;return e;};
 const dateRe=/^\d{1,2}(\s*-\s*\d{1,2})?\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*(\s|$)/i;
 return regs.map(a=>{
  const L=rowOf(a).innerText.split('\n').map(x=>x.trim()).filter(Boolean).filter(x=>!/^(REGISTER|INFO|NEW)$/i.test(x));
  const imgs=[...rowOf(a).querySelectorAll('img')].map(i=>i.currentSrc||i.src).filter(Boolean);
  return {logo:imgs.length?imgs[imgs.length-1]:'',name:L[0],cc:L.find(x=>/^[A-Z]{3}$/.test(x))||L.slice(1).find(x=>!dateRe.test(x)&&!/^itsf/i.test(x))||'',date:L.find(x=>dateRe.test(x))||'',url:a.href};
 });
}"""
ADDR_JS = """() => {
 const L=document.body.innerText.split(/[\\n\\t]+/).map(x=>x.trim()).filter(Boolean);
 const i=L.lastIndexOf('Address');
 const c=L.indexOf('Category');
 const j=L.indexOf('Table',c>=0?c:0);
 let table=j>=0&&L[j+1]?L[j+1]:'';
 if(['Start','End','Timezone','Contact','Address','Status','Info Package'].includes(table))table='';
 const KEYS=['Name','Organizer','Status','Table','Info Package','Start','End','Timezone','Contact','Address'];
 let category='';
 if(c>=0){for(let k=c+1;k<L.length&&!KEYS.includes(L[k]);k++){const m=L[k].match(/^(.*?)\\s*\\(ITSF\\)\\s*$/i);if(m){category=m[1].trim();break;}}}
 return {addr:i>=0&&L[i+1]?L[i+1]:'',table,category};
}"""

ROW_LOGOS: dict[str, str] = {}


def pick_row_logos(obs: dict[str, list[str]]) -> dict[str, str]:
    """obs: nazev stolu -> adresy obrazku z radku seznamu. Prijme jen jednoznacne dvojice
    (stul ma vzdy stejny obrazek a ten se nepouziva u jineho stolu) - tim se vyradi vlajky."""
    out = {}
    for name, srcs in obs.items():
        u = set(srcs)
        if not name or len(u) != 1:
            continue
        src = next(iter(u))
        if any(src in set(o) for n2, o in obs.items() if n2 != name):
            continue
        out[name.lower()] = src
    return out


def collect_itsf_rows(page) -> list[dict]:
    """Seznam ITSF ma vyber roku (vychozi = aktualni rok). Projde aktualni i budouci roky."""
    this_year = today().year
    opts = page.evaluate("() => [...document.querySelectorAll('#year option')].map(o => ({v: o.value, t: o.textContent.trim()}))")
    years = [o for o in opts if o["t"].isdigit() and int(o["t"]) >= this_year] or [{"v": None, "t": str(this_year)}]
    rows, seen = [], set()
    for o in sorted(years, key=lambda o: int(o["t"])):
        if o["v"] is not None:
            try:
                page.select_option("#year", value=o["v"])
                page.wait_for_function("t => document.body.innerText.includes('World Tour ' + t)", arg=o["t"], timeout=15000)
                page.wait_for_timeout(1500)
            except Exception as e:  # noqa: BLE001
                warn(f"ITSF: rok {o['t']} se nepodarilo nacist: {e}")
                continue
        got = page.evaluate(LIST_JS)
        log(f"ITSF rok {o['t']}: {len(got)} turnaju")
        for r in got:
            if r["url"] in seen:
                continue
            seen.add(r["url"])
            r["date"] = add_year(r["date"], o["t"])
            rows.append(r)
    return rows


def scrape_itsf(ctx) -> list[dict]:
    page = ctx.new_page()
    page.goto(ITSF_URL, wait_until="networkidle")
    try:
        page.wait_for_function(
            "[...document.querySelectorAll('a')].some(a=>a.textContent.trim().toUpperCase()==='REGISTER')", timeout=30000)
    except Exception:  # noqa: BLE001
        log("TITLE:", page.title())
        log(page.inner_text("body")[:1500])
        raise RuntimeError("ITSF: seznam turnaju nenalezen")
    rows = collect_itsf_rows(page)
    items: list[dict] = []
    obs: dict[str, list[str]] = {}
    pairs: list = []

    def on_resp(resp):
        try:
            if "json" in (resp.headers.get("content-type") or ""):
                find_coords(resp.json(), pairs)
        except Exception:  # noqa: BLE001
            pass

    page.on("response", on_resp)
    for r in rows:
        m = re.search(r"/p/([A-Za-z0-9]+)", r["url"] or "")
        addr = table = category = ""
        pairs.clear()
        hrefs: list[str] = []
        if m:
            try:
                page.goto(f"{CORAL}/p/{m.group(1)}/t", wait_until="domcontentloaded")
                page.wait_for_function("document.body.innerText.includes('Address')", timeout=15000)
                res = page.evaluate(ADDR_JS)
                addr, table = res["addr"], (res["table"] or "").strip()
                category = (res.get("category") or "").strip()
                page.wait_for_timeout(800)
                hrefs = page.evaluate("() => [...document.querySelectorAll('a')].map(a => a.href)")
            except Exception as e:  # noqa: BLE001
                log("ITSF bez adresy:", r["name"], "-", e)
        c = country_name(r["cc"])
        exact = bool(addr)
        if not addr:
            addr = c
        elif c and c.lower() not in addr.lower():
            addr += ", " + c
        if table and r.get("logo"):
            obs.setdefault(table, []).append(r["logo"])
        found = list(pairs)
        coords_from_hrefs(hrefs, found)
        items.append({"name": r["name"], "addr": addr, "exact": exact, "date": r["date"],
                      "url": f"{CORAL}/p/{m.group(1)}" if m else "", "table": table, "source": S_ITSF,
                      "category": category, "pairs": found})
    page.close()
    ROW_LOGOS.clear()
    ROW_LOGOS.update(pick_row_logos(obs))
    log(f"ITSF: {len(items)} turnaju, loga z radku: {sorted(ROW_LOGOS)}")
    if not items:
        raise RuntimeError("ITSF: zadne turnaje")
    return items


# --------------------------------------------------------------------------------------
# Zdroj: World Foosball Tour
# --------------------------------------------------------------------------------------
_MN = "January|February|March|April|May|June|July|August|September|October|November|December"
WFT_DATE = re.compile(
    rf"^({_MN})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:\s*[-–]\s*(?:({_MN})\s+)?(\d{{1,2}})(?:st|nd|rd|th)?)?,?\s*(\d{{4}})$", re.I)
WFT_NOISE = re.compile(r"^(STATE SERIES|WFT MAJOR|MAJOR|-|TBA|[$€]?[\d,.]+ ?[€$]?|Flyer .*)$", re.I)


def parse_wft_lines(lines: list[str]) -> list[dict]:
    lines = [l.strip() for l in lines if l.strip()]
    out, seen = [], set()
    for i, line in enumerate(lines):
        m = WFT_DATE.match(line)
        if not m or i + 1 >= len(lines):
            continue
        city = lines[i + 1]
        if re.search(r"tba|flyer", city, re.I):
            continue
        name = ""
        for j in range(i - 1, max(i - 5, -1), -1):
            if not WFT_NOISE.match(lines[j]) and not WFT_DATE.match(lines[j]):
                name = lines[j]
                break
        if not name:
            continue
        mon1 = MON3[MONTHS.index(m.group(1).lower())]
        d1, d2, y = m.group(2), m.group(4), m.group(5)
        if m.group(3) and m.group(3).lower() != m.group(1).lower():
            date = f"{d1} {mon1} - {d2} {MON3[MONTHS.index(m.group(3).lower())]} {y}"
        elif d2:
            date = f"{d1} - {d2} {mon1} {y}"
        else:
            date = f"{d1} {mon1} {y}"
        if re.search(r",\s*[A-Z]{2}$", city):
            city += ", USA"
        key = (name.lower(), date)
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": name, "addr": city, "exact": False, "date": date, "table": "Tornado", "source": S_WFT})
    return out


def wft_address(html: str) -> str:
    m = re.search(r"google\.com/maps/search/\?api=1(?:&amp;|&)query=([^\"'&<>\s]+)", html)
    if m:
        return urllib.parse.unquote_plus(m.group(1)).strip()
    m = re.search(r"Official Event Location\s*</[^>]+>\s*<h\d[^>]*>\s*([^<]+?)\s*</h\d>", html, re.S)
    if m:
        return re.sub(r"\s*[·|]\s*", ", ", m.group(1)).strip()
    return ""


def scrape_wft(ctx) -> list[dict]:
    page = ctx.new_page()
    page.goto(WFT_URL, wait_until="domcontentloaded")
    page.wait_for_timeout(3000)
    lines = page.inner_text("body").split("\n")
    links = page.evaluate("() => [...document.querySelectorAll('a')].filter(a=>a.href.includes('/pages/')).map(a=>({t:a.innerText,h:a.href.split('?')[0]}))")
    page.close()
    items = parse_wft_lines(lines)
    for it in items:
        it["url"] = next((l["h"] for l in links if it["name"].lower() in l["t"].lower()), WFT_URL)
        if it["url"] == WFT_URL:
            continue
        try:
            addr = wft_address(http_get(it["url"]).decode("utf-8", "ignore"))
        except Exception as e:  # noqa: BLE001
            log("WFT stranka turnaje nejde nacist:", it["name"], "-", e)
            addr = ""
        if addr:
            it["addr"], it["exact"] = addr, True
    log(f"WFT: {len(items)} turnaju, s adresou ze stranky: {sum(1 for i in items if i['exact'])}")
    if not items:
        raise RuntimeError("WFT: zadne turnaje")
    return items


# --------------------------------------------------------------------------------------
# Zdroj: P4P
# --------------------------------------------------------------------------------------
ADDR_RE = re.compile(
    r"(?m)^\s*([A-ZÄÖÜ][\w.\-äöüßÄÖÜ]*(?: [\w.\-äöüßÄÖÜ]+){0,3} \d{1,4}[a-z]?),\s*(\d{4,5})\s+"
    r"([A-ZÄÖÜ][\w.\-/äöüßÄÖÜ]*(?: [A-ZÄÖÜ][\w.\-/äöüßÄÖÜ]*)?)")


def address_from_text(text: str) -> str:
    m = ADDR_RE.search(text[:4000])
    return f"{m.group(1).strip()}, {m.group(2)} {m.group(3).strip()}" if m else ""


def pdf_address(url: str) -> str:
    try:
        reader = PdfReader(io.BytesIO(http_get(url)))
        text = "\n".join((reader.pages[i].extract_text() or "") for i in range(min(2, len(reader.pages))))
    except Exception as e:  # noqa: BLE001
        log("P4P PDF chyba:", url, "-", e)
        return ""
    return address_from_text(text)


def p4p_date(txt: str, year: str) -> str:
    m = re.search(r"(\d{1,2})\.(\d{1,2})\.\s*-\s*(\d{1,2})\.(\d{1,2})\.", txt)
    if m:
        d1, m1, d2, m2 = (int(x) for x in m.groups())
        if m1 == m2:
            return f"{d1} - {d2} {MON3[m1 - 1]} {year}"
        return f"{d1} {MON3[m1 - 1]} - {d2} {MON3[m2 - 1]} {year}"
    m = re.search(r"(\d{1,2})\.(\d{1,2})\.", txt)
    if m:
        return f"{int(m.group(1))} {MON3[int(m.group(2)) - 1]} {year}"
    return ""


def parse_p4p(html: str | bytes) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for h2 in soup.find_all("h2"):
        ym = re.search(r"(20\d\d)", h2.get_text())
        table = h2.find_next("table") if ym else None
        if not table:
            continue
        for tr in table.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) < 4:
                continue
            date = p4p_date(tds[0].get_text(" ", strip=True), ym.group(1))
            name = tds[2].get_text(" ", strip=True)
            loc = tds[3].get_text(" ", strip=True)
            if not date or not name or not loc or re.search(r"nicht|leider|steht", loc, re.I):
                continue
            pdf = ""
            if len(tds) > 4:
                for a in tds[4].find_all("a"):
                    if "ausschreibung" in a.get_text().lower() and a.get("href"):
                        pdf = urllib.parse.urljoin(P4P_URL, a["href"])
            out.append({"name": name, "loc": loc.replace(" - ", ", "), "date": date, "pdf": pdf})
    return out


def scrape_p4p() -> list[dict]:
    rows = parse_p4p(http_get(P4P_URL))
    items = []
    for r in rows:
        rng = to_range(r["date"])
        if rng and rng[1] < today():
            continue
        addr = pdf_address(r["pdf"]) if r["pdf"].lower().endswith(".pdf") else ""
        items.append({"name": r["name"], "addr": addr or r["loc"], "exact": bool(addr), "date": r["date"],
                      "url": P4P_URL, "table": "", "source": S_P4P})
    log(f"P4P: {len(items)} turnaju, s adresou z PDF: {sum(1 for i in items if i['exact'])}")
    if not items:
        raise RuntimeError("P4P: zadne turnaje")
    return items


# --------------------------------------------------------------------------------------
# Slucovani duplicit (priorita ITSF > WFT > P4P)
# --------------------------------------------------------------------------------------
def name_tokens(name: str) -> set[str]:
    toks = re.findall(r"[a-z0-9]+", ascii_lower(name))
    return {t for t in toks if t != "itsf" and not re.search(r"\d", t)}


def same_name(a: str, b: str) -> bool:
    ta, tb = name_tokens(a), name_tokens(b)
    inter = ta & tb
    return len(inter) >= 2 and len(inter) / min(len(ta), len(tb)) >= 0.8


def same_city(a: str, b: str) -> bool:
    """Kratsi adresa bez carky (jen mesto) se vyskytuje v delsi adrese druheho zaznamu."""
    a, b = ascii_lower(a), ascii_lower(b)
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return "," not in short and 2 < len(short) < 40 and short in long_


def merge(records: list[dict]) -> list[dict]:
    """Stejny turnaj = podobny nazev a zacatek v rozmezi 3 dnu, nebo stejny zacatek a stejne misto
    (do 40 km / stejne mesto). Vitezny je zaznam z nejvyssi priority (vstup musi byt serazen podle
    priority zdroju), ostatni zdroje se jen pripisou do 'sources'."""
    merged: list[dict] = []
    ranges: list = []
    for t in records:
        rng = to_range(t["date"])
        dup = None
        if rng:
            for m, mr in zip(merged, ranges):
                if not mr:
                    continue
                days = abs((mr[0] - rng[0]).days)
                near = (m.get("lat") is not None and t.get("lat") is not None
                        and haversine_km((m["lat"], m["lon"]), (t["lat"], t["lon"])) < 40)
                if (days <= 3 and same_name(m["name"], t["name"])) or (days == 0 and (near or same_city(m["addr"], t["addr"]))):
                    dup = m
                    break
        if dup:
            for src in t["sources"]:
                if src not in dup["sources"]:
                    dup["sources"].append(src)
        else:
            merged.append(t)
            ranges.append(rng)
    return merged


# --------------------------------------------------------------------------------------
# Loga stolu
# --------------------------------------------------------------------------------------
LOGOS_JS = """() => {
 const out = [];
 const abs = u => { try { return new URL(u, location.href).href; } catch (e) { return ''; } };
 document.querySelectorAll('img,source').forEach(i => {
  const cand = [i.currentSrc, i.src, i.getAttribute('data-src'), i.getAttribute('data-lazy-src'),
   (i.getAttribute('srcset') || '').split(' ')[0], (i.getAttribute('data-srcset') || '').split(' ')[0]].filter(Boolean);
  const box = i.closest('a,li,div,figure');
  if (cand.length) out.push({src: abs(cand[0]), alt: i.alt || '', text: box ? box.innerText.slice(0, 120) : ''});
 });
 document.querySelectorAll('*').forEach(e => {
  const bg = getComputedStyle(e).backgroundImage;
  const m = bg && bg.match(/url\\("?([^")]+)"?\\)/);
  if (m && !m[1].startsWith('data:')) out.push({src: abs(m[1]), alt: '', text: e.innerText ? e.innerText.slice(0, 120) : ''});
 });
 return out;
}"""


def pick_logo_imgs(imgs: list[dict]) -> dict[str, str]:
    """Pro kazdou znacku vybere prvni obrazek, jehoz alt/adresa/okolni text obsahuje nazev znacky."""
    found: dict[str, str] = {}
    for img in imgs:
        hay = (img["alt"] + " " + img["src"] + " " + img["text"]).lower()
        for b in BRANDS:
            if b in hay and b not in found:
                found[b] = img["src"]
                break
    return found


def scrape_logos(ctx) -> dict[str, str]:
    found = dict(ROW_LOGOS)  # klic = nazev stolu (malymi), hodnota = adresa obrazku
    page = ctx.new_page()
    try:
        page.goto(PARTNERS_URL, wait_until="networkidle")
        for _ in range(4):
            page.evaluate("window.scrollBy(0, document.body.scrollHeight / 3)")
            page.wait_for_timeout(700)
        page.wait_for_timeout(1500)
        imgs = page.evaluate(LOGOS_JS)
        log("Partners: nalezeno obrazku:", len(imgs))
        for brand, src in pick_logo_imgs(imgs).items():
            if not any(brand in k for k in found):
                found[brand] = src
    except Exception as e:  # noqa: BLE001
        log("Partners stranka selhala:", e)
    page.close()
    LOGO_DIR.mkdir(parents=True, exist_ok=True)
    logos: dict[str, str] = {}
    for key, src in found.items():
        try:
            resp = ctx.request.get(src)
            if not resp.ok:
                log("logo HTTP", resp.status, key)
                continue
            ext = pathlib.Path(urllib.parse.urlparse(src).path).suffix.lower()
            if ext not in (".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif"):
                ext = ".png"
            path = LOGO_DIR / (slug(key) + ext)
            path.write_bytes(resp.body())
            logos[key] = path.as_posix()
        except Exception as e:  # noqa: BLE001
            log("logo se nepodarilo stahnout:", key, "-", e)
    log("loga stolu:", sorted(logos))
    return logos


# --------------------------------------------------------------------------------------
# Zebricek hracu (ITSF rankings)
# --------------------------------------------------------------------------------------
RANK_JS = r"""() => {
 const sleep=ms=>new Promise(r=>setTimeout(r,ms));
 const sig=()=>(document.querySelector('.counter')?.textContent||'')+'|'+(document.querySelector('.player-card')?.innerText||'')+'|'+document.querySelectorAll('.player-card').length;
 const settle=async(prev,need)=>{let last='',n=0;for(let i=0;i<40;i++){await sleep(400);const s=sig();if(s===last){n++;if(n>=3&&(!need||s!==prev))return s;}else{n=0;last=s;}}return last;};
 const grab=()=>[...document.querySelectorAll('.player-card')].map(c=>{const t=c.innerText.split('\n').map(x=>x.trim()).filter(Boolean);const a=c.querySelector('a')||c.closest('a');return [+t[0],t[1],parseInt(t[2]),+((t[3]||'').replace(/\D/g,'')),(a?.href||'').split('id=')[1]||''];});
 window.__rk={
  cats:()=>[...document.querySelectorAll('.t-type')].map(e=>e.textContent.trim()),
  setCountry:async code=>{const s=[...document.querySelectorAll('select')].find(s=>[...s.options].some(o=>o.value===code));if(!s)return false;const prev=sig();s.value=code;s.dispatchEvent(new Event('change',{bubbles:true}));await settle(prev,true);return true;},
  load:async cat=>{const prev=sig();[...document.querySelectorAll('.t-type')].find(e=>e.textContent.trim()===cat).click();await settle(prev,true);
   const total=+((document.querySelector('.counter')?.textContent.match(/of (\d+)/)||[0,1])[1]);let all=grab();
   for(let p=2;p<=total;p++){const pv=sig();document.querySelectorAll('.page-button')[1].click();await settle(pv,true);all=all.concat(grab());}
   return all;}
 };
 return true;
}"""


def scrape_rankings(ctx, country: str) -> dict:
    """Zebricek ITSF (aktualni sezona, pravidla Official) pro zemi `country`, vsechny kategorie."""
    page = ctx.new_page()
    page.goto(RANK_URL, wait_until="networkidle")
    page.wait_for_selector(".t-type", timeout=30000)
    page.evaluate(RANK_JS)
    if not page.evaluate("c => window.__rk.setCountry(c)", country):
        raise RuntimeError(f"zebricek: zeme nenalezena: {country}")
    available = page.evaluate("() => window.__rk.cats()")
    cats = [c for c in RANK_CATEGORIES if c in available]
    for c in RANK_CATEGORIES:
        if c not in available:
            warn(f"Zebricek: kategorie {c} na strance neni")
    season = page.evaluate("() => { const s=[...document.querySelectorAll('select')].find(s=>s.id==='year'); return s ? s.options[s.selectedIndex].text : '' }")
    out: dict[str, list] = {}
    for cat in cats:
        try:
            rows = page.evaluate("c => window.__rk.load(c)", cat)
        except Exception as e:  # noqa: BLE001
            log("zebricek, kategorie", cat, "selhala:", e)
            continue
        seen, uniq = set(), []
        for r in rows:
            if r[4] and r[4] not in seen:
                seen.add(r[4])
                uniq.append(r)
        if uniq:
            out[cat] = uniq
        log(f"zebricek {cat}: {len(uniq)}")
    page.close()
    if not out:
        raise RuntimeError("zebricek: zadna data")
    default = RANK_DEFAULT_CATEGORY if RANK_DEFAULT_CATEGORY in out else next(iter(out))
    return {"updated": now_iso(), "country": country, "season": season, "default": default, "categories": out}


# --------------------------------------------------------------------------------------
# Sestaveni vystupu
# --------------------------------------------------------------------------------------
def build_records(results: dict[str, list[dict]], old_items: list[dict], geo: Geocoder) -> list[dict]:
    """Geokoduje nove zaznamy a pro zdroje, ktere selhaly, prevezme jejich stara data."""
    out: list[dict] = []
    for src in SOURCE_ORDER:
        if src not in results:
            out += [t for t in old_items if t.get("sources", [S_ITSF])[0] == src]
            continue
        for it in results[src]:
            g = geo.loose(it["addr"]) if it["exact"] else geo.search(it["addr"])
            g = dict(g) if g else {}
            if g:
                g["approx"] = (not it["exact"]) or bool(g.get("approx"))
                pg = best_pair(it["pairs"], g) if it.get("pairs") else None
                if pg:
                    g = pg
                    log("presna poloha ze stranky:", it["name"])
            city = geo.reverse_city(g["lat"], g["lon"]) if g.get("lat") is not None else ""
            out.append({"name": it["name"], "addr": it["addr"], "city": city, "date": it["date"], "url": it.get("url", ""),
                        "table": norm_table(it.get("table", "")), "category": it.get("category", ""),
                        "sources": [src], **g})
        geo.save()  # nic se neztrati, kdyby pozdejsi krok spadl
    return out


def finalize(records: list[dict]) -> list[dict]:
    """Slouceni duplicit, ISO datumy, odstraneni davno skoncenych, razeni."""
    merged = merge(records)
    keep, limit = [], today() - dt.timedelta(days=KEEP_PAST_DAYS)
    for t in merged:
        rng = to_range(t["date"])
        t["start"], t["end"] = (rng[0].isoformat(), rng[1].isoformat()) if rng else (None, None)
        if rng and rng[1] < limit:
            continue
        keep.append(t)
    keep.sort(key=lambda t: (t["start"] or "9999", t["name"].lower()))
    return keep


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="carka oddeleny vyber casti: itsf,wft,p4p,logos,players (vychozi vse)")
    ap.add_argument("--country", default=os.environ.get("RANK_COUNTRY", "CZ"), help="zeme zebricku hracu (ISO-2, vychozi CZ)")
    ap.add_argument("--dry-run", action="store_true", help="nic nezapisovat, jen vypsat vysledek")
    return ap.parse_args(argv)


def main(argv=None) -> None:
    args = parse_args(argv)
    parts = {p.strip().lower() for p in (args.only or "itsf,wft,p4p,logos,players").split(",") if p.strip()}
    country = (args.country or "CZ").strip().upper()

    old = read_json(OUT, {})
    old_items = old.get("tournaments", [])
    old_meta = (old.get("meta") or {}).get("sources", {})
    geo = Geocoder(CACHE)
    results: dict[str, list[dict]] = {}
    status: dict[str, dict] = {}
    logos = None
    players = None

    def run(name: str, fn):
        try:
            results[name] = fn()
            status[name] = {"ok": True, "count": len(results[name]), "updated": now_iso()}
        except Exception as e:  # noqa: BLE001
            msg = str(e).splitlines()[0][:200] if str(e) else type(e).__name__
            warn(f"Zdroj {name} selhal, ponechavam jeho predchozi data: {msg}")
            prev = old_meta.get(name, {})
            status[name] = {"ok": False, "error": msg, "updated": prev.get("updated"), "count": prev.get("count")}

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1400, "height": 900}, locale="en-US", user_agent=BROWSER_UA)
        if "itsf" in parts:
            run(S_ITSF, lambda: scrape_itsf(ctx))
        if "wft" in parts:
            run(S_WFT, lambda: scrape_wft(ctx))
        if "logos" in parts:
            try:
                logos = scrape_logos(ctx)
            except Exception as e:  # noqa: BLE001
                warn(f"Loga stolu se nepodarilo ziskat: {e}")
        if "players" in parts:
            try:
                players = scrape_rankings(ctx, country)
            except Exception as e:  # noqa: BLE001
                warn(f"Zebricek hracu se nepodarilo ziskat, ponechavam stara data: {e}")
        browser.close()
    if "p4p" in parts:
        run(S_P4P, scrape_p4p)

    if not results:
        sys.exit("Zadny zdroj turnaju nefunguje - ponechavam stara data.")

    # zdroje, ktere jsme tentokrat nespoustely (--only), se chovaji jako selhane: prevezmou se stara data
    for src in SOURCE_ORDER:
        status.setdefault(src, old_meta.get(src, {"ok": None}))

    records = build_records(results, old_items, geo)
    tournaments = finalize(records)
    doc = {
        "updated": now_iso(),
        "logos": logos if logos else old.get("logos", {}),
        "meta": {"sources": status},
        "tournaments": tournaments,
    }
    log(f"Hotovo: {len(tournaments)} turnaju; zdroje: " + ", ".join(
        f"{k}={'ok' if v.get('ok') else 'CHYBA' if v.get('ok') is False else '-'}" for k, v in status.items()))
    if args.dry_run:
        log(json.dumps(doc, ensure_ascii=False, indent=1)[:3000])
        return
    write_json_atomic(OUT, doc, indent=1)
    geo.save()
    if players:
        write_json_atomic(PLAYERS_OUT, players, separators=(",", ":"))
        log("Zebricek ulozen:", sum(len(v) for v in players["categories"].values()), "radku")


if __name__ == "__main__":
    main()
