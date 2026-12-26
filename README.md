# Lamp

> "Your word is a lamp to my feet and a light to my path." (Psalm 119:105)

A free iPhone lock screen that shows the verse of the day and updates every morning.
Live at **https://lamp.christiannewton.com**

The landing page builds a personal link like

```
https://lamp.christiannewton.com/verse.png?theme=dark&tz=America/Phoenix&w=1206&h=2622
```

and an iOS Shortcut automation fetches it every morning and sets it as the lock screen.

## How it works
- `public/index.html`: the home page: today's verse as Surprise me draws it, earlier days, Another look, a translation
  picker, the verses around it (tap the picture), Save this picture, and Build my own. On a device with a saved
  wallpaper, Use this look puts the photo and layout on it (Undo, and Apply now on iPhone).
- Apply now runs the Shortcut with the link plus ` apply`. Shortcut version 3 opens `/?applying=1` first and the
  page shows the Lock Screen, then the Home Screen, being set. Until a phone has done that once, Apply now uses
  `shortcuts://x-callback-url/run-shortcut` with `x-success`/`x-error` back to the page (`?updated=1` / `0`).
- `public/create.html` (`/create`): the builder (pick a device, timezone and style; copy the link; Shortcut steps). Old `/?edit=` links forward here.
- `api/wallpaper.py`: a Vercel Python function. It gets today's verse from the
  [YouVersion Platform API](https://developers.youversion.com) (`/v1/verse-of-the-days/{day}`, then
  `/v1/bibles/{id}/passages/{passage}`) and draws the PNG with Pillow.
- `/verse.png` is rewritten to the function (`vercel.json`); `/versions.json` lists the translations
  offered, which feeds the landing page's picker.

### Caching
YouVersion is asked for each day's verse **once** (per translation, per Vercel region), with no database:
1. **The day's verse, cached for a year:** `/verse.json?date=…&version=…` returns one day's text and
   reference, and Vercel's CDN keeps it for a year (a day's verse never changes). Every wallpaper, on any
   server instance, reads the verse from there; only the first request of the day reaches YouVersion. The
   translation list (`/versions.json`) is read the same way. Past verses use the same per-day copies.
2. **Images:** each unique link is cached on the CDN until that time zone's midnight, so repeat requests
   never reach the function.
3. **In memory:** a warm instance also keeps what it has already looked up.

