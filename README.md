# Lamp

> "Your word is a lamp to my feet and a light to my path." (Psalm 119:105)

A free iPhone lock screen that shows the verse of the day and updates every morning.
Live at **https://lamp.christiannewton.com**

The landing page builds a personal link like

```
https://lamp.christiannewton.com/verse.png?theme=dark&tz=America/Chicago&w=1206&h=2622
```

and an iOS Shortcut automation fetches it every morning and sets it as the lock screen.

## How it works
- `public/index.html`: the landing page (pick iPhone, timezone and style; copy the link; Shortcut steps).
- `api/wallpaper.py`: a Vercel Python function. It gets today's verse from the
  [YouVersion Platform API](https://developers.youversion.com) (`/v1/verse-of-the-days/{day}`, then
  `/v1/bibles/{id}/passages/{passage}`) and draws the PNG with Pillow.
- `/verse.png` is rewritten to the function (`vercel.json`); `/versions.json` lists the translations
  offered, which feeds the landing page's picker.

### Caching
YouVersion is not called on every request:
1. **CDN:** each unique link (theme + size + timezone + translation) is cached on Vercel's edge until that
   timezone's midnight. Repeat requests for the same link never reach the function.
2. **In memory:** while a function instance is warm it keeps today's verse reference (shared by all
   translations), the text per translation, and each translation's metadata. A new variant is just a
   fresh image drawn from memory.

So a cold start costs about two API calls per translation, and after that almost nothing. Nothing is
stored on disk or in a database. A translation whose lookup fails is retried after 10 minutes.

## URL options
| param | default | notes |
|---|---|---|
| `layout` | `classic` | `classic`, `framed` (spaced capitals in a gradient frame, key phrase in brush lettering), `bold` (stacked lines that fill the width), `elegant` (key phrase in large italic), `statement` (huge left-aligned serif, reference curved around it), `sideways` (key phrase running up the left edge), `lettered` (key phrase in slanted brush script with a swash), `orbit` (key phrase inside a tilted ring with sparkles), `keyword` (verse small, one word huge beneath) |
| `theme` | `dark` | plain: `dark`, `light`, `sepia`, `night`. Art (redrawn daily, served as JPEG): `dawn`, `alpine`, `starlight`, `ocean`, `aurora`, `linen`, `marble`, `haze` (uses the photo in `backgrounds/haze.jpg`, a different slice each day) |
| `widgets` | | `1` if you use Lock Screen widgets: moves the verse below them |
| `bg`, `fg` | | custom colors, 6-digit hex without `#` |
| `w`, `h` | `1206`, `2622` | clamped to 600–1600 × 1000–3000 |
| `tz` | `America/Chicago` | IANA timezone; invalid values fall back to the default |
| `version` | first available | must be in `LAMP_VERSIONS` and usable by your key; otherwise the default is used |
| `top` | `0.30` (`0.40` with widgets) | share of the screen kept clear for the clock (0.1–0.5) |

## Setup

### 1. YouVersion key
Create an app at https://platform.youversion.com, copy the app key, and accept the licenses for the
translations you want to offer.

### Translations
By default Lamp offers these, in this order (the first is the default), and **hides any your key can't use**:

| id | translation |
|---|---|
| 111 | New International Version (NIV), default |
| 1713 | Christian Standard Bible (CSB) |
| 1 | King James Version (KJV) |

If NIV isn't licensed to your key, the next available translation becomes the default. If none of the
configured ones work, Lamp falls back to the English Bibles your key *is* licensed for, so the site keeps
working. `/status.json` lists those (`licensed_english`) and the catalog ids for NIV, CSB, KJV and others
(`catalog_matches`). The API's ids don't always match bible.com's.

These ids are bible.com's. Confirm them against your key with
`curl --get -H "X-YVP-App-Key: $YVP_APP_KEY" --data-urlencode 'language_ranges[]=en' https://api.youversion.com/v1/bibles`,
and set `LAMP_VERSIONS` (e.g. `111,1713,1`) to change the list or order. The wallpaper shows the
abbreviation after the reference, and the page footer shows the selected translation's copyright line.
NIV (Biblica) and CSB (Holman) have their own attribution rules, so check each license.

### 2. Fonts
Included in `fonts/`, all from Google Fonts under the SIL Open Font License (licenses alongside):
Lora (`verse.ttf`), Montserrat (`sans.ttf`), Kaushan Script (`brush.ttf`),
Playfair Display Italic (`display-italic.ttf`) and Bebas Neue (`condensed.ttf`).

### 3. Deploy on Vercel
1. Import this repo at https://vercel.com/new (framework preset: **Other**).
2. Settings → Environment Variables: add `YVP_APP_KEY`.
3. Settings → Domains: add `lamp.christiannewton.com`, then add the DNS record Vercel shows
   (a `CNAME` for `lamp` pointing to Vercel's target) wherever christiannewton.com's DNS is managed.

Every push to `main` redeploys.

**Check the setup:** open `/status.json` on your site. It shows whether the key is set (never the key
itself), what YouVersion says for each translation, and today's verse-of-the-day lookup. An
`Invalid ApiKey` error means the key is wrong or was pasted with extra characters. After changing an
environment variable, redeploy so it takes effect.

| env var | required | |
|---|---|---|
| `YVP_APP_KEY` | yes | YouVersion app key |
| `LAMP_VERSIONS` | no | comma-separated Bible ids; default is the list above |
| `LAMP_ALLOW_TEXT` | no | `1` enables `?text=&ref=` for testing. Leave it off in production |

### 4. Shareable Shortcut (optional)
Build the automation once on your iPhone, share it with **Copy iCloud Link**, and paste the link into
`SHORTCUT_URL` at the bottom of `public/index.html` to show a "Get the Lamp Shortcut" button.

## Run locally
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python dev.py          # http://localhost:8000
```
With no `YVP_APP_KEY` set it uses a fake API with sample data (NIV, CSB and KJV; set `LAMP_FAKE_UNLICENSED=111` to see the fallback) and prints each call it would make. `export YVP_APP_KEY=...` to use the live API.

## Credits
Verse of the Day from YouVersion. Scripture text from the translation each visitor selects.
Not affiliated with YouVersion.
