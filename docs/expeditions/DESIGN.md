# Expeditions module — design

**Status:** draft, revised 2026-12-19 (open questions answered). No code yet. Decisions below are the owner's unless marked
*proposed*.

## 1. Purpose

Document trips of every size: the Northern Roads expeditions (2027 Trans-Taiga, 2028
Trans-Labrador, 2029/30 Dempster), the shakedowns before them, past travel (family trips to
France and Ireland, years of travel as a field engineer) and future camping. Each trip has its own
map; all of them together make a lifetime "where I've been" map (45 states, 6 countries so far).

## 2. Decisions so far

| # | Decision |
|---|---|
| D1 | **Every outing is a trip.** The only difference is size: `big` (an expedition) or `small` (a shakedown, a weekend). A small trip can be linked to the big trip it prepares for. |
| D2 | **Almost everything has a public/private flag**: trips, entries, locations, photos, media links, gear notes. The world doesn't need to know which gas station, or where the house is. |
| D3 | **Entries work like Notes, but belong to a trip.** Same kind of writing (dated markdown entries), plus visibility. |
| D4 | **Gear is shared across trips, with a change history.** Each change (added, replaced, removed, modified) records why, in a note that is itself public or private, and links back to the trip that caused it. |
| D5 | **One locations table.** Every place belongs to a trip or stands alone. A trip's map shows its locations; the lifetime map shows all public ones. |
| D6 | **Past trips are loaded in blocks**: one trip at a time, its locations imported together ("here's what I did"), during or after the trip. |
| D7 | **Leaflet + OpenStreetMap**, not Google Maps. Location data is served as GeoJSON from our own endpoint. |
| D8 | **Gear and planning move onto the site**, replacing the ChatGPT master document over time. |
| D9 | **Places come first** (owner, 2026-12-19). "Places I've been" doesn't need trips: the lifetime map, stand-alone pins and the imports ship as slice X0, before Trips. Trips later attach to the same locations table. |
| D10 | **Dates are as precise as memory allows.** A visit is a full date, a month, a year, or just "history" (been there, no idea when), and the page shows it that way. |

## 3. Concepts

```
Trip ──< Entry ──< Media (photo | YouTube | social link)
 │  │       └──< Location (an entry can point at the places it mentions)
 │  ├──< Location ──< Media
 │  ├──< Track (GPX line)
 │  └──< Plan item
 │
 └── prepares_for → Trip (a small trip preparing for a big one)

Gear item ──< Gear change ──> Trip (the trip that caused it)
Trip ──< Loadout ──> Gear item (what was carried)
```

- **Trip**: `slug`, `title`, `size` (`big` | `small`), `category` (a row in an
  editable **Trip category** table managed in admin, seeded with `expedition`, `camping`,
  `family`, `work`, `other`), `status` (`planning` | `active` | `done` |
  `cancelled`), start/end dates (a past trip may only know the year), summary (markdown),
  cover photo, `prepares_for_id`, `visibility`.
- **Entry**: trip, date, optional day number, title, body (markdown, rendered with
  `render_markdown`), `visibility`, `publish_after`. Usually one per day; more are allowed (a
  ferry crossing, a breakdown). Its own table, not a row in Notes (see section 4).
- **Location**: lat/lng, name, type (`camp` | `fuel` | `sight` | `ferry` | `hotel` | `city` |
  `work_site` | `home` | `other`), country, state/province (looked up from lat/lng), first
  visit as `visited_on` + `date_precision` (`day` | `month` | `year` | `history`; D10), note,
  `source` (`manual` | `csv` | `google_review` | `google_saved` | `google_photo` |
  `google_timeline` | `contacts` | `photos`), `trip_id` (optional), `planned` vs `actual`,
  `visibility`, `publish_after`.
- **Track**: a GPX upload stored whole in the DB, plus a simplified GeoJSON line for display;
  `visibility`.
- **Media**:
  - `photo`: a resized web copy stored in SQLite (like `AboutImages`, never on disk), caption,
    taken-at, lat/lng read from EXIF and then **stripped** from the stored copy.
  - `youtube`: URL + title/thumbnail from oEmbed (reuse `link_analysis` / `youtube_helper`).
  - `social`: Instagram/Facebook URL shown as a link card with our own thumbnail, never their
    embed script. The thumbnail is uploaded by the owner (a photo already on hand), not
    captured: production has no Selenium, and Meta pages show scrapers a login wall.
  - Attached to a trip, an entry or a location; each has `visibility`.
