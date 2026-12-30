#!/usr/bin/env python3
"""
kuda. — builds the website folder (_site) from data/events.json.

    python3 build.py

Writes _site/ with:
  index.html + data/events.js   the homepage (events now carry their page and picture paths)
  e/<event>/index.html          one page per event, with link previews and Google event data
  e/<event>/kalendar.ics        "add to calendar" file for that event
  img/                          pictures resized for the site; posters keep their whole design
  og.png, favicon-32.png, apple-touch-icon.png   share image and icons
  manifest.webmanifest, sw.js, icon-*.png        the site as a phone app: home-screen icon, opens offline
  mapa/                         the illustrated city map, copied from mapa/ (it reads data/events.json)
  frida/                        a test page, copied from frida/ when it is there (not linked, not in the sitemap)
  sitemap.xml, robots.txt, 404.html

Runs on GitHub every morning after collect.py. Pictures need Pillow (pip install pillow) and the
share image and icons need Google Chrome; without them the pages still build, using the venues'
original pictures. images.json lets you swap in better pictures (see the file).
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import html
import io
import json
import math
import os
import re
import shutil
import subprocess
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

SITE_URL = "https://kudaugrad.com"
CONTACT = "info@kudaugrad.com"  # corrections, questions, posters
TAGLINE = "Pozorište, koncerti, film, izložbe i razgovori u Banjaluci, svaki dan na jednom mjestu."
ROOT = Path(__file__).resolve().parent
OUT = ROOT / "_site"
CACHE = ROOT / ".cache"  # downloaded and resized pictures, kept between runs
UA = "kuda-build/0.1 (Banja Luka culture listings; kudaugrad.com)"
FONTS = ("https://fonts.googleapis.com/css2?family=Commissioner:wght@600..800"
         "&family=Inter:wght@400;500;600;700&display=swap")

try:
    from PIL import Image, ImageChops, ImageFilter, ImageOps
except ImportError:
    Image = None

DAYS = ["ponedjeljak", "utorak", "srijeda", "četvrtak", "petak", "subota", "nedjelja"]
MONTHS = ["januar", "februar", "mart", "april", "maj", "jun", "jul", "avgust", "septembar", "oktobar", "novembar",
          "decembar"]
SHORT_VENUE = {"Narodno pozorište Republike Srpske": "Narodno pozorište RS", "Banski dvor Kulturni centar": "Banski dvor"}
CINEMA = {"Cinestar Delta Planet": "Cinestar", "Cineplexx Palas": "Palas"}  # short names on the film cards
SCHEMA_TYPE = {"Pozorište": "TheaterEvent", "Muzika": "MusicEvent", "Film": "ScreeningEvent", "Kino": "ScreeningEvent",
               "Izložbe": "ExhibitionEvent", "Za djecu": "ChildrensEvent", "Razgovori": "EducationEvent"}

# ------------------------------------------------------------------ small helpers


def esc(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


def fold(s) -> str:
    s = str(s or "").lower().replace("đ", "dj")
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def slugify(s, limit: int = 60) -> str:
    return re.sub(r"[^a-z0-9]+", "-", fold(s)).strip("-")[:limit].rstrip("-") or "dogadjaj"


def long_date(d: dt.datetime) -> str:
    return f"{DAYS[d.weekday()].capitalize()}, {d.day}. {MONTHS[d.month - 1]} {d.year}."


def short_date(d: dt.datetime) -> str:
    return f"{DAYS[d.weekday()][:3].capitalize()} {d.day}. {MONTHS[d.month - 1][:3]}."


def date_range(start: dt.datetime, end: dt.datetime) -> str:
    """The days of an event that runs over several days: "1–20. decembar" or "28. novembar – 5. januar"."""
    if (start.year, start.month) == (end.year, end.month):
        return f"{start.day}–{end.day}. {MONTHS[end.month - 1]}"
    return f"{start.day}. {MONTHS[start.month - 1]} – {end.day}. {MONTHS[end.month - 1]}"


def place(e: dict) -> str:
    return SHORT_VENUE.get(e.get("venue"), e.get("venue") or e.get("source") or "")


def cinema(e: dict) -> str:
    return CINEMA.get(e.get("venue"), place(e))


def film_of(e: dict) -> str:
    """The film's own title (collect.py's "film"): one card a film, whichever cinema and screening."""
    return e.get("film") or e["title"]


def utc(d: dt.datetime) -> str:
    return d.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def clip(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0].rstrip(",.;:–-") + "…"


ROLES = ("Autor|Autorka|Pisac|Režija|Reditelj|Rediteljka|Dramaturg|Dramaturškinja|Dramatizacija|Adaptacija|Prevod|"
         "Prevodilac|Scenograf|Scenografkinja|Scenografija|Kostimograf|Kostimografkinja|Kostimografija|Kompozitor|"
         "Kompozitorka|Koreograf|Koreografkinja|Koreografija|Dizajn svjetla|Lektor|Lektorka|Producent|Producentkinja|"
         "Sufler i inspicijent|Inspicijent|Asistent režije|Dirigent|Uloge|Igraju")


def credits(s: str) -> str:
    return re.sub(rf"\s+(?=(?:{ROLES})\s*:)", "\n", s or "")

# ------------------------------------------------------------------ pictures


WP_SIZED = re.compile(r"-\d{2,4}x\d{2,4}(?=\.(?:jpe?g|png|webp)$)", re.I)


def download(url: str) -> bytes:
    url = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~")  # spaces, č, ć … in file names
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "image/avif,image/webp,image/*;q=0.9,*/*;q=0.5"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read(30_000_000)


def fetch(src: str) -> bytes | None:
    """A picture from the web (cached) or from a file in this folder."""
    if not re.match(r"https?://", src):
        path = ROOT / src
        return path.read_bytes() if path.is_file() else None
    path = CACHE / "src" / hashlib.sha1(src.encode()).hexdigest()[:24]
    if path.exists():
        return path.read_bytes()
    kept = CACHE / "ig" / path.name  # saved by the Instagram radar when it sent the event to Prijave
    if kept.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(kept, path)
        return path.read_bytes()
    tries = [src]
    plain = src.split("?")[0]
    if "/wp-content/uploads/" in plain and WP_SIZED.search(plain):
        tries.insert(0, WP_SIZED.sub("", plain))  # "…-732x1024.jpg" → the original "….jpg"
    data, problem = None, None
    for url in tries:
        try:
            data = download(url)
            break
        except Exception as ex:
            problem = ex
    if not data:
        print(f"  picture not downloaded: {src} ({problem})")
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    time.sleep(0.3)  # be gentle with the venues' servers
    return data


def framed(im, w: int, h: int):
    """The whole picture centred on a blurred, darkened copy of itself, so posters keep their text.
    Small pictures are enlarged to fill the height (up to 2.5×): Cinestar's posters are only 300×400."""
    back = ImageOps.fit(im, (w, h), Image.LANCZOS).filter(ImageFilter.GaussianBlur(max(w, h) // 40))
    back = Image.blend(back, Image.new("RGB", (w, h), (15, 15, 15)), 0.5)
    scale = min(w / im.width, h / im.height, 2.5)
    front = im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))), Image.LANCZOS)
    back.paste(front, ((w - front.width) // 2, (h - front.height) // 2))
    return back


def shrunk(im, w: int, h: int):
    out = im.copy()
    out.thumbnail((w, h), Image.LANCZOS)
    return out


def focus_of(im) -> tuple:
    """Where a picture's subject sits, as object-position fractions (x, y): x places a square crop, y a 21:9 crop,
    on the part with the most contrast and detail (people on a stage, a face, a poster's text). A crop moves off
    the middle only when that part is clearly busier, so pictures with no single subject stay centred."""
    small = im.convert("RGB")
    small.thumbnail((128, 128))
    w, h = small.size
    if w < 16 or h < 16:
        return 0.5, 0.4
    flat = lambda pic: list(getattr(pic, "get_flattened_data", pic.getdata)())
    contrast = flat(ImageChops.difference(small, small.filter(ImageFilter.GaussianBlur(max(w, h) / 6))).convert("L"))
    edges = flat(small.convert("L").filter(ImageFilter.FIND_EDGES))
    weight = [(c + 0.5 * d) ** 2 if 1 < i % w < w - 2 and 1 < i // w < h - 2 else 0.0
              for i, (c, d) in enumerate(zip(contrast, edges))]

    def best(sums: list, size: int, rest: float) -> float:
        if size >= len(sums) - 1:
            return rest  # the box shows it all this way
        run = sum(sums[:size])
        scores = [run]
        for i in range(1, len(sums) - size + 1):
            run += sums[i + size - 1] - sums[i - 1]
            scores.append(run)
        top = max(scores)
        if top <= scores[round(rest * (len(scores) - 1))] * 1.08:
            return rest
        return scores.index(top) / (len(scores) - 1)

    cols = [sum(weight[r * w + x] for r in range(h)) for x in range(w)]
    rows = [sum(weight[r * w:(r + 1) * w]) for r in range(h)]
    return best(cols, h, 0.5), best(rows, round(w * 9 / 21), 0.4)


def _position(xy: tuple) -> str:
    return f"{xy[0] * 100:.0f}% {xy[1] * 100:.0f}%"


# The sizes each picture is made in, for where the site shows it. A browser picks the smallest that is sharp enough
# (srcset): small for the square thumbnails in a phone's list, thumb for cards on a computer, medium for the event's
# picture on a phone, large on a computer. The widths are nominal: what a picture is made in at most.
WIDTHS = {"small": 480, "thumb": 720, "medium": 1000, "large": 1600}


def srcset(e: dict, big: bool, prefix: str = "") -> str:
    """The srcset for an event's resized picture ("" for a film poster or no resized picture)."""
    if not e.get("thumb") or (not big and not e.get("small")):
        return ""
    names = ("medium", "large") if big else ("small", "thumb")
    return ", ".join(f"{prefix}{e[n]} {WIDTHS[n]}w" for n in names if e.get(n))


def pictures(e: dict) -> dict:
    """Resized copies of an event's picture (small and thumb for the lists, medium and large for its own page,
    og for sharing), and where its subject sits (focus for the lists' boxes, focus_l for the wide ones), so a box
    that crops the picture keeps the subject in view. Posters come whole on a blurred copy of themselves; film
    posters stay upright. {} keeps the original."""
    src = e.get("image")
    if not src or Image is None:
        return {}
    kino = e.get("kind") == "kino"
    wide = e.get("backdrop")  # a film's wide still from TMDB
    key = hashlib.sha1((f"{src}|{wide}|3" if wide else f"{src}|3").encode()).hexdigest()[:16] + ("k" if kino else "")
    names = {"thumb": f"img/{key}-t.webp", "medium": f"img/{key}-m.webp", "large": f"img/{key}-l.webp",
             "og": f"img/{key}-og.jpg"}
    if not kino:
        names["small"] = f"img/{key}-s.webp"
    elif wide:
        names["wide"] = f"img/{key}-w.webp"  # the film's still, for its card on its first day (a premiere)
    store = CACHE / "out"
    about = store / "img" / f"{key}.json"  # where the subject sits, found once
    if not about.exists() or not all((store / n).exists() for n in names.values()):
        data = fetch(src)
        if not data:
            return {}
        try:
            im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
        except Exception as ex:
            print(f"  picture not readable: {src} ({ex})")
            return {}
        if im.width < 300 or im.height < 200:  # too small to look good large
            return {}
        portrait = im.height > im.width * 1.05
        big = im
        if wide and (wdata := fetch(wide)):
            try:
                big = ImageOps.exif_transpose(Image.open(io.BytesIO(wdata))).convert("RGB")
            except Exception:
                big = im
        tall = big.height > big.width * 1.05
        (store / "img").mkdir(parents=True, exist_ok=True)
        if kino:  # film posters stay posters: the page shows them upright
            made = {"thumb": shrunk(im, 360, 540)}
        else:
            made = {"small": framed(im, 360, 270) if portrait else shrunk(im, 520, 270),
                    "thumb": framed(im, 720, 540) if portrait else shrunk(im, 720, 540)}
        if "wide" in names:
            made["wide"] = framed(big, 720, 480) if tall else shrunk(big, 720, 480)
        made["medium"] = framed(big, 1000, 571) if tall else shrunk(big, 1000, 750)
        made["large"] = framed(big, 1400, 800) if tall else shrunk(big, 1600, 1000)
        for name, pic in made.items():
            pic.save(store / names[name], "WEBP", quality=72 if name in ("small", "wide") else 78, method=6)
        spot = None if tall else focus_of(big)
        og = framed(big, 1200, 630) if tall else ImageOps.fit(big, (1200, 630), Image.LANCZOS, centering=spot)
        og.save(store / names["og"], "JPEG", quality=84, optimize=True, progressive=True)
        info = {"focus": None if kino or portrait else _position(focus_of(im) if big is not im else spot),
                "focus_l": None if tall else _position(spot)}
        about.write_text(json.dumps(info), encoding="utf-8")
    else:
        info = json.loads(about.read_text(encoding="utf-8"))
    for n in names.values():
        (OUT / n).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(store / n, OUT / n)
    return names | {k: v for k, v in info.items() if v}


GALLERY_KEPT: set = set()  # the gallery's source and resized files this run uses, so the cache cleanup keeps them


def gallery_pictures(e: dict) -> list:
    """The event's other pictures (the sheet's extra links, a play's photos, a film's stills, an Instagram post's
    other slides) in the two sizes of the event's own picture, for the carousel on its page: [{m, l, f}], m and l the
    medium and large copies, f where the subject sits. At most six; a copy of the main picture, a picture seen twice
    or one too small to look good is left out. A poster comes whole on a blurred copy of itself."""
    if Image is None or not e.get("gallery") or not e.get("large"):
        return []
    main = fetch(e["image"]) if e.get("image") else None
    seen, out = {hashlib.sha1(main).hexdigest()} if main else set(), []
    for src in e["gallery"]:
        if len(out) >= 6:
            break
        if not isinstance(src, str) or src in (e.get("image"), e.get("backdrop")):
            continue
        key = hashlib.sha1(f"{src}|g1".encode()).hexdigest()[:16]
        names, store = {"m": f"img/{key}-gm.webp", "l": f"img/{key}-gl.webp"}, CACHE / "out"
        about = store / "img" / f"{key}.json"
        if about.exists() and all((store / n).exists() for n in names.values()):
            info = json.loads(about.read_text(encoding="utf-8"))
        else:
            data = fetch(src)
            if not data:
                continue
            try:
                im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
            except Exception:
                continue
            info = {"digest": hashlib.sha1(data).hexdigest(), "ok": im.width >= 480 and im.height >= 320}
            (store / "img").mkdir(parents=True, exist_ok=True)
            if info["ok"]:
                tall = im.height > im.width * 1.05
                (framed(im, 1000, 571) if tall else shrunk(im, 1000, 750)).save(store / names["m"], "WEBP", quality=78, method=6)
                (framed(im, 1400, 800) if tall else shrunk(im, 1600, 1000)).save(store / names["l"], "WEBP", quality=78, method=6)
                info["f"] = None if tall else _position(focus_of(im))
            else:  # too small: remembered, so it isn't opened again
                for n in names.values():
                    (store / n).touch()
            about.write_text(json.dumps(info), encoding="utf-8")
        GALLERY_KEPT.update({hashlib.sha1(src.encode()).hexdigest()[:24], f"{key}.json"} | {Path(n).name for n in names.values()})
        if not info.get("ok") or info["digest"] in seen:
            continue
        seen.add(info["digest"])
        for n in names.values():
            (OUT / n).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(store / n, OUT / n)
        out.append(names | ({"f": info["f"]} if info.get("f") else {}))
    return out


def apply_image_rules(events: list) -> None:
    """images.json: better pictures for some events, and venue photos for events that have none."""
    path = ROOT / "images.json"
    try:
        rules = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except ValueError as ex:
        print(f"images.json is not valid JSON, ignoring it ({ex})")
        return
    by_title = {fold(k): v for k, v in (rules.get("events") or {}).items() if v}
    by_venue = {fold(k): v for k, v in (rules.get("venues") or {}).items() if v}
    for e in events:
        title = fold(f"{e.get('title')} {e.get('title_original') or ''}")
        chosen = next((v for k, v in by_title.items() if k and k in title), None)
        if chosen:
            e["image"] = chosen
        elif not e.get("image"):
            venue = by_venue.get(fold(e.get("venue")))
            if venue:
                e["image"] = venue

# ------------------------------------------------------------------ share image and icons (drawn with Chrome)


def chrome() -> str | None:
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    return mac if Path(mac).exists() else None


def render_png(markup: str, w: int, h: int, out: Path) -> bool:
    browser = chrome()
    if not browser:
        return False
    page = CACHE / f"render-{out.stem}.html"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(markup, encoding="utf-8")
    cmd = [browser, "--headless=new", "--disable-gpu", "--no-sandbox", "--hide-scrollbars", "--force-device-scale-factor=1",
           f"--window-size={w},{h}", "--virtual-time-budget=8000", f"--screenshot={out}", page.as_uri()]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=90)
        return out.exists()
    except Exception as ex:
        print(f"  could not draw {out.name} ({ex})")
        return False


def brand_images() -> None:
    base = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><link rel="stylesheet" href="{FONTS}">
<style>html,body{{margin:0;height:100%}}body{{background:#0F0F0F;color:#fff;font-family:Inter,system-ui,sans-serif;overflow:hidden}}
.logo{{font-family:"Commissioner",Inter,sans-serif;font-weight:800;letter-spacing:-.045em;line-height:1}}.logo span{{color:#FF4D00}}</style>"""
    og = base + f"""<style>.wrap{{position:relative;height:630px;padding:64px 72px;box-sizing:border-box}}
.logo{{font-size:168px}}.tag{{margin-top:28px;max-width:760px;font-size:38px;line-height:1.25;color:#E4E4DD}}
.url{{position:absolute;left:72px;bottom:56px;font-size:28px;font-weight:600;color:#B5B5AD}}
.shapes{{position:absolute;right:-40px;bottom:-40px;width:420px;height:420px}}
.c{{position:absolute;border-radius:50%}}.a{{width:300px;height:300px;right:150px;bottom:150px;background:#FF4D00}}
.b{{width:230px;height:230px;right:20px;bottom:60px;background:#2B4BFF}}.y{{width:150px;height:150px;right:250px;bottom:20px;background:#F5D90A}}
</style></head><body><div class="wrap"><div class="logo">kuda<span>.</span></div>
<div class="tag">{esc(TAGLINE)}</div><div class="url">kudaugrad.com · ažurira se svako jutro</div>
<div class="shapes"><div class="c a"></div><div class="c b"></div><div class="c y"></div></div></div></body></html>"""
    render_png(og, 1200, 630, OUT / "og.png")

    def mark(size: int, share: float = 118 / 180) -> str:  # "k." on black; share = letter size against the square
        font = size * share
        return base + f"""<style>body{{display:flex;align-items:center;justify-content:center}}.logo{{font-size:{font:.0f}px;transform:translateY(-{font / 20:.1f}px)}}</style>
</head><body><div class="logo">k<span>.</span></div></body></html>"""

    if render_png(mark(180), 180, 180, OUT / "apple-touch-icon.png") and Image is not None:
        Image.open(OUT / "apple-touch-icon.png").convert("RGB").resize((32, 32), Image.LANCZOS).save(OUT / "favicon-32.png")
    for size in (192, 512):  # the phone app's icons (manifest.webmanifest)
        render_png(mark(size), size, size, OUT / f"icon-{size}.png")
    render_png(mark(512, 0.5), 512, 512, OUT / "icon-maskable.png")  # Android trims this one to a circle or a squircle

# ------------------------------------------------------------------ pictures for Instagram: today's stories, a weekend carousel

TILE = {"Pozorište": ("#FF4D00", "#0F0F0F"), "Muzika": ("#2B4BFF", "#FFFFFF"), "Izložbe": ("#F5D90A", "#0F0F0F"),
        "Film": ("#0F5132", "#E9F3EC"), "Kino": ("#0F5132", "#E9F3EC"), "Za djecu": ("#FF9EC4", "#0F0F0F"),
        "Razgovori": ("#B9B3FF", "#0F0F0F"), "Ostalo": ("#0F0F0F", "#FFFFFF")}
MON_SHORT = ["jan.", "feb.", "mar.", "apr.", "maj", "jun", "jul", "avg.", "sep.", "okt.", "nov.", "dec."]
SOCIAL_CSS = """*{box-sizing:border-box;margin:0;padding:0}html,body{height:100%}
body{font-family:Inter,system-ui,sans-serif;color:#0F0F0F;background:#fff;overflow:hidden;-webkit-font-smoothing:antialiased}
.d,.logo,.tile{font-family:"Commissioner",Inter,sans-serif;font-weight:800;line-height:1}
.d{letter-spacing:-.03em}.logo{letter-spacing:-.045em}.logo span{color:#FF4D00}
.c2,.c3{display:-webkit-box;-webkit-box-orient:vertical;overflow:hidden}.c2{-webkit-line-clamp:2}.c3{-webkit-line-clamp:3}
.one{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pic{position:relative;overflow:hidden;background:#F3F3EF}.pic img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.tile{position:absolute;inset:0;padding:.45em .55em;text-transform:uppercase;line-height:.95;letter-spacing:-.02em;overflow:hidden}
.eyebrow{font-weight:600;letter-spacing:.1em;text-transform:uppercase}
.badge{display:inline-block;padding:12px 24px;border-radius:999px;background:#FF4D00;color:#0F0F0F;font-weight:700;letter-spacing:.06em;text-transform:uppercase}
.dots{position:absolute;right:-60px;bottom:-60px;width:520px;height:520px}.dots i{position:absolute;border-radius:50%}
.dots .a{width:360px;height:360px;right:180px;bottom:180px;background:#FF4D00}.dots .b{width:280px;height:280px;right:30px;bottom:70px;background:#2B4BFF}
.dots .y{width:180px;height:180px;right:300px;bottom:30px;background:#F5D90A}"""


def _local_today() -> dt.date:
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("Europe/Sarajevo")).date()
    except Exception:
        return dt.date.today()


def _times(e: dict) -> tuple:
    start = dt.datetime.fromisoformat(e["start"])
    return start, dt.datetime.fromisoformat(e["end"]) if e.get("end") else None


def _runs(e: dict) -> bool:  # an exhibition or anything else over several days
    start, end = _times(e)
    return bool(end) and end - start > dt.timedelta(days=1)


def _pic(e: dict, kind: str, size: int) -> str:
    """The event's resized picture, or its category colour with the title, like the site's tiles."""
    f = OUT / e[kind] if e.get(kind) else None
    if f and f.exists():
        spot = e.get("focus") if kind in ("thumb", "small") else e.get("focus_l")
        return f'<img src="{f.as_uri()}" alt=""' + (f' style="object-position:{spot}">' if spot else ">")
    bg, fg = TILE.get(e.get("category"), TILE["Ostalo"])
    return f'<div class="tile" style="background:{bg};color:{fg};font-size:{size}px">{esc(e["title"])}</div>'


def _label(e: dict, day: dt.date) -> str:
    start, end = _times(e)
    if _runs(e) and start.date() != day:
        return f"do {end.day}. {MON_SHORT[end.month - 1]}"
    return "cijeli dan" if e.get("all_day") else f"{start:%H:%M}"


def _page(body: str, w: int, h: int, extra_css: str = "") -> str:
    return (f'<!DOCTYPE html><html><head><meta charset="utf-8"><link rel="stylesheet" href="{FONTS}">'
            f'<style>{SOCIAL_CSS}body{{width:{w}px;height:{h}px;position:relative}}{extra_css}</style></head>'
            f'<body>{body}</body></html>')


def _plural(n: int, one: str, few: str, many: str) -> str:
    return one if n % 10 == 1 and n % 100 != 11 else few if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else many


def story_list(day: dt.date, items: list, more: int, films: int, running: int) -> str:
    rows = "".join(f"""<div class="row"><div class="pic th">{_pic(e, "thumb", 30)}</div><div class="tx">
<p class="meta"><b>{esc(_label(e, day))}</b> · {esc(e.get("category") or "")}</p><p class="d t c2">{esc(e["title"])}</p>
<p class="pl one">{esc(place(e))}</p></div></div>""" for e in items)
    rest = [f"još {more} {_plural(more, 'događaj', 'događaja', 'događaja')}" if more else "",
            f"{films} {_plural(films, 'film', 'filma', 'filmova')} u kinu" if films else "",
            f"{running} {_plural(running, 'izložba', 'izložbe', 'izložbi')} u toku" if running else ""]
    rest = [r for r in rest if r]
    note = (", ".join(rest[:-1]) + " i " + rest[-1] if len(rest) > 1 else rest[0]) if rest else ""
    css = """.wrap{position:absolute;left:80px;right:80px;top:250px}.top{display:flex;align-items:center;gap:18px}.logo{font-size:64px}
.city{padding:10px 22px;border:2px solid #D6D6CF;border-radius:999px;font-size:28px;font-weight:600}
.eyebrow{margin-top:48px;font-size:30px;color:#5E5E58}h1{margin-top:16px;font-size:96px;line-height:.95}
.list{margin-top:48px;display:grid;gap:22px}.row{display:flex;gap:28px;align-items:center;padding-bottom:22px;border-bottom:2px solid #E2E2DC}
.th{flex:none;width:150px;height:150px;border-radius:24px}.tx{min-width:0;flex:1}.meta{font-size:28px;color:#5E5E58}.meta b{color:#0F0F0F}
.t{margin-top:8px;font-size:46px;line-height:1.02}.pl{margin-top:8px;font-size:28px;color:#5E5E58}
.note{margin-top:24px;font-size:30px;color:#5E5E58}
.cta{display:inline-block;margin-top:34px;padding:16px 30px;border-radius:999px;background:#0F0F0F;color:#fff;font-size:32px;font-weight:700}
.cta span{color:#FF4D00}"""
    # the button follows the list and the note, so a long list pushes it down instead of covering the note
    body = f"""<div class="wrap"><div class="top"><div class="logo">kuda<span>.</span></div><div class="city">Banjaluka</div></div>
<p class="eyebrow">Danas u Banjaluci</p><h1 class="d">{DAYS[day.weekday()].capitalize()},<br>{day.day}. {MONTHS[day.month - 1]}</h1>
<div class="list">{rows}</div>{f'<p class="note">I {esc(note)}.</p>' if note else ""}
<div class="cta">Sve na kudaugrad.com <span>→</span></div></div>"""
    return _page(body, 1080, 1920, css)


def story_pick(e: dict, day: dt.date) -> str:
    start, _ = _times(e)
    when = f"Danas u {start:%H:%M}" if not e.get("all_day") else "Danas"
    tags = "".join(f'<span class="tag">{esc(t)}</span>' for t in (e.get("price"), e.get("age") and f"Uzrast {e['age']}") if t)
    css = """body{background:#0F0F0F;color:#fff}.logo{position:absolute;left:80px;top:250px;font-size:64px}
.pic{position:absolute;left:80px;right:80px;top:360px;height:690px;border-radius:36px}.badge{position:absolute;left:80px;top:1100px;font-size:28px}
h1{position:absolute;left:80px;right:80px;top:1176px;font-size:84px;line-height:.98}
.meta{position:absolute;left:80px;right:80px;top:1460px;font-size:38px;color:#E4E4DD}.tags{position:absolute;left:80px;top:1530px;display:flex;gap:14px}
.tag{padding:10px 20px;border:2px solid #5E5E58;border-radius:999px;font-size:28px;font-weight:600}"""
    body = f"""<div class="logo">kuda<span>.</span></div><div class="pic">{_pic(e, "large", 72)}</div><div class="badge">Preporuka dana</div>
<h1 class="d c3">{esc(e["title"])}</h1><p class="meta one">{esc(when)} · {esc(place(e))}</p>{f'<div class="tags">{tags}</div>' if tags else ""}"""
    return _page(body, 1080, 1920, css)


# Carousel titles: a different one every week, all of them before any comes back; neighbouring weeks get
# titles from different groups. Add, remove or change titles freely: the order below is the groups' order.
FREE_TITLES = [
    # elegant
    "Kultura na račun kuće", "Dobra kultura ne košta ništa", "Sedmični kulturni line-up: Ulaz slobodan",
    "Kulturni cheat code: Gdje besplatno ove sedmice?", "Najbolje iz kulture, a novčanik ostaje u džepu",
    # playful, a little FOMO
    "Izgovor „nemam para“ ove sedmice ne prolazi", "Kuda ove sedmice? Tamo gdje se karta ne plaća",
    "Kulturna doza sedmice – bez ulaznice i bez izgovora", "Sedmica kad kultura časti", "Ovosedmični kulturni ulov za 0 KM",
    # short and modern
    "Free kultura ove sedmice", "Kultura bez karte: Ovosedmični izbor", "Ova sedmica u gradu: Kultura na mute za troškove",
    "Šta gledamo i slušamo besplatno ove sedmice?",
]
WEEKEND_TITLES = [
    # elegant
    "Vikend u Banjaluci: najbolje iz kulture", "Kulturni vikend po našem izboru", "Vikend line-up: scena, muzika, film",
    "Tri dana dobre kulture", "Najbolje od petka do nedjelje",
    # playful, a little FOMO
    "Kuda za vikend? Evo kuda.", "Izgovor „nemam plan“ ovaj vikend ne prolazi", "Kauč neka sačeka, vikend je u gradu",
    "O ovome će se pričati u ponedjeljak", "Plan za vikend? Sređen.",
    # short and modern
    "Vikend vibe: kultura", "Vikend u gradu: naš izbor", "Petak, subota, nedjelja: kultura",
    "Šta gledamo i slušamo ovaj vikend?",
]


def _override(meta: dict | None, sunday: dt.date, kind: str) -> dict:
    """This week's row in the sheet's tab Karusel for the Besplatno or Vikend carousel: {"title", "cover"}."""
    return next((c for c in (meta or {}).get("carousel") or [] if c.get("week") == sunday.isoformat()
                 and c.get("kind") == kind), {})


def _weekly(titles: list, sunday: dt.date, offset: int = 0) -> str:
    """The title for the week that ends on `sunday`: the same all week, a different one the next."""
    step = next(k for k in range(5, 5 + len(titles)) if math.gcd(k, len(titles)) == 1)  # visits every title
    year, week, _ = sunday.isocalendar()
    return titles[((year * 53 + week) * step + offset) % len(titles)]


def _fit(title: str, width: int, height: int, sizes=(150, 136, 124, 112, 100, 90, 80, 72), em: float = 0.54,
         lh: float = 0.94) -> int:
    """The biggest font size at which the title fits the box, from a rough count of letters per line."""
    words = title.split()
    for size in sizes:
        per = width / (em * size)
        lines, used = 1, 0
        for w in words:
            if used and used + 1 + len(w) > per:
                lines, used = lines + 1, len(w)
            else:
                used += (1 if used else 0) + len(w)
        if lines * size * lh <= height and max(map(len, words)) <= per:
            return size
    return sizes[-1]


def _headline(title: str) -> str:
    """The title with its last mark in orange, or an orange full stop, like the logo."""
    title = title.strip()
    if title[-1] in ".?!":
        return f"{esc(title[:-1])}<span>{esc(title[-1])}</span>"
    return f"{esc(title)}<span>.</span>"


def slide_cover(first: dt.date, last: dt.date, picked: int, total: int, title: str = "Vikend u Banjaluci") -> str:
    days = f"{last.day}. {MONTHS[last.month - 1]}" if first == last else date_range(first, last)  # Sunday: "6. decembar"
    css = """body{background:#0F0F0F;color:#fff}.logo{position:absolute;left:80px;top:80px;font-size:56px}
.eyebrow{position:absolute;left:80px;top:300px;font-size:30px;color:#B5B5AD}h1{position:absolute;left:80px;right:80px;top:360px;font-size:150px;line-height:.92}h1 span{color:#FF4D00}
.days{position:absolute;left:80px;top:690px;font-size:64px;color:#FF4D00}.count{position:absolute;left:80px;top:790px;font-size:34px;color:#E4E4DD}
.url{position:absolute;left:80px;bottom:72px;font-size:30px;font-weight:600;color:#B5B5AD}"""
    body = f"""<div class="logo">kuda<span>.</span></div><p class="eyebrow">Kulturna mapa grada</p><h1 class="d" style="font-size:{_fit(title, 920, 310)}px">{_headline(title)}</h1>
<p class="d days">{days}</p><p class="count">{f"{total} {_plural(total, 'događaj', 'događaja', 'događaja')} za vikend" if picked == total else f"Izdvojili smo {picked} od {total} događaja"}</p>
<div class="dots"><i class="a"></i><i class="b"></i><i class="y"></i></div><p class="url">kudaugrad.com</p>"""
    return _page(body, 1080, 1350, css)


def slide_event(e: dict, n: int, of: int) -> str:
    start, _ = _times(e)
    when = DAYS[start.weekday()] + ("" if e.get("all_day") else f" {start:%H:%M}")
    css = """.pic{position:absolute;left:0;top:0;width:1080px;height:810px}.eyebrow{position:absolute;left:72px;top:866px;font-size:30px;font-weight:700;color:#FF4D00}
h1{position:absolute;left:72px;right:72px;top:918px;font-size:68px;line-height:1}.pl{position:absolute;left:72px;right:72px;top:1080px;font-size:34px;color:#5E5E58}
.logo{position:absolute;left:72px;bottom:56px;font-size:40px}.n{position:absolute;right:72px;bottom:60px;font-size:28px;font-weight:600;color:#5E5E58}"""
    body = f"""<div class="pic">{_pic(e, "large", 84)}</div><p class="eyebrow">{esc(when)} · {esc(e.get("category") or "")}</p>
<h1 class="d c2">{esc(e["title"])}</h1><p class="pl one">{esc(place(e))}{" · " + esc(e["price"]) if e.get("price") else ""}</p>
<div class="logo">kuda<span>.</span></div><p class="n">{n}/{of}</p>"""
    return _page(body, 1080, 1350, css)


def slide_end(n: int, of: int) -> str:
    css = """body{background:#FF4D00}.lead{position:absolute;left:80px;top:330px;font-size:44px;font-weight:700}
h1{position:absolute;left:80px;right:60px;top:400px;font-size:112px}.sub{position:absolute;left:80px;right:80px;top:560px;font-size:36px;line-height:1.3}
.logo{position:absolute;left:80px;bottom:64px;font-size:48px}.logo span{color:#fff}.n{position:absolute;right:72px;bottom:68px;font-size:28px;font-weight:600}"""
    body = f"""<p class="lead">Sve ostalo za vikend:</p><h1 class="d">kudaugrad.com</h1>
<p class="sub">Predstave, koncerti, filmovi i izložbe za svaki dan.<br><b>Link je u opisu profila.</b></p><div class="logo">kuda<span>.</span></div><p class="n">{n}/{of}</p>"""
    return _page(body, 1080, 1350, css)


def _caption(title: str, groups: list, tail: str, tags: str) -> str:
    lines = [title, ""]
    for head_line, items in groups:
        if head_line:
            lines.append(head_line)
        lines += [f"{t} {e['title']} · {place(e)}" for t, e in items]
        lines.append("")
    return "\n".join(lines + [tail, "", tags]).strip() + "\n"


# ------------------------------------------------------------------ free this week: a carousel over the events' own photos

FREE_CSS = """.stack{position:absolute;inset:0;display:flex;flex-direction:column}.ph{position:relative;flex:1;min-height:420px;overflow:hidden}
.bgp{position:absolute;inset:0}.bgp img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;object-position:50% 40%}
.tint{position:absolute;inset:0;mix-blend-mode:multiply;opacity:.25}
.shade{position:absolute;left:0;right:0;top:0;height:320px;background:linear-gradient(180deg,rgba(15,15,15,.62),rgba(15,15,15,0))}
.head{position:absolute;left:72px;right:72px;top:64px;display:flex;align-items:center;gap:18px;color:#fff}
.head .logo{font-size:56px}.head .badge{padding:10px 20px;font-size:22px}.head .rng{margin-left:auto;font-size:26px;font-weight:600}
.panel{position:relative;margin-top:-180px;padding:180px 72px 64px}
.pill{display:inline-block;padding:8px 20px;border:2px solid currentColor;border-radius:999px;font-size:26px;font-weight:600}
.when{margin-top:26px;font-size:46px;letter-spacing:-.02em}.title{margin-top:16px;letter-spacing:-.035em;line-height:.95}
.c4{display:-webkit-box;-webkit-box-orient:vertical;overflow:hidden;-webkit-line-clamp:4}
.where{margin-top:22px;font-size:32px;line-height:1.3;font-weight:600}.sub{margin-top:18px;font-size:32px;line-height:1.3;font-weight:600}
.foot{margin-top:28px;padding-top:20px;border-top:2px solid var(--line);font-size:28px;font-weight:600}
.rows{margin-top:26px}.r{display:flex;gap:28px;align-items:baseline;padding:16px 0;border-top:2px solid var(--line)}
.r b{flex:none;width:210px;font-family:"Commissioner",Inter,sans-serif;font-weight:800;font-size:38px}
.r span{font-size:36px;line-height:1.2;font-weight:600}.more{margin-top:14px;font-size:28px;font-weight:600}
.wrap{position:absolute;inset:0;padding:80px;display:flex;flex-direction:column}
.rings{position:absolute;right:-60px;bottom:-60px;width:520px;height:520px}
.ring{position:absolute;border-radius:50%;overflow:hidden;border:10px solid}.ring img{display:block;width:100%;height:100%;object-fit:cover}"""


def _free(e: dict) -> bool:
    """Free entry, the way the venues write it: Besplatno, Ulaz slobodan, 0 KM…"""
    p = fold(e.get("price")).strip()
    return p.startswith(("besplatn", "ulaz slobodan", "slobodan ulaz", "ulaz je slobodan", "bez naplate", "bez kotizacije")) \
        or bool(re.fullmatch(r"0(?:[.,]0+)?\s*(?:km|bam)", p))


def _series(title: str):
    """A film cycle or festival in the title: "Ciklus španskog filma: Na margini" or
    "Planina · Revija filmova o ljudskim pravima" → (series, film). None for an ordinary title."""
    head, sep, rest = title.partition(":")
    unclosed = head.count("„") > head.count("“") + head.count("”") or head.count('"') % 2 == 1
    if sep and rest.strip() and not unclosed and len(head) <= 45:
        return head.strip(), rest.strip()
    first, sep, last = title.rpartition(" · ")
    if sep and first.strip() and last.strip():
        return last.strip(), first.strip()
    return None


def _rgba(color: str, alpha: float) -> str:
    c = color.lstrip("#")
    return f"rgba({int(c[0:2], 16)},{int(c[2:4], 16)},{int(c[4:6], 16)},{alpha})"


def _photo(e: dict) -> str:
    f = OUT / e["large"] if e.get("large") else None
    spot = f' style="object-position:{e["focus_l"]}"' if e.get("focus_l") else ""
    if f and not e.get("focus_l"):  # the picture is a poster: a wide photo from the gallery looks better under the tint
        photo = next((g for g in e.get("gallery") or [] if isinstance(g, dict) and g.get("f")), None)
        if photo and (OUT / photo["l"]).exists():
            f, spot = OUT / photo["l"], f' style="object-position:{photo["f"]}"'
    return f'<img src="{f.as_uri()}" alt=""{spot}>' if f and f.exists() else ""


def _where(e: dict) -> str:
    return ", ".join(v for v in (place(e), e.get("hall")) if v)


def _hm(d: dt.datetime) -> str:
    return f"{d.hour}h" if d.minute == 0 else f"{d.hour}:{d.minute:02d}"


def _and(words: list) -> str:
    return ", ".join(words[:-1]) + " i " + words[-1] if len(words) > 1 else "".join(words)


def _free_page(category, pic: str, rng: str, inner: str, badge: str = "Besplatno") -> str:
    """The photo fills the space above the text, tinted with the category colour; the text panel fades in over its foot."""
    bg, fg = TILE.get(category, TILE["Ostalo"])
    back = (f'<div class="bgp">{pic}</div><div class="tint" style="background:{bg}"></div>' if pic else
            '<div class="dots" style="top:140px;bottom:auto"><i class="a"></i><i class="b"></i><i class="y"></i></div>')
    fade = f"linear-gradient(180deg,{_rgba(bg, 0)} 0,{_rgba(bg, .92)} 130px,{bg} 180px)"
    body = (f'<div class="stack"><div class="ph">{back}</div>'
            f'<div class="panel" style="background:{fade};color:{fg};--line:{_rgba(fg, .35)}">{inner}</div></div>'
            f'<div class="shade"></div><div class="head"><div class="logo">kuda<span>.</span></div>'
            f'<span class="badge">{esc(badge)}</span><span class="rng">{esc(rng)}</span></div>')
    return _page(body, 1080, 1350, FREE_CSS + f"body{{background:{bg}}}")


def free_slide(e: dict, rng: str) -> str:
    start, _ = _times(e)
    label, title = e.get("category") or "Kultura", e["title"]  # the pill always names the kind of event; the title stays whole
    when = f"{DAYS[start.weekday()].capitalize()}, {start.day}.{start.month}." + ("" if e.get("all_day") else f" · {start:%H:%M}")
    size = 96 if len(title) <= 18 else 80 if len(title) <= 32 else 66 if len(title) <= 56 else 56
    inner = (f'<span class="pill">{esc(label)}</span><p class="d when">{esc(when)}</p>'
             f'<h1 class="d title c4" style="font-size:{size}px">{esc(title)}</h1><p class="where">{esc(_where(e))}</p>'
             f'<p class="foot">{esc(e.get("price") or "Besplatno")} · kudaugrad.com</p>')
    return _free_page(e.get("category"), _photo(e), rng, inner)


def free_series(name: str, group: list, rng: str) -> str:
    """One slide for a whole cycle: its films by day, the time and place once if they are the same.
    The same event on several days keeps its whole title, and its rows show only when (and where)."""
    first = group[0][0]
    alike = len({fold(part) for _, part in group}) == 1
    if alike:
        name = first["title"]
    starts = [_times(e)[0] for e, _ in group]
    hours = {s.strftime("%H:%M") for (e, _), s in zip(group, starts) if not e.get("all_day")}
    venues = {place(e) for e, _ in group}
    one_hour, one_venue = len(hours) == 1, len(venues) == 1
    sub = " · ".join(([next(iter(venues))] if one_venue else []) + ([f"u {next(iter(hours))}"] if one_hour else []))
    rows = ""
    for (e, part), s in list(zip(group, starts))[:6]:
        bits = ([] if alike else [part]) + ([] if one_hour or e.get("all_day") else [f"{s:%H:%M}"]) \
            + ([] if one_venue else [place(e)])
        rows += f'<div class="r"><b>{DAYS[s.weekday()][:3].capitalize()} {s.day}.{s.month}.</b><span>{esc(" · ".join(bits))}</span></div>'
    more = f'<p class="more">I još {len(group) - 6} u programu.</p>' if len(group) > 6 else ""
    size = 96 if len(name) <= 18 else 84 if len(name) <= 30 else 72
    pic = next((p for p in (_photo(e) for e, _ in group) if p), "")
    inner = (f'<span class="pill">{esc(first.get("category") or "Film")}</span>'
             f'<h1 class="d title c3" style="font-size:{size}px;margin-top:24px">{esc(name)}</h1>'
             + (f'<p class="sub">{esc(sub)}</p>' if sub else "")
             + f'<div class="rows">{rows}</div>{more}<p class="foot">{esc(first.get("price") or "Besplatno")} · kudaugrad.com</p>')
    return _free_page(first.get("category"), pic, rng, inner)


def free_on_view(items: list, rng: str) -> str:
    """One slide for the free exhibitions that are already on: what, where and until when, ending soonest first."""
    rows = ""
    for e in items[:6]:
        end = _times(e)[1]
        rows += f'<div class="r"><b>do {end.day}.{end.month}.</b><span>{esc(e["title"])} · {esc(place(e))}</span></div>'
    more = f'<p class="more">I još {len(items) - 6} u gradu.</p>' if len(items) > 6 else ""
    pic = next((p for p in (_photo(e) for e in items) if p), "")
    inner = ('<span class="pill">Izložbe</span><h1 class="d title" style="font-size:96px;margin-top:24px">Izložbe u toku</h1>'
             '<p class="sub">Otvorene su i ove sedmice.</p>'
             f'<div class="rows">{rows}</div>{more}<p class="foot">Ulaz besplatan · kudaugrad.com</p>')
    return _free_page("Izložbe", pic, rng, inner)


def free_promo(p: dict, rng: str, pic: str, category: str) -> str:
    """One slide for a promotion from the sheet's tab Akcije (e.g. Narodno pozorište's two tickets for one): what it
    is and the performances, before the exhibitions."""
    rows = ""
    for x in p["events"][:6]:
        s = dt.datetime.fromisoformat(x["start"])
        title = re.sub(r"\s*\([^)]*\)\s*$", "", x["title"])  # "Neki važan čovek (Narodno pozorište …, Zaječar)"
        rows += f'<div class="r"><b>{DAYS[s.weekday()][:3].capitalize()} {s.day}.{s.month}.</b><span>{esc(title)}</span></div>'
    more = f'<p class="more">I još {len(p["events"]) - 6} u programu.</p>' if len(p["events"]) > 6 else ""
    inner = (f'<span class="pill">{esc(p.get("tag") or "Akcija")}</span>'
             f'<h1 class="d title" style="font-size:{_fit(p["name"], 920, 200, (96, 84, 72, 64))}px;margin-top:24px">{esc(p["name"])}</h1>'
             + (f'<p class="sub">{esc(p["text"])}</p>' if p.get("text") else "")
             + f'<div class="rows">{rows}</div>{more}<p class="foot">{esc((p.get("where") or "").rstrip("."))}'
             + (" · " if p.get("where") else "") + "kudaugrad.com</p>")
    return _free_page(category, pic, rng, inner, badge="Akcija")


def free_cover(rng: str, n: int, pics: list, title: str = "Besplatno ove sedmice") -> str:
    rings = [(360, 180, 180, "#FF4D00"), (280, 30, 70, "#2B4BFF"), (180, 300, 30, "#F5D90A")]
    circles = "".join(f'<div class="ring" style="width:{s}px;height:{s}px;right:{r}px;bottom:{b}px;border-color:{c};background:{c}">'
                      f'{pics[i] if i < len(pics) else ""}</div>' for i, (s, r, b, c) in enumerate(rings))
    css = FREE_CSS + """.top{display:flex;align-items:center;gap:18px}.top .logo{font-size:56px}
.city{padding:8px 20px;border:2px solid #D6D6CF;border-radius:999px;font-size:26px;font-weight:600}
.top .rng{margin-left:auto;font-size:26px;font-weight:600;color:#5E5E58}
h1{margin-top:80px;font-size:150px;line-height:.88;letter-spacing:-.045em}h1 span{color:#FF4D00}
.ticket{position:relative;align-self:flex-start;margin-top:72px;transform:rotate(-4deg);padding:26px 64px 32px;border-radius:28px;background:#F5D90A;text-align:center}
.ticket small{display:block;font-size:28px;font-weight:700;letter-spacing:.14em;text-transform:uppercase}.ticket b{display:block;font-size:150px;letter-spacing:-.04em}
.ticket i{position:absolute;top:50%;width:52px;height:52px;margin-top:-26px;border-radius:50%;background:#fff}.ticket .l{left:-26px}.ticket .rr{right:-26px}
.count{margin-top:72px;max-width:470px;font-size:38px;line-height:1.3;font-weight:600}.swipe{margin-top:auto;font-size:32px;font-weight:700}"""
    count = f"{n} {_plural(n, 'besplatan događaj', 'besplatna događaja', 'besplatnih događaja')} u gradu."
    body = (f'<div class="wrap"><div class="top"><div class="logo">kuda<span>.</span></div><span class="city">Banjaluka</span>'
            f'<span class="rng">{esc(rng)}</span></div><h1 class="d" style="font-size:{_fit(title, 920, 480)}px">{_headline(title)}</h1>'
            f'<div class="ticket"><small>Ulaz</small><b class="d">0 KM</b><i class="l"></i><i class="rr"></i></div>'
            f'<p class="count">{esc(count)}</p><p class="swipe">Prevuci za program →</p></div><div class="rings">{circles}</div>')
    return _page(body, 1080, 1350, css)


def free_end() -> str:
    css = FREE_CSS + """body{background:#0F0F0F;color:#fff}.wrap .logo{font-size:56px}
h1{margin-top:96px;font-size:120px;line-height:.92;letter-spacing:-.04em}h1 span{color:#FF4D00}
.sub{margin-top:40px;max-width:700px;font-size:40px;line-height:1.3;font-weight:500;color:#D6D6CF}.bye{margin-top:auto;font-size:56px;color:#FF4D00}
.ring{border:0}"""
    circles = "".join(f'<div class="ring" style="width:{s}px;height:{s}px;right:{r}px;bottom:{b}px;background:{c}"></div>'
                      for s, r, b, c in [(300, 150, 150, "#FF4D00"), (240, 20, 60, "#2B4BFF"), (150, 250, 20, "#F5D90A")])
    body = ('<div class="wrap"><div class="logo">kuda<span>.</span></div><h1 class="d">Sačuvaj i pošalji ekipi<span>.</span></h1>'
            '<p class="sub">Cijeli program Banjaluke, svaki dan, na kudaugrad.com.</p><p class="d bye">Vidimo se u publici.</p></div>'
            f'<div class="rings" style="width:440px;height:440px;right:-50px;bottom:-50px">{circles}</div>')
    return _page(body, 1080, 1350, css)


def _free_caption(entries: list, first: dt.date, last: dt.date, n: int, on_view: list = (),
                  title: str = "Ove sedmice kultura ne košta ništa", promos: list = ()) -> str:
    title = title if title[-1] in ".?!" else title + "."
    lines = [f"{title} {n} {_plural(n, 'besplatan događaj', 'besplatna događaja', 'besplatnih događaja')}"
             + (f" u Banjaluci, {first.day}.{first.month}." if first == last else
                f" u Banjaluci, od {first.day}.{first.month}. do {last.day}.{last.month}."), ""]
    for name, group in entries:
        e0 = group[0][0]
        days, hours = [], []
        for e, _ in group:
            start = _times(e)[0]
            if DAYS[start.weekday()] not in days:
                days.append(DAYS[start.weekday()])
            if not e.get("all_day") and _hm(start) not in hours:
                hours.append(_hm(start))
        note = " (uz pozivnicu)" if "pozivnic" in fold(e0.get("price")) else ""
        lines.append(f"– {name or e0['title']}, {place(e0)}, {_and(days)}{' u ' + _and(hours) if hours else ''}{note}")
    for p in promos:  # a promotion from the sheet (Akcije)
        days = [f"{dt.datetime.fromisoformat(x['start']).day}.{dt.datetime.fromisoformat(x['start']).month}." for x in p["events"]]
        lines.append(f"– Akcija „{p['name']}“" + (f": {p['text'][0].lower()}{p['text'][1:].rstrip('.')}" if p.get("text") else "")
                     + f" ({', '.join(days)})" + (f". {p['where']}" if p.get("where") else ""))
    if on_view:
        shows = [f"{e['title']} ({place(e)}, do {_times(e)[1].day}.{_times(e)[1].month}.)" for e in on_view]
        lines.append("– Izložbe u toku: " + "; ".join(shows))
    lines += ["", "Sačuvaj objavu i pošalji je ekipi s kojom ideš. Cijeli program grada je na kudaugrad.com (link je u opisu profila).",
              "", "#banjaluka #besplatno #kultura #kudaugrad"]
    return "\n".join(lines) + "\n"


def _wordlist(text) -> list:
    return re.findall(r"\w+", fold(text or ""))


def social(events: list, meta: dict | None = None) -> str:
    """Instagram pictures made from the same events as the site, in _site/social/ with a page to save them from:
    two stories for today (the list, then Preporuka dana) and, for the coming weekend, a carousel."""
    if not chrome():
        return "Instagram pictures skipped (Chrome not found)"
    folder = OUT / "social"
    folder.mkdir(parents=True, exist_ok=True)
    day = _local_today()
    culture = [e for e in events if e.get("kind") != "kino"]
    made = []

    def draw(markup: str, w: int, h: int, name: str) -> None:
        png = folder / f"{name}.png"
        if not render_png(markup, w, h, png):
            return
        if Image is not None:
            Image.open(png).convert("RGB").save(folder / f"{name}.jpg", quality=90)
            png.unlink()
            made.append(f"{name}.jpg")
        else:
            made.append(png.name)

    # today: what's on, then the day's pick (same choice as "Preporuka dana" on the site)
    on = [e for e in culture if _times(e)[0].date() == day]
    running = [e for e in culture if _runs(e) and _times(e)[0].date() < day <= _times(e)[1].date()]
    films = len({fold(film_of(e)) for e in events if e.get("kind") == "kino" and _times(e)[0].date() == day})
    on.sort(key=lambda e: (e.get("all_day", False), _times(e)[0]))

    def chosen(kind: str) -> list:
        """The sheet's Karusel row "Danas" or "Preporuka" for today: the events named in its Naslovna, in that order
        (words from each title, split by commas: "Bure, Kontrast, Kuća, Mladen Tomić")."""
        text = next((c.get("cover") for c in (meta or {}).get("carousel") or []
                     if c.get("kind") == kind and c.get("day") == day.isoformat()), None)
        found = []
        for phrase in re.split(r"[,;]", text or ""):
            words = set(_wordlist(phrase))
            hit = next((e for e in on + running if words and words <= set(_wordlist(e["title"])) and e not in found), None)
            if hit:
                found.append(hit)
        return found

    shown = chosen("danas")[:4] or (on or running)[:4]
    if shown:
        draw(story_list(day, shown, max(0, len(on) - len(shown)), films, len(running) if on else 0), 1080, 1920, "danas-1")
    evening = lambda e: not e.get("all_day") and 18 <= _times(e)[0].hour <= 21  # same tie-break as the page
    pick = next(iter(chosen("preporuka")), None) or max(
        on, key=lambda e: (e.get("score", 0), evening(e), -_times(e)[0].timestamp()), default=None)
    if pick:
        draw(story_pick(pick, day), 1080, 1920, "danas-2")
    today_text = _caption(f"Danas u Banjaluci · {DAYS[day.weekday()]}, {day.day}. {MONTHS[day.month - 1]}",
                          [("", [(_label(e, day), e) for e in on + running])],
                          "Sve na kudaugrad.com" + (f" (i {films} {_plural(films, 'film', 'filma', 'filmova')} u kinu)" if films else ""),
                          "#banjaluka #kultura #kudaugrad")

    # the weekend: Friday to Sunday (from today once it has started)
    friday = day + dt.timedelta(days=(4 - day.weekday()) % 7) if day.weekday() < 4 else day
    sunday = day + dt.timedelta(days=6 - day.weekday())
    weekend = [e for e in culture if friday <= _times(e)[0].date() <= sunday]
    weekend.sort(key=lambda e: _times(e)[0])
    seen, firsts = set(), []
    for e in weekend:
        if fold(e["title"]) not in seen:
            seen.add(fold(e["title"]))
            firsts.append(e)
    picks = sorted(sorted(firsts, key=lambda e: (-e.get("score", 0), not evening(e), _times(e)[0]))[:5], key=lambda e: _times(e)[0])
    weekend_text = ""
    if picks:
        of = len(picks) + 2
        weekend_title = (_override(meta, sunday, "vikend").get("title")
                         or _weekly(WEEKEND_TITLES, sunday, offset=7))  # not the free carousel's group that week
        draw(slide_cover(friday, sunday, len(picks), len(weekend), weekend_title), 1080, 1350, "vikend-1")
        for i, e in enumerate(picks, start=2):
            draw(slide_event(e, i, of), 1080, 1350, f"vikend-{i}")
        draw(slide_end(of, of), 1080, 1350, f"vikend-{of}")
        groups = []
        for d in sorted({_times(e)[0].date() for e in weekend}):
            groups.append((DAYS[d.weekday()].capitalize(), [(_label(e, d), e) for e in weekend if _times(e)[0].date() == d]))
        span = f"{sunday.day}. {MONTHS[sunday.month - 1]}" if friday == sunday else date_range(friday, sunday)
        weekend_text = _caption(f"{weekend_title} · {span}", groups,
                                "Sve događaje, filmove i izložbe nađi na kudaugrad.com (link je u opisu profila).",
                                "#banjaluka #kultura #vikend #kudaugrad")
    # free this week, today to Sunday: each film cycle or festival on one slide, everything else on its own
    last = day + dt.timedelta(days=6 - day.weekday())
    free, seen = [], set()
    for e in sorted(events, key=lambda e: _times(e)[0]):
        key = (fold(e["title"]), e["start"])
        if day <= _times(e)[0].date() <= last and _free(e) and key not in seen:
            seen.add(key)
            free.append(e)
    named = {id(e): _series(e["title"]) for e in free}
    sizes: dict = {}
    for e in free:
        if named[id(e)]:
            k = (fold(named[id(e)][0]), e.get("venue"))
            sizes[k] = sizes.get(k, 0) + 1
    entries, slot = [], {}
    for e in free:
        s = named[id(e)]
        k = (fold(s[0]), e.get("venue")) if s else None
        if k and sizes[k] > 1:
            if k not in slot:
                slot[k] = len(entries)
                entries.append((s[0], []))
            entries[slot[k]][1].append((e, s[1]))
        else:
            entries.append((None, [(e, None)]))
    # free exhibitions that opened earlier and are still on: together on one slide, ending soonest first
    on_view, titles = [], set()
    for e in events:
        start, end = _times(e)
        if e.get("category") == "Izložbe" and _runs(e) and _free(e) and start.date() < day <= end.date() \
                and fold(e["title"]) not in titles:
            titles.add(fold(e["title"]))
            on_view.append(e)
    on_view.sort(key=lambda e: _times(e)[1].replace(tzinfo=None))
    promos = [p for p in (meta or {}).get("promos") or [] if p.get("events")][:1]  # the sheet's Akcije: one slide
    entries = entries[:18 - bool(on_view) - len(promos)]  # Instagram takes 20 pictures: these, the cover and the last one
    free_text = ""
    if entries or on_view:
        rng = f"{day.day}.{day.month}." if day == last else f"{day.day}.{day.month}. – {last.day}.{last.month}."
        pics, used = [], set()
        candidates = [e for _, group in entries for e, _ in group] + on_view
        pin = _wordlist(_override(meta, last, "besplatno").get("cover"))  # the sheet's Karusel: whose picture goes first
        if pin:
            candidates.sort(key=lambda e: not any(_wordlist(e["title"])[i:i + len(pin)] == pin
                                                  for i in range(len(_wordlist(e["title"])))))
        for e in candidates:
            if e.get("large") not in used and (p := _photo(e)):
                used.add(e.get("large"))
                pics.append(p)
        free_title = _override(meta, last, "besplatno").get("title") or _weekly(FREE_TITLES, last)
        draw(free_cover(rng, len(free) + len(on_view), pics[:3], free_title), 1080, 1350, "besplatno-1")
        n = 2
        for name, group in entries:
            draw(free_series(name, group, rng) if name else free_slide(group[0][0], rng), 1080, 1350, f"besplatno-{n}")
            n += 1
        for p in promos:  # before the exhibitions
            by_key = {(e["title"], e["start"][:16]): e for e in events}
            hits = [by_key.get((x["title"], x["start"][:16])) for x in p["events"]]
            pic = next((ph for ph in (_photo(e) for e in hits if e) if ph), "")
            kinds = [e.get("category") for e in hits if e]
            category = max(set(kinds), key=kinds.count) if kinds else "Pozorište"  # the colour of most of them
            draw(free_promo(p, rng, pic, category), 1080, 1350, f"besplatno-{n}")
            n += 1
        if on_view:
            draw(free_on_view(on_view, rng), 1080, 1350, f"besplatno-{n}")
            n += 1
        draw(free_end(), 1080, 1350, f"besplatno-{n}")
        free_text = _free_caption(entries, day, last, len(free) + len(on_view), on_view, free_title, promos)

    (folder / "danas.txt").write_text(today_text, encoding="utf-8")
    if weekend_text:
        (folder / "vikend.txt").write_text(weekend_text, encoding="utf-8")
    if free_text:
        (folder / "besplatno.txt").write_text(free_text, encoding="utf-8")
    (folder / "index.html").write_text(social_page(day, made, today_text, weekend_text, free_text), encoding="utf-8")
    return f"Instagram pictures: {len(made)} (stories for today, weekend carousel, free this week)"


def social_page(day: dt.date, made: list, today_text: str, weekend_text: str, free_text: str = "") -> str:
    v = day.strftime("%Y%m%d")
    fig = lambda name, label: (f'<figure><a href="{name}?v={v}" download><img src="{name}?v={v}" alt="{esc(label)}" loading="lazy"></a>'
                               f'<figcaption>{esc(label)} · <a href="{name}?v={v}" download>Preuzmi</a></figcaption></figure>')
    stories = [n for n in made if n.startswith("danas")]
    slides = sorted((n for n in made if n.startswith("vikend")), key=lambda n: int(re.sub(r"\D", "", n)))
    free = sorted((n for n in made if n.startswith("besplatno")), key=lambda n: int(re.sub(r"\D", "", n)))
    block = lambda key, label: (f'<h3>Tekst objave</h3><textarea id="{key}" readonly>{esc(label)}</textarea>'
                                f'<button class="btn" type="button" data-copy="{key}">Kopiraj tekst</button>')
    return f"""<!DOCTYPE html><html lang="sr-Latn"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>kuda. — za Instagram</title><link rel="stylesheet" href="{FONTS.replace('&', '&amp;')}">
<link rel="stylesheet" href="../assets/event.css"><style>main{{padding:20px 16px 64px}}h1{{font:800 34px/1.05 var(--display);margin:6px 0 10px}}
h2{{font:800 24px/1.1 var(--display);margin:34px 0 12px}}h3{{font-size:15px;margin:18px 0 8px}}.how{{color:var(--muted);font-size:15px}}
.row{{display:flex;gap:12px;overflow-x:auto;padding-bottom:6px}}figure{{flex:none;width:190px;margin:0}}figure img{{display:block;width:100%;border-radius:12px;border:1px solid var(--line)}}
figcaption{{margin-top:6px;font-size:13px;color:var(--muted)}}textarea{{display:block;width:100%;min-height:200px;margin-bottom:10px;padding:12px;border:1px solid var(--line-strong);border-radius:12px;font:14px/1.5 var(--text)}}
</style></head><body><main class="wrap"><p class="eyebrow" style="font-size:13px;letter-spacing:.1em;text-transform:uppercase;color:var(--muted)">Za Instagram · {day.day}. {MONTHS[day.month - 1]}</p>
<h1>Slike za objavu</h1><p class="how">Na telefonu drži prst na slici i izaberi <b>Sačuvaj</b>. U storyju dodaj link sticker: kudaugrad.com. Slike se prave svako jutro.</p>
<h2>Story za danas</h2>{f'<div class="row">{"".join(fig(n, f"Story {i}") for i, n in enumerate(stories, 1))}</div>' if stories else '<p class="how">Danas nema događaja za story.</p>'}
{block("cap-danas", today_text) if today_text.strip() else ""}
<h2>Vikend · carousel</h2>{f'<div class="row">{"".join(fig(n, f"{i}/{len(slides)}") for i, n in enumerate(slides, 1))}</div>' + block("cap-vikend", weekend_text) if slides else '<p class="how">Za ovaj vikend još nema događaja.</p>'}
<h2>Besplatno ove sedmice · carousel</h2>{f'<div class="row">{"".join(fig(n, f"{i}/{len(free)}") for i, n in enumerate(free, 1))}</div>' + block("cap-besplatno", free_text) if free else '<p class="how">Do kraja sedmice nema besplatnih događaja.</p>'}
</main><script>document.querySelectorAll("[data-copy]").forEach((b) => b.addEventListener("click", async () => {{
const t = document.getElementById(b.dataset.copy); try {{ await navigator.clipboard.writeText(t.value); b.textContent = "Kopirano"; }} catch (_) {{ t.select(); }} }}));</script>
</body></html>"""

# ------------------------------------------------------------------ event pages

CSS = """
:root{--ink:#0F0F0F;--muted:#5E5E58;--line:#E2E2DC;--line-strong:#D6D6CF;--soft:#F6F6F2;--soft-2:#F3F3EF;--accent:#FF4D00;
--display:"Commissioner","Inter",system-ui,sans-serif;--text:"Inter",system-ui,-apple-system,"Segoe UI",sans-serif}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}body{margin:0;min-height:100vh;min-height:100dvh;display:flex;flex-direction:column;background:#fff;color:var(--ink);font:16px/1.5 var(--text)}
a{color:inherit}:focus-visible{outline:2px solid #2B4BFF;outline-offset:2px}button{font:inherit;color:inherit;cursor:pointer}
.wrap{width:100%;max-width:1128px;margin:0 auto;padding:0 16px}
.top{border-bottom:1px solid var(--line)}.bar{display:flex;align-items:center;gap:10px;min-height:60px}
.logo{font:800 28px/1 "Commissioner","Inter",system-ui,sans-serif;letter-spacing:-.04em;text-decoration:none}.logo span{color:var(--accent)}
.city{display:inline-flex;align-items:center;min-height:32px;padding:0 10px;border:1px solid var(--line-strong);border-radius:999px;font-size:13px;font-weight:600}
.back{margin-left:auto;display:inline-flex;align-items:center;gap:6px;min-height:44px;font-size:14px;font-weight:600;text-decoration:none}
.event{display:grid;gap:22px;padding-top:16px;padding-bottom:56px}
.hero{position:relative;margin:0;border-radius:20px;overflow:hidden;background:var(--soft-2);aspect-ratio:4/3}
.hero .bg{filter:blur(22px) brightness(.6);transform:scale(1.15)}.hero .fg{object-fit:contain}
.hero img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.slides{position:absolute;inset:0;display:flex;overflow-x:auto;scroll-snap-type:x mandatory;scrollbar-width:none}.slides::-webkit-scrollbar{display:none}
.slide{position:relative;flex:0 0 100%;overflow:hidden;scroll-snap-align:start}
.dots{position:absolute;left:0;right:0;bottom:12px;display:flex;justify-content:center;gap:4px;pointer-events:none}
.dots button{pointer-events:auto;width:18px;height:18px;padding:0;border:0;background:none;cursor:pointer}
.dots button::before{content:"";display:block;width:7px;height:7px;margin:auto;border-radius:50%;background:rgba(255,255,255,.55);box-shadow:0 0 0 1px rgba(15,15,15,.25)}
.dots button[aria-current=true]::before{background:#fff}
.hero .tile:has(~ img){opacity:0}
.hero figcaption{position:absolute;right:10px;bottom:10px;padding:3px 9px;border-radius:999px;background:rgba(255,255,255,.92);font-size:11px;font-weight:600}
.tile{position:absolute;inset:0;padding:22px;font:800 clamp(30px,6vw,56px)/.95 var(--display);letter-spacing:-.03em;text-transform:uppercase;overflow:hidden}
.eyebrow{margin:0;font-size:13px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)}
h1{margin:6px 0 0;font:800 clamp(34px,6vw,56px)/1 var(--display);letter-spacing:-.03em}
.orig{margin:6px 0 0;color:var(--muted)}
.body{display:flex;flex-direction:column;gap:18px;min-width:0}
.facts{margin:0;padding:0;list-style:none;border:1px solid var(--line);border-radius:16px}
.facts li{display:flex;gap:12px;align-items:flex-start;padding:12px 14px;border-bottom:1px solid var(--line)}.facts li:last-child{border-bottom:0}
.facts svg{flex:none;margin-top:2px;color:var(--muted)}.facts b{display:block}.facts span{display:block;font-size:14px;color:var(--muted)}
.facts .onmap{flex:none;align-self:center;margin:-10px 0 -10px auto;padding:12px 0 12px 8px;font-size:14px;font-weight:600;color:var(--ink);text-decoration:underline;text-underline-offset:3px}
.actions{display:flex;flex-wrap:wrap;gap:10px}
.btn{display:inline-flex;align-items:center;gap:8px;min-height:46px;padding:0 18px;border:1px solid var(--line-strong);border-radius:999px;background:#fff;font-size:15px;font-weight:600;text-decoration:none}
.btn.primary{background:var(--accent);border-color:var(--accent);font-weight:700}
.mini{margin:0 0 8px;font-size:14px;font-weight:700}.chips{display:flex;flex-wrap:wrap;gap:8px}
.chip{display:inline-flex;align-items:center;min-height:44px;padding:0 15px;border:1px solid var(--line-strong);border-radius:999px;font-size:14px;font-weight:600;text-decoration:none}
.desc{margin:0;font-size:17px;line-height:1.65;white-space:pre-line}
.desc.clamp{display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.more{align-self:flex-start;margin:-10px 0 0;padding:0;border:0;background:none;font-size:15px;font-weight:700;text-decoration:underline;text-decoration-thickness:2px;text-underline-offset:3px}
.source{margin:0;padding:12px 14px;border-radius:14px;background:var(--soft);font-size:14px;color:var(--muted)}.source b{color:var(--ink);font-weight:600}
footer{margin-top:auto;background:var(--ink);color:#fff}footer .wrap{padding-top:32px;padding-bottom:32px}footer p{margin:6px 0 0;max-width:560px;font-size:14px;color:#B5B5AD}footer a{color:#fff;text-underline-offset:3px}footer .links{margin-top:12px}
@media(min-width:720px){.wrap{padding:0 24px}.bar{min-height:72px}.event{padding-top:28px}}
@media(min-width:960px){.event{grid-template-columns:minmax(0,1.15fr) minmax(0,1fr);gap:40px;align-items:start}.hero{aspect-ratio:4/3;position:sticky;top:24px}}
"""

ICONS = {
    "cal": '<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>',
    "pin": '<path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"/><circle cx="12" cy="10" r="3"/>',
    "ticket": '<path d="M2 9a3 3 0 0 0 0 6v4h20v-4a3 3 0 0 0 0-6V5H2z"/><path d="M14 5v2M14 11v2M14 17v2"/>',
    "user": '<path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>',
    "film": '<rect x="2" y="2" width="20" height="20" rx="2.18"/><path d="M7 2v20M17 2v20M2 12h20M2 7h5M2 17h5M17 17h5M17 7h5"/>',
    "out": '<path d="M7 17L17 7M8 7h9v9"/>',
    "share": '<circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><path d="M8.59 13.51l6.83 3.98M15.41 6.51l-6.82 3.98"/>',
    "back": '<path d="M15 18l-6-6 6-6"/>',
}


def icon(name: str, size: int = 20) -> str:
    return (f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
            f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{ICONS[name]}</svg>')


def safe(u):
    return u if isinstance(u, str) and re.match(r"https?://", u) else None


def gcal(e: dict, start: dt.datetime, end: dt.datetime) -> str:
    dates = (f"{start:%Y%m%d}/{start + dt.timedelta(days=1):%Y%m%d}" if e.get("all_day") else f"{utc(start)}/{utc(end)}")
    q = {"action": "TEMPLATE", "text": e["title"], "dates": dates,
         "location": ", ".join(x for x in (place(e), e.get("hall"), "Banjaluka") if x),
         "details": (e.get("description") or "") + (f"\n\n{e['url']}" if safe(e.get("url")) else "")}
    return "https://calendar.google.com/calendar/render?" + urllib.parse.urlencode(q)


def ics(e: dict, start: dt.datetime, end: dt.datetime, page_url: str) -> str:
    x = lambda s: str(s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//kuda//Banjaluka//SR", "CALSCALE:GREGORIAN", "BEGIN:VEVENT",
             f"UID:{e['id']}@kudaugrad.com", f"DTSTAMP:{utc(dt.datetime.now(dt.timezone.utc))}",
             f"DTSTART;VALUE=DATE:{start:%Y%m%d}" if e.get("all_day") else f"DTSTART:{utc(start)}",
             f"DTEND;VALUE=DATE:{start + dt.timedelta(days=1):%Y%m%d}" if e.get("all_day") else f"DTEND:{utc(end)}",
             f"SUMMARY:{x(e['title'])}", f"LOCATION:{x(', '.join(v for v in (place(e), e.get('hall'), 'Banjaluka') if v))}",
             f"URL:{page_url}", f"DESCRIPTION:{x(e.get('description'))}", "END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(lines) + "\r\n"


def price_value(price: str | None):
    if not price:
        return None
    if fold(price).startswith("ulaz slobodan"):
        return 0
    m = re.search(r"(\d+(?:[.,]\d+)?)", price)
    return float(m.group(1).replace(",", ".")) if m else None


def schema(e: dict, start: dt.datetime, end: dt.datetime | None, page_url: str, og: str | None) -> dict:
    data = {
        "@context": "https://schema.org", "@type": SCHEMA_TYPE.get(e.get("category"), "Event"),
        "name": e["title"], "url": page_url,
        "startDate": start.date().isoformat() if e.get("all_day") else start.isoformat(),
        "eventStatus": "https://schema.org/EventScheduled",
        "eventAttendanceMode": "https://schema.org/OfflineEventAttendanceMode",
        "location": {"@type": "Place", "name": ", ".join(x for x in (place(e), e.get("hall")) if x),
                     "address": {"@type": "PostalAddress", "addressLocality": "Banja Luka", "addressCountry": "BA"}},
        "organizer": {"@type": "Organization", "name": e.get("organizer") or e.get("source")},
    }
    if end and not e.get("all_day"):
        data["endDate"] = end.isoformat()
    if og:
        data["image"] = [og]
    if e.get("description"):
        data["description"] = clip(e["description"], 300)
    offer_url = safe(e.get("ticket_url")) or safe(e.get("url"))
    value = price_value(e.get("price"))
    if offer_url or value is not None:
        offer = {"@type": "Offer", "url": offer_url or page_url, "priceCurrency": "BAM"}
        if value is not None:
            offer["price"] = value
        data["offers"] = offer
    return data


GOATCOUNTER = '<script data-goatcounter="https://kudaugrad.goatcounter.com/count" async src="//gc.zgo.at/count.js"></script>'  # visitor stats, no cookies
# The site as a phone app: "add to home screen" gives it its own icon, and sw.js keeps the program for offline use
APP_HEAD = """<link rel="manifest" href="/manifest.webmanifest">
<meta name="apple-mobile-web-app-title" content="kuda.">
<script>if ("serviceWorker" in navigator) addEventListener("load", () => navigator.serviceWorker.register("/sw.js").catch(() => {}));</script>"""
MANIFEST = {
    "id": "/", "name": "kuda. — kultura u Banjaluci", "short_name": "kuda.", "description": TAGLINE, "lang": "sr-Latn",
    "start_url": "/", "scope": "/", "display": "standalone", "background_color": "#FFFFFF", "theme_color": "#FFFFFF",
    "categories": ["entertainment", "events", "lifestyle"],
    "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
              {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
              {"src": "/icon-maskable.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
    "shortcuts": [{"name": name, "url": f"/{kind}/", "icons": [{"src": "/icon-192.png", "sizes": "192x192"}]}
                  for kind, name in (("danas", "Danas"), ("vikend", "Vikend"), ("besplatno", "Besplatno"))],
}


# How the reader sees the site, set before anything is drawn: the same block as in index.html (keep the two alike).
LOOK_HEAD = """<script>
  // How the reader sees the site, set before anything is drawn (the same in build.py's head()): light, or dark when Tamna
  // was chosen in the footer; with Ćirilica (the header's Ћир) the page stays hidden until look.js has turned its text
  // Cyrillic (at most 1.5 s, in case look.js doesn't load).
  window.KUDA_LOOK = (function () {
    var root = document.documentElement, q = new URLSearchParams(location.search);
    var mem = function (k, v) { try { if (v === undefined) return localStorage.getItem(k); if (v) localStorage.setItem(k, v); else localStorage.removeItem(k); } catch (e) { return null; } };
    if (/^(tamna|svijetla)$/.test(q.get("tema") || "")) mem("kuda.tema", q.get("tema"));  // a link can choose too
    if (/^(cirilica|latinica)$/.test(q.get("pismo") || "")) mem("kuda.pismo", q.get("pismo"));
    var tema = function () { return mem("kuda.tema") === "tamna" ? "tamna" : "svijetla"; };  // light unless Tamna was chosen
    var paint = function () {
      var dark = tema() === "tamna";
      root.classList.toggle("dark", dark);
      var m = document.querySelector('meta[name="theme-color"]'); if (m) m.content = dark ? "#121211" : "#FFFFFF";
    };
    paint();
    var cyr = mem("kuda.pismo") === "cirilica";
    if (cyr) { root.classList.add("cyr", "cyr-wait"); root.lang = "sr-Cyrl"; setTimeout(function () { root.classList.remove("cyr-wait"); }, 1500); }
    return { cyr: cyr, mem: mem, tema: tema, paint: paint };
  })();
</script>"""

DARK_CSS = """
html.dark{color-scheme:dark;--ink:#F2F2EC;--muted:#A4A49B;--line:#2A2A26;--line-strong:#3A3A35;--soft:#1B1B19;--soft-2:#232320;--accent:#FF6A26}
html.dark body,html.dark .btn,html.dark .tab,html.dark .lists .save{background:#121211}
html.dark .btn.primary{color:#121211}
html.dark .tab[aria-current]{background:#2A1810;border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent);color:#fff}
html.dark .lists .tag.free{background:#16351F;color:#BDE5C8}html.dark .lists .tag.promo{background:#46200D;color:#FFC6A8}
html.dark footer{background:#0A0A09;color:#F2F2EC;border-top:1px solid var(--line)}
html.dark .hero figcaption{background:rgba(18,18,17,.85);color:#F2F2EC}
html.dark :focus-visible{outline-color:#7D93FF}
html.cyr-wait body{visibility:hidden}
footer .look{margin-top:14px;font-size:13px;color:#8E8E86}
footer .look button{display:inline-flex;align-items:center;min-height:32px;padding:0 2px;border:0;background:none;color:#B5B5AD;font:inherit;text-decoration:underline;text-underline-offset:3px;cursor:pointer}
footer .look button[aria-pressed=true]{color:#fff;font-weight:700;text-decoration:none}
"""

LOOK_SWITCHES = ('<p class="look"><span>Tema:</span> <button type="button" data-tema="svijetla">Svijetla</button> · '
                 '<button type="button" data-tema="tamna">Tamna</button></p>')


def head(title: str, description: str, url: str, image: str, prefix: str, extra: str = "") -> str:
    return f"""<!DOCTYPE html>
<html lang="sr-Latn">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<meta name="description" content="{esc(description)}">
<link rel="canonical" href="{esc(url)}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="kuda.">
<meta property="og:locale" content="sr_RS">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(description)}">
<meta property="og:url" content="{esc(url)}">
<meta property="og:image" content="{esc(image)}">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta name="twitter:card" content="summary_large_image">
<meta name="theme-color" content="#FFFFFF">
{LOOK_HEAD}
<link rel="icon" href="{prefix}favicon-32.png" sizes="32x32" type="image/png">
<link rel="apple-touch-icon" href="{prefix}apple-touch-icon.png">
{APP_HEAD}
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="{FONTS.replace('&', '&amp;')}">
<link rel="stylesheet" href="{prefix}assets/event.css">
{GOATCOUNTER}
{extra}</head>"""


def mailto(subject: str, body: str = "") -> str:
    return f"mailto:{CONTACT}?subject={urllib.parse.quote(subject)}" + (f"&body={urllib.parse.quote(body)}" if body else "")


def footer(sources: list) -> str:
    return f"""<footer><div class="wrap"><span class="logo">kuda<span>.</span></span>
<p>Nezavisni vodič kroz kulturu Banjaluke. Podaci se preuzimaju sa zvaničnih stranica ustanova, a svaki događaj vodi na izvor.</p>
<p class="links"><a href="/danas/">Danas</a> · <a href="/vikend/">Vikend</a> · <a href="/besplatno/">Besplatno</a> · <a href="/mapa/">Mapa</a> · <a href="/dodaj/">Dodaj događaj</a> · <a href="/#app">Aplikacija</a> · Kontakt: <a href="mailto:{CONTACT}">{CONTACT}</a></p>
<p>Izvori: {esc(" · ".join(sources))}</p>{LOOK_SWITCHES}</div></footer>
<script src="/look.js"></script>"""


def event_page(e: dict, others: list, sources: list, twins: list = ()) -> str:
    """twins: the same film that day at the other cinema (or another screening of it, e.g. "pauza 15 min")."""
    start, end = dt.datetime.fromisoformat(e["start"]), dt.datetime.fromisoformat(e["end"]) if e.get("end") else None
    end_or_guess = end or start + dt.timedelta(hours=2)
    page_url = f"{SITE_URL}/{e['page']}"
    og = f"{SITE_URL}/{e['og']}" if e.get("og") else f"{SITE_URL}/og.png"
    shows = e.get("showtimes") or []
    span = bool(end) and end - start > dt.timedelta(days=1)  # runs over several days, e.g. an exhibition
    when = ("Projekcije: " + ", ".join(s["time"] for s in shows) if shows else
            "Termini još nisu objavljeni" if e.get("kind") == "kino" and e.get("all_day") else  # tab "Uskoro"
            ("" if e.get("all_day") or start < dt.datetime.now(start.tzinfo) else
             ("Otvaranje u " if e.get("category") == "Izložbe" else "Početak u ") + f"{start:%H:%M}") if span else
            "Početak na sajtu izvora" if e.get("all_day") else
            f"{start:%H:%M}" + (f"–{end:%H:%M}" if end and end.date() == start.date() else ""))
    where = ", ".join(x for x in (place(e), e.get("hall")) if x)
    title = f"{e['title']} · {short_date(start)}{'' if e.get('all_day') or shows else f', {start:%H:%M}'} · {place(e)}"
    description = clip(e.get("description") or f"{e.get('category', '')} · {where} · {long_date(start)}", 155)
    url, ticket = safe(e.get("url")), safe(e.get("ticket_url"))
    bg, fg = TILE.get(e.get("category"), ("#0F0F0F", "#FFFFFF"))
    spot = f' style="object-position:{e["focus_l"]}"' if e.get("focus_l") else ""
    shots = [g for g in e.get("gallery") or [] if isinstance(g, dict)] if e.get("large") else []
    picture = (f'<img src="../../{esc(e["large"])}" srcset="{esc(srcset(e, True, "../../"))}" '
               f'sizes="(min-width: 960px) 600px, 100vw" alt="" width="1400" height="800" fetchpriority="high"{spot}>'
               if e.get("large") else
               f'<img class="bg" src="{esc(e["image"])}" alt="" aria-hidden="true" referrerpolicy="no-referrer">'
               f'<img class="fg" src="{esc(e["image"])}" alt="" referrerpolicy="no-referrer">' if safe(e.get("image")) else "")
    hall = f"<span>{esc(e.get('hall'))}</span>" if e.get("hall") else ""
    on_map = f'<a class="onmap" href="/mapa/#{esc(e["map"])}">Vidi na mapi</a>' if e.get("map") else ""
    facts = [f'<li>{icon("cal")}<div><b>{esc(date_range(start, end) if span else long_date(start))}</b>{f"<span>{esc(when)}</span>" if when else ""}</div></li>',
             f'<li>{icon("pin")}<div><b>{esc(place(e))}</b>{hall}</div>{on_map}</li>']
    if e.get("genre") or e.get("duration"):
        duration = f"<span>{esc(e.get('duration'))}</span>" if e.get("duration") else ""
        facts.append(f'<li>{icon("film")}<div><b>{esc(e.get("genre") or "Film")}</b>{duration}</div></li>')
    spans = "".join(f"<span>{esc(s)}</span>" for s in (f"Uzrast {e['age']}" if e.get("age") else None, e.get("note")) if s)
    facts.append(f'<li>{icon("ticket")}<div><b>{esc(e.get("price") or "Cijena na sajtu izvora")}</b>{spans}</div></li>')
    if e.get("organizer"):
        facts.append(f'<li>{icon("user")}<div><b>{esc(e["organizer"])}</b><span>Organizator</span></div></li>')
    actions = []
    if ticket:
        actions.append(f'<a class="btn primary" href="{esc(ticket)}" target="_blank" rel="noopener" '
                       f'data-goatcounter-click="karte/{esc(e["id"])}" data-goatcounter-title="{esc(e["title"])}">Karte {icon("out", 16)}</a>')
    if url:
        actions.append(f'<a class="btn{"" if ticket else " primary"}" href="{esc(url)}" target="_blank" rel="noopener" '
                       f'data-goatcounter-click="izvor/{esc(e["id"])}" data-goatcounter-title="{esc(e["title"])}">Više na sajtu izvora {icon("out", 16)}</a>')
    actions.append(f'<a class="btn" href="kalendar.ics" download>{icon("cal")}Dodaj u kalendar</a>')
    actions.append(f'<a class="btn" href="{esc(gcal(e, start, end_or_guess))}" target="_blank" rel="noopener">Google Kalendar {icon("out", 16)}</a>')
    actions.append(f'<button class="btn" type="button" data-share>{icon("share", 18)}<span>Podijeli</span></button>')
    blocks = []
    if shows:  # Palas's times come without ticket links: plain chips, under "Projekcije"
        label = lambda s: esc(" · ".join(x for x in (s.get("time"), s.get("hall"), s.get("format")) if x))
        blocks.append(f'<div><h2 class="mini">{"Karte za projekciju" if any(safe(s.get("ticket")) for s in shows) else "Projekcije"}'
                      '</h2><div class="chips">' + "".join(
            f'<a class="chip" href="{esc(safe(s["ticket"]))}" target="_blank" rel="noopener">{label(s)}</a>' if safe(s.get("ticket"))
            else f'<span class="chip">{label(s)}</span>' for s in shows) + "</div></div>")
    if twins:
        extra = lambda o: o["title"][len(o["film"]):].strip(" –—-") if o.get("film") and o["title"] != o["film"] else ""
        blocks.append('<div><h2 class="mini">Isti film tog dana</h2><div class="chips">' + "".join(
            f'<a class="chip" href="../../{esc(o["page"])}">'
            f'{esc(" · ".join(x for x in (cinema(o), extra(o), ", ".join(s["time"] for s in o.get("showtimes") or [])
                                         or ("termini uskoro" if o.get("all_day") else "")) if x))}</a>'
            for o in twins) + "</div></div>")
    if others:
        label = "Drugi dani" if shows else "Druga izvođenja"
        blocks.append(f'<div><h2 class="mini">{label}</h2><div class="chips">' + "".join(
            f'<a class="chip" href="../../{esc(o["page"])}">{esc(short_date(dt.datetime.fromisoformat(o["start"])))}'
            f'{"" if o.get("all_day") or o.get("showtimes") else " · " + dt.datetime.fromisoformat(o["start"]).strftime("%H:%M")}</a>'
            for o in others) + "</div></div>")
    source_link = f' · <a href="{esc(url)}" target="_blank" rel="noopener">originalna objava</a>' if url else ""
    tmdb = (" Poster i fotografija filma: TMDB. This product uses the TMDB API but is not endorsed or certified by TMDB."
            if e.get("image_credit") == "TMDB" else "")
    fix = mailto(f"Ispravka: {e['title']} ({short_date(start)})", f"Događaj: {page_url}\n\nŠta treba ispraviti:\n")
    blocks.append(f'<p class="source">Izvor: <b>{esc(e.get("source"))}</b>{source_link}. Podaci se preuzimaju automatski, '
                  f'pa konačne informacije provjeri kod izvora.{tmdb} Nešto nije tačno? <a href="{esc(fix)}">Javi nam</a>.</p>')
    jsonld = json.dumps(schema(e, start, end, page_url, og), ensure_ascii=False).replace("</", "<\\/")
    return head(title, description, page_url, og, "../../", f'<script type="application/ld+json">{jsonld}</script>\n') + f"""
<body>
<header class="top"><div class="wrap bar"><a class="logo" href="../../" aria-label="kuda. — svi događaji">kuda<span>.</span></a>
<span class="city">Banjaluka</span><a class="back" href="../../">{icon("back", 18)}Svi događaji</a></div></header>
<main class="wrap event">
<figure class="hero"><div class="tile" style="background:{bg};color:{fg}" aria-hidden="true">{esc(e['title'])}</div>{carousel(picture, shots) if shots else picture}
{f'<figcaption>Foto: {esc(e.get("image_credit") or e.get("source"))}</figcaption>' if picture else ''}</figure>
<div class="body">
<div><p class="eyebrow">{esc(e.get('category'))}</p><h1>{esc(e['title'])}</h1></div>
{f'<p class="desc clamp" id="desc">{esc(credits(e["description"]))}</p><button class="more" type="button" data-more aria-expanded="false" aria-controls="desc" hidden>Prikaži više</button>' if e.get("description") else ""}
<ul class="facts">{''.join(facts)}</ul>
<div class="actions">{''.join(actions)}</div>
{''.join(blocks)}
</div>
</main>
{footer(sources)}
<script>
document.querySelector("[data-share]").addEventListener("click", async (ev) => {{
  const label = ev.currentTarget.querySelector("span");
  try {{
    if (navigator.share) {{ await navigator.share({{ title: document.title, url: location.href }}); return; }}
    await navigator.clipboard.writeText(location.href);
    label.textContent = "Link je kopiran";
  }} catch (_) {{ /* cancelled */ }}
}});
const desc = document.getElementById("desc"), more = document.querySelector("[data-more]");
if (desc && more) {{
  more.hidden = desc.scrollHeight <= desc.clientHeight + 2;
  more.addEventListener("click", () => {{
    const open = !desc.classList.toggle("clamp");
    more.textContent = open ? "Prikaži manje" : "Prikaži više";
    more.setAttribute("aria-expanded", String(open));
  }});
}}
document.addEventListener("error", (ev) => {{ if (ev.target.tagName === "IMG") ev.target.remove(); }}, true);
document.querySelectorAll(".slides").forEach((box) => {{  // the dots follow the swipe, and take you to a picture
  const dots = [...box.parentNode.querySelectorAll(".dots button")];
  box.addEventListener("scroll", () => {{
    const at = Math.round(box.scrollLeft / box.clientWidth);
    dots.forEach((d, i) => d.setAttribute("aria-current", String(i === at)));
  }}, {{ passive: true }});
  dots.forEach((d, i) => d.addEventListener("click", () => box.scrollTo({{ left: i * box.clientWidth, behavior: "smooth" }})));
}});
</script>
</body>
</html>
"""


def not_found_page(sources: list) -> str:
    return head("kuda. — stranica ne postoji", TAGLINE, SITE_URL + "/", SITE_URL + "/og.png", "/") + f"""
<body>
<header class="top"><div class="wrap bar"><a class="logo" href="/">kuda<span>.</span></a><span class="city">Banjaluka</span></div></header>
<main class="wrap event" style="display:block;padding-top:48px">
<p class="eyebrow">Greška 404</p><h1>Ovaj događaj je prošao ili stranica ne postoji.</h1>
<p class="orig" style="margin-top:14px">Pogledaj šta se dešava danas i narednih dana.</p>
<p style="margin-top:24px"><a class="btn primary" href="/">Svi događaji</a></p>
</main>
{footer(sources)}
</body>
</html>
"""

def add_page(form: str | None, sources: list) -> str:
    """kudaugrad.com/dodaj, a short address for organizers: it leads to the form, or to the mail until there is one."""
    action = (f'<a class="btn primary" href="{esc(form)}">Otvori formu {icon("out", 16)}</a>' if form else
              f'<a class="btn primary" href="{esc(mailto("Novi događaj"))}">Pošalji na {CONTACT}</a>')
    return head("Dodaj događaj — kuda.", "Pošalji kulturni događaj u Banjaluci, objavljujemo ga na kudaugrad.com.",
                SITE_URL + "/dodaj/", SITE_URL + "/og.png", "/") + f"""
<body>
<header class="top"><div class="wrap bar"><a class="logo" href="/">kuda<span>.</span></a><span class="city">Banjaluka</span><a class="back" href="/">{icon("back", 18)}Svi događaji</a></div></header>
<main class="wrap event" style="display:block;padding-top:48px">
<p class="eyebrow">Za organizatore</p><h1>Dodaj događaj</h1>
<p class="orig" style="margin-top:14px">Pošalji kulturni događaj u Banjaluci: predstavu, koncert, izložbu, projekciju ili promociju. Objavljujemo ga kad ga pregledamo, obično za dan-dva.</p>
<p style="margin-top:24px">{action}</p>
<h2 style="margin:40px 0 10px;font:800 22px/1.15 var(--display)">Kratka pravila</h2>
<ul class="orig" style="margin:0;padding-left:20px;line-height:1.6">
<li>Samo kultura u Banjaluci: pozorište, koncerti, film, izložbe, promocije i razgovori.</li>
<li>Pošalji najmanje 5 dana prije događaja, da stignemo da ga objavimo i podijelimo.</li>
<li>Treba nam: šta, kad, gdje, koliko košta, gdje se kupuju karte i plakat.</li>
<li>Biramo šta objavljujemo i možemo skratiti ili urediti opis.</li>
<li>Objava je besplatna. Bez sitnih slova, osim ovih.</li>
</ul>
<p class="orig" style="margin-top:18px">Plakat, ispravke i pitanja: <a href="mailto:{CONTACT}">{CONTACT}</a></p>
</main>
{footer(sources)}
</body>
</html>
"""

# ------------------------------------------------------------------ lists: kudaugrad.com/danas, /vikend, /besplatno
# Plain pages with the events of those days, so Google finds kuda. for "šta ima danas u Banjaluci" and the like,
# and so a story or a bio can link straight to today's, the weekend's or the free events.

LISTS = (("danas", "Danas"), ("vikend", "Vikend"), ("besplatno", "Besplatno"))

LIST_CSS = """
.lists{padding-top:24px;padding-bottom:56px}
.lists h1{margin-top:6px}
.tabs{display:flex;flex-wrap:wrap;gap:8px;margin:18px 0 0}
.tab{display:inline-flex;align-items:center;min-height:44px;padding:0 15px;border:1px solid var(--line-strong);border-radius:999px;background:#fff;font-size:14px;font-weight:600;text-decoration:none}
.tab[aria-current]{background:var(--ink);border-color:var(--ink);color:#fff}
.intro{margin:16px 0 0;max-width:680px;font-size:16px;line-height:1.55;color:var(--muted)}
.updated{margin:6px 0 0;font-size:13px;color:var(--muted)}
.lists .group{margin-top:28px}
.lists .group h2{margin:0 0 2px;display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 10px;font:800 24px/1.1 var(--display);letter-spacing:-.02em}
.lists .group h2 span{font:600 14px/1.4 var(--text);letter-spacing:0;color:var(--muted)}
.lists .grid{display:grid;grid-template-columns:1fr}
.lists .card{position:relative;display:flex;align-items:center;gap:14px;min-width:0;padding:12px 0;border-top:1px solid var(--line)}
.lists .grid>.card:first-child{border-top:0}
.lists .thumb{position:relative;flex:none;width:84px;aspect-ratio:1;border-radius:12px;overflow:hidden;background:var(--soft-2)}
.lists .thumb img,.lists .kthumb img,.lists .nthumb img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;transition:transform .4s ease}
.lists .card:hover .thumb img{transform:scale(1.03)}
.lists .card-body{display:flex;flex:1;align-items:center;gap:8px;min-width:0}
.lists .card-text{flex:1;min-width:0}
.lists .when{margin:0;font-size:12px;font-weight:600;color:var(--muted)}
.lists .card h3{margin:2px 0 0;font:700 17px/1.2 var(--display);letter-spacing:-.01em}
.lists .card h3 a,.lists .kcard h4 a,.lists .ncard h3 a{text-decoration:none}
.lists .card h3 a::after,.lists .kcard h4 a::after,.lists .ncard h3 a::after{content:"";position:absolute;inset:0}
.lists .card h3 a:hover{text-decoration:underline;text-decoration-thickness:2px;text-underline-offset:3px}
.lists .where{margin:2px 0 0;overflow:hidden;white-space:nowrap;text-overflow:ellipsis;font-size:13px;color:var(--muted)}
.lists .tags{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
.lists .tag{padding:2px 9px;border-radius:999px;background:var(--soft-2);font-size:12px;font-weight:600}
.lists .tag.free{background:#E3F4E8;color:#14532D}
.lists .tag.promo{background:#FFE4D6;color:#8A2C00}
.lists .save{position:relative;z-index:1;flex:none;display:inline-flex;align-items:center;justify-content:center;width:44px;height:44px;padding:0;border:1px solid var(--line-strong);border-radius:50%;background:#fff;color:var(--ink);cursor:pointer}
.lists .save[aria-pressed="true"] svg{fill:currentColor}
.lists .tile{position:absolute;inset:0;overflow:hidden;padding:0;font:inherit;letter-spacing:0}
.lists .tile:has(~ img){opacity:0}
.lists .tile::after{content:"";position:absolute;background:currentColor}
.lists .tile span{position:absolute;left:7px;right:7px;top:5px;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere;padding-top:.14em;font:800 12px/.95 var(--display);letter-spacing:-.02em;text-transform:uppercase}
.lists .m-circle::after{width:48%;aspect-ratio:1;right:-6%;bottom:-16%;border-radius:50%}
.lists .m-arch::after{left:20%;right:20%;bottom:0;height:44%;border-radius:999px 999px 0 0}
.lists .m-stripes::after{left:0;right:0;bottom:0;height:42%;background:repeating-linear-gradient(180deg,currentColor 0 6px,transparent 6px 18px)}
.lists .m-dots::after{left:0;right:0;bottom:0;height:44%;background:radial-gradient(circle,currentColor 2.5px,transparent 3px) 0 0/16px 16px}
.lists .kino{margin-top:16px}
.lists .grid+.kino{padding-top:14px;border-top:1px solid var(--line)}
.lists .kino h3{margin:0 0 10px;display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 8px;font:700 18px/1.2 var(--display)}
.lists .kino h3 span{font:500 13px/1.4 var(--text);color:var(--muted)}
.lists .kino+.kino{padding-top:14px;border-top:1px solid var(--line)}
.lists .group>.next-row{margin-top:10px}
.lists .kino-row,.lists .next-row{display:flex;gap:12px;overflow-x:auto;scrollbar-width:none;margin:0 -16px;padding:0 16px 4px}
.lists .kino-row::-webkit-scrollbar,.lists .next-row::-webkit-scrollbar{display:none}
.lists .kcard{position:relative;flex:none;width:116px}
.lists .kthumb{position:relative;aspect-ratio:2/3;border-radius:12px;overflow:hidden;background:var(--soft-2)}
.lists .kcard h4{margin:8px 0 0;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;font:700 14px/1.2 var(--display)}
.lists .ktimes{margin:2px 0 0;font-size:12px;color:var(--muted)}.lists .ktimes b{font-weight:700;color:var(--ink)}
.lists .ncard{position:relative;flex:none;width:168px}
.lists .nthumb{position:relative;aspect-ratio:4/3;border-radius:14px;overflow:hidden;background:var(--soft-2)}
.lists .nthumb .tile span{left:14px;right:14px;top:12px;font-size:17px}
.lists .ncard .when{margin-top:10px}
.lists .ncard h3{margin:2px 0 0;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;font:700 15px/1.2 var(--display);letter-spacing:-.01em}
.empty{margin:28px 0 0;padding:16px;border-radius:14px;background:var(--soft);font-size:16px}
.cta{display:flex;flex-wrap:wrap;gap:10px;margin:40px 0 0}
@media(min-width:720px){.lists{padding-top:36px}.lists .group{margin-top:44px}.lists .group h2{margin-bottom:18px;font-size:32px}
.lists .grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:32px 24px}
.lists .card{flex-direction:column;align-items:stretch;gap:0;padding:0;border-top:0}
.lists .thumb{width:auto;aspect-ratio:4/3;border-radius:16px}.lists .thumb .tile span{left:14px;right:14px;top:8px;font-size:22px}
.lists .card-body{align-items:flex-start;margin-top:12px}.lists .when{font-size:13px}.lists .card h3{margin-top:4px;font-size:20px}
.lists .where{white-space:normal;font-size:14px}.lists .kino{margin-top:28px}
.lists .kino-row,.lists .next-row{margin:0;padding:0 0 8px;scrollbar-width:thin}.lists .kcard{width:140px}.lists .ncard{width:200px}}
@media(min-width:960px){.lists .grid{grid-template-columns:repeat(3,minmax(0,1fr))}}
"""

MOTIF = {"Pozorište": "arch", "Muzika": "circle", "Izložbe": "stripes", "Film": "circle", "Kino": "circle",
         "Za djecu": "dots", "Razgovori": "dots", "Ostalo": "circle"}
HEART = ('<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
         'stroke-linejoin="round" aria-hidden="true"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 '
         '7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/></svg>')
# the hearts work like on the home page: the same list in the browser (kuda.saved), so a heart here shows there too
SAVE_JS = """(() => {
  let saved; try { saved = new Set(JSON.parse(localStorage.getItem("kuda.saved") || "[]")); } catch (_) { saved = new Set(); }
  const show = () => document.querySelectorAll("[data-save]").forEach((b) => {
    const on = saved.has(b.dataset.save);
    b.setAttribute("aria-pressed", on);
    b.setAttribute("aria-label", (on ? "Ukloni iz sačuvanih: " : "Sačuvaj: ") + b.dataset.title);
  });
  show();
  document.addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-save]");
    if (!b) return;
    ev.preventDefault();
    saved.has(b.dataset.save) ? saved.delete(b.dataset.save) : saved.add(b.dataset.save);
    try { localStorage.setItem("kuda.saved", JSON.stringify([...saved])); } catch (_) { /* storage blocked */ }
    show();
  });
  document.addEventListener("error", (ev) => { if (ev.target.tagName === "IMG") ev.target.remove(); }, true);
})();"""


def _day_name(d: dt.date) -> str:
    return f"{DAYS[d.weekday()]}, {d.day}. {MONTHS[d.month - 1]}"


def _kino(e: dict) -> bool:
    return e.get("kind") == "kino" or e.get("category") == "Kino"


def carousel(first: str, shots: list) -> str:
    """The event's picture, then its other pictures, swiped through in the same box; the dots say where you are."""
    slides = "".join(
        f'<div class="slide"><img src="../../{esc(g["m"])}" srcset="../../{esc(g["m"])} 1000w, ../../{esc(g["l"])} 1600w" '
        f'sizes="(min-width: 960px) 600px, 100vw" alt="" loading="lazy" decoding="async"'
        + (f' style="object-position:{g["f"]}"' if g.get("f") else "") + "></div>" for g in shots)
    dots = "".join(f'<button type="button" aria-label="Fotografija {i + 1}" aria-current="{"true" if not i else "false"}"></button>'
                   for i in range(len(shots) + 1))
    return f'<div class="slides"><div class="slide">{first}</div>{slides}</div><div class="dots">{dots}</div>'


def _media(e: dict) -> str:
    """The picture with the colour tile behind it, as on the home page (the tile shows when there is no picture)."""
    bg, fg = TILE.get(e.get("category"), TILE["Ostalo"])
    img = f'/{e["thumb"]}' if e.get("thumb") else e.get("image") if str(e.get("image") or "").startswith(("https://", "http://")) else ""
    sizes = srcset(e, False, "/")
    more = (f' srcset="{esc(sizes)}" sizes="(min-width: 960px) 344px, (min-width: 720px) 45vw, 84px"' if sizes else "") + (
        f' style="object-position:{e["focus"]}"' if e.get("focus") else "")
    return (f'<div class="tile m-{MOTIF.get(e.get("category"), "circle")}" style="background:{bg};color:{fg}" aria-hidden="true">'
            f'<span>{esc(e["title"])}</span></div>'
            + (f'<img src="{esc(img)}"{more} alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer">' if img else ""))


def _card(e: dict) -> str:
    start, end = _times(e)
    if _runs(e):  # the opening day of an exhibition and the like
        when = ("" if e.get("all_day") else f"Otvaranje {start:%H:%M} · ") + f"do {end.day}. {MON_SHORT[end.month - 1]}"
    else:
        when = "cijeli dan" if e.get("all_day") else f"{start:%H:%M}"
    tags = ([f'<span class="tag{" free" if _free(e) else ""}">{esc(e["price"])}</span>'] if e.get("price") else []) \
        + ([f'<span class="tag">{esc(e["age"])}</span>'] if e.get("age") else []) \
        + ([f'<span class="tag promo">{esc(e["promo"])}</span>'] if e.get("promo") else [])
    where = " · ".join(v for v in (place(e), e.get("hall")) if v)
    return (f'<article class="card"><div class="thumb">{_media(e)}</div><div class="card-body"><div class="card-text">'
            f'<p class="when">{esc(when)} · {esc(e.get("category") or "Ostalo")}</p>'
            f'<h3><a href="/{esc(e["page"])}">{esc(e["title"])}</a></h3><p class="where">{esc(where)}</p>'
            + (f'<div class="tags">{"".join(tags)}</div>' if tags else "")
            + f'</div><button class="save" type="button" data-save="{esc(e["id"])}" data-title="{esc(e["title"])}" '
              f'aria-pressed="false" aria-label="Sačuvaj: {esc(e["title"])}">{HEART}</button></div></article>')


def _film_card(group: list, named: bool) -> str:
    """One film on one day: its poster once, then a line a cinema ("Palas 18:45 · 21:15"; the name when two show)."""
    e = group[0]
    look = next((x for x in group if x.get("thumb") or safe(x.get("image"))), e)
    by: dict = {}
    for x in group:
        times = [s["time"] for s in x.get("showtimes") or [] if s.get("time")] or ([] if x.get("all_day") else [f"{_times(x)[0]:%H:%M}"])
        by.setdefault(cinema(x), set()).update(times)
    lines = "".join(f'<p class="ktimes">{f"<b>{esc(c)}</b> " if named else ""}{esc(" · ".join(sorted(by[c])))}</p>' for c in sorted(by))
    return (f'<article class="kcard"><div class="kthumb">{_media(look)}</div><h4><a href="/{esc(e["page"])}">{esc(film_of(e))}</a></h4>'
            f'{lines}</article>')


def _run_card(e: dict) -> str:
    end = _times(e)[1]
    return (f'<article class="ncard"><div class="nthumb">{_media(e)}</div><p class="when">do {end.day}. {MON_SHORT[end.month - 1]}</p>'
            f'<h3><a href="/{esc(e["page"])}">{esc(e["title"])}</a></h3><p class="where">{esc(place(e))}</p></article>')


def _running_label(items: list) -> str:
    n = len(items)
    if all(e.get("category") == "Izložbe" for e in items):
        return f"{n} {_plural(n, 'izložba', 'izložbe', 'izložbi')}"
    return f"{n} {_plural(n, 'događaj', 'događaja', 'događaja')}"


def _rows(running: list, films: list) -> str:
    """The home page's two swipe rows under a day: "U toku" and "U kinu"."""
    html = ""
    if running:
        html += (f'<div class="kino"><h3>U toku<span>{esc(_running_label(running))}</span></h3>'
                 f'<div class="next-row run-row">{"".join(_run_card(e) for e in running)}</div></div>')
    if films:  # a list of films, each the day's screenings of one film at one or both cinemas
        names = sorted({cinema(e) for g in films for e in g})
        cinemas = " i ".join(names) if len(names) > 1 else ", ".join(dict.fromkeys(place(g[0]) for g in films))
        html += (f'<div class="kino"><h3>U kinu<span>{esc(cinemas)} · {len(films)} {_plural(len(films), "film", "filma", "filmova")}'
                 f'</span></h3><div class="kino-row">{"".join(_film_card(g, len(names) > 1) for g in films)}</div></div>')
    return html


def list_page(kind: str, events: list, today: dt.date, updated: str, sources: list) -> str:
    if kind == "danas":
        days = [today]
    elif kind == "vikend":  # Friday to Sunday; from Friday on, what is left of it
        first = today + dt.timedelta(days=4 - today.weekday()) if today.weekday() < 4 else today
        days = [first + dt.timedelta(days=i) for i in range(7 - first.weekday())]
    else:
        days = [today + dt.timedelta(days=i) for i in range(7)]
    first, last = days[0], days[-1]
    by_day, films, running = {d: [] for d in days}, {d: {} for d in days}, []
    for e in events:
        if kind == "besplatno" and not _free(e):
            continue
        start, end = _times(e)
        if _kino(e):  # films get the cinema row of their day, one card a film (both cinemas' times on it)
            if start.date() in films:
                films[start.date()].setdefault(fold(film_of(e)), []).append(e)
        elif first <= start.date() <= last:
            by_day[start.date()].append(e)  # an exhibition's opening day shows the full card, as on the home page
        elif _runs(e) and start.date() < first <= end.date():
            running.append(e)  # opened earlier and still on
    running.sort(key=lambda e: _times(e)[1].replace(tzinfo=None))
    count = sum(len(v) for v in by_day.values()) + len(running)
    picks = [e["title"] for d in days for e in sorted(by_day[d], key=lambda e: -(e.get("score") or 0))][:3]
    rng = _day_name(first) if len(days) == 1 else date_range(first, last)
    word = _plural(count, "događaj", "događaja", "događaja")
    if kind == "danas":
        title, h1 = f"Šta ima danas u Banjaluci · {_day_name(today)} | kuda.", "Danas u Banjaluci"
        intro = "Pozorište, muzika, film, izložbe i program za djecu danas u Banjaluci. Klikni na događaj za detalje, karte i kalendar."
        description = f"{count} {word} danas u Banjaluci"
    elif kind == "vikend":
        title, h1 = f"Gdje za vikend u Banjaluci · {rng} | kuda.", "Vikend u Banjaluci"
        intro = "Šta raditi za vikend u Banjaluci: predstave, koncerti, filmovi, izložbe i program za djecu. Klikni na događaj za detalje i karte."
        description = f"Program za vikend u Banjaluci, {rng}"
    else:
        title, h1 = "Besplatno u Banjaluci: koncerti, izložbe, projekcije | kuda.", "Besplatno u Banjaluci"
        intro = "Kultura bez ulaznice u narednih sedam dana: koncerti, izložbe, projekcije, promocije i radionice sa slobodnim ulazom."
        description = f"{count} {_plural(count, 'besplatan događaj', 'besplatna događaja', 'besplatnih događaja')} u Banjaluci u narednih 7 dana"
    tail = " Vrijeme, mjesto i karte na jednom mjestu."
    lead = clip(description + (": " + ", ".join(picks) if picks else ""), 158 - len(tail))
    description = lead + ("" if lead.endswith("…") else ".") + tail
    groups = []
    for d in days:
        items = sorted(by_day[d], key=lambda e: (not e.get("all_day"), e["start"]))
        day_films = sorted(films[d].values(), key=lambda g: fold(film_of(g[0])))
        day_running = running if len(days) == 1 else []
        if not (items or day_films or day_running):
            continue
        if len(days) == 1:
            heading = ""  # the title above says which day
        else:
            rel = "Danas" if d == today else "Sutra" if d == today + dt.timedelta(days=1) else DAYS[d.weekday()].capitalize()
            counts = " · ".join(x for x in (f"{len(items)} {_plural(len(items), 'događaj', 'događaja', 'događaja')}" if items else "",
                                            f"{len(day_films)} {_plural(len(day_films), 'film', 'filma', 'filmova')}" if day_films else "") if x)
            heading = f'<h2>{esc(rel)}<span>{d.day}. {MONTHS[d.month - 1]} · {esc(counts)}</span></h2>'
        groups.append(f'<section class="group">{heading}'
                      + (f'<div class="grid">{"".join(_card(e) for e in items)}</div>' if items else "")
                      + _rows(day_running, day_films) + "</section>")
    if running and len(days) > 1:
        label = "Izložbe sa slobodnim ulazom" if kind == "besplatno" else "U toku"
        groups.append(f'<section class="group"><h2>{label}<span>{esc(_running_label(running))}</span></h2>'
                      f'<div class="next-row run-row">{"".join(_run_card(e) for e in running)}</div></section>')
    if not groups:
        groups.append('<p class="empty">Za ove dane još nemamo događaja. <a href="/">Pogledaj sve događaje</a> '
                      'ili nam <a href="/dodaj/">pošalji događaj</a>.</p>')
    tabs = "".join(f'<a class="tab" href="/{k}/"' + (' aria-current="page"' if k == kind else "") + f">{label}</a>"
                   for k, label in LISTS)
    return head(title, description, f"{SITE_URL}/{kind}/", f"{SITE_URL}/og.png", "/") + f"""
<body>
<header class="top"><div class="wrap bar"><a class="logo" href="/" aria-label="kuda. — svi događaji">kuda<span>.</span></a>
<span class="city">Banjaluka</span><a class="back" href="/">{icon("back", 18)}Svi događaji</a></div></header>
<main class="wrap lists">
<p class="eyebrow">{esc(rng)}</p><h1>{esc(h1)}</h1>
<nav class="tabs" aria-label="Liste događaja">{tabs}</nav>
<p class="intro">{esc(intro)}</p>{f'<p class="updated">Ažurirano: {esc(updated)}</p>' if updated else ""}
{"".join(groups)}
<p class="cta"><a class="btn primary" href="/">Svi događaji i filteri</a><a class="btn" href="/dodaj/">Dodaj događaj</a></p>
</main>
{footer(sources)}
<script>{SAVE_JS}</script>
</body>
</html>
"""

# ------------------------------------------------------------------ build


def map_places() -> None:
    """The places on the city map: mapa/mjesta.json, made by the editable list of places ("Mjesta na mapi"), becomes
    mapa/mjesta.js, which the map loads. A file uploaded by hand can carry new pictures inside; they are saved here as
    files. The newest mjesta*.json counts, because a browser names a second download "mjesta (1).json"."""
    lists = []
    for f in (ROOT / "mapa").glob("mjesta*.json"):
        try:
            found = json.loads(f.read_text(encoding="utf-8"))
            lists.append((found["kad"], found["mjesta"]))
        except (ValueError, KeyError, TypeError) as ex:
            print(f"  mapa/{f.name} not read: {ex}")
    places = max(lists, key=lambda x: x[0])[1] if lists else []
    for p in places:
        picture = re.fullmatch(r"data:image/jpeg;base64,([\w+/]+=*)", p.get("s") or "", re.ASCII)
        if picture:
            name = f"{slugify(p['id'], 50)}-{hashlib.sha1(picture[1].encode()).hexdigest()[:8]}.jpg"
            (OUT / "mapa" / "slike").mkdir(exist_ok=True)
            (OUT / "mapa" / "slike" / name).write_bytes(base64.b64decode(picture[1]))
            p["s"] = f"slike/{name}"
    text = json.dumps(places, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    (OUT / "mapa" / "mjesta.js").write_text(f"window.KUDA_MJESTA={text};\n", encoding="utf-8")
    print(f"city map: {len(places)} places")


def mark_on_map(events: list) -> None:
    """e["map"]: the venue's place on the city map (mapa/mjesta.json; its field kul holds the venue's names in the
    program), so that the event can link straight to it: /mapa/#<id>. Venues that aren't on the map get no link."""
    try:
        places = json.loads((ROOT / "mapa" / "mjesta.json").read_text(encoding="utf-8"))["mjesta"]
    except (OSError, ValueError, KeyError):
        return
    spots = {fold(name).strip(): p["id"] for p in places for name in (p.get("kul") or "").split("|") if name.strip()}
    for e in events:
        spot = spots.get(fold(e.get("venue")).strip())
        if spot:
            e["map"] = spot


def main() -> int:
    data = json.loads((ROOT / "data" / "events.json").read_text(encoding="utf-8"))
    events = data.get("events", [])
    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "data").mkdir(parents=True)
    (OUT / "assets").mkdir()
    (OUT / "assets" / "event.css").write_text(CSS.strip() + "\n" + LIST_CSS.strip() + "\n" + DARK_CSS.strip() + "\n", encoding="utf-8")
    apply_image_rules(events)
    mark_on_map(events)

    made = 0
    for e in events:
        e["page"] = f"e/{slugify(e['title'], 50)}-{slugify(e['id'], 30)}/"
        e.update(pictures(e))
        made += bool(e.get("thumb"))
        e["gallery"] = gallery_pictures(e)
        if not e["gallery"]:
            del e["gallery"]
    print(f"pictures: {made} of {sum(1 for e in events if e.get('image'))} resized" + ("" if Image else " (Pillow not installed)"))

    sources = sorted({e["source"] for e in events if e.get("source")})
    groups: dict = {}
    same_day: dict = {}  # a film's screenings on one day, at both cinemas
    for e in events:
        groups.setdefault((fold(e["title"]), e.get("venue")), []).append(e)
        if e.get("kind") == "kino":
            same_day.setdefault((fold(film_of(e)), e["start"][:10]), []).append(e)
    for e in events:
        others = [o for o in groups[(fold(e["title"]), e.get("venue"))] if o is not e]
        twins = [o for o in same_day.get((fold(film_of(e)), e["start"][:10]), []) if o is not e]
        folder = OUT / e["page"]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "index.html").write_text(event_page(e, others, sources, twins), encoding="utf-8")
        start = dt.datetime.fromisoformat(e["start"])
        end = dt.datetime.fromisoformat(e["end"]) if e.get("end") else start + dt.timedelta(hours=2)
        (folder / "kalendar.ics").write_text(ics(e, start, end, f"{SITE_URL}/{e['page']}"), encoding="utf-8")

    text = json.dumps(data, ensure_ascii=False, indent=1)
    (OUT / "data" / "events.json").write_text(text, encoding="utf-8")
    (OUT / "data" / "events.js").write_text(f"window.KUDA_DATA = {text};\n", encoding="utf-8")
    shutil.copyfile(ROOT / "index.html", OUT / "index.html")
    shutil.copyfile(ROOT / "look.js", OUT / "look.js")  # the theme and Ćirilica, for every page
    (OUT / "manifest.webmanifest").write_text(json.dumps(MANIFEST, ensure_ascii=False, indent=1), encoding="utf-8")
    if (ROOT / "sw.js").exists():  # keeps the program on the phone for offline use
        shutil.copyfile(ROOT / "sw.js", OUT / "sw.js")
    (OUT / "404.html").write_text(not_found_page(sources), encoding="utf-8")
    (OUT / "dodaj").mkdir()
    (OUT / "dodaj" / "index.html").write_text(add_page(data.get("form"), sources), encoding="utf-8")
    if (ROOT / "mapa").exists():  # the city map is a ready-made page; it gets the same head parts as every other page
        shutil.copytree(ROOT / "mapa", OUT / "mapa", ignore=shutil.ignore_patterns("*.json"))
        map_places()
        page = OUT / "mapa" / "index.html"
        page.write_text(page.read_text(encoding="utf-8").replace("<!-- kuda: head -->", f"{LOOK_HEAD}\n{APP_HEAD}\n{GOATCOUNTER}"), encoding="utf-8")
    if (ROOT / "frida").exists():  # a test page: copied as it is, not linked from anywhere and left out of the sitemap
        try:
            shutil.copytree(ROOT / "frida", OUT / "frida", dirs_exist_ok=True)
        except OSError as ex:
            print(f"  frida/ not copied: {ex}")
    local_today = _local_today()
    try:
        made_at = dt.datetime.fromisoformat(data["generated_at"])
        updated = f"{DAYS[made_at.weekday()]}, {made_at:%H:%M}"
    except (KeyError, ValueError):
        updated = ""
    for kind, _ in LISTS:
        (OUT / kind).mkdir()
        (OUT / kind / "index.html").write_text(list_page(kind, events, local_today, updated, sources), encoding="utf-8")

    today = local_today.isoformat()  # Banja Luka's date, like the pages (just before midnight UTC it's the next day)
    urls = ([f"{SITE_URL}/"] + [f"{SITE_URL}/{kind}/" for kind, _ in LISTS] + [f"{SITE_URL}/dodaj/"]
            + ([f"{SITE_URL}/mapa/"] if (OUT / "mapa").exists() else []) + [f"{SITE_URL}/{e['page']}" for e in events])
    (OUT / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "".join(f"  <url><loc>{esc(u)}</loc><lastmod>{today}</lastmod></url>\n" for u in urls) + "</urlset>\n",
        encoding="utf-8")
    (OUT / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {SITE_URL}/sitemap.xml\n", encoding="utf-8")

    # keep the picture cache to what the current events use, so it doesn't grow forever
    used_src = {hashlib.sha1(e[k].encode()).hexdigest()[:24] for e in events for k in ("image", "backdrop") if e.get(k)}
    used_src |= GALLERY_KEPT
    used_out = {Path(e[k]).name for e in events for k in ("small", "thumb", "wide", "medium", "large", "og") if e.get(k)}
    used_out |= GALLERY_KEPT
    used_out |= {Path(e["thumb"]).name[:-len("-t.webp")] + ".json" for e in events if e.get("thumb")}
    for f in (CACHE / "src").glob("*") if (CACHE / "src").exists() else []:
        if f.name not in used_src:
            f.unlink()
    for f in (CACHE / "out" / "img").glob("*") if (CACHE / "out" / "img").exists() else []:
        if f.name not in used_out:
            f.unlink()

    brand_images()  # no daily numbers on it: Facebook and Viber keep old copies of share images for weeks
    print(social(events, data))
    for folder, _, files in os.walk(OUT):  # GitHub Pages refuses files that aren't readable by everyone
        os.chmod(folder, 0o755)
        for name in files:
            os.chmod(os.path.join(folder, name), 0o644)
    print(f"built {len(events)} event pages, sitemap with {len(urls)} addresses"
          + ("" if (OUT / "og.png").exists() else "; share image and icons skipped (Chrome not found)"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
