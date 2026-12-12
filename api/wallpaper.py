"""
Lamp: verse-of-the-day lock screen wallpaper.

GET /verse.png (-> /api/wallpaper) returns a PNG sized for the phone, with today's verse.
Query params (all optional, invalid values fall back to defaults):
  w, h        image size in px (default 1206x2622, iPhone 18 Pro)
  tz          IANA timezone for "today" (default America/Chicago)
  version     YouVersion Bible id, must be in LAMP_VERSIONS (default: the first, 111 = NIV)

GET /versions.json (-> /api/wallpaper?versions=1) lists the translations offered.
  layout      classic | framed | bold | elegant | statement | sideways | lettered | orbit | keyword
  theme       plain: dark | light | sepia | night  (default dark)
              art:   dawn | alpine | starlight | ocean | aurora | linen | marble | haze  (scene changes daily)
  bg, fg      override colors, hex without '#', e.g. bg=1b1b1f&fg=f5efe6
  widgets     1 if you use Lock Screen widgets under the clock: moves the verse lower
  top         fraction of the screen to keep clear for the clock (default 0.30, 0.40 with widgets)
  text, ref   render this text instead (only when LAMP_ALLOW_TEXT=1, for local testing)

Env: YVP_APP_KEY (required, from https://platform.youversion.com),
     LAMP_VERSIONS (optional, comma-separated Bible ids), LAMP_ALLOW_TEXT (optional).
"""
import io
import json
import math
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler
from zoneinfo import ZoneInfo

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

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


BG_DIR = os.path.join(HERE, "..", "backgrounds")


def _art_haze(w, h, rng):
    """Your blue haze photo (backgrounds/haze.jpg). It's landscape, so a portrait-shaped slice is
    cut from it, a different slice each day, and scaled up. It's already soft-focus, so upscaling
    doesn't show; grain hides the JPEG blocks."""
    src = Image.open(os.path.join(BG_DIR, "haze.jpg")).convert("RGB")
    sw, sh = src.size
    cw = min(sw, int(sh * w / h))
    x = int(rng.uniform(0, sw - cw))
    img = src.crop((x, 0, x + cw, sh)).resize((w, h), Image.BICUBIC)
    img = img.filter(ImageFilter.GaussianBlur(w / 250))
    return _grain(img, 9), "#eef1fb", "#9aa6c4", True


ART["haze"] = _art_haze


# ---------------------------------------------------------------- layouts
# A layout turns (verse, reference) into a list of drawing operations inside a box. The renderer
# draws them twice when needed: once into a blurred mask for the readability glow, once for real.
# "accent" fills are painted with a two-color gradient (the brush-lettering look).

STOP = set("""a an the and or but nor of to in on for with by at from as into upon unto is are was were
be been am it its this that these those i you he she we they me him her us them my your his our
their thy thee thou ye not no so if then than when who whom which what will shall would should may
might can could do does did have has had let all also there here""".split())

KEYWORDS = {w: 3 for w in """love loved life peace strong strength courageous light lamp grace hope
faith joy eternal mighty salvation glory mercy rejoice shepherd refuge fortress wisdom kingdom truth
righteousness forgiven forgive delight praise holy blessed beloved faithful heaven savior saviour rock
comfort courage trust believe free freedom new rest""".split()}
KEYWORDS.update({w: 2 for w in """god lord jesus christ spirit father heart soul word path way door
seek find ask knock give gift grow world children prayer pray thanks thankful patient gentle kind
good fear""".split()})


def _bare(word):
    return re.sub(r"[^\w’']", "", word).lower()


