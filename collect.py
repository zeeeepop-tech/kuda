#!/usr/bin/env python3
"""
kuda. — collector for culture events in Banja Luka (v0.5)

Sources (v1): Narodno pozorište RS, Banski dvor, SC Borik.
Culture only: sport and folk music are dropped. Unclear items (folklore, sevdah,
ethno, concerts at a sports venue with no clear genre) go to data/review.json.

Run:   python3 collect.py               # looks 90 days ahead
       python3 collect.py --days 60
       python3 collect.py --only borik  # one source (np, bd, borik)
       python3 collect.py --offline     # re-run on the pages saved last time (no internet needed)
       python3 collect.py --probe       # also save pages of sources that are still being added

Needs only Python 3.9+, nothing to install. If Python's SSL certificates are
missing (common on macOS), it falls back to curl.

Instagram radar: with IG_TOKEN set, the venues in the sheet's tab "Instagram" are read every run;
their posts that name a coming day go to the sheet's Prijave for approval (instagram_radar).

Writes:
  data/events.json    culture events to publish
  data/review.json    unclear items: decide by hand
  data/excluded.json  dropped items, each with a reason
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import hashlib
import html
import io
import json
import os
import re
import ssl
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import zlib
from html.parser import HTMLParser
from pathlib import Path

try:
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo("Europe/Sarajevo")
except Exception:  # very old Python or no time-zone database
    TZ = None

UA = "kuda-collector/0.5 (Banja Luka culture listings; a few visits a day)"
DELAY_SECONDS = 1.0  # pause between requests to the same run

SOURCES = [
    {
        "key": "np", "name": "Narodno pozorište RS", "venue": "Narodno pozorište Republike Srpske",
        "aliases": ["Narodno pozorište Republike Srpske", "Narodno pozorište RS"],
        "base": "https://www.np.rs.ba", "kind": "tec", "trust": "culture", "default_category": "Pozorište",
        "ics": ["/repertoar/?ical=1", "/repertoar/list/?ical=1"], "html": ["/repertoar/"],
    },
    {
        "key": "bd", "name": "Banski dvor", "venue": "Banski dvor Kulturni centar",
        "aliases": ["Banski dvor Kulturni centar", "Kulturni centar Banski dvor", "Banski dvor"],
        "enrich_images": True,  # the feed often has no picture, but each event page does
        "base": "https://banskidvor.org", "kind": "tec", "trust": "culture", "default_category": "Ostalo",
        "ics": ["/events/?ical=1", "/events/list/?ical=1"], "html": ["/events/"],
    },
    {
        "key": "gpj", "name": "Gradsko pozorište Jazavac", "venue": "Gradsko pozorište Jazavac",
        "aliases": ["Gradsko pozorište Jazavac"], "base": "https://gpj.ba", "kind": "mec", "trust": "culture",
        "default_category": "Pozorište", "html": ["/repertoar/"],
    },
    {
        "key": "dp", "name": "Dječije pozorište RS", "venue": "Dječije pozorište Republike Srpske",
        "aliases": ["Dječije pozorište Republike Srpske"], "base": "https://djecijepozoristers.ba", "kind": "djecije",
        "trust": "culture", "default_category": "Za djecu", "html": ["/repertoar/"],
    },
    {
        "key": "borik", "name": "SC Borik", "venue": "SC Borik", "aliases": ["SC Borik", "Sportski centar Borik"],
        "hall_venues": {"pozorisna sala": "Pozorišna sala Obilićevo"},  # Borik's theatre hall, also Jazavac's stage
        "hall_owners": {"pozorisna sala": {"jazavac": "Gradsko pozorište Jazavac"}},  # organiser word → venue
        "base": "https://scborik.com", "kind": "table", "trust": "mixed", "default_category": "Muzika",
        "html": ["/?page_id=6913"],
    },
    {
        "key": "gig", "name": "Gigstix", "venue": "Banjaluka", "aliases": [], "base": "https://gigstix.ba",
        "kind": "gigstix", "trust": "mixed", "default_category": "Muzika",
        "html": ["/location/banja-luka/?post_type=event"],
    },
    {
        "key": "cs", "name": "Cinestar Delta Planet", "venue": "Cinestar Delta Planet", "aliases": ["Cinestar"],
        "base": "https://cinestarcinemas.ba", "kind": "cinestar", "trust": "culture", "default_category": "Kino",
        "html": ["/banja-luka-delta-planet"],
    },
    # Cineplexx Palas is left out on purpose: its robots.txt asks bots not to collect from the site. Its weekly
    # programme is pasted into the sheet's tab "Palas" by hand instead (palas_from_tab).
]

# ------------------------------------------------------------------ fetching

_robots: dict = {}
_last_request = [0.0]
RAW = {"dir": None, "offline": False}  # saved copy of every page, so parsing can be re-run without internet


def _raw_path(url: str) -> Path:
    return RAW["dir"] / (hashlib.sha1(url.encode()).hexdigest()[:16] + ".bin")


def _unpacked(body: bytes, encoding: str) -> bytes:
    """Unpack a compressed page (some servers compress even when not asked); anything else is returned as it came."""
    if "gzip" in encoding.lower() or body[:2] == b"\x1f\x8b":
        return gzip.decompress(body)
    if "deflate" in encoding.lower():
        try:
            return zlib.decompress(body)
        except zlib.error:
            return zlib.decompress(body, -zlib.MAX_WBITS)
    return body


def _download(url: str, accept: str) -> bytes:
    headers = {"User-Agent": UA, "Accept": accept, "Accept-Language": "sr,bs,hr;q=0.9,en;q=0.5", "Accept-Encoding": "gzip"}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
            return _unpacked(r.read(), r.headers.get("Content-Encoding") or "")
    except urllib.error.HTTPError:
        raise
    except urllib.error.URLError as ex:
        if "CERTIFICATE_VERIFY_FAILED" in str(ex) or isinstance(ex.reason, ssl.SSLError):
            cmd = ["curl", "-fsSL", "--max-time", "30", "-A", UA, "-H", f"Accept: {accept}", url]
            return subprocess.run(cmd, check=True, capture_output=True).stdout
        raise


def _robots_for(url: str):
    parts = urllib.parse.urlsplit(url)
    root = f"{parts.scheme}://{parts.netloc}"
    if root not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            rp.parse(_download(root + "/robots.txt", "text/plain").decode("utf-8", "replace").splitlines())
            rp.modified()
        except urllib.error.HTTPError as ex:
            if ex.code in (401, 403):
                rp.disallow_all = True
            else:
                rp = None  # no robots.txt: nothing is off limits
        except Exception:
            rp = None
        _robots[root] = rp
    return _robots[root]


def get(url: str, accept: str = "*/*") -> bytes:
    if RAW["offline"]:
        path = _raw_path(url)
        if not path.exists():
            raise FileNotFoundError("not in the saved copy")
        return path.read_bytes()
    rp = _robots_for(url)
    if rp is not None and not rp.can_fetch(UA, url):
        raise PermissionError("robots.txt asks bots not to fetch this page")
    wait = DELAY_SECONDS - (time.time() - _last_request[0])
    if wait > 0:
        time.sleep(wait)
    try:
        body = _download(url, accept)
    finally:
        _last_request[0] = time.time()
    if RAW["dir"] is not None:
        RAW["dir"].mkdir(parents=True, exist_ok=True)
        _raw_path(url).write_bytes(body)
    return body


def err(ex: Exception) -> str:
    if isinstance(ex, urllib.error.HTTPError):
        return f"HTTP {ex.code}"
    return f"{type(ex).__name__}: {ex}"[:120]

# ------------------------------------------------------------------ text helpers

_CYR = dict(zip("абвгдђежзијклљмнњопрстћуфхцчџш",
                ["a", "b", "v", "g", "d", "đ", "e", "ž", "z", "i", "j", "k", "l", "lj", "m",
                 "n", "nj", "o", "p", "r", "s", "t", "ć", "u", "f", "h", "c", "č", "dž", "š"]))


def to_latin(text: str | None) -> str:
    """Serbian Cyrillic to Latin; other characters stay as they are."""
    text = text or ""
    out = []
    for i, ch in enumerate(text):
        low = ch.lower()
        lat = _CYR.get(low)
        if lat is None:
            out.append(ch)
            continue
        if ch != low:
            nxt = text[i + 1] if i + 1 < len(text) else ""
            lat = lat.upper() if nxt.isupper() else lat.capitalize()
        out.append(lat)
    return "".join(out)


def strip_html(text: str | None) -> str:
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text or "")
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v ]+", " ", text)
    return re.sub(r"\s*\n\s*", "\n", text).strip()


def one_line(text: str | None, limit: int | None = None) -> str:
    text = re.sub(r"\s+", " ", strip_html(text)).strip()
    if limit and len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(",.;:–-") + "…"
    return text


def fold(text: str | None) -> str:
    """Lower-case Latin without diacritics, for keyword matching (č→c, đ→dj …)."""
    text = to_latin(text).lower().replace("đ", "dj")
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c))


_SMALL_WORDS = {"i", "u", "sa", "s", "za", "na", "od", "do", "po", "iz", "o", "a", "k", "ka", "uz", "bez", "ili",
                "je", "se", "pod", "nad", "pred", "the", "of", "and", "in"}
_KEEP_UPPER = {"RS", "NP", "NPRS", "SO", "BIH", "KUD", "SC", "GP", "DJ", "MC", "TV", "BL", "KSB", "OK", "ŽOK", "ŽKK",
               "KK", "RK", "FK", "II", "III", "IV", "VI", "VII", "VIII", "IX", "XI", "XII"}


def _name_words(text: str) -> set:
    """Lower-case words a text writes with a capital letter in the middle of a sentence: names, places, bands."""
    names, plain = set(), set()
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text or ""):
        for w in re.findall(r"[^\W\d_]+", sentence)[1:]:
            if w[:1].isupper() and not w.isupper():
                names.add(w.lower())
            elif w.islower():
                plain.add(w)
    return names - plain


def smart_case(text: str, sentence: bool = False, context: str = "") -> str:
    """Tame CAPS. With sentence=True (titles) an all-caps title becomes sentence case, as Serbian writes titles
    ("Šta će nići kad posadiš srce"); words the description (context) writes with a capital keep it. Otherwise
    (organizers) all caps become Title Case. Caps names inside normal text are capitalised."""
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return text
    all_caps = not any(c.islower() for c in letters)
    names = _name_words(context) if all_caps and sentence else set()
    out, first, start = [], True, True
    for tok in re.split(r"(\W+)", text):
        if not tok or not any(c.isalpha() for c in tok):
            out.append(tok)
            if re.search(r"[.!?:]|[„“\"«]$", tok or ""):  # a subtitle, a new sentence or a quoted title starts here
                start = True
            continue
        if tok.isupper() and tok in _KEEP_UPPER:
            out.append(tok)
        elif all_caps and sentence:
            low = tok.lower()
            out.append(low[:1].upper() + low[1:] if start or low in names else low)
        elif all_caps:
            low = tok.lower()
            out.append(low if low in _SMALL_WORDS and not first else low[:1].upper() + low[1:])
        elif tok.isupper() and len(tok) >= 4:
            out.append(tok[:1] + tok[1:].lower())
        else:
            out.append(tok)
        first = start = False
    return "".join(out)


def title_key(text: str) -> str:
    """A title reduced to plain words, for matching ("Čiča, Miča…" = "CICA MICA…")."""
    return re.sub(r"[^a-z0-9]+", " ", fold(text)).strip()


def clean_hall(hall: str | None, aliases: list) -> str | None:
    """'Narodno pozorište RS – Scena ”Petar Kočić”' -> 'Scena „Petar Kočić“'."""
    h = (hall or "").strip()
    for name in aliases:
        if fold(h) == fold(name):
            return None
        h = re.sub(rf"^{re.escape(name)}\s*[–—\-,:|]\s*", "", h, flags=re.I)
    h = re.sub(r"[”“\"]([^”“\"]+)[”“\"]", r"„\1“", h)
    if h and not any(c.islower() for c in h):
        h = h[:1] + h[1:].lower()
    return h or None


def price_from_text(text: str | None) -> str | None:
    f = fold(text)
    if re.search(r"ulaz\w*\s+(je\s+)?(slobodan|besplatan)|(slobodan|besplatan)\s+ulaz", f):
        return "Ulaz slobodan"
    m = re.search(r"(?<![\d.,])(\d{1,3}(?:[.,]\d{1,2})?)\s*(km\b|konvertibiln)", f)
    return f"{m.group(1)} KM" if m else None


def age_from_text(text: str | None) -> str | None:
    m = re.match(r"\s*\(?\s*(\d{1,2})\s*\+\s*\)?", text or "")
    return f"{m.group(1)}+" if m and 3 <= int(m.group(1)) <= 18 else None


def clean_description(text: str | None) -> str:
    text = re.sub(r"(?i)kupite\s+ulaznic\w*\s*(>>|»|›|>)?", " ", text or "")
    text = re.sub(r"^\s*\(?\s*\d{1,2}\s*\+\s*\)?\s*", "", text)
    return re.sub(r"\s+", " ", text).strip()

# ------------------------------------------------------------------ dates

_MONTHS = [("januar", 1), ("februar", 2), ("mart", 3), ("april", 4), ("maj", 5), ("jun", 6),
           ("jul", 7), ("avgust", 8), ("august", 8), ("septemb", 9), ("oktob", 10),
           ("novemb", 11), ("decemb", 12)]


def local(d: dt.datetime) -> dt.datetime:
    if TZ is None:
        return d.replace(tzinfo=None)
    return d.replace(tzinfo=TZ) if d.tzinfo is None else d.astimezone(TZ)


def parse_iso(value) -> dt.datetime | None:
    if not value or not isinstance(value, str):
        return None
    value = value.strip().replace("Z", "+00:00")
    for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            d = dt.datetime.fromisoformat(value) if fmt is None else dt.datetime.strptime(value, fmt)
            return local(d)
        except ValueError:
            continue
    return None


def _safe_date(y: int, m: int, d: int) -> dt.date | None:
    try:
        return dt.date(y, m, d)
    except ValueError:
        return None


def _guess_year(month: int, day: int, today: dt.date) -> int:
    d = _safe_date(today.year, month, day)
    if d and d < today - dt.timedelta(days=120):
        return today.year + 1  # e.g. a January date seen in November
    return today.year


def date_from_text(text: str, today: dt.date) -> dt.date | None:
    f = fold(text)
    for m in re.finditer(r"(?<!\d)(\d{1,2})\s*[./]\s*(\d{1,2})\s*[./]?\s*((?:19|20)\d{2})?(?!\d)", f):
        day, month = int(m.group(1)), int(m.group(2))
        if not (1 <= month <= 12 and 1 <= day <= 31):
            continue
        year = int(m.group(3)) if m.group(3) else _guess_year(month, day, today)
        d = _safe_date(year, month, day)
        if d:
            return d
    for m in re.finditer(r"(?<!\d)(\d{1,2})\s*\.?\s*([a-z]{3,})\.?(?:\s*((?:19|20)\d{2}))?", f):
        month = next((n for name, n in _MONTHS if m.group(2).startswith(name)), None)
        if not month:
            continue
        day = int(m.group(1))
        year = int(m.group(3)) if m.group(3) else _guess_year(month, day, today)
        d = _safe_date(year, month, day)
        if d:
            return d
    return None


def time_from_text(text: str) -> tuple | None:
    f = fold(text).strip()
    ampm = re.fullmatch(r"(\d{1,2}):([0-5]\d)(?::[0-5]\d)?\s*([ap])\.?\s*m\.?", f)  # the form's "7:30:00 PM"
    if ampm and 1 <= int(ampm.group(1)) <= 12:
        return int(ampm.group(1)) % 12 + (12 if ampm.group(3) == "p" else 0), int(ampm.group(2))
    m = re.search(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)", f)
    if not m and len(f) <= 6:
        m = re.fullmatch(r"([01]?\d|2[0-3])\s*[.,h]\s*([0-5]\d)\s*h?", f)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"(?<!\d)([01]?\d|2[0-3])\s*h\b", f)
    return (int(m.group(1)), 0) if m else None

# ------------------------------------------------------------------ The Events Calendar (WordPress) sites

def tec_api(base: str, days: int, today: dt.date) -> list:
    query = {"start_date": today.isoformat(), "end_date": (today + dt.timedelta(days=days)).isoformat(), "per_page": 50}
    url = f"{base}/wp-json/tribe/events/v1/events?" + urllib.parse.urlencode(query)
    events, pages = [], 0
    while url and pages < 20:
        data = json.loads(get(url, "application/json"))
        events.extend(data.get("events") or [])
        url, pages = data.get("next_rest_url"), pages + 1
    return events


_CREW = (r"rezij|reditelj|redatelj|autor|tekst|pisac|adaptacij|dramatiz|dramaturg|scenograf|kostim|muzik|kompozi|"
         r"koreograf|svjetl|dizajn|asistent|lektor|inspicijent|sufler|producent|organizator|prevod|video|zvuk|"
         r"fotograf|plakat|izvrsn|premijer|trajanje|uzrast|pauz|svetl|majstor|tehni|garderob|mask|dekor|izrad|"
         r"\bton|sef\b|dirigent|koncertmajstor|korepetitor|saradn|scensk|govor|pokret|kopro")


def _first_sentences(text: str, limit: int, cut: bool) -> str:
    """As much of a synopsis as fits in `limit`, ending on a whole sentence; `cut`: the text was already cut short."""
    if len(text) <= limit and not cut:
        return text
    ends = [m.end() for m in re.finditer(r"(?<=[^\W\d]{2})[.!?…]+[“”\"»]?(?=\s+[„\"«(A-ZČĆŠĐŽ]|\s*$)", text)]
    fits = [n for n in ends if 40 <= n <= limit]
    if fits:
        return text[:fits[-1]]
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:–-") + "…"


def theatre_blurb(html_text: str | None, excerpt: str | None) -> str | None:
    """Narodno pozorište's description is mostly its credits. Keep the author, the director, four actors (from the
    current cast, when it lists the premiere's too) and a sentence or two about the play:
    „Autorka: … Režija: … Igraju: A, B, C i D. …“. None when there are no credits (concerts)."""
    text = html_text or ""
    if re.search(r"(?i)<(p|br|li|div)\b", text):
        text = re.sub(r"\s*\n\s*", " ", text)  # line breaks in the HTML source aren't line breaks on the page
    text = re.sub(r"(?i)<hr[^>]*>", "\n§\n", text)
    text = re.sub(r"(?i)</td>\s*<td[^>]*>", ": ", re.sub(r"(?i)</(h\d|tr|ul|ol|table|blockquote)>", "\n", text))
    lines = [re.sub(r"\s+", " ", to_latin(line)).strip(" -–•·") for line in strip_html(text).split("\n")]
    author = director = None
    cast, in_cast, prose, section = [], False, [], ""

    def person(name: str) -> str | None:
        name = re.sub(r"\s*\(.*?\)|\*", "", name.split("/")[0]).strip(" .,;")
        ok = 2 <= len(name.split()) <= 4 and len(name) <= 40 and name[:1].isupper() and not re.search(r"[\d:]", name)
        return name if ok else None

    def add(name: str) -> None:
        name = person(name)
        if name and name not in cast:
            cast.append(name)

    previous = ""
    for line in filter(None, lines):
        before, previous = previous, line
        label, sep, value = line.partition(":")
        key, value = fold(label).strip(), value.strip(" .;")
        if fold(line).startswith("detalji"):
            break  # the event's date and phone, copied from the page
        heading = re.match(r"(rijec|opis|o predstavi|o komadu|sadrzaj|kratak sadrzaj)\b", fold(line))
        if line == "§" or heading:
            in_cast, section = False, ("word" if fold(line).startswith("rijec") else "about") if heading else ""
            if heading and sep and len(value) >= 80:
                prose.append((section, line.partition(":")[2].strip()))  # "Opis predstave: …" on one line
            continue
        if len(key) <= 30 and (re.search(r"\b(podjela|uloge|ulogama|igraju|glume|glumci)\b", key) or key == "lica"):
            if key.startswith("aktuelna") or fold(value).startswith("aktuelna"):
                cast = []  # the current cast replaces the premiere's
            in_cast = True
            if value and not re.match(r"(aktuelna|premijerna)", fold(value)):
                for name in re.split(r",\s*|\s+i\s+", value):  # "Igraju: A, B i C"
                    add(name)
            continue
        if in_cast and sep and re.search(_CREW, key):
            in_cast = False  # the crew after the cast
        if (not in_cast and not cast and before == "§" and (author or director) and sep
                and not re.search(_CREW, key) and person(value.split(",")[0])):
            in_cast = True  # roles right after a line, with no heading (Kuća)
        if in_cast:
            dash = [] if sep else re.split(r"\s+[–—-]\s+", line)
            role = len(dash) > 1 and person(dash[-1])  # "Lik, opis lika – Glumac"
            if line.startswith("*") or (not sep and len(line) > 60 and not role):
                in_cast = in_cast and line.startswith("*")  # a footnote, or a paragraph: the list is over
                if not in_cast and len(line) >= 100:
                    prose.append((section, line))
                continue
            names = value if sep else dash[-1]  # "Lik: Glumac" or "Lik – Glumac"
            for name in re.split(r",\s*", names):
                add(name)
            continue
        if not sep or not value:
            if len(line) >= 100 and not line.startswith("*"):  # not a footnote
                prose.append((section, line))
            continue
        is_author = re.match(r"(autor|autorka|autori|tekst|pisac)\b", key) and not re.search(
            r"muzik|kompozi|kostim|scen|koreo|svjetl|dizajn|fotograf|video|plakat|song", key)
        is_director = re.search(r"reditelj|redatelj|rezij", key) and "asistent" not in key
        value = value if len(value) <= 80 else value[:80].rsplit(" ", 1)[0].rstrip(",;:–-") + "…"
        if author is None and is_author:
            author = ((label if is_director else label.split()[0]).strip().capitalize(), value)
            if is_director and director is None:
                director = ""  # "Autor i reditelj: …" says both
        elif director is None and is_director:
            director = value
        elif len(line) >= 100 and not re.match(r"[^:]{1,40}:", line):
            prose.append((section, line))
    if not (author or director):
        return None
    parts = ([f"{author[0]}: {author[1]}."] if author else []) + ([f"Režija: {director}."] if director else [])
    if cast:
        parts.append("Igraju: " + (", ".join(cast[:4]) + " i drugi." if len(cast) > 4 else _names(cast) + "."))
    about = re.sub(r"^\(?\d{1,2}\s*\+\)?\s*", "", to_latin(one_line(excerpt)))
    if not about or fold(about)[:150].count(":") >= 2 or re.match(r"(autor|rezij|reditelj|tekst|uloge|podjela)", fold(about)):
        best = sorted(prose, key=lambda p: {"about": 0, "": 1}.get(p[0], 2))  # the synopsis before the director's word
        about = best[0][1] if best else ""
    if about:
        cut = bool(re.search(r"(\[…\]|\[\.\.\.\]|…|\.\.\.)\s*$", about))
        about = re.sub(r"\s*(\[…\]|\[\.\.\.\]|…|\.\.\.)\s*$", "", about)
        parts.append(_first_sentences(about, max(140, 420 - len(" ".join(parts))), cut))
    return " ".join(parts)


def _names(names: list) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " i " + names[-1]


def from_tec(e: dict, credits: bool = False) -> dict:
    venue = e.get("venue") or {}
    if isinstance(venue, list):
        venue = venue[0] if venue else {}
    image = e.get("image")
    title = one_line(e.get("title"))
    text = to_latin(one_line(e.get("description") or e.get("excerpt")))
    return {
        "source_id": str(e.get("id") or "") or None,
        "title_original": title, "title": to_latin(title),
        "start": parse_iso(e.get("start_date")), "end": parse_iso(e.get("end_date")),
        "all_day": bool(e.get("all_day")),
        "hall": to_latin(one_line(venue.get("venue"))) if isinstance(venue, dict) else None,
        "price": to_latin(one_line(e.get("cost"))) or price_from_text(text),
        "age": age_from_text(text),
        "image": image.get("url") if isinstance(image, dict) else None,
        "url": e.get("url"), "ticket_url": e.get("website") or None,
        "description": (theatre_blurb(e.get("description"), e.get("excerpt")) if credits else None)
                       or one_line(clean_description(text), 280) or None,
        "source_categories": [to_latin(one_line(c.get("name"))) for c in e.get("categories") or [] if isinstance(c, dict)],
    }


def parse_ics(text: str) -> list:
    text = re.sub(r"\r?\n[ \t]", "", text.replace("\r\n", "\n"))  # unfold long lines
    events = []
    for block in re.findall(r"BEGIN:VEVENT\n(.*?)\nEND:VEVENT", text, re.S):
        ev = {}
        for line in block.split("\n"):
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            name, _, params = key.partition(";")
            value = value.replace("\\n", "\n").replace("\\N", "\n").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")
            ev.setdefault(name.upper(), (params, value.strip()))
        events.append(ev)
    return events


def _ics_time(item) -> tuple:
    if not item:
        return None, False
    _, value = item
    if re.fullmatch(r"\d{8}", value):
        return local(dt.datetime.strptime(value, "%Y%m%d")), True
    d = dt.datetime.strptime(value.rstrip("Z")[:15], "%Y%m%dT%H%M%S")
    if value.endswith("Z"):
        d = d.replace(tzinfo=dt.timezone.utc)
    return local(d), False


def from_ics(ev: dict) -> dict:
    def val(name: str) -> str:
        return ev[name][1] if name in ev else ""

    start, all_day = _ics_time(ev.get("DTSTART"))
    end, _ = _ics_time(ev.get("DTEND"))
    attach_params = ev.get("ATTACH", ("", ""))[0].lower()
    uid = val("UID")
    title = one_line(val("SUMMARY"))
    return {
        "source_id": hashlib.sha1(uid.encode()).hexdigest()[:10] if uid else None,
        "title_original": title, "title": to_latin(title),
        "start": start, "end": end, "all_day": all_day,
        "hall": to_latin(one_line(val("LOCATION")).split(",")[0]) or None,
        "price": price_from_text(to_latin(val("DESCRIPTION"))),
        "age": age_from_text(to_latin(one_line(val("DESCRIPTION")))),
        "image": val("ATTACH") if "image" in attach_params else None,
        "url": val("URL") or None, "ticket_url": None,
        "description": one_line(clean_description(to_latin(one_line(val("DESCRIPTION")))), 280) or None,
        "source_categories": [to_latin(c.strip()) for c in val("CATEGORIES").split(",") if c.strip()],
    }


def jsonld_events(page: str) -> list:
    found = []
    for raw in re.findall(r"(?is)<script[^>]+application/ld\+json[^>]*>(.*?)</script>", page):
        try:
            data = json.loads(raw.strip())
        except ValueError:
            continue
        stack = [data]
        while stack:
            x = stack.pop()
            if isinstance(x, list):
                stack.extend(x)
            elif isinstance(x, dict):
                if "@graph" in x:
                    stack.append(x["@graph"])
                kinds = x.get("@type") if isinstance(x.get("@type"), list) else [x.get("@type")]
                if any(isinstance(k, str) and k.endswith("Event") for k in kinds):
                    found.append(x)
    return found


def from_jsonld(x: dict) -> dict:
    loc = x.get("location") or {}
    if isinstance(loc, list):
        loc = loc[0] if loc else {}
    image = x.get("image")
    if isinstance(image, list):
        image = image[0] if image else None
    if isinstance(image, dict):
        image = image.get("url")
    offers = x.get("offers") or {}
    if isinstance(offers, list):
        offers = offers[0] if offers else {}
    price = offers.get("price") if isinstance(offers, dict) else None
    title = one_line(x.get("name"))
    return {
        "source_id": None, "title_original": title, "title": to_latin(title),
        "start": parse_iso(x.get("startDate")), "end": parse_iso(x.get("endDate")), "all_day": False,
        "hall": to_latin(one_line(loc.get("name") if isinstance(loc, dict) else str(loc))) or None,
        "price": f"{price} KM" if price not in (None, "", "0", 0) else None,
        "image": image, "url": x.get("url"), "ticket_url": None,
        "description": one_line(clean_description(to_latin(one_line(x.get("description")))), 280) or None,
        "source_categories": [],
    }


def collect_tec(src: dict, days: int, today: dt.date, log: list) -> list:
    """Try the REST API, then the iCal feed, then JSON-LD on the HTML page."""
    try:
        raw = tec_api(src["base"], days, today)
        log.append(f"{src['name']}: REST API, {len(raw)} events")
        return [from_tec(e, credits=src["key"] == "np") for e in raw]  # Narodno pozorište: credits → a blurb
    except Exception as ex:
        log.append(f"{src['name']}: REST API not available ({err(ex)}), trying iCal")
    for path in src.get("ics", []):
        try:
            text = get(src["base"] + path, "text/calendar").decode("utf-8", "replace")
            if "BEGIN:VEVENT" not in text:
                raise ValueError("no events in the feed")
            raw = parse_ics(text)
            log.append(f"{src['name']}: iCal {path}, {len(raw)} events")
            return [from_ics(e) for e in raw]
        except Exception as ex:
            log.append(f"{src['name']}: iCal {path} failed ({err(ex)})")
    for path in src.get("html", []):
        try:
            raw = jsonld_events(get(src["base"] + path, "text/html").decode("utf-8", "replace"))
            if not raw:
                raise ValueError("no event data on the page")
            log.append(f"{src['name']}: page data {path}, {len(raw)} events")
            return [from_jsonld(e) for e in raw]
        except Exception as ex:
            log.append(f"{src['name']}: page {path} failed ({err(ex)})")
    return []

def page_image(url: str) -> str | None:
    """The main picture of an event page: og:image, twitter:image, the WordPress featured image,
    or else the first picture in the text."""
    page = get(url, "text/html").decode("utf-8", "replace")
    patterns = [
        r"<meta[^>]+property=[\"']og:image(?::url)?[\"'][^>]+content=[\"']([^\"']+)",
        r"<meta[^>]+content=[\"']([^\"']+)[\"'][^>]+property=[\"']og:image(?::url)?[\"']",
        r"<meta[^>]+name=[\"']twitter:image[\"'][^>]+content=[\"']([^\"']+)",
        r"<img[^>]+class=[\"'][^\"']*wp-post-image[^\"']*[\"'][^>]+src=[\"']([^\"']+)",
        r"<img[^>]+src=[\"']([^\"']+)[\"'][^>]+class=[\"'][^\"']*wp-post-image",
    ]
    for pattern in patterns:
        m = re.search(pattern, page, re.I)
        if m:
            return urllib.parse.urljoin(url, html.unescape(m.group(1).strip()))
    # no main picture set: the first picture placed in the text, in its larger size
    inline = re.search(r"(?is)<img[^>]+class=[\"'][^\"']*\bwp-image-\d+[^>]*>", page)
    return best_src(inline.group(0), url) if inline else None


def enrich_images(src: dict, events: list, log: list) -> None:
    """Fill missing pictures from each event's own page; skip a picture several different events share (a site logo)."""
    todo = [e for e in events if e["source"] == src["name"] and not e.get("image") and e.get("url")][:40]
    found = {}
    for e in todo:
        try:
            found[e["id"]] = page_image(e["url"])
        except Exception as ex:
            log.append(f"{src['name']}: no picture from {e['url']} ({err(ex)})")
    titles = {}
    for e in todo:
        if found.get(e["id"]):
            titles.setdefault(found[e["id"]], set()).add(fold(e["title"]))
    added = 0
    for e in todo:
        img = found.get(e["id"])
        if img and len(titles[img]) == 1:
            e["image"] = img
            added += 1
    if todo:
        log.append(f"{src['name']}: pictures from event pages for {added} of {len(todo)} events")