If YouVersion rate-limits Lamp (HTTP 429), it stops calling for the time YouVersion asks (two minutes by
default) and draws a well-known NIV verse instead (within Biblica's free-use allowance), cached for only five minutes. `/status.json` shows
`rate_limited` while that's happening. `/verse.json` only answers for dates within about a month and for
offered translations, and errors are never cached. Locally there's no CDN, so the dev server calls
YouVersion directly (set `LAMP_HOST=http://127.0.0.1:8000` to exercise the CDN path).

## URL options
| param | default | notes |
|---|---|---|
| `layout` | `classic` | `classic`, `framed` (spaced capitals in a gradient frame, key phrase in brush lettering), `bold` (stacked lines that fill the width), `elegant` (key phrase in large italic), `statement` (huge left-aligned serif, reference curved around it), `sideways` (key phrase running up the left edge), `lettered` (key phrase in slanted brush script with a swash), `orbit` (key phrase inside a tilted ring with sparkles), `keyword` (verse small, one word huge beneath), `quiet` (small, left-aligned, low), `editorial` (reference over a short rule, verse in a larger left-aligned serif), `collage` (every line a different size and typeface, small linking words turned sideways, key phrase huge), `context` (the verses before and after shown faint, today's verse bright with verse numbers, key phrase highlighted like a marker; not part of `random`), `random` (a different one each day, never the same two days running) |
| `font` | serif (Lora) | `sans` (Montserrat) or `italic` (Playfair Display Italic) |
| `textsize` | normal | `small` or `large` (large grows the verse only as far as it still fits) |
| `theme` | `dark` | plain: `dark`, `light`, `sepia`, `night`. Art (redrawn daily, served as JPEG): `dawn`, `alpine`, `starlight`, `ocean`, `aurora`, `linen`, `marble`. Seasonal: `advent` (a candle is lit each Sunday), `christmas`, `lent`, `easter`. Photos (the styles the site offers): every image in `backgrounds/` or one of its group folders (`backgrounds/water/lake.jpg`) becomes a style named after its file (e.g. `ridges`, `curve`), so file names must be unique; the folder is the section it shows under in the site's "All styles" grid; drop in more to add styles, and credit them in `backgrounds/CREDITS.md`. The drawn art styles still work for old links but the site no longer offers them. `random`: plain and photo styles in a shuffled order, one a day, never the same two days running. The accent color (key phrases in Framed, Sideways, Orbit, Collage…) comes from the photo's own colors; plain styles rotate through five accents by day |
| `widgets` | | `1` if you use Lock Screen widgets: moves the verse below them |
| `bg`, `fg`, `accent` | | custom background (plain styles), text and highlight colors, 6-digit hex without `#`. `bg=none`: a transparent PNG, just the verse and extras (light text unless `fg` is set), for dashboards |
| `season` | | `1`: use the church season's style during Advent, Christmas, Lent and Easter |
| `period` | | `week`: the same verse and art Sunday through Saturday, for memorizing |
| `plan` | | `psalms`, `proverbs`, `promises` or `jesus`: one verse a day from a built-in list instead of YouVersion's pick. `awakeaz`: key verses from each weekend of the [Awake AZ](https://awakeaz.church) series (Jan 3 – Feb 6, 2027) with a *Week 2 · Repentance* line, then back to the verse of the day |
| `verses` | | your own list, e.g. `John 3:16; Phil 4:13-14` (one a day, looping; unreadable entries are skipped) |
| `screen` | | `home`: a matching Home Screen wallpaper, the background only, softened. Also at `/home.png` |
| `agenda`, `ah` | | set by a saved wallpaper (`/w/<id>`) that has iCal links: on a Mac-shaped image, the next three days, hour by hour, beside the verse (which moves left, or right with `place=right`); on a phone or iPad (when it has `calphone=1`), today's events under the verse. `agenda` is the saved wallpaper's id; the iCal link itself stays in the saved settings and never appears in a picture's link. `ah` changes when the iCal link does. These pictures are cached 15 minutes, not until midnight |
| `fill` | | `1`: on a Mac-shaped image (wider than tall) fills the desktop with the passage around today's verse (up to 12 verses each side) in three columns, today's verse lit, in place of the layout. Phone and iPad sizes keep `layout`. The site offers it as the Mac-only **Full page** layout |
| `homepassage` | | `1`: the Home Screen (`screen=home`) also shows today's verse in its top rows, drawn in the layout's own style over a photo that stays sharp there and softens where the apps begin. With `layout=context`, the verse is large with the scripture around it small and faint. Off by default (just the softened background) |
| `homerows` | `3` | `2`: the Home Screen verse fits in two rows of apps instead of three |
| `homepos` | `top` | `middle` or `bottom` (just above the dock): which rows of the Home Screen the verse sits in |
| `tint` | | `1`: one steady color (the custom `accent`, else the photo's own, else a fixed one for plain styles) for the Home Screen verse and the In context highlight, to tint app icons with. `/today.json` returns it as `tint` |
| `cal` | | comma list, shown small under the verse: `month` (a minimal calendar of this month, today marked), `weekcal` (this week's seven days with dates), `dots` (the year, a row per month, a dot per day), `season` (e.g. *Advent · Week 2*), `countdown` (days until Christmas or Easter, in season), `reading` (Bible in a year, today's chapters and a progress bar), `lastweek` (the verse from seven days ago, small, with its reference), `week` (S M T W T F S; on automatically with `period=week`) |
| `note` | | a short line of your own under the verse, up to 60 characters of plain text. Set `LAMP_NOTES=0` to turn this off |
| `ask` | | `1`: when there's no `note`, a short question to think about today under the verse ("Where do you need light today?"), one a day from `QUESTIONS` |
| `days` | | your own special days, up to 5, separated by `;`. Each is `YYYY-MM-DD\|Label\|Passage`: the year and the passage are optional, the label is up to 30 characters. On that day the label shows as a small line (with "N years ago today" when you gave a year), and the passage replaces the usual verse. Example: `2015-06-20\|Our wedding\|Romans 12:10;03-14\|Mom's birthday` |
| `mode` | | `night`: a dark, dimmed version for a second automation at sunset (light styles swap to a dark one). A personal link with the night version on serves the night Home Screen too in the evening |
| `format` | | `story`: 1080 × 1920, for the page's Share button |
| `w`, `h` | `1206`, `2622` | clamped to 600–3456 × 1000–3200, so Android, iPad and Mac sizes work too. Wider than tall gets the Mac treatment (`place` left/center/right; In context sets a wide block) |
| `tz` | `America/Phoenix` | IANA timezone; the landing page fills in the visitor's device time zone. Invalid values fall back to the default |
| `date` | | `YYYY-MM-DD`, the phone's own date (a Shortcut can add it); accepted from 31 days back to a day ahead, overrides `tz` |
| `version` | first available | a Bible id or abbreviation (`KJV`) in `LAMP_VERSIONS` and usable by your key; otherwise the default is used |
| `top` | `0.30` (`0.40` with widgets) | share of the screen kept clear for the clock (0.1–0.55). The page uses `0.36` for Android phones |

## Setup

### 1. YouVersion key
Create an app at https://platform.youversion.com, copy the app key, and accept the licenses for the
translations you want to offer.

### Translations
By default Lamp offers NIV (the default), KJV, CSB, NASB 2020, AMP, BSB and NIrV, in that order, and **hides any your key can't use** (the translation picker only appears when at least two are usable).
They're matched **by abbreviation** against the English Bibles your key is licensed for, so each one
appears on its own once you accept its license in the YouVersion portal, whatever its API id is. If the
licensed list can't be read, the best-known ids are tried (NIV 111, KJV 1, CSB 1713).

If none of the configured ones work, Lamp falls back to the English Bibles your key *is* licensed for, so
the site keeps working. `/status.json` shows what each one resolved to, what's licensed (`licensed_english`)
and where NIV, CSB and KJV sit in the full catalog (`catalog_matches`).

Set `LAMP_VERSIONS` (e.g. `NIV,KJV` or `111,1`) to change the list or order. The wallpaper itself never
shows the translation; the page footer shows the selected translation's copyright line.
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
| `LAMP_VERSIONS` | no | comma-separated abbreviations or Bible ids; default `NIV,KJV,CSB,2692,AMP,BSB,NIrV` (2692 = NASB 2020) |
| `CRON_SECRET` | no | if set, `/warm` only runs for Vercel's cron |
| `LAMP_ALLOW_TEXT` | no | `1` enables `?text=&ref=` for testing. Leave it off in production |
| `KV_REST_API_URL`, `KV_REST_API_TOKEN` | no | set by Upstash for Redis; turns on personal links (see 4) |

### 4. Personal links (recommended)

With storage connected, each visitor gets a short link that never changes, like `/w/k7Qm2xPa9TbE`. Their
choices are saved on the server, so changing the style on the website changes what that link serves, and
the phone never needs touching again.

**Turn it on:** in Vercel, open the project → **Storage** → **Create** → **Upstash for Redis** (free
tier) → connect it to this project, then redeploy. It adds `KV_REST_API_URL` and `KV_REST_API_TOKEN`
(or the `UPSTASH_REDIS_REST_*` pair), which is all Lamp needs. Without them the page uses plain links,
as before.

**After resetting the database password:** if Vercel's rotate button won't pick up the new one, add
`UPSTASH_REDIS_REST_URL` and `UPSTASH_REDIS_REST_TOKEN` yourself (Secret, from the database's REST API
section in the Upstash console) and redeploy. They take priority over the `KV_REST_API_*` pair.

**Sharing the database with other services:** one Upstash database can hold several projects, as long as each
keeps to its own name. Every key is `<service>:<kind>:<id>`, all lowercase apart from ids:

| service | keys |
|---|---|
| `lamp:` | this project (below) |
| `madlibs:` | ccv-madlibs: `madlibs:<room>` (answers, 2 days) and `madlibs:<room>:songs` (edited songs, kept) |

For a new service, pick a short name nobody uses, add it here, and put the prefix on in the one function that talks
to Redis, not at each call. Give anything temporary an expiry, and never use `FLUSHDB` or `KEYS *`: they hit
everyone. To see one service's keys, search `lamp:*` in Upstash's Data Browser. All services share the plan's
storage and command limits, and anyone with the database's token can read all of it, so give a service with private
data its own database.

| Lamp key | what | kept |
|---|---|---|
| `lamp:w:<id>` | a saved wallpaper's settings | 13 months after last use |
| `lamp:p:<id>` | an uploaded photo | 3 days, or 60 once saved and in use |
| `lamp:seen:<id>` | when each screen last fetched a saved link | 60 days |
| `lamp:st:<day>:<what>`, `lamp:st:saved_total` | daily counts; wallpapers ever saved | 400 days; for good |
| `lamp:yv:<path>`, `lamp:yv:cooldown` | YouVersion answers shared by every server; the rate-limit pause | 1 to 60 days; minutes |
| `lamp:rl:<ip>:<minute>`, `lamp:rlp:<ip>:<minute>` | save and upload limits | 2 minutes |
| `lamp:health` | recent problems, for `/health.html` | for good |
| `lamp:migrated` | set once no keys from before the prefix are left | for good |

Before December 2026 Lamp's keys had no prefix. `/warm` moves any that are left (`migrate_keys`), and a wallpaper or
photo asked for before then moves right away. `keys` in its answer says how many moved, and `done` once none are left.

| path | |
|---|---|
| `POST /save` | `{"id": optional, "settings": {...}}` → `{"id", "link", "edit"}`. Only known options with valid values are kept; 40 saves a minute per IP |
| `/w/<id>` | the Lock Screen image (a redirect to the shared, CDN-cached `/verse.png` for those settings). With night on, the dimmed version after 4 pm |
| `/w/<id>/home` | the matching Home Screen image (the same background, softened, no text) |
| `/w/<id>/<W>x<H>` | the same look at another size, for an iPad (`2752x2752`: square, so it fits when the iPad turns) or a Mac (`3024x1964`); `/w/<id>/<W>x<H>/home` too. Wide and square pictures set the verse in a phone-shaped column; on a Mac, `place=left`, `center` or `right` sets where, and without it Lamp picks the calmest part of the photo |
| `/w/<id>.json` | the saved settings and links (the page uses this to edit) |
| `/?edit=<id>` | opens that wallpaper on another device, which asks first: **Share it** (a change on either shows on both) or **Separate copy** (its own id). A device that already has a wallpaper keeps it unless you choose **Switch to it** |
| `/seen.json?id=` | when each screen (Lock Screen, Home Screen, iPad, Mac) last fetched a saved link, for the site's setup check; Lamp's own previews aren't recorded, kept 60 days |
| `/qr.png?u=` | a QR code for a link on this site (the "On a computer?" card) |
| `POST /photo` | an uploaded photo (the page shrinks it first) → `{"id"}`; used as `theme=photo&photo=<id>`; up to five ids joined with `.` (`photo=<id>.<id>.<id>`) rotate, a different one each morning in turn. Each can carry a look from the site's photo editor: `<id>:<filter>:<x>:<y>:<zoom>` (filter `bw`, `noir`, `duotone`, `wash`, `warm`, `cool`, `fade` or empty; focus x/y in % of the photo; zoom 100–300), plus `:<x>:<y>:<zoom>` again for a different Home Screen framing. A trailing `@NN` pins the verse's middle NN % down the screen (kept below the clock) instead of the calmest spot; `spot=1` returns where the verse lands (`{top, bottom}` as fractions), for the editor. `GET /photo?id=` returns the photo itself, for the editor |
| `homephoto` | | one uploaded photo (`<id>` or `<id>:<filter>:<x>:<y>:<zoom>`) used only on the Home Screen (`screen=home`); the Lock Screen keeps its own style. The site's "Use a photo of my own there" under Style |

**Own photos:** with storage on, the Style section offers **Use my own photo**. The phone shrinks it, the
server checks it really is a picture, re-encodes it (dropping location and other metadata) under 500 KB,
and stores it in the same Redis. It's drawn like the built-in photo styles: centered, with the text
color picked from its brightness, dimmed at night and softened for the Home Screen. About 500 photos fit
in Upstash's free 256 MB, so they clean themselves up: an upload nobody saves as their wallpaper goes
after 3 days, and a saved one goes after 60 days without any phone fetching it (each morning's run
keeps it). Replaced photos simply age out.

Saved wallpapers expire after 13 months without being used. The id is the only key, like an unlisted
link. The page remembers the id on that device, so returning visitors land in edit mode with autosave. It
also picks the phone model from the screen size, and on a computer offers a QR code that opens the page
on the phone, which can share the same wallpaper or start from a copy. **Make this device separate**, under the
setup steps, gives a device that shares one its own copy; Lamp there then needs setting up with the new link.

### 5. The one-tap Shortcut

Build this once on your iPhone, name it **Lamp**, then ⋯ → **Share** → **Copy iCloud Link** and paste the
link into `url` in `public/shortcut.json`. The page shows **Add Lamp to my
iPhone** (opens your Shortcut to add it), then **Run Lamp now**, which opens
`shortcuts://run-shortcut?name=Lamp&input=text&text=<their /w/ link>`. On that first run the Shortcut
gets the link as its input and keeps it. Nothing is copied or pasted.

1. **Text** (Shortcut Input) → **Get URLs from Input** (Text). **If** URLs **has any value**: **Save File**
   (Text) to **Shortcuts**, subpath `lamp-link.txt`, with **Ask Where to Save** off and **Overwrite If
   File Exists** on, then **Set Variable** `Link` to URLs. So **Run Lamp now** always updates the saved
   link (a new wallpaper link, a new phone). Using Shortcut Input adds **Receive Any input from
   Nowhere** at the top; set **If there's no input** to **Continue**.
2. **Otherwise** (the morning automation, which sends nothing): **Get File from Folder** → folder
   **Shortcuts** in iCloud Drive, path `lamp-link.txt` (no slash, no folder name), **Error If Not Found**
   off → **Get URLs from Input** (File) → **If** URLs **has any value**: **Set Variable** `Link` to URLs.
   **Otherwise**, **Show Alert** "Open lamp.christiannewton.com and tap Run Lamp now" and **Stop This
   Shortcut**. Reading URLs out of the file, not the file itself, means an empty or stray file can't
   reach **Get Contents of URL**.
   **Back to Lamp while it works (version 3):** right after this If, add **If** Shortcut Input **contains**
   `apply` → **Open URLs** `https://lamp.christiannewton.com/?applying=1` → **End If**. The site's
   **Apply now** sends the link followed by ` apply`; the morning automation sends nothing, so it never opens
   Safari. The Shortcut keeps running in the background (the Dynamic Island shows it), and the page checks off
   the Lock Screen, then the Home Screen, as each picture is fetched (`/seen.json`), then shows a full-screen
   "Your new look is on". After a minute without them it offers Try again and Help. Safari opens it in a new
   tab, which hands over to the Lamp tab Apply now was tapped in and closes itself when Safari allows it. Get URLs from Input
   ignores the word, so the saved link stays clean. Older copies don't open Lamp; for them Apply now comes
   back when they finish (`x-callback-url`, `?updated=1`).
3. **Get Wallpaper** set to the **Current** wallpaper. Then **Get Contents of URL** `Link` →
   **Set Wallpaper Photo**: Lock Screen, with its **Wallpaper** field set to the **Wallpaper** variable
   from Get Wallpaper (not one picked from your own list, which doesn't exist on anyone else's phone),
   and **Show Preview** and **Crop to Subject** off.
4. **Text** `Link/home` → **Get Contents of URL** → **Set Wallpaper Photo**: Home Screen, same Wallpaper variable and switches.
5. **Update check** (last, so the wallpaper is already set if it fails): **Get Contents of URL**
   `https://lamp.christiannewton.com/shortcut.json` → **Get Dictionary Value** `version` → **Get Numbers
   from Input** (Dictionary Value; without it, **If** only offers "has any value") → **If** Numbers **is
   greater than** `4` (this Shortcut's own version): **Show Notification** "A new
   Lamp is ready. Open lamp.christiannewton.com/update to get it."

**Shipping a new Shortcut:** bump the number in step 5 (e.g. to `3`), share it, then in
`public/shortcut.json` set `version` to the same number, `url` to the new iCloud link and `changes` to
one line about what's new, and push. Every older copy then shows the notification on its next run, and
`/update` walks people through replacing it. Their saved link file stays, so nothing else needs redoing.
The landing page also reads its **Add Lamp** link from `shortcut.json`.

**Set Wallpaper Photo** only works when the current Lock Screen is a **Photos** wallpaper. On Weather,
Emoji, Astronomy, Color, Photo Shuffle or Apple's own wallpapers iOS says "Unable to set wallpaper photo".
The fix is a one-time new Lock Screen (hold the Lock Screen → **+** → **Photos** → a photo →
**Set as Wallpaper Pair**). That's step 1 of the iPhone setup on the page, with a **Save today's
wallpaper** button so that photo is already today's Lamp image.

The morning automation runs it with no input; by then the saved file is there. Personal links never
change, so the file never needs updating. After changing the Shortcut, share it again: the iCloud link
changes, so update `public/shortcut.json` (see Shipping a new Shortcut).

Visitors then add one **Time of Day** automation (Daily, Run Immediately, run Lamp), plus a **Sunset**
one if they want the night version. iOS doesn't let a Shortcut create automations itself, so the page
walks them through it. Changing the style later is done on the website; nothing changes on the phone.

### Past wallpapers

`/history.html` is an album of the last 30 verses of the day (from `/history.json`), each drawn in the
visitor's own style. Tap one to see it full size, step through days, save it (the share sheet's
**Save Image** on iPhone) or share it as a story. A List view shows the verse text.

### Android

Android has no Shortcuts app; the landing page shows steps for MacroDroid (an HTTP Request saved to a
file, then Set Wallpaper) when an Android phone is picked. Tasker works the same way.

### iPad and Mac

Pick an iPad or Mac under **Device** on the site. The saved wallpaper keeps the phone's size; the iPad or Mac
gets the same look at its own size from `/w/<id>/<W>x<H>`. An iPad uses the same Shortcut and checklist as an
iPhone. A Mac uses a Shortcut with one **Run Shell Script** action (the site writes it, with the link filled
in) that downloads the picture under a new name, sets it on every desktop with System Events, and deletes the
old ones; a **Time of Day** automation runs it each morning (macOS Tahoe or later).

### Your calendars

The site takes up to four iCal links (Google Calendar's "Secret address in iCal format", an iCloud public
calendar, Outlook's published ICS), one per line; each gets its own color, the first in the wallpaper's highlight.
They're saved with the personal wallpaper (`ical` setting) and fetched by the server when drawing (public
addresses only, 5 MB at most; repeating events, moved and cancelled occurrences handled; a calendar that fails is
left out). On a Mac the next three days show hour by hour beside the verse; with `calphone=1` ("Today's events
under the verse") phones and iPads get today's events in the band under the verse. The Mac only gets new events
when its Shortcut runs, so add a few more Time of Day automations for it.

### Home Assistant and other dashboards

A plain page at `/link.html` (linked only in the site's footer) builds a fixed picture link at any size with a live
preview, and starts from any Lamp link pasted into it (`/verse.png?…`, `/today.json?…` or a saved `/w/<id>`):
`/link.html?from=<link>` opens with one loaded. It also takes a chosen verse or plan, and calendars (saved
privately under an id of their own, like the site does), and can download today's picture.

### Setup check

After setup, and on the "Run it once" step, the site shows when the device last fetched the saved link
("Your phone got today's verse at 6:02 AM"), read from `/seen.json`. On the "Run it once" step it updates on its own
for 15 minutes while it waits. If nothing has arrived today by 10 AM, it lists the usual reasons the automation didn't run.

### Stats

`/stats.html` (unlinked) is a dashboard of anonymous daily counts (in `DEFAULT_TZ`) plus health: pulls of saved
links (`/w/<id>`, by screen) and how many different saved links that was; static `/verse.png` links in use
(the CDN caches each until midnight, so these are links, not every fetch); new saved links; and the most used
backgrounds, layouts, extras, translations, verse sources and chosen verses. Requests from Lamp's own pages
aren't counted, and a saved link's picture (`via=w`) isn't counted twice. No IPs are stored; counts are kept 400
days in the store under `st:<day>:…`. It reads `/stats.json?days=30`; set `LAMP_STATS_KEY` in Vercel to require
`?key=` (the page asks for it once and remembers it).

### Health

`/health.html` (unlinked) shows whether the verse is coming through, any rate limit, the store, and the last 15
times a built-in verse was used instead and calendar errors (host only). It reads `/status.json?health=1`, which
makes no API calls; the record lives in the store under `health`.

- **The picture:** any `/verse.png` link (or `/w/<id>/<W>x<H>`) sized for the card, e.g. `w=1920&h=1080`. Add
  `bg=none` for a transparent background that sits on the dashboard's own. To refresh it each morning use a
  **Generic Camera** with the still image URL ending `&date={{ now().date() }}`, shown in a `picture-entity` card.
- **The words:** `/today.json` takes the same options as `/verse.png` (or `?id=<your id>` for a saved wallpaper's
  settings) and returns `date`, `text`, `ref`, `version`, `spoken` (the reference written out for a speaker, e.g.
  "Psalm 119, verse 105"), `line` (a special day's line, if any), `note` and `image`. Cached until midnight in `tz`.
  Use it for a Markdown card, a morning `tts.speak`, or a notification with the picture attached:
  ```yaml
  rest:
    - resource: https://lamp.christiannewton.com/today.json?id=<your id>
      scan_interval: 1800
      sensor:
        - name: Verse of the day
          value_template: "{{ value_json.ref }}"
          json_attributes: [text, spoken, version, image]
  ```

### Morning warm-up

`vercel.json` runs `/warm` daily at 08:15 UTC (just after midnight in every US time zone). It requests the
landing page's default link for the five US zones, so the CDN has them ready before morning automations run.

## Run locally
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python dev.py          # http://localhost:8000
```
With no `YVP_APP_KEY` set it uses a fake API with sample data (NIV, CSB and KJV; set `LAMP_FAKE_UNLICENSED=111` to see the fallback) and prints each call it would make. `export YVP_APP_KEY=...` to use the live API. Personal links save to `.lamp-store.json` (git-ignored) instead of Redis.

## Credits
Verse of the Day from YouVersion. Scripture text from the translation each visitor selects.
Not affiliated with YouVersion.