def _emphasis(text):
    """Pick a short phrase to feature, e.g. 'eternal life' or 'Be strong'.
    Returns (before, phrase, after); phrase is '' if nothing suitable."""
    words = text.split()
    best, best_score = None, 0
    for i, wd in enumerate(words):
        sc = KEYWORDS.get(_bare(wd), 0)
        if sc > best_score:  # the earliest of the strongest words
            best, best_score = i, sc
    if best is None:
        cands = [(len(_bare(wd)), i) for i, wd in enumerate(words) if _bare(wd) not in STOP]
        if not cands:
            return text, "", ""
        best = max(cands)[1]
    start, end = best, best + 1
    if start > 0 and not re.search(r"[,.;:!?]$", words[start - 1]):
        prev = _bare(words[start - 1])
        if prev not in STOP or prev in {"my", "be", "your", "his", "our", "thy"}:
            start -= 1  # take the modifier too: "eternal life", "my strength", "Be strong"
    if (end < len(words) and KEYWORDS.get(_bare(words[end]), 0) >= 2
            and not re.search(r"[,.;:!?]$", words[end - 1])):
        end += 1  # and a keyword right after it: "eternal life", "holy spirit"
    phrase = words[start:end]
    phrase[-1] = re.sub(r"[,;:”’\"]+$", "", phrase[-1])  # keep . ? ! on the phrase, drop the rest
    phrase = [p.strip("“‘\"") for p in phrase]
    return " ".join(words[:start]), " ".join(phrase), " ".join(words[end:])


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
    before, phrase, after = _emphasis(text)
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
        frame_h = pad * 2 + lh * (len(top_lines) + len(bot_lines)) + (int(ps * 1.25) if ps else 0) - int(s * 1.3)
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
        y += int(ps * 1.2)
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
        if lines[0][1] == "sans" and len(lines) > 2:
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
    before, phrase, after = _emphasis(text)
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
        block_h = (lh * (len(top_lines) + len(bot_lines)) + int(ps * 1.25)
                   + int(s * 2.6) + ref_s)
        if block_h <= max_h:
            break
    ops, y = [], 0
    for line in top_lines:
        _text(ops, y, line, small, "main", tr)
        y += lh
    _text(ops, y, phrase, _font("display-italic", ps, "Regular"), "main")
    y += int(ps * 1.25)
    for line in bot_lines:
        _text(ops, y, line, small, "main", tr)
        y += lh
    y += int(s * 2.6) - ref_s
    _text(ops, y, ref.upper(), _font("ref", ref_s, "Medium"), "sub", ref_s * 0.3)
    return ops, block_h, s


def _keyword(text):
    """The single most important word, e.g. 'shepherd' from 'my shepherd'."""
    _, phrase, _ = _emphasis(text)
    words = [wd for wd in phrase.split() if _bare(wd) not in STOP] or phrase.split() or text.split()[:1]
    return re.sub(r"[^\w’']", "", words[-1])


