"""
Lamp: verse-of-the-day lock screen wallpaper.

GET /verse.png (-> /api/wallpaper) returns a PNG sized for the phone, with today's verse.
Query params (all optional, invalid values fall back to defaults):
  w, h        image size in px (default 1206x2622, iPhone 18 Pro; Android sizes work too)
  tz          IANA timezone for "today" (default America/Phoenix; the page fills in the phone's own)
  date        YYYY-MM-DD, the phone's date (the Shortcut can add it), overrides tz within a day
  version     YouVersion Bible id, must be in LAMP_VERSIONS (default: the first, 111 = NIV)

GET /versions.json lists the translations offered; /themes.json lists photo styles;
/status.json checks the setup; /warm is the daily cron that pre-renders common links.
  layout      classic | framed | bold | elegant | statement | sideways | lettered | orbit | keyword
              | random (a different one each day)
  theme       plain: dark | light | sepia | night  (default dark)
              art:   dawn | alpine | starlight | ocean | aurora | linen | marble  (scene changes daily)
              seasonal: advent | christmas | lent | easter;  photos: any file in backgrounds/ (e.g. haze)
              random (a different style each day)
  season      1 to switch to the church season's style during Advent, Christmas, Lent and Easter
  period      week: the same verse and art Sunday through Saturday
  plan        psalms | proverbs | promises | jesus  (instead of YouVersion's verse of the day)
  verses      your own list, e.g. verses=John 3:16; Phil 4:13-14  (one a day, looping)
  accent      hex color for the highlighted words
  screen      home: a matching Home Screen wallpaper (the background only, softened)
  font        sans (Montserrat) or italic (Playfair Display Italic); default is the serif (Lora)
  textsize    small or large (large grows the verse only as far as it fits)
  cal         comma list of: month (a small calendar of this month), weekcal (this week, with dates), dots (the year, a dot per day), season (church season line), countdown
              (days to Christmas/Easter), reading (Bible in a year), week (S M T W T F S)
  note        a short line of your own under the verse (60 characters; LAMP_NOTES=0 turns it off)
  mode        night: a dark, dimmed version for a second, evening automation
  format      story: 1080x1920 for sharing
  plan        also awakeaz: the Awake AZ series (January 2027), then the verse of the day
  bg, fg      override colors, hex without '#', e.g. bg=1b1b1f&fg=f5efe6
  widgets     1 if you use Lock Screen widgets under the clock: moves the verse lower
  top         fraction of the screen to keep clear for the clock (default 0.30, 0.40 with widgets)
  text, ref   render this text instead (only when LAMP_ALLOW_TEXT=1, for local testing)

Env: YVP_APP_KEY (required, from https://platform.youversion.com),
     LAMP_VERSIONS (optional, comma-separated Bible ids), LAMP_ALLOW_TEXT (optional).
"""
import io
import json
import colorsys
import math
import os
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler
from zoneinfo import ZoneInfo

from PIL import ImageStat, Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

API = "https://api.youversion.com/v1"
HERE = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(HERE, "..", "fonts")

THEMES = {
    "dark":  ("141416", "f2ede4", "9a9488"),
    "light": ("f7f4ee", "1f1d1a", "7a7468"),
    "sepia": ("efe4cf", "3b2f22", "8a7458"),
    "night": ("0b1324", "e6ecf7", "7f8ba3"),
}


# ---------------------------------------------------------------- data

_cooldown = {"until": 0.0, "why": ""}  # after a 429, don't touch the API again until this time


# YouVersion answers are shared through Redis, so the API is asked once for everyone instead of once
# per server instance and CDN region (Vercel starts many short-lived instances; each used to ask
# again). A day's verse and a passage's text never change; the list of Bibles barely does.
def _shared_ttl(path):
    if "/passages/" in path:
        return 60 * 86400
    if path.startswith("/verse-of-the-days/"):
        return 3 * 86400
    if path.startswith("/bibles"):
        return 86400
    return 0


def _shared(op, key, value=None, ttl=0):
    """Read or write the shared cache; any storage problem just means asking YouVersion."""
    if not storage_enabled():
        return None
    try:
        if op == "get":
            raw = _redis("GET", key)
            return json.loads(raw) if raw else None
        _redis("SET", key, json.dumps(value), "EX", ttl)
    except Exception as e:  # noqa: BLE001
        print("lamp: shared cache unavailable:", repr(e))
    return None


def _get(path, params=None):
    ttl = _shared_ttl(path)
    key = "yv:" + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
    if ttl:
        hit = _shared("get", key)
        if hit is not None:
            return hit
    out = _get_api(path, params)
    if ttl:
        _shared("set", key, out, ttl)
    return out


def _cool_shared():
    """A 429 seen by any instance pauses every instance (else each new one asks again and extends it)."""
    if time.time() < _cooldown["until"]:
        return
    hit = _shared("get", "yv:cooldown")
    if hit and hit.get("until", 0) > time.time():
        _cooldown.update(until=hit["until"], why=hit.get("why", "rate limited"))


