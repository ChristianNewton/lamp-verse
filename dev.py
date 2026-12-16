"""
Local preview: python dev.py  ->  http://localhost:8000

Serves public/ and /verse.png. Uses the live YouVersion API if YVP_APP_KEY is set,
otherwise a sample verse. Set VERSE_FONT / REF_FONT to try fonts without copying them in.
"""
import json
import os
import sys
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "api"))
import wallpaper  # noqa: E402

# Personal links (/w/<id>) save to a local JSON file here instead of Redis.
if not wallpaper._redis_conf():
    os.environ.setdefault("LAMP_STORE_FILE", os.path.join(ROOT, ".lamp-store.json"))

if not os.environ.get("YVP_APP_KEY"):
    print("YVP_APP_KEY not set: using a fake API with sample data (set LAMP_FAKE_UNLICENSED=111 to simulate an unlicensed NIV)")
    SAMPLE = {
        "111":  ("NIV", "New International Version", "Your word is a lamp for my feet, a light on my path."),
        "1713": ("CSB", "Christian Standard Bible", "Your word is a lamp for my feet and a light on my path."),
        "1":    ("KJV", "King James Version", "Thy word is a lamp unto my feet, and a light unto my path."),
    }
    calls = {"n": 0}

    def fake_get(path, params=None):
        calls["n"] += 1
        if os.environ.get("LAMP_FAKE_429"):  # simulate YouVersion's rate limit
            wallpaper._cooldown.update(until=wallpaper.time.time() + 120, why="HTTP 429 (simulated)")
            raise RuntimeError("HTTP 429 from " + path + ": Rate limit exceeded.")
        print(f"  fake API call #{calls['n']}: {path}")
        parts = path.strip("/").split("/")
        if parts == ["bibles"]:  # licensed list, used to match NIV/CSB/KJV by name
            off = os.environ.get("LAMP_FAKE_UNLICENSED", "").split(",")
            return {"data": [{"id": int(i), "abbreviation": a, "title": t} for i, (a, t, _) in SAMPLE.items() if i not in off]}
        if parts[0] == "verse-of-the-days":
            return {"day": int(parts[1]), "passage_id": "PSA.119.105"}
        if parts[1] not in SAMPLE or parts[1] in os.environ.get("LAMP_FAKE_UNLICENSED", "").split(","):
            raise RuntimeError("403 not licensed")
        abbr, title, text = SAMPLE[parts[1]]
        if len(parts) == 2:
            return {"id": int(parts[1]), "abbreviation": abbr, "title": title}
        return {"id": parts[3], "content": text, "reference": "Psalm 119:105"}

    wallpaper._get = fake_get


class Dev(SimpleHTTPRequestHandler):
    _send = wallpaper.handler._send

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=os.path.join(ROOT, "public"), **kw)

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path in ("/save", "/photo"):
            return wallpaper.handler.do_POST(self)
        self.send_error(404)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        parts = u.path.split("/")
        if len(parts) >= 3 and parts[1] == "w":  # same rewrites as vercel.json
            wid, rest, size = parts[2], parts[3:], ""
            if rest and rest[0] != "home":  # /w/<id>/<WxH>[/home]: sized for another device
                size, rest = rest[0], rest[1:]
            what = rest[0] if rest else ""
            if wid.endswith(".json"):
                wid, what = wid[:-5], "json"
            self.path = "/api/wallpaper?" + urllib.parse.urlencode({"wid": wid, "what": what, "size": size})
            return wallpaper.handler.do_GET(self)
        if u.path == "/update":  # same rewrite as vercel.json: the builder, opened at the update steps
            self.path = "/create.html"
        if u.path == "/create":  # same rewrite as vercel.json: the builder (the home page is today's verse)
            self.path = "/create.html"
        if u.path == "/photo":  # same rewrite as vercel.json (GET: the photo itself, for the editor)
            self.path = "/api/wallpaper?upload=1&" + u.query
            return wallpaper.handler.do_GET(self)
        if u.path == "/qr.png":
            self.path = "/api/wallpaper?qr=1&" + u.query
            return wallpaper.handler.do_GET(self)
        if u.path == "/status.json":  # same rewrite as vercel.json
            self.path = "/api/wallpaper?status=1&" + u.query
            return wallpaper.handler.do_GET(self)
        if u.path == "/seen.json":  # same rewrite as vercel.json
            self.path = "/api/wallpaper?seen=1&" + u.query
            return wallpaper.handler.do_GET(self)
        if u.path == "/stats.json":  # same rewrite as vercel.json
            self.path = "/api/wallpaper?stats=1&" + u.query
            return wallpaper.handler.do_GET(self)
        if u.path == "/today.json":  # same rewrite as vercel.json
            self.path = "/api/wallpaper?today=1&" + u.query
            return wallpaper.handler.do_GET(self)
        if u.path == "/verse.json":
            try:
                body = json.dumps(wallpaper.verse_json(urllib.parse.parse_qs(u.query))).encode()
                self.send_response(200)
            except Exception as e:  # noqa: BLE001
                body = repr(e).encode()
                self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        elif u.path in ("/versions.json", "/themes.json", "/history.json"):
            data = (wallpaper.available_versions() if u.path == "/versions.json" else
                    wallpaper.history((wallpaper.available_versions() or [{"id": "111"}])[0]["id"]) if u.path == "/history.json" else
                    {"photos": list(wallpaper.PHOTOS), "groups": wallpaper.PHOTO_GROUPS, "personal": wallpaper.storage_enabled()})
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        elif u.path in ("/verse.png", "/api/wallpaper"):
            png, _ = wallpaper.build(urllib.parse.parse_qs(u.query))
            if isinstance(png, dict):  # spot=1, as in wallpaper.handler
                png = json.dumps(png).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                return self.wfile.write(png)
            wallpaper.count_static(urllib.parse.parse_qs(u.query), self.headers)
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg" if png[:2] == b"\xff\xd8" else "image/png")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(png)
        else:
            super().do_GET()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    print(f"Lamp on http://localhost:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Dev).serve_forever()