def _lay_statement(dr, text, ref, w, box):
    """Huge bold serif, left-aligned and sitting low; the reference curves around the first line."""
    x0, y0, x1, y1 = box
    H = y1 - y0
    left, width = w * 0.08, w * 0.84
    for s in range(int(w * 0.21), 20, -2):
        f = _font("verse", s, "Bold")
        lines = _wrap_t(dr, text, f, width)
        lh = int(s * 1.02)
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
    _, phrase, _ = _emphasis(text)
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
        lines = _wrap_t(dr, text, vf, col_w)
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
    before, phrase, after = _emphasis(text)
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
    _, phrase, _ = _emphasis(text)
    phrase = (phrase or _keyword(text)).upper().rstrip(".,;:")
    x0, y0, x1, y1 = box
    H = y1 - y0
    for scale in [1.0, 0.9, 0.8, 0.7, 0.6, 0.5]:
        words = phrase.split()
        lines = [phrase] if len(words) < 3 else [" ".join(words[:len(words) // 2]), " ".join(words[len(words) // 2:])]
        ps = int(min(_fit(dr, l, "sans", "Black", w * 0.62, int(w * 0.16)) for l in lines) * scale)
        pf = _font("sans", ps, "Black")
        plh = int(ps * 1.05)
        rx = max(_tw(dr, l, pf) for l in lines) / 2 + ps * 1.1
        ry = plh * len(lines) / 2 + ps * 0.6
        ring = Image.new("L", (int(rx * 2) + 20, int(ry * 2) + 20), 0)
        ImageDraw.Draw(ring).ellipse([10, 10, rx * 2 + 10, ry * 2 + 10], outline=255, width=max(3, w // 350))
        ring = _rotate(ring, 16)
        vs = max(16, int(w * 0.038 * scale))
        vf = _font("verse", vs, "Regular")
        vlines = _wrap_t(dr, text, vf, w * 0.78)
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
    for s in range(int(w * 0.036), 12, -1):
        f = _font("display-italic", s, "Regular")
        lines = _wrap_t(dr, text.upper(), f, w * 0.8, s * 0.04)
        lh = int(s * 1.35)
        rs = max(14, int(s * 0.7))
        ks = _fit(dr, word, "verse", "Medium", w * 0.7, int(w * 0.24), 0.06)
        block = lh * len(lines) + int(s * 1.6) + rs + int(ks * 0.7) + int(ks * 1.0)
        if block <= H:
            break
    ops, y = [], 0
    for l in lines:
        _text(ops, y, l, f, "main", s * 0.04)
        y += lh
    y += int(s * 1.6) - lh + s
    _text(ops, y, ref.upper(), _font("display-italic", rs, "Regular"), "sub", rs * 0.12)
    y += rs + int(ks * 0.7)
    _text(ops, y, word, _font("verse", ks, "Medium"), "main", ks * 0.06)
    return ops, block, s


LAYOUTS = {"classic": _lay_classic, "framed": _lay_framed, "bold": _lay_bold, "elegant": _lay_elegant,
           "statement": _lay_statement, "sideways": _lay_sideways, "lettered": _lay_lettered,
           "orbit": _lay_orbit, "keyword": _lay_keyword}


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
        m = masks[op["fill"]]
        d = ImageDraw.Draw(m)
        k = op["k"]
        if k == "text":
            width = _tw(d, op["s"], op["font"], op["tr"])
            x = op["x"] if op["x"] is not None else w / 2 - width / 2
            if op["tr"]:
                for c in op["s"]:
                    d.text((x, oy + op["y"]), c, font=op["font"], fill=255, anchor="la")
                    x += d.textlength(c, font=op["font"]) + op["tr"]
            else:
                d.text((x, oy + op["y"]), op["s"], font=op["font"], fill=255, anchor="la")
        elif k == "tile":  # a pre-rendered (maybe rotated) grayscale image, placed by its top-left
            _paste_max(m, op["img"], op["x"], oy + op["y"])
        elif k == "line":
            y = oy + op["y"]
            d.line([(w / 2 - op["half"], y), (w / 2 + op["half"], y)], fill=255, width=op["width"])
        elif k == "poly":
            d.line([(x, oy + y) for x, y in op["pts"]], fill=255, width=op["width"], joint="curve")
        elif k == "rect":
            bx0, by0, bx1, by1 = op["box"]
            d.rectangle([bx0, oy + by0, bx1, oy + by1], outline=255, width=op["width"])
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


def render(text, ref, w=1206, h=2622, theme="dark", bg=None, fg=None, top=0.30, seed=0,
           layout="classic"):
    shadow = False
    if theme in ART:
        img, fg_c, muted, shadow = ART[theme](w, h, random.Random(f"{theme}-{seed}"))
        if fg:
            fg_c = muted = "#" + fg
    else:
        bg_c, fg_c, muted = THEMES.get(theme, THEMES["dark"])
        bg_c, fg_c = "#" + (bg or bg_c), "#" + (fg or fg_c)
        muted = "#" + muted if not fg else fg_c
        img = Image.new("RGB", (w, h), bg_c)

    on_light = sum(_hex(fg_c)) < 380  # dark text means a light background
    accent = ("#c2185b", "#e8590c") if on_light else ("#ff5fa2", "#ffa34d")

    margin = int(w * 0.11)
    box = (margin, int(h * top), w - margin, int(h * 0.86))  # clear of the clock and bottom buttons
    lay = LAYOUTS.get(layout, _lay_classic)
    ops, block_h, size = lay(ImageDraw.Draw(img), text, ref, w, box)
    oy = box[1] + max(0, (box[3] - box[1] - block_h) // 2)

    masks = {k: Image.new("L", (w, h), 0) for k in ("main", "sub", "accent")}
    _draw_ops(masks, ops, oy)
    if shadow:  # soft dark halo so light text stays readable over busy art
        union = ImageChops.lighter(ImageChops.lighter(masks["main"], masks["sub"]), masks["accent"])
        halo = union.filter(ImageFilter.GaussianBlur(max(size, 20) * 0.28)).point(lambda v: int(v * 0.42))
        img.paste(Image.new("RGB", (w, h), "#000000"), (0, 0), halo)
    img.paste(Image.new("RGB", (w, h), fg_c), (0, 0), masks["main"])
    img.paste(Image.new("RGB", (w, h), muted), (0, 0), masks["sub"])
    if masks["accent"].getbbox():
        img.paste(_hgradient(w, h, *accent), (0, 0), masks["accent"])

    buf = io.BytesIO()
    if theme in ART:  # grainy art compresses badly as PNG (~3 MB); JPEG keeps it ~0.25 MB
        img.save(buf, "JPEG", quality=90, optimize=True, progressive=True)
    else:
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
        theme=q.get("theme", "dark"), seed=now.date().toordinal(),
        layout=q.get("layout", "classic"),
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