- **Gear item**: name, category, current status (`owned` | `ordered` | `selected` | `open` |
  `removed`, the master document's status key), price paid (always private), notes.
- **Gear change**: gear item, date, change (`added` | `replaced` | `removed` | `modified` |
  `status`), the trip that prompted it, a reason note, `visibility`. Example: "Dropped the
  Buddy heater; diesel heat made it redundant" tied to the Colt Creek shakedown.
  - For `replaced` and `removed`, a **reason category**, because why it left matters more
    than that it left:

    | Reason | Meaning | Product link |
    |---|---|---|
    | `product_problem` | Didn't perform, broke, wouldn't use again | off by default |
    | `upgraded` | Moved to a better or more capable model | stays on |
    | `needs_changed` | The way it's used changed; nothing wrong with it | stays on |
    | `redundant` | Another item covers the job | stays on |
    | `other` | Explained in the note | stays on |

  - `replaced_by`: the gear item that took its place, so the page can say "replaced by X"
    and X can say "replaced Y".
  - The reason category and note **always appear** on the public page when the change is public,
    whatever happens to the link.
- **Rating**: the owner's rating on each gear item, 1–5, with a short "why" note and
  `visibility`. Ratings change with use, so each rating is stored with its date and (optionally)
  the trip it came from; the gear page shows the latest, the item's history shows how it moved
  ("4 after Colt Creek, 2 after Trans-Taiga: zipper failed in the cold"). Unrated is allowed.
- **Loadout**: which gear a trip carried, with an after-trip verdict (`keep` | `change` |
  `drop`) and a note. A `drop` verdict leads to a gear change with its reason category.
- **Plan item**: per-trip checklist and open decisions (the master document's "Open Decision
  Register"), with priority and due point; private by default.

### 3.1 Gear links and affiliate tags

Each gear item can have one or more **product links** (retailer URL, label). The owner pastes the
ordinary product URL; the site makes it an affiliate link where it knows how.

- **Retailer rules** (owner-editable table): domain → how to add the owner's tag. Amazon is the
  main case: append `tag=<AMAZON_ASSOCIATE_TAG>` (a setting) to any `amazon.com` product URL, and
  strip other people's tags and tracking parameters. Retailers that only work through a network
  (AvantLink, CJ, Impact, Awin…) get a pasted **affiliate URL** field instead, since each
  network builds its own links.
- With no rule and no pasted affiliate URL, the plain link is shown. A link is never
  rewritten for a retailer the owner hasn't joined.
- Links go **directly** to the retailer, not through a `/go/...` redirect. Click counting could
  come later, after checking each program's current rules on redirects.
- Rendered with `rel="sponsored nofollow noopener"`, through `safe_href`; URLs validated with
  `normalize_link_url()` like Links.
- **Disclosure** (US FTC, and Amazon's own requirement): a plain sentence near the links on any
  page that has them, not only in the footer: "Some gear links are affiliate links; I may earn a
  small commission at no cost to you. As an Amazon Associate I earn from qualifying purchases."
  Shown only on pages that actually contain an affiliate link.
- **No prices on public pages.** Prices paid stay private anyway, and Amazon doesn't allow showing
  its prices except through its product API (they go stale).
- Trip entries can mention a gear item; the public entry then shows its link with the same
  disclosure.
- A periodic link check (reusing the Links module's status check, run by the worker) flags
  product pages that have disappeared, since gear gets discontinued.
- Verdicts stay honest: gear removed for `product_problem` has its link off by default, so the
  page doesn't sell gear the owner wouldn't use again. Gear dropped for any other reason
  (`upgraded`, `needs_changed`, `redundant`) keeps its link: it's still a fair product,
  and the reason is shown next to it. The owner can override either default per item.

**Amazon Associates caveat:** Amazon closes a new Associates account that doesn't make three
qualifying sales within its first 180 days. Sign up when there's traffic to use it (e.g. around
the first trip videos), not now; until then the rule simply has no tag and links stay plain.

## 4. Entries vs. Notes

Trip entries are their own table rather than Notes with a `trip_id`:

- Notes are a private journal: encrypted at rest, AI mood analysis, no notion of public. Adding
  a visibility flag to it would put one bug between a private journal entry and the public site.
- Trip entries reuse what makes Notes pleasant: the same editor and markdown rendering, a date
  list, search.
- Bridge: "Copy to trip" on a note creates a draft private entry from it, after the
  sensitivity check (5.1), so something written raw in the journal can be cleaned up and
  published separately.

## 5. Visibility rules

- Every flagged row is `private` or `public`. Visitors see only public rows of a public
  trip; the owner sees everything, with private items marked.
- **Defaults by type** (*proposed*): `home`, `fuel` and `work_site` locations, plan items,
  prices and raw GPX tracks default to private; everything else defaults to public on a public
  trip and private on a private one. Defaults only pre-fill the flag; every item can be changed.
- `publish_after` on entries, locations and tracks: nothing about a location is public until
  then. **Default: the trip ends** (its status becomes `done`), for big and small trips alike;
  the owner can set an earlier time on any item. Nobody sees where the camp is tonight, or that
  the house is empty. Past trips loaded in blocks are already `done`, so their items follow
  their visibility flags at once, and so do stand-alone locations with no trip. The home zone
  applies to all of them.
- **Home zone** (*proposed*): a private setting (centre + radius). Public points and track
  segments inside it are dropped from public maps even if flagged public, as a second safety
  net behind the flags.
- Photos: GPS used to place the pin, then removed from the stored file.

### 5.1 AI review before publishing

Anything public reflects on the owner, so public text goes through two checks: **sensitivity**
and **writing**. The AI suggests; the owner decides. Nothing is changed or published without a
click.

**What's checked:** entry titles and bodies, trip summaries, photo captions, location notes, gear
change reasons. That's every text field that can be public. Private text is never checked.

**Sensitivity check:** flags passages that shouldn't be public, each with its reason:
- Complaints or opinions about named or identifiable people: a boss, coworkers, family, other
  campers.
- Work: employer, clients, internal matters.
- Health, money (prices paid, budget), legal matters.
- Security: home address or area, current whereabouts, future dates when the house will be
  empty.
- Anything else that reads as a private journal remark rather than a travel story.

Before the AI runs, a deterministic check looks for an owner-maintained **"never publish" list**
(the boss's name, the employer, the street). That list catches the known cases every time; the AI
covers the ones nobody thought to list.

**Writing check:** spelling, grammar, punctuation and clarity. Will a stranger understand it
without the context in the owner's head (who "C" is, what "the KO3 thing" means)? Suggested
edits stay minimal and keep the owner's voice: fix what's wrong, don't rewrite it into
brochure prose. Shown as a diff, accepted or rejected one change at a time.

**Copy to trip from Notes:** the note goes through the sensitivity check first. The draft entry
starts with flagged passages already taken out, and lists what was removed and why beside the
original, so the owner can restore anything that was fine.

**Publish gate:** making text public requires a review of its current version. The review is
stored with a hash of the text; edit the text and it needs reviewing again. The owner can still
publish over a flag with an explicit "publish anyway", since it's their site, and that choice
is recorded.

**Limits, stated in the UI:** the AI is a second pair of eyes, not a guarantee. It can miss
things and can flag harmless ones. The owner's publish click is the decision.

**Implementation notes:**
- Uses the existing OpenAI client (`ai.py`, `get_client()`), one JSON-mode call per review
  returning flagged spans and suggested edits. Its own `TRIPS_REVIEW_MODEL` setting, like the
  career module's per-job models.
- Note text already goes to OpenAI for mood analysis, so copying from Notes adds no new party.
- A daily spend cap, like `functions/career/spend.py` (*proposed*: generalise that module
  rather than copy it).
- The app must still work with AI off: review is then unavailable, and publishing asks for
  "publish anyway" every time.

## 6. Pages

| Route | Access | Content |
|---|---|---|
| `GET /trips` | public | Big trips first, then small ones; filter by category |
| `GET /trips/{slug}` | public | Summary, the trip's map, timeline of entries, videos |
| `GET /trips/{slug}/day/{n}` | public | One day: entry, its locations, photos, videos |
| `GET /trips/{slug}/map.geojson` | public | That trip's public locations + tracks, after the safety filters |
| `GET /map` | public | Lifetime map: all public locations, shaded states/countries, filter by category or trip |
| `GET /map.geojson` | public | Same data for the lifetime map |
| `GET /gear` | public | Gear by category, verdicts and public change notes |
| `/trips/admin/...` | login + CSRF | Edit trips, entries, locations, imports, plan, gear |

Public pages extend `base.html` and admin pages `base_app.html`, as About does. Behind an
`EXPEDITIONS_ENABLED` flag until the first public page is ready.

## 7. Loading locations in blocks

Past trips are added one at a time: create the trip, then import its locations together.

- **CSV**: `name, lat, lng, type, visited_on, date_precision, note, visibility, source`. A file
  can belong to one trip or be stand-alone places (no trip). Every import goes through the
  review screen (7.4).
- **GPX**: waypoints become locations; tracks become the trip's line (from onX exports and the
  GoPro).
- **Photo locations (bulk, no upload)**: see 7.1. Thousands of photos become a CSV of a
  few dozen locations; no image leaves the computer.
- **Photos (small set)**: the photos actually shown on a trip page are uploaded (X3), and their
  EXIF GPS places them.
- **Add a pin as you remember it**: click on the map or search a place name (the server's own
  city list, 7.3), then give the date at whatever precision you have (D10). For the odd place
  with no file, and for old film-era trips with no GPS.
- **Google Maps and the old contact database**: see 7.2 and 7.3.

### 7.1 Photo location extractor

A command-line script that runs **on the owner's PC**, not the server, over a local folder
(e.g. the OneDrive-synced photo folder). It never uploads images.

1. Walk the folder; read each photo's EXIF GPS and timestamp. The owner's phones have been
   Samsung Galaxy since ~2010, so JPEG is the main case; HEIC (`pillow-heif`) only matters if
   Samsung's "high efficiency pictures" setting was ever on. Phone videos (MP4) usually carry a
   single location tag too, cheap to read. Skip files without GPS and count them.
2. Group nearby photos into one location (*proposed*: within ~500 m on the same day), with
   first/last time and photo count.
3. Drop or mark private anything inside the home zone.
4. Optionally name each group by reverse geocoding (an outside service, so off by default;
   country/state come from the server's own boundary files on import anyway).
5. Write the CSV that the block import (section 7) takes, one file per trip or one per year.

Most of what this finds was never a "trip": a weekend away, a work visit, a day out. Those come
in as **standalone locations** (no trip), so they fill the lifetime map without anyone having to
invent trips for them. The admin map can later select a group of standalone locations and make
a trip out of them, if one turns out to deserve a page.

Phone-era history (2010 onward) goes through this; earlier years are entered by hand; a trip like the Europe one can instead
upload its chosen photos directly. GoPro video GPS (GPMF track in the MP4) is a later addition;
GoPro tracks can come in as GPX meanwhile.

Reading OneDrive through the Microsoft Graph API was considered and rejected for now: it needs an
app registration and OAuth for something a synced folder already gives.
- Places with no trip (a city lived in, a one-off visit) are allowed; they still show on the
  lifetime map.

### 7.2 Google Maps import

Google data comes in through a local converter, the same idea as 7.1: a command-line script on
the owner's PC reads the export and writes the standard CSV, so raw location history never
reaches the server. What each part of the export gives (checked against the owner's Takeout,
2026-12-19):

| Source | What it holds | Becomes |
|---|---|---|
| `Maps (your places)/Reviews.json` | GeoJSON, ~130 reviewed places with coordinates and a review date | Places, `date_precision=day`, `source=google_review`. Review text isn't imported. |
| `Maps (your places)/Saved Places.json` | GeoJSON, starred places with coordinates and the date starred | Candidates only: a starred place may be somewhere you meant to go, so the review screen starts them unticked. |
| `Maps/My labeled places/Labeled places.json` | Home, Work and other labels, with coordinates | **Never pins.** Offered as the home zone centre(s) (section 5). |
| `Maps/Photos and videos/*.json` | Photo sidecars with `geoDataExif` and `photoTakenTime` | Places, grouped as in 7.1, `source=google_photo`. |
| `Timeline.json`, exported **from the phone** | Dated visits (`semanticSegments`) | Places, grouped as in 7.1, `source=google_timeline`. |
| Everything else (commute, vehicle, Q&A, traffic reports) | Not location history | Ignored. |

Google moved Timeline onto the phone in 2024-25: Takeout's `Timeline/` folder now holds only
`Settings.json` and an encrypted backup note. The dated history comes from Google Maps on the
phone: Settings → Location & privacy → Export Timeline data.

### 7.3 Legacy contact database

An old Outlook contacts export (~2,300 rows, 92 columns) is the record of field-engineer work
travel: most rows have a business city, state, postal code and sometimes country, but no
coordinates and no dates.

- The **local converter** reads it; the file never goes to the server. It keeps only
  `Business City/State/Postal Code/Country/Region` (and, if asked, `Company` as a private note)
  and drops names, phones, emails, notes and everything else on read.
- Rows are grouped **by city**: one `city` pin per city, at the city's centre, with
  `date_precision=history` and `source=contacts`. A count of contacts is kept privately, as a
  hint of how often you were there.
- Coordinates come from an **offline gazetteer** shipped with the converter: postal code first
  (US Census ZCTA centroids, public domain; GeoNames postal codes, CC BY, for other countries),
  then city + state (GeoNames cities). No outside geocoding service.
- Rows that don't resolve (bad values, typos, blank city) are listed for the review screen as
  unmatched, with what was read, so they can be fixed or skipped. Never silently dropped.

The same city list backs place search in admin (7, "Add a pin").

### 7.4 Import review

Nothing from a file is saved until the owner confirms it. The import page shows every row:
keep or skip, edit the name/type/date/visibility, and **merge near-duplicates** (*proposed*:
within ~500 m, or the same city for `city` pins). A merge keeps the earliest visit with its
precision. Points inside the home zone are dropped before the table is shown.

## 8. Map

- Vendor Leaflet under `static/vendor/leaflet-<version>/` (README + `SHA256SUMS`). Tiles are
  the one new outside host for `build_csp()` (`img-src`). OSM's own tile servers suit light
  use; MapTiler or Stadia are the fallback if traffic grows.
- The browser gets GeoJSON from our endpoints; no third-party map script.
- GPX is parsed with the stdlib XML parser on a size-capped upload (no external entities); the
  displayed line is simplified, the original kept.
- Shaded states/countries come from Natural Earth boundaries (public domain), simplified and
  vendored as static GeoJSON. A location's country and state are found by point-in-polygon
  against the same files when it's saved.

## 9. Media

- YouTube embeds via `youtube-nocookie.com` (`frame-src` in `build_csp()`).
- Instagram/Facebook: link cards only. Their embeds need Meta's script and an app token, and
  they track visitors.
- Photos: resize and strip EXIF server-side. That needs **Pillow**, a new `prd.txt`
  dependency. Cap the stored size (e.g. 2048 px long edge). Full-resolution media stays on
  YouTube and local drives.
- **OneDrive is the archive, not the image host.** Share links open a viewer page rather than an
  image; direct-image tricks are undocumented and can expire. Shared originals also keep their
  GPS data. The site stores its own small, stripped copies (about 300 KB each; 500 photos is
  ~150 MB). A trip or photo can carry a link to the full OneDrive album (a `social`-style link
  card, `visibility` like everything else).

## 10. Slices (*proposed*)

0. **X0 Places** (D9, first): locations table (trip optional, `date_precision`, `source`),
   Leaflet vendored, admin add/edit pin (map click, place search), home zone, public lifetime
   `/map` + `/map.geojson` with state/country shading and the 45-states / 6-countries counts,
   CSV import with the review screen (7.4), and the local converter for Google (7.2), the
   contact database (7.3) and photos (7.1).
1. **X1 Trips + entries**: tables, visibility, public `/trips` and trip page, admin editing,
   YouTube links, AI review and the publish gate (5.1), "never publish" list. Enough to post the
   build and the Colt Creek shakedown.
2. **X2 Trip maps**: per-trip map and `map.geojson` with the `publish_after` filter, GPX
   tracks and waypoints, attaching existing places to a trip (select on the admin map), and
   import straight into a trip. Past trips (France, Ireland, work travel) get pages from here on.
3. **X3 Photos**: Pillow, upload, EXIF read+strip, photos on entries and locations, OneDrive
   album links.
4. **X4 Gear**: gear items, change history with reasons, loadouts, public `/gear`, product
   links with retailer tag rules and disclosure (3.1); one-time import of the current master
   document, prices paid included (always private).
5. **X5 Planning**: plan items and the open-decision register per trip.
6. **X6 On the road**: mobile-friendly quick entry, "copy to trip" from Notes, low-bandwidth
   uploads.
7. **X7 After a trip**: planned-versus-actual map, stats, gear verdicts.

## 11. Answered questions (owner, 2026-12-19)

- **URL prefix**: `/trips`. It covers every size of outing (D1); Northern Roads can be a
  category or landing page under it.
- **`publish_after` default**: until the trip ends, for every trip size (section 5). Past
  trips and stand-alone locations follow their flags straight away.
- **Trip categories**: an editable table in admin, seeded with the five proposed
  (`expedition`, `camping`, `family`, `work`, `other`). Part of X1.
- **Social link thumbnails**: uploaded by the owner, no Selenium capture.
- **Gear ledger**: import the master document once, prices included (private). Part of X4.
- **Places first** (D9, D10): "places I've been" ships as X0 before Trips, with date
  precision down to "history", Google and contact-database imports through a local
  converter, and a review screen before anything is saved (7.2-7.4).

### Still open

- A state or country visited but with no place to pin: tick the region as visited without a
  pin, or always drop a rough pin? (The contact database gives city pins, which may cover most
  of these.)