def _get_api(path, params=None):
    _cool_shared()
    if time.time() < _cooldown["until"]:  # rate limited: fail fast instead of making it worse
        raise RuntimeError(f"cooling down: {_cooldown['why']}")
    key = os.environ.get("YVP_APP_KEY")
    if not key:
        raise RuntimeError("YVP_APP_KEY is not set")
    url = API + path
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, headers={
        "X-YVP-App-Key": key.strip().strip("\"'").strip(), "Accept": "application/json", "User-Agent": "lamp-verse/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read(300).decode("utf-8", "replace")
        if e.code == 429:  # honor Retry-After if given, else wait two minutes
            try:
                wait = max(30, min(900, int(e.headers.get("Retry-After", "120"))))
            except ValueError:
                wait = 120
            _cooldown.update(until=time.time() + wait, why=f"HTTP 429 from {path}, retrying after {wait}s")
            _shared("set", "yv:cooldown", dict(_cooldown), wait)
        raise RuntimeError(f"HTTP {e.code} from {path}: {body}") from None


def _passage(version, passage_id):
    # The API 404s on ranges that cross a chapter (e.g. JHN.14.31-15.2): split them.
    if "-" in passage_id:
        start, end = passage_id.split("-", 1)
        book, ch, v = start.split(".")
        if end.count(".") == 1:  # end is "CH.V" -> crosses chapters
            end_ch, end_v = end.split(".")
            first = _get(f"/bibles/{version}/passages/{book}.{ch}.{v}-999")
            second = _get(f"/bibles/{version}/passages/{book}.{end_ch}.1-{end_v}")
            ref = f"{first['reference'].split(':')[0]}:{v}–{end_ch}:{end_v}"
            return first["content"] + " " + second["content"], ref
    p = _get(f"/bibles/{version}/passages/{passage_id}")
    return p["content"], p["reference"]


_bibles = {}  # id -> metadata dict, or None if the key can't use it
_failed_at = {}  # id -> time of last failed lookup, so a blip is retried after 10 minutes
_failed_why = {}  # id -> last error, shown by /status.json


# ---- usage counts, by day (in DEFAULT_TZ), anonymous: no IPs, no settings stored beyond tallies.
# A "pull" is a device fetching a saved link (/w/<id>…): the Shortcut, MacroDroid or a Mac each morning.
# Static /verse.png links are cached by the CDN until midnight, so for those Lamp sees one draw per link
# (and CDN region) a day: their count is "links in use", not every fetch.
STATS_DAYS = 400


def _redis_pipe(cmds):
    """Several commands in one round trip (Upstash /pipeline); one at a time on the local file store."""
    if _redis_conf():
        return [x.get("result") for x in _redis_raw([_own(cmd) for cmd in cmds], "/pipeline")]
    return [_redis(*cmd) for cmd in cmds]


def _stat_day(d=None):
    return (d or datetime.now(ZoneInfo(DEFAULT_TZ)).date()).isoformat()


def _from_site(headers):
    """Requests from Lamp's own pages (previews, idea pictures) aren't usage."""
    ref = urllib.parse.urlparse((headers or {}).get("Referer") or "").hostname or ""
    host = ((headers or {}).get("Host") or "").split(":")[0]
    return bool(ref) and (ref == host or ref.endswith("christiannewton.com"))


def _tally(settings, day):
    """HINCRBY commands for what a wallpaper uses: background, layout, extras, translation, verses."""
    out = []
    add = lambda h, k: out.append(("HINCRBY", f"st:{day}:{h}", str(k)[:60], 1))  # noqa: E731
    add("theme", settings.get("theme", "dark") if settings.get("theme") != "photo" else "your photo")
    add("layout", "full page" if settings.get("fill") == "1" else settings.get("layout", "classic"))
    for x in [c for c in (settings.get("cal") or "").split(",") if c] or ["none"]:
        add("extra", x)
    if settings.get("homepassage") == "1":
        add("extra", "home screen verse")
    if settings.get("ical"):
        add("extra", "calendar")
    add("version", settings.get("version", "default"))
    if settings.get("verses"):
        add("source", "own verses")
        for ref in [r.strip() for r in re.split(r"[;\n|]", settings["verses"]) if r.strip()][:10]:
            add("verse", ref.title())
    else:
        add("source", settings.get("plan") or "verse of the day")
    return out


def count_pull(wid, what, size, headers):
    """A saved link was fetched."""
    if _from_site(headers) or not storage_enabled():
        return
    try:
        day = _stat_day()
        m = re.fullmatch(r"(\d{3,4})x(\d{3,4})", size or "")
        w, h = (int(m.group(1)), int(m.group(2))) if m else (1, 2)
        kind = ("data" if what == "json" else "home screen" if what == "home"
                else "mac" if w > h * 1.2 else "ipad" if w > h * 0.8 else "lock screen")
        cmds = [("INCR", f"st:{day}:pulls"), ("SADD", f"st:{day}:ids", wid), ("HINCRBY", f"st:{day}:kind", kind, 1)]
        if what != "home":  # one tally per morning, not one per screen
            cmds += _tally(load_settings(wid), day)
        keys = {c[1] for c in cmds}
        now = datetime.now(ZoneInfo(DEFAULT_TZ)).isoformat(timespec="seconds")
        _redis_pipe(cmds + [("EXPIRE", k, STATS_DAYS * 86400) for k in keys]
                    + [("HSET", f"seen:{wid}", kind, now), ("EXPIRE", f"seen:{wid}", SEEN_DAYS * 86400)])
    except Exception as e:  # noqa: BLE001  counting never gets in the way of a wallpaper
        print("lamp: count failed:", repr(e))


SEEN_DAYS = 60  # how long a saved link remembers when each screen last fetched it


def seen(wid):
    """/seen.json?id=: when each screen last fetched this saved link, for the site's setup check."""
    if not ID_RE.match(wid or "") or not storage_enabled():
        return {"seen": {}}
    try:
        flat = _redis_pipe([("HGETALL", f"seen:{wid}")])[0] or []
    except Exception as e:  # noqa: BLE001
        print("lamp: seen failed:", repr(e))
        flat = []
    return {"seen": dict(zip(flat[::2], flat[1::2])), "now": datetime.now(ZoneInfo(DEFAULT_TZ)).isoformat(timespec="seconds")}


def count_static(qs, headers):
    """A static /verse.png link was drawn (once a day per link and CDN region; see above)."""
    q = {k: v[0] for k, v in qs.items()}
    if q.get("via") == "w" or _from_site(headers) or not storage_enabled():
        return
    try:
        day = _stat_day()
        norm = urllib.parse.urlencode(sorted((k, v) for k, v in q.items() if k not in ("rv", "date", "_data")))
        link = f"{zlib.crc32(norm.encode()):08x}"
        w, h = _num(q.get("w"), 1206, 400, 3456), _num(q.get("h"), 2622, 400, 3200)
        kind = "home screen" if q.get("screen") == "home" else ""
        cmds = [("INCR", f"st:{day}:static"), ("SADD", f"st:{day}:slinks", link),
                ("HINCRBY", f"st:{day}:skind", "transparent" if q.get("bg") == "none" else
                 "home screen" if kind == "home screen" else "wide" if w > h * 1.2 else "square" if w > h * 0.8 else "tall", 1)]
        if q.get("screen") != "home":
            cmds += _tally(q, day)
        keys = {c[1] for c in cmds}
        _redis_pipe(cmds + [("EXPIRE", k, STATS_DAYS * 86400) for k in keys])
    except Exception as e:  # noqa: BLE001
        print("lamp: count failed:", repr(e))


def stats(days=30):
    """/stats.json: daily counts and what's most used, for /stats.html."""
    days = max(1, min(int(days), 365))
    today = datetime.now(ZoneInfo(DEFAULT_TZ)).date()
    ds = [(today - timedelta(days=i)).isoformat() for i in range(days)][::-1]
    per = ("pulls", "ids", "static", "slinks", "new")
    hashes = ("kind", "skind", "theme", "layout", "extra", "version", "source", "verse")
    cmds = []
    for d in ds:
        cmds += [("GET", f"st:{d}:pulls"), ("SCARD", f"st:{d}:ids"), ("GET", f"st:{d}:static"),
                 ("SCARD", f"st:{d}:slinks"), ("GET", f"st:{d}:new")]
        cmds += [("HGETALL", f"st:{d}:{hh}") for hh in hashes]
    res = _redis_pipe(cmds + [("GET", "st:saved_total")])
    daily, tops, i = [], {hh: {} for hh in hashes}, 0
    for d in ds:
        row = {"day": d}
        for k in per:
            row[k] = int(res[i] or 0)
            i += 1
        for hh in hashes:
            flat = res[i] or []
            if isinstance(flat, dict):
                flat = [x for kv in flat.items() for x in kv]
            for k, n in zip(flat[::2], flat[1::2]):
                tops[hh][k] = tops[hh].get(k, 0) + int(n)
            if hh in ("kind", "skind"):
                row[hh] = dict(zip(flat[::2], map(int, flat[1::2])))
            i += 1
        daily.append(row)
    rank = lambda dct, n=12: sorted(dct.items(), key=lambda kv: -kv[1])[:n]  # noqa: E731
    return {"days": daily, "top": {hh: rank(v) for hh, v in tops.items()},
            "saved_total": int(res[-1] or 0), "health": health(), "tz": DEFAULT_TZ}


_health_last = {"verse_ok": 0}


def _health_note(kind, **info):
    """Remember what went wrong (or that the verse came through) for /health.html. Best effort: a missing
    store or a hiccup never affects a picture. Keeps the last 15 of each kind."""
    try:
        if kind == "verse_ok":  # at most every 10 minutes per instance
            if time.time() - _health_last["verse_ok"] < 600:
                return
            _health_last["verse_ok"] = time.time()
        raw = _get_moved("health")
        h = json.loads(raw) if raw else {}
        now = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%MZ")
        if kind == "verse_ok":
            h["verse_ok"] = now
        else:
            h[kind] = ([{"t": now, **info}] + h.get(kind, []))[:15]
        _redis("SET", "health", json.dumps(h))
    except Exception as e:  # noqa: BLE001
        print("lamp: health note failed:", repr(e))


def health():
    try:
        raw = _get_moved("health")
        h = json.loads(raw) if raw else {}
    except Exception as e:  # noqa: BLE001
        h = {"store_error": repr(e)[:200]}
    h["store"] = "redis" if _redis_conf() else ("file" if os.environ.get("LAMP_STORE_FILE") else "none")
    h["rate_limited"] = _cooldown["why"] if time.time() < _cooldown["until"] else False
    h["now"] = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%MZ")
    return h


def status(full=False):
    """Setup check for /status.json. Says what's wrong without revealing the key.
    /status.json?full=1 also searches the whole catalog (many API calls; use sparingly)."""
    key = os.environ.get("YVP_APP_KEY", "")
    out = {"key_set": bool(key.strip()), "key_length": len(key.strip()),
           "key_has_spaces_or_quotes": key != key.strip() or any(c in key for c in "\"' "),
           "versions": {},
           "rate_limited": _cooldown["why"] if time.time() < _cooldown["until"] else False}
    for v in VERSIONS:
        b = resolve(v)
        out["versions"][v] = (f"ok: {b['id']} {b['abbreviation'] or b['title']}" if b
                              else _failed_why.get(KNOWN_IDS.get(v.upper(), v), "not licensed to this key"))
    try:
        out["verse_of_the_day"] = _get(f"/verse-of-the-days/{datetime.now().timetuple().tm_yday}")
    except Exception as e:  # noqa: BLE001
        out["verse_of_the_day"] = str(e)[:300]
    short = lambda b: f"{b['id']}: {b['abbreviation']} - {b['title']}"  # noqa: E731
    try:
        out["licensed_english"] = [short(b) for b in english_bibles()]
    except Exception as e:  # noqa: BLE001
        out["licensed_english"] = str(e)[:300]
    try:  # where NIV / CSB / KJV etc. live in the full catalog, licensed or not
        if not full:
            raise RuntimeError("add ?full=1 to search the whole catalog")
        want = ("christian standard", "king james", "new international version")
        catalog = english_bibles(all_available=True)
        out["catalog_size"] = len(catalog)
        out["catalog_matches"] = [short(b) for b in catalog
                                  if any(w in b["title"].lower() for w in want)
                                  or b["abbreviation"].upper().startswith(("CSB", "HCSB", "KJV", "NIV"))]
    except Exception as e:  # noqa: BLE001
        out["catalog_matches"] = str(e)[:300]
    out["serving"] = [short(b) for b in available_versions()]
    out["health"] = health()
    return out


def _meta(b, fallback_id=""):
    return {
        "id": str(b.get("id", fallback_id)),
        # "NIV11" -> "NIV", "NASB2020" -> "NASB": the year suffix just looks like noise on a wallpaper
        "abbreviation": re.sub(r"(?<=[A-Za-z])(\d{2}|(19|20)\d\d)$", "",
                               b.get("abbreviation") or b.get("local_abbreviation") or ""),
        "title": b.get("title") or b.get("local_title") or "",
        "copyright": _plain(b.get("copyright_short") or b.get("copyright") or ""),
    }


_lists = {}  # all_available flag -> (fetched_at, [meta, ...])


def english_bibles(all_available=False):
    """English Bibles this key is licensed for (or the whole catalog), cached for a day."""
    hit = _lists.get(all_available)
    if hit and time.time() - hit[0] < 86400:
        return hit[1]
    failed = _lists.get(("failed", all_available))
    if failed and time.time() - failed[0] < 600:  # don't retry a failed list on every request
        raise RuntimeError(failed[1])
    out, token = [], None
    for _ in range(20):  # pagination guard
        params = {"language_ranges[]": "en", "page_size": 99}
        if all_available:
            params["all_available"] = "true"
        if token:
            params["page_token"] = token
        try:
            page = _get("/bibles", params)
        except Exception as e:
            _lists[("failed", all_available)] = (time.time(), str(e))
            raise
        out += [_meta(b) for b in page.get("data", [])]
        token = page.get("next_page_token")
        if not token:
            break
    _lists[all_available] = (time.time(), out)
    for b in out if not all_available else []:
        _bibles.setdefault(b["id"], b)
    return out


def bible(version):
    """Metadata for a Bible id, or None if it doesn't exist / isn't licensed to this key."""
    if _bibles.get(version, 0) is None and time.time() - _failed_at.get(version, 0) > 600:
        del _bibles[version]
    if version not in _bibles:
        try:
            _bibles[version] = _meta(_get(f"/bibles/{version}"), version)
        except Exception as e:  # noqa: BLE001
            print(f"lamp: version {version} unavailable:", repr(e))
            _bibles[version] = None
            _failed_at[version] = time.time()
            _failed_why[version] = str(e)[:300]
    return _bibles[version]


def _plain(s):
    if isinstance(s, dict):
        s = s.get("text") or s.get("html") or ""
    return " ".join(re.sub(r"<[^>]+>", " ", str(s)).split())


# Best-known ids, tried when the licensed list can't be read. CSB's id isn't certain, which is why
# names are matched against the licensed list first.
KNOWN_IDS = {"NIV": "111", "KJV": "1", "CSB": "1713"}


def resolve(v):
    """A configured version, given as an id ("111") or abbreviation ("NIV"), as metadata, or None.
    Abbreviations are matched against the Bibles this key is licensed for, so a translation shows
    up as soon as its license is accepted, whatever its id."""
    if v.isdigit():
        return bible(v)
    want = v.upper()
    try:
        licensed = english_bibles()
    except Exception as e:  # noqa: BLE001
        print("lamp: couldn't list licensed bibles:", repr(e))
        return bible(KNOWN_IDS[want]) if want in KNOWN_IDS else None
    return next((b for b in licensed if b["abbreviation"].upper() == want), None)


def available_versions():
    """The configured versions this key can actually use, in configured order. If none of them
    work (e.g. licenses not accepted yet), fall back to the English Bibles the key is licensed for,
    so the site keeps working."""
    found = []
    for b in (resolve(v) for v in VERSIONS):
        if b and b["id"] not in [f["id"] for f in found]:
            found.append(b)
    if found:
        return found
    try:
        return english_bibles()[:6]
    except Exception as e:  # noqa: BLE001
        print("lamp: couldn't list licensed bibles:", repr(e))
        return []


_votd = {}  # day -> passage id, shared by every translation


def verse_of_the_day(day, version):
    if day not in _votd:
        _votd.clear()
        _votd[day] = _get(f"/verse-of-the-days/{day}")["passage_id"]
    text, ref = _passage(version, _votd[day])
    return _clean(text), ref


QUOTES = "\"'“”‘’«»"


def _clean(text):
    """Tidy verse text for display: collapse whitespace and drop quote marks at the very start or
    end. Translations like NIV open a quote when Jesus speaks but the verse may end mid-speech,
    which leaves a stray or doubled quote mark on the wallpaper."""
    text = " ".join(text.split())
    for a, b in (("“", "”"), ("‘", "’"), ('"', '"')):
        n = text.count(a) + (text.count(b) if a != b else 0)
        # the whole verse is one quotation: drop the outer pair
        if n == 2 and text.startswith(a) and text.endswith(b):
            text = text[1:-1].strip()
        # an opening quote that never closes (speech continues past the verse), or vice versa
        elif text.startswith(a) and (b not in text[1:] if a != b else n == 1):
            text = text[1:].strip()
        elif text.endswith(b) and (a not in text[:-1] if a != b else n == 1):
            text = text[:-1].strip()
    return text


# ---------------------------------------------------------------- drawing

_font_cache = {}
_font_swap = threading.local()  # the visitor's font choice, for the render in progress on this thread
FONT_CHOICES = {  # font=… -> which files stand in for the verse and reference fonts
    "sans": {"verse": "sans", "ref": "sans"},       # Montserrat: clean and modern
    "italic": {"verse": "display-italic", "ref": "sans"},  # Playfair Display Italic: graceful
}


def _font(name, size, weight=None):
    """name: 'verse' or 'ref'. Both use fonts/verse.ttf (Lora, variable weight) unless overridden
    with VERSE_FONT / REF_FONT, or swapped by the visitor's font choice. weight: a named instance
    like 'Regular' or 'Medium'."""
    name = getattr(_font_swap, "map", {}).get(name, name)
    size = max(1, int(size))  # a very crowded screen can ask for less; never crash on it
    key = (name, size, weight)
    if key in _font_cache:
        return _font_cache[key]
    font = None
    for f in (os.environ.get(name.upper() + "_FONT"), os.path.join(FONT_DIR, name + ".ttf"),
              os.path.join(FONT_DIR, "verse.ttf")):
        if f and os.path.exists(f):
            font = ImageFont.truetype(f, size)
            if weight:
                try:
                    font.set_variation_by_name(weight)
                except Exception:  # noqa: BLE001  not a variable font
                    pass
            break
    font = font or ImageFont.load_default(size=size)
    _font_cache[key] = font
    return font


def _tracked(draw, xy_center, text, font, fill, tracking):
    """Draw centered text with extra letter spacing (Pillow has no tracking option)."""
    widths = [draw.textlength(c, font=font) for c in text]
    total = sum(widths) + tracking * (len(text) - 1)
    x, y = xy_center[0] - total / 2, xy_center[1]
    for c, cw in zip(text, widths):
        draw.text((x, y), c, font=font, fill=fill, anchor="la")
        x += cw + tracking


def _wrap(draw, text, font, max_w):
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if draw.textlength(trial, font=font) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    # avoid a lone word on the last line: pull one down from the line above if it still fits
    if len(lines) > 1 and " " not in lines[-1]:
        prev = lines[-2].rsplit(" ", 1)
        if len(prev) == 2 and draw.textlength(prev[1] + " " + lines[-1], font=font) <= max_w:
            lines[-2], lines[-1] = prev[0], prev[1] + " " + lines[-1]
    return lines


# ---------------------------------------------------------------- art backgrounds
# Original, procedurally drawn scenes. Each one is seeded by the date, so the picture changes a
# little every day (different ridges, stars, colors) while keeping its character.

def _hex(c):
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def _mix(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _gradient(w, h, stops):
    """Vertical gradient. stops: [(position 0..1, '#rrggbb'), ...]"""
    stops = [(p, _hex(c)) for p, c in stops]
    col = []
    for i in range(512):
        t = i / 511
        for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
            if p0 <= t <= p1:
                col.append(_mix(c0, c1, (t - p0) / max(p1 - p0, 1e-6)))
                break
        else:
            col.append(stops[-1][1] if t > stops[-1][0] else stops[0][1])
    strip = Image.new("RGB", (1, 512))
    strip.putdata(col)
    return strip.resize((w, h), Image.BILINEAR)


def _glow(img, cx, cy, radius, color, strength=1.0):
    """Soft radial light added onto img."""
    w, h = img.size
    g = Image.radial_gradient("L").resize((int(radius * 2), int(radius * 2)), Image.BILINEAR)
    # radial_gradient reaches 255 only in the corners; rescale so it fades to 0 at the circle's edge
    g = g.point(lambda v: int((max(0.0, 1 - v / 181) ** 2) * 255 * strength))
    layer = Image.new("RGB", (w, h), color)
    mask = Image.new("L", (w, h), 0)
    mask.paste(g, (int(cx - radius), int(cy - radius)))
    return Image.composite(layer, img, mask)


def _ridge(rng, w, base, amp, n=900):
    """A natural-looking mountain/hill line: a few random sine waves added together."""
    waves = [(rng.uniform(0.6, 1.6) * k, rng.uniform(0, 6.28), amp / k ** 1.6) for k in (1, 2, 4, 8, 16)]
    pts = []
    for i in range(n + 1):
        x = w * i / n
        u = i / n * 6.28
        y = base - sum(a * math.sin(f * u + p) for f, p, a in waves)
        pts.append((x, y))
    return pts


def _grain(img, amount=10):
    noise = Image.effect_noise(img.size, 40).convert("RGB")
    return Image.blend(img, noise, amount / 255)


def _art_dawn(w, h, rng):
    pal = rng.choice([
        ("#1d2b53", "#7e5a8c", "#f09a7a", "#ffd9a0"),
        ("#14254a", "#5b6aa8", "#e89aa0", "#ffe3b8"),
        ("#20213f", "#8a4f7d", "#f2a65a", "#ffe8a8"),
    ])
    img = _gradient(w, h, [(0, pal[0]), (0.45, pal[1]), (0.75, pal[2]), (1, pal[3])])
    img = _glow(img, w * rng.uniform(0.35, 0.65), h * 0.78, w * 0.75, pal[3], 0.9)
    d = ImageDraw.Draw(img)
    for i, (base, amp, t) in enumerate([(0.84, 0.05, 0.25), (0.89, 0.04, 0.5), (0.95, 0.03, 0.8)]):
        c = _mix(_hex(pal[1]), _hex("#120c1f"), t)
        d.polygon(_ridge(rng, w, h * base, h * amp) + [(w, h), (0, h)], fill=c)
    return _grain(img, 8), "#fff8ef", "#f6dcc8", True


def _art_alpine(w, h, rng):
    pal = rng.choice([
        ("#0f1a2e", "#2c4a6e", "#8fb3cf"),
        ("#141a2b", "#3d3f6e", "#b3a6d6"),
        ("#0e1f24", "#2e5a5e", "#9cc8c0"),
    ])
    img = _gradient(w, h, [(0, pal[0]), (0.55, pal[1]), (0.8, pal[2]), (1, pal[2])])
    img = _glow(img, w * rng.uniform(0.2, 0.8), h * 0.2, w * 0.12, "#f4f1e8", 1.0)  # moon
    img = _glow(img, w * 0.5, h * 0.7, w * 0.9, pal[2], 0.35)
    d = ImageDraw.Draw(img)
    layers = 5
    for i in range(layers):
        t = i / (layers - 1)
        base = h * (0.80 + 0.045 * i)
        c = _mix(_hex(pal[2]), _hex(pal[0]), 0.25 + 0.7 * t)
        d.polygon(_ridge(rng, w, base, h * (0.05 - 0.007 * i)) + [(w, h), (0, h)], fill=c)
    return _grain(img, 7), "#f4f6fa", "#c4d0de", True


def _art_starlight(w, h, rng):
    pal = rng.choice([("#05070f", "#141a3a", "#2a2457"), ("#04080c", "#0f2236", "#1e3a4f")])
    img = _gradient(w, h, [(0, pal[0]), (0.6, pal[1]), (1, pal[2])])
    # a faint band of the milky way
    band = Image.new("L", (w // 6, h // 6), 0)
    bd = ImageDraw.Draw(band)
    a = rng.uniform(-0.6, 0.6)
    for _ in range(260):
        t = rng.random()
        x = w / 6 * (0.5 + (t - 0.5) * 1.6)
        y = h / 6 * (0.15 + t * 0.55) + a * (x - w / 12)
        r = rng.uniform(4, 22)
        bd.ellipse([x - r, y - r, x + r, y + r], fill=rng.randint(8, 30))
    band = band.filter(ImageFilter.GaussianBlur(12)).resize((w, h), Image.BILINEAR)
    img = Image.composite(Image.new("RGB", (w, h), "#b9c3ff"), img, band)
    stars = Image.new("L", (w, h), 0)
    sd = ImageDraw.Draw(stars)
    for _ in range(int(w * h / 4200)):
        x, y = rng.uniform(0, w), rng.uniform(0, h * 0.95)
        r = rng.choice([0.8, 1, 1.2, 1.5, 2, 2.6]) * w / 1200
        sd.ellipse([x - r, y - r, x + r, y + r], fill=rng.randint(90, 255))
    glow = stars.filter(ImageFilter.GaussianBlur(w / 300))
    img = Image.composite(Image.new("RGB", (w, h), "#ffffff"), img, Image.blend(stars, glow, 0.5))
    d = ImageDraw.Draw(img)
    d.polygon(_ridge(rng, w, h * 0.95, h * 0.025) + [(w, h), (0, h)], fill="#03040a")
    return img, "#f3f4ff", "#b8bedb", True


def _art_ocean(w, h, rng):
    pal = rng.choice([
        ("#0b2a3c", "#1d5c74", "#6fb3c2", "#f3d9b1"),
        ("#0c1f3a", "#22507e", "#8ab7d9", "#f6e1c3"),
        ("#0d2b2b", "#1f6461", "#79b9a8", "#f2dfb5"),
    ])
    hz = rng.uniform(0.74, 0.78)  # horizon below the verse
    sky = _gradient(w, h, [(0, pal[1]), (hz - 0.05, pal[2]), (hz, pal[3]), (1, pal[3])])
    sea = _gradient(w, h, [(0, pal[2]), (hz, pal[2]), (hz + 0.02, pal[1]), (1, pal[0])])
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rectangle([0, int(h * hz), w, h], fill=255)
    img = Image.composite(sea, sky, mask)
    img = _glow(img, w * rng.uniform(0.3, 0.7), h * hz, w * 0.6, pal[3], 0.6)
    over = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    od = ImageDraw.Draw(over)
    y = h * hz + h * 0.01
    k = 0
    while y < h:
        k += 1
        amp = h * 0.003 * (1 + k * 0.25)
        pts = _ridge(rng, w, y, amp, n=300)
        od.line(pts, fill=(255, 255, 255, int(rng.uniform(14, 34))), width=max(1, int(w / 600 * (1 + k * 0.15))))
        y += h * 0.012 * (1 + k * 0.18)
    img = Image.alpha_composite(img.convert("RGBA"), over).convert("RGB")
    return _grain(img, 7), "#ffffff", "#e6f1f3", True


def _art_aurora(w, h, rng):
    palettes = [
        ["#2ad8a7", "#2a7fd8", "#8a4fe0", "#0f1530"],
        ["#f08fb0", "#f4c36b", "#7f6bf0", "#1a1330"],
        ["#58c4dd", "#b4f0c8", "#4b6fe0", "#0a1a2a"],
    ]
    cols = rng.choice(palettes)
    sw, sh = w // 8, h // 8
    small = Image.new("RGB", (sw, sh), cols[-1])
    d = ImageDraw.Draw(small)
    for _ in range(7):
        c = rng.choice(cols[:-1])
        x, y = rng.uniform(-0.2, 1.2) * sw, rng.uniform(-0.1, 1.1) * sh
        r = rng.uniform(0.25, 0.6) * sw
        d.ellipse([x - r, y - r * 1.6, x + r, y + r * 1.6], fill=c)
    small = small.filter(ImageFilter.GaussianBlur(sw * 0.18))
    img = small.resize((w, h), Image.BICUBIC)
    img = Image.blend(img, Image.new("RGB", (w, h), cols[-1]), 0.25)
    return _grain(img, 12), "#ffffff", "#eef0ff", True


def _art_linen(w, h, rng):
    base = rng.choice(["#efe8dc", "#eee6d6", "#f1ece3"])
    img = Image.new("RGB", (w, h), base)
    fibers = Image.effect_noise((w // 2, h // 2), 60).resize((w, h), Image.BILINEAR)
    fibers = fibers.filter(ImageFilter.GaussianBlur(0.6))
    img = Image.composite(Image.new("RGB", (w, h), "#a8987e"), img, fibers.point(lambda v: v // 9))
    img = _glow(img, w / 2, h * 0.5, h * 0.8, "#fbf8f2", 0.5)
    return _grain(img, 6), "#2f281f", "#7e6e58", False


ART = {
    "dawn": _art_dawn, "alpine": _art_alpine, "starlight": _art_starlight,
    "ocean": _art_ocean, "aurora": _art_aurora, "linen": _art_linen,
}


def _art_marble(w, h, rng):
    """Flowing, smoky marble like poured ink: fine streaks bent twice by smooth large-scale noise."""
    import numpy as np
    pal = rng.choice([
        ("#0c0c0e", "#8a8a90"),   # charcoal
        ("#0c0c0e", "#8a8a90"),
        ("#0a0f1e", "#6d7fae"),   # ink blue
        ("#140b16", "#93739a"),   # plum
    ])
    sw, sh = max(64, w // 3), max(64, h // 3)
    gen = np.random.default_rng(rng.randrange(1 << 30))

    def smooth(cells):  # soft random field with a few big features
        small = gen.random((cells * sh // sw + 2, cells + 2))
        up = Image.fromarray((small * 255).astype("uint8")).resize((sw, sh), Image.BICUBIC)
        return np.asarray(up.filter(ImageFilter.GaussianBlur(sw / cells / 3)), dtype=float) / 255

    yy, xx = np.mgrid[0:sh, 0:sw] / sw
    a = rng.uniform(0, 3.14)
    u = xx * math.cos(a) + yy * math.sin(a)
    q = smooth(3) * 2.2 + smooth(6) * 0.8            # first warp: big lazy folds
    r = smooth(4) * 1.6
    f = u * 3 + q + np.sin((yy + q) * 4) * 0.35 + r * 0.6  # second warp: swirl the folds
    t = np.sin(f * 7) * 0.5 + 0.5                        # broad folds
    t = t ** 3 * 0.75 + (np.sin(f * 19) * 0.5 + 0.5) ** 6 * 0.25  # plus a few thin highlights
    t = t * (0.35 + 0.65 * smooth(4))                    # smoky: some regions fade to black
    t = np.clip(t, 0, 1)
    lo, hi = np.array(_hex(pal[0]), float), np.array(_hex(pal[1]), float)
    rgb = lo + (hi - lo) * t[..., None]
    img = Image.fromarray(rgb.astype("uint8")).resize((w, h), Image.BICUBIC)
    img = img.filter(ImageFilter.GaussianBlur(w / 700))
    return _grain(img, 7), "#ffffff", "#d6d6dc", True


ART["marble"] = _art_marble




# ---------------------------------------------------------------- church seasons

def easter(year):
    """Western Easter Sunday (anonymous Gregorian algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7  # noqa: E741
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    return date(year, month, (h + l - 7 * m + 114) % 31 + 1)


def advent_start(year):
    """First Sunday of Advent: the fourth Sunday before Christmas."""
    xmas = date(year, 12, 25)
    return xmas - timedelta(days=((xmas.weekday() + 1) % 7 or 7) + 21)


def season(d):
    """'advent' | 'christmas' | 'lent' | 'easter' | None (Ordinary Time) for a date."""
    if advent_start(d.year) <= d <= date(d.year, 12, 24):
        return "advent"
    if d >= date(d.year, 12, 25) or d <= date(d.year, 1, 5):
        return "christmas"
    e = easter(d.year)
    if e - timedelta(days=46) <= d < e:  # Ash Wednesday to Holy Saturday
        return "lent"
    if e <= d <= e + timedelta(days=49):  # Easter to Pentecost
        return "easter"
    return None


def _candle(img, cx, base, cw, ch, color, lit):
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([cx - cw / 2, base - ch, cx + cw / 2, base], radius=cw * 0.18, fill=color)
    if lit:
        fy = base - ch - cw * 0.55
        img = _glow(img, cx, fy, cw * 3.2, "#ffb54d", 0.55)
        d = ImageDraw.Draw(img)
        d.ellipse([cx - cw * 0.16, fy - cw * 0.42, cx + cw * 0.16, fy + cw * 0.28], fill="#ffe2a6")
    else:
        d.line([(cx, base - ch), (cx, base - ch - cw * 0.25)], fill="#3a3040", width=max(2, int(cw * 0.06)))
    return img


def _art_advent(w, h, rng, day=None):
    """Deep violet night with the Advent wreath's four candles, one more lit each Sunday."""
    img = _gradient(w, h, [(0, "#0e0a1c"), (0.55, "#2a1642"), (1, "#0b0714")])
    d = ImageDraw.Draw(img)
    for _ in range(140):
        x, y = rng.uniform(0, w), rng.uniform(0, h * 0.5)
        r = rng.choice([1, 1, 1, 2]) * w / 1206
        d.ellipse([x - r, y - r, x + r, y + r], fill=_mix((70, 60, 110), (230, 225, 255), rng.random()))
    lit = 1
    if day:
        lit = max(1, min(4, (day - advent_start(day.year)).days // 7 + 1))
    img = _glow(img, w / 2, h * 0.93, w * 0.55, "#5b2a6e", 0.5)
    cw, gap, base = w * 0.04, w * 0.1, h * 0.965
    colors = ["#5a3a8a", "#5a3a8a", "#c46a9a", "#5a3a8a"]  # the third Sunday's candle is rose
    for i in range(4):
        img = _candle(img, w / 2 + (i - 1.5) * gap, base, cw, h * (0.05 - 0.004 * abs(i - 1.5)), colors[i], i < lit)
    return _grain(img, 8), "#f3ecff", "#c7b6e6", True


def _art_christmas(w, h, rng, day=None):
    """Midnight blue, falling snow, one bright star, a dark snowy hill."""
    img = _gradient(w, h, [(0, "#060b1c"), (0.6, "#13254a"), (1, "#0a1428")])
    sx, sy, sr = w * rng.uniform(0.68, 0.82), h * 0.215, w * 0.05
    img = _glow(img, sx, sy, sr * 4, "#8fb3ff", 0.45)
    snow = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(snow)
    for _ in range(260):
        x, y = rng.uniform(0, w), rng.uniform(0, h)
        r = rng.choice([2, 2, 3, 4, 6]) * w / 1206
        d.ellipse([x - r, y - r, x + r, y + r], fill=int(rng.uniform(80, 220)))
    snow = snow.filter(ImageFilter.GaussianBlur(w / 900))
    img.paste(Image.new("RGB", (w, h), "#eef3ff"), (0, 0), snow)
    d = ImageDraw.Draw(img)
    d.polygon(_sparkle_pts(sx, sy, sr), fill="#ffffff")
    d.polygon([(x, y) for x, y in _sparkle_pts(sx, sy, sr * 0.55)], fill="#ffffff")
    hill = _ridge(rng, w, h * 0.95, h * 0.02)
    d.polygon(hill + [(w, h), (0, h)], fill="#c9d6ee")
    return _grain(img, 7), "#f4f7ff", "#b8c8e6", True


def _art_lent(w, h, rng, day=None):
    """Quiet ash and muted violet, heavy grain, like rough paper."""
    pal = rng.choice([("#2b2730", "#3d3542", "#1b181e"), ("#2a2a2c", "#3a3638", "#1a191b")])
    img = _gradient(w, h, [(0, pal[0]), (0.5, pal[1]), (1, pal[2])])
    img = _glow(img, w * rng.uniform(0.2, 0.8), h * 0.45, w * 0.9, "#6b5a78", 0.25)
    return _grain(img, 16), "#ece6ee", "#a89cae", True


def _art_easter(w, h, rng, day=None):
    """Sunrise: warm light rising from below, soft rays, dark text on a light sky."""
    img = _gradient(w, h, [(0, "#f8f2e8"), (0.55, "#fbe6c8"), (0.85, "#f6c88e"), (1, "#f1a96d")])
    rays = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(rays)
    cx, cy = w / 2, h * 1.02
    for i in range(14):
        a = math.radians(-170 + i * 160 / 13 + rng.uniform(-3, 3))
        spread = math.radians(2.2)
        far = h * 1.3
        d.polygon([(cx, cy), (cx + far * math.cos(a - spread), cy + far * math.sin(a - spread)),
                   (cx + far * math.cos(a + spread), cy + far * math.sin(a + spread))], fill=36)
    rays = rays.filter(ImageFilter.GaussianBlur(w / 60))
    img.paste(Image.new("RGB", (w, h), "#ffffff"), (0, 0), rays)
    img = _glow(img, cx, h * 0.98, w * 0.7, "#fff7e0", 0.9)
    return _grain(img, 6), "#3a2616", "#8a5a36", False


SEASONAL = {"advent": _art_advent, "christmas": _art_christmas, "lent": _art_lent, "easter": _art_easter}
ART.update(SEASONAL)


# ---------------------------------------------------------------- photo backgrounds

BG_DIR = os.path.join(HERE, "..", "backgrounds")
PHOTOS = {}  # style name -> file. Every image dropped in backgrounds/ becomes a style named after it.
PHOTO_GROUPS = {}  # style name -> group: the subfolder it sits in (backgrounds/<group>/<name>.jpg), "more" at the top


def _add_photos(folder, group):
    for f in sorted(os.listdir(folder)):
        name, ext = os.path.splitext(f)
        if ext.lower() not in (".jpg", ".jpeg", ".png", ".webp") or not re.match(r"^[a-z0-9-]+$", name):
            continue
        if name in ART or name in PHOTOS:  # names must stay unique across folders; the first one wins
            continue
        PHOTOS[name] = os.path.join(folder, f)
        PHOTO_GROUPS[name] = group


if os.path.isdir(BG_DIR):
    _add_photos(BG_DIR, "more")
    for _g in sorted(os.listdir(BG_DIR)):
        if re.match(r"^[a-z0-9-]+$", _g) and os.path.isdir(os.path.join(BG_DIR, _g)):
            _add_photos(os.path.join(BG_DIR, _g), _g)


# Color filters for the visitor's own photos, like the iPhone's Lock Screen styles. The site's editor
# previews them with matching SVG/CSS filters (keep the two in step).
PHOTO_FILTERS = {
    "bw": "Black & White", "noir": "Noir", "duotone": "Duotone", "wash": "Color Wash",
    "warm": "Warm", "cool": "Cool", "fade": "Faded",
}
_TONES = {"duotone": ("#1d2b53", "#f6d6b8"), "wash": ("#0f3b4c", "#bfe3ea")}


def _photo_filter(img, name):
    from PIL import ImageEnhance, ImageOps
    if name in ("bw", "noir"):
        img = img.convert("L").convert("RGB")
        if name == "noir":
            img = ImageEnhance.Brightness(ImageEnhance.Contrast(img).enhance(1.4)).enhance(0.85)
    elif name in _TONES:
        img = ImageOps.colorize(img.convert("L"), *_TONES[name])
    elif name in ("warm", "cool"):
        r_, g_, b_ = img.split()
        kr, kb = (1.08, 0.88) if name == "warm" else (0.9, 1.08)
        img = Image.merge("RGB", (r_.point(lambda v: min(255, int(v * kr))), g_, b_.point(lambda v: min(255, int(v * kb)))))
    elif name == "fade":
        img = ImageEnhance.Brightness(ImageEnhance.Color(ImageEnhance.Contrast(img).enhance(0.8)).enhance(0.8)).enhance(1.08)
    return img


def _photo_spec(seg):
    """One photo in a link: "id", "id:filter:x:y:zoom" (focus x/y as 0-100 % of the photo, zoom 100-300 %),
    or that plus ":x:y:zoom" again for a different Home Screen framing; then optionally "@NN": where the
    visitor pinned the verse (its middle, NN % down the screen) instead of the calmest spot.
    -> (id, filter, crop, home_crop, verse_y or None)"""
    seg, _, at = seg.partition("@")
    vy = min(85, max(15, int(at))) / 100 if at.isdigit() else None
    return _photo_spec0(seg) + (vy,)


def _photo_spec0(seg):
    parts = seg.split(":")
    if len(parts) in (5, 8) and PHOTO_RE.match(parts[0]):
        f = parts[1] if parts[1] in PHOTO_FILTERS else ""

        def crop(x, y, z):
            return min(100, max(0, int(x))) / 100, min(100, max(0, int(y))) / 100, min(300, max(100, int(z))) / 100
        try:
            return parts[0], f, crop(*parts[2:5]), (crop(*parts[5:8]) if len(parts) == 8 else None)
        except ValueError:
            return parts[0], f, None, None
    return (seg, "", None, None) if PHOTO_RE.match(seg) else (None, "", None, None)


def _art_photo(path, w, h, rng, center=False, crop=None, filt=""):
    """A portrait slice of a photo, a different slice each day if the photo is wider than a phone.
    Small photos get a touch of blur and grain so upscaling doesn't show. Text color follows the
    photo's brightness. crop=(x, y, zoom): the visitor's own framing (focus point and zoom); filt: a
    PHOTO_FILTERS style."""
    src = Image.open(path).convert("RGB")
    # trim the edges first: screenshots and exports often carry a 1-2 px border, which turns into
    # a visible line once a small photo is stretched to phone size
    t = max(3, round(min(src.size) * 0.012))
    src = src.crop((t, t, src.width - t, src.height - t))
    sw, sh = src.size
    if crop:  # the largest w:h window, made smaller by the zoom, centered on the focus point (kept inside)
        fx, fy, z = crop
        cw, ch = (sh * w / h, sh) if sw / sh > w / h else (sw, sw * h / w)
        cw, ch = cw / z, ch / z
        cx = min(max(fx * sw, cw / 2), sw - cw / 2)
        cy = min(max(fy * sh, ch / 2), sh - ch / 2)
        src = src.crop((round(cx - cw / 2), round(cy - ch / 2), round(cx + cw / 2), round(cy + ch / 2)))
    elif sw / sh > w / h:
        cw = int(sh * w / h)
        x = (sw - cw) // 2 if center else int(rng.uniform(0, sw - cw))
        src = src.crop((x, 0, x + cw, sh))
    else:
        ch = int(sw * h / w)
        y = (sh - ch) // 2
        src = src.crop((0, y, sw, y + ch))
    scale = h / src.height
    img = src.resize((w, h), Image.BICUBIC)
    if scale > 2:
        # as much as the stretching needs: next to nothing at 2x (a Mac's width of a 1600 px photo), more for tiny photos
        img = _grain(img.filter(ImageFilter.GaussianBlur(min(w / 250, (scale - 2) * 0.7))), 9)
    if filt:
        img = _photo_filter(img, filt)
    mid = img.crop((0, int(h * 0.3), w, int(h * 0.86))).resize((1, 1), Image.BOX).getpixel((0, 0))
    light = sum(mid) / 3 > 150
    return img, ("#1c1a18" if light else "#f4f2ee"), ("#4a453f" if light else "#c9c6c0"), not light


for _name, _path in PHOTOS.items():
    ART[_name] = (lambda p: lambda w, h, rng, day=None: _art_photo(p, w, h, rng))(_path)


# ---------------------------------------------------------------- layouts
# A layout turns (verse, reference) into a list of drawing operations inside a box. The renderer
# draws them twice when needed: once into a blurred mask for the readability glow, once for real.
# "accent" fills are painted with a two-color gradient (the brush-lettering look).

STOP = set("""a an the and or but nor of to in on for with by at from as into upon unto is are was were
be been am it its this that these those i you he she we they me him her us them my your his our
their thy thee thou ye not no so if then than when who whom which what will shall would should may
might can could do does did have has had let all also there here because o oh says said therefore every
whatever whoever just indeed very even yet now then thus""".split())

# How much a word is worth featuring. Names of God count for little alone (they're in most verses),
# so "Mighty God" or "Lord" never beats the phrase the verse is actually about.
WEIGHTS = {}
for _wt, _ws in [
    (5, """love loved loves life peace strong strength courageous courage light lamp grace hope faith joy
           eternal salvation glory mercy shepherd refuge fortress wisdom kingdom truth righteousness forgiven
           forgiveness delight holy blessed beloved faithful faithfulness heaven savior saviour rock comfort
           trust free freedom rest still creation compassion compassions kindness gentleness patience
           goodness redeemed redeemer refresh renew restore saved fearfully wonderfully shelter shield
           courageous fearless victory overcome overcame born mighty everlasting"""),
    (4, """heart soul spirit word path way door seek find ask knock gift grow children prayer pray thanks
           thankful patient gentle kind good rejoice praise believe believes wings eagles soar morning
           future plans purpose called chosen child son anxious anxiety afraid fear dismayed troubled
           weary burdened cares new pure clean steadfast unfailing tower water bread fruit vine harvest
           justly humbly mercy guard sing singing worship glad abide remain walk run home treasure
           perfect humble encourage build near draw fight wait burdens carry fulfill glory declare
           proclaim lift heavens heal healed healing listen obey serve generous forgive cheerful hands
           shine bright precious mountains move whole complete content able power gospel medicine
           endures endure forever heals brokenhearted wounds stand firm"""),
    (1, "god lord jesus christ father"),
]:
    WEIGHTS.update({_w: _wt for _w in _ws.split()})

# Well-known phrases, strongest first. The first one found in the verse is featured (translation
# wording varies, so several spellings are listed). Lowercase; matched on word boundaries.
PHRASES = """
be strong and courageous|be strong and of good courage|be strong|be still|fearfully and wonderfully made|wonderfully made
eternal life|everlasting life|new creation|new every morning|great is your faithfulness|great is thy faithfulness
so loved the world|god is love|love is patient|love one another|love your neighbor|first loved us
the way and the truth and the life|the way, the truth, and the life|i am the way|i am the resurrection|bread of life
light of the world|living water|the good shepherd|my shepherd|prince of peace|a child is born|unto us a child is born
good news of great joy|glory to god in the highest|immanuel|emmanuel
perfect peace|the peace of god|my peace i give you|peace i leave with you|peace be with you
do not be anxious|be anxious for nothing|do not worry|do not fear|fear not|do not be afraid|be not afraid
he cares for you|cast all your anxiety|cast your burden|i will give you rest|give you rest
hope and a future|plans to prosper you|renew their strength|wings like eagles|wings as eagles
gives me strength|strengthens me|my strength|my refuge|my rock|my fortress|my salvation|my help|my light
the joy of the lord|joy of the lord|fullness of joy|rejoice always|pray continually|pray without ceasing
give thanks|in all circumstances|this is the day|rejoice and be glad|be glad|he will rejoice over you
rejoice over you with singing|take great delight in you|great delight|delight yourself|the desires of your heart|delight yourself in the lord|delight in the lord
trust in the lord|with all your heart|lean not on your own understanding|acknowledge him|straight paths
guard your heart|a pure heart|a clean heart|create in me|a steadfast spirit|renew a right spirit
seek first|seek his kingdom|kingdom of heaven|kingdom of god|ask and it will be given|seek and you will find
knock and the door will be opened|works for the good|all things work together|all things are possible
nothing is impossible|nothing will be impossible|by grace|through faith|the gift of god|free gift
saved by grace|walk humbly|act justly|love mercy|do justice|love kindness|fruit of the spirit
the holy spirit|holy spirit|born again|it is finished|he is risen|he has risen|the cross
do not give up|not give up|do not lose heart|not grow weary|not become weary|run and not grow weary|run the race
a fortified tower|a strong tower|my hiding place|under his wings|refuge and strength|ever-present help
will not fall|will not be shaken|never leave you|never forsake you|with you wherever you go|i am with you
i am with you always|lamp for my feet|lamp unto my feet|a lamp|the word of god|your word
in the beginning|let there be light|the lord bless you|make his face shine|his love endures forever
steadfast love|unfailing love|my soul glorifies the lord|my soul magnifies the lord|bless the lord
taste and see|the lord is good|he restores my soul|still waters|green pastures|my cup overflows
goodness and mercy|surely goodness|the light of life|the true vine|abide in me|remain in me
more than conquerors|nothing can separate|separate us from the love|the love of god|love of christ
new heaven|no more tears|wipe every tear|behold, i make all things new|making everything new
jesus wept|the lord is my shepherd|the lord is my light
draw near to god|draw near|he will lift you up|lift you up|build each other up|encourage one another
carry each other's burdens|carry each other’s burdens|every good and perfect gift|perfect gift
the heavens declare|the lord will fight for you|fight for you|take heart|wait for the lord
done in love|bearing with one another in love|be completely humble|clothe yourselves|put on love
the lord is near|cheerful giver|a cheerful heart|let your light shine|salt of the earth|preach the gospel
humble yourselves|with all your might|work at it with all your heart
""".replace("\n", "|").split("|")
PHRASES = [p.strip() for p in PHRASES if p.strip()]

_PUNCT_END = re.compile(r"[,.;:!?—–]+[”’\"']*$")


def _bare(word):
    return re.sub(r"[^\w’']", "", word).lower().replace("’", "'")


def _tokens(text):
    """Words with character offsets and whether a clause ends after them."""
    return [(m.start(), m.end(), m.group(), bool(_PUNCT_END.search(m.group())))
            for m in re.finditer(r"\S+", text)]


def _split(text, s, e):
    """(before, phrase, after) around text[s:e], tidying quotes and edge punctuation."""
    phrase = text[s:e].strip().strip("“”‘’\"'")
    phrase = re.sub(r"[,;:—–]+$", "", phrase)
    after = text[e:].strip()
    if not re.sub(r"[\W_]", "", after):  # nothing but punctuation left
        after = ""
    after = re.sub(r"^[\s,.;:!?—–”’\"']+", "", after)  # never start a line with stray punctuation
    phrase = phrase.rstrip(".")  # a period looks stray on a featured phrase (keep ! and ?)
    return text[:s].strip(), phrase, after


def _emphasis(text, max_len=34):
    """Pick the short phrase a verse is about, e.g. 'eternal life', 'Be strong and courageous',
    'my shepherd', 'Prince of Peace'. max_len lets a layout ask for something shorter that its
    design can set large. Returns (before, phrase, after); phrase is '' if nothing fits."""
    low = text.lower().replace("’", "'")
    toks = _tokens(text)
    if len(toks) <= 3 and len(text) <= max_len + 1:  # "Jesus wept." is its own headline
        return _split(text, 0, len(text))

    # 1. a well-known phrase
    for p in PHRASES:
        m = re.search(r"(?<![\w'])" + re.escape(p) + r"(?![\w'])", low)
        if m and len(p) <= max_len:
            return _split(text, m.start(), m.end())

    # 2. otherwise score every short span that stays inside one clause
    words = [_bare(t[2]) for t in toks]
    best, best_sc = None, 0.0
    for i in range(len(toks)):
        for n in range(1, 5):
            j = i + n  # span is words[i:j]
            if j > len(toks) or any(toks[k][3] for k in range(i, j - 1)):
                break  # don't cross punctuation
            span = words[i:j]
            first, last = span[0], span[-1]
            if last in STOP or (first in STOP and first not in {"be", "do", "my", "his", "your", "our"}):
                continue
            if toks[j - 1][1] - toks[i][0] > max_len:
                break
            if any(x in ("but", "or", "nor") for x in span):
                continue
            if "and" in span[1:-1] and not all(WEIGHTS.get(span[k - 1], 0) >= 4 and WEIGHTS.get(span[k + 1], 0) >= 4
                                               for k in range(1, n - 1) if span[k] == "and"):
                continue  # "heart and lean" isn't a phrase; "love and faithfulness" is
            if n > 1 and WEIGHTS.get(last, 0) < 4:
                continue  # end on a word that carries meaning
            if n > 1 and WEIGHTS.get(first) == 1:
                continue  # "endures forever", not "God endures forever"
            if n >= 3 and sum(1 for x in span if x in STOP) > 1:
                continue  # "way you will fulfill" is filler, not a phrase
            content = [WEIGHTS.get(x, 2 if x not in STOP and len(x) > 3 else 0) for x in span]
            sc = sum(content)
            if first == "be" and n >= 2:
                sc += 3  # a command: "Be still", "Be kind"
            if first == "do" and n >= 3 and span[1] == "not":
                sc += 3  # "Do not fear"
            if n >= 2 and sum(1 for c in content if c >= 4) >= 2:
                sc += 2  # two strong words together: "pure heart", "renew strength"
            if n == 3 and span[1] == "of":
                sc += 2  # titles: "Prince of Peace", "light of life"
            if sum(1 for c in content if c) == 1 and max(content) <= 1:
                sc -= 2  # never feature a bare "God" or "Lord"
            sc -= 0.6 * max(0, n - 2) + 0.01 * i  # prefer short and early
            if sc > best_sc:
                best, best_sc = (i, j), sc
    if not best:
        return text, "", ""
    i, j = best
    return _split(text, toks[i][0], toks[j - 1][1])


def _tw(dr, s, font, tr=0):
    if not tr:
        return dr.textlength(s, font=font)
    return sum(dr.textlength(c, font=font) for c in s) + tr * max(len(s) - 1, 0)


def _wrap_t(dr, text, font, max_w, tr=0):
    lines, cur = [], ""
    for wd in text.split():
        trial = (cur + " " + wd).strip()
        if _tw(dr, trial, font, tr) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = wd
    if cur:
        lines.append(cur)
    if len(lines) > 1 and " " not in lines[-1]:
        prev = lines[-2].rsplit(" ", 1)
        if len(prev) == 2 and _tw(dr, prev[1] + " " + lines[-1], font, tr) <= max_w:
            lines[-2], lines[-1] = prev[0], prev[1] + " " + lines[-1]
    return lines


def _fit(dr, s, name, weight, target_w, cap, tr_em=0.0):
    """Font size at which s is exactly target_w wide (capped)."""
    f = _font(name, 100, weight)
    width = _tw(dr, s, f, 100 * tr_em) or 1
    return max(12, min(cap, int(100 * target_w / width)))


def _text(ops, y, s, font, fill, tr=0, x=None):
    ops.append({"k": "text", "y": y, "s": s, "font": font, "fill": fill, "tr": tr, "x": x})


def _lay_classic(dr, text, ref, w, box):
    x0, y0, x1, y1 = box
    max_w, max_h = x1 - x0, y1 - y0
    size = int(w * 0.072)
    while True:
        body = _font("verse", size, "Regular")
        lines = _wrap_t(dr, text, body, max_w)
        lh, gap = int(size * 1.45), int(size * 1.1)
        ref_size = max(int(size * 0.5), 22)
        block_h = lh * len(lines) + 2 * gap + ref_size
        if block_h <= max_h or size <= 26:
            break
        size -= 2
    ops, y = [], 0
    for line in lines:
        _text(ops, y, line, body, "main")
        y += lh
    y += gap - int(size * 0.35)
    ops.append({"k": "line", "y": y, "half": w * 0.035, "fill": "sub", "width": max(2, w // 450)})
    y += gap - int(size * 0.2)
    _text(ops, y, ref.upper(), _font("ref", ref_size, "Medium"), "sub", ref_size * 0.14)
    return ops, block_h, size


def _lay_framed(dr, text, ref, w, box):
    """Spaced capitals inside a thin gradient frame, with the key phrase in brush lettering."""
    before, phrase, after = _emphasis(text, 24)
    x0, y0, x1, y1 = box
    fx0, fx1 = w * 0.08, w * 0.92
    inner = (fx1 - fx0) * 0.84
    max_h = y1 - y0
    for s in range(int(w * 0.040), 14, -1):
        caps = _font("sans", s, "SemiBold")
        tr = s * 0.30
        top_lines = _wrap_t(dr, before.upper(), caps, inner, tr)
        bot_lines = _wrap_t(dr, after.upper(), caps, inner, tr)
        ps = _fit(dr, phrase, "brush", None, inner, int(s * 3.6)) if phrase else 0
        lh = int(s * 2.35)
        pad = int(s * 2.6)
        frame_h = pad * 2 + lh * (len(top_lines) + len(bot_lines)) + (int(ps * 1.45) if ps else 0) - int(s * 1.3)
        ref_s = int(s * 1.7)
        block_h = frame_h + int(s * 2.2) + int(ref_s * 1.2)
        if block_h <= max_h:
            break
    ops = [{"k": "rect", "box": (fx0, 0, fx1, frame_h), "fill": "accent", "width": max(3, w // 300)}]
    y = pad
    for line in top_lines:
        _text(ops, y, line, caps, "main", tr)
        y += lh
    if ps:
        pf = _font("brush", ps)
        y += int(ps * 0.05)
        _text(ops, y - int(s * 0.6), phrase, pf, "accent")
        y += int(ps * 1.4)
    for line in bot_lines:
        _text(ops, y, line, caps, "main", tr)
        y += lh
    _text(ops, frame_h + int(s * 2.2), ref, _font("brush", ref_s), "main")
    return ops, block_h, s


def _lay_bold(dr, text, ref, w, box):
    """Stacked lines that each fill the width, mixing tall bold capitals, light capitals and brush
    script; the key phrase is set largest."""
    before, phrase, after = _emphasis(text)
    x0, y0, x1, y1 = box
    inner = (x1 - x0) * 1.04
    max_h = y1 - y0
    best = None
    for target in range(15, 44, 2):  # characters per line: more per line = smaller type
        def chunk(t):
            out, cur = [], ""
            for wd in t.split():
                if cur and len(cur) + 1 + len(wd) > target:
                    out.append(cur)
                    cur = wd
                else:
                    cur = (cur + " " + wd).strip()
            return out + ([cur] if cur else [])
        lines = [(l, "sans") for l in chunk(before)]
        if phrase:
            lines.append((phrase, "condensed"))
        lines += [(l, "sans") for l in chunk(after)]
        if not lines:
            break
        if lines[0][1] == "sans" and len(lines) > 2 and len(lines[0][0]) >= 8:  # not "SO" filling a line
            lines[0] = (lines[0][0], "condensed")
        rest = [i for i, (l, f) in enumerate(lines) if f == "sans"]
        if len(rest) >= 2:  # one line in brush script for contrast
            i = max(rest, key=lambda i: len(lines[i][0]))
            lines[i] = (lines[i][0], "brush")
        spec = []
        for l, f in lines:
            if f == "condensed":
                s = _fit(dr, l.upper(), "condensed", None, inner, int(w * 0.30))
                spec.append((l.upper(), ("condensed", None), s, int(s * 0.92), 0))
            elif f == "brush":
                s = _fit(dr, l, "brush", None, inner * 0.96, int(w * 0.10))
                spec.append((l, ("brush", None), s, int(s * 1.25), 0))
            else:
                s = _fit(dr, l.upper(), "sans", "Light", inner, int(w * 0.085), 0.04)
                spec.append((l.upper(), ("sans", "Light"), s, int(s * 1.28), s * 0.04))
        ref_s = int(w * 0.055)
        block_h = sum(sp[3] for sp in spec) + int(ref_s * 0.8) + int(ref_s * 1.3)
        best = (spec, block_h, ref_s)
        if block_h <= max_h:
            break
    spec, block_h, ref_s = best
    scale = min(1.0, max_h / block_h)
    ops, y = [], 0
    for s_text, (name, weight), s, lh, tr in spec:
        if scale < 1:
            s, lh, tr = max(12, int(s * scale)), int(lh * scale), tr * scale
        _text(ops, y, s_text, _font(name, s, weight), "main", tr)
        y += lh
    y += int(ref_s * 0.8 * scale)
    _text(ops, y, ref, _font("brush", int(ref_s * scale)), "main")
    return ops, int(block_h * scale), int(ref_s * scale)


def _lay_elegant(dr, text, ref, w, box):
    """The key phrase large in italic display serif, the rest small and widely spaced."""
    before, phrase, after = _emphasis(text, 20)
    if not phrase:
        return _lay_classic(dr, text, ref, w, box)
    x0, y0, x1, y1 = box
    inner, max_h = x1 - x0, y1 - y0
    for s in range(int(w * 0.040), 14, -1):
        small = _font("verse", s, "Regular")
        tr = s * 0.16
        top_lines = _wrap_t(dr, before, small, inner, tr)
        bot_lines = _wrap_t(dr, after, small, inner, tr)
        ps = _fit(dr, phrase, "display-italic", "Regular", inner, int(w * 0.17))
        lh = int(s * 1.8)
        ref_s = max(18, int(s * 0.85))
        block_h = (lh * (len(top_lines) + len(bot_lines)) + int(ps * 1.45)
                   + int(s * 2.6) + ref_s)
        if block_h <= max_h:
            break
    ops, y = [], 0
    for line in top_lines:
        _text(ops, y, line, small, "main", tr)
        y += lh
    _text(ops, y, phrase, _font("display-italic", ps, "Regular"), "main")
    y += int(ps * 1.45)
    for line in bot_lines:
        _text(ops, y, line, small, "main", tr)
        y += lh
    y += int(s * 2.6) - ref_s
    _text(ops, y, ref.upper(), _font("ref", ref_s, "Medium"), "sub", ref_s * 0.3)
    return ops, block_h, s


def _keyword(text):
    """The one word (or very short phrase) to set huge, e.g. 'shepherd' from 'my shepherd'.
    Never a word that flips the meaning: 'do not fear' stays whole rather than becoming FEAR."""
    _, phrase, _ = _emphasis(text)
    ws = [_bare(x) for x in phrase.split()]
    if ws and ws[0] == "be" and len(ws) > 1 and WEIGHTS.get(ws[1], 0) >= 4:  # "Be strong" -> strong
        return re.sub(r"[^\w’']", "", phrase.split()[1])
    if {"not", "no", "never"} & set(ws):
        if len(phrase) <= 14:
            return phrase  # "do not fear", "Fear not"
        rest = text.replace(phrase, " ")  # something positive from the rest of the verse
        return _keyword_from(rest) or phrase
    return _keyword_from(phrase or text)


def _keyword_from(s):
    words = [re.sub(r"[^\w’']", "", wd) for wd in s.split()]
    words = [wd for wd in words if wd and _bare(wd) not in STOP and _bare(wd) not in ("fear", "afraid", "anxious")]
    if not words:
        return ""
    # strongest word; on a tie the later one, which is usually the noun ("eternal life" -> life)
    return max(reversed(words), key=lambda wd: WEIGHTS.get(_bare(wd), 2 if len(wd) > 3 else 0))


def _context(text, before, phrase, after):
    """The rest of the verse when its key phrase is already set large, with '…' where the phrase was,
    so the phrase isn't shown twice: 'Cast all your anxiety on him because …'."""
    if not phrase:
        return text
    before, after = before.rstrip(" ,;:—–"), after.lstrip(" ,;:—–")
    if before and after:
        return f"{before} … {after}"
    return f"{before} …" if before else (f"… {after}" if after else "")


def _lay_statement(dr, text, ref, w, box):
    """Huge bold serif, left-aligned and sitting low; the reference curves around the first line."""
    x0, y0, x1, y1 = box
    H = y1 - y0
    left, width = w * 0.08, w * 0.84
    for s in range(int(w * 0.21), 20, -2):
        f = _font("verse", s, "Bold")
        lines = _wrap_t(dr, text, f, width)
        lh = int(s * 1.1)
        block = lh * len(lines)
        if block <= H * 0.95 and max(_tw(dr, l, f) for l in lines) <= width:
            break
    ops = []
    y = H - block
    for i, line in enumerate(lines):
        _text(ops, y + i * lh, line, f, "main", x=left)
    rs = max(22, int(s * 0.3))
    rf = _font("sans", rs, "Medium")
    r = max(s * 0.5, _tw(dr, ref, rf, rs * 0.08) / 2.2)
    end = left + _tw(dr, lines[0], f)
    cx = end + r * 0.55
    if cx + r + rs > w * 0.96:  # no room beside the first line: curve over its start instead
        cx, cy, mid = left + r * 1.1, y - r * 0.35, -90
    else:
        cy, mid = y + s * 0.18, -50
    ops.append({"k": "arc", "s": ref, "font": rf, "tr": rs * 0.08, "cx": cx, "cy": cy, "r": r,
                "mid": mid, "fill": "sub"})
    return ops, H, s


def _lay_sideways(dr, text, ref, w, box):
    """The key phrase runs up the left edge in tall capitals; the verse sits beside it."""
    before, phrase, after = _emphasis(text, 26)
    rest = text  # the whole verse reads better than one with "…" where the phrase was
    word = (phrase or _keyword(text)).upper().rstrip(".!?")
    x0, y0, x1, y1 = box
    H = y1 - y0
    left = w * 0.06
    s = _fit(dr, word, "condensed", None, H * 0.98, int(w * 0.42))
    tile = _rotate(_text_tile(word, _font("condensed", s)), 90)
    if tile.width > w * 0.34:  # short word, very thick: keep the column readable
        tile = tile.resize((int(w * 0.34), int(tile.height * w * 0.34 / tile.width)), Image.BICUBIC)
    ops = [{"k": "tile", "img": tile, "x": left, "y": (H - tile.height) / 2, "fill": "accent"}]
    col_x = left + tile.width + w * 0.06
    col_w = w * 0.94 - col_x
    for vs in range(int(w * 0.062), 14, -1):
        vf = _font("verse", vs, "Regular")
        lines = _wrap_t(dr, rest, vf, col_w)
        lh = int(vs * 1.38)
        rs = max(16, int(vs * 0.55))
        block = lh * len(lines) + int(vs * 1.1) + rs
        if block <= H * 0.92:
            break
    y = (H - block) / 2
    for line in lines:
        _text(ops, y, line, vf, "main", x=col_x)
        y += lh
    y += int(vs * 1.1) - lh + vs
    _text(ops, y, ref.upper(), _font("sans", rs, "SemiBold"), "sub", rs * 0.25, x=col_x)
    return ops, H, vs


def _lay_lettered(dr, text, ref, w, box):
    """Hand-lettered feel: the key phrase in brush script on a rising slant with a swash,
    framed by small spaced capitals."""
    before, phrase, after = _emphasis(text, 22)
    if not phrase:
        return _lay_classic(dr, text, ref, w, box)
    x0, y0, x1, y1 = box
    H, inner = y1 - y0, w * 0.8
    for s in range(int(w * 0.04), 14, -1):
        caps = _font("sans", s, "Medium")
        tr = s * 0.2
        top = _wrap_t(dr, before.upper(), caps, inner, tr)
        bot = _wrap_t(dr, after.upper(), caps, inner, tr)
        ps = _fit(dr, phrase, "brush", None, inner * 0.9, int(w * 0.2))
        word = _text_tile(phrase, _font("brush", ps))
        sw = max(3, ps // 18)
        tile = Image.new("L", (word.width + ps, word.height + ps // 2), 0)
        tile.paste(word, (ps // 2, 0))
        sd = ImageDraw.Draw(tile)
        base = word.height + ps * 0.12
        pts = [(ps * 0.1 + t * (word.width + ps * 0.8), base + math.sin(t * math.pi * 1.6 + 0.3) * ps * 0.07)
               for t in [i / 40 for i in range(41)]]
        sd.line(pts, fill=255, width=sw, joint="curve")
        tile = _rotate(tile, 7)
        lh = int(s * 2.0)
        gap = int(s * 1.4)
        rs = max(16, int(s * 0.8))
        block = lh * (len(top) + len(bot)) + tile.height + 2 * gap + int(s * 2.2) + rs
        if block <= H:
            break
    ops, y = [], 0
    for line in top:
        _text(ops, y, line, caps, "main", tr)
        y += lh
    y += gap - int(s * 0.6)
    ops.append({"k": "tile", "img": tile, "x": (w - tile.width) / 2, "y": y, "fill": "accent"})
    y += tile.height + gap
    for line in bot:
        _text(ops, y, line, caps, "main", tr)
        y += lh
    y += int(s * 2.2) - lh + s
    _text(ops, y, ref.upper(), _font("sans", rs, "SemiBold"), "sub", rs * 0.3)
    return ops, block, s


def _lay_orbit(dr, text, ref, w, box):
    """The key phrase in heavy capitals inside a tilted orbit ring, with sparkles; the full verse
    small beneath."""
    before, phrase, after = _emphasis(text, 20)
    rest = text  # the whole verse reads better than one with "…" where the phrase was
    phrase = (phrase or _keyword(text)).upper().rstrip(".,;:")
    x0, y0, x1, y1 = box
    H = y1 - y0
    for scale in [1.0, 0.9, 0.8, 0.7, 0.6, 0.5]:
        words = phrase.split()
        lines = [phrase] if len(words) < 3 else [" ".join(words[:len(words) // 2]), " ".join(words[len(words) // 2:])]
        ps = int(min(_fit(dr, l, "sans", "Black", w * 0.52, int(w * 0.16)) for l in lines) * scale)
        pf = _font("sans", ps, "Black")
        plh = int(ps * 1.05)
        # the ring is tilted, so it needs room above and below the words or it cuts through them
        rx = max(_tw(dr, l, pf) for l in lines) / 2 * 1.22 + ps * 0.8
        ry = max(plh * len(lines) / 2 + ps * 0.9, rx * 0.42)
        ring = Image.new("L", (int(rx * 2) + 20, int(ry * 2) + 20), 0)
        ImageDraw.Draw(ring).ellipse([10, 10, rx * 2 + 10, ry * 2 + 10], outline=255, width=max(3, w // 350))
        ring = _rotate(ring, 12)
        vs = max(16, int(w * 0.038 * scale))
        vf = _font("verse", vs, "Regular")
        vlines = _wrap_t(dr, rest, vf, w * 0.78)
        vlh = int(vs * 1.4)
        rs = max(16, int(vs * 0.6))
        block = ring.height + int(vs * 1.2) + vlh * len(vlines) + int(vs * 1.4) + rs
        if block <= H:
            break
    ops = []
    cy = ring.height / 2
    ops.append({"k": "tile", "img": ring, "x": (w - ring.width) / 2, "y": 0, "fill": "sub"})
    y = cy - plh * len(lines) / 2
    for l in lines:
        _text(ops, y, l, pf, "accent")
        y += plh
    # sparkles: a cluster at upper left, one at lower right, two riding the ring
    sp = ps * 0.32
    for dx, dy, r in [(-0.95, -0.85, 1.0), (-0.72, -1.05, 0.6), (-0.8, -0.55, 0.45),
                      (0.9, 0.85, 0.9), (0.7, 1.05, 0.5)]:
        ops.append({"k": "sparkle", "cx": w / 2 + dx * rx, "cy": cy + dy * ry, "r": sp * r, "fill": "main"})
    y = ring.height + int(vs * 1.2)
    for l in vlines:
        _text(ops, y, l, vf, "main")
        y += vlh
    y += int(vs * 1.4) - vlh + vs
    _text(ops, y, ref.upper(), _font("sans", rs, "SemiBold"), "sub", rs * 0.3)
    return ops, block, vs


def _lay_keyword(dr, text, ref, w, box):
    """The verse small in italic capitals, then one word set huge underneath."""
    word = _keyword(text).upper()
    x0, y0, x1, y1 = box
    H = y1 - y0
    for s in range(int(w * 0.046), 12, -1):
        f = _font("display-italic", s, "Regular")
        lines = _wrap_t(dr, text, f, w * 0.8)
        lh = int(s * 1.4)
        rs = max(18, int(s * 0.7))
        ks = _fit(dr, word, "verse", "Medium", w * 0.7, int(w * 0.24), 0.06)
        block = lh * len(lines) + int(s * 1.6) + rs + int(ks * 0.7) + int(ks * 1.0)
        if block <= H:
            break
    ops, y = [], 0
    for l in lines:
        _text(ops, y, l, f, "main")
        y += lh
    y += int(s * 1.6) - lh + s
    _text(ops, y, ref.upper(), _font("ref", rs, "Medium"), "sub", rs * 0.2)
    y += rs + int(ks * 0.7)
    _text(ops, y, word, _font("verse", ks, "Medium"), "main", ks * 0.06)
    return ops, block, s


def _lay_quiet(dr, text, ref, w, box):
    """Small and left-aligned, low on the screen, so the photo does the talking."""
    x0, y0, x1, y1 = box
    H, left, width = y1 - y0, w * 0.10, w * 0.66
    for s in range(int(w * 0.044), 14, -1):
        f = _font("verse", s, "Regular")
        lines = _wrap_t(dr, text, f, width)
        lh = int(s * 1.5)
        rs = max(16, int(s * 0.62))
        block = lh * len(lines) + int(s * 1.2) + rs
        if block <= H * 0.6:
            break
    ops, y = [], H - block
    for line in lines:
        _text(ops, y, line, f, "main", x=left)
        y += lh
    y += int(s * 1.2) - lh + s
    _text(ops, y, ref.upper(), _font("ref", rs, "Medium"), "sub", rs * 0.22, x=left)
    return ops, H, s


def _lay_editorial(dr, text, ref, w, box):
    """Like a magazine page: the reference in small spaced capitals over a short rule, then the verse
    in a larger serif, left-aligned."""
    x0, y0, x1, y1 = box
    H, left, width = y1 - y0, w * 0.10, w * 0.80
    for s in range(int(w * 0.068), 16, -1):
        f = _font("verse", s, "Regular")
        lines = _wrap_t(dr, text, f, width)
        lh = int(s * 1.32)
        rs = max(16, int(s * 0.42))
        block = rs + int(s * 1.5) + lh * len(lines)
        if block <= H:
            break
    ops = []
    _text(ops, 0, ref.upper(), _font("ref", rs, "SemiBold"), "sub", rs * 0.3, x=left)
    ops.append({"k": "rule", "x": left, "y": rs + int(s * 0.55), "len": w * 0.09, "fill": "accent",
                "width": max(2, w // 400)})
    y = rs + int(s * 1.5)
    for line in lines:
        _text(ops, y, line, f, "main", x=left)
        y += lh
    return ops, block, s


def _lay_collage(dr, text, ref, w, box):
    """The boldest one: every line a different size and typeface, the key phrase huge and in color,
    small linking words ("a", "for my") turned on their side beside the line they lead into, and one
    line tilted. It still reads top to bottom, line by line."""
    before, phrase, after = _emphasis(text)
    x0, y0, x1, y1 = box
    max_h = y1 - y0

    def chunks(t, target):  # short lines, broken after punctuation where it can
        out, cur = [], ""
        for wd in t.split():
            if cur and len(cur) + 1 + len(wd) > target:
                out.append(cur)
                cur = wd
            else:
                cur = (cur + " " + wd).strip()
            if cur and cur[-1] in ",;:.!?" and len(cur) >= target * 0.45:
                out.append(cur)
                cur = ""
        return out + ([cur] if cur else [])

    def plan(target):
        segs = [(c, False) for c in chunks(before, target)]
        if phrase:
            segs.append((phrase, True))
        segs += [(c, False) for c in chunks(after, target)]
        rows, carry = [], []
        for i, (c, is_key) in enumerate(segs):
            ws = c.split()
            # a line of only small words ("a", "to you") leads into the next line instead
            if (not is_key and i + 1 < len(segs) and all(_bare(x) in STOP for x in ws)
                    and len(" ".join(carry + ws)) <= 14):
                carry += ws
                continue
            lead, carry = carry, []
            while len(ws) > 1 and _bare(ws[0]) in STOP and len(" ".join(lead + ws[:1])) <= 7:
                lead.append(ws.pop(0))
            rows.append((" ".join(lead), " ".join(ws), is_key))
        return rows

    # typefaces in turn (the big condensed face is kept for the key phrase)
    cycle = [("sans", "Light", True), ("display-italic", "Regular", False), ("verse", "Bold", False),
             ("brush", None, False)]
    caps = {"condensed": int(w * 0.26), "sans": int(w * 0.085), "display-italic": int(w * 0.13),
            "brush": int(w * 0.14), "verse": int(w * 0.11)}
    side_gap = w * 0.025

    def line(s_text, name, weight, avail, cap, tr_em):
        s = _fit(dr, s_text, name, weight, avail, cap, tr_em)
        t = _text_tile(s_text, _font(name, s, weight), s * tr_em)
        return t.crop(t.getbbox() or (0, 0, 1, 1))

    tries = [(t, sc) for t in (12, 14, 16, 19, 22, 26, 30) for sc in (1.0, 0.9, 0.8, 0.7)]
    tries += [(30, sc) for sc in (0.62, 0.55, 0.48, 0.42)]  # very long verses: keep shrinking until it fits
    for target, scale in tries:
        if True:
            inner = (x1 - x0) * 1.06 * scale
            rows, k = [], 0
            for lead, body, is_key in plan(target):
                if is_key:
                    name, weight, upper = "condensed", None, True
                else:
                    name, weight, upper = cycle[k % len(cycle)]
                    k += 1
                s_text = body.upper() if upper else body
                tr_em = 0.12 if name == "sans" else 0
                cap = int(caps[name] * scale)
                t = line(s_text, name, weight, inner, cap, tr_em)
                side, flat = None, False
                if lead:
                    lt = lead.upper()
                    # sideways: as tall as the line allows, then the line refitted beside it
                    ls = int(min(t.height * 0.42, w * 0.07 * scale))
                    lf = _font("sans", ls, "SemiBold")
                    longest = _tw(dr, lt, lf, ls * 0.15)
                    if longest > t.height * 0.95:
                        ls = max(14, int(ls * t.height * 0.95 / longest))
                    side = _rotate(_text_tile(lt, _font("sans", ls, "SemiBold"), ls * 0.15), 90)
                    if ls < w * 0.03 * scale:  # too small upright: set it flat above the line instead
                        fs = max(16, int(w * 0.042 * scale))
                        side, flat = _text_tile(lt, _font("sans", fs, "SemiBold"), fs * 0.2), True
                        side = side.crop(side.getbbox() or (0, 0, 1, 1))
                    else:
                        t = line(s_text, name, weight, inner - side.width - side_gap, cap, tr_em)
                if name == "brush":
                    t = _rotate(t, 5)  # the hand-lettered lines tilt up a little
                rows.append((t, side, flat, "accent" if is_key else "main"))
            gap = int(w * 0.024 * scale)
            heights = [(side.height + gap // 2 + t.height) if flat else
                       max(t.height, side.height if side is not None else 0)
                       for t, side, flat, _ in rows]
            rs = max(16, int(w * 0.034 * scale))
            block_h = sum(heights) + gap * (len(rows) - 1) + int(rs * 2.2) + rs
            if block_h <= max_h:
                break

    ops, y = [], 0
    for (t, side, flat, fill), rh in zip(rows, heights):
        if side is None:
            ops.append({"k": "tile", "img": t, "x": (w - t.width) / 2, "y": y, "fill": fill})
        elif flat:
            ops.append({"k": "tile", "img": side, "x": (w - side.width) / 2, "y": y, "fill": "sub"})
            ops.append({"k": "tile", "img": t, "x": (w - t.width) / 2, "y": y + side.height + gap // 2, "fill": fill})
        else:  # linking words upright beside the line, sitting on the same baseline
            sx = (w - side.width - side_gap - t.width) / 2
            ops.append({"k": "tile", "img": side, "x": sx, "y": y + rh - side.height, "fill": "sub"})
            ops.append({"k": "tile", "img": t, "x": sx + side.width + side_gap, "y": y + rh - t.height, "fill": fill})
        y += rh + gap
    y += int(rs * 2.2) - gap
    _text(ops, y, ref.upper(), _font("sans", rs, "SemiBold"), "sub", rs * 0.3)
    return ops, block_h, rs


def _flow(dr, segs, reg, bold, sp, avail, hot=None):
    """Break (word, faint, bold, hot, ...) segments into lines; avail(i) -> (indent, width) of line i.
    A verse number (bold segment) never ends a line: it moves down with the word after it.
    Returns lines of (seg, x, width) with x counted from the line's indent."""
    lines, cur, x = [], [], 0.0
    ind, width = avail(0)
    for i, seg in enumerate(segs):
        wd = dr.textlength(seg[0], font=bold if seg[2] else hot if hot and seg[3] else reg)
        need = wd
        if seg[2] and i + 1 < len(segs) and not segs[i + 1][2]:
            need += sp + dr.textlength(segs[i + 1][0], font=reg)
        if cur and x + need > width:
            lines.append(cur)
            cur, x = [], 0.0
            ind, width = avail(len(lines))
        cur.append((seg, ind + x, wd))
        x += wd + sp
    lines.append(cur)
    return lines


def _home_passage(img, text, ref, ctx, color, shadow=False, bottom_frac=0.41, top_frac=0.09, faint_color=None):
    """In context's Home Screen (homepassage=1), set in the top rows so the apps below sit on plain photo
    (iOS 18 lets apps sit anywhere). Today's verse is large on its own lines; the scripture just before
    and after it is small, faint and softly out of focus above and below, so it still reads as a passage."""
    w, h = img.size
    before, bnum, after, anum, cnum = (tuple(ctx) + ("",) * 5)[:5]
    left, width = w * 0.08, w * 0.84
    if w > h * 0.8:  # iPad: a centered page, not a line across the whole screen
        width = min(width, h * 0.62)
        left = (w - width) / 2
    dr = ImageDraw.Draw(img)
    top, bottom = h * top_frac, h * bottom_frac
    room = bottom - top
    col = lambda i: (0.0, width)

    # today's verse: as large as fits in about half the space
    words = [(cnum.replace("-", "–"), False, True, True)] if cnum else []
    words += [(x, False, False, True) for x in text.split()]
    for big in range(int(w * 0.078), int(w * 0.044) - 1, -1):
        vf, vb = _font("verse", big, "Medium"), _font("verse", int(big * 0.55), "Bold")
        vlh, vsp = int(big * 1.3), dr.textlength(" ", font=vf)
        vlines = _flow(dr, words, vf, vb, vsp, col, vf)
        if len(vlines) * vlh <= room * 0.55:
            break

    # the passage around it, small
    small = max(14, int(w * 0.034))
    sf, sb = _font("verse", small, "Regular"), _font("verse", int(small * 0.64), "Bold")
    slh, ssp, gap = int(small * 1.45), dr.textlength(" ", font=sf), small * 0.9
    rf = _font("verse", max(12, int(small * 0.85)), "Bold")
    ref_h = small * 1.6
    spare = max(0, int((room - len(vlines) * vlh - ref_h - 2 * gap) // slh))
    blines = _flow(dr, ([(bnum, True, True, False)] if bnum else []) + [(x, True, False, False) for x in before.split()],
                   sf, sb, ssp, col) if before else []
    alines = _flow(dr, ([(anum, True, True, False)] if anum else []) + [(x, True, False, False) for x in after.split()],
                   sf, sb, ssp, col) if after else []
    nb = min(len(blines), spare // 2 if alines else spare)
    na = min(len(alines), spare - nb)
    nb = min(len(blines), spare - na)  # give any lines the other side can't use back
    cut_b, cut_a = nb < len(blines), na < len(alines)
    blines, alines = blines[len(blines) - nb:] if nb else [], alines[:na]

    faint, lit = Image.new("L", (w, h), 0), Image.new("L", (w, h), 0)
    fd, ld = ImageDraw.Draw(faint), ImageDraw.Draw(lit)
    block = (len(blines) * slh + (gap if blines else 0) + len(vlines) * vlh + (gap if alines else 0)
             + len(alines) * slh + ref_h)
    y = top + max(0, (room - block) / 2)

    def put(pen, lines, lh, reg, bold, nudge, fill, lead="", tail=""):
        nonlocal y
        for i, line in enumerate(lines):
            for j, ((word, _f, isb, _h), x, wd) in enumerate(line):
                if lead and i == 0 and j == 0:  # hangs in the margin, so the line keeps its measure
                    pen.text((left + x - dr.textlength(lead, font=reg), y), lead, font=reg, fill=fill)
                if tail and i == len(lines) - 1 and j == len(line) - 1:
                    word = word.rstrip(",;:") + tail
                pen.text((left + x, y + (nudge if isb else 0)), word, font=bold if isb else reg, fill=fill)
            y += lh

    put(fd, blines, slh, sf, sb, small * 0.1, 135, lead="…" if cut_b else "")
    y += gap if blines else 0
    put(ld, vlines, vlh, vf, vb, big * 0.12, 255)
    y += gap if alines else 0
    put(fd, alines, slh, sf, sb, small * 0.1, 135, tail="…" if cut_a else "")
    ld.text((left, y + small * 0.45), ref.upper(), font=rf, fill=200)
    faint = faint.filter(ImageFilter.GaussianBlur(max(1.2, small * 0.06)))
    if faint_color and faint_color != color:  # today's verse in the tint, the passage around it plain
        img.paste(Image.new("RGB", (w, h), faint_color), (0, 0), faint)
        img.paste(Image.new("RGB", (w, h), color), (0, 0), lit)
        return
    img.paste(Image.new("RGB", (w, h), color), (0, 0), ImageChops.lighter(faint, lit))


def _fill_passage(img, text, ref, ctx, color, accent, shadow=False):
    """fill=1 on a Mac: the whole desktop filled with the passage in three columns like a Bible page,
    today's verse bright with its number in the accent color, the rest quieter around it."""
    w, h = img.size
    before, bnum, after, anum, cnum = (tuple(ctx) + ("",) * 5)[:5]
    cols, gut = 3, w * 0.035
    left, right, top, bottom = w * 0.07, w * 0.93, h * 0.09, h * 0.83  # clear of the menu bar and Dock
    if len(f"{before} {text} {after}".split()) < 150:  # too little for three columns: one, centered
        cols, left, right = 1, w * 0.27, w * 0.73
    colw, room = (right - left - gut * (cols - 1)) / cols, bottom - top
    dr = ImageDraw.Draw(img)

    def segs(nb, na):
        bw, aw = before.split(), after.split()
        b, a = bw[len(bw) - nb:] if nb else [], aw[:na]
        out = [(bnum, True, True, False)] if b and bnum and nb == len(bw) else []
        out += [(x, True, False, False) for x in b]
        out += [(cnum.replace("-", "–"), False, True, True)] if cnum else []
        out += [(x, False, False, True) for x in text.split()]
        out += [(anum, True, True, False)] if a and anum else []
        return out + [(x, True, False, False) for x in a]

    def rows_of(lines):
        return -(-len(lines) // cols)

    nb, na = len(before.split()), len(after.split())
    for size in range(int(h * (0.032 if cols > 1 else 0.042)), max(13, int(h * 0.0125)) - 1, -1):
        reg, bold = _font("verse", size, "Regular"), _font("verse", int(size * 0.62), "Bold")
        semi = _font("verse", size, "SemiBold")
        lh, sp = int(size * 1.5), dr.textlength(" ", font=reg)
        lines = _flow(dr, segs(nb, na), reg, bold, sp, lambda i: (0.0, colw), semi)
        if rows_of(lines) * lh <= room:
            break
    while rows_of(lines) * lh > room and (nb or na):  # a very long passage: trim the far ends
        nb, na = (nb - 1, na) if nb >= na and nb else (nb, na - 1)
        lines = _flow(dr, segs(nb, na), reg, bold, sp, lambda i: (0.0, colw), semi)
    rows = rows_of(lines)
    y0 = top + (room - rows * lh) / 2
    faint, lit, num = (Image.new("L", (w, h), 0) for _ in range(3))
    pens = {k: ImageDraw.Draw(m) for k, m in (("faint", faint), ("lit", lit), ("num", num))}
    end = (left, y0)
    for i, line in enumerate(lines):
        cx, y = left + (i // rows) * (colw + gut), y0 + (i % rows) * lh
        for (word, _f, isb, hot), x, wd in line:
            pen = "num" if hot and isb else "lit" if hot else "faint"
            pens[pen].text((cx + x, y + (size * 0.12 if isb else 0)), word,
                           font=bold if isb else semi if hot else reg, fill=250 if hot else 140)
            if hot:
                end = (cx + x + wd, y)
    if shadow:  # light text over a photo: a soft dark glow behind today's verse
        glow = lit.filter(ImageFilter.GaussianBlur(size * 0.45)).point(lambda v: int(v * 0.6))
        img.paste(Image.new("RGB", (w, h), "#000000"), (0, 0), glow)
    img.paste(Image.new("RGB", (w, h), color), (0, 0), ImageChops.lighter(faint, lit))
    img.paste(Image.new("RGB", (w, h), accent), (0, 0), num)
    rf = _font("verse", max(12, int(size * 0.62)), "Bold")  # the reference, small, at the end of the block
    r = ref.upper()
    dr = ImageDraw.Draw(img)
    dr.text((right - dr.textlength(r, font=rf), y0 + rows * lh + lh * 0.5), r, font=rf, fill=accent)


def _lay_context(dr, text, ref, w, box):
    """Like a sermon slide: the verse before and after, faint, today's bright with inline verse
    numbers, and its key phrase in a marker box. Without neighbours it is just the verse."""
    ctx = getattr(_font_swap, "context", None) or ("", "", "", "", "")
    before, bnum, after, anum, cnum = (list(ctx) + [""] * 5)[:5]
    H, left, width = box[3] - box[1], w * 0.10, w * 0.80
    bw = before.split()
    if len(bw) > 22:
        bw = ["…" + bw[-22]] + bw[-21:]  # the ellipsis rides on its first word; the verse number would mislead
        bnum = ""
    aw = after.split()
    if len(aw) > 18:
        aw = aw[:18]
    if aw and len(after.split()) > len(aw):
        aw[-1] += "…"
    _, phrase, _ = _emphasis(text)
    pw = {_bare(x) for x in phrase.split()} if phrase and len(phrase) < len(text.strip()) - 1 else set()
    # the words of the featured phrase, matched in order so a repeated word elsewhere isn't boxed
    vw = text.split()
    hot = [False] * len(vw)
    if pw:
        pl = [_bare(x) for x in phrase.split()]
        for i in range(len(vw) - len(pl) + 1):
            if [_bare(x) for x in vw[i:i + len(pl)]] == pl:
                hot[i:i + len(pl)] = [True] * len(pl)
                break
    segs = []  # (word, faint, bold, hot)
    if bnum and bw:
        segs.append((bnum, True, True, False))
    segs += [(x, True, False, False) for x in bw]
    if cnum and (bw or aw):
        segs.append((cnum, False, True, False))
    segs += [(x, False, False, h) for x, h in zip(vw, hot)]
    if anum and aw:
        segs.append((anum, True, True, False))
    segs += [(x, True, False, False) for x in aw]

    for s in range(int(w * 0.062), 15, -1):
        reg, bold = _font("verse", s, "Regular"), _font("verse", int(s * 0.8), "Bold")
        lh, sp = int(s * 1.32), dr.textlength(" ", font=reg)
        lines = _flow(dr, segs, reg, bold, sp, lambda i: (0.0, width))
        rs, gap = max(16, int(s * 0.62)), int(s * 1.1)
        block = lh * len(lines) + gap + rs
        if block <= H:
            break
    ops, pad = [], int(s * 0.12)
    for li, line in enumerate(lines):
        y = li * lh
        # the marker: one box per run of featured words on this line, drawn before any knocked-out word
        run = None
        for (word, faint, isb, hotw), x, wd in line + [(("", False, False, False), 0, 0)]:
            if hotw:
                run = [run[0] if run else x, x + wd]
            elif run:
                ops.append({"k": "bar", "fill": "accent", "r": int(s * 0.08),
                            "box": (left + run[0] - pad, y + int(s * 0.1), left + run[1] + pad, y + lh - int(s * 0.04))})
                run = None
        for (word, faint, isb, hotw), x, wd in line:
            f = bold if isb else reg
            fy = y + (int(s * 0.1) if isb else 0)
            if hotw:
                ops.append({"k": "text", "y": fy, "s": word, "font": f, "fill": "accent", "tr": 0, "x": left + x, "a": 0})
                continue
            op = {"k": "text", "y": fy, "s": word, "font": f, "fill": "sub" if faint else "main", "tr": 0, "x": left + x}
            if faint:
                op["a"] = 100
            ops.append(op)
    ry = lh * len(lines) + gap
    rf = _font("verse", rs, "Regular")
    ops.append({"k": "text", "y": ry, "s": ref, "font": rf, "fill": "main", "tr": 0,
                "x": w * 0.90 - _tw(dr, ref, rf)})
    return ops, block, s


LAYOUTS = {"classic": _lay_classic, "framed": _lay_framed, "bold": _lay_bold, "elegant": _lay_elegant,
           "statement": _lay_statement, "sideways": _lay_sideways, "lettered": _lay_lettered,
           "orbit": _lay_orbit, "keyword": _lay_keyword, "quiet": _lay_quiet, "editorial": _lay_editorial,
           "collage": _lay_collage, "context": _lay_context}


def _hgradient(w, h, c1, c2):
    strip = Image.new("RGB", (512, 1))
    a, b = _hex(c1), _hex(c2)
    strip.putdata([_mix(a, b, i / 511) for i in range(512)])
    return strip.resize((w, h), Image.BILINEAR)


# --- drawing helpers that produce grayscale "tiles" (coverage masks) that can be rotated

_probe = ImageDraw.Draw(Image.new("L", (1, 1)))


def _text_tile(s, font, tr=0):
    """Text drawn white-on-black, cropped tight to the ink."""
    asc, desc = font.getmetrics()
    pad = int(font.size * 0.4)
    tile = Image.new("L", (int(_tw(_probe, s, font, tr)) + 2 * pad, asc + desc + 2 * pad), 0)
    td = ImageDraw.Draw(tile)
    if tr:
        x = pad
        for c in s:
            td.text((x, pad), c, font=font, fill=255, anchor="la")
            x += td.textlength(c, font=font) + tr
    else:
        td.text((pad, pad), s, font=font, fill=255, anchor="la")
    return tile.crop(tile.getbbox() or (0, 0, 1, 1))


def _rotate(tile, angle):
    """Rotate counter-clockwise by angle degrees, growing the canvas, cropped tight."""
    r = tile.rotate(angle, expand=True, resample=Image.BICUBIC)
    return r.crop(r.getbbox() or (0, 0, 1, 1))


def _paste_max(mask, tile, x, y):
    x, y = int(round(x)), int(round(y))
    region = mask.crop((x, y, x + tile.width, y + tile.height))
    mask.paste(ImageChops.lighter(region, tile), (x, y))


def _sparkle_pts(cx, cy, r):
    pts = []
    for i in range(8):
        a = math.pi / 4 * i - math.pi / 2
        rr = r if i % 2 == 0 else r * 0.2
        pts.append((cx + rr * math.cos(a), cy + rr * math.sin(a)))
    return pts


def _draw_ops(masks, ops, oy):
    """Draw layout ops into per-color coverage masks, shifted down by oy."""
    w, h = masks["main"].size
    for op in ops:
        m = masks.get(op["fill"])
        if m is None:  # a fill in its own color, like "c:#7fb3ff" (one per calendar)
            m = masks[op["fill"]] = Image.new("L", next(iter(masks.values())).size, 0)
        d = ImageDraw.Draw(m)
        k = op["k"]
        if k == "text":
            width = _tw(d, op["s"], op["font"], op["tr"])
            x = op["x"] if op["x"] is not None else w / 2 - width / 2
            if op["tr"]:
                for c in op["s"]:
                    d.text((x, oy + op["y"]), c, font=op["font"], fill=op.get("a", 255), anchor="la")
                    x += d.textlength(c, font=op["font"]) + op["tr"]
            else:
                d.text((x, oy + op["y"]), op["s"], font=op["font"], fill=op.get("a", 255), anchor="la")
        elif k == "tile":  # a pre-rendered (maybe rotated) grayscale image, placed by its top-left
            _paste_max(m, op["img"], op["x"], oy + op["y"])
        elif k == "image":  # a finished RGBA picture (pasted by render); only its alpha is measured here
            _paste_max(m, op["img"].getchannel("A"), op["x"], oy + op["y"])
        elif k == "line":
            y = oy + op["y"]
            d.line([(w / 2 - op["half"], y), (w / 2 + op["half"], y)], fill=255, width=op["width"])
        elif k == "rule":  # a short left-anchored line
            y = oy + op["y"]
            d.line([(op["x"], y), (op["x"] + op["len"], y)], fill=255, width=op["width"])
        elif k == "poly":
            d.line([(x, oy + y) for x, y in op["pts"]], fill=255, width=op["width"], joint="curve")
        elif k == "rect":
            bx0, by0, bx1, by1 = op["box"]
            d.rectangle([bx0, oy + by0, bx1, oy + by1], outline=255, width=op["width"])
        elif k == "dot":
            r = op["r"]
            d.ellipse([op["cx"] - r, oy + op["cy"] - r, op["cx"] + r, oy + op["cy"] + r], fill=op.get("a", 255))
        elif k == "bar":
            bx0, by0, bx1, by1 = op["box"]
            if bx1 > bx0:
                d.rounded_rectangle([bx0, oy + by0, bx1, oy + by1], radius=op.get("r", (by1 - by0) / 2),
                                    fill=op.get("a", 255))
        elif k == "sparkle":
            d.polygon(_sparkle_pts(op["cx"], oy + op["cy"], op["r"]), fill=255)
        elif k == "arc":  # text running clockwise around a circle, letters upright to the outside
            r, font = op["r"], op["font"]
            total = _tw(d, op["s"], font, op["tr"])
            theta = math.radians(op["mid"]) - total / r / 2
            for c in op["s"]:
                cw = d.textlength(c, font=font)
                a = theta + (cw / 2) / r
                if c.strip():
                    t = _rotate(_text_tile(c, font), -math.degrees(a) - 90)
                    px = op["cx"] + r * math.cos(a) - t.width / 2
                    py = oy + op["cy"] + r * math.sin(a) - t.height / 2
                    _paste_max(m, t, px, py)
                theta += (cw + op["tr"]) / r


NIGHT_OF = {"light": "dark", "sepia": "night", "linen": "dark", "easter": "advent"}


def render(text, ref, w=1206, h=2622, theme="dark", bg=None, fg=None, top=0.30, seed=0,
           layout="classic", accent=None, home=False, day=None, extras=(), note="", night=False,
           period_week=False, bottom=0.86, series="", band_bottom=0.74, photo=None, photo_look=None, spot=False, font=None,
           textsize=None, place="auto", context=None, lastweek=None, fill=False, home_rows=3,
           home_pos="top", tint=False, tint_only=False, agenda=None):
    arts = ART
    if photo:  # the visitor's own photo: centered, or framed and filtered as they chose (photo_look)
        theme = "_photo"
        crop, filt, hcrop, _vy = photo_look or (None, "", None, None)
        crop = hcrop if home and hcrop else crop
        arts = dict(ART, _photo=lambda w, h, rng: _art_photo(io.BytesIO(photo), w, h, rng, center=True, crop=crop, filt=filt))
    if night and theme in NIGHT_OF:  # light styles swap to a dark one; others are dimmed below
        theme = NIGHT_OF[theme]
        bg = fg = None
    shadow = False
    if theme in arts:
        rng = random.Random(f"{theme}-{seed}")
        img, fg_c, muted, shadow = (arts[theme](w, h, rng, day=day) if theme in SEASONAL
                                    else arts[theme](w, h, rng))
        if fg:
            fg_c = muted = "#" + fg
    else:
        bg_c, fg_c, muted = THEMES.get(theme, THEMES["dark"])
        bg_c, fg_c = "#" + (bg or bg_c), "#" + (fg or fg_c)
        muted = "#" + muted if not fg else fg_c
        img = Image.new("RGB", (w, h), bg_c)

    if night and sum(_hex(fg_c)) < 380:  # a custom light background: swap to dark
        img, fg_c, muted = Image.new("RGB", (w, h), "#141416"), "#f2ede4", "#9a9488"
    elif night and theme in arts:  # dim the art so the screen isn't bright in the dark
        img = Image.blend(img, Image.new("RGB", (w, h), "#000000"), 0.45)
        fg_c, muted = "#" + (fg or "e9e6ef"), "#" + (fg or "a8a3b3")
        shadow = True

    # tint=1: one steady color (a custom accent, else the photo's own, else a fixed one for plain styles)
    # for the In context highlight, the Home Screen verse and the visitor's tinted app icons, so all match
    steady = ("#" + accent,) * 2 if accent else _accent_for(img, sum(_hex(fg_c)) < 380, theme in arts, 0)
    if tint_only:
        return steady[0]
    if tint and not accent:
        accent = steady[0].lstrip("#")

    if home:  # Home Screen: the same background, softened and dimmed so app icons stay readable
        # with a verse (homepassage=1) it sits in rows of apps the visitor keeps empty: 3 or 2 of the six,
        # at the top, in the middle, or at the bottom just above the dock
        if w < h * 0.8:
            r0, pitch = 0.098, 0.116  # iPhone: where the first row of icons starts, and the row spacing
        else:
            r0, pitch = 0.09, 0.105   # iPad (square picture, upright)
        first = {"top": 0, "middle": (6 - home_rows) // 2, "bottom": 6 - home_rows}.get(home_pos, 0)
        rt = 0.09 if first == 0 else r0 + first * pitch - 0.005
        hb = r0 + (first + home_rows) * pitch - 0.04
        if theme in arts:
            sharp = img
            img = img.filter(ImageFilter.GaussianBlur(w / 40))
            if text:  # the photo stays sharp behind the verse, fading to soft where the apps are
                fh = int(h * 0.07)
                ramp = Image.linear_gradient("L").resize((w, fh))
                mask = Image.new("L", (w, h), 0)
                a, b = (0 if first == 0 else int(h * rt) - fh // 2), int(h * hb) - fh // 2
                mask.paste(255, (0, a, w, b))
                mask.paste(ImageOps.invert(ramp), (0, b))
                if first:
                    mask.paste(ramp, (0, a - fh))
                img = Image.composite(sharp, img, mask)
            img = Image.blend(img, Image.new("RGB", (w, h), "#000000"), 0.22)
        if not text:
            return _encode(img, theme in arts)
        if layout == "context":  # In context: today's verse large, the verses around it small and faint
            _font_swap.map = FONT_CHOICES.get(font, {})
            try:  # light text goes pure white here, so the verse pops off the photo; dark text stays as it is
                plain = "#ffffff" if sum(_hex(fg_c)) >= 380 else fg_c
                _home_passage(img, text, ref, context or ("",) * 5, steady[0] if tint else plain,
                              top_frac=rt, bottom_frac=hb, faint_color=plain)
            finally:
                _font_swap.map = {}
            return _encode(img, theme in arts)
        # any other layout: drawn in its own style, just set in the empty rows and without the extras
        top, bottom, band_bottom = rt, hb, hb
        if tint:  # the whole verse in the tint, like the icons
            fg_c = muted = steady[0]
        extras, note, series, lastweek, period_week = (), "", "", None, False

    on_light = sum(_hex(fg_c)) < 380  # dark text means a light background
    accent = (("#" + accent),) * 2 if accent else _accent_for(img, on_light, theme in arts, seed)
    if fill and context is not None and text and w > h * 1.2:  # a Mac desktop filled with scripture
        if theme in arts:
            img = Image.blend(img, Image.new("RGB", (w, h), "#000000"), 0.4)
        _fill_passage(img, text, ref, context, fg_c, accent[0], shadow=theme in arts and not on_light)
        return _encode(img, theme in arts)

    # iPad (square, so it survives rotation) and Mac (landscape): the verse is set in a phone-shaped
    # column in the middle, so every layout looks the same as on the phone, just with more photo around it.
    full_w, dx = w, 0
    if w > h * 0.62:
        w = int(h * 0.62)
        if layout == "context" and full_w > h * 1.2:  # a Mac: In context reads like a slide, a wide block of text
            w = int(min(full_w * 0.52, h * 1.0))
        dx = (full_w - w) // 2
        if full_w > h * 1.2:  # a Mac: room to set the column at either side too
            spots = {"left": int(full_w * 0.06), "center": dx, "right": full_w - w - int(full_w * 0.06)}
            if agenda is not None:  # a calendar takes the other side: the verse goes left unless asked right
                place = "right" if place == "right" else "left"
            if place == "auto":
                place = _calm_spot(img, spots, w) if theme in arts else "center"  # (the visitor's photo too)
            dx = spots.get(place, dx)
    margin = int(w * 0.11)
    dr = ImageDraw.Draw(img)
    band_left = w * 0.10 if layout in LEFT_LAYOUTS else None  # match the verse's left edge
    today_events = None
    if agenda is not None and full_w <= h * 1.2 and not home and not agenda.get("failed"):  # a phone or iPad: today's list
        cols = _cal_colors(len(agenda.get("names", [])) or 1, accent[0], on_light)
        dd = agenda["day"]
        today_events = []
        for s_, e_, title, allday, ci in agenda["events"]:
            if allday:
                if s_.date() <= dd < max(e_, s_ + timedelta(days=1)).date():
                    today_events.append(("All day", title, cols[ci % len(cols)]))
            elif s_.date() == dd:
                today_events.append((s_.strftime("%-I:%M %p").replace(":00", ""), title, cols[ci % len(cols)]))
    band, band_h = (_band(dr, w, h, day or date.today(), extras, note, period_week, series, band_left, lastweek, today_events)
                    if (extras or note or period_week or series or lastweek or today_events is not None) else ([], 0))
    # The calendar ends well above the bottom: iOS shows notifications (and "No Older Notifications")
    # in the lower quarter of the Lock Screen, above the flashlight and camera buttons.
    band_y = int(h * min(bottom, band_bottom)) - band_h
    box_bottom = band_y - int(w * 0.07) if band else int(h * bottom)  # clear of the clock and bottom buttons
    box = (margin, int(h * top), w - margin, box_bottom)
    lay = LAYOUTS.get(layout, _lay_classic)
    _font_swap.map = FONT_CHOICES.get(font, {})
    _font_swap.context = context
    try:
        ops, block_h, size = lay(dr, text, ref, w, box)
    finally:
        _font_swap.map = {}
        _font_swap.context = None
    oy = box[1] + max(0, (box[3] - box[1] - block_h) // 2)

    masks = {k: Image.new("L", (w, h), 0) for k in ("main", "sub", "accent", "shape")}  # shape: pictures, measured not painted
    _draw_ops(masks, ops, oy)
    if textsize in ("small", "large"):  # scale the drawn verse about its center
        size = int(size * _scale_text(masks, w, box, 0.84 if textsize == "small" else 1.2))
    dy = _place_band(masks, band, w, h, int(h * top), band_y, layout) if band else 0
    vy = photo_look[3] if photo and photo_look else None
    if photo and not home:  # the visitor's own photo: move the verse (and band) to its calmest stretch,
        lo, hi = int(h * max(top, 0.27)), int(h * (0.80 if band else min(bottom, 0.82)))
        ink = _ink(masks)
        if vy and ink:  # or to where they pinned it in the editor (kept on the screen)
            sh = int(vy * h - (ink[1] + ink[3]) / 2)
            sh = max(int(h * max(0.25, top - 0.05)) - ink[1], min(int(h * 0.94) - ink[3], sh))  # below the clock
        else:
            sh = _calm_shift(img, masks, dx, w, h, lo, hi)
        if sh:
            for k_, m in masks.items():
                moved = Image.new("L", m.size, 0)
                moved.paste(m, (0, sh))
                masks[k_] = moved
            dy += sh
    if spot:  # spot=1 (the photo editor): just where the verse ends up, as fractions of the height
        ink = _ink(masks)
        return {"top": round(ink[1] / h, 4), "bottom": round(ink[3] / h, 4), "pinned": bool(vy)} if ink else {}
    if dx:  # move the column into the middle of the wide picture
        for k, m in masks.items():
            wide = Image.new("L", (full_w, h), 0)
            wide.paste(m, (dx, 0))
            masks[k] = wide
        w = full_w
    if shadow:  # soft dark halo so light text stays readable over busy art
        union = ImageChops.lighter(ImageChops.lighter(masks["main"], masks["sub"]), masks["accent"])
        halo = union.filter(ImageFilter.GaussianBlur(max(size, 20) * 0.28)).point(lambda v: int(v * 0.42))
        img.paste(Image.new("RGB", (w, h), "#000000"), (0, 0), halo)
    for op in ops:  # picture ops go on the background, under the text masks
        if op["k"] == "image":
            im = op["img"]
            img.paste(im.convert("RGB"), (int(round(dx + op["x"])), int(round(oy + dy + op["y"]))), im.getchannel("A"))
    img.paste(Image.new("RGB", (w, h), fg_c), (0, 0), masks["main"])
    img.paste(Image.new("RGB", (w, h), muted), (0, 0), masks["sub"])
    if masks["accent"].getbbox():
        img.paste(_hgradient(w, h, *accent), (0, 0), masks["accent"])
    for k, m in masks.items():  # things in their own colors (a calendar's dots)
        if k.startswith("c:"):
            img.paste(Image.new("RGB", (w, h), k[2:]), (0, 0), m)
    if agenda is not None and w > h * 1.2:  # the Mac calendar, on the side away from the verse
        col = _ink(masks) or (dx, 0, dx + w, h)
        gap, edge = int(w * 0.045), int(w * 0.06)
        if place == "right":
            box = (edge, int(h * 0.14), min(col[0], dx) - gap, int(h * 0.80))
        else:
            box = (max(col[2], dx + int(h * 0.62) if layout != "context" else col[2]) + gap, int(h * 0.14),
                   w - edge, int(h * 0.80))
        if box[2] - box[0] > w * 0.22:
            _agenda(img, box, agenda["day"], agenda["events"], fg_c, muted,
                    _cal_colors(len(agenda.get("names", [])) or 1, accent[0], on_light), on_light,
                    agenda.get("failed", False), shadow=theme in arts and not on_light)

    return _encode(img, theme in arts)


def _ink(masks):
    """The box around everything drawn in these masks, or None."""
    boxes = [b for b in (m.getbbox() for m in masks.values()) if b]
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def _place_band(masks, band, w, h, top_y, band_y, layout):
    """Draw the calendar band a fixed distance under the verse's actual ink, whatever the layout, and
    move the verse so the pair sits centered between the top of the text area and where the band used to
    end (Quiet keeps them low). Layouts measure their blocks differently; the ink is what the eye sees."""
    bm = {k: Image.new("L", (w, h), 0) for k in masks}
    _draw_ops(bm, band, 0)
    v, b = _ink(masks), _ink(bm)
    if not v or not b:
        _draw_ops(masks, band, band_y)
        return 0
    gap = int(w * 0.08)
    vh, bh = v[3] - v[1], b[3] - b[1]
    lo, hi = top_y, band_y + b[3]
    group = vh + gap + bh
    if layout == "quiet" or group > hi - lo:
        g_top = hi - group
    else:
        g_top = lo + (hi - lo - group) // 2
    g_top = max(g_top, int(h * 0.2))  # never up into the clock
    dy = int(g_top - v[1])
    for k, m in masks.items():
        moved = Image.new("L", (w, h), 0)
        moved.paste(m, (0, dy))
        masks[k] = moved
    _draw_ops(masks, band, g_top + vh + gap - b[1])
    return dy


def _calm_shift(img, masks, x0, col_w, h, lo, hi):
    """The visitor's own photo: how far to move the drawn verse up or down so it sits on the calmest part
    of the column (sky, a wall, still water) instead of across faces or busy detail, staying in [lo, hi]."""
    ink = _ink(masks)
    if not ink:
        return 0
    top, bot = ink[1], ink[3]
    span = bot - top
    if span >= hi - lo - 4:
        return 0
    k = 120 / col_w
    small = img.crop((x0, 0, x0 + col_w, h)).convert("L").resize((120, max(1, int(h * k))))
    edges = small.filter(ImageFilter.FIND_EDGES)
    def busy(y):
        box = (0, int(y * k), 120, max(int(y * k) + 1, int((y + span) * k)))
        return ImageStat.Stat(small.crop(box)).stddev[0] + 1.5 * ImageStat.Stat(edges.crop(box)).mean[0]
    steps = 12
    cands = [lo + (hi - span - lo) * i / steps for i in range(steps + 1)]
    here = busy(top)
    best = min(cands, key=lambda y: busy(y) + abs(y - top) / h * 20)  # a small pull toward where it was
    return int(best - top) if busy(best) < here * 0.8 else 0


def _calm_spot(img, spots, col_w):
    """Where a Mac's verse sits on a photo: the left, middle or right column with the least going on
    where the text goes (light-to-dark swings and fine detail), so it lands on sky, sand or a plain
    wall rather than across a tree or a bright edge. The middle wins unless a side is clearly calmer."""
    W, H = img.size
    k = 200 / W
    small = img.convert("L").resize((200, max(1, int(H * k))))
    edges = small.filter(ImageFilter.FIND_EDGES)
    def busy(x):
        box = (int(x * k), int(small.height * 0.22), int((x + col_w) * k), int(small.height * 0.78))
        st = ImageStat.Stat(small.crop(box))
        return st.stddev[0] + 1.5 * ImageStat.Stat(edges.crop(box)).mean[0]
    scores = {name: busy(x) for name, x in spots.items()}
    side = min(("left", "right"), key=scores.get)
    return side if scores[side] < scores["center"] * 0.85 else "center"


# Accent colors for plain styles, one picked per day so Sideways, Orbit and the rest aren't always the
# same color: amber, sky, sage, rose, lavender (light on dark backgrounds, deep on light ones).
ACCENTS_DARK = [("#f5a35c", "#f7c873"), ("#7cc4f0", "#a9d8f5"), ("#9fd4a8", "#c7e6b0"),
                ("#f29bb0", "#f7c1a8"), ("#b9a7f5", "#d6c4f2")]
ACCENTS_LIGHT = [("#a4462a", "#c0612f"), ("#1f5f8b", "#2f7fa8"), ("#3f6b45", "#5d8a3f"),
                 ("#9c2f55", "#b5473c"), ("#5b4a9e", "#7a4c9a")]


def _accent_for(img, on_light, is_art, seed):
    """An accent that belongs to the picture: a photo's own strongest color, lifted for dark
    backgrounds or deepened for light ones. Plain styles (and colorless photos) get the day's color."""
    if is_art:
        px = img.resize((40, 40)).convert("HSV").getdata()
        x = y = wt = 0.0
        for hh, ss, vv in px:  # average hue, weighted by how colorful each pixel is
            k = (ss / 255) ** 2 * (vv / 255)
            a = hh / 255 * 2 * math.pi
            x, y, wt = x + k * math.cos(a), y + k * math.sin(a), wt + k
        if wt / len(px) > 0.02:
            hue = (math.atan2(y, x) / (2 * math.pi)) % 1.0
            def hsv(hh, ss, vv):
                r, g, b = colorsys.hsv_to_rgb(hh % 1.0, ss, vv)
                return "#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))
            if on_light:
                return hsv(hue, 0.70, 0.42), hsv(hue + 0.04, 0.65, 0.55)
            return hsv(hue, 0.45, 1.0), hsv(hue + 0.05, 0.35, 1.0)
    return random.Random(f"accent-{seed}").choice(ACCENTS_LIGHT if on_light else ACCENTS_DARK)


def _scale_text(masks, w, box, k):
    """Shrink or grow the verse (already drawn into masks) about its center. Growing stops where the
    verse would leave its box or come within 5% of the screen edge. Returns the scale used."""
    bbox = None
    for m in masks.values():
        b = m.getbbox()
        if b:
            bbox = b if not bbox else (min(bbox[0], b[0]), min(bbox[1], b[1]), max(bbox[2], b[2]), max(bbox[3], b[3]))
    if not bbox:
        return 1.0
    cx, cy = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
    if k > 1:
        bw, bh = bbox[2] - bbox[0], bbox[3] - bbox[1]
        k = min(k, w * 0.90 / max(bw, 1), (box[3] - box[1]) * 0.98 / max(bh, 1))
        k = max(k, 1.0)
        # stay inside the box vertically (clear of the clock and the calendar)
        if cy - k * (cy - bbox[1]) < box[1] or cy + k * (bbox[3] - cy) > box[3]:
            cy = min(max(cy, box[1] + k * (cy - bbox[1])), box[3] - k * (bbox[3] - cy))
            ccy = (bbox[1] + bbox[3]) / 2
            # shifting the center: move the drawing too
            for name, m in masks.items():
                masks[name] = m.transform(m.size, Image.AFFINE, (1, 0, 0, 0, 1, ccy - cy), resample=Image.BICUBIC)
    if abs(k - 1) < 0.01:
        return 1.0
    for name, m in masks.items():
        masks[name] = m.transform(m.size, Image.AFFINE, (1 / k, 0, cx - cx / k, 0, 1 / k, cy - cy / k),
                                  resample=Image.BICUBIC)
    return k


def _encode(img, art):
    buf = io.BytesIO()
    if art:  # grainy art compresses badly as PNG (~3 MB); JPEG keeps it ~0.25 MB
        img.save(buf, "JPEG", quality=90, optimize=True, progressive=True)
    else:
        img.save(buf, "PNG", optimize=True)
    return buf.getvalue()



# ---------------------------------------------------------------- calendar band

BOOK_NAMES = """Genesis Exodus Leviticus Numbers Deuteronomy Joshua Judges Ruth 1_Samuel 2_Samuel 1_Kings 2_Kings
1_Chronicles 2_Chronicles Ezra Nehemiah Esther Job Psalms Proverbs Ecclesiastes Song_of_Songs Isaiah Jeremiah
Lamentations Ezekiel Daniel Hosea Joel Amos Obadiah Jonah Micah Nahum Habakkuk Zephaniah Haggai Zechariah
Malachi Matthew Mark Luke John Acts Romans 1_Corinthians 2_Corinthians Galatians Ephesians Philippians
Colossians 1_Thessalonians 2_Thessalonians 1_Timothy 2_Timothy Titus Philemon Hebrews James 1_Peter 2_Peter
1_John 2_John 3_John Jude Revelation""".replace("_", " ").split()
BOOK_NAMES = [b.replace("Song of Songs", "Song of Songs") for b in
              " ".join(BOOK_NAMES).replace("1 ", "1_").replace("2 ", "2_").replace("3 ", "3_")
              .replace("Song of Songs", "Song_of_Songs").split()]
BOOK_NAMES = [b.replace("_", " ") for b in BOOK_NAMES]
CHAPTERS = [50, 40, 27, 36, 34, 24, 21, 4, 31, 24, 22, 25, 29, 36, 10, 13, 10, 42, 150, 31, 12, 8, 66, 52, 5, 48,
            12, 14, 3, 9, 1, 4, 7, 3, 3, 3, 2, 14, 4, 28, 16, 24, 21, 28, 16, 16, 13, 6, 6, 4, 4, 5, 3, 6, 4, 3,
            1, 13, 5, 5, 3, 5, 1, 1, 1, 22]
ALL_CHAPTERS = [(b, c) for b, n in zip(BOOK_NAMES, CHAPTERS) for c in range(1, n + 1)]  # 1,189


def reading(d):
    """Bible in a year, front to back: about 3¼ chapters a day. ('Genesis 1–3', share of the year done)."""
    n = min(d.timetuple().tm_yday, 365)
    total = len(ALL_CHAPTERS)
    part = ALL_CHAPTERS[(n - 1) * total // 365: n * total // 365]
    (b0, c0), (b1, c1) = part[0], part[-1]
    if b0 == b1:
        label = f"{b0} {c0}" + (f"–{c1}" if c1 != c0 else "")
    else:
        label = f"{b0} {c0} – {b1} {c1}"
    return label, n / 365


def season_label(d):
    """A short line naming where we are in the church year, and (marks, lit) for little dots."""
    s = season(d)
    e = easter(d.year)
    if s == "advent":
        wk = (d - advent_start(d.year)).days // 7 + 1
        return f"Advent · Week {wk}", (4, wk)
    if s == "christmas":
        n = (d - date(d.year if d.month == 12 else d.year - 1, 12, 25)).days + 1
        return ("Christmas Day" if n == 1 else f"Christmastide · Day {n} of 12"), None
    if s == "lent":
        if d == e - timedelta(days=46):
            return "Ash Wednesday", None
        if d == e - timedelta(days=2):
            return "Good Friday", None
        if d >= e - timedelta(days=7):
            return "Holy Week", None
        return f"Lent · Day {(d - (e - timedelta(days=46))).days + 1}", None
    if s == "easter":
        n = (d - e).days + 1
        if n == 1:
            return "Easter Sunday · He is risen", None
        if n == 50:
            return "Pentecost", None
        return f"Eastertide · Day {n} of 50", None
    if d == date(d.year, 1, 6):
        return "Epiphany", None
    return "Ordinary Time", None


def countdown_label(d):
    """'13 days until Christmas' in Advent (or within 6 weeks), '9 days until Easter' in Lent."""
    xmas = date(d.year, 12, 25)
    e = easter(d.year) if easter(d.year) >= d else easter(d.year + 1)
    for name, target, window in (("Christmas", xmas, 42), ("Easter", e, 47)):
        n = (target - d).days
        if 1 <= n <= window:
            return f"{n} day{'s' if n > 1 else ''} until {name}"
    return ""


# What can go under the verse (cal=…). Images and saved links both check against this one list.
CAL_OPTIONS = ("month", "weekcal", "dots", "season", "countdown", "reading", "week", "lastweek")

LEFT_LAYOUTS = ("quiet", "editorial", "context")  # left-aligned layouts: the calendar lines up under them


def _band(dr, w, h, d, extras, note, period_week, series="", left=None, lastweek=None, today_events=None):
    """Ops for the calendar band under the verse (absolute positions measured from its top), and its
    height. Each extra is small and quiet so the verse stays the main thing. The band spans the verse's
    measure (w*0.10 to w*0.90): a month calendar alone fills that width; with other extras it takes the
    left half and they sit beside it on the right, so the band stays short and the verse keeps its size.
    With `left` (a left-aligned layout like Quiet) everything starts at the left edge instead of centered."""
    u = min(w, h * 0.62)  # sizes follow a phone-width column, even when the verse is set wider (In context on a Mac)
    cs = max(14, int(u * 0.026))  # caption size
    cap = _font("sans", cs, "SemiBold")
    tr = cs * 0.22
    x_l, x_r = w * 0.10, w * 0.90  # the band's measure
    if w > u * 1.2:  # a wide column (In context on a Mac): keep the band phone-sized at the left edge
        x_r = x_l + u * 0.80

    def section(keys, x0, width, centered, with_series=False):
        """One stack of extras in [x0, x0+width]: centered on the page, or left-aligned at x0."""
        ops, y = [], 0
        lx = None if centered else x0
        mid = x0 + width / 2

        def start(span, pad=0):
            """x of the first item of a row `span` wide (item centers), padded by `pad` when left-aligned."""
            return lx + pad if lx is not None else mid - span / 2

        def caption(s_, fill="sub"):
            nonlocal y
            s_ = s_.upper()
            parts = s_.split(" · ") if " · " in s_ and _tw(dr, s_, cap) + tr * len(s_) > width * 0.88 else [s_]
            for line in [ln for part in parts for ln in _wrap_t(dr, part, cap, width * 0.88)]:  # break at the dot first
                if y:
                    y += int(cs * 1.1)
                _text(ops, y, line, cap, fill, tr, x=lx if lx is not None else (None if mid == w / 2 else mid - _tw(dr, line, cap) / 2))
                y += cs

        def marks(n, lit, r, gap):
            nonlocal y
            y += int(cs * 0.9)
            x0_ = start((n - 1) * gap, r)
            for i in range(n):
                ops.append({"k": "dot", "cx": x0_ + i * gap, "cy": y + r, "r": r, "fill": "accent" if i < lit else "sub",
                            "a": 255 if i < lit else 90})
            y += 2 * r

        def grid(cols, pad):
            """Column spacing that spans the section exactly (first and last column inset by `pad`)."""
            return (width - 2 * pad) / (cols - 1)

        if with_series and series:
            caption(series, "accent")
        if "season" in keys:
            label, dots = season_label(d)
            caption(label)
            if dots:
                marks(dots[0], dots[1], cs * 0.32, min(cs * 1.3, grid(dots[0], cs * 0.32)))
        if "countdown" in keys:
            c = countdown_label(d)
            if c:
                caption(c)
        if "week" in keys:
            if y:
                y += int(cs * 1.1)
            days, today_i = "SMTWTFS", (d.weekday() + 1) % 7
            gap = min(cs * 2.6, grid(7, cs * 0.45))
            x0_ = start(6 * gap, cs * 0.45)
            for i, ch in enumerate(days):
                f = _font("sans", cs, "Bold" if i == today_i else "Regular")
                cw = _tw(dr, ch, f)
                _text(ops, y, ch, f, "accent" if i == today_i else "sub", 0, x=x0_ + i * gap - cw / 2)
            y += cs
        if "reading" in keys:
            label, done = reading(d)
            caption("Today's reading · " + label)
            y += int(cs * 0.8)
            bw = min(width, u * 0.6)
            bx = start(bw)
            ops.append({"k": "bar", "box": (bx, y, bx + bw, y + cs * 0.22), "fill": "sub", "a": 80})
            ops.append({"k": "bar", "box": (bx, y, bx + bw * done, y + cs * 0.22), "fill": "accent"})
            y += int(cs * 0.22)
        if "month" in keys:  # a minimal month: name, S M T W T F S, the dates; past faded, today marked
            if y:
                y += int(cs * 1.4)
            caption(d.strftime("%B"), "main")
            cell = grid(7, cs * 0.6)
            # a wide calendar gets slightly larger numbers, but only on a tall phone: an iPad's or Mac's column
            # is shorter for its width, and taller rows there would squeeze the verse
            k = max(1.0, min(1.3, cell / (cs * 2.3))) if w < h * 0.55 else 1.0
            row = cs * 1.95 * k
            x0_ = start(6 * cell, cs * 0.6)
            y += int(cs * 1.2)
            for i, ch in enumerate("SMTWTFS"):
                f = _font("sans", int(cs * 0.85 * k), "SemiBold")
                ops.append({"k": "text", "y": y, "s": ch, "font": f, "fill": "sub", "tr": 0,
                            "x": x0_ + i * cell - _tw(dr, ch, f) / 2, "a": 170})
            y += int(cs * 1.6 * k)
            first = date(d.year, d.month, 1)
            nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
            offset = (first.weekday() + 1) % 7  # Sunday first
            nf = _font("sans", int(cs * 1.05 * k), "Regular")
            bf = _font("sans", int(cs * 1.05 * k), "Bold")
            for n_ in range((nxt - first).days):
                col, r = (offset + n_) % 7, (offset + n_) // 7
                cur = first + timedelta(days=n_)
                f = bf if cur == d else nf
                s_ = str(n_ + 1)
                cx, ty = x0_ + col * cell, y + r * row
                ops.append({"k": "text", "y": ty, "s": s_, "font": f, "tr": 0, "x": cx - _tw(dr, s_, f) / 2,
                            "fill": "accent" if cur == d else ("sub" if cur < d else "main"),
                            "a": 255 if cur == d else (120 if cur < d else 230)})
                if cur == d:  # a small dot under today
                    ops.append({"k": "dot", "cx": cx, "cy": ty + cs * 1.5 * k, "r": cs * 0.13 * k, "fill": "accent"})
            y += int(((offset + (nxt - first).days - 1) // 7) * row + cs * 1.05 * k)
        if "weekcal" in keys:  # this week: Sunday to Saturday with dates; past faded, today marked
            if y:
                y += int(cs * 1.4)
            sun = d - timedelta(days=(d.weekday() + 1) % 7)
            sat = sun + timedelta(days=6)
            rng_label = (f"{sun.strftime('%b')} {sun.day} – {sat.day}" if sun.month == sat.month
                         else f"{sun.strftime('%b')} {sun.day} – {sat.strftime('%b')} {sat.day}")
            caption(rng_label, "main")
            cell = grid(7, cs * 0.75)
            x0_ = start(6 * cell, cs * 0.75)
            y += int(cs * 1.2)
            lf = _font("sans", int(cs * 0.85), "SemiBold")
            for i, ch in enumerate("SMTWTFS"):
                ops.append({"k": "text", "y": y, "s": ch, "font": lf, "fill": "sub", "tr": 0,
                            "x": x0_ + i * cell - _tw(dr, ch, lf) / 2, "a": 170})
            y += int(cs * 1.6)
            nf = _font("sans", int(cs * 1.25), "Regular")
            bf = _font("sans", int(cs * 1.25), "Bold")
            for i in range(7):
                cur = sun + timedelta(days=i)
                f = bf if cur == d else nf
                s_ = str(cur.day)
                cx = x0_ + i * cell
                ops.append({"k": "text", "y": y, "s": s_, "font": f, "tr": 0, "x": cx - _tw(dr, s_, f) / 2,
                            "fill": "accent" if cur == d else ("sub" if cur < d else "main"),
                            "a": 255 if cur == d else (120 if cur < d else 230)})
                if cur == d:
                    ops.append({"k": "dot", "cx": cx, "cy": y + cs * 1.75, "r": cs * 0.14, "fill": "accent"})
            y += int(cs * 2.0)
        if "dots" in keys:  # the year: a row per month, a dot per day; past filled, today highlighted
            if y:
                y += int(cs * 1.4)
            gap = min(u * 0.58 / 30, width / 30.5)
            r = gap * 0.28
            x0_ = start(30 * gap, r)
            for m in range(12):
                nd = ((date(d.year + (m == 11), m % 12 + 2, 1) if m < 11 else date(d.year + 1, 1, 1)) - date(d.year, m + 1, 1)).days
                for day_i in range(nd):
                    cur = date(d.year, m + 1, day_i + 1)
                    past = cur < d
                    ops.append({"k": "dot", "cx": x0_ + day_i * gap, "cy": y + m * gap + gap / 2,
                                "r": r * (1.7 if cur == d else 1), "fill": "accent" if cur == d else ("main" if past else "sub"),
                                "a": 255 if cur == d else (200 if past else 70)})
            y += int(12 * gap)
            to_go = (date(d.year, 12, 31) - d).days
            caption(f"Day {d.timetuple().tm_yday} · {to_go} to go")
        if "lastweek" in keys and lastweek:  # last week's verse, small: the reference as a caption, then two lines
            lt, lr = lastweek
            if y:
                y += int(cs * 0.4)
            caption("A week ago · " + lr)
            y += int(cs * 0.8)
            lf = _font("verse", int(cs * 1.15), "Italic")
            lw = min(width, u * 0.72)
            ll = _wrap_t(dr, lt, lf, lw)
            if len(ll) > 2:
                ll = ll[:2]
                while ll[1] and _tw(dr, ll[1] + "…", lf) > lw:
                    ll[1] = ll[1].rsplit(" ", 1)[0] if " " in ll[1] else ""
                ll[1] = ll[1].rstrip(",;:") + "…"
            for line in ll:
                ops.append({"k": "text", "y": y, "s": line, "font": lf, "fill": "sub", "tr": 0,
                            "x": lx if lx is not None else (None if mid == w / 2 else mid - _tw(dr, line, lf) / 2), "a": 210})
                y += int(cs * 1.6)
            y -= int(cs * 0.45)
        if "agenda" in keys and today_events is not None:  # today's calendar: a dot in its color, the time, the title
            if y:
                y += int(cs * 1.5)
            ef = _font("sans", int(cs * 1.2), "Medium")
            tf = _font("sans", int(cs * 1.05), "SemiBold")
            shown = today_events[:4]
            if not shown:
                caption("Nothing on your calendar today")
            else:
                caption("Today")
                y += int(cs * 1.0)
                tcol = max(_tw(dr, t, tf) for t, _, _ in shown) + cs * 0.9
                r = cs * 0.28
                lw = min(width, u * 0.74)
                rows = []
                for t, title, col in shown:
                    rows.append((t, _fit_text(dr, title, ef, lw - tcol - r * 4), col))
                bw = max(r * 4 + tcol + _tw(dr, tt, ef) for _, tt, _ in rows)
                bx = lx if lx is not None else mid - bw / 2
                for t, tt, col in rows:
                    ops.append({"k": "dot", "cx": bx + r, "cy": y + cs * 0.62, "r": r, "fill": "c:" + col})
                    ops.append({"k": "text", "y": y, "s": t, "font": tf, "fill": "sub", "tr": 0, "x": bx + r * 4})
                    ops.append({"k": "text", "y": y - cs * 0.08, "s": tt, "font": ef, "fill": "main", "tr": 0, "x": bx + r * 4 + tcol})
                    y += int(cs * 1.9)
                y -= int(cs * 0.6)
                if len(today_events) > 4:
                    y += int(cs * 0.4)
                    caption(f"+{len(today_events) - 4} more")
        if "note" in keys and note:
            if y:
                y += int(cs * 1.5)
            nf = _font("display-italic", int(cs * 1.3))
            for line in _wrap_t(dr, note, nf, min(width, u * 0.7))[:2]:
                _text(ops, y, line, nf, "main", x=lx if lx is not None else (None if mid == w / 2 else mid - _tw(dr, line, nf) / 2))
                y += int(cs * 1.7)
            y -= int(cs * 0.4)
        return ops, y

    keys = [k for k in ("season", "countdown", "week", "reading", "month", "weekcal", "dots") if k in extras]
    if period_week and "week" not in keys:
        keys.insert(2, "week")
    if lastweek:
        keys.append("lastweek")
    if today_events is not None:
        keys.append("agenda")
    if note:
        keys.append("note")
    width = x_r - x_l
    rest = [k for k in keys if k != "month"]
    if "month" not in keys or not rest:  # one stack across the whole measure
        return section(keys, x_l if left is not None else x_l, width, left is None, with_series=True)

    # the month on the left, everything else beside it on the right; the special-day line above both
    ops, y = [], 0
    if series:
        top_ops, y = section([], x_l, width, left is None, with_series=True)
        ops += top_ops
        y += int(cs * 1.4)
    g = width * 0.08
    half = (width - g) / 2
    m_ops, m_h = section(["month"], x_l, half, False)
    r_ops, r_h = section(rest, x_l + half + g, half, False)
    r_dy = max(0, (m_h - r_h) / 2) if r_h < m_h else 0  # the shorter column sits centered beside the taller
    m_dy = max(0, (r_h - m_h) / 2) if m_h < r_h else 0
    for o in m_ops:
        ops.append(_shift_op(o, y + m_dy))
    for o in r_ops:
        ops.append(_shift_op(o, y + r_dy))
    return ops, int(y + max(m_h, r_h))


def _shift_op(o, dy):
    """A band op moved down by dy (ops store y as 'y', 'cy' or a 'box')."""
    o = dict(o)
    if "y" in o:
        o["y"] += dy
    if "cy" in o:
        o["cy"] += dy
    if "box" in o:
        b = o["box"]
        o["box"] = (b[0], b[1] + dy, b[2], b[3] + dy)
    return o


NOTE_OK = re.compile(r"[^\w\s.,;:!?'’“”\"()&\-–—]")


# "One question for today" (ask=1): drawn like a note when there isn't one. Gentle, open, never preachy;
# under 60 characters so it fits on two short lines.
QUESTIONS = [
    "Where do you need light today?", "What are you thankful for this morning?", "Who could use a kind word today?",
    "What would it look like to trust today?", "Where did you see God at work yesterday?", "What can you let go of today?",
    "Who can you pray for by name today?", "What would rest look like today?", "Where do you need courage today?",
    "What is one thing to do slowly today?", "Who has been patient with you lately?", "What worry can you hand over today?",
    "How could you be generous today?", "What does this verse ask of you today?", "Who needs you to listen today?",
    "What good thing do you want to notice today?", "Where could you bring peace today?", "What are you hoping for?",
    "Who could you forgive today?", "What gift have you been given this week?", "How can you serve someone quietly today?",
    "What word in this verse stays with you?", "Where do you feel far from God lately?", "What would joy look like today?",
    "Who taught you about faith?", "What do you want to remember tonight?", "Where could you say yes to love today?",
    "What is weighing on you this morning?", "What small promise can you keep today?", "Who is lonely that you could reach?",
    "What does it mean to be still today?", "Where could you show grace today?", "What are you rushing past?",
    "Who made you smile this week?", "What truth do you need to hear today?", "How could you rest in grace today?",
]


def clean_note(s):
    """A short line of the visitor's own (e.g. 'Pray for Mom'): plain text, 60 characters, one line."""
    return " ".join(NOTE_OK.sub("", s or "").split())[:60]


# ---------------------------------------------------------------- reading plans

# Built-in verse lists (USFM ids). One a day (or week), in order, looping.
PLANS = {
    "psalms": "PSA.4.8 PSA.16.11 PSA.18.2 PSA.19.14 PSA.23.1 PSA.27.1 PSA.28.7 PSA.30.5 PSA.31.24 PSA.32.8 "
              "PSA.34.8 PSA.34.18 PSA.37.4 PSA.40.1 PSA.42.11 PSA.46.1 PSA.46.10 PSA.51.10 PSA.55.22 PSA.56.3 "
              "PSA.62.1 PSA.73.26 PSA.90.12 PSA.91.1 PSA.103.12 PSA.118.24 PSA.119.105 PSA.121.1-2 PSA.136.1 "
              "PSA.139.14 PSA.143.8",
    "proverbs": "PRO.1.7 PRO.2.6 PRO.3.5-6 PRO.3.27 PRO.4.23 PRO.9.10 PRO.10.12 PRO.11.25 PRO.12.25 PRO.13.20 "
                "PRO.14.30 PRO.15.1 PRO.16.3 PRO.16.9 PRO.16.24 PRO.17.17 PRO.17.22 PRO.18.10 PRO.18.21 PRO.19.21 "
                "PRO.20.24 PRO.21.21 PRO.22.6 PRO.24.16 PRO.25.11 PRO.27.17 PRO.28.13 PRO.29.25 PRO.30.5 "
                "PRO.31.25 PRO.31.30",
    "promises": "JOS.1.9 ISA.40.31 ISA.41.10 ISA.43.2 ISA.26.3 ISA.54.10 JER.29.11 LAM.3.22-23 ZEP.3.17 DEU.31.6 "
                "NUM.6.24-26 MAT.6.33 MAT.11.28 MAT.28.20 JHN.14.27 JHN.16.33 ROM.8.28 ROM.8.38-39 ROM.15.13 "
                "2CO.5.17 2CO.12.9 GAL.6.9 EPH.2.8 PHP.4.6-7 PHP.4.13 PHP.4.19 HEB.13.5 JAS.1.5 1PE.5.7 1JN.1.9 "
                "REV.21.4",
    "jesus": "MAT.5.14 MAT.5.16 MAT.5.44 MAT.6.21 MAT.6.34 MAT.7.7 MAT.7.12 MAT.11.28 MAT.22.37 MAT.28.20 "
             "MRK.10.27 MRK.12.31 LUK.6.31 LUK.6.38 LUK.9.23 LUK.12.32 JHN.3.16 JHN.6.35 JHN.8.12 JHN.8.32 "
             "JHN.10.10 JHN.10.11 JHN.11.25 JHN.13.34 JHN.14.1 JHN.14.6 JHN.14.27 JHN.15.5 JHN.15.13 "
             "JHN.16.33 ACT.20.35",
}
PLANS = {k: v.split() for k, v in PLANS.items()}

# Awake AZ (awakeaz.church), Arizona churches together, January 2027: one theme per weekend, with key
# verses from that weekend's read-ahead passages. The week before the series uses week one's verses;
# after it ends, the plan falls back to the verse of the day.
AWAKE_AZ = [
    (date(2027, 1, 10), "Desperation", "PSA.85.6 PSA.85.4 PSA.85.7 1SA.17.45 1SA.17.47"),
    (date(2027, 1, 17), "Repentance", "PSA.51.10 PSA.51.12 PSA.51.1 PSA.51.7 1JN.1.9"),
    (date(2027, 1, 24), "Prayer", "2CH.7.14 EXO.17.11 EXO.17.12 2CH.7.15"),
    (date(2027, 1, 31), "Brokenhearted Boldness", "MAT.9.36 MAT.9.37-38 ACT.4.29 ACT.4.31"),
]


def awake_az(d):
    """(week number, theme, verse list) for the Awake AZ series on date d, or None outside it."""
    if not date(2027, 1, 3) <= d <= date(2027, 2, 6):
        return None
    i = max([0] + [i for i, (start, _, _) in enumerate(AWAKE_AZ) if d >= start])
    return i + 1, AWAKE_AZ[i][1], AWAKE_AZ[i][2].split()

# Book names people type -> USFM code, for verses=John 3:16; Phil 4:13
BOOKS = {}
for _code, _names in [
    ("GEN", "genesis gen ge gn"), ("EXO", "exodus exod exo ex"), ("LEV", "leviticus lev le lv"),
    ("NUM", "numbers num nu nm"), ("DEU", "deuteronomy deut deu dt"), ("JOS", "joshua josh jos"),
    ("JDG", "judges judg jdg"), ("RUT", "ruth rut ru"), ("1SA", "1 samuel 1samuel 1 sam 1sam 1sa"),
    ("2SA", "2 samuel 2samuel 2 sam 2sam 2sa"), ("1KI", "1 kings 1kings 1 kgs 1kgs 1ki"),
    ("2KI", "2 kings 2kings 2 kgs 2kgs 2ki"), ("1CH", "1 chronicles 1chronicles 1 chr 1chr 1ch"),
    ("2CH", "2 chronicles 2chronicles 2 chr 2chr 2ch"), ("EZR", "ezra ezr"), ("NEH", "nehemiah neh ne"),
    ("EST", "esther esth est"), ("JOB", "job jb"), ("PSA", "psalms psalm ps psa pss"),
    ("PRO", "proverbs prov pro pr prv"), ("ECC", "ecclesiastes eccl ecc ec qoh"),
    ("SNG", "song of solomon song of songs song sng sos"), ("ISA", "isaiah isa is"),
    ("JER", "jeremiah jer je"), ("LAM", "lamentations lam la"), ("EZK", "ezekiel ezek ezk eze"),
    ("DAN", "daniel dan da dn"), ("HOS", "hosea hos ho"), ("JOL", "joel jol jl"), ("AMO", "amos amo am"),
    ("OBA", "obadiah obad oba ob"), ("JON", "jonah jon"), ("MIC", "micah mic mi"),
    ("NAM", "nahum nah nam na"), ("HAB", "habakkuk hab hb"), ("ZEP", "zephaniah zeph zep"),
    ("HAG", "haggai hag hg"), ("ZEC", "zechariah zech zec"), ("MAL", "malachi mal ml"),
    ("MAT", "matthew matt mat mt"), ("MRK", "mark mrk mk mar"), ("LUK", "luke luk lk"),
    ("JHN", "john jhn jn joh"), ("ACT", "acts act ac"), ("ROM", "romans rom ro rm"),
    ("1CO", "1 corinthians 1corinthians 1 cor 1cor 1co"), ("2CO", "2 corinthians 2corinthians 2 cor 2cor 2co"),
    ("GAL", "galatians gal ga"), ("EPH", "ephesians eph"), ("PHP", "philippians phil php pp"),
    ("COL", "colossians col"), ("1TH", "1 thessalonians 1thessalonians 1 thess 1thess 1th"),
    ("2TH", "2 thessalonians 2thessalonians 2 thess 2thess 2th"), ("1TI", "1 timothy 1timothy 1 tim 1tim 1ti"),
    ("2TI", "2 timothy 2timothy 2 tim 2tim 2ti"), ("TIT", "titus tit"), ("PHM", "philemon phlm phm"),
    ("HEB", "hebrews heb"), ("JAS", "james jas jm"), ("1PE", "1 peter 1peter 1 pet 1pet 1pe"),
    ("2PE", "2 peter 2peter 2 pet 2pet 2pe"), ("1JN", "1 john 1john 1 jn 1jn"), ("2JN", "2 john 2john 2 jn 2jn"),
    ("3JN", "3 john 3john 3 jn 3jn"), ("JUD", "jude jud"), ("REV", "revelation revelations rev re rv"),
]:
    # multi-word names are listed with their spaces; split on the known short forms
    for _n in re.findall(r"[123]?\s?[a-z]+(?: of [a-z]+)?", _names):
        BOOKS[_n.replace(" ", "")] = _code
    BOOKS[_code.lower()] = _code

_REF = re.compile(r"^\s*([123]?\s*[A-Za-z][A-Za-z .]*?)\.?\s*(\d{1,3})\s*[:.]\s*(\d{1,3})(?:\s*[-–]\s*(\d{1,3}))?\s*$")


def parse_refs(s):
    """'John 3:16; Phil 4:13-14' -> ['JHN.3.16', 'PHP.4.13-14']. Unknown entries are skipped."""
    out = []
    for part in re.split(r"[;,\n|]", s)[:60]:
        m = _REF.match(part)
        if not m:
            continue
        code = BOOKS.get(re.sub(r"[\s.]", "", m.group(1)).lower())
        if code:
            end = f"-{m.group(4)}" if m.group(4) and int(m.group(4)) > int(m.group(3)) else ""
            out.append(f"{code}.{int(m.group(2))}.{int(m.group(3))}{end}")
    return out


# ---------------------------------------------------------------- special days
_DAY = re.compile(r"^(?:(\d{4})-)?(\d{1,2})-(\d{1,2})$")


def _days_raw(s):
    """Up to 5 valid 'YYYY-MM-DD|Label|Ref' entries (year and ref optional) as
    (month, day, year, label, ref_text, passage); anything invalid is dropped."""
    out = []
    for part in (s or "").split(";")[:20]:
        bits = part.split("|")
        m = _DAY.match(bits[0].strip())
        label = clean_note(bits[1].replace(";", " "))[:30].strip() if len(bits) > 1 else ""
        if not m or not label:
            continue
        y, mo, d = (int(m.group(1)) if m.group(1) else None), int(m.group(2)), int(m.group(3))
        try:
            date(y or 2000, mo, d)  # 2000 is a leap year, so 02-29 is allowed without a year
        except ValueError:
            continue
        ref = " ".join(re.sub(r"[^\w\s.:\-–]", "", bits[2]).split())[:40] if len(bits) > 2 else ""
        refs = parse_refs(ref) if ref else []
        out.append((mo, d, y, label, ref if refs else "", refs[0] if refs else None))
        if len(out) == 5:
            break
    return out


def parse_days(s):
    """-> [(month, day, year_or_None, label, passage_or_None)], at most 5."""
    return [(mo, d, y, label, passage) for mo, d, y, label, _, passage in _days_raw(s)]


def serialize_days(s):
    """The cleaned, normalized text form of a days value (for saved settings and links)."""
    return ";".join(
        (f"{y:04d}-" if y else "") + f"{mo:02d}-{d:02d}|{label}" + (f"|{ref}" if ref else "")
        for mo, d, y, label, ref, _ in _days_raw(s))


def special_day(days, today):
    """The first entry for today (Feb 29 counts on Feb 28 in a non-leap year) as (series, passage)."""
    leap = today.year % 4 == 0 and (today.year % 100 != 0 or today.year % 400 == 0)
    for mo, d, y, label, passage in days:
        if (mo, d) == (today.month, today.day) or (mo, d) == (2, 29) and not leap and (today.month, today.day) == (2, 28):
            n = today.year - y if y else 0
            return (f"{label} \u00b7 {n} year{'s' if n != 1 else ''} ago today" if n > 0 else label), passage
    return None


# ---------------------------------------------------------------- handler

HEX = re.compile(r"^[0-9a-fA-F]{6}$")
DEFAULT_TZ = "America/Phoenix"
# Translations offered, in picker order; the first is the default. Abbreviations or Bible ids.
# Ones your key isn't licensed for are dropped automatically and appear once licensed.
DEFAULT_VERSIONS = "NIV,KJV,CSB,2692,AMP,BSB,NIrV"  # 2692 is NASB 2020 (NASB alone also matches the 1995 edition)
VERSIONS = [v.strip() for v in os.environ.get("LAMP_VERSIONS", DEFAULT_VERSIONS).split(",") if v.strip()]
_cache = {}  # (date, version, passage) -> (text, ref); survives while the function stays warm
USFM = re.compile(r"^[1-3A-Z]{3}\.\d{1,3}\.\d{1,3}(-\d{1,3})?$")


def fetch_verse(d, version, passage=None):
    """Straight from YouVersion: the verse of the day for date d, or a given passage."""
    if passage:
        text, ref = _passage(version, passage)
        return _clean(text), ref
    return verse_of_the_day(d.timetuple().tm_yday, version)


_ctx_cache = {}  # (date, version, passage) -> context tuple
_NO_CTX = ("", "", "", "", "")


def fetch_context(d, version, passage=None, span=1):
    """(before, before_num, after, after_num, cur_num): the verses either side of today's, for the
    'In context' layout (span=1) or up to span verses each side for 'Bible page' (span=4; a range comes back
    as one text, numbered by its first verse). A side that can't be fetched is empty."""
    if not passage:
        day = d.timetuple().tm_yday
        if day not in _votd:
            _votd.clear()
            _votd[day] = _get(f"/verse-of-the-days/{day}")["passage_id"]
        passage = _votd[day]
    m = re.match(r"^([1-3A-Z]{3})\.(\d{1,3})\.(\d{1,3})(?:-(\d{1,3}))?$", passage)
    if not m:
        return _NO_CTX
    book, ch, v = m.group(1), m.group(2), int(m.group(3))
    end = int(m.group(4) or v)
    cur = str(v) if end == v else f"{v}-{end}"

    def side(n):
        try:
            return _clean(_passage(version, f"{book}.{ch}.{n}")[0])
        except Exception as e:  # noqa: BLE001
            print("lamp: context verse unavailable:", repr(e))
            return ""
    if span <= 1:
        before = side(v - 1) if v > 1 else ""
        after = side(end + 1)
        return before, str(v - 1) if before else "", after, str(end + 1) if after else "", cur
    b0, before, after = max(1, v - span), "", ""
    if v > 1:
        before = side(f"{b0}-{v - 1}" if b0 < v - 1 else b0)
    for n in sorted({span, span * 2 // 3, span // 2, span // 4}, reverse=True):
        if n < 2:
            continue
        try:  # a run past the end of the chapter fails: try a shorter one
            after = _clean(_passage(version, f"{book}.{ch}.{end + 1}-{end + n}")[0])
            break
        except Exception:  # noqa: BLE001
            pass
    else:
        after = side(end + 1)
    return before, str(b0) if before else "", after, str(end + 1) if after else "", cur


def _verse_context(d, version, passage=None, span=1):
    """Neighbouring verses, from memory, else the CDN's copy, else YouVersion. Never raises."""
    try:
        key = (d, version, passage, span)
        if key not in _ctx_cache:
            for k in [k for k in _ctx_cache if k[0] != d]:
                del _ctx_cache[k]
            hit = _cdn("/verse.json", {"date": d.isoformat(), "version": version,
                                       "passage": passage or "", "context": str(span)})
            if hit and "cur_num" in hit:
                _ctx_cache[key] = (hit.get("before", ""), hit.get("before_num", ""), hit.get("after", ""),
                                   hit.get("after_num", ""), hit.get("cur_num", ""))
            else:
                _ctx_cache[key] = fetch_context(d, version, passage, span)
        return _ctx_cache[key]
    except Exception as e:  # noqa: BLE001
        print("lamp: context unavailable:", repr(e))
        return _NO_CTX


def _host():
    """This site's production address on Vercel; None locally (then there's no CDN to lean on)."""
    if os.environ.get("LAMP_NO_CDN") == "1":
        return None
    return os.environ.get("VERCEL_PROJECT_PRODUCTION_URL") or os.environ.get("LAMP_HOST")


def _cdn(path, params):
    """Read one of our own cached JSON endpoints through Vercel's CDN. A day's verse never changes,
    so /verse.json is cached for a year: YouVersion is asked once per day (per translation, per
    region), and every wallpaper after that, on any server instance, reads the cached copy."""
    host = _host()
    if not host:
        return None
    base = host if host.startswith("http") else f"https://{host}"
    url = f"{base}{path}?" + urllib.parse.urlencode(params)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "lamp-verse/1.0 (self)"})
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.load(r)
    except Exception as e:  # noqa: BLE001
        print(f"lamp: cached {path} unavailable, asking YouVersion directly:", repr(e))
        return None


def _verse(d, version, passage=None):
    """The verse of the day for date d, or a given passage (from a plan or the visitor's own list):
    from memory, else the CDN's copy, else YouVersion itself."""
    key = (d, version, passage)
    if key not in _cache:
        for k in [k for k in _cache if k[0] != d]:
            del _cache[k]
        hit = _cdn("/verse.json", {"date": d.isoformat(), "version": version, "passage": passage or ""})
        if hit and hit.get("text"):
            _cache[key] = (hit["text"], hit["ref"])
        else:
            _cache[key] = fetch_verse(d, version, passage)
    return _cache[key]


def _versions():
    """The translations offered, through the CDN's copy of /versions.json when there is one."""
    hit = _cdn("/versions.json", {})
    return hit if isinstance(hit, list) and hit else available_versions()


def _num(v, default, lo, hi, cast=int):
    try:
        return max(lo, min(hi, cast(v)))
    except (TypeError, ValueError):
        return default


# Used only when YouVersion can't be reached (e.g. rate limited), so a wallpaper never fails.
# New International Version, quoted within Biblica's free-use allowance (the page shows the NIV
# copyright notice). The image is cached for minutes, not the day, so the real verse replaces it soon.
FALLBACK_VERSES = [
    ("Your word is a lamp for my feet, a light on my path.", "Psalm 119:105"),
    ("Be still, and know that I am God.", "Psalm 46:10"),
    ("Come to me, all you who are weary and burdened, and I will give you rest.", "Matthew 11:28"),
    ("Trust in the LORD with all your heart and lean not on your own understanding.", "Proverbs 3:5"),
    ("Because of the LORD's great love we are not consumed, for his compassions never fail. "
     "They are new every morning; great is your faithfulness.", "Lamentations 3:22-23"),
    ("Peace I leave with you; my peace I give you. I do not give to you as the world gives. "
     "Do not let your hearts be troubled and do not be afraid.", "John 14:27"),
    ("The LORD has done it this very day; let us rejoice today and be glad.", "Psalm 118:24"),
]

RANDOM_THEMES = ["dark", "night", "sepia"]  # plus every photo style; the drawn styles are retired
RANDOM_LAYOUTS = [k for k in LAYOUTS if k not in ("classic", "context")]  # context needs the network


# Surprise me keeps photos in season: snow in winter, blossoms in spring and summer, autumn color in autumn
# (flipped south of the equator). Everything else (sky, water, mountains, art…) is fine all year.
SEASON_ONLY = {"snow": {"winter"}, "flowers": {"spring", "summer"}}  # by folder
SEASON_ONLY_NAMES = {"autumnmist": {"autumn"}, "snowlight": {"winter"}}  # single photos
SOUTHERN = ("Australia/", "Pacific/Auckland", "Pacific/Chatham", "America/Sao_Paulo", "America/Argentina",
            "America/Santiago", "America/Montevideo", "America/Asuncion", "Africa/Johannesburg", "Africa/Maputo",
            "Africa/Harare", "Africa/Windhoek", "Indian/Mauritius", "Antarctica/")


def _season_of(d, tz_name=""):
    s = ("winter", "winter", "spring", "spring", "spring", "summer", "summer", "summer",
         "autumn", "autumn", "autumn", "winter")[d.month - 1]
    if tz_name.startswith(SOUTHERN):
        s = {"winter": "summer", "summer": "winter", "spring": "autumn", "autumn": "spring"}[s]
    return s


def in_season(name, d, tz_name=""):
    allowed = SEASON_ONLY_NAMES.get(name) or SEASON_ONLY.get(PHOTO_GROUPS.get(name, ""))
    return not allowed or _season_of(d, tz_name) in allowed


def _random_theme(d, seed, tz_name=""):
    """Surprise me's style for day d: the daily deck of plain styles and in-season photos. When the pool
    changes with the season, a repeat of yesterday is swapped for the next one."""
    pool = lambda day: RANDOM_THEMES + sorted(p for p in PHOTOS if in_season(p, day, tz_name))  # noqa: E731
    today = _daily(pool(d), seed, "theme")
    if today == _daily(pool(d - timedelta(days=1)), seed - 1, "theme"):
        today = _daily(pool(d), seed + 1, "theme")
    return today


def _daily(options, day, salt):
    """Surprise me: works through every option in a shuffled order, one a day, then reshuffles,
    so it never shows the same one two days running and nothing comes up twice before the rest."""
    n = len(options)
    if n < 2:
        return options[0]
    def deck(k):
        d = list(options)
        random.Random(f"{salt}-{k}").shuffle(d)
        return d
    k, i = divmod(day, n)
    d = deck(k)
    if d[0] == deck(k - 1)[-1]:  # a new shuffle mustn't start with the one the last ended on
        d[0], d[1] = d[1], d[0]
    return d[i]


def _render_clear(text, ref, **opts):
    """bg=none: the verse on a see-through PNG (for dashboards). Drawn twice, on black and on white,
    then each pixel's coverage and true color are worked out from the difference."""
    import numpy as np
    on = lambda bg: np.asarray(Image.open(io.BytesIO(render(text, ref, **{**opts, "bg": bg}))).convert("RGB"), np.float32)
    k, wh = on("000000"), on("ffffff")
    a = np.clip(255 - (wh - k).mean(axis=2), 0, 255)
    rgb = np.clip(k * 255 / np.maximum(a, 1)[..., None], 0, 255)
    out = Image.fromarray(np.dstack([rgb, a]).astype(np.uint8), "RGBA")
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# ---- a calendar beside the verse on a Mac: the next three days, hour by hour, from the visitor's iCal link
AGENDA_DAYS = 3
_ics_cache = {}  # url -> (fetched at, text)


def _public_host(url):
    """Refuse links to this server's own network (an iCal link is fetched by the server)."""
    import ipaddress
    import socket
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("not a web link")
    if os.environ.get("LAMP_ALLOW_LOCAL_ICAL") == "1":  # local testing only
        return
    for info in socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80)):
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ValueError("not a public address")


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _public_host(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_ics(url):
    """The calendar's text, fetched at most every 10 minutes per instance (the image itself is cached 15)."""
    url = re.sub(r"^webcal://", "https://", url.strip(), flags=re.I)
    hit = _ics_cache.get(url)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    _public_host(url)
    opener = urllib.request.build_opener(_CheckedRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": "Lamp wallpaper (calendar)", "Accept": "text/calendar, */*"})
    with opener.open(req, timeout=8) as r:
        data = r.read(5_000_001)
    if len(data) > 5_000_000:
        raise ValueError("calendar too large")
    text = data.decode("utf-8", "replace")
    if "BEGIN:VCALENDAR" not in text[:2000].upper():
        raise ValueError("not an iCal calendar")
    _ics_cache[url] = (time.time(), text)
    return text


def _ics_unescape(v):
    return re.sub(r"\\([nN,;\\])", lambda m: " " if m.group(1) in "nN" else m.group(1), v).strip()


def _ics_dt(value, params, tz):
    """(aware datetime, all_day). A date alone is all day; a floating time is the visitor's time zone."""
    value = value.strip()
    if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", value):
        d = datetime.strptime(value[:8], "%Y%m%d")
        return d.replace(tzinfo=tz), True
    d = datetime.strptime(value[:15], "%Y%m%dT%H%M%S")
    if value.endswith("Z"):
        return d.replace(tzinfo=ZoneInfo("UTC")), False
    zone = tz
    if params.get("TZID"):
        try:
            zone = ZoneInfo(params["TZID"].strip('"'))
        except Exception:  # noqa: BLE001  e.g. a Windows zone name: assume the visitor's own
            zone = tz
    return d.replace(tzinfo=zone), False


def _ics_duration(v):
    m = re.fullmatch(r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", v.strip())
    if not m:
        return None
    sign, wk, d, hh, mm, ss = m.groups()
    td = timedelta(weeks=int(wk or 0), days=int(d or 0), hours=int(hh or 0), minutes=int(mm or 0), seconds=int(ss or 0))
    return -td if sign == "-" else td


_WD = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def _nth_weekday(y, m, spec):
    """BYDAY like 2TU or -1FR in month m of year y -> that day, or None."""
    mm = re.fullmatch(r"([+-]?\d+)?(MO|TU|WE|TH|FR|SA|SU)", spec)
    if not mm:
        return []
    n, wd = int(mm.group(1) or 0), _WD[mm.group(2)]
    first = date(y, m, 1)
    days = [first + timedelta(days=i) for i in range(31)]
    days = [d for d in days if d.month == m and d.weekday() == wd]
    if not n:
        return days
    return [days[n - 1 if n > 0 else n]] if -len(days) <= n <= len(days) and n else []


def _occurrences(start, rule, until_limit):
    """Wall-clock start times (naive) of a repeating event, from its first through until_limit (naive)."""
    r = dict(p.split("=", 1) for p in rule.split(";") if "=" in p)
    freq, step = r.get("FREQ"), max(1, int(r.get("INTERVAL", "1") or 1))
    count = int(r["COUNT"]) if r.get("COUNT", "").isdigit() else None
    until = None
    if r.get("UNTIL"):
        u = r["UNTIL"]
        until = datetime.strptime(u[:8], "%Y%m%d") + timedelta(days=1) if len(u) == 8 else datetime.strptime(u[:15], "%Y%m%dT%H%M%S")
    byday = [x for x in r.get("BYDAY", "").split(",") if x]
    bymd = [int(x) for x in r.get("BYMONTHDAY", "").split(",") if x.lstrip("-").isdigit()]
    bymonth = [int(x) for x in r.get("BYMONTH", "").split(",") if x.isdigit()]
    t = start.time()
    made, k = 0, 0
    while k < 20000:
        if freq == "DAILY":
            cands = [start + timedelta(days=k * step)]
            if byday:
                cands = [c for c in cands if any(c.weekday() == _WD.get(b[-2:]) for b in byday)]
        elif freq == "WEEKLY":
            wk0 = (start - timedelta(days=start.weekday())).date() + timedelta(weeks=k * step)
            wds = sorted(_WD[b[-2:]] for b in byday if b[-2:] in _WD) or [start.weekday()]
            cands = [datetime.combine(wk0 + timedelta(days=wd), t) for wd in wds]
        elif freq in ("MONTHLY", "YEARLY"):
            if freq == "MONTHLY":
                mi = start.month - 1 + k * step
                months = [(start.year + mi // 12, mi % 12 + 1)]
            else:
                months = [(start.year + k * step, m) for m in (bymonth or [start.month])]
            cands = []
            for y, m in months:
                if byday:
                    ds = [d for b in byday for d in _nth_weekday(y, m, b)]
                else:
                    last = (date(y + m // 12, m % 12 + 1, 1) - timedelta(days=1)).day
                    ds = []
                    for md in (bymd or [start.day]):
                        md = md if md > 0 else last + 1 + md
                        if 1 <= md <= last:
                            ds.append(date(y, m, md))
                cands += [datetime.combine(d, t) for d in sorted(ds)]
        else:
            return [start]
        k += 1
        out_of_range = False
        for c in cands:
            if c < start:
                continue
            if (until and c > until) or (count is not None and made >= count):
                return
            if c > until_limit:
                out_of_range = True
                break
            made += 1
            yield c
        if out_of_range:
            return


def agenda_events(text, tz, first_day, days=AGENDA_DAYS):
    """The events in [first_day, first_day + days) in time zone tz:
    a list of (start, end, title, all_day) with naive local datetimes."""
    text = re.sub(r"\r?\n[ \t]", "", text)
    events, overrides, cur, depth = [], {}, None, 0
    for line in text.splitlines():
        u = line.upper()
        if u.startswith("BEGIN:"):
            if u == "BEGIN:VEVENT" and cur is None:
                cur, depth = {"EXDATE": []}, 0
            elif cur is not None:
                depth += 1
            continue
        if u.startswith("END:"):
            if cur is not None:
                if u == "END:VEVENT" and depth == 0:
                    events.append(cur)
                    cur = None
                else:
                    depth -= 1
            continue
        if cur is None or depth:
            continue
        # NAME;PARAM=..;PARAM="..:..":VALUE
        m = re.match(r'([A-Za-z0-9-]+)((?:;[^:;"]+=(?:"[^"]*"|[^:;]*))*):(.*)', line)
        if not m:
            continue
        name, params = m.group(1).upper(), {}
        for p in re.findall(r';([^=;]+)=("[^"]*"|[^;:]*)', m.group(2)):
            params[p[0].upper()] = p[1].strip('"')
        if name == "EXDATE":
            cur["EXDATE"] += [(v, params) for v in m.group(3).split(",")]
        else:
            cur[name] = (m.group(3), params)

    lo = datetime.combine(first_day, datetime.min.time())
    hi = lo + timedelta(days=days)
    out = []

    def local(dt):
        return dt.astimezone(tz).replace(tzinfo=None)

    def span(ev):
        if "DTSTART" not in ev:
            return None
        s, allday = _ics_dt(*ev["DTSTART"], tz)
        if "DTEND" in ev:
            e = _ics_dt(*ev["DTEND"], tz)[0]
        elif "DURATION" in ev and _ics_duration(ev["DURATION"][0]):
            e = s + _ics_duration(ev["DURATION"][0])
        else:
            e = s + (timedelta(days=1) if allday else timedelta(0))
        return s, e, allday

    def add(s, e, allday, title):
        if allday:  # all-day events keep their dates whatever the time zone
            s, e = s.replace(tzinfo=None), e.replace(tzinfo=None)
        else:
            s, e = local(s), local(e)
        if s < hi and (e > lo or (e == s and s >= lo)):
            out.append((s, max(e, s), title, allday))

    for ev in events:
        if "RECURRENCE-ID" in ev and "UID" in ev:
            rid, _ = _ics_dt(*ev["RECURRENCE-ID"], tz)
            overrides[(ev["UID"][0], rid.astimezone(ZoneInfo("UTC")).replace(tzinfo=None))] = ev
    for ev in events:
        if "RECURRENCE-ID" in ev:
            continue
        sp = span(ev)
        if not sp:
            continue
        s, e, allday = sp
        title = _ics_unescape(ev.get("SUMMARY", ("Busy", {}))[0]) or "Busy"
        cancelled = ev.get("STATUS", ("", {}))[0].upper() == "CANCELLED"
        if "RRULE" not in ev:
            if not cancelled:
                add(s, e, allday, title)
            continue
        zone = s.tzinfo
        ex = set()
        for v, p in ev["EXDATE"]:
            try:
                ex.add(_ics_dt(v, p, zone)[0].astimezone(ZoneInfo("UTC")).replace(tzinfo=None))
            except ValueError:
                pass
        dur = e - s
        # expand in the event's own zone (wall clock), far enough to cover the window in any zone
        limit = hi + timedelta(days=2)
        for c in _occurrences(s.replace(tzinfo=None), ev["RRULE"][0], limit):
            occ = c.replace(tzinfo=zone)
            key = occ.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
            if key in ex:
                continue
            o = overrides.pop((ev.get("UID", ("", {}))[0], key), None)
            if o is not None:
                sp2 = span(o)
                if sp2 and o.get("STATUS", ("", {}))[0].upper() != "CANCELLED":
                    add(sp2[0], sp2[1], sp2[2], _ics_unescape(o.get("SUMMARY", (title, {}))[0]) or title)
                continue
            if not cancelled:
                add(occ, occ + dur, allday, title)
    for o in overrides.values():  # moved occurrences whose original time was outside the series' expansion
        sp = span(o)
        if sp and o.get("STATUS", ("", {}))[0].upper() != "CANCELLED":
            add(sp[0], sp[1], sp[2], _ics_unescape(o.get("SUMMARY", ("Busy", {}))[0]) or "Busy")
    out.sort(key=lambda x: (x[0], -(x[1] - x[0]).total_seconds()))
    return out


def _fit_text(dr, text, font, width):
    if dr.textlength(text, font=font) <= width:
        return text
    while text and dr.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return (text.rstrip() + "…") if text else ""


def _cal_colors(n, accent, on_light):
    """A color per calendar: the first is the wallpaper's highlight, the rest are distinct hues that read on
    this background (lighter on dark pictures, deeper on light ones), skipping any too close to the first."""
    pool = (["#2f6fb8", "#b8641c", "#7a4fb5", "#2c8a68", "#b5475b"] if on_light
            else ["#8fc3ff", "#f5b06b", "#c9a3f5", "#7fd6b5", "#f28b9b"])
    h0 = colorsys.rgb_to_hsv(*[c / 255 for c in _hex(accent)])[0]
    far = [c for c in pool if min(abs(colorsys.rgb_to_hsv(*[x / 255 for x in _hex(c)])[0] - h0),
                                  1 - abs(colorsys.rgb_to_hsv(*[x / 255 for x in _hex(c)])[0] - h0)) > 0.07]
    return [accent] + far[:max(0, n - 1)]


def _agenda(img, box, first_day, events, fg, muted, colors, on_light, failed=False, shadow=False):
    """Three days side by side, hour by hour, in box (x0, y0, x1, y1), set straight on the picture like the
    verse (no panel). No "now" marker: it's a still picture, right only at the moment it was drawn."""
    x0, y0, x1, y1 = box
    W, H = x1 - x0, y1 - y0
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    dr = ImageDraw.Draw(layer)
    fgc, mut = _hex(fg), _hex(muted)
    pal = [_hex(c) for c in colors]
    pad = int(W * 0.02)
    u = H / 100  # a unit of height
    head_f = _font("sans", u * 2.9, "SemiBold")
    sub_f = _font("sans", u * 2.1, "Medium")
    hour_f = _font("sans", u * 1.75, "Medium")
    ev_f = _font("sans", u * 2.2, "SemiBold")
    evt_f = _font("sans", u * 1.85, "Medium")
    label_w = dr.textlength("12 PM", font=hour_f) + pad * 0.6
    gx0, gx1 = x0 + pad + label_w, x1 - pad
    col_w = (gx1 - gx0) / AGENDA_DAYS
    days = [first_day + timedelta(days=i) for i in range(AGENDA_DAYS)]
    # headers: Today / Mon 14 ...
    hy = y0 + pad
    for i, d in enumerate(days):
        cx = gx0 + col_w * i + col_w * 0.06
        name = "Today" if i == 0 else ("Tomorrow" if i == 1 else d.strftime("%A"))
        dr.text((cx, hy), name, font=head_f, fill=fgc + (255,))
        dr.text((cx, hy + u * 3.7), d.strftime("%b ") + str(d.day), font=sub_f, fill=mut + (255,))
    y = hy + u * 7.8
    # all-day events: a chip per event under its day(s), up to two rows
    allday = [e for e in events if e[3]]
    chip_h = u * 3.3
    rows = 0
    lanes = []  # per row: list of (col_from, col_to)
    for s, e, title, _, ci in allday:
        acc = pal[ci % len(pal)]
        c0 = max(0, (s.date() - first_day).days)
        c1 = min(AGENDA_DAYS - 1, (max(e - timedelta(seconds=1), s).date() - first_day).days)
        if c1 < c0:
            continue
        for r in range(2):
            if r == len(lanes):
                lanes.append([])
            if all(c1 < a or c0 > b for a, b in lanes[r]):
                lanes[r].append((c0, c1))
                rows = max(rows, r + 1)
                cy = y + r * (chip_h + u * 0.6)
                bx0, bx1 = gx0 + col_w * c0 + col_w * 0.04, gx0 + col_w * (c1 + 1) - col_w * 0.04
                dr.rounded_rectangle((bx0, cy, bx1, cy + chip_h), radius=chip_h * 0.3, fill=acc + (110,))
                dr.text((bx0 + u * 0.9, cy + chip_h / 2), _fit_text(dr, title, evt_f, bx1 - bx0 - u * 1.8),
                        font=evt_f, fill=fgc + (255,), anchor="lm")
                break
    if rows:
        y += rows * (chip_h + u * 0.6) + u * 0.8
    # hours: 8 AM to 8 PM, stretched to fit the day's events (6 AM to midnight at most)
    timed = [e for e in events if not e[3]]
    h0, h1 = 8, 20
    for s, e, *_ in timed:
        for d in days:
            ds = datetime.combine(d, datetime.min.time())
            a, b = max(s, ds), min(e, ds + timedelta(days=1))
            if b > a:
                h0 = min(h0, max(6, a.hour))
                h1 = max(h1, min(24, b.hour + (1 if b.minute or b.second else 0)))
    gy0, gy1 = y + u * 1.0, y1 - pad
    ph = (gy1 - gy0) / max(1, h1 - h0)  # pixels per hour
    line = fgc + (34,)
    for hr in range(h0, h1 + 1):
        ly = gy0 + (hr - h0) * ph
        dr.line((gx0, ly, gx1, ly), fill=line, width=max(1, int(u * 0.12)))
        if hr < h1 or hr == 24:
            lab = "Noon" if hr == 12 else f"{(hr - 1) % 12 + 1} {'AM' if hr < 12 or hr == 24 else 'PM'}"
            if hr < h1:
                dr.text((gx0 - pad * 0.35, ly), lab, font=hour_f, fill=mut + (230,), anchor="rm")
    for i in range(1, AGENDA_DAYS):
        lx = gx0 + col_w * i
        dr.line((lx, gy0, lx, gy1), fill=line, width=max(1, int(u * 0.12)))
    # timed events, side by side when they overlap
    for i, d in enumerate(days):
        ds = datetime.combine(d, datetime.min.time())
        de = ds + timedelta(days=1)
        todays = []
        shortest = timedelta(hours=max(1 / 3, u * 3.0 / ph))  # the smallest block drawn: lanes must allow for it
        for s, e, title, _, ci in timed:
            a, b = max(s, ds), min(e, de)
            if b > a or (s == e and ds <= s < de):
                todays.append([a, max(b, a + shortest), title, s, ci])
        lanes_end, groups, cur, cur_end = [], [], [], None
        for ev in todays:  # cluster overlapping events, then give each a lane within its cluster
            if cur and ev[0] >= cur_end:
                groups.append(cur)
                cur = []
            cur.append(ev)
            cur_end = max(cur_end, ev[1]) if cur_end and len(cur) > 1 else ev[1]
        if cur:
            groups.append(cur)
        for g in groups:
            lanes_end = []
            for ev in g:
                for li, le in enumerate(lanes_end):
                    if ev[0] >= le:
                        lanes_end[li] = ev[1]
                        ev.append(li)
                        break
                else:
                    lanes_end.append(ev[1])
                    ev.append(len(lanes_end) - 1)
            n = len(lanes_end)
            for a, b, title, real_s, ci, lane in g:
                acc = pal[ci % len(pal)]
                top_h = (a - ds).total_seconds() / 3600
                bot_h = (b - ds).total_seconds() / 3600
                ey0 = gy0 + (max(top_h, h0) - h0) * ph
                ey1 = gy0 + (min(bot_h, h1) - h0) * ph
                if ey1 <= gy0 or ey0 >= gy1:
                    continue
                cw = (col_w * 0.92) / n
                ex0 = gx0 + col_w * i + col_w * 0.04 + cw * lane
                ex1 = ex0 + cw - u * 0.4
                ey1 = max(ey1, ey0 + u * 3.0)
                dr.rounded_rectangle((ex0, ey0 + 1, ex1, ey1 - 1), radius=u * 0.6, fill=acc + (95,))
                dr.rounded_rectangle((ex0, ey0 + 1, ex0 + u * 0.45, ey1 - 1), radius=u * 0.22, fill=acc + (255,))
                tx, tw = ex0 + u * 1.0, ex1 - ex0 - u * 1.4
                if tw > u * 2:
                    dr.text((tx, ey0 + u * 0.5), _fit_text(dr, title, ev_f, tw), font=ev_f, fill=fgc + (255,))
                    if ey1 - ey0 > u * 5.6:
                        t = real_s.strftime("%-I:%M %p").replace(":00", "")
                        dr.text((tx, ey0 + u * 3.2), _fit_text(dr, t, evt_f, tw), font=evt_f, fill=mut + (255,))
    if failed:
        msg = "Couldn't load your calendar"
        dr.text(((gx0 + gx1) / 2, (gy0 + gy1) / 2), msg, font=sub_f, fill=mut + (255,), anchor="mm")
    base = img.convert("RGBA")
    if shadow:  # the same soft dark halo the verse gets on busy photos
        halo = layer.getchannel("A").filter(ImageFilter.GaussianBlur(u * 1.2)).point(lambda v: int(v * 0.45))
        base.paste(Image.new("RGBA", img.size, (0, 0, 0, 255)), (0, 0), halo)
    base.alpha_composite(layer)
    img.paste(base.convert("RGB"))


def build(qs):
    q = {k: v[0] for k, v in qs.items()}
    clear = q.get("bg") == "none"  # a transparent background, e.g. for a Home Assistant dashboard
    if clear:
        q.update(theme="dark", fg=q.get("fg") if HEX.match(q.get("fg", "")) else "f2ede4")
        q.pop("season", None)
    try:
        tz = ZoneInfo(q.get("tz", DEFAULT_TZ))
    except Exception:  # noqa: BLE001  bad/unknown timezone -> default
        tz = ZoneInfo(DEFAULT_TZ)
    now = datetime.now(tz)
    today = now.date()
    # date=YYYY-MM-DD: the phone's own date, which the Shortcut can add to the link, so the verse
    # follows the phone wherever it is. Up to a month back (history page) or a day ahead.
    try:
        asked = date.fromisoformat(q.get("date", ""))
        if -31 <= (asked - today).days <= 1:  # back a month for the history page
            today = asked
    except ValueError:
        pass
    # period=week keeps the same verse and art Sunday through Saturday (for memorizing)
    anchor = today - timedelta(days=(today.weekday() + 1) % 7) if q.get("period") == "week" else today
    seed = anchor.toordinal()

    theme, layout = q.get("theme", "dark"), q.get("layout", "classic")
    if theme == "random":
        theme = _random_theme(anchor, seed, q.get("tz", DEFAULT_TZ))
    if layout == "random":
        layout = _daily(RANDOM_LAYOUTS, seed, "layout")
    if q.get("season") == "1" and season(today):  # church year: Advent, Christmas, Lent, Easter
        theme = season(today)
    photo, photo_look = None, None
    if theme == "photo":  # the visitor's own photos (up to five, "id.id.id"): a different one each morning
        specs = [sp for sp in map(_photo_spec, q.get("photo", "").split(".")) if sp[0]][:PHOTO_MAX]
        for i in range(len(specs)):  # today's, or the next one that's still there
            pid, filt, crop, hcrop, vy = specs[(seed + i) % len(specs)]
            try:
                photo = load_photo(pid)
            except Exception as e:  # noqa: BLE001
                print("lamp: photo unavailable:", repr(e))
            if photo:
                photo_look = (crop, filt, hcrop, vy)
                break
        if not photo:
            theme = "dark"
    if q.get("screen") == "home" and HOMEPHOTO_RE.match(q.get("homephoto", "")):
        # a photo of their own just for the Home Screen; the Lock Screen keeps its style
        pid, filt, crop, _, _ = _photo_spec(q["homephoto"])
        try:
            data = load_photo(pid)
        except Exception as e:  # noqa: BLE001
            data = None
            print("lamp: home photo unavailable:", repr(e))
        if data:
            theme, photo, photo_look = "photo", data, (crop, filt, None, None)

    # widgets=1 pushes the verse down below the row of Lock Screen widgets under the clock
    top = _num(q.get("top"), 0.40 if q.get("widgets") == "1" else 0.30, 0.1, 0.55, float)
    size = dict(w=_num(q.get("w"), 1206, 400, 3456), h=_num(q.get("h"), 2622, 400, 3200), top=top)
    if size["w"] > size["h"]:  # Mac desktop: centered, clear of the menu bar and Dock
        size.update(top=_num(q.get("top"), 0.22, 0.1, 0.55, float), bottom=0.80, band_bottom=0.84)
    if q.get("format") == "story":  # for sharing: Instagram/Facebook story size, no clock to clear
        size = dict(w=1080, h=1920, top=0.10, bottom=0.90, band_bottom=0.90)
    cal = tuple(x for x in q.get("cal", "").split(",") if x in CAL_OPTIONS)
    note = clean_note(q.get("note")) if os.environ.get("LAMP_NOTES", "1") == "1" else ""
    if not note and q.get("ask") == "1":  # one question to think about today, under the verse
        note = QUESTIONS[seed % len(QUESTIONS)]
    opts = dict(theme=theme, seed=seed, layout=layout, day=today, night=q.get("mode") == "night", photo=photo, photo_look=photo_look,
                font=q.get("font") if q.get("font") in FONT_CHOICES else None,
                textsize=q.get("textsize") if q.get("textsize") in ("small", "large") else None,
                place=q.get("place") if q.get("place") in ("left", "center", "right") else "auto",
                extras=cal, note=note, period_week=q.get("period") == "week", **size,
                bg=q.get("bg") if HEX.match(q.get("bg", "")) else None,
                fg=q.get("fg") if HEX.match(q.get("fg", "")) else None,
                accent=q.get("accent") if HEX.match(q.get("accent", "")) else None, tint=q.get("tint") == "1")
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
    ttl = int((midnight - now).total_seconds())

    if q.get("spot") == "1" and not clear:
        opts["spot"] = True
    draw = _render_clear if clear else render
    if q.get("screen") == "home" and q.get("homepassage") != "1":  # the verse on the Home Screen is opt-in
        return draw("", "", home=True, **opts), ttl

    real, version, abbr = False, None, ""  # real: the real verse was fetched (not custom text or a fallback)
    # Custom text is for local testing only, so nobody can put their own words on your domain.
    if "text" in q and os.environ.get("LAMP_ALLOW_TEXT") == "1":
        text, ref = q["text"][:600], q.get("ref", "")[:60]
    else:
        avail = _versions()
        ids = [b["id"] for b in avail]
        version = q.get("version", ids[0] if ids else VERSIONS[0])
        if version not in ids:  # also accept an abbreviation, e.g. version=KJV
            version = next((b["id"] for b in avail if b["abbreviation"].upper() == version.upper()),
                           ids[0] if ids else VERSIONS[0])
        plan = parse_refs(q["verses"]) if q.get("verses") else PLANS.get(q.get("plan", ""))
        if q.get("plan") == "awakeaz" and awake_az(today):
            week, theme_name, plan = awake_az(today)
            opts["series"] = f"Awake AZ · Week {week} · {theme_name}"
        passage = plan[seed % len(plan)] if plan else None
        sd = special_day(parse_days(q.get("days")), today)
        if sd:  # the visitor's own day (anniversary): its line, and its passage if it has one
            opts["series"] = sd[0]
            passage = sd[1] or passage
        real = False
        try:
            try:
                text, ref = _verse(anchor, version, passage)
                real = True
                _health_note("verse_ok")
            except Exception as e:  # noqa: BLE001  e.g. bad reference, or missing in that translation
                print(f"lamp: {version} {passage or 'votd'} failed:", repr(e))
                fallback = avail[0]["id"] if avail else version
                if passage:  # a bad reference in a list falls back to the verse of the day
                    text, ref = _verse(anchor, version)
                elif fallback != version:
                    text, ref = _verse(anchor, fallback)
                else:
                    raise
        except Exception as e:  # noqa: BLE001  API down or rate limited: a built-in verse, briefly
            print("lamp: using a fallback verse:", repr(e))
            _health_note("fallbacks", version=str(version), error=repr(e)[:160])
            text, ref = FALLBACK_VERSES[seed % len(FALLBACK_VERSES)]
            ttl = 300
        abbr = next((b["abbreviation"] for b in avail if b["id"] == version), "") if real else "NIV"

    if q.get("today") == "1":  # /today.json: just the words, for dashboards, speakers and notifications
        return {"date": today.isoformat(), "text": text, "ref": ref, "version": abbr,
                "spoken": f"{text} {_spoken_ref(ref)}.", "line": opts.get("series", ""), "note": note,
                # the steady color to tint app icons with (iOS: Home Screen → Edit → Customize → Tinted)
                "tint": render("", "", **{**opts, "w": 240, "h": 522, "tint_only": True})}, ttl

    if q.get("screen") == "home":  # the verse in the top rows; In context adds the verses around it
        ctx = _verse_context(anchor, version, passage, 4) if real and layout == "context" else None
        return draw(text, ref, home=True, home_rows=2 if q.get("homerows") == "2" else 3,
                    home_pos=q.get("homepos") if q.get("homepos") in ("middle", "bottom") else "top",
                    **{**opts, "context": ctx}), ttl
    if q.get("agenda") and q.get("fill") != "1":  # their calendar: beside the verse on a Mac, today's list on a phone
        agenda = {"day": today, "events": []}
        try:
            try:
                ical = load_settings(q["agenda"]).get("ical")
            except KeyError:  # no such saved wallpaper: no calendar
                ical = None
            if ical:
                links = ical.split()[:4]
                agenda["names"] = links
                ok = 0
                for i, url in enumerate(links):  # each calendar in its own color; one that fails is left out
                    try:
                        agenda["events"] += [ev + (i,) for ev in agenda_events(fetch_ics(url), tz, today)]
                        ok += 1
                    except Exception as e:  # noqa: BLE001
                        print(f"lamp: calendar {i + 1} unavailable:", repr(e))
                        host = urllib.parse.urlparse(re.sub(r"^webcal://", "https://", url, flags=re.I)).hostname or "?"
                        _health_note("calendar_errors", host=host, error=repr(e)[:160])  # the host only, never the link
                if not ok:
                    raise ValueError("no calendar could be loaded")
                agenda["events"].sort(key=lambda x: (x[0], -(x[1] - x[0]).total_seconds()))
                ttl = min(ttl, 900 if ok == len(links) else 300)  # new events show within a quarter hour
            else:
                agenda = None
        except Exception as e:  # noqa: BLE001  unreachable or not a calendar: say so, try again soon
            print("lamp: calendar unavailable:", repr(e))
            agenda.update(failed=True)
            ttl = min(ttl, 300)
        if agenda is not None:
            opts["agenda"] = agenda
    if q.get("fill") == "1" and size["w"] > size["h"] * 1.2:  # a Mac filled with scripture
        opts.update(fill=True, context=_verse_context(anchor, version, passage, 12) if real else ("", "", "", "", ""))
    elif layout == "context" and real:
        opts["context"] = _verse_context(anchor, version, passage, 1)
    if "lastweek" in cal and real:  # a small reminder of the verse seven days ago
        try:
            plan_ago = plan[(seed - 7) % len(plan)] if plan else None
            opts["lastweek"] = _verse(anchor - timedelta(days=7), version, plan_ago)
        except Exception as e:  # noqa: BLE001
            print("lamp: last week's verse unavailable:", repr(e))
    return draw(text, ref, **opts), ttl


def _spoken_ref(ref):
    """'John 3:16-17' -> 'John 3, verses 16 to 17', so a smart speaker reads it naturally."""
    m = re.fullmatch(r"(.+?) (\d+):(\d+)(?:[-–](\d+))?", ref or "")
    if not m:
        return ref
    book, ch, a, b = m.groups()
    return f"{book} {ch}, verses {a} to {b}" if b else f"{book} {ch}, verse {a}"


_history = {}  # date -> {"date", "text", "ref"}; past days never change, so keep them


def history(version, days=30, today=None):
    """The last `days` verses of the day, newest first, for /history.json. Each day comes from the
    CDN's year-long copy of /verse.json, so after the first time this costs YouVersion nothing."""
    today = today or datetime.now(ZoneInfo(DEFAULT_TZ)).date()
    want = [today - timedelta(days=i) for i in range(days)]

    def one(d):
        key = (d, version)
        if key not in _history:
            hit = _cdn("/verse.json", {"date": d.isoformat(), "version": version, "passage": ""})
            text, ref = (hit["text"], hit["ref"]) if hit and hit.get("text") else fetch_verse(d, version)
            _history[key] = {"date": d.isoformat(), "text": text, "ref": ref}
        return _history[key]

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(3) as ex:  # gently: 60 calls on a cold start
        out = list(ex.map(lambda d: _safe(one, d), want))
    for k in [k for k in _history if k[0] < today - timedelta(days=40)]:
        del _history[k]
    return [x for x in out if x]


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception as e:  # noqa: BLE001
        print("lamp: history entry failed:", repr(e))
        return None


def verse_json(qs):
    """For /verse.json?date=YYYY-MM-DD&version=111&passage=: the text and reference, straight from
    YouVersion. Only sensible requests are answered, so it can't be used to run up API calls."""
    q = {k: v[0] for k, v in qs.items()}
    d = date.fromisoformat(q.get("date", ""))  # ValueError -> 502, not cached
    today = datetime.now(ZoneInfo("UTC")).date()
    if not -45 <= (d - today).days <= 2:
        raise ValueError("date out of range")
    version, passage = q.get("version", ""), q.get("passage", "")
    if version not in [b["id"] for b in available_versions()]:
        raise ValueError("unknown version")
    if passage and not USFM.match(passage):
        raise ValueError("bad passage")
    text, ref = fetch_verse(d, version, passage or None)
    out = {"date": d.isoformat(), "version": version, "passage": passage, "text": text, "ref": ref}
    if q.get("context") in ("1", "4", "12"):
        b, bn, a, an, cn = fetch_context(d, version, passage or None, int(q["context"]))
        out.update(before=b, before_num=bn, after=a, after_num=an, cur_num=cn)
    return out


def warm():
    """Run by the daily cron just after midnight US time: request the most common links once so
    the CDN has them ready before anyone's morning automation runs."""
    host = os.environ.get("VERCEL_PROJECT_PRODUCTION_URL") or os.environ.get("LAMP_HOST")
    if not host:
        return {"warmed": 0, "note": "no production host known"}
    avail = available_versions()
    urls = []
    for tz in ["America/New_York", "America/Chicago", "America/Denver", "America/Phoenix", "America/Los_Angeles"]:
        # same parameter order as the landing page builds, so the CDN cache keys match
        p = {"theme": "dark", "tz": tz, "w": "1206", "h": "2622"}
        if len(avail) > 1:
            p["version"] = avail[0]["id"]
        urls.append(f"https://{host}/verse.png?" + urllib.parse.urlencode(p))

    def fetch(u):
        try:
            with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "lamp-warm"}), timeout=25) as r:
                return r.status
        except Exception as e:  # noqa: BLE001
            return str(e)[:80]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(5) as ex:
        results = dict(zip(urls, ex.map(fetch, urls)))
    return {"warmed": sum(1 for v in results.values() if v == 200), "results": results}


# ---------------------------------------------------------------- personal links (saved settings)
#
# A visitor's choices are saved under a random id, and their Shortcut only ever knows
# https://<site>/w/<id>. Changing the style on the website updates what that link serves, so the
# Shortcut never has to change. The id is the only credential (like an unlisted link): anyone with it
# can view or edit that wallpaper's settings, which hold nothing personal beyond an optional note.
#
# Storage: Upstash Redis over its REST API (Vercel Marketplace sets KV_REST_API_URL/KV_REST_API_TOKEN
# or UPSTASH_REDIS_REST_URL/UPSTASH_REDIS_REST_TOKEN), or a JSON file for local testing
# (LAMP_STORE_FILE). Without either, personal links are off and the page uses plain links.

import secrets

ID_RE = re.compile(r"^[A-Za-z0-9]{12}$")
KEEP = 400 * 86400  # a saved wallpaper is forgotten after ~13 months without use
_store_lock = threading.Lock()


def _redis_conf():
    # UPSTASH_* first: set by hand (as Secrets) they win over the integration's KV_* values, e.g. after a reset
    url = os.environ.get("UPSTASH_REDIS_REST_URL") or os.environ.get("KV_REST_API_URL")
    token = os.environ.get("UPSTASH_REDIS_REST_TOKEN") or os.environ.get("KV_REST_API_TOKEN")
    return (url.rstrip("/"), token) if url and token else None


def storage_enabled():
    return bool(_redis_conf() or os.environ.get("LAMP_STORE_FILE"))


# The database is shared with other services, each under its own name: <service>:<kind>:<id>. Every Lamp key gets
# "lamp:" right here, in the only two functions that send commands (_redis, _redis_pipe), so callers write the
# short name ("w:<id>") and nothing Lamp does can land outside its own part. The README lists the kinds.
KEY_PREFIX = "lamp:"


def _own(cmd):
    """A command with its key (always the second item) put under Lamp's name."""
    return [cmd[0], KEY_PREFIX + str(cmd[1]), *cmd[2:]]


def _redis_raw(body, path=""):
    """Send to Upstash as is, with no prefix: only for _redis, _redis_pipe and migrate_keys."""
    url, token = _redis_conf()
    many = bool(path)
    data = [[str(c) for c in cmd] for cmd in body] if many else [str(c) for c in body]
    req = urllib.request.Request(url + path, data=json.dumps(data).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        out = json.load(r)
    return out if many else out.get("result")


def _redis(*cmd):
    """One Redis command, e.g. _redis('SET', 'k', 'v'). Upstash REST takes the command as a JSON array."""
    if _redis_conf():
        return _redis_raw(_own(cmd))
    cmd = _own(cmd)
    path = os.environ.get("LAMP_STORE_FILE")
    if not path:
        raise RuntimeError("personal links aren't set up (no Redis)")
    with _store_lock:  # local testing: a JSON file stands in for Redis (expiry ignored)
        try:
            with open(path) as f:
                db = json.load(f)
        except (OSError, ValueError):
            db = {}
        op, key = cmd[0].upper(), str(cmd[1])
        if op == "GET":
            return db.get(key)
        if op == "SET":
            if "NX" in cmd and key in db:
                return None
            db[key] = str(cmd[2])
        elif op == "INCR":
            db[key] = str(int(db.get(key, "0")) + 1)
        elif op in ("SADD", "HINCRBY", "HSET"):
            v = json.loads(db.get(key) or ("[]" if op == "SADD" else "{}"))
            if op == "SADD":
                v = sorted(set(v) | {str(x) for x in cmd[2:]})
            elif op == "HSET":
                v[str(cmd[2])] = str(cmd[3])
            else:
                v[str(cmd[2])] = v.get(str(cmd[2]), 0) + int(cmd[3])
            db[key] = json.dumps(v)
        elif op == "SCARD":
            return len(json.loads(db.get(key) or "[]"))
        elif op == "HGETALL":
            v = json.loads(db.get(key) or "{}")
            return [x for k_, n in v.items() for x in (k_, str(n))]
        elif op == "EXPIRE":
            return 1
        elif op == "TTL":
            return -1 if key in db else -2
        with open(path, "w") as f:
            json.dump(db, f)
        return db.get(key) if op == "INCR" else "OK"


# ---- moving keys from before the "lamp:" prefix (Dec 2026). Only these exact shapes are Lamp's; anything else in
# the database belongs to another service and is never touched. rl:/rlp: (rate limits) and yv:cooldown expire in
# minutes, so they're left to. Once every site has run it, all of this can go, with _adopt and its three callers.
OLD_KEYS = re.compile(r"w:[A-Za-z0-9]{12}|p:[a-f0-9]{16}|seen:[A-Za-z0-9]{12}|yv:/.+|health|st:saved_total"
                      r"|st:\d{4}-\d\d-\d\d:(pulls|ids|static|slinks|new|kind|skind|theme|layout|extra|version|source|verse)")


def _adopt(key):
    """Move one key from its old name now, if it's still there. True if it moved. RENAMENX keeps the expiry and
    never writes over a newer copy."""
    if not _redis_conf() or not OLD_KEYS.fullmatch(key):
        return False
    try:
        return _redis_raw([["RENAMENX", key, KEY_PREFIX + key]], "/pipeline")[0].get("result") == 1
    except Exception as e:  # noqa: BLE001
        print("lamp: adopt failed:", repr(e))
        return False


def _get_moved(key):
    """GET, looking under the old name when the new one is empty."""
    raw = _redis("GET", key)
    return _redis("GET", key) if raw is None and _adopt(key) else raw


def migrate_keys(seconds=20):
    """Move every old Lamp key under "lamp:". Safe to run again, and to stop halfway: each key moves in one step.
    Where both names exist (counted under each while a deploy rolled out), counts are added together. Returns counts
    only, never names: /warm is public unless CRON_SECRET is set."""
    if not _redis_conf():
        return {"note": "no Redis"}
    if _redis("GET", "migrated"):
        return {"done": True}
    if not _redis("SET", "migrating", "1", "NX", "EX", 120):  # adding counts twice would be wrong: one run at a time
        return {"note": "already running"}
    t0, out, cursor = time.time(), {"moved": 0, "merged": 0, "failed": 0}, "0"
    try:
        while True:
            cursor, keys = _redis_raw(["SCAN", cursor, "COUNT", 500])
            keys = [k for k in dict.fromkeys(keys) if OLD_KEYS.fullmatch(k)]
            res = _redis_raw([["RENAMENX", k, KEY_PREFIX + k] for k in keys], "/pipeline") if keys else []
            for k, x in zip(keys, res):
                if x.get("result") == 1:
                    out["moved"] += 1
                elif x.get("result") == 0:
                    out["merged" if _merge_key(k) else "failed"] += 1
                elif "no such key" not in str(x.get("error")).lower():  # it expired or was adopted meanwhile: fine
                    out["failed"] += 1
            if str(cursor) == "0":
                break
            if time.time() - t0 > seconds:
                return {**out, "note": "more left, run again"}
        if not any(out.values()):  # a whole pass with nothing left to move
            _redis("SET", "migrated", "1")
            out["done"] = True
        return out
    finally:
        _redis("DEL", "migrating")


def _try_migrate():
    try:
        return migrate_keys()
    except Exception as e:  # noqa: BLE001  (never in the way of the morning warm-up; tomorrow's run tries again)
        print("lamp: migrate failed:", repr(e))
        return {"error": type(e).__name__}


def _merge_key(k):
    """Both names exist: add the old one's counts to the new one and drop it, in one transaction."""
    new = KEY_PREFIX + k
    field = k.rsplit(":", 1)[-1]
    if k.startswith("st:") and field in ("pulls", "static", "new", "saved_total"):
        cmds = [["INCRBY", new, int(_redis_raw(["GET", k]) or 0)]]
    elif k.startswith("st:") and field in ("ids", "slinks"):
        cmds = [["SUNIONSTORE", new, new, k], ["EXPIRE", new, STATS_DAYS * 86400]]
    elif k.startswith(("st:", "seen:")):
        flat = _redis_raw(["HGETALL", k]) or []
        op = (lambda f, v: ["HSETNX", new, f, v]) if k.startswith("seen:") else (lambda f, v: ["HINCRBY", new, f, int(v)])
        cmds = [op(f, v) for f, v in zip(flat[::2], flat[1::2])]
    elif k.startswith("yv:"):
        cmds = []  # a cached answer, the same under both names
    else:
        return False  # a wallpaper, photo or health note under both names: leave the old copy to look at
    res = _redis_raw(cmds + [["DEL", k]], "/multi-exec")
    return isinstance(res, list) and not any("error" in x for x in res)


# What a saved wallpaper may contain, and how each value is checked. Anything else is dropped.
def _ok_theme(v):
    return v in ART or v in THEMES or v in ("random", "photo")


SETTINGS = {
    "theme": _ok_theme,
    "layout": lambda v: v in LAYOUTS or v == "random",
    "photo": lambda v: bool(PHOTOS_RE.match(v)),
    "homephoto": lambda v: bool(HOMEPHOTO_RE.match(v)),
    "ask": lambda v: v == "1",
    "font": lambda v: v in FONT_CHOICES,
    "textsize": lambda v: v in ("small", "large"),
    "place": lambda v: v in ("left", "center", "right"),
    "w": lambda v: v.isdigit() and 600 <= int(v) <= 1600,
    "h": lambda v: v.isdigit() and 1000 <= int(v) <= 3200,
    "tz": lambda v: len(v) < 64 and _valid_tz(v),
    "version": lambda v: len(v) <= 12 and v.isalnum(),
    "widgets": lambda v: v == "1",
    "top": lambda v: re.match(r"^0?\.\d{1,3}$", v) is not None,
    "period": lambda v: v == "week",
    "season": lambda v: v == "1",
    "plan": lambda v: v in PLANS or v == "awakeaz",
    "verses": lambda v: len(v) <= 400,
    "cal": lambda v: all(x in CAL_OPTIONS for x in v.split(",")),
    "note": lambda v: len(v) <= 60,
    "days": lambda v: bool(v),
    "fg": lambda v: bool(HEX.match(v)),
    "accent": lambda v: bool(HEX.match(v)),
    "bg": lambda v: bool(HEX.match(v)) or v == "none",
    "home": lambda v: v == "1",  # also set the Home Screen
    "homepassage": lambda v: v == "1",  # the verse on the Home Screen too, in its top rows (off by default)
    "homerows": lambda v: v in ("2", "3"),  # how many rows of apps are kept clear for it
    "homepos": lambda v: v in ("top", "middle", "bottom"),  # which rows: at the top, the middle, or the bottom
    "tint": lambda v: v == "1",  # one steady color for the highlight and the Home Screen verse
    "fill": lambda v: v == "1",  # Mac: fill the desktop with the passage
    "night": lambda v: v == "1",  # switch to the night version in the evening
    # Mac: an iCal link whose next three days show beside the verse. Kept only here, never put in a picture's link
    # up to four, one per line, each in its own color
    "ical": lambda v: len(v) <= 2400 and 0 < len(v.split()) <= 4
            and all(re.fullmatch(r"(?i)(https?|webcal)://\S{1,800}", x) for x in v.split()),
    "calphone": lambda v: v == "1",  # today's events under the verse on a phone or iPad too
}
# Link parameter order, matching the landing page, so identical choices share one cached image.
LINK_ORDER = ["theme", "photo", "homephoto", "tz", "w", "h", "version", "layout", "font", "textsize", "place", "fill", "widgets", "top", "period", "season",
              "verses", "plan", "cal", "note", "ask", "days", "homepassage", "homerows", "homepos", "tint", "fg", "accent", "bg"]


def _valid_tz(v):
    try:
        ZoneInfo(v)
        return True
    except Exception:  # noqa: BLE001
        return False


def clean_settings(raw):
    out = {}
    for k, check in SETTINGS.items():
        v = raw.get(k)
        if v is None or v == "" or v is False:
            continue
        v = str(v).strip()
        if k == "note":
            v = clean_note(v)
        elif k == "days":
            v = serialize_days(v)
        try:
            if v and check(v):
                out[k] = v
        except Exception:  # noqa: BLE001
            pass
    return out


# ---- uploaded photos: stored in the same Redis, keyed by a hash of the (re-encoded) image

PHOTO_RE = re.compile(r"^[a-f0-9]{16}$")
PHOTO_MAX = 5  # photos one wallpaper can rotate through
_PSEG = r"[a-f0-9]{16}(:[a-z]{0,8}(:\d{1,3}:\d{1,3}:\d{3}){1,2})?(@\d{1,2})?"  # an id, or id:filter:x:y:zoom (_photo_spec)
PHOTOS_RE = re.compile(r"^%s(\.%s){0,%d}$" % (_PSEG, _PSEG, PHOTO_MAX - 1))
HOMEPHOTO_RE = re.compile(r"^[a-f0-9]{16}(:[a-z]{0,8}:\d{1,3}:\d{1,3}:\d{3})?$")  # homephoto=: one photo, Home Screen only
# Photos are the big things in storage (up to ~500 KB each), so they go once nobody uses them:
PHOTO_TRY = 3 * 86400    # an upload nobody saved as their wallpaper (tried, then changed their mind)
PHOTO_KEEP = 60 * 86400  # a saved wallpaper's photo that no phone has fetched for two months
_photos = {}  # id -> bytes, while the instance is warm
_photo_kept = {}  # id -> day its expiry was last pushed back, so a warm instance still does it daily


def save_photo(raw, ip=""):
    """Check an upload really is a picture, re-encode it (dropping any metadata, like location), keep
    it under ~500 KB, and store it. Returns its id."""
    import base64
    import hashlib

    from PIL import ImageOps
    minute = int(time.time() // 60)
    hits = _redis("INCR", f"rlp:{ip}:{minute}")
    _redis("EXPIRE", f"rlp:{ip}:{minute}", 120)
    if int(hits or 0) > 10:
        raise PermissionError("too many uploads")
    im = Image.open(io.BytesIO(raw))
    if im.width * im.height > 40_000_000 or min(im.size) < 300:
        raise ValueError("photo too big or too small")
    im = ImageOps.exif_transpose(im).convert("RGB")
    im.thumbnail((1600, 3000), Image.LANCZOS)
    for q in (86, 80, 72, 64, 56):
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=q, optimize=True, progressive=True)
        data = buf.getvalue()
        if len(data) <= 500_000:
            break
    else:
        raise ValueError("photo too detailed to store")
    pid = hashlib.sha1(data).hexdigest()[:16]
    _redis("SET", f"p:{pid}", base64.b64encode(data).decode(), "EX", PHOTO_TRY)
    _photos[pid] = data
    return pid


def load_photo(pid):
    import base64
    if not PHOTO_RE.match(pid or ""):
        return None
    if pid not in _photos:
        raw = _get_moved(f"p:{pid}")
        if raw is None:
            return None
        if len(_photos) > 40:
            _photos.clear()
        _photos[pid] = base64.b64decode(raw)
    _keep_photo(pid)
    return _photos[pid]


def _keep_photo(pid, saved=False):
    """Push a photo's expiry back, once a day. Drawing a saved wallpaper (a phone fetching it each
    morning) keeps its photo; previews of an upload nobody saved don't, so those still go after 3 days."""
    today = int(time.time() // 86400)
    if not saved and _photo_kept.get(pid) == today:
        return
    try:
        if saved:
            _adopt(f"p:{pid}")
        if saved or int(_redis("TTL", f"p:{pid}") or 0) > PHOTO_TRY:
            _redis("EXPIRE", f"p:{pid}", PHOTO_KEEP)
        _photo_kept[pid] = today
        if len(_photo_kept) > 2000:
            _photo_kept.clear()
    except Exception:  # noqa: BLE001  (storage hiccup: try again on the next draw)
        pass


def new_id():
    return "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789") for _ in range(12))


def save_settings(raw, wid=None, ip=""):
    """Create (no id) or update a saved wallpaper. Returns its id."""
    minute = int(time.time() // 60)
    hits = _redis("INCR", f"rl:{ip}:{minute}")
    _redis("EXPIRE", f"rl:{ip}:{minute}", 120)
    if int(hits or 0) > 40:  # plenty for someone clicking around; stops scripts filling the store
        raise PermissionError("too many saves, try again in a minute")
    settings = clean_settings(raw)
    if wid:
        if not ID_RE.match(wid) or _get_moved(f"w:{wid}") is None:
            raise KeyError("no such wallpaper")
    else:
        for _ in range(5):
            wid = new_id()
            if _redis("SET", f"w:{wid}", "{}", "NX", "EX", KEEP):
                try:
                    _redis_pipe([("INCR", f"st:{_stat_day()}:new"), ("EXPIRE", f"st:{_stat_day()}:new", STATS_DAYS * 86400),
                                 ("INCR", "st:saved_total")])
                except Exception as e:  # noqa: BLE001
                    print("lamp: count failed:", repr(e))
                break
        else:
            raise RuntimeError("couldn't create an id")
    _redis("SET", f"w:{wid}", json.dumps(settings), "EX", KEEP)
    if settings.get("photo") and settings.get("theme") == "photo":
        for seg in settings["photo"].split("."):
            _keep_photo(re.split("[:@]", seg)[0], saved=True)  # now someone's wallpaper: keep them
    if settings.get("homephoto"):
        _keep_photo(settings["homephoto"].split(":")[0], saved=True)
    return wid


_loaded = {}  # id -> (time, settings): a warm instance doesn't re-read within a minute


def load_settings(wid):
    if not ID_RE.match(wid or ""):
        raise KeyError("no such wallpaper")
    hit = _loaded.get(wid)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    raw = _get_moved(f"w:{wid}")
    if raw is None:
        raise KeyError("no such wallpaper")
    _redis("EXPIRE", f"w:{wid}", KEEP)  # in use: keep it another 13 months
    settings = json.loads(raw)
    _loaded[wid] = (time.time(), settings)
    if len(_loaded) > 500:
        _loaded.clear()
    return settings


def links_for(settings, base, date_param="", wid=""):
    """The plain /verse.png links a saved wallpaper stands for (shared, CDN-cached images)."""
    p = [(k, settings[k]) for k in LINK_ORDER if k in settings]
    try:
        wide = int(settings.get("w", 0)) > int(settings.get("h", 1)) * 1.2
    except ValueError:
        wide = False
    if settings.get("ical") and wid and (wide or settings.get("calphone") == "1"):  # looked up by id: its link stays private
        p.append(("agenda", wid))
        p.append(("ah", f"{zlib.crc32(settings['ical'].encode()) & 0xffff:04x}"))  # a new link, a new picture
    if date_param:
        p.append(("date", date_param))
    p.append(("via", "w"))  # a saved link's picture: counted at /w/, not again as a static link
    lock = f"{base}/verse.png?" + urllib.parse.urlencode(p)
    # the Home Screen always gets the matching softened background (the Shortcut always sets it)
    out = {"lock": lock, "home": lock + "&screen=home", "night": ""}
    if settings.get("night") == "1":
        out["night"] = lock + "&mode=night"
    return out


def _is_evening(settings):
    """After 4 pm or before 4 am in the visitor's time zone: time for the night version, if they want it.
    Early enough that a Sunset automation gets it even in December."""
    try:
        hour = datetime.now(ZoneInfo(settings.get("tz", DEFAULT_TZ))).hour
    except Exception:  # noqa: BLE001
        hour = 12
    return hour >= 16 or hour < 4


def personal(wid, what, base, size=""):
    """What /w/<id> serves. what = "" (Lock Screen image), "home" (Home Screen image) or "json".
    size = "2752x2752" (from /w/<id>/2752x2752): the same look sized for another device, like an
    iPad or a Mac, so one saved wallpaper matches on every screen."""
    settings = load_settings(wid)
    m = re.fullmatch(r"(\d{3,4})x(\d{3,4})", size or "")
    if m:
        settings = dict(settings, w=m.group(1), h=m.group(2))
        settings.pop("top", None)  # the Android clock offset is a phone thing
    links = links_for(settings, base, wid=wid)
    if what == "json":
        lock = links["night"] if links["night"] and _is_evening(settings) else links["lock"]
        return {"id": wid, "settings": settings, "lock": lock, "home": links["home"],
                "night": links["night"], "link": f"{base}/w/{wid}", "edit": f"{base}/create?edit={wid}"}
    if what == "home":  # the night version's Home Screen too, so the pair matches after dark
        return links["night"] + "&screen=home" if links["night"] and _is_evening(settings) else links["home"]
    return links["night"] if links["night"] and _is_evening(settings) else links["lock"]


def _base(headers):
    host = headers.get("X-Forwarded-Host") or headers.get("Host") or "localhost"
    proto = headers.get("X-Forwarded-Proto") or ("http" if host.startswith(("localhost", "127.")) else "https")
    return f"{proto}://{host}"


# ---------------------------------------------------------------- QR code (for desktop visitors)
# A small QR encoder (byte mode, error correction M, versions 1-14), after Project Nayuki's reference
# implementation, so the page needs no third-party code.

_QR_M = {1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]), 4: (18, [(2, 32)]), 5: (24, [(2, 43)]),
         6: (16, [(4, 27)]), 7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]), 9: (22, [(3, 36), (2, 37)]),
         10: (26, [(4, 43), (1, 44)]), 11: (30, [(1, 50), (4, 51)]), 12: (22, [(6, 36), (2, 37)]),
         13: (22, [(8, 37), (1, 38)]), 14: (24, [(4, 40), (5, 41)])}
_QR_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38],
             8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50], 11: [6, 30, 54], 12: [6, 32, 58],
             13: [6, 34, 62], 14: [6, 26, 46, 66]}


def _gf_mul(x, y):
    z = 0
    for i in reversed(range(8)):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_ecc(data, degree):
    div = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            div[j] = _gf_mul(div[j], root)
            if j + 1 < degree:
                div[j] ^= div[j + 1]
        root = _gf_mul(root, 0x02)
    res = [0] * degree
    for b in data:
        factor = b ^ res.pop(0)
        res.append(0)
        for i, coef in enumerate(div):
            res[i] ^= _gf_mul(coef, factor)
    return res


def qr_matrix(text):
    data = text.encode("utf-8")
    for ver in range(1, 15):
        ecc_len, groups = _QR_M[ver]
        cap = sum(n * k for n, k in groups)
        cc = 8 if ver < 10 else 16  # bits for the length
        if 4 + cc + 8 * len(data) <= cap * 8:
            break
    else:
        raise ValueError("too long for a QR code here")
    bits = [0, 1, 0, 0] + [(len(data) >> i) & 1 for i in reversed(range(cc))]
    for b in data:
        bits += [(b >> i) & 1 for i in reversed(range(8))]
    bits += [0] * min(4, cap * 8 - len(bits))
    bits += [0] * (-len(bits) % 8)
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(words) < cap:
        words.append(pad)
        pad ^= 0xEC ^ 0x11
    blocks, pos = [], 0
    for n, k in groups:
        for _ in range(n):
            blocks.append(words[pos:pos + k])
            pos += k
    eccs = [_rs_ecc(b, ecc_len) for b in blocks]
    final = []
    for i in range(max(len(b) for b in blocks)):
        final += [b[i] for b in blocks if i < len(b)]
    for i in range(ecc_len):
        final += [e[i] for e in eccs]

    size = ver * 4 + 17
    m = [[False] * size for _ in range(size)]
    fn = [[False] * size for _ in range(size)]

    def setf(x, y, dark):
        m[y][x] = dark
        fn[y][x] = True

    for i in range(size):  # timing
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):  # finders and separators
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    dist = max(abs(dx), abs(dy))
                    setf(x, y, dist not in (2, 4))
    al = _QR_ALIGN[ver]
    for i, ax in enumerate(al):
        for j, ay in enumerate(al):
            if (i == 0 and j == 0) or (i == 0 and j == len(al) - 1) or (i == len(al) - 1 and j == 0):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setf(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)

    def format_bits(mask):
        b = (0 << 3) | mask  # error correction M = 0b00
        rem = b
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        return ((b << 10) | rem) ^ 0x5412

    def draw_format(mask):
        f = format_bits(mask)
        bit = lambda i: (f >> i) & 1 == 1  # noqa: E731
        for i in range(6):
            setf(8, i, bit(i))
        setf(8, 7, bit(6))
        setf(8, 8, bit(7))
        setf(7, 8, bit(8))
        for i in range(9, 15):
            setf(14 - i, 8, bit(i))
        for i in range(8):
            setf(size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            setf(8, size - 15 + i, bit(i))
        setf(8, size - 8, True)

    draw_format(0)  # reserve the format areas
    if ver >= 7:
        rem = ver
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        vb = (ver << 12) | rem
        for i in range(18):
            dark = (vb >> i) & 1 == 1
            a, b = size - 11 + i % 3, i // 3
            setf(a, b, dark)
            setf(b, a, dark)

    i, total = 0, len(final) * 8
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                upward = ((right + 1) & 2) == 0
                y = size - 1 - vert if upward else vert
                if not fn[y][x] and i < total:
                    m[y][x] = (final[i >> 3] >> (7 - (i & 7))) & 1 == 1
                    i += 1
        right -= 2

    masks = [lambda x, y: (x + y) % 2 == 0, lambda x, y: y % 2 == 0, lambda x, y: x % 3 == 0,
             lambda x, y: (x + y) % 3 == 0, lambda x, y: (x // 3 + y // 2) % 2 == 0,
             lambda x, y: x * y % 2 + x * y % 3 == 0, lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
             lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0]

    def apply(k):
        for y in range(size):
            for x in range(size):
                if not fn[y][x] and masks[k](x, y):
                    m[y][x] = not m[y][x]

    def penalty():
        p = 0
        for line in m + [list(c) for c in zip(*m)]:  # long runs of one color
            run, prev = 0, None
            for v in line:
                run = run + 1 if v == prev else 1
                prev = v
                if run == 5:
                    p += 3
                elif run > 5:
                    p += 1
        for y in range(size - 1):  # 2x2 blocks
            for x in range(size - 1):
                if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                    p += 3
        dark = sum(map(sum, m))
        p += abs(dark * 20 - size * size * 10) // (size * size) * 10  # balance
        return p

    best = None
    for k in range(8):
        apply(k)
        draw_format(k)
        sc = penalty()
        if best is None or sc < best[0]:
            best = (sc, k)
        apply(k)  # undo (masks are their own inverse)
    apply(best[1])
    draw_format(best[1])
    return m


def qr_png(text, scale=10, border=4):
    mat = qr_matrix(text)
    n = len(mat) + 2 * border
    img = Image.new("L", (n, n), 255)
    for y, row in enumerate(mat):
        for x, dark in enumerate(row):
            if dark:
                img.putpixel((x + border, y + border), 0)
    img = img.resize((n * scale, n * scale), Image.NEAREST)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()



class handler(BaseHTTPRequestHandler):
    def _send(self, code, body=b"", ctype="application/json", cache="no-store", extra=()):
        self.send_response(code)
        if body or code != 302:
            self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        """POST /save {"id": optional, "settings": {...}} -> {"id", "link", "edit"}
        POST /photo (the image as the body) -> {"id"}"""
        try:
            if not storage_enabled():
                return self._send(503, b'{"error": "personal links are not set up"}')
            if "upload" in self.path or self.path.startswith("/photo"):
                n = int(self.headers.get("Content-Length") or 0)
                if n > 3_000_000:
                    return self._send(413, b'{"error": "photo too big"}')
                ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
                try:
                    pid = save_photo(self.rfile.read(n), ip)
                except PermissionError:
                    raise
                except Exception as e:  # noqa: BLE001  not a usable picture
                    print("lamp photo rejected:", repr(e))
                    return self._send(400, b'{"error": "that file could not be used as a photo"}')
                return self._send(200, json.dumps({"id": pid}).encode())
            n = int(self.headers.get("Content-Length") or 0)
            if n > 4000:
                return self._send(413, b'{"error": "too big"}')
            body = json.loads(self.rfile.read(n) or b"{}")
            ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
            wid = save_settings(body.get("settings") or {}, body.get("id") or None, ip)
            _loaded.pop(wid, None)
            base = _base(self.headers)
            out = {"id": wid, "link": f"{base}/w/{wid}", "edit": f"{base}/create?edit={wid}"}
            self._send(200, json.dumps(out).encode())
        except KeyError:
            self._send(404, b'{"error": "not found"}')
        except PermissionError:
            self._send(429, b'{"error": "slow down"}')
        except Exception as e:  # noqa: BLE001
            print("lamp save error:", repr(e))
            self._send(502, b'{"error": "could not save"}')

    def do_GET(self):
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "wid" in qs:  # /w/<id>, /w/<id>/home, /w/<id>.json -> a saved wallpaper ("w" is the width)
                base = _base(self.headers)
                what = qs.get("what", [""])[0]
                try:
                    out = personal(qs["wid"][0], what, base, qs.get("size", [""])[0])
                except KeyError:
                    return self._send(404, b"This Lamp link wasn't found. Make a new one at the website.",
                                      "text/plain")
                count_pull(qs["wid"][0], what, qs.get("size", [""])[0], self.headers)
                if what == "json":  # never cached: the site reads it back right after a change, then saves over it
                    return self._send(200, json.dumps(out).encode(), cache="no-store")
                # send the phone on to the shared, CDN-cached image for these settings. The redirect itself is never
                # cached, so every fetch reaches count_pull: the site's Applying check waits on each screen's fetch,
                # and a cached answer (the site's own preview of the same link, say) would hide it
                return self._send(302, extra=[("Location", out)], cache="no-store")
            if "upload" in qs and "id" in qs:  # GET /photo?id= -> an uploaded photo itself, for the site's photo editor
                data = load_photo(qs["id"][0])
                if not data:
                    return self._send(404, b"not found", "text/plain")
                return self._send(200, data, "image/jpeg", "public, max-age=86400, s-maxage=86400")
            if "qr" in qs:  # /qr.png?u=<a link on this site> -> a QR code, for desktop visitors
                u, base = qs.get("u", [""])[0], _base(self.headers)
                if not u.startswith(base + "/") or len(u) > 360:
                    return self._send(400, b"only links to this site", "text/plain")
                return self._send(200, qr_png(u), "image/png", "public, max-age=86400, s-maxage=31536000")
            if "warm" in qs:  # /warm, from the Vercel cron (sends CRON_SECRET when one is set)
                secret = os.environ.get("CRON_SECRET")
                if secret and self.headers.get("Authorization") != f"Bearer {secret}":
                    self.send_response(401)
                    self.end_headers()
                    return
                qs = {"status": ["1"], "_data": [json.dumps({**warm(), "keys": _try_migrate()})]}
            if "today" in qs:  # /today.json -> today's verse as text (id= uses a saved wallpaper's settings)
                wid = qs.get("id", [""])[0]
                try:
                    saved = {k: [v] for k, v in load_settings(wid).items()} if wid else {}
                except Exception:  # noqa: BLE001
                    return self._send(404, b'{"error": "no such wallpaper"}')
                q2 = {**saved, **{k: v for k, v in qs.items() if k not in ("id", "today")}, "today": ["1"]}
                data, ttl = build(q2)
                base = _base(self.headers)
                img = {k: v[0] for k, v in q2.items() if k not in ("today", "_data")}
                data["image"] = f"{base}/w/{wid}" if wid else f"{base}/verse.png?" + urllib.parse.urlencode(img)
                return self._send(200, json.dumps(data).encode(), "application/json",
                                  f"public, max-age=300, s-maxage={max(60, ttl)}")
            if "versions" in qs or "status" in qs or "themes" in qs or "history" in qs or "verse" in qs or "stats" in qs or "seen" in qs:
                if "_data" in qs:
                    data, cache = json.loads(qs["_data"][0]), "no-store"
                elif "verse" in qs:  # /verse.json -> one day's verse, cached by the CDN for a year
                    data, cache = verse_json(qs), "public, max-age=3600, s-maxage=31536000, immutable"
                elif "history" in qs:  # /history.json -> the last 30 verses of the day
                    avail = available_versions()
                    ids = [b["id"] for b in avail]
                    v = qs.get("version", [""])[0]
                    data = history(v if v in ids else (ids[0] if ids else VERSIONS[0]))
                    cache = "public, max-age=600, s-maxage=21600" if data else "no-store"
                elif "themes" in qs:  # /themes.json -> photo styles, for the landing page swatches
                    data, cache = {"photos": list(PHOTOS), "groups": PHOTO_GROUPS, "personal": storage_enabled()}, "public, max-age=3600, s-maxage=3600"
                elif "stats" in qs:  # /stats.json -> usage by day, for /stats.html (LAMP_STATS_KEY guards it if set)
                    key = os.environ.get("LAMP_STATS_KEY")
                    if key and qs.get("key", [""])[0] != key:
                        return self._send(403, b'{"error": "add ?key="}', "application/json")
                    data, cache = stats(qs.get("days", ["30"])[0] if qs.get("days", [""])[0].isdigit() else 30), "no-store"
                elif "seen" in qs:  # /seen.json?id= -> when this saved link was last pulled, per screen
                    data, cache = seen(qs.get("id", [""])[0]), "no-store"
                elif "status" in qs:  # /status.json -> setup check, never cached
                    # ?health=1: just the quick health record, for /health.html (no API calls)
                    data, cache = (health() if "health" in qs else status(full="full" in qs)), "no-store"
                else:  # /versions.json -> list for the landing page picker
                    data = available_versions()
                    # don't let the CDN hold on to an empty list after a setup problem
                    cache = "public, max-age=3600, s-maxage=86400" if data else "no-store"
                body = json.dumps(data, indent=1 if "status" in qs else None).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", cache)
                self.end_headers()
                self.wfile.write(body)
                return
            png, ttl = build(qs)
            if isinstance(png, dict):  # spot=1: where the verse lands, for the photo editor
                return self._send(200, json.dumps(png).encode(), cache="public, max-age=0, s-maxage=300")
            count_static(qs, self.headers)
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg" if png[:2] == b"\xff\xd8" else "image/png")
            # CDN caches until local midnight, so the API is hit about once a day per variant
            self.send_header("Cache-Control", f"public, max-age=0, s-maxage={ttl}")
            self.end_headers()
            self.wfile.write(png)
        except Exception as e:  # noqa: BLE001
            print("lamp error:", repr(e))  # shows in Vercel logs; not exposed to visitors
            self.send_response(502)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b"Couldn't load today's verse. Try again in a minute.")