# ------------------------------------------------------------------ Dječije pozorište Republike Srpske

def _meta(page: str, prop: str):
    for pattern in (rf'(?is)<meta[^>]+(?:property|name)=["\']{re.escape(prop)}["\'][^>]*content=["\']([^"\']*)',
                    rf'(?is)<meta[^>]+content=["\']([^"\']*)["\'][^>]*(?:property|name)=["\']{re.escape(prop)}["\']'):
        m = re.search(pattern, page)
        if m and m.group(1).strip():
            return html.unescape(m.group(1)).strip()
    return None


GALLERIES_CACHE = Path(__file__).resolve().parent / ".cache" / "galleries.json"  # kept between runs


def _play_key(title: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", fold(to_latin(title)))).strip()


def _np_plays(base: str, log: list) -> dict:
    """Narodno pozorište's plays (/predstave/, eight a page, newest first): the play's title → its own page."""
    plays: dict = {}
    for n in range(1, 6):
        url = f"{base}/predstave/" + (f"page/{n}/" if n > 1 else "")
        try:
            page = get(url, "text/html").decode("utf-8", "replace")
        except Exception:
            if n == 1:
                raise
            break  # no more pages
        found = 0
        for href, inner in re.findall(r'(?is)<a\b[^>]*\bhref=["\']([^"\']*/predstave/\d+/[^"\']*)["\'][^>]*>(.*?)</a>', page):
            name = one_line(strip_html(inner))
            if name and len(name) < 120:
                plays.setdefault(_play_key(name), urllib.parse.urljoin(url, html.unescape(href)))
                found += 1
        if not found:
            break
    return plays


def _np_page_photos(page: str, link: str) -> list:
    """A play's photos on its own page: the gallery links to the full pictures around small thumbnails
    (…-150x150.jpg). The page's main photo is left out (the event has it already); the poster goes last."""
    found = [urllib.parse.urljoin(link, html.unescape(h)) for h, inner in
             re.findall(r'(?is)<a\b[^>]*\bhref=["\']([^"\']+\.(?:jpe?g|png|webp))["\'][^>]*>(.*?)</a>', page)
             if "<img" in inner.lower()]
    main = _meta(page, "og:image")
    main = urllib.parse.urljoin(link, html.unescape(main)) if main else None
    photos = [u for u in dict.fromkeys(found) if "/wp-content/uploads/" in u and u != main
              and not re.search(r"logo|icon|favicon|bilet|banner|sponzor|partner", u, re.I)]
    return [u for u in photos if "plakat" not in u.lower()] + [u for u in photos if "plakat" in u.lower()]


def np_galleries(src: dict, events: list, log: list, today: dt.date) -> None:
    """Narodno pozorište: each play's own page (/predstave/123/naziv/) has a gallery of photos from the play, for the
    carousel on the event's page. The list of plays and each play's photos are read once a week at most."""
    mine = [e for e in events if e.get("source") == src["name"] and not e.get("gallery")]
    if not mine:
        return
    try:
        cache = json.loads(GALLERIES_CACHE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        cache = {}
    week_ago = (today - dt.timedelta(days=7)).isoformat()
    wanted = {_play_key(e["title"]) for e in mine}
    index = cache.get("np-index") or {}
    if index.get("checked", "") < week_ago or (not wanted <= set(index.get("plays", {}))
                                               and index.get("checked", "") < today.isoformat()):
        try:  # a new play may have come: the list is read again, once a day at most
            index = cache["np-index"] = {"plays": _np_plays(src["base"], log), "checked": today.isoformat()}
        except Exception as ex:
            log.append(f"{src['name']}: the list of plays not read ({err(ex)})")
    pages, got = cache.setdefault("pages", {}), 0
    for key in sorted(wanted):
        url = (index.get("plays") or {}).get(key)
        if not url:
            continue  # a guest performance, or a title written differently
        known = pages.get(url)
        if not known or known.get("checked", "") < week_ago:
            try:
                known = pages[url] = {"photos": _np_page_photos(get(url, "text/html").decode("utf-8", "replace"), url)[:8],
                                      "checked": today.isoformat()}
            except Exception as ex:
                log.append(f"{src['name']}: photos from {url} not read ({err(ex)})")
                continue
        known["seen"] = today.isoformat()
        for e in mine:
            if _play_key(e["title"]) == key:
                e["gallery"] = [u for u in known["photos"] if u != e.get("image")][:7]
        got += bool(known["photos"])
    old = (today - dt.timedelta(days=60)).isoformat()
    cache["pages"] = {u: v for u, v in pages.items() if v.get("seen", "") >= old}
    GALLERIES_CACHE.parent.mkdir(parents=True, exist_ok=True)
    GALLERIES_CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    log.append(f"{src['name']}: photos for {got} of {len(wanted)} plays")


def _landscape(page: str, link: str) -> str | None:
    """The first wide photo in a show's gallery: each lightbox link holds the full picture, its thumbnail tells the shape."""
    for attrs, inner in re.findall(r'(?is)<a\b([^>]*qode-aig-lightbox[^>]*)>(.*?)</a>', page):
        href = re.search(r'href=["\']([^"\']+)', attrs)
        w, h = re.search(r'\bwidth=["\']?(\d+)', inner), re.search(r'\bheight=["\']?(\d+)', inner)
        if href and w and h and int(w.group(1)) > int(h.group(1)):
            return urllib.parse.urljoin(link, html.unescape(href.group(1)))
    return None


def _qode_gallery(page: str, link: str) -> list:
    """Every photo in a show's gallery (the lightbox links hold the full pictures), in the page's order."""
    found = [urllib.parse.urljoin(link, html.unescape(h)) for h in
             re.findall(r'(?is)<a\b[^>]*qode-aig-lightbox[^>]*\bhref=["\']([^"\']+)', page)
             + re.findall(r'(?is)<a\b[^>]*\bhref=["\']([^"\']+)["\'][^>]*qode-aig-lightbox', page)]
    return list(dict.fromkeys(u for u in found if re.search(r"\.(?:jpe?g|png|webp)$", u.split("?")[0], re.I)))


def _djecije_blurb(page: str) -> str | None:
    """Like Narodno pozorište's: the story it is based on or the author, the director, four actors and a sentence or
    two from the director's word. The actors are the photos under the credits (<div class="ime"><h3>…)."""
    cast = [to_latin(one_line(strip_html(n))) for n in re.findall(r'(?is)<div[^>]+class="[^"]*\bime\b[^"]*"[^>]*>\s*<h3[^>]*>(.*?)</h3>', page)]
    text = re.sub(r"(?is)<(script|style|form|noscript)\b.*?</\1>", " ", page)
    text = text[text.find("</h1>"):] if "</h1>" in text else text
    text = text[:text.find("qode-aig")] if "qode-aig" in text else text  # the gallery and the footer come after
    lines = [line for line in (re.sub(r"\s+", " ", to_latin(x)).strip() for x in strip_html(text).split("\n")) if line]
    based = next((x.rstrip(".") for x in lines if re.match(r"(?i)prema\s", x) and len(x) <= 120), None)
    author = next(((x.partition(":")[0].strip().capitalize(), x.partition(":")[2].strip()) for x in lines
                   if re.match(r"(?i)((dramski\s+)?tekst|autor\w*|pisac)\s*:", x)), None)  # "Tekst: Branko Ćopić"
    director = next((x.partition(":")[2].strip() for x in lines if re.match(r"(?i)(re[žz]ij\w*|reditelj\w*)\s*:", x)), None)
    if not (based or author or director):
        return None
    parts = [based + "."] if based else [f"{author[0]}: {author[1]}."] if author else []
    parts += [f"Režija: {director}."] if director else []
    cast = list(dict.fromkeys(c for c in cast if 2 <= len(c.split()) <= 4))
    if cast:
        parts.append("Igraju: " + (", ".join(cast[:4]) + " i drugi." if len(cast) > 4 else _names(cast) + "."))
    about = next((x for x in lines if len(x) >= 100 and not re.match(r"[^:]{1,40}:", x)), "")
    if about:
        parts.append(_first_sentences(about, max(140, 420 - len(" ".join(parts))), False))
    return " ".join(parts)


def collect_djecije(src: dict, today: dt.date, horizon: dt.date, log: list) -> list:
    """Dječije pozorište RS: the repertoire page links every current show (/predstava/…). Each show's own page lists
    its dates under "Термини" ("Недјеља 8. новембар у 11.00 часова", maybe "ПРЕМИЈЕРА (РАСПРОДАТО)"), the age
    ("Узраст: 4+"), the length ("Трајање: 60 минута") and a poster (og:image)."""
    url = src["base"] + src["html"][0]
    try:
        page = get(url, "text/html").decode("utf-8", "replace")
    except Exception as ex:
        log.append(f"{src['name']}: repertoire failed ({err(ex)})")
        return []
    links = list(dict.fromkeys(urllib.parse.urljoin(url, html.unescape(h))
                               for h in re.findall(r'(?i)href=["\']([^"\'#?]*/predstava/[^"\'#?]+)', page)))
    events, shows = [], 0
    for link in links:
        try:
            show = get(link, "text/html").decode("utf-8", "replace")
        except Exception as ex:
            log.append(f"{src['name']}: {link} failed ({err(ex)})")
            continue
        heading = re.search(r"(?is)<h1[^>]*>(.*?)</h1>", show)
        title = re.split(r"\s+[-–|]\s+", _meta(show, "og:title") or "")[0].strip() or (
            one_line(strip_html(heading.group(1))) if heading else "")
        text = to_latin(strip_html(show))
        # The dates follow "Termini:", one per line or several on a line; "PREMIJERA (RASPRODATO)" may sit on its
        # own line. The first line that is neither ends the list (the description, the booking form …).
        dated, terms = r"\d{1,2}\.\s*[a-z]+\s+u\s+\d{1,2}[.:]\d{2}", []
        start = re.search(r"(?i)Termini\s*:?\s*", text)
        for line in text[start.end():].split("\n")[:15] if start else []:
            if re.search(dated, fold(line)):
                terms.append(line)
            elif terms and len(line) < 40 and re.search(r"premijer|rasprodat", fold(line)):
                terms[-1] += " " + line
            else:
                break
        if not title or not terms:
            log.append(f"{src['name']}: no dates on {link}")
            continue
        age = re.search(r"(?i)Uzrast\s*:?\s*(\d{1,2}\s*\+)", text)
        length = re.search(r"(?i)Trajanje\s*:?\s*(\d{1,3})\s*min", text)
        image, description = _meta(show, "og:image"), _meta(show, "og:description") or _meta(show, "description")
        photo, blurb = _landscape(show, link), _djecije_blurb(show)  # a wide stage photo rather than the poster
        poster = urllib.parse.urljoin(link, image) if image else None
        gallery = [p for p in _qode_gallery(show, link) if p not in (photo, poster)][:6] + ([poster] if photo and poster else [])
        found = set()
        for m in re.finditer(r"(\d{1,2})\.\s*([a-z]+)\s+u\s+(\d{1,2})[.:](\d{2})(?=([^0-9]{0,45}))", fold(" ".join(terms))):
            month = next((n for name, n in _MONTHS if m.group(2).startswith(name)), None)
            hour, minute = int(m.group(3)), int(m.group(4))
            day = _safe_date(_guess_year(month, int(m.group(1)), today), month, int(m.group(1))) if month else None
            if not day or (day, hour, minute) in found or hour > 23 or not today <= day <= horizon:
                continue  # past performances are still listed on the site
            found.add((day, hour, minute))
            notes = [label for word, label in (("premijer", "Premijera"), ("rasprodat", "Rasprodato")) if word in m.group(5)]
            events.append({
                "title": to_latin(title), "title_original": title, "start": _day_start(day, (hour, minute)),
                "end": None, "all_day": False, "venue": src["venue"], "category": "Za djecu",
                "age": re.sub(r"\s+", "", age.group(1)) if age else None,
                "duration": f"{length.group(1)} min" if length else None,
                "note": " · ".join(notes) or None,
                "image": photo or poster, "gallery": gallery, "url": link,
                "description": blurb or (to_latin(description) if description else None),
                "source_id": hashlib.sha1(link.encode()).hexdigest()[:8] + f"-{day:%Y%m%d}{hour:02d}{minute:02d}",
            })
        shows += bool(found)
    log.append(f"{src['name']}: repertoire, {shows} shows playing, {len(events)} performances coming up")
    return events

# ------------------------------------------------------------------ sharper film pictures from TMDB

TMDB = "https://api.themoviedb.org/3"
FILMS_CACHE = Path(__file__).resolve().parent / ".cache" / "films.json"  # kept between runs by the GitHub workflow


def _tmdb(path: str, **params) -> dict:
    """One TMDB API call. TMDB_API_KEY may hold the short API key or the long read access token."""
    key = os.environ.get("TMDB_API_KEY", "").strip()
    headers = {"Accept": "application/json", "User-Agent": UA}
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    else:
        params["api_key"] = key
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
    with urllib.request.urlopen(urllib.request.Request(f"{TMDB}{path}?{query}", headers=headers), timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def _film_page_facts(url: str) -> tuple:
    """The original title and the year from a Cinestar film page ("Izvorni naslov", "Početak prikazivanja")."""
    page = get(url, "text/html").decode("utf-8", "replace")
    gap = r"\s*(?:</[^>]+>\s*)*(?:<[^>]+>\s*)*"  # tags may sit between a label and its value
    orig = re.search(rf"(?is)Izvorni naslov:?{gap}([^<]{{1,150}})", page)
    when = re.search(rf"(?is)Početak prikazivanja:?{gap}(\d{{1,2}})\.\s*(\d{{1,2}})\.\s*(\d{{4}})", page)
    title = re.sub(r"^[\s:–-]+", "", one_line(html.unescape(orig.group(1)))) if orig else ""
    return (title or None, int(when.group(3)) if when else None)


def _tmdb_match(titles: list, year, language: str = "hr-HR") -> dict | None:
    """The TMDB film with exactly this title (original or local), preferring the right year."""
    norm = lambda t: re.sub(r"[^a-z0-9]+", "", fold(t or ""))
    titles = [t for t in dict.fromkeys(titles) if t]
    wanted = {norm(t) for t in titles} - {""}
    for query in titles:
        for y in ([year, year - 1, None] if year else [None]):
            found = _tmdb("/search/movie", query=query, primary_release_year=y, include_adult="false", language=language)
            hits = [m for m in found.get("results", []) if m.get("poster_path")
                    and wanted & {norm(m.get("title")), norm(m.get("original_title"))}]
            if hits:
                return max(hits, key=lambda m: m.get("popularity") or 0)
    return None


def _tmdb_by_director(names: str | None, near: dt.date) -> dict | None:
    """A film whose local title TMDB doesn't know: the film by its director (the first one named) that came out
    nearest to the screening, within under three years (a festival premiere often comes long before our cinemas)."""
    for name in [n.strip() for n in re.split(r",|&|\bi\b", names or "") if n.strip()][:2]:
        people = [p for p in _tmdb("/search/person", query=name).get("results", []) if fold(p.get("name") or "") == fold(name)]
        people.sort(key=lambda p: p.get("known_for_department") != "Directing")  # the director before namesakes
        for person in people[:3]:
            films = []
            for m in _tmdb(f"/person/{person['id']}/movie_credits").get("crew", []):
                try:
                    gap = abs((dt.date.fromisoformat(m.get("release_date") or "") - near).days)
                except ValueError:
                    continue
                if m.get("job") == "Director" and m.get("poster_path") and gap <= 1000:
                    films.append((gap, m))
            if films:
                return min(films, key=lambda x: x[0])[1]
    return None


def _tmdb_pictures(movie_id: int) -> tuple:
    """A poster (the local one when TMDB has it), a wide still without text, and up to four more stills."""
    m = _tmdb(f"/movie/{movie_id}", append_to_response="images", include_image_language="hr,sr,bs,en,null")
    imgs = m.get("images") or {}
    best = lambda items: sorted(items, key=lambda i: (i.get("vote_average") or 0, i.get("width") or 0), reverse=True)
    posters = (best([p for p in imgs.get("posters", []) if p.get("iso_639_1") in ("hr", "sr", "bs")])
               or best([p for p in imgs.get("posters", []) if p.get("iso_639_1") == "en"]))
    stills = best([b for b in imgs.get("backdrops", []) if not b.get("iso_639_1")])
    poster = posters[0]["file_path"] if posters else m.get("poster_path")
    still = stills[0]["file_path"] if stills else m.get("backdrop_path")
    more = [f"https://image.tmdb.org/t/p/w1280{s['file_path']}" for s in stills[1:5] if s.get("file_path")]
    return (f"https://image.tmdb.org/t/p/w780{poster}" if poster else None,
            f"https://image.tmdb.org/t/p/w1280{still}" if still else None, more)


def film_pictures(events: list, log: list, offline: bool = False) -> None:
    """Sharper posters and wide stills for the cinema's films from TMDB (needs TMDB_API_KEY). Each film is looked up
    once and remembered in .cache/films.json; a film TMDB doesn't know yet is asked about again after a week."""
    films: dict = {}
    for e in events:
        if e.get("tmdb"):  # a film from the sheet ("tmdb: Original title 2019", a TMDB link) or one only Palas shows
            wish = e["tmdb"]
            films.setdefault(f"tmdb:{wish['id']}" if wish.get("id") else f"tmdb:{fold('/'.join(wish['titles']))}:{wish.get('year') or ''}", []).append(e)
        elif e.get("kind") == "kino" and e.get("url") and e.get("source") != PALAS["name"]:
            films.setdefault(e["url"], []).append(e)  # Cinestar: the film's own page. Palas's link is only its home
            # page (and its robots.txt says no), so Palas's films get pictures from TMDB or from Cinestar's copy
    if not films:
        return
    try:
        cache = json.loads(FILMS_CACHE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        cache = {}
    today = dt.date.today()
    can_ask = bool(os.environ.get("TMDB_API_KEY", "").strip()) and not offline
    asked = found = 0
    for url, items in films.items():
        known = cache.get(url)
        stale = known and not known.get("poster") and known.get("checked", "") < (today - dt.timedelta(days=7)).isoformat()
        if can_ask and known and known.get("tmdb") and "stills" not in known:  # looked up before stills were kept
            try:
                known["poster"], known["backdrop"], known["stills"] = _tmdb_pictures(known["tmdb"])
                asked += 1
            except Exception as ex:
                log.append(f"TMDB: stills for {items[0]['title']} not read ({err(ex)})")
        if can_ask and (not known or stale):
            asked += 1
            try:
                wish = items[0].get("tmdb")
                if wish:
                    hit = ({"id": wish["id"]} if wish.get("id") else _tmdb_match(wish["titles"], wish.get("year"))
                           or _tmdb_match(wish["titles"], wish.get("year"), language="en-US")
                           or _tmdb_by_director(wish.get("director"), items[0]["start"].date()))
                else:
                    original, year = _film_page_facts(url)
                    hit = _tmdb_match([original, items[0]["title"]], year)
                poster, still, stills = _tmdb_pictures(hit["id"]) if hit else (None, None, [])
                known = cache[url] = {"tmdb": hit["id"] if hit else None, "poster": poster, "backdrop": still,
                                      "stills": stills, "checked": today.isoformat()}
            except Exception as ex:
                log.append(f"TMDB: {items[0]['title']} not looked up ({err(ex)})")
                if "401" in str(ex):  # wrong key: don't try every film
                    can_ask = False
                continue
        if known:
            known["seen"] = today.isoformat()
            if items[0].get("tmdb") and not known.get("poster"):
                log.append(f"Sheet Palas: could not find a picture for \"{items[0]['title']}\" on TMDB (add one in the tab Slike)"
                           if items[0]["tmdb"].get("palas") else
                           f"Sheet: could not find \"{items[0]['title']}\" on TMDB; check the film in its Slika column")
            if known.get("poster"):
                found += 1
                for e in items:
                    e["image"], e["backdrop"], e["image_credit"] = known["poster"], known.get("backdrop"), "TMDB"
                    e["gallery"] = known.get("stills") or []
    keep_from = (today - dt.timedelta(days=60)).isoformat()
    cache = {u: v for u, v in cache.items() if v.get("seen", "") >= keep_from}
    FILMS_CACHE.parent.mkdir(parents=True, exist_ok=True)
    FILMS_CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    log.append(f"TMDB: sharper pictures for {found} of {len(films)} films ({asked} looked up now)"
               + ("" if os.environ.get("TMDB_API_KEY") or offline else " · add TMDB_API_KEY to look up new films"))

# ------------------------------------------------------------------ Cineplexx Palas: its weekly programme, pasted by hand

PALAS = {"key": "cp", "name": "Cineplexx Palas"}
# what cinemas add to a film's title about the screening: "- pauza 15 min", "(sinh)", "– NOVO NA REPERTOARU"
_FILM_NOTES = re.compile(
    r"(?:\s*[–—-]\s*(?:novo na repertoaru|pretpremijern\w*.*|premijern\w*.*|pauza\b.*|infinity vision|4dx\b.*|imax\b.*"
    r"|[23]d|sinh\w*\.?|sink\w*|titl\w*)|\s*\((?:sinh|sink|[23]d|titl)[^)]*\)|\s+(?:sinh|sink)\.?)\s*$", re.I)
_FILM_LABEL = re.compile(r"^(reditelj(?:ka)?|redatelj|rezija|uloge|zanr|trajanje filma|trajanje|termini)\s*:")
_FILM_FIELD = {"reditelj": "director", "rediteljka": "director", "redatelj": "director", "rezija": "director",
               "uloge": "cast", "zanr": "genre", "trajanje filma": "duration", "trajanje": "duration", "termini": "times"}
_WEEKDAY = {"pon": 0, "uto": 1, "sri": 2, "sre": 2, "cet": 3, "pet": 4, "sub": 5, "ned": 6}


def film_title(title: str) -> str:
    """The film's own title, without the cinema's notes: "Dina: Treći dio - pauza 15 min" → "Dina: Treći dio"."""
    out = (title or "").strip()
    while True:
        cut = _FILM_NOTES.sub("", out).strip()
        if cut == out or not cut:
            return out
        out = cut


def film_key(title: str) -> str:
    """One key for a film at both cinemas: its own title, folded."""
    return re.sub(r"[^a-z0-9]+", " ", fold(film_title(title))).strip()


def _palas_days(part: str, week: list, today: dt.date) -> list | None:
    """The days a part of "Termini" names: dates ("15.12."), a run of weekdays ("čet – pon") or weekdays
    ("sub/ned"); None when it names none."""
    low = fold(part)
    dates = [d for dm, mm, yy in re.findall(r"\b(\d{1,2})\.\s*(\d{1,2})\.(\d{4})?", low)
             if (d := _safe_date(int(yy) if yy else _guess_year(int(mm), int(dm), today), int(mm), int(dm)))
             and week[0] <= d <= week[-1] + dt.timedelta(days=7)]
    if dates:
        return dates
    name = r"(pon|uto|sri|sre|cet|pet|sub|ned)[a-z]*\.?"
    run = re.search(rf"\b{name}\s*[–—-]\s*{name}", low)
    if run:
        a, b = _WEEKDAY[run.group(1)], _WEEKDAY[run.group(2)]
        wanted = {(a + i) % 7 for i in range((b - a) % 7 + 1)}
    else:
        wanted = {_WEEKDAY[w] for w in re.findall(rf"\b{name}", low)} | ({5, 6} if "vikend" in low else set())
    if wanted:
        return [d for d in week if d.weekday() in wanted]
    return list(week) if re.search(r"svak\w* dan|svakodnevno", low) else None


def _palas_shows(text: str, week: list, today: dt.date) -> dict:
    """{day: [(time, format, premiere)]} from a film's "Termini". "18:45, 21:15": every day of the week;
    "+sub/ned 11:45": also those days; "čet – pon 21:00": only those; "pretpremijerno 16.12. – 2D u 00:05 | 3D u 19:00":
    one date, two formats. A "+" starts new days; a format ("2D") holds until the line ends or another is named."""
    shows: dict = {}
    for line in (text or "").splitlines():
        fmt = None
        for seg in line.split("+"):
            days, premiere = None, False
            for part in seg.split("|"):
                f = re.search(r"\b(2D|3D|4DX|IMAX)\b", part, re.I)
                fmt = f.group(1).upper() if f else fmt
                days = _palas_days(part, week, today) or days
                premiere = premiere or "pretpremijer" in fold(part)
                for h, m in re.findall(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", part):
                    for d in days or week:
                        shows.setdefault(d, set()).add((f"{int(h):02d}:{m}", fmt, premiere))
    return {d: sorted(v) for d, v in shows.items()}


def palas_program(lines: list, first: dt.date, last: dt.date, today: dt.date, link: str | None = None) -> list:
    """Films from the weekly programme of Cineplexx Palas as pasted into the sheet: a title line, then "Reditelj:"
    (or "Režija:"), "Uloge:", "Žanr:", "Trajanje:" and "Termini:"; a long line may go on in the next row.
    One event a film a day, its times in "showtimes", as Cinestar's."""
    lines = [one_line(x) for x in lines]
    label = lambda x: _FILM_LABEL.match(fold(x))
    starts = []
    for i, x in enumerate(lines):  # a film's title is the line just before its director
        m = label(x)
        if m and _FILM_FIELD[m.group(1)] == "director":
            t = i - 1
            while t >= 0 and not lines[t]:
                t -= 1
            if t >= 0 and not label(lines[t]) and (not starts or t > starts[-1]):
                starts.append(t)
    week = [first + dt.timedelta(days=i) for i in range((last - first).days + 1)]
    events = []
    for n, start in enumerate(starts):
        film, field = {}, None
        for x in lines[start + 1:starts[n + 1] if n + 1 < len(starts) else len(lines)]:
            m = label(x)
            if m:
                field, x = _FILM_FIELD[m.group(1)], x.split(":", 1)[1].strip()
            if field and x:  # a line that goes on: names join with a space, times keep their own line
                film[field] = (film[field] + ("\n" if field == "times" else " ") + x) if film.get(field) else x
        raw = lines[start]
        title = smart_case(film_title(raw), sentence=True, context=film.get("cast", ""))
        notes = fold(raw)
        dubbed = bool(re.search(r"\b(sinh|sink)", notes)) or fold(film.get("cast", "")).startswith("sinhron")
        times = film.get("times") or (raw if "pretpremijer" in notes else "")
        minutes = re.search(r"(\d{2,3})\s*min", film.get("duration", ""))
        minutes = int(minutes.group(1)) if minutes else 0
        duration = (f"{minutes // 60}h {minutes % 60}min" if minutes % 60 else f"{minutes // 60}h") if minutes >= 60 else (
            f"{minutes}min" if minutes else None)
        genre = film.get("genre", "").strip(" .")
        cast = "" if dubbed else film.get("cast", "").strip(" .")
        about = " ".join(x for x in (f"Režija: {film['director'].strip(' .')}." if film.get("director") else "",
                                     f"Uloge: {cast}." if cast else "") if x)
        slug = re.sub(r"[^a-z0-9]+", "-", fold(title)).strip("-")[:40]
        for day, items in sorted(_palas_shows(times, week, today).items()):
            if day < today:
                continue
            only_premiere = all(p for _, _, p in items)
            shows = [{"time": t, **({"format": f} if (f := " · ".join(x for x in (fmt, "pretpremijera" if p and not only_premiere
                                                                                     else "") if x)) else {})}
                     for t, fmt, p in items]
            note = " · ".join(x for x in ("Pretpremijera" if only_premiere else "", "Sinhronizovano" if dubbed else "",
                                          "Novo na repertoaru" if "novo na repertoaru" in notes and not only_premiere
                                          else "") if x)
            events.append({"title": title, "kind": "kino", "category": "Kino", "start": _day_start(day, tuple(
                map(int, items[0][0].split(":")))), "end": None, "all_day": False, "venue": PALAS["name"],
                "genre": genre[:1].upper() + genre[1:] or None, "duration": duration, "showtimes": shows,
                "description": about or None, "note": note or None, "url": link, "director": film.get("director"),
                "source_id": f"{slug}-{day:%Y%m%d}"})
    return events


def palas_from_tab(raw: str, today: dt.date, horizon: dt.date, log: list) -> list:
    """The sheet's tab "Palas": the programme pasted under "Program" (a line a row, or all in one cell), the week in
    "Od" and "Do" (or "od 10.12. do 16.12." in the text), and "Link", the cinema's page, if wanted."""
    rows = list(csv.reader(io.StringIO(raw)))
    if not rows:
        return []
    head = [fold(h).strip() for h in rows[0]]
    col = lambda name: next((i for i, h in enumerate(head) if h.startswith(name)), None)
    prog, od, do, link = col("program"), col("od"), col("do"), col("link")
    body = rows[1:] if prog is not None else rows  # the heading overwritten by the paste: read it as programme too
    cell = lambda r, i: r[i].strip() if i is not None and i < len(r) else ""
    lines = [x for r in body for x in cell(r, prog or 0).splitlines()]
    if not any(_FILM_LABEL.match(fold(x.strip())) for x in lines):
        return []  # an empty tab
    first = next((d for r in body if (d := _sheet_date(cell(r, od), today))), None)
    last = next((d for r in body if (d := _sheet_date(cell(r, do), today))), None)
    if not (first and last):
        span = re.search(r"(\d{1,2}\.\s*\d{1,2}\.(?:\s*\d{4})?)\.?\s*(?:do|–|—|-)\s*(\d{1,2}\.\s*\d{1,2}\.(?:\s*\d{4})?)",
                         " ".join(lines[:8]))
        first, last = (date_from_text(span.group(1), today), date_from_text(span.group(2), today)) if span else (None, None)
    if not (first and last) or last < first:
        log.append("Sheet Palas: skipped (write the week in Od and Do, e.g. 10.12.2026 and 16.12.2026)")
        return []
    if last < today:
        log.append(f"Sheet Palas: skipped, the programme ended on {last:%d.%m.%Y} (paste the new one)")
        return []
    url = next((cell(r, link) for r in body if re.match(r"https?://", cell(r, link))), None)
    films = palas_program(lines, first, min(last, horizon), today, url)
    log.append(f"Sheet Palas: {len({e['title'] for e in films})} films, {len(films)} film-days, {first:%d.%m.}–{last:%d.%m.}")
    return films


def palas_events(films: list, kept: list, title_fixes: dict) -> list:
    """Palas's films ready for the page: a film Cinestar shows too takes Cinestar's title, so both cinemas share one
    card (and, in share_film_pictures, its poster); a film only Palas shows is looked up on TMDB."""
    twins = {film_key(e["title"]): film_title(e["title"]) for e in kept if e.get("kind") == "kino"}
    for e in films:
        key = film_key(e["title"])
        e["title"] = twins.get(key) or title_fixes.get(title_key(e["title"]), e["title"])
        e["source"] = PALAS["name"]
        e["id"] = make_id(PALAS["key"], e)
        if key not in twins:
            e["tmdb"] = {"titles": [e["title"]], "year": e["start"].year, "director": e.get("director"), "palas": True}
    return films


def announced_from_tab(raw: str, today: dt.date, horizon: dt.date, log: list) -> list:
    """The sheet's tab "Uskoro": films a cinema has announced before their times are out. "Film" as the cinema writes
    it, "Kino" (Palas, Cinestar or oba), "Od" (the first day, e.g. 7.1.2027) and, if wanted, "Izvorni naslov" (helps
    TMDB find the poster), "Link" and "Slika". Each row gives the film's first day at each cinema it names, all day and
    without times; announced_premieres() leaves it out once that cinema's programme has the film."""
    rows = list(csv.reader(io.StringIO(raw)))
    head = [fold(h).strip() for h in rows[0]] if rows else []
    col = lambda name: next((i for i, h in enumerate(head) if h.startswith(name)), None)
    c_film, c_kino, c_od = col("film"), col("kino"), col("od")
    if c_film is None or c_od is None:
        return []  # no such tab (Google then sends the first tab instead)
    c_orig, c_link, c_pic = col("izvorni"), col("link"), col("slika")
    cell = lambda r, i: r[i].strip() if i is not None and i < len(r) else ""
    cs = next(s for s in SOURCES if s["key"] == "cs")
    homes = {"palas": (PALAS["key"], PALAS["name"], "https://www.cineplexxpalas.ba/"),
             "cinestar": (cs["key"], cs["name"], cs["base"] + cs["html"][0])}
    events, odd = [], []
    for r in rows[1:]:
        name, kino = cell(r, c_film), fold(cell(r, c_kino))
        if not name:
            continue
        day = _sheet_date(cell(r, c_od), today)
        cinemas = [homes[k] for k, words in (("palas", ("palas", "cineplexx")), ("cinestar", ("cinestar", "delta")))
                   if any(w in kino for w in words)] or (list(homes.values()) if re.search(r"\b(oba|obje|sva)\b", kino) else [])
        if not (day and cinemas):
            odd.append(name)
            continue
        if not today <= day <= horizon:
            continue
        title = smart_case(film_title(name), sentence=True)
        link = cell(r, c_link) if re.match(r"https?://", cell(r, c_link)) else None
        picture = _sheet_picture(cell(r, c_pic)) if cell(r, c_pic) else None
        slug = re.sub(r"[^a-z0-9]+", "-", fold(title)).strip("-")[:40]
        for key, venue, home in cinemas:
            e = {"title": title, "kind": "kino", "category": "Kino", "start": _day_start(day), "end": None,
                 "all_day": True, "venue": venue, "source": venue, "showtimes": [], "url": link or home,
                 "image": picture, "announced": True, "source_id": f"uskoro-{slug}-{day:%Y%m%d}"}
            if not picture:  # the poster from TMDB, by the original title if the row has it
                e["tmdb"] = {"titles": [t for t in (cell(r, c_orig), title) if t], "year": day.year}
            e["id"] = make_id(key, e)
            events.append(e)
    if odd:
        log.append("Sheet Uskoro: skipped " + ", ".join(odd[:5]) + " (write Kino: Palas, Cinestar or oba, and Od, e.g. 7.1.2027)")
    log.append(f"Sheet Uskoro: {len(events)} announced film-days")
    return events


def announced_premieres(announced: list, kept: list, title_fixes: dict) -> list:
    """The announced films (tab "Uskoro") that still go on the page: one a cinema's programme already has is left out
    there, as its own screenings carry the premiere. A film the other cinema shows takes that title, so both share one
    card (and its poster, in share_film_pictures)."""
    films = [e for e in kept if e.get("kind") == "kino"]
    playing = {(film_key(e["title"]), e.get("venue")) for e in films}
    twins = {film_key(e["title"]): film_title(e["title"]) for e in films}
    out = []
    for e in announced:
        key = film_key(e["title"])
        if (key, e["venue"]) in playing:
            continue
        if key in twins:
            e["title"] = twins[key]
            e.pop("tmdb", None)
        else:
            e["title"] = title_fixes.get(title_key(e["title"]), e["title"])
        out.append(e)
    return out


def mark_premieres(events: list, seen, today: dt.date) -> dict:
    """A film's first day in Banja Luka gets "premiere", so the site also lists it once with that day's events:
    "Pretpremijera" when that day's screenings are pre-premiere ones, else "Premijera". Cinestar labels a film's whole
    early run "Pretpremijera", so only the first day counts. `seen` remembers each film's first day across runs; a film
    already playing when it was first seen gets nothing (on the very first run: any film playing today). Returns `seen`."""
    first_run, seen, days, now = seen is None, dict(seen or {}), {}, today.isoformat()
    for e in events:  # an announced film (tab "Uskoro") isn't remembered: its date may still move
        if e.get("kind") == "kino" and not e.get("announced"):
            k, d = fold(e.get("film") or e["title"]), e["start"].date().isoformat()
            days[k] = min(days.get(k, d), d)
    for k, d in days.items():
        r = seen.setdefault(k, {"first": d, "added": None if first_run and d <= now else now})
        r["first"], r["seen"] = min(r["first"], d), now
    for e in events:
        if e.get("kind") != "kino":
            continue
        r, d = seen.get(fold(e.get("film") or e["title"])), e["start"].date().isoformat()
        if e.get("announced"):  # times not out yet: a premiere, unless the film already plays in Banja Luka
            e["premiere"] = "Premijera" if not r or r["first"] >= d else None
        elif r and r.get("added") and r["first"] >= r["added"] and d == r["first"]:
            e["premiere"] = "Pretpremijera" if "pretpremijer" in fold(e.get("note") or "") else "Premijera"
    old = (today - dt.timedelta(days=120)).isoformat()
    return {k: v for k, v in seen.items() if v.get("seen", "") >= old}


def share_film_pictures(events: list) -> None:
    """A film both cinemas show: the copy without a poster (Palas's) gets the other's poster, still and synopsis."""
    pics, texts = {}, {}
    for e in events:
        if e.get("kind") == "kino":
            k = fold(e.get("film") or e["title"])
            if e.get("image"):
                pics.setdefault(k, e)
            if e.get("description") and e.get("source") != PALAS["name"]:
                texts.setdefault(k, e["description"])
    for e in events:
        if e.get("kind") != "kino":
            continue
        k = fold(e.get("film") or e["title"])
        if not e.get("image") and k in pics:
            e["image"], e["backdrop"], e["image_credit"] = pics[k]["image"], pics[k].get("backdrop"), pics[k].get("image_credit")
            e["gallery"] = pics[k].get("gallery") or []
        if e.get("source") == PALAS["name"] and k in texts and texts[k] not in (e.get("description") or ""):
            e["description"] = texts[k] + (f"\n\n{e['description']}" if e.get("description") else "")

# ------------------------------------------------------------------ your Google Sheet: events and pictures by hand

SHEET_CATEGORIES = ["Pozorište", "Muzika", "Film", "Izložbe", "Za djecu", "Razgovori", "Ostalo"]
YES = ("da", "x", "true", "1", "yes")  # "Istakni" and "Objavi"


def _sheet_rows(url: str) -> list:
    """One tab as a list of rows, each a dict keyed by its folded heading ("naslov", "datum", …)."""
    raw = _download(url, "text/csv").decode("utf-8-sig", "replace")
    if raw.lstrip()[:200].lower().startswith(("<!doctype", "<html")):
        raise ValueError("the sheet is not shared as 'Anyone with the link can view'")
    rows = list(csv.reader(io.StringIO(raw)))
    head = [fold(h).strip() for h in rows[0]] if rows else []
    return [dict(zip(head, (c.strip() for c in r))) for r in rows[1:] if any(c.strip() for c in r)]


def _cell(row: dict, name: str) -> str:
    return next((v for k, v in row.items() if k.startswith(name)), "")


def _sheet_tmdb(value: str):
    """A film's pictures from TMDB, asked for in the Slika column: a TMDB film link, or "tmdb: Original title 2019"
    (several titles may be given, split by " / ")."""
    link = re.search(r"themoviedb\.org/(?:[a-z-]+/)?movie/(\d+)", value)
    if link:
        return {"id": int(link.group(1))}
    spec = re.match(r"\s*tmdb\s*:\s*(.+?)\s*(?:\(?((?:19|20)\d\d)\)?)?\s*$", value, re.I)
    if not spec:
        return None
    titles = [t.strip() for t in spec.group(1).split(" / ") if t.strip()]
    return {"titles": titles, "year": int(spec.group(2)) if spec.group(2) else None} if titles else None


def _sheet_picture(value: str):
    """A picture from the sheet: an image link, a Google Drive link (shared with anyone), or a file in the repository."""
    value = value.strip()
    if _sheet_tmdb(value):
        return None  # film pictures from TMDB come later, in film_pictures
    drive = re.search(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:[^#]*&)?id=)([\w-]{20,})", value)
    if drive:
        return f"https://drive.google.com/thumbnail?id={drive.group(1)}&sz=w2000"
    return (value if re.match(r"https?://", value) else value.lstrip("/")) or None


def _sheet_pictures(value: str) -> list:
    """Slika with several links (spaces, new lines or commas between them): the first is the event's picture, the
    others go to the carousel on its page."""
    value = value.strip()
    if not value or _sheet_tmdb(value):
        return []
    parts = re.split(r"[\s;]+|,\s*(?=https?://|drive\.google)", value)
    return list(dict.fromkeys(p for p in (_sheet_picture(x) for x in parts if x.strip()) if p))


def _sheet_date(text: str, today: dt.date, form: bool = False):
    """25.11.2026 as typed in the sheet; the form's answers come in Google's American order, 11/25/2026."""
    iso = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    us = form and re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if us:
        return _safe_date(int(us.group(3)), int(us.group(1)), int(us.group(2)))
    return _safe_date(*map(int, iso.groups())) if iso else date_from_text(text, today) if text else None


def from_sheet(today: dt.date, horizon: dt.date, log: list) -> tuple:
    """Events and picture swaps from the Google Sheet in SHEET_URL (shared as 'Anyone with the link can view').
    Tab "Događaji": events added by hand. Tab "Slike": a word from a title and a better picture for it.
    Tab "Prijave": answers to the form „Dodaj događaj“; a row goes on the site once its "Objavi" says da.
    SC Borik's culture events are sent there too (hold_for_approval). Also returns the keys of every row in
    Prijave, approved or not (None when the tab can't be read), so nothing is sent twice.
    Tab "Upute": holds the form's link, for kudaugrad.com/dodaj.
    Tab "Sakrij": a title, or words from one, to keep off the site; with a date in "Datum", only on that day.
    Tab "Palas": Cineplexx Palas's weekly programme. Tab "Uskoro": films the cinemas have announced, on their first
    day until their times are out (announced_from_tab).
    Rows starting with "Primjer" (the template's examples) are skipped."""
    sheet = re.search(r"/spreadsheets/d/([\w-]{20,})", os.environ.get("SHEET_URL", ""))
    if not sheet:
        return [], [], None, [], None, {}
    base = f"https://docs.google.com/spreadsheets/d/{sheet.group(1)}"
    events, swaps, rows, form_url, hides, asked = [], [], [], None, [], None
    extras = {"promos": [], "carousel": [], "pending": [], "instagram": None}
    tab = lambda name: f"{base}/gviz/tq?tqx=out:csv&headers=1&sheet={urllib.parse.quote(name)}"
    try:
        rows = [("Sheet", n, row, False) for n, row in enumerate(_sheet_rows(tab("Događaji")), start=2)]
    except Exception as ex:
        log.append(f"Sheet: events not read ({err(ex)})")
    try:
        answers = list(enumerate(_sheet_rows(tab("Prijave")), start=2))
        asked = {_answer_key(row, today) for _, row in answers}
        rows += [("Sheet Prijave", n, row, True) for n, row in answers if fold(_cell(row, "objavi")).strip() in YES]
        for _, row in answers:  # not approved yet: the Instagram radar must not send these again under another title
            day = _sheet_date(_cell(row, "datum"), today, True)
            if day and fold(_cell(row, "objavi")).strip() not in YES:
                hm = time_from_text(_cell(row, "vrijeme")) if _cell(row, "vrijeme") else None
                extras["pending"].append({"title": one_line(_cell(row, "naslov")), "start": _day_start(day, hm),
                                          "end": None, "all_day": hm is None,
                                          "venue": one_line(_cell(row, "mjesto")) or None})
    except Exception as ex:
        log.append(f"Sheet Prijave: answers not read ({err(ex)})")
    categories = {fold(c): c for c in SHEET_CATEGORIES} | {"kino": "Film"}
    sent = 0
    for where, n, row, form in rows:
        title, day = one_line(_cell(row, "naslov")), _sheet_date(_cell(row, "datum"), today, form)
        if fold(title).startswith("primjer"):
            continue  # the template's example row
        if not title or not day:
            log.append(f"{where}, row {n}: skipped ({'no title' if not title else 'date not recognised, write it as 25.11.2026'})")
            continue
        # Izložbe and anything else that runs over several days: "Datum" is the first day, "Do datuma" the last
        last = _sheet_date(_cell(row, "do datuma"), today, form)
        if _cell(row, "do datuma") and (not last or last < day):
            log.append(f"{where}, row {n}: 'Do datuma' not used (write it as 20.12.2026, not before Datum)")
            last = None
        if (last or day) < today or day > horizon:
            continue
        hm = time_from_text(_cell(row, "vrijeme")) if _cell(row, "vrijeme") else None
        end = _day_start(last, (23, 59)) if last and last > day else None
        e = {"title": title, "start": _day_start(day, hm), "end": end, "all_day": hm is None, "kind": None,
             "venue": one_line(_cell(row, "mjesto")) or None, "hall": one_line(_cell(row, "sala")) or None,
             "price": one_line(_cell(row, "cijena")) or None, "description": _cell(row, "opis") or None,
             "image": (_sheet_pictures(_cell(row, "slika")) or [None])[0], "gallery": _sheet_pictures(_cell(row, "slika"))[1:],
             "tmdb": _sheet_tmdb(_cell(row, "slika")), "url": _cell(row, "link") or None,
             "ticket_url": _cell(row, "karte") or None, "source": "kuda.",
             "source_id": f"{day:%Y%m%d}-" + re.sub(r"[^a-z0-9]+", "-", fold(title)).strip("-")[:40]}
        e["category"] = categories.get(fold(_cell(row, "kategorija"))) or categorize(e, "Izložbe" if end else "Ostalo")
        if fold(_cell(row, "istakni")) in YES:
            e["highlight"] = True
        e["id"] = make_id("rucno", e)
        events.append(e)
        sent += form
    try:
        for row in _sheet_rows(tab("Slike")):
            word, picture = fold(_cell(row, "naslov")).strip(), _sheet_picture(_cell(row, "slika"))
            if word and picture and not word.startswith("primjer"):
                swaps.append((word, picture))
    except Exception as ex:
        log.append(f"Sheet: pictures not read ({err(ex)})")
    try:
        for n, row in enumerate(_sheet_rows(tab("Sakrij")), start=2):
            text, day_text = _cell(row, "sakrij"), _cell(row, "datum")
            words = _words(text)
            if not words or fold(text).strip().startswith("primjer"):
                continue  # an empty row or an example (a tab without the heading "Sakrij…" gives no words at all)
            day = _sheet_date(day_text, today) if day_text else None
            if day_text and not day:
                log.append(f"Sheet Sakrij, row {n}: skipped (date not recognised, write it as 25.11.2026)")
            elif len("".join(words)) < 3:
                log.append(f"Sheet Sakrij, row {n}: skipped (too short, write a word from the title)")
            else:
                hides.append((n, words, day))
    except Exception as ex:
        log.append(f"Sheet Sakrij: not read ({err(ex)})")
    try:  # Akcije: a promotion (two tickets for one, a discount) on the events it names
        for n, row in enumerate(_sheet_rows(tab("Akcije")), start=2):
            name = one_line(_cell(row, "akcija"))
            if not name or fold(name).startswith("primjer"):
                continue
            first, last = (_sheet_date(_cell(row, k), today) if _cell(row, k) else None for k in ("od", "do"))
            titles = [w for w in (_words(t) for t in re.split(r"[;\n]", _cell(row, "predstave") or _cell(row, "dogadjaji"))) if w]
            if not titles:
                log.append(f"Sheet Akcije, row {n}: skipped (no titles in Predstave)")
                continue
            extras["promos"].append({"name": name, "tag": one_line(_cell(row, "oznaka")) or None,
                                     "text": one_line(_cell(row, "opis")) or None, "where": one_line(_cell(row, "gdje")) or None,
                                     "venue": _words(_cell(row, "mjesto")), "titles": titles, "first": first, "last": last,
                                     "link": _cell(row, "link") or None, "row": n})
    except Exception as ex:
        log.append(f"Sheet Akcije: not read ({err(ex)})")
    try:  # Karusel: this week's title or cover picture for the Instagram carousels (Besplatno, Vikend), and
        # a day's two stories chosen by hand: "Danas" (the list) and "Preporuka" (the pick), events named in Naslovna
        for row in _sheet_rows(tab("Karusel")):
            kind, day = fold(_cell(row, "karusel")).strip(), _sheet_date(_cell(row, "sedmica"), today)
            if not day or not kind or kind.startswith("primjer"):
                continue
            if kind.startswith(("danas", "preporuk")):
                extras["carousel"].append({"day": day.isoformat(), "kind": "danas" if kind.startswith("danas") else "preporuka",
                                           "cover": one_line(_cell(row, "naslovna")) or None})
                continue
            extras["carousel"].append({"week": (day + dt.timedelta(days=6 - day.weekday())).isoformat(),
                                       "kind": "vikend" if kind.startswith("vikend") else "besplatno",
                                       "title": one_line(_cell(row, "naslov")) or None,
                                       "cover": one_line(_cell(row, "naslovna")) or None})
    except Exception as ex:
        log.append(f"Sheet Karusel: not read ({err(ex)})")
    try:  # Palas: Cineplexx Palas's weekly programme, pasted by hand (its site asks bots not to collect)
        text = _download(tab("Palas"), "text/csv").decode("utf-8-sig", "replace")
        if text.lstrip()[:200].lower().startswith(("<!doctype", "<html")):
            raise ValueError("the sheet is not shared as 'Anyone with the link can view'")
        extras["palas"] = palas_from_tab(text, today, horizon, log)
    except Exception as ex:
        extras["palas"] = None  # unread: main() keeps the last run's films
        log.append(f"Sheet Palas: not read ({err(ex)})")
    try:  # Uskoro: films the cinemas have announced, before their times are out
        text = _download(tab("Uskoro"), "text/csv").decode("utf-8-sig", "replace")
        if text.lstrip()[:200].lower().startswith(("<!doctype", "<html")):
            raise ValueError("the sheet is not shared as 'Anyone with the link can view'")
        extras["uskoro"] = announced_from_tab(text, today, horizon, log)
    except Exception as ex:
        extras["uskoro"] = []
        log.append(f"Sheet Uskoro: not read ({err(ex)})")
    try:  # Instagram: the venues' accounts for the Instagram radar (Nalog, Mjesto, Kategorija)
        accounts = []
        for n, row in enumerate(_sheet_rows(tab("Instagram")), start=2):
            name = re.sub(r"(?i)^\s*(?:https?://)?(?:www\.)?instagram\.com/|^\s*@", "", _cell(row, "nalog"))
            name = name.strip().strip("/").split("/")[0].split("?")[0].lower()
            if not name or name.startswith("primjer"):
                continue
            if not re.fullmatch(r"[a-z0-9._]{1,30}", name):
                log.append(f"Sheet Instagram, row {n}: skipped (write the account's name, e.g. dom.omladine.bl)")
                continue
            accounts.append({"user": name, "venue": one_line(_cell(row, "mjesto")) or None,
                             "category": categories.get(fold(_cell(row, "kategorija")).strip())})
        extras["instagram"] = accounts
    except Exception as ex:
        log.append(f"Sheet Instagram: not read ({err(ex)})")
    try:
        text = _download(tab("Upute"), "text/csv").decode("utf-8-sig", "replace")
        found = re.search(r"https://(?:docs\.google\.com/forms/d/(?:e/)?[\w-]+/viewform|forms\.gle/\w+)", text)
        form_url = found.group(0) if found else None
    except Exception as ex:
        log.append(f"Sheet: the form's link not read ({err(ex)})")
    log.append(f"Sheet: {len(events)} events added by hand ({sent} from the form), {len(swaps)} picture swaps, "
               f"{len(hides)} rows in Sakrij" + ("" if form_url else " · no form link in the tab Upute"))
    return events, swaps, form_url, hides, asked, extras


def _words(text) -> list:
    """A text's folded words, for whole-word matching: "Iva" is a word of „Ethno fusion Iva“, not of „Arhiva“."""
    return re.findall(r"\w+", fold(text or ""))


def _has_words(text_words: list, words: list) -> bool:
    return any(text_words[i:i + len(words)] == words for i in range(len(text_words) - len(words) + 1))


def apply_promos(kept: list, promos: list, today: dt.date, log: list) -> list:
    """The sheet's tab "Akcije": the events a promotion names (by words from their titles, from Od to Do, at Mjesto) get
    its short tag ("2 za 1") on their cards and a line in their details. Returns the promotions in use, for the carousel."""
    used = []
    for p in promos:
        hits = []
        for e in kept:
            day = e["start"].date()
            if day < today or (p["first"] and day < p["first"]) or (p["last"] and day > p["last"]):
                continue
            if p["venue"] and not _has_words(_words(f'{e.get("venue") or ""} {e.get("hall") or ""}'), p["venue"]):
                continue
            titles = [_words(t) for t in (e.get("title"), e.get("title_original")) if t]
            if not any(_has_words(t, w) for t in titles for w in p["titles"]):
                continue
            e["promo"] = p["tag"] or p["name"]
            line = p["name"] + (f": {p['text'][0].lower()}{p['text'][1:]}" if p["text"] else "") + (f" {p['where']}" if p["where"] else "")
            e["note"] = " · ".join(x for x in (e.get("note"), line) if x)
            hits.append(e)
        log.append(f"Sheet Akcije, row {p['row']}: „{p['name']}“ on {len(hits)} events")
        if hits:
            used.append({k: p[k] for k in ("name", "tag", "text", "where", "link")} | {"events": [
                {"title": e["title"], "start": e["start"].isoformat(), "place": e.get("venue")} for e in hits]})
    return used


def hide_events(kept: list, excluded: list, hides: list, log: list) -> list:
    """The sheet's tab "Sakrij": an event whose title holds a row's words (whole words, in that order) goes from the
    site to excluded.json. A row with a date hides only what is on that day (an exhibition: if it runs that day)."""
    if not hides:
        return kept
    shown, used = [], set()
    for e in kept:
        titles = [_words(t) for t in (e.get("title"), e.get("title_original")) if t]
        first, last = e["start"].date(), (e.get("end") or e["start"]).date()
        row = next((n for n, words, day in hides if (day is None or first <= day <= last)
                    and any(t[i:i + len(words)] == words for t in titles for i in range(len(t) - len(words) + 1))),
                   None)
        if row is None:
            shown.append(e)
            continue
        e["reason"] = "hidden in the sheet (Sakrij)"
        excluded.append(e)
        used.add(row)
    idle = [str(n) for n, _, _ in hides if n not in used]
    log.append(f"Sheet Sakrij: {len(kept) - len(shown)} events hidden"
               + (f" · rows with nothing on the site now: {', '.join(idle)}" if idle else ""))
    return shown


APPROVE = {"SC Borik"}  # culture from these sources waits in the sheet's Prijave until its "Objavi" says da


def _event_key(title, day) -> str:
    return re.sub(r"[^a-z0-9]+", " ", fold(title)).strip() + "|" + (day.isoformat() if day else "")


def _answer_key(row: dict, today: dt.date) -> str:
    try:
        return _event_key(_cell(row, "naslov"), _sheet_date(_cell(row, "datum"), today, True))
    except Exception:
        return _event_key(_cell(row, "naslov"), None)


def _previous_meta(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


_form_pages: dict = {}


def _form_fields(form_url: str) -> tuple:
    """The form's questions by folded title → (entry id, type, choices), from FB_PUBLIC_LOAD_DATA_ on its page."""
    if form_url not in _form_pages:
        page = _download(form_url, "text/html").decode("utf-8", "replace")
        data = json.loads(re.search(r"FB_PUBLIC_LOAD_DATA_\s*=\s*(\[.*?\]);\s*</script>", page, re.S).group(1))
        fields = {}
        for item in data[1][1]:
            try:  # an optional text question is just [id]; a list to pick from is [id, [[choice], …], …]
                question = item[4][0]
                choices = question[1] if len(question) > 1 and isinstance(question[1], list) else []
                fields[fold(item[1]).strip()] = (question[0], item[3], [c[0] for c in choices if c])
            except (IndexError, TypeError):
                continue  # a heading, picture or section break, not a question
        if "naslov" not in fields:
            raise ValueError("the form's questions were not found on its page")
        token = re.search(r'value="([^"]+)"', next(iter(re.findall(r'<input[^>]*name="fbzx"[^>]*>', page)), ""))
        action = re.search(r'action="(https://docs\.google\.com/forms/[^"]+/formResponse)"', page)
        _form_pages[form_url] = (fields, token.group(1) if token else None,
                                 action.group(1) if action else re.sub(r"/viewform.*$", "/formResponse", form_url))
    return _form_pages[form_url]


def send_to_form(form_url: str, e: dict) -> None:
    """One event as an answer to the form „Dodaj događaj“: it lands in the sheet's tab Prijave, Objavi empty."""
    fields, token, action = _form_fields(form_url)
    start, end = e["start"], e.get("end")
    answers = {"naslov": e["title"], "datum": start.date(),
               "do datuma": end.date() if end and end.date() > start.date() else None,
               "vrijeme": None if e.get("all_day") else start, "mjesto": e.get("venue") or "SC Borik",
               "sala": e.get("hall"), "kategorija": "Film" if e.get("category") == "Kino" else e.get("category"),
               "cijena": e.get("price"), "opis": e.get("description"), "slika": e.get("image"),
               "link": e.get("url"), "karte": e.get("ticket_url")}
    post = {"fvv": "1", "pageHistory": "0"} | ({"fbzx": token} if token else {})
    for name, value in answers.items():
        if name not in fields or value in (None, ""):
            continue
        entry, kind, choices = fields[name]
        if choices:  # a list to pick from: the same choice, or "Ostalo"
            value = next((c for c in choices if fold(c) == fold(str(value))), "Ostalo" if "Ostalo" in choices else None)
            if value is None:
                continue
        if kind == 9:  # a date question
            post |= {f"entry.{entry}_year": value.year, f"entry.{entry}_month": value.month, f"entry.{entry}_day": value.day}
        elif kind == 10:  # a time question
            post |= {f"entry.{entry}_hour": f"{value.hour:02d}", f"entry.{entry}_minute": f"{value.minute:02d}"}
        else:
            post[f"entry.{entry}"] = str(value)
    request = urllib.request.Request(action,
                                     data=urllib.parse.urlencode(post).encode("utf-8"),
                                     headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"})
    time.sleep(DELAY_SECONDS)
    with urllib.request.urlopen(request, timeout=30) as response:  # a refused answer comes back as HTTP 400
        response.read()


def hold_for_approval(kept: list, sheet_events: list, asked, form_url, log: list, submit: bool) -> tuple:
    """SC Borik's culture events go to the sheet's tab Prijave (as answers to the form) and stay off the site until
    their "Objavi" says da. One already in the sheet stays, to merge with that row; one another source lists too is
    left to that source. `asked`: keys already in Prijave or sent before (None: Prijave unread, so nothing is sent).
    Returns (kept, held, left out, keys sent now)."""
    sheet_ids = {id(s) for s in sheet_events}
    others = [o for o in kept if o["source"] not in APPROVE and id(o) not in sheet_ids]
    keep, held, gone, sent, broken = [], [], [], [], None
    for e in kept:
        if e["source"] not in APPROVE:
            keep.append(e)
            continue
        key = _event_key(e["title"], e["start"].date())
        same = lambda o: _event_key(o["title"], o["start"].date()) == key or _same_event(o, e)
        if any(same(s) for s in sheet_events):
            keep.append(e)
            continue
        twin = next((o for o in others if same(o)), None)
        if twin:
            e["reason"] = f"also listed by {twin['source']}, whose copy is on the site"
            gone.append(e)
            continue
        e["reason"] = "waiting for approval in the sheet's Prijave"
        held.append(e)
        if submit and form_url and asked is not None and key not in asked and broken is None:
            try:
                send_to_form(form_url, e)
                asked.add(key)
                sent.append(key)
            except Exception as ex:
                broken = ex  # the form is down or has changed: try again tomorrow
    if broken is not None:
        log.append(f"WARNING: SC Borik events not sent to Prijave ({err(broken)}); next try tomorrow")
    if held or gone:
        log.append(f"SC Borik: {len(held)} culture events wait for approval in Prijave ({len(sent)} sent there now)"
                   + (f", {len(gone)} left to another source's copy" if gone else ""))
    return keep, held, gone, sent


# ------------------------------------------------------------------ Instagram radar

IG = {"user_id": "17841473422106830",  # @kudaugrad: the professional account behind the token IG_TOKEN
      "api": "https://graph.facebook.com/v27.0", "posts": 12, "days_back": 30}
IG_FIELDS = ["username,name,media.limit({n}){{id,caption,timestamp,media_type,media_url,thumbnail_url,permalink,"
             "children{{media_type,media_url,thumbnail_url}}}}",
             "username,name,media.limit({n}){{id,caption,timestamp,media_type,media_url,thumbnail_url,permalink}}",
             "username,media.limit({n}){{id,caption,timestamp,media_type,media_url,permalink}}"]  # if Meta refuses a field
IG_POSTS = Path(__file__).resolve().parent / ".cache" / "ig" / "posts.json"  # a sent post's other slides, by its link
IG_TOKEN_PROBLEM = "Instagram radar: the token stopped working"  # the workflow's last step looks for these words


class IGError(Exception):
    """An error from Meta's Graph API; its code tells whether the token, the account or the pace is the problem."""

    def __init__(self, error: dict):
        self.code = error.get("code")
        message = error.get("error_user_msg") or error.get("message") or "unknown error"
        super().__init__(re.sub(r"\s+", " ", str(message)).strip()[:180])

    @property
    def token(self) -> bool:  # expired, revoked or without its permissions: only a new token helps
        return self.code in (102, 190) or (self.code in (10, 200) and "permission" in str(self).lower())

    @property
    def blocked(self) -> bool:  # Meta blocked the app or kuda.'s Facebook account: every account fails the same way
        return "api access blocked" in str(self).lower()

    @property
    def stop(self) -> bool:  # too many requests, or Meta can't be reached: try again on the next run
        return self.code is None or self.code in (1, 2, 4, 17, 32, 613, 80002)


def _ig_account(user: str, token: str, fields: str) -> dict:
    """A professional (Business or Creator) account's latest posts, through Meta's Business Discovery."""
    query = urllib.parse.urlencode({"fields": f"business_discovery.username({user}){{{fields}}}", "access_token": token})
    request = urllib.request.Request(f"{IG['api']}/{IG['user_id']}?{query}", headers={"User-Agent": UA})
    time.sleep(DELAY_SECONDS)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as ex:  # Meta explains its errors in JSON (HTTP 400/403)
        try:
            error = json.loads(ex.read().decode("utf-8", "replace")).get("error") or {}
        except ValueError:
            error = {}
        raise IGError(error or {"message": f"HTTP {ex.code}"}) from None
    except (urllib.error.URLError, OSError, ValueError) as ex:  # never the URL itself: it holds the token
        raise IGError({"message": f"no answer ({type(ex).__name__})"}) from None
    return data.get("business_discovery") or {}


_IG_MONTH = (r"(januar(?:a|y)?|februar(?:a|y)?|mart(?:a)?|march|april(?:a)?|maj(?:a)?|may|jun(?:a|i|e)?|jul(?:a|i|y)?|"
             r"avgust(?:a)?|august(?:a)?|septemb(?:ar|ra|er)|oktob(?:ar|ra)|october|novemb(?:ar|ra|er)|"
             r"decemb(?:ar|ra|er)|jan|feb|mar|apr|avg|aug|sept?|okt|oct|nov|dec)\b\.?")
_IG_ABBR = {"jan": 1, "feb": 2, "mar": 3, "march": 3, "apr": 4, "may": 5, "avg": 8, "aug": 8, "sep": 9, "sept": 9,
            "okt": 10, "oct": 10, "october": 10, "nov": 11, "dec": 12}
_IG_DAYS = r"((?:\d{1,2}\s*\.?\s*(?:,|\bi\b|-|–|—|\bdo\b)\s*)*)"  # "15, 16. i" or "26–" before the last day
_IG_NAMED = re.compile(r"(?<![\d.:/])" + _IG_DAYS + r"(\d{1,2})\s*\.?\s*" + _IG_MONTH + r"(?:\s*((?:19|20)\d\d))?")
_IG_NUMERIC = re.compile(r"(?<![\d.:/])" + _IG_DAYS + r"(\d{1,2})\s*[./]\s*(\d{1,2})(\s*[./])?(?:\s*((?:19|20)\d\d)\s*\.?)?"
                         r"(?![\d:])(?!\s*(?:h\b|cas|sat|km\b|kn\b|eur|€|%|min))")
_IG_WEEKDAY = (r"(ponedjelja?k\w*|ponedelja?k\w*|utora?k\w*|srijed[aeu]|sred[aeu]|cetvrta?k\w*|peta?k\w*|subot[aeu]|"
               r"nedjelj[aeu]|nedelj[aeu])")
_IG_NOT_EVENT = [r"konkurs", r"javni poziv", r"radno vrijeme", r"radnog vremena", r"nagradn\w* igr", r"giveaway",
                 r"\boglas\b", r"zaposlen", r"tender", r"cestit", r"in memoriam", r"preminu"]
_IG_LABELS = {"koncert", "izlozba", "exhibition", "predstava", "film", "projekcija", "radionica", "promocija", "tribina",
              "predavanje", "najava", "program", "live", "party", "festival", "premijera", "otvaranje", "stand up"}
_IG_LEAD = re.compile(r"(?:(?:najava|najavljujemo|uskoro|danas|veceras|sutra|save the date|podsjetnik|reminder)\b"
                      r"|novo\s*[:!|–—-]|" + _IG_WEEKDAY + r"\b|(?:u|od)\s+(?=\d)|\d{1,2}\s*[./]\s*\d{1,2}\s*[./]?(?:\s*\d{4}\s*\.?)?"
                      r"|\d{1,2}\s*\.?\s*" + _IG_MONTH + r"|@?\d{1,2}(?:\s*[:.]\s*\d{2})?\s*(?:h\b|cas\w*|sati?\b))"
                      r"[\s,|:/–—.!-]*")
_IG_CUT = re.compile(r"[\s,–—-]+(?:(?:u|od|from|at)\s+)?(?:" + _IG_WEEKDAY + r"\b|\d{1,2}\s*[./]\s*\d{1,2}\b"
                     r"|(?:\d{1,2}\s*\.?\s*(?:,|\bi\b|-|–|—|\bdo\b)\s*)+\d{1,2}\s*\.?\s*(?:[./]\s*\d{1,2}|" + _IG_MONTH + r")"
                     r"|\d{1,2}\.?\s*" + _IG_MONTH + r"|@\d{1,2}|\d{1,2}(?:\s*[:.]\s*\d{2})?\s*(?:h\b|cas))")
_IG_GENERIC = {"konce", "izloz", "preds", "otvar", "proje", "promo", "knjig", "radio", "nastu", "festi", "vecer", "film",
               "filma", "filmo", "live", "party", "najav", "progr", "banja", "luka", "banjal", "ulaz", "slobo"}
_FLAT = str.maketrans("čćšžđČĆŠŽĐ", "ccszdCCSZD")


def _flat(text: str) -> str:
    """Lower case without č ć š ž đ, letter for letter (fold() writes đ as dj, which would shift positions)."""
    return text.translate(_FLAT).lower()


def _letters(text: str) -> int:
    return len(re.findall(r"[^\W\d_]", text or ""))


def _ig_plain(text: str, mark: str = " ") -> str:
    """Text without emoji, arrows and other decorative signs; each run of them becomes `mark`."""
    out, gap = [], False
    for ch in text:
        if (ch in "️︎‍⃣" or "←" <= ch <= "⇿"
                or unicodedata.category(ch) in ("So", "Sk", "Cs", "Co", "Cn", "Cf")):
            if not gap:
                out.append(mark)
            gap = True
            continue
        out.append(ch)
        gap = False
    return "".join(out)


def _month_of(word: str) -> int | None:
    word = word.rstrip(".")
    return next((n for name, n in _MONTHS if word.startswith(name)), None) or _IG_ABBR.get(word)


def _ig_dates(f: str, posted: dt.date) -> list:
    """The days a folded caption names, each {"first", "last", "until", "span"}: "15. i 16. decembra" gives two days,
    "26–28.12." one span, and a day after "do" ("traje do 20. januara") is when something ends."""
    found, taken = [], []

    def add(m, prefix: str, day: int, month: int, year) -> None:
        if not 1 <= month <= 12 or any(a <= m.start() < b for a, b in taken):
            return
        days = [int(x) for x in re.findall(r"\d{1,2}", prefix)] + [day]
        y = int(year) if year else _guess_year(month, days[0], posted)
        made = [d for d in (_safe_date(y, month, x) for x in days) if d]
        if not made:
            return
        taken.append(m.span())
        until = not prefix and bool(re.search(r"(?:\bdo|zakljucno(?:\s+sa?)?|until|till)\s*$", f[max(0, m.start() - 16):m.start()]))
        if len(made) == 2 and re.search(r"-|–|—|\bdo\b", prefix) and made[0] < made[1]:
            found.append({"first": made[0], "last": made[1], "until": False, "span": m.span()})
        else:
            found.extend({"first": d, "last": d, "until": until, "span": m.span()} for d in made)

    for m in _IG_NAMED.finditer(f):
        month = _month_of(m.group(3))
        if month:
            add(m, m.group(1), int(m.group(2)), month, m.group(4))
    for m in _IG_NUMERIC.finditer(f):
        add(m, m.group(1), int(m.group(2)), int(m.group(3)), m.group(5))
    return found


def _ig_time(f: str) -> tuple | None:
    """The first time of day a folded caption names (dates already blanked): 20:00, 20.30, 20h, u 20 časova."""
    best = None
    for m in re.finditer(r"(?<![\d.:/,])([01]?\d|2[0-3])\s*[:.]\s*([0-5]\d)(?![\d.,])(?!\s*(?:km\b|kn\b|eur|€|%))", f):
        if int(m.group(1)) >= 8:
            best = (m.start(), int(m.group(1)), int(m.group(2)))
            break
    for m in re.finditer(r"(?<![\d.:/,])([01]?\d|2[0-3])\s*(?:h\b|cas\w*|sat\w*)", f):
        if int(m.group(1)) >= 8:
            if best is None or m.start() < best[0]:
                best = (m.start(), int(m.group(1)), 0)
            break
    return best[1:] if best else None


def _ig_relative(f: str, posted: dt.date) -> dt.date | None:
    """"Večeras", "sutra" or a weekday, counted from the day of the post."""
    if re.search(r"\b(veceras|danas|tonight|today)\b", f):
        return posted
    if re.search(r"\bprekosutra\b", f):
        return posted + dt.timedelta(days=2)
    if re.search(r"\b(sutra|tomorrow)\b", f):
        return posted + dt.timedelta(days=1)
    m = re.search(r"\b" + _IG_WEEKDAY + r"\b", f)
    if m:
        wd = {"pon": 0, "uto": 1, "sri": 2, "sre": 2, "cet": 3, "pet": 4, "sub": 5, "ned": 6}[m.group(1)[:3]]
        return posted + dt.timedelta(days=(wd - posted.weekday()) % 7)
    return None


def _ig_title(text: str) -> str | None:
    """A title from a caption's first words: the first part with a quoted name among the first three, else the
    first part. A leading "NAJAVA |", weekday, date or time goes, and so does everything from a later date on;
    a bare "KONCERT" takes the next part with it ("Koncert: Artan Lili")."""
    text = re.sub(r"https?://\S+", " ", _ig_plain(text, "⁣"))
    parts = []
    for line in text.splitlines():
        for part in re.split(r"⁣+|\s*(?:\||//|•|·)\s*", line):
            part = re.sub(r"(?:^|\s)[#@][\w.]+", " ", part)
            part = re.sub(r"\s+", " ", part).strip(" -–—:;,.!*_~")
            if part:
                parts.append(part)

    def tidy(part: str) -> str:
        while True:
            m = _IG_LEAD.match(_flat(part))
            if not m or not m.end():
                break
            part = part[m.end():].lstrip()
        m = _IG_CUT.search(_flat(part))
        if m and _letters(part[:m.start()]) >= 4:
            part = part[:m.start()]
        return part.strip(" -–—:;,.!*_~")

    cands = [tidy(p) for p in parts[:6]]
    pick = next((i for i, c in enumerate(cands[:3]) if re.search(r"[„“”\"«»]", c) and _letters(c) >= 4), None)
    if pick is None:
        pick = next((i for i, c in enumerate(cands) if _letters(c) >= 4), None)
    if pick is None:
        return None
    title = cands[pick]
    if _flat(title).strip(" :") in _IG_LABELS and pick + 1 < len(cands) and _letters(cands[pick + 1]) >= 3:
        title = f"{title.rstrip(' :')}: {cands[pick + 1]}"
    title = smart_case(one_line(title, 90), sentence=True, context=text)
    return (title[:1].upper() + title[1:]) if title else None


def _ig_text(text: str) -> str:
    """The caption for Opis: no emoji, no block of hashtags at the end, at most about 900 characters."""
    text = re.sub(r"(?:\s*[#@][\w.]+)+\s*$", "", _ig_plain(text).strip())
    text = re.sub(r"(?<!\w)#(\w)", r"\1", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > 900:
        text = text[:900].rsplit(" ", 1)[0].rstrip(",.;:–-") + "…"
    return text


def _ig_events(post: dict, acc: dict, name, today: dt.date, horizon: dt.date) -> list:
    """The events one post announces: each coming day it names (a span is one event), at most three; a month's
    programme with more days gives one row with the whole caption. None for an old post, a post without a coming
    day, or a contest, job ad or opening hours."""
    caption = post.get("caption") or ""
    posted = parse_iso(re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", post.get("timestamp") or ""))
    if not caption.strip() or not posted or posted.date() < today - dt.timedelta(days=IG["days_back"]):
        return []
    text = to_latin(caption)
    f = fold(text)
    if _any(_IG_NOT_EVENT, f):
        return []
    dates = _ig_dates(f, posted.date())
    rest = list(f)
    for d in dates:
        a, b = d["span"]
        rest[a:b] = " " * (b - a)
    hm = _ig_time("".join(rest))
    spans = sorted({(d["first"], d["last"]) for d in dates if not d["until"]})
    untils = [d["first"] for d in dates if d["until"]]
    if not spans and untils:
        spans = [(posted.date(), posted.date())]  # "open until 20 January": running since the post
    if not spans and hm:
        day = _ig_relative(f, posted.date())
        spans = [(day, day)] if day else []
    spans = [(a, b) for a, b in spans if b >= today and a <= horizon]
    if len(spans) > 3:
        spans = spans[:1]
    image = post.get("thumbnail_url") if post.get("media_type") == "VIDEO" else post.get("media_url")
    slides = [c.get("thumbnail_url") if c.get("media_type") == "VIDEO" else c.get("media_url")
              for c in (post.get("children") or {}).get("data") or []]
    base = {"title": _ig_title(text) or f"Objava @{acc['user']}", "kind": None,
            "gallery": [s for s in dict.fromkeys(slides) if s and s != image][:5],
            "venue": acc.get("venue") or name or f"@{acc['user']}", "hall": None, "price": price_from_text(text),
            "description": _ig_text(text) or None, "image": image or None, "url": post.get("permalink"),
            "ticket_url": None, "source": "Instagram"}
    events = []
    for first, last in spans:
        if last == first and len(spans) == 1 and untils and max(untils) > first:
            last = max(untils)
        e = dict(base, start=_day_start(first, hm), end=_day_start(last, (23, 59)) if last > first else None,
                 all_day=hm is None)
        e["category"] = categorize(e, acc.get("category") or ("Izložbe" if e["end"] else "Ostalo"))
        if classify(e, "culture")[0] != "excluded":
            events.append(e)
    return events


def _ig_known(e: dict, others: list) -> bool:
    """Is this event on the site or in Prijave already, maybe under another title? The same day (or within a span),
    and the same place with a shared word or the same time, or most title words shared."""
    day = e["start"].date()
    mine = _stems(e["title"]) - _IG_GENERIC - _stems(e.get("venue") or "")
    va = fold(e.get("venue") or "")
    for o in others:
        first, last = o["start"].date(), (o.get("end") or o["start"]).date()
        if not first <= day <= last:
            continue
        theirs = _stems(o.get("title") or "") - _IG_GENERIC - _stems(o.get("venue") or "")
        shared = mine & theirs
        vb = fold(o.get("venue") or "")
        place = bool(va and vb and (va in vb or vb in va))
        same_time = not e.get("all_day") and not o.get("all_day") and e["start"].time() == o["start"].time()
        if (place and (shared or same_time)) or (shared and len(shared) >= 0.6 * min(len(mine), len(theirs))):
            return True
    return False


def _ig_keep_picture(url: str) -> None:
    """Saves a post's picture where build.py looks before downloading (.cache/ig, kept between runs): Instagram's
    picture links stop working after some days, maybe before the event is approved. Pictures older than two
    months go (their events are approved or forgotten by then)."""
    folder = Path(__file__).resolve().parent / ".cache" / "ig"
    old = time.time() - 60 * 86400
    for f in folder.glob("*") if folder.exists() else []:
        if f.stat().st_mtime < old:
            f.unlink()
    path = folder / hashlib.sha1(url.encode()).hexdigest()[:24]
    if path.exists():
        return
    data = _download(url, "image/jpeg,image/png,image/*;q=0.8")
    if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" or data[8:12] == b"WEBP":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _ig_remember(e: dict) -> None:
    """A sent post's other slides, kept (with their pictures) until the event is approved: Prijave has room for one
    picture, and Instagram's links expire. ig_galleries gives them to the approved event."""
    if not e.get("gallery") or not e.get("url"):
        return
    for url in e["gallery"]:
        try:
            _ig_keep_picture(url)
        except Exception:
            pass
    try:
        posts = json.loads(IG_POSTS.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        posts = {}
    posts[e["url"]] = {"gallery": e["gallery"], "sent": dt.date.today().isoformat()}
    IG_POSTS.parent.mkdir(parents=True, exist_ok=True)
    IG_POSTS.write_text(json.dumps(posts), encoding="utf-8")


def ig_galleries(events: list, today: dt.date) -> None:
    """Events approved from the Instagram radar get the other slides of their post (kept by _ig_remember)."""
    try:
        posts = json.loads(IG_POSTS.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return
    for e in events:
        if not e.get("gallery") and e.get("url") in posts:
            e["gallery"] = posts[e["url"]]["gallery"]
    old = (today - dt.timedelta(days=60)).isoformat()
    if any(v.get("sent", "") < old for v in posts.values()):
        IG_POSTS.write_text(json.dumps({u: v for u, v in posts.items() if v.get("sent", "") >= old}), encoding="utf-8")


def instagram_radar(accounts, known: list, pending: list, form_url, asked, today: dt.date, horizon: dt.date,
                    log: list) -> list:
    """The sheet's tab "Instagram": the latest posts of the venues listed there, read through Meta's Business
    Discovery with IG_TOKEN (a Page token of kuda.'s Facebook Page, saved in GitHub's secrets). A post that names a
    coming day and is not on the site, in Prijave or sent before goes to Prijave, like SC Borik's events, and waits
    for "Objavi". `asked`: keys in Prijave or sent before (None: Prijave unread, so nothing is sent).
    Returns the keys sent now."""
    token = os.environ.get("IG_TOKEN", "").strip()
    if not token:
        if accounts:
            log.append("Instagram radar: off (no IG_TOKEN)")
        return []
    if not accounts:
        log.append("Instagram radar: no accounts in the tab Instagram" if accounts is not None
                   else "Instagram radar: skipped (the tab Instagram was not read)")
        return []
    fields, others = list(IG_FIELDS), known + pending
    sent, counts, missing, new, sent_events, broken = [], {}, [], 0, 0, None
    why: set = set()  # the errors of the accounts not read
    for acc in accounts:
        try:
            while True:
                try:
                    data = _ig_account(acc["user"], token, fields[0].format(n=IG["posts"]))
                    break
                except IGError as ex:
                    if not (ex.code == 100 and len(fields) > 1 and "field" in str(ex).lower()):
                        raise
                    fields.pop(0)  # Meta refused one of the extra fields: fewer from now on
        except IGError as ex:
            if ex.token or ex.blocked:
                log.append(f"WARNING: {IG_TOKEN_PROBLEM} ({ex}). "
                           + ("Meta blocked the access: look for an alert on the app's Dashboard at "
                              "developers.facebook.com and for a security check on facebook.com, then make"
                              if ex.blocked else "Make")
                           + " a new Page token in Graph API Explorer and save it as IG_TOKEN in GitHub: "
                           "Settings → Secrets and variables → Actions.")
                return sent
            if ex.stop:
                log.append(f"WARNING: Instagram radar stopped for this run ({ex})")
                break
            missing.append(f"{acc['user']} ({ex})")
            why.add(str(ex))
            continue
        counts[acc["user"]] = 0
        for post in (data.get("media") or {}).get("data") or []:
            for e in _ig_events(post, acc, data.get("name"), today, horizon):
                day = e["start"].date()
                keys = {_event_key(e["title"], day), f"ig:{post.get('id')}|{day.isoformat()}"}
                if (asked is not None and keys & asked) or _ig_known(e, others):
                    continue  # sent before, in Prijave, or on the site under another title
                others.append(e)  # the same event from two accounts goes once
                counts[acc["user"]] += 1
                new += 1
                if not form_url or asked is None or broken is not None:
                    continue
                if e.get("image"):
                    try:
                        _ig_keep_picture(e["image"])
                    except Exception:
                        pass  # no picture saved: build.py tries the link itself
                try:
                    send_to_form(form_url, e)
                except Exception as ex:
                    broken = ex  # the form is down or has changed: next run
                    continue
                _ig_remember(e)
                asked |= keys
                sent += sorted(keys)
                sent_events += 1
    log.append(f"Instagram radar: {len(counts)} of {len(accounts)} accounts read"
               + (f" ({', '.join(f'{u} {n}' for u, n in counts.items())} new)" if counts else "")
               + f" · {new} new events, {sent_events} sent to Prijave")
    same_error = bool(missing) and not counts and len(missing) > 1 and len(why) == 1
    if same_error:  # every account failed the same way: the problem is on Meta's side, not in the account names
        log.append(f"WARNING: {IG_TOKEN_PROBLEM}: every account gave the same error ({next(iter(why))}). Look for "
                   "an alert on the app's Dashboard at developers.facebook.com, then make a new Page token in Graph "
                   "API Explorer and save it as IG_TOKEN in GitHub: Settings → Secrets and variables → Actions.")
    if missing:
        log.append("WARNING: Instagram radar: not read: " + "; ".join(missing)
                   + ("." if same_error else
                      ". Check the name in the tab Instagram; only Business and Creator accounts can be read."))
    if broken is not None:
        log.append(f"WARNING: Instagram radar: events not sent to Prijave ({err(broken)}); next try on the next run")
    elif new and (not form_url or asked is None):
        log.append("Instagram radar: nothing sent (no form link in Upute, or Prijave not read)")
    return sent


def swap_pictures(events: list, swaps: list) -> None:
    """The sheet's "Slike" tab: an event whose title contains the word gets that picture (also over TMDB's)."""
    for e in events:
        title = fold(e["title"])
        for word, picture in swaps:
            if word in title:
                e["image"] = picture
                e.pop("backdrop", None)
                e.pop("image_credit", None)
                break

# ------------------------------------------------------------------ probing sources that are still being added

PROBE: list = []  # (source, page, regex of links on it to save too). Add a new site here before writing its reader.


def probe(log: list) -> None:
    report = []
    for name, url, link_rx in PROBE:
        try:
            body = get(url, "text/html,application/json;q=0.9,*/*;q=0.8")
        except Exception as ex:
            report.append({"source": name, "url": url, "error": err(ex)})
            continue
        report.append({"source": name, "url": url, "file": _raw_path(url).name, "bytes": len(body)})
        if not link_rx:
            continue
        links = []
        for href in re.findall(r"href=[\"']([^\"'#]+)", body.decode("utf-8", "replace"), re.I):
            link = urllib.parse.urljoin(url, html.unescape(href.strip()))
            if re.match(link_rx, link) and link != url and link not in links:
                links.append(link)
        for link in links[:4]:
            try:
                b = get(link, "text/html")
                report.append({"source": name, "url": link, "file": _raw_path(link).name, "bytes": len(b)})
            except Exception as ex:
                report.append({"source": name, "url": link, "error": err(ex)})
    (RAW["dir"] / "probe.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    ok = sum(1 for r in report if "file" in r)
    log.append(f"probe: saved {ok} of {len(report)} pages from new sources")

def best_src(img_tag: str, base: str) -> str | None:
    """A mid-size picture (about 800px wide) from an <img> tag's srcset, else its src."""
    srcset = re.search(r"srcset=[\"']([^\"']+)", img_tag)
    if srcset:
        options = []
        for part in srcset.group(1).split(","):
            bits = part.strip().split()
            if len(bits) == 2 and bits[1].endswith("w") and bits[1][:-1].isdigit():
                options.append((int(bits[1][:-1]), bits[0]))
        if options:
            options.sort()
            wide = [u for w, u in options if w >= 600]
            return urllib.parse.urljoin(base, html.unescape(wide[0] if wide else options[-1][1]))
    src = re.search(r"src=[\"']([^\"']+)", img_tag)
    return urllib.parse.urljoin(base, html.unescape(src.group(1))) if src else None


def _day_start(day: dt.date, hm=None) -> dt.datetime:
    return local(dt.datetime(day.year, day.month, day.day, *(hm or (0, 0))))

# ------------------------------------------------------------------ Gradsko pozorište Jazavac (Modern Events Calendar)

def _split_caps_title(raw: str) -> tuple:
    """'ŠEĆER JE SITAN, OSIM KAD JE KOCKA, komedija N. Pejakovića' -> (caps title, 'komedija N. Pejakovića')."""
    best = (raw, "")
    for m in re.finditer(r",\s+", raw):
        head = raw[:m.start()]
        if head and not any(c.islower() for c in head):
            best = (head, raw[m.end():])
    return best


def _mec_times(base: str, event_id: str, page_url: str) -> tuple:
    """(start, end, None) from the event's iCal export, or (None, None, (h, m)) from its page, or nothing."""
    try:
        text = get(f"{base}/?method=ical&id={event_id}", "text/calendar").decode("utf-8", "replace")
        if "BEGIN:VEVENT" in text:
            ev = parse_ics(text)[0]
            start, all_day = _ics_time(ev.get("DTSTART"))
            if start and not all_day:
                return start, _ics_time(ev.get("DTEND"))[0], None
    except Exception:
        pass
    try:
        page = get(page_url, "text/html").decode("utf-8", "replace")
        block = re.search(r"(?is)mec-single-event-time.{0,800}", page)
        hm = time_from_text(strip_html(block.group(0))) if block else None
        if hm:
            return None, None, hm
    except Exception:
        pass
    return None, None, None


def collect_mec(src: dict, today: dt.date, horizon: dt.date, log: list) -> list:
    url = src["base"] + src["html"][0]
    try:
        page = get(url, "text/html").decode("utf-8", "replace")
    except Exception as ex:
        log.append(f"{src['name']}: {src['html'][0]} failed ({err(ex)})")
        return []
    events, timed = [], 0
    articles = re.findall(r"(?is)<article[^>]*mec-event-article.*?</article>", page)
    if not articles:
        name = re.search(r"(?is)<title[^>]*>(.*?)</title>", page)
        log.append(f"{src['name']}: no shows on the page ({len(page)} characters, title: {one_line(name.group(1)) if name else 'none'})")
    for art in articles:
        label = re.search(r"mec-start-date-label[^>]*>([^<]+)<", art)
        link = re.search(r"(?is)<h4[^>]*mec-event-title[^>]*>\s*<a[^>]*data-event-id=\"(\d+)\"[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>", art)
        day = date_from_text(label.group(1), today) if label else None
        if not (link and day) or day < today or day > horizon:
            continue
        event_id, href = link.group(1), html.unescape(link.group(2))
        title, subtitle = _split_caps_title(one_line(link.group(3)))
        start, end, hm = _mec_times(src["base"], event_id, href) if len(events) < 30 else (None, None, None)
        if hm:
            start = _day_start(day, hm)
        timed += start is not None
        img = re.search(r"<img[^>]+>", art)
        soldout = re.search(r"class=[\"']?soldout[\"']?>([^<]+)<", art)
        events.append({
            "source_id": event_id, "title_original": title, "title": to_latin(title),
            "start": start or _day_start(day), "end": end, "all_day": start is None,
            "hall": None, "price": None, "image": best_src(img.group(0), url) if img else None,
            "url": href, "ticket_url": None, "description": to_latin(subtitle) or None,
            "note": one_line(soldout.group(1)) if soldout else None, "source_categories": [],
        })
    log.append(f"{src['name']}: repertoire page, {len(events)} shows ({timed} with a start time)")
    return events

# ------------------------------------------------------------------ Gigstix (ticket site)

def collect_gigstix(src: dict, today: dt.date, horizon: dt.date, log: list) -> list:
    url = src["base"] + src["html"][0]
    try:
        page = get(url, "text/html").decode("utf-8", "replace")
    except Exception as ex:
        log.append(f"{src['name']}: listing failed ({err(ex)})")
        return []
    events = []
    for card in re.split(r"<div class=\"gt-event-style-1\"", page)[1:]:
        link = re.search(r"(?is)<div class=\"gt-title\">\s*<a href=\"([^\"]+)\"[^>]*>(.*?)</a>", card)
        date_txt = re.search(r"(?is)<div class=\"gt-date\">.*?<span>([^<]+)</span>", card)
        day = date_from_text(date_txt.group(1), today) if date_txt else None
        if not (link and day) or day < today or day > horizon:
            continue
        href, title = html.unescape(link.group(1)), one_line(link.group(2))
        cats = re.search(r"(?is)<div class=\"gt-category\">(.*?)</div>", card)
        info = re.search(r"(?is)<div class=\"gt-text\">(.*?)</div>", card)
        parts = [p.strip() for p in one_line(info.group(1)).split("|")] if info else []
        img = re.search(r"<img[^>]+>", card)
        e = {
            "source_id": href.rstrip("/").rsplit("/", 1)[-1][:60], "title_original": title, "title": to_latin(title),
            "start": _day_start(day), "end": None, "all_day": True,
            "venue": to_latin(parts[2]) if len(parts) >= 3 else None, "hall": None, "price": None,
            "image": best_src(img.group(0), url) if img else None, "url": href, "ticket_url": None,
            "description": None,
            "source_categories": [to_latin(one_line(c)) for c in re.findall(r"<a[^>]*>([^<]+)</a>", cats.group(1))] if cats else [],
        }
        try:
            detail = get(href, "text/html").decode("utf-8", "replace")
            about = re.search(r"(?is)gt-section-title\">\s*O doga\w*\s*</div>\s*<div class=\"gt-content\">(.*?)</div>", detail)
            if about:
                paragraphs = [one_line(p) for p in re.findall(r"(?is)<p[^>]*>(.*?)</p>", about.group(1))]
                hm = time_from_text(" ".join(paragraphs[:2]))
                if hm:
                    e["start"], e["all_day"] = _day_start(day, hm), False
                e["description"] = to_latin(one_line(" ".join(paragraphs[1:] or paragraphs), 280)) or None
            ticket = re.search(r"href=\"(https://bilet\.gigstix\.ba/[^\"]*sectionGroup[^\"]*)\"", detail)
            e["ticket_url"] = ticket.group(1) if ticket else None
        except Exception as ex:
            log.append(f"{src['name']}: event page {href} failed ({err(ex)})")
        events.append(e)
    log.append(f"{src['name']}: listing, {len(events)} events in Banja Luka")
    return events

# ------------------------------------------------------------------ Cinestar (films with showtimes)

def collect_cinestar(src: dict, today: dt.date, horizon: dt.date, log: list) -> list:
    url = src["base"] + src["html"][0]
    try:
        page = get(url, "text/html").decode("utf-8", "replace")
    except Exception as ex:
        log.append(f"{src['name']}: programme failed ({err(ex)})")
        return []
    events, films = [], 0
    for block in re.split(r"<div class=\"movie-item", page)[1:]:
        link = re.search(r"(?is)<a href=\"([^\"]+)\">\s*<h2>(.*?)</h2>", block)
        if not link:
            continue
        films += 1
        href = html.unescape(link.group(1))
        # badges such as "Pretprodaja" or "Ponosni na domaći film" sit inside the title as <span class='filmlabel'>
        labels = [one_line(x) for x in re.findall(r"(?is)filmlabel[^>]*>(.*?)</span>", link.group(2))]
        title = one_line(re.sub(r"(?is)<span[^>]*filmlabel.*?</span>", " ", link.group(2)))
        label_text = {"pretprodaja": "Ulaznice u pretprodaji", "ponosni na domaci film": "Domaći film"}
        genre_m = re.search(r"data-genre=\"([^\"]*)\"", block)
        genre = genre_m.group(1).split("/")[0].strip() if genre_m else ""
        poster = re.search(r"(?is)class=\"poster-wrapper\">\s*<img[^>]+src=\"([^\"]+)\"", block)
        duration = re.search(r"class=\"duration\">\s*([^<]+?)\s*<", block)
        desc = re.search(r"(?is)</div>\s*<p>(.*?)</p>", block)
        film_id = (re.search(r"/(\d+)/?$", href) or re.search(r"(\d+)", href) or re.search(r"(.+)", title)).group(1)
        kind = fold(genre)
        base_event = {
            "title_original": title, "title": to_latin(title), "end": None, "all_day": False, "price": None,
            "image": urllib.parse.urljoin(url, html.unescape(poster.group(1))) if poster else None,
            "url": href, "description": to_latin(one_line(desc.group(1), 280)) if desc else None,
            "genre": to_latin(genre) or None, "duration": one_line(duration.group(1)) if duration else None,
            "category": {"opera": "Muzika", "balet": "Pozorište"}.get(kind, "Kino"),
            "note": " · ".join(label_text.get(fold(x), x) for x in labels) or None,
            "source_categories": [genre] if genre else [],
        }
        for day_html in re.split(r"<div class=\"day-wrapper\">", block)[1:]:
            label = re.search(r"<div class=\"day\">([^<]+)</div>", day_html)
            day = date_from_text(label.group(1), today) if label else None
            if not day or day < today or day > horizon:
                continue
            shows = []
            for perf_href, inner in re.findall(r"(?is)<a href=\"([^\"]+)\" class=\"perf\"[^>]*>(.*?)</a>", day_html):
                t = re.search(r"class=\"time\">\s*([^<]+?)\s*<", inner)
                hm = time_from_text(t.group(1)) if t else None
                if not hm:
                    continue
                hall = re.search(r"class=\"venue\">\s*([^<]+?)\s*<", inner)
                fmt = re.search(r"class=\"format\"[^>]*>\s*([^<]+?)\s*<", inner)
                shows.append({"time": f"{hm[0]:02d}:{hm[1]:02d}", "hall": hall.group(1) if hall else None,
                              "format": fmt.group(1) if fmt else None, "ticket": html.unescape(perf_href)})
            if not shows:
                continue
            shows.sort(key=lambda s: s["time"])
            if kind in ("opera", "balet"):  # opera and ballet broadcasts are one-off events
                for s in shows:
                    hm = tuple(map(int, s["time"].split(":")))
                    events.append(dict(base_event, source_id=f"{film_id}-{day:%Y%m%d}-{hm[0]:02d}{hm[1]:02d}",
                                       start=_day_start(day, hm), hall=s["hall"], ticket_url=s["ticket"]))
            else:
                hm = tuple(map(int, shows[0]["time"].split(":")))
                events.append(dict(base_event, source_id=f"{film_id}-{day:%Y%m%d}", kind="kino", showtimes=shows,
                                   start=_day_start(day, hm), hall=None, ticket_url=None))
    log.append(f"{src['name']}: programme, {films} films, {len(events)} film-days")
    return events


def load_rules(path: Path) -> tuple:
    """rules.json: words in titles. "keep" and "drop" override the automatic culture filter; "highlight" pins an
    event to "Ne propusti" on the page (and makes it Preporuka dana on its day). "titles" lists titles written the way
    they should look, for names that sentence case gets wrong ("Kroz život sa Veljom")."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], [], [], {}, {}
    except ValueError as ex:
        print(f"rules.json is not valid JSON, ignoring it ({ex})")
        return [], [], [], {}, {}
    words = lambda name: [fold(x) for x in data.get(name, []) if x]
    titles = {title_key(t): t.strip() for t in data.get("titles", []) if isinstance(t, str) and t.strip()}
    return words("keep"), words("drop"), words("highlight"), titles, data.get("bodovi") or {}

# ------------------------------------------------------------------ plain HTML tables (SC Borik)

class _TableParser(HTMLParser):
    """Text of every cell of every top-level <table>."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables: list = []
        self._depth, self._table, self._row, self._cell = 0, None, None, None

    def _end_cell(self):
        if self._cell is not None and self._row is not None:
            self._row.append(re.sub(r"\s+", " ", "".join(self._cell)).strip())
        self._cell = None

    def _end_row(self):
        self._end_cell()
        if self._row is not None and self._table is not None and any(self._row):
            self._table.append(self._row)
        self._row = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._depth += 1
            if self._depth == 1:
                self._table = []
            return
        if self._depth != 1:
            return
        if tag == "tr":
            self._end_row()
            self._row = []
        elif tag in ("td", "th"):
            self._end_cell()
            if self._row is None:
                self._row = []
            self._cell = []
        elif tag in ("br", "p", "div", "li") and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag):
        if tag == "table":
            if self._depth == 1:
                self._end_row()
                if self._table:
                    self.tables.append(self._table)
                self._table = None
            self._depth = max(0, self._depth - 1)
        elif self._depth == 1 and tag in ("td", "th"):
            self._end_cell()
        elif self._depth == 1 and tag == "tr":
            self._end_row()

    def handle_data(self, data):
        if self._cell is not None and self._depth == 1:
            self._cell.append(data)


_HEADER_WORDS = {
    "date": ("datum", "dan"),
    "time": ("vrijeme", "vreme", "sat", "pocetak", "termin"),
    "venue": ("objekat", "objekt", "sala", "mjesto", "mesto", "lokacija", "dvorana", "teren"),
    "org": ("takmicenje", "organizator", "liga", "kategorija", "uzrast"),
    "title": ("opis", "dogadjaj", "dogadaj", "utakmica", "naziv", "sadrzaj", "program", "manifestacija", "susret", "aktivnost"),
}


def _header_map(row: list) -> dict:
    found = {}
    for idx, cell in enumerate(row):
        words = fold(cell).replace("/", " ").split()
        for field, keys in _HEADER_WORDS.items():
            if field not in found and any(w.startswith(k) for w in words for k in keys):
                found[field] = idx
                break
    return found if len(found) >= 2 and "date" in found else {}


def events_from_tables(page: str, page_url: str, today: dt.date) -> list:
    parser = _TableParser()
    parser.feed(page)
    events = []
    for table in parser.tables:
        cols, current_date = {}, None
        for row in table:
            if not cols:
                cols = _header_map(row)
                if cols:
                    continue
            if cols:
                def cell(field, row=row):
                    i = cols.get(field)
                    return row[i] if i is not None and i < len(row) else ""

                date_txt, time_txt, venue_txt, title_txt, org_txt = (cell(f) for f in ("date", "time", "venue", "title", "org"))
                if not title_txt:
                    rest = [c for i, c in enumerate(row) if i not in cols.values() and c]
                    title_txt = max(rest, key=len) if rest else ""
            else:  # no header row: guess columns from their content
                date_txt = next((c for c in row if date_from_text(c, today)), "")
                time_txt = next((c for c in row if c != date_txt and time_from_text(c)), "")
                rest = [c for c in row if c and c not in (date_txt, time_txt)]
                title_txt = max(rest, key=len) if rest else ""
                venue_txt = next((c for c in rest if c != title_txt and len(c) <= 30), "")
                org_txt = ""
            day = date_from_text(date_txt, today) if date_txt else None
            if day:
                current_date = day
            if not title_txt:
                continue  # a date-only row that heads the rows below it
            day = day or current_date
            if not day:
                continue
            hm = time_from_text(time_txt) if time_txt else time_from_text(date_txt)
            title = one_line(title_txt)
            events.append({
                "source_id": None, "title_original": title, "title": to_latin(title),
                "start": local(dt.datetime(day.year, day.month, day.day, *(hm or (0, 0)))),
                "end": None, "all_day": hm is None,
                "hall": to_latin(venue_txt) or None, "price": None, "image": None,
                "url": page_url, "ticket_url": None, "description": None,
                "organizer": smart_case(to_latin(org_txt)) or None, "source_categories": [],
            })
    return events


def collect_table(src: dict, today: dt.date, log: list) -> list:
    for path in src["html"]:
        url = src["base"] + path
        try:
            page = get(url, "text/html").decode("utf-8", "replace")
        except Exception as ex:
            log.append(f"{src['name']}: {path} failed ({err(ex)})")
            continue
        events = events_from_tables(page, url, today)
        log.append(f"{src['name']}: table on {path}, {len(events)} rows with a date")
        return events
    return []

# ------------------------------------------------------------------ culture filter

SPORT = [r"\bliga\b", r"\bligi\b", r"\bligu\b", r"superlig", r"premijer\s*lig", r"utakmic", r"\bkup\b", r"\bkupa\b",
         r"turnir", r"prvenstv", r"takmicenj", r"rukomet", r"kosark", r"fudbal", r"futsal", r"odbojk", r"karate",
         r"dzudo", r"\bjudo\b", r"tekvondo", r"taekwondo", r"kik\s*-?\s*boks", r"kickbox", r"\bboks", r"\bmma\b",
         r"plivan", r"kuglan", r"atletik", r"gimnastik", r"\bsah\b", r"\bsaha\b", r"tenis", r"hokej", r"memorijal",
         r"sportsk\w*\s+(dan|takmi|igre|igara|manifest|susret|kamp|skol)", r"trening", r"rekreativ", r"maraton", r"\bvs\.?\b", r"\b(kk|rk|fk|zrk|zok|zkk)\s",
         r"seniori", r"juniori", r"kadeti", r"pioniri", r"veterani", r"klizanj", r"biciklis", r"streljast",
         r"rvanj", r"badminton", r"olimpijad"]

FOLK = [r"narodn\w*\s+(muzik|pjesm|pesm|kol[ao]?\b|veselj|zabav|orkest|pjevac|pevac)", r"narodnjac",
        r"turbo\s*-?\s*folk", r"\bfolk\b", r"kafansk"]

# Well-known folk / pop-folk performers. Extend this list as you go.
FOLK_ARTISTS = [r"seka aleksic", r"\bceca\b", r"aca lukas", r"halid beslic", r"mile kitic", r"sasa matic",
                r"dragana mirkovic", r"lepa brena", r"aco pejovic", r"dara bubamara", r"indira radic",
                r"jelena karleusa", r"milica pavlovic", r"aleksandra prijovic", r"ana bekuta", r"mitar miric",
                r"haris dzinovic", r"boban rajovic", r"dejan matic", r"zorica brunclik", r"sinan sakic",
                r"saban saulic", r"semsa suljakovic", r"hanka paldum", r"dzej ramadanovski", r"tropico band",
                r"vesna zmijanac", r"mira skoric", r"kemal malovcic"]

REVIEW = [r"folklor", r"\bkud\b", r"izvorn", r"sevdah", r"\betno\b", r"ethno", r"starogradsk", r"tamburas", r"gusl",
          r"\bkolo\b"]

STRONG_CULTURE = [r"\bhor\b", r"\bhora\b", r"horsk", r"orkest", r"filharmon", r"simfon", r"balet", r"\bopera\b",
                  r"\bopere\b", r"mjuzikl", r"predstav", r"pozorist", r"teatar", r"izlozb", r"\bfilm", r"\bkino",
                  r"recital", r"jazz", r"dzez", r"\brok\b", r"rock", r"klasicn", r"kamern", r"pijanist", r"klavir",
                  r"smotra", r"kabare", r"stand\s*-?\s*up", r"stend\s*-?\s*ap", r"knjig", r"promocij", r"tribin", r"predavanj", r"sonat"]

GENERIC_SHOW = [r"koncer", r"nastup", r"spektakl", r"turneja", r"festival", r"show\b"]

CATEGORY_RULES = [
    ("Za djecu", [r"za djecu", r"za decu", r"djecj", r"djecij", r"decij", r"lutkar", r"bajk", r"malisan"]),
    ("Film", [r"\bfilm", r"\bkino", r"projekcij"]),
    ("Izložbe", [r"izlozb", r"postavk", r"vernisaz"]),
    ("Razgovori", [r"promocij", r"knjig", r"tribin", r"predavanj", r"razgovor", r"poezij", r"knjizevn",
                   r"okrugli sto", r"panel"]),
    ("Muzika", [r"koncer", r"jazz", r"dzez", r"filharmon", r"orkest", r"\bhor\b", r"horsk", r"recital", r"gudack",
                r"kvartet", r"\btrio\b", r"\bbend", r"simfon", r"\bopera\b", r"pijanist", r"gitar"]),
    ("Pozorište", [r"predstav", r"premijer", r"\bdram", r"komedij", r"monodram", r"teatar", r"pozorist", r"balet",
                   r"mjuzikl", r"repriz", r"stand\s*-?\s*up", r"stend\s*-?\s*ap", r"kabare"]),
]


def _any(patterns: list, text: str) -> bool:
    return any(re.search(p, text) for p in patterns)


def classify(e: dict, trust: str) -> tuple:
    """Returns ('kept' | 'review' | 'excluded', reason)."""
    parts = [e.get("title_original") or "", e.get("title") or "", " ".join(e.get("source_categories") or [])]
    if trust != "culture":  # for mixed venues the organiser/league column says a lot
        parts += [e.get("organizer") or "", e.get("description") or ""]
    text = fold(" ".join(parts))
    if _any(SPORT, text):
        return "excluded", "sport"
    if _any(FOLK, text) or _any(FOLK_ARTISTS, text):
        return "excluded", "folk music"
    if _any(REVIEW, text):
        return "review", "folklore or traditional music: your call"
    if trust == "culture" or _any(STRONG_CULTURE, text):
        return "kept", ""
    if _any(GENERIC_SHOW, text):
        return "review", "show at a sports venue with no clear genre"
    return "excluded", "not culture"


KIDS_STAGES = [r"\bjuhu\b", r"djecij\w* scen", r"decij\w* scen", r"lutkarsk\w* scen"]  # e.g. Jazavac's Dječija JUHU scena


def categorize(e: dict, default: str) -> str:
    """A children's stage first, then the title, then the site's own categories; the description only when the venue
    has no default."""
    if _any(KIDS_STAGES, fold(" ".join([e.get("hall") or "", e.get("description") or "", e.get("url") or ""]))):
        return "Za djecu"
    passes = [fold(f"{e.get('title_original') or ''} {e.get('title') or ''}"),
              fold(" ".join(e.get("source_categories") or []))]
    if default == "Ostalo":
        passes.append(fold(e.get("description") or ""))
    for text in passes:
        for name, patterns in CATEGORY_RULES:
            if _any(patterns, text):
                return name
    return default

# ------------------------------------------------------------------ output

FIELDS = ["id", "kind", "title", "film", "title_original", "category", "start", "end", "all_day", "venue", "hall", "price", "age",
          "organizer", "genre", "duration", "showtimes", "note", "promo", "image", "backdrop", "image_credit", "url", "ticket_url",
          "description", "source", "also_listed_at", "highlight", "score", "reason", "gallery", "premiere"]


def make_id(key: str, e: dict) -> str:
    if e.get("source_id"):
        return f"{key}-{e['source_id']}"
    basis = f"{e.get('title')}|{e['start'].isoformat()}|{e.get('hall') or ''}"
    return f"{key}-" + hashlib.sha1(basis.encode()).hexdigest()[:10]


SCORE_DEFAULTS = {
    "istaknuto": 100, "posebno": 5, "slika": 3, "jedino_izvodjenje": 2, "cesta_repriza": -1, "rasprodato": -3,
    "posebno_rijeci": ["premijer", "gostovanj", "gostuje", "festival", "otvaranje", "jubilej", "jubilarn"],
    "kuce": {"Narodno pozorište": 3, "Banski dvor": 3, "Jazavac": 2, "Muzej savremene umjetnosti": 2, "Dječije pozorište": 1},
    "ostala_mjesta": 1, "za_djecu_vikendom_prije_podne": 2,
}


def score_events(events: list, points: dict) -> None:
    """Points for Preporuka dana and Ne propusti (rules.json "bodovi"): something special (a premiere, a guest show,
    a festival, an opening) counts most, a good picture and a one-off date next, the house only a little. Istakni in
    the sheet and the "highlight" words always win. The page breaks ties: evening (18-21h) first, then earlier."""
    cfg = {**SCORE_DEFAULTS, **{k: v for k, v in (points or {}).items() if not k.startswith("_")}}
    num = lambda key: float(cfg.get(key) or 0)
    special = [fold(w) for w in cfg.get("posebno_rijeci") or [] if w]
    houses = [(fold(k), float(v)) for k, v in (cfg.get("kuce") or {}).items() if not k.startswith("_")]
    dates: dict = {}
    for e in events:
        dates.setdefault((fold(e["title"]), e.get("venue")), set()).add(e["start"].date())
    for e in events:
        if e.get("kind") == "kino":
            continue  # films have their own row
        start, end = e["start"], e.get("end")
        text = fold(" ".join([e["title"], e.get("note") or "", (e.get("description") or "")[:80]]))
        opening = bool(end) and end - start > dt.timedelta(days=1) and not e.get("all_day")
        n = len(dates[(fold(e["title"]), e.get("venue"))])
        house = next((v for k, v in houses if k in fold(e.get("venue") or "")), num("ostala_mjesta"))
        if e.get("category") == "Za djecu" and start.weekday() >= 5 and start.hour < 14 and not e.get("all_day"):
            house = max(house, num("za_djecu_vikendom_prije_podne"))
        score = (num("istaknuto") if e.get("highlight") else 0) + house \
            + (num("posebno") if opening or any(w in text for w in special) else 0) \
            + (num("slika") if e.get("image") else 0) \
            + (num("jedino_izvodjenje") if n == 1 else num("cesta_repriza") if n >= 3 else 0) \
            + (num("rasprodato") if "rasprodat" in fold(e.get("note") or "") else 0)
        e["score"] = int(score) if score == int(score) else round(score, 1)


def _stems(title: str) -> set:
    """A title's words cut to five letters, so that "salon" and "salona" count as one word."""
    return {w[:5] for w in re.findall(r"[a-z0-9]+", fold(title)) if len(w) > 2}


def _same_event(a: dict, b: dict) -> bool:
    """One event from two sources under slightly different titles, e.g. the sheet's and the venue's own:
    the same day, time and place, and the shorter title's words (nearly) all in the longer one."""
    if a["source"] == b["source"] or a["start"].date() != b["start"].date():
        return False
    if not (a.get("all_day") or b.get("all_day") or a["start"].time() == b["start"].time()):
        return False
    va, vb = fold(a.get("venue") or ""), fold(b.get("venue") or "")
    if not va or not vb or (va not in vb and vb not in va):
        return False
    sa, sb = _stems(a["title"]), _stems(b["title"])
    small = min(len(sa), len(sb))
    return small >= 2 and len(sa & sb) >= 0.8 * small


def dedupe(events: list) -> list:
    seen, out = {}, []
    for e in events:
        key = (re.sub(r"[^a-z0-9]+", " ", fold(e["title"])).strip(), e["start"].date().isoformat(),
               e.get("venue") if e.get("kind") == "kino" else "")  # a film at two cinemas stays two events
        first = seen.get(key) or next((f for f in out if _same_event(f, e)), None)
        if first is None:
            seen[key] = e
            out.append(e)
            continue
        seen.setdefault(key, first)
        if first.get("all_day") and not e.get("all_day"):  # e.g. Jazavac lists the date, Borik the time
            first["start"], first["end"], first["all_day"] = e["start"], first.get("end") or e.get("end"), False
        for k, v in e.items():  # fill gaps in the first copy
            if k == "end" and v and v <= first["start"]:
                continue  # another site's end before this start ("until 00:00") would hide the event as over
            if first.get(k) in (None, "", []) and v not in (None, "", []):
                first[k] = v
        if e["source"] != first["source"]:
            first.setdefault("also_listed_at", []).append(e["source"])
    return out


def serialize(e: dict) -> dict:
    out = {}
    for k in FIELDS:
        v = e.get(k)
        if isinstance(v, dt.datetime):
            v = v.isoformat()
        if k == "title_original" and not re.search(r"[Ѐ-ӿ]", v or ""):
            continue  # keep the original title only when it was in Cyrillic
        if v is None or v == "" or v == []:
            continue
        out[k] = v
    return out


def when(e: dict) -> str:
    return e["start"].strftime("%d.%m.") if e.get("all_day") else e["start"].strftime("%d.%m. %H:%M")


def _last_run(path: Path, today: dt.date) -> dict:
    """The events published by the last run, by source, so a source whose site can't be read today keeps them."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {"when": "", "events": {}}
    by_source: dict = {}
    for e in data.get("events", []):
        try:
            e["start"] = dt.datetime.fromisoformat(e["start"])
            e["end"] = dt.datetime.fromisoformat(e["end"]) if e.get("end") else None
        except (KeyError, TypeError, ValueError):
            continue
        if (e["end"] or e["start"]).date() >= today:
            by_source.setdefault(e.get("source"), []).append(e)
    return {"when": (data.get("generated_at") or "")[:10], "events": by_source, "form": data.get("form")}


def main() -> int:
    ap = argparse.ArgumentParser(description="Collect culture events in Banja Luka.")
    ap.add_argument("--days", type=int, default=90, help="how many days ahead (default 90)")
    ap.add_argument("--only", choices=[s["key"] for s in SOURCES], help="run one source")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "data"), help="output folder")
    ap.add_argument("--offline", action="store_true", help="re-run on the pages saved by the last online run")
    ap.add_argument("--probe", action="store_true", help="also save pages of sources that are still being added")
    ap.add_argument("--today", help=argparse.SUPPRESS)  # YYYY-MM-DD, for testing
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    RAW["dir"], RAW["offline"] = out / "raw", args.offline
    index_file = out / "raw" / "index.json"
    now = dt.datetime.now(TZ) if TZ else dt.datetime.now()
    today = now.date()
    if args.offline and index_file.exists():  # use the same dates as the saved run, so the saved pages match
        saved = json.loads(index_file.read_text(encoding="utf-8"))
        today, args.days = dt.date.fromisoformat(saved["today"]), saved.get("days", args.days)
    if args.today:
        today = dt.date.fromisoformat(args.today)
    horizon = today + dt.timedelta(days=args.days)
    log: list = []
    kept, review, excluded = [], [], []
    fetched = 0
    keep_rules, drop_rules, highlight_rules, title_fixes, points = load_rules(Path(__file__).resolve().parent / "rules.json")
    previous = {"when": "", "events": {}} if args.offline else _last_run(out / "events.json", today)

    for src in SOURCES:
        if args.only and src["key"] != args.only:
            continue
        kind = src["kind"]
        if kind == "tec":
            raw = collect_tec(src, args.days, today, log)
        elif kind == "table":
            raw = collect_table(src, today, log)
        elif kind == "mec":
            raw = collect_mec(src, today, horizon, log)
        elif kind == "gigstix":
            raw = collect_gigstix(src, today, horizon, log)
        elif kind == "cinestar":
            raw = collect_cinestar(src, today, horizon, log)
        elif kind == "djecije":
            raw = collect_djecije(src, today, horizon, log)
        else:
            raw = []
        fetched += len(raw)
        carried = [] if raw else previous["events"].get(src["name"], [])
        if carried:  # the site couldn't be read today: keep what the last run found, rather than show nothing
            kept.extend(carried)
            log.append(f"WARNING: {src['name']} gave 0 events; kept {len(carried)} from the run of {previous['when']}.")
        elif not raw:
            log.append(f"WARNING: {src['name']} gave 0 events. The site may have changed.")
        for e in raw:
            if not e.get("start") or not e.get("title"):
                continue
            last_day = (e.get("end") or e["start"]).date()
            if e["start"].date() > horizon or last_day < today:
                continue
            e["source"] = src["name"]
            if not e.get("venue"):
                e["venue"] = src["venue"]
            e["id"] = make_id(src["key"], e)
            e["category"] = e.get("category") or categorize(e, src["default_category"])
            title = re.sub(r"(?i)^\s*predstav[ae]\s*:\s*", "", e["title"]).strip()
            e["title"] = smart_case(title, sentence=True, context=e.get("description") or "") or e["title"]
            e["title"] = title_fixes.get(title_key(e["title"]), e["title"])  # rules.json "titles"
            e["hall"] = clean_hall(e.get("hall"), src.get("aliases", []))
            venue_by_hall, hall = src.get("hall_venues", {}), fold(e.get("hall") or "")
            if hall in venue_by_hall:
                owners, organizer = src.get("hall_owners", {}).get(hall, {}), fold(e.get("organizer") or "")
                e["venue"] = next((v for word, v in owners.items() if word in organizer), venue_by_hall[hall])
                e["hall"] = None
            if e.get("kind") == "kino":
                verdict, reason = "kept", ""
            else:
                verdict, reason = classify(e, src["trust"])
                words = fold(f"{e.get('title_original') or ''} {e['title']}")
                if any(k in words for k in drop_rules):
                    verdict, reason = "excluded", "removed in rules.json"
                elif any(k in words for k in keep_rules):
                    verdict, reason = "kept", ""
                if any(k in words for k in highlight_rules):
                    e["highlight"] = True
            e["reason"] = reason or None
            {"kept": kept, "review": review, "excluded": excluded}[verdict].append(e)

    # one show, one category: when one date of a show is for children (at the Juhu scena), so are its other dates
    kids = {(e["source"], fold(e["title"])) for e in kept if e.get("category") == "Za djecu"}
    for e in kept:
        if (e["source"], fold(e["title"])) in kids:
            e["category"] = "Za djecu"
    sheet_events, swaps, form_url, hides, prijave, extras = (([], [], None, [], None, {}) if args.only or args.offline
                                                             else from_sheet(today, horizon, log))
    kept[:0] = sheet_events  # first, so a correction in the sheet wins over the same event from the venue
    asked = set(_previous_meta(out / "events.json").get("asked") or [])  # sent to Prijave by earlier runs
    kept, held, gone, sent = hold_for_approval(kept, sheet_events, None if prijave is None else prijave | asked,
                                               form_url, log, submit=not (args.only or args.offline))
    review += held
    excluded += gone
    asked |= set(sent) | (prijave or set())
    if not (args.only or args.offline):  # the venues' Instagram posts that name a coming day go to Prijave too
        asked |= set(instagram_radar(extras.get("instagram"), kept + review, extras.get("pending") or [], form_url,
                                     None if prijave is None else asked, today, horizon, log))
    # Cineplexx Palas from the sheet's tab "Palas"; if the tab can't be read, the last run's films stay
    palas = extras.get("palas")
    if palas is None and not (args.only or args.offline):
        palas = previous["events"].get(PALAS["name"], [])
        if palas:
            log.append(f"WARNING: Sheet Palas not read; kept {len(palas)} film-days from the run of {previous['when']}.")
    else:
        palas = palas_events(palas or [], kept, title_fixes)
    kept += palas
    kept += announced_premieres(extras.get("uskoro") or [], kept, title_fixes)  # on their first day, until times are out
    for e in kept:
        if e.get("kind") == "kino":
            e["film"] = film_title(e["title"])  # one card a film, whichever cinema and screening
    for src in SOURCES:
        if src.get("enrich_images") and not (args.only and src["key"] != args.only):
            enrich_images(src, kept + review, log)
    if not args.offline and not (args.only and args.only != "np"):
        np_galleries(next(s for s in SOURCES if s["key"] == "np"), kept, log, today)
    film_pictures(kept, log, args.offline)
    share_film_pictures(kept)
    ig_galleries(kept, today)
    films_seen = _previous_meta(out / "events.json").get("films")
    if not (args.only or args.offline):
        films_seen = mark_premieres(kept, films_seen, today)
        named = sorted({f"{e.get('film') or e['title']} ({e['premiere']}, {e['start']:%d.%m.})" for e in kept if e.get("premiere")})
        log.append("Premieres: " + (", ".join(named) if named else "none coming"))
    swap_pictures(kept, swaps)
    if args.probe and not args.offline:
        probe(log)

    kept = sorted(dedupe(kept), key=lambda e: e["start"])
    backwards = [e for e in kept if e.get("end") and e["end"] <= e["start"]]
    for e in backwards:  # an end before the start would make the page treat the event as already over
        e["end"] = None
    if backwards:
        log.append(f"Events: {len(backwards)} had an end before the start; the end was dropped "
                   f"({', '.join(sorted({e['source'] for e in backwards}))})")
    kept = hide_events(kept, excluded, hides, log)  # the sheet's tab "Sakrij"
    promos = apply_promos(kept, extras.get("promos") or [], today, log)  # the sheet's tab "Akcije"
    score_events(kept, points)
    review.sort(key=lambda e: e["start"])
    excluded.sort(key=lambda e: e["start"])

    if not args.offline:
        index_file.parent.mkdir(parents=True, exist_ok=True)
        index_file.write_text(json.dumps({"today": today.isoformat(), "days": args.days}), encoding="utf-8")
    problems = [line for line in log if line.startswith("WARNING")
                or (line.startswith("Sheet") and re.search(r"skipped|failed|not used|could not", line))]
    meta = {"generated_at": now.isoformat(timespec="seconds"), "timezone": "Europe/Sarajevo",
            "days_ahead": args.days, "offline_rerun": args.offline, "log": log, "problems": problems,
            "form": form_url or _last_run(out / "events.json", today).get("form"),  # kudaugrad.com/dodaj
            "asked": sorted(k for k in asked if k.rsplit("|", 1)[-1] >= (today - dt.timedelta(days=180)).isoformat()),
            "promos": promos, "carousel": extras.get("carousel") or [],  # for the Instagram carousels (build.py)
            "films": films_seen}  # each film's first day, for premieres (mark_premieres)
    for name, items in (("events", kept), ("review", review), ("excluded", excluded)):
        payload = dict(meta, count=len(items), events=[serialize(e) for e in items])
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        (out / f"{name}.json").write_text(text, encoding="utf-8")
        if name == "events":  # the page loads this copy; a .js file works even when index.html is opened from disk
            (out / "events.js").write_text(f"window.KUDA_DATA = {text};\n", encoding="utf-8")

    reasons: dict = {}
    for e in excluded:
        reasons[e["reason"]] = reasons.get(e["reason"], 0) + 1
    print(f"kuda. collector v0.5 · {now:%d.%m.%Y %H:%M}" + (" · offline re-run" if args.offline else ""))
    for line in log:
        print("  " + line)
    print(f"\nKept {len(kept)} · to review {len(review)} · excluded {len(excluded)}"
          + (" (" + ", ".join(f"{k} {v}" for k, v in sorted(reasons.items())) + ")" if reasons else ""))
    for label, items in (("Kept", kept), ("To review", review), ("Excluded", excluded)):
        if items:
            print(f"\n{label}:")
            for e in items[:60]:
                extra = f"  [{e['reason']}]" if label != "Kept" and e.get("reason") else f"  [{e['category']}]"
                hall = f" · {e['hall']}" if e.get("hall") else ""
                print(f"  {when(e):<12} {e['title']} — {e['source']}{hall}{extra}")
    print(f"\nSaved to {out}/events.json, events.js, review.json, excluded.json")
    return 0 if fetched else 1


if __name__ == "__main__":
    sys.exit(main())
