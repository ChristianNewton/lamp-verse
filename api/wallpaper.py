"""
Lamp: verse-of-the-day lock screen wallpaper.

GET /verse.png (-> /api/wallpaper) returns a PNG sized for the phone, with today's verse.
Query params (all optional, invalid values fall back to defaults):
  w, h        image size in px (default 1206x2622, iPhone 18 Pro)
  tz          IANA timezone for "today" (default America/Chicago)
  version     YouVersion Bible id, must be in LAMP_VERSIONS (default: the first, 111 = NIV)

GET /versions.json (-> /api/wallpaper?versions=1) lists the translations offered.
  theme       dark | light | sepia | night  (default dark)
  bg, fg      override colors, hex without '#', e.g. bg=1b1b1f&fg=f5efe6
  widgets     1 if you use Lock Screen widgets under the clock: moves the verse lower
  top         fraction of the screen to keep clear for the clock (default 0.30, 0.40 with widgets)
  text, ref   render this text instead (only when LAMP_ALLOW_TEXT=1, for local testing)

Env: YVP_APP_KEY (required, from https://platform.youversion.com),
     LAMP_VERSIONS (optional, comma-separated Bible ids), LAMP_ALLOW_TEXT (optional).
"""
import io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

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

def _get(path, params=None):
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


def status():
    """Setup check for /status.json. Says what's wrong without revealing the key."""
    key = os.environ.get("YVP_APP_KEY", "")
    out = {"key_set": bool(key.strip()), "key_length": len(key.strip()),
           "key_has_spaces_or_quotes": key != key.strip() or any(c in key for c in "\"' "),
           "versions": {}}
    for v in VERSIONS:
        b = bible(v)
        out["versions"][v] = f"ok: {b['abbreviation'] or b['title']}" if b else _failed_why.get(v, "unavailable")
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
        want = ("christian standard", "king james", "new international version")
        catalog = english_bibles(all_available=True)
        out["catalog_size"] = len(catalog)
        out["catalog_matches"] = [short(b) for b in catalog
                                  if any(w in b["title"].lower() for w in want)
                                  or b["abbreviation"].upper().startswith(("CSB", "HCSB", "KJV", "NIV"))]
    except Exception as e:  # noqa: BLE001
        out["catalog_matches"] = str(e)[:300]
    out["serving"] = [short(b) for b in available_versions()]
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
    out, token = [], None
    for _ in range(20):  # pagination guard
        params = {"language_ranges[]": "en", "page_size": 99}
        if all_available:
            params["all_available"] = "true"
        if token:
            params["page_token"] = token
        page = _get("/bibles", params)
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


def available_versions():
    """The configured versions this key can actually use, in configured order. If none of them
    work (e.g. licenses not accepted yet), fall back to the English Bibles the key is licensed for,
    so the site keeps working."""
    found = [b for b in (bible(v) for v in VERSIONS) if b]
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


def _font(name, size, weight=None):
    """name: 'verse' or 'ref'. Both use fonts/verse.ttf (Lora, variable weight) unless overridden
    with VERSE_FONT / REF_FONT. weight: a named instance like 'Regular' or 'Medium'."""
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


def render(text, ref, w=1206, h=2622, theme="dark", bg=None, fg=None, top=0.30):
    bg_c, fg_c, muted = THEMES.get(theme, THEMES["dark"])
    bg_c, fg_c = "#" + (bg or bg_c), "#" + (fg or fg_c)
    muted = "#" + muted if not fg else fg_c

    img = Image.new("RGB", (w, h), bg_c)
    d = ImageDraw.Draw(img)

    margin = int(w * 0.11)
    max_w = w - 2 * margin
    area_top, area_bot = int(h * top), int(h * 0.86)   # keep clear of clock & flashlight/camera
    max_h = area_bot - area_top

    size = int(w * 0.072)
    while True:
        body = _font("verse", size, "Regular")
        lines = _wrap(d, text, body, max_w)
        lh = int(size * 1.45)
        ref_size = max(int(size * 0.5), 22)
        gap = int(size * 1.1)
        block_h = lh * len(lines) + 2 * gap + ref_size
        if block_h <= max_h or size <= 26:
            break
        size -= 2

    refont = _font("ref", ref_size, "Medium")
    y = area_top + (max_h - block_h) // 2
    for line in lines:
        d.text((w / 2, y), line, font=body, fill=fg_c, anchor="ma")
        y += lh
    y += gap - int(size * 0.35)
    # short rule, then the reference in spaced capitals
    d.line([(w / 2 - w * 0.035, y), (w / 2 + w * 0.035, y)], fill=muted, width=max(2, w // 450))
    y += gap - int(size * 0.2)
    _tracked(d, (w / 2, y), ref.upper(), refont, muted, tracking=ref_size * 0.14)

    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------- handler

HEX = re.compile(r"^[0-9a-fA-F]{6}$")
# Bible ids offered, in picker order. The first is the default. Ids your key isn't licensed
# for are dropped automatically. NIV, CSB, KJV.
DEFAULT_VERSIONS = "111,1713,1"
VERSIONS = [v.strip() for v in os.environ.get("LAMP_VERSIONS", DEFAULT_VERSIONS).split(",") if v.strip()]
_cache = {}  # (day, version) -> (text, ref); survives while the function stays warm


def _verse(day, version):
    if (day, version) not in _cache:
        for k in [k for k in _cache if k[0] != day]:
            del _cache[k]
        _cache[(day, version)] = verse_of_the_day(day, version)
    return _cache[(day, version)]


def _num(v, default, lo, hi, cast=int):
    try:
        return max(lo, min(hi, cast(v)))
    except (TypeError, ValueError):
        return default


def build(qs):
    q = {k: v[0] for k, v in qs.items()}
    try:
        tz = ZoneInfo(q.get("tz", "America/Chicago"))
    except Exception:  # noqa: BLE001  bad/unknown timezone -> default
        tz = ZoneInfo("America/Chicago")
    now = datetime.now(tz)

    # Custom text is for local testing only, so nobody can put their own words on your domain.
    if "text" in q and os.environ.get("LAMP_ALLOW_TEXT") == "1":
        text, ref = q["text"][:600], q.get("ref", "")[:60]
    else:
        day = now.timetuple().tm_yday
        avail = available_versions()
        ids = [b["id"] for b in avail]
        version = q.get("version", ids[0] if ids else VERSIONS[0])
        if version not in ids:
            version = ids[0] if ids else VERSIONS[0]
        try:
            text, ref = _verse(day, version)
        except Exception as e:  # noqa: BLE001  e.g. passage missing in that translation
            avail = available_versions()
            fallback = avail[0]["id"] if avail else version
            if fallback == version:
                raise
            print(f"lamp: {version} failed, falling back to {fallback}:", repr(e))
            text, ref = _verse(day, fallback)

    png = render(
        text, ref,
        w=_num(q.get("w"), 1206, 600, 1600), h=_num(q.get("h"), 2622, 1000, 3000),
        theme=q.get("theme", "dark"),
        bg=q.get("bg") if HEX.match(q.get("bg", "")) else None,
        fg=q.get("fg") if HEX.match(q.get("fg", "")) else None,
        # widgets=1 pushes the verse down below the row of Lock Screen widgets under the clock
        top=_num(q.get("top"), 0.40 if q.get("widgets") == "1" else 0.30, 0.1, 0.55, float),
    )
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
    return png, int((midnight - now).total_seconds())


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "versions" in qs or "status" in qs:
                if "status" in qs:  # /status.json -> setup check, never cached
                    data, cache = status(), "no-store"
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
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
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
