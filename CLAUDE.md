# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Lamp: a free Lock Screen / desktop wallpaper (iPhone first; Android, iPad and Mac supported) showing the
YouVersion verse of the day, refreshed each morning by an iOS Shortcut automation. Live at
lamp.christiannewton.com; Vercel deploys every push to `main`. The README is the user-facing reference
for URL parameters, env vars, the Shortcut's exact actions and setup; keep it in sync with behavior changes.

## Commands

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt   # Pillow, numpy
.venv/bin/python dev.py                                              # http://localhost:8000
```

- `dev.py` serves `public/`, mirrors the `vercel.json` rewrites (including `/w/<id>/<WxH>[/home]`), and with
  no `YVP_APP_KEY` fakes the YouVersion API (NIV, CSB, KJV sample data). `LAMP_FAKE_UNLICENSED=111`
  simulates an unlicensed NIV, `LAMP_FAKE_429=1` simulates a rate limit. Personal links save to
  `.lamp-store.json` instead of Redis. **When `vercel.json` gets a new rewrite, add it to `dev.py` too.**
- There is no test suite or linter. Changes are checked by rendering directly:
  ```bash
  .venv/bin/python -c "import sys; sys.path.insert(0,'api'); import wallpaper as W; \
    open('/tmp/x.png','wb').write(W.render('Jesus wept.','John 11:35', theme='peaks', layout='quiet', extras=['month']))"
  ```
  After touching layouts or the render pipeline, sweep every `W.LAYOUTS` × short/medium/long verse ×
  calendar extras × sizes `(1206,2622)` phone, `(2752,2752)` iPad, `(3024,1964)` Mac, and look at a contact
  sheet, not just "no exceptions".

## Architecture

Two deployables: a static page and one Python serverless function.

- **`api/wallpaper.py`** (one large module, `class handler` at the bottom) answers every dynamic route via
  query flags that `vercel.json` rewrites map onto: `/verse.png`, `/home.png`, `/versions.json`,
  `/status.json`, `/themes.json`, `/history.json`, `/verse.json`, `/today.json`, `/w/<id>…`, `/save`, `/photo`, `/qr.png`, `/stats.json`, `/seen.json` (setup check: `count_pull` records each screen's last fetch),
  `/warm` (daily cron). `fonts/` and `backgrounds/` are bundled via `includeFiles`.
- **`public/index.html`**: the home page: today's verse full screen in a random photo and layout, a day back at a
  time (up to 30), as Surprise me draws it (the builder's default), with "Build my own" into the builder; a
  translation picker, the verses around it (`/verse.json?context=4`), Save this picture, and "Use this look" (POSTs
  `/save` for this device's `lampId`). Apply now sends the link plus ` apply`: Shortcut v3+ opens `/?applying=1` first, and the page ticks off the Lock Screen then Home Screen from `/seen.json`; older copies come back via x-callback-url (`?updated=1`). It forwards `?edit=`, `?look=` and `?theme=` links to `/create`.
- **`public/create.html`** (served at `/create` and `/update`): the builder, the whole site in one file (inline CSS/JS, no build step). It builds wallpaper
  links with `link()`, autosaves settings to a personal `/w/<id>`, and shows per-device setup steps.
  `public/history.html` is the past-verses album; `public/link.html` (footer link) builds fixed dashboard links from a pasted one; `public/health.html` reads `/status.json?health=1` (`_health_note` records); `public/stats.html` reads `/stats.json` (`count_pull`/`count_static` tally per day; `links_for` adds `via=w` so saved links aren't counted twice); `public/shortcut.json` holds the Shortcut's iCloud link and
  version number (bump both when shipping a new Shortcut, see README).

### Verse fetching and caching
YouVersion is rate-limited, so each day's verse is fetched once and shared: `/verse.json?date=&version=` is
CDN-cached for a year and every render reads through it (`_host()`; no CDN locally). A shared Redis cache
(`_shared`) and a shared 429 cooldown (`_cooldown`, `_cool_shared`) stop instances from hammering the API;
while cooling down, `FALLBACK_VERSES` (NIV wording) are drawn and cached briefly. Translations are matched
by abbreviation against what the key is licensed for (`resolve`, `available_versions`).

### Personal links
`SETTINGS` is the whitelist/validator for saved options and `LINK_ORDER` the canonical query order; a new
URL option must be added to both, plus `link()` in `create.html`. `/w/<id>` redirects to the CDN-cached
`/verse.png` for those settings; `personal(wid, what, base, size)` overrides `w`/`h` for `/w/<id>/<WxH>` (iPad/Mac).
Saved `ical` links (up to 4, a color each via `_cal_colors`) draw a 3-day hour grid beside the verse on Mac sizes, and today's list in the band on phones with `calphone` (`agenda=<id>`, looked up
server-side; `fetch_ics`/`agenda_events`/`_agenda`). Storage is Upstash Redis REST (`UPSTASH_REDIS_REST_*`, set by hand, else the integration's `KV_REST_API_*`), else `LAMP_STORE_FILE`.
The database is shared with other services (`<service>:<kind>:<id>`, table in the README). `_redis`/`_redis_pipe` add
`lamp:` to every key, so callers write the short name (`w:<id>`); never send a key around them. `migrate_keys` (run by
`/warm`) and `_adopt` move keys from before the prefix, and can be deleted once `/warm` answers `"done": true`.

### Render pipeline (`render()`)
1. Background: plain theme, a photo style (`PHOTOS`), an uploaded photo, or legacy drawn `ART`/`SEASONAL`.
   Every image in `backgrounds/` or `backgrounds/<group>/` automatically becomes a style named after its file
   (names must be unique across folders; the folder is its group in the site's "All styles" grid). Credit each
   one in `backgrounds/CREDITS.md`.
2. Accent color: `_accent_for` derives it from the photo; plain styles rotate `ACCENTS_DARK`/`ACCENTS_LIGHT` daily.
3. Layout: each `_lay_*(dr, text, ref, w, box)` in `LAYOUTS` returns `(ops, block_h, size)`: a list of draw ops
   (`text`, `tile`, `rule`, `dot`, `bar`, `arc`, `sparkle`…) with y relative to the block, each filling one
   of three masks: `main`, `sub`, `accent` (accent is painted with a gradient). `_draw_ops` rasterizes them.
   Layouts must fit `box`; shrink rather than overflow.
4. Calendar band (`_band`, the `cal` extras plus note/series; it spans the verse's measure, and a month calendar with other extras sits left with the rest in a column beside it): built separately, then `_place_band` puts it a
   fixed gap under the verse's measured ink and centers the pair (Quiet stays low). Layouts in `LEFT_LAYOUTS`
   get a left-aligned band.
5. Wide or square canvases (`w > h*0.62`) draw in a phone-shaped column, then paste it at `dx`; on a Mac
   (`w > h*1.2`) `place` = left/center/right, or `auto` picks the calmest side (`_calm_spot`).
6. `random` theme/layout use `_daily()`: a shuffled deck per cycle that never repeats yesterday; Surprise me's photos
   are kept in season (`in_season`, `SEASON_ONLY`, flipped for southern time zones). An uploaded photo moves the verse
   to its calmest stretch (`_calm_shift`). Its look (crop focus/zoom, a `PHOTO_FILTERS` filter, an optional Home Screen crop) rides in the
   `photo` param (`_photo_spec`); `homephoto` puts one on the Home Screen only. The site's editor (`editPhoto` in `create.html`) mirrors `_art_photo`'s crop math and the filters as SVG/CSS.

### Page conventions (`create.html`)
`BASIC_THEMES`/`BASIC_LAYOUTS` are what the main rows show; `RETIRED` hides legacy drawn styles from pickers
(old links still render). `device()`/`otherDevice()` distinguish phone vs iPad/Mac; the saved wallpaper keeps
the phone size (`phoneSize`) and other devices use `/w/<id>/<WxH>`. `IDEAS` is the "Start from an idea" gallery. "Share my look" builds `/?look=1&…` from `LOOK_KEYS` only (never photos, notes,
calendars, own verses); opened by someone with a saved wallpaper it applies over theirs. Undo steps live only while the page is open.
An `?edit=` link never ties two devices together by itself: `askLink` offers sharing or a copy (`ownCopy`), except from the
Home Screen icon (`standalone`), which carries its own phone's id.

## Project rules

- Never commit secrets: the YouVersion key lives only in Vercel's `YVP_APP_KEY`.
- Commit and push only when asked.
- Photo and art styles must be real photographs or human-made art with a free license (Unsplash License,
  excluding Unsplash+; museum CC0/public domain). No AI-generated or computer-drawn backgrounds.
- No Awake AZ branding or logos (the `awakeaz` plan is verses only). Don't use YouVersion's name or logo
  beyond the attribution already in the footer.
- Keep it simple, free, no ads, no accounts. iPhone first; Android must keep working.
- Downloads (assets, packages) need the user's OK first.
