# Scorekeep

A single-file, mobile-first PWA that tracks notable new video game soundtrack
releases from curated sources — open it, see what's new, tap a row, listen on
YouTube Music. Styled after the Sound Test screens where everyone first binged
VGM. Sibling of snap-workbench and home-bar.

Two halves, strictly separated: a Python collector runs on a daily GitHub
Actions cron and folds releases append-only into `data/releases.json`;
`index.html` (no framework, no build step) just renders that JSON. Stars,
listened marks, hides, and per-track ♥s are yours alone — they live in
`localStorage` (`vgm-v1`) and never touch the shared JSON.

The catalog is split for speed: `data/releases.json` carries every row
while each full tracklist lives in `data/tracks/<id>.json`, fetched only
when a view needs it. On the row, `tracksN` is the track count and the
completed-check marker (absent means never checked, 0 means checked and
nothing found), and `playsTotal` feeds the "most played" sort without
loading a single tracklist. Every row also carries `medium` (`game`,
`film`, or `tv`, ahead of the film/TV expansion); for film and TV rows
the `game` field holds the film or show title. The one-time split lives
in `collector/split_tracks.py` and stays in the daily workflow as an
idempotent no-op. The feed renders 60 rows per page with a MORE sentinel,
plus a year-jump picker and a back-to-top control.

| source | what it is | filter |
| --- | --- | --- |
| Steam Soundtracks | catalog: every album shipped on Steam | newest 25, released only, joins once it matches a YT Music album |
| IGDB + YT Music | catalog: notable game releases that have a real album | last 14 days, hypes ≥ 5, strict album match |
| TMDb film + YT Music | catalog: film scores with a real album | last 14 days, 5+ votes, composer-vouched match |
| TMDb TV + YT Music | catalog: one row per season score album | last 60 days, 10+ votes, composer-vouched match |

Steam sells far more soundtracks than ever reach YT Music, so a Steam item
joins the catalog only once the resolver's strict matcher finds its album
(the exact title, then the within match, and never an album another row
wears). Until then it waits in `collector/steam-waiting.json` with what
merge needs (title, store link, release date, game, header art), the day
it was first seen and the checks done. It is searched again 1, 3, 7, 14,
30, 60 and 90 days after its Steam release date, at most 80 searches a run,
the most overdue check first; after the 90-day check it is dropped and
named in the run log. About ten Steam soundtracks arrive a day, so about 70
checks fall due a day: the cap sits above that, so every check runs on its
day and the list levels off near 900 (a 120-day simulation in
`collector/test_steam_waiting.py` shows it). At the first cap of 40 the
list fell behind for good. A check that does run late covers every
milestone it passed. A match joins as a normal row dated by Steam and first seen the day it
was found, so the app shows it as NEW. Steam rows added before the gate
(2026-12-13) stay: the diary keys ratings, listens and ♥s by row id.

The editorial and community feeds were dropped at CJ's request because
their headline rows had no album to play: r/gamemusic (2026-07-28),
NOWPLAYING (2026-07-30, rows deleted), and Blip Blop and VGMO (2026-09-18,
rows retired so TRACK numbers hold; VGMO's Final Symphony II, which has an
album, stays). Their parsers stay for the tests.

Film and TV rows follow the game rules with a screen-specific matcher:
the album must carry soundtrack wording, tribute and karaoke acts are
rejected, and the composer TMDb credits ("Original Music Composer" for
film, `aggregate_credits` for TV) has to appear among the album artists,
with the release era as fallback. A film with no findable score album is
skipped, never seeded. `TMDB_API_KEY` (free at themoviedb.org) rides in
Actions secrets; without it the two TMDb sources warn and skip.

On equal dates the list ranks editorial picks above catalog rows above
community rows (a few early community rows remain in the data from v1).
A resolver also backfills direct YouTube Music album links (`ytmAlbumUrl`)
for game rows from the last 60 days when an album title matches exactly
after normalization — rows with one open the album; everything else opens a
YTM search. It searches newest first, 40 lookups a run, and a row it keeps
missing backs off (searched again after 1, 2, 4 and 8 days, then every 16),
so the cap reaches new rows instead of the same old ones every day. A row
that already has an Apple tracklist takes the album only when every title
on that list is also on the album's, compared the way the app compares
track titles (lower case, accents stripped): the diary keeps ♥s and saved
playlist tracks by track title, so then nothing is lost. If any title would
be lost the row is left as it was and listed, with those titles, in
`collector/tracklist-review.md`. The state behind it is
`collector/game-recheck-state.json`: the backoff (`resolve`), the review
(`review`), rows whose tracklist was rebuilt and wait for mood tags
(`retag`, which the daily moods step reads whatever the row's age), and
the empty-tracklist retry (`tracks`): a row whose tracklist check found
nothing (`tracksN` 0) is looked up again every 30 days, 40 a run,
never-retried rows first. All of it stays out of `releases.json`.

A game row with no YouTube Music album takes its tracklist from Apple, then
Deezer, then MusicBrainz, found by the game's name. Since 2026-12-13 each
fallback takes an album only when it came out within two years of the game
or credits one of the row's known composers (`era_ok` in `collect.py`), and
otherwise takes nothing; before that, same-name games of different eras got
one list (God of War 2018 carried the 2005 game's). Composers from Wikidata
are matched the same way: a row can carry the IGDB link of a same-name game
of another era, so a link counts only when Wikidata's release year for it
fits the row (the 1993 DOOM row had been credited to Mick Gordon).
`collector/era_review.py` is the dry run that finds rows already wearing
another era's list: any two live game rows whose track files share 80% or
more of their titles, judged by which album the list came from, written to
`collector/era-review.md` (and `collector/era-plan.json`) for sign-off,
with a closing section on rows wearing another game's album, checked against
the album itself (Evil Genius, Modern Warfare 3, Silent Hill 2). It changes
no row. IGDB needs
`TWITCH_CLIENT_ID` / `TWITCH_CLIENT_SECRET` (free at dev.twitch.tv) in the
environment; without them that source warns and the rest still run.

Rows carry cover art (`art`): YTM album thumbnails when matched, Steam
header images, IGDB game covers as fallback. Steam rows also derive the
game name from the album title, so game/composer search actually hits: a
trailing soundtrack suffix comes off, or else "The Music of X" gives X, a
soundtrack word mid-title cuts there ("Kepler 186F Soundtrack - Battlecry"),
or a spaced dash or colon does ("UNBEATABLE: DEMO TAPES"). Before
2026-12-13 only the trailing suffix counted, which left 176 Steam rows with
no game name and so no tracklist check; the daily run now names any such
row it can.

`collector/catchup.py` (dispatch `.github/workflows/catchup.yml`) is the
one-time album catch-up for game rows of any age. `dry-run` queues every
live game row without an album, newest first, and searches them with the
resolver's matcher, 400 a run with a committed cursor in
`collector/catchup/state.json`; it writes `collector/catchup/review.md`
(row, proposed album, album artists, track count, plays, exact or
title-inside match) and changes no row. Dispatch it until it logs "catch-up
dry run complete", then stop for the review. `apply` attaches the reviewed
proposals (row ids listed under `rejected` are skipped), rebuilds each
tracklist from its album, clears the row's moods and runs the moods step to
tag it again. Rows that already have an Apple tracklist follow the same
keep-every-title rule as the resolver, and the ones that would lose a title
go to `collector/tracklist-review.md`.

`older` is a third step, a dry run only, for game rows dated before 2026
that the strict matcher missed (God of War 2018's album is "God of War
(PlayStation Soundtrack)"; Half-Life 2's is just "Half-Life 2" by Valve,
uploaded in 2020). Its looser rule (`older_match` in `catchup.py`) wants the
album's words, less platform and label words and any bracketed Japanese,
Chinese or Korean copy, to equal the game's; refuses cover, tribute, remix,
arrangement, piano, orchestrated, lo-fi, anime, film and fan albums; keeps
a reboot's album with the row of its era; and needs evidence: a credited
artist who is the row's composer, developer or publisher, or 1,000,000+
plays with soundtrack wording. It keeps every search result in
`collector/catchup/older-state.json`, so the rule can be judged again
without searching, and writes `collector/catchup/review-older.md`, weakest
evidence first. `older-apply` applies only the row ids listed under
`approved` in that state file, by the same rules as `apply` (tracklist
rebuilt, moods tagged again, track titles kept or the tracklist review).

`collector/backfill.py` (dispatch `.github/workflows/backfill.yml`) walks
the classics into the catalog: Steam's most-reviewed soundtracks plus
IGDB's top-rated games (200+ ratings) checked against YTM. Capped per run
with a committed cursor (`collector/backfill-state.json`) — dispatch until
it logs "backfill complete".

## Loading and offline

GitHub Pages sends `ETag`, `Last-Modified` and `Cache-Control: max-age=600`
on every file (checked 2026-12-13 with `curl -I`), and answers a matching
`If-None-Match` with `304 Not Modified`. Both catalog fetches
(`data/releases.json` and `data/tracks/<id>.json`) use `cache: 'no-cache'`:
the browser always asks, and an unchanged file costs a 304 instead of the
12 MB download. Every deploy gives every file a new ETag, so the day's
collect commit means one full download that day. Pages also gzips
`releases.json` on the wire (about 2 MB).

`sw.js` is a network-first service worker for offline use. Online, every
request goes to the network, and the page itself is revalidated with
`no-cache`, so a stale `index.html` never loads (an old page would
overwrite newer diary state; see the comment above `fresh()`). The cache
answers only when the network can't be reached, and only with what was
fetched before: the page, the catalog and any tracklist already opened.
It handles only GET requests under `/vgm-finder/` and deletes only caches
named `scorekeep-*`, since the origin is shared with other apps.

To turn it off, open `https://cjmerc39.github.io/vgm-finder/?nosw` once:
that unregisters the worker and deletes its cache. To retire it for
everyone, remove the `register` call from `index.html` (the `?nosw` branch
can stay).

## Recap, follows and previews

- **Year recap.** The Library opens on a card for the latest year with
  listens; it shows albums heard, the average rating and ♥ songs, a
  listens-by-month chart (tap a month for its count), the top rated, the
  most heard composers, the medium split and the commonest moods. Years
  with listens sit in chips at the top. Built from the diary alone.
- **Follows.** In a row's details the game and each composer carry a ☆:
  tap to follow. A composer follow matches the credited name exactly; a
  game follow (or a followed search, offered under the search box) matches
  titles and games the way search does, so "final fantasy" covers the
  series. Followed albums wear a ★, the feed opens with "★ N new from what
  you follow" when there are new ones, and the Filters sheet has a
  following-only switch and the list of follows. Stored in state
  (`follows`), so they ride in backups.
- **Previews.** Apple's free 30-second previews (the iTunes Search API, no
  key). Opening an album looks it up on Apple, the album first (all of our
  title's words, with the composer among its artists or nothing extra),
  then its tracks, matched to ours by name; about two albums in three have
  them. Tracks with a preview get a ▶ that plays in a small player docked
  above the tabs, and a row's details have ▷ PREVIEW for its most played
  track. ↗ hands the track to YT Music. YouTube embeds were tried first and
  dropped: most labels block their tracks from playing on other sites.
- **Compact rows.** A switch under View in the Filters sheets: one line of
  title, one of game, composer and date, actions beside them.

## Wanted list

Some titles have no soundtrack on YouTube Music at all (Spider-Man 3,
Heroes, Castlevania 2017), so they leave no row, and nothing revisits them:
the daily window has moved on and the backfill walks each vote band once.
`collector/wanted.json` is the short list of titles worth waiting for, and
`collector/check_wanted.py` (a daily step) searches every one again, with
the same title gate and one-album-one-row guards as the daily leg. The run
an album finally appears, the row is added by itself, its tracklist is
read, and the entry is stamped `got` and never searched again. Add a title
with `python collector/check_wanted.py --add film/559`; the stored name is
a guard, so a mistyped id is reported instead of quietly watching the wrong
film. Games are not on the list: the game legs walk every day anyway.

## Mood tags

The collector tags tracks with moods from a fixed twenty-word vocabulary
(`collector/moods.json`, version 2; version 1's sixteen words are kept in
`collector/moods-v1.json`) using Claude Haiku, one call per album; the app
never calls an AI API and carries no key. The daily run tags albums first
seen in the last 30 days, capped at 40 a run, and skips with a warning
when `ANTHROPIC_API_KEY` is not set. `python collector/moods.py backfill
--cap N` (the "Mood tags backfill" workflow) tags the rest until it
reports "moods complete"; `--retag` tags an album again, and the "Mood
vocabulary switch" workflow retags the catalog through a Message Batch at
half price. Tags land as a `moods` list on each track and, on the row, the
three most common across its tracks (ties by plays); a reply with a word
outside the vocabulary is retried once, then the album waits for a later
run. Every run's tokens and dollars go to `collector/moods-state.json`.


A reply that gives no track a mood (track lists like "Track 1", "P1") is
not a tagging: the row keeps no `moods` key and is tried again, instead of
wearing an empty list that counted as tagged for good. The eleven rows that
had been tagged empty before 2026-12-13 were cleared and put on the
`retag` list in `collector/game-recheck-state.json`, which the daily step
reads whatever a row's age.

Such an album is not asked every day forever. `moods-state.json` keeps an
`empty` list: each album's count of empty replies, the date of the last,
and a fingerprint of its tracklist's titles. It is asked again a week
after an empty reply. After four empty replies it is marked `stopped`, and
the daily and backfill runs skip it. A change to its tracklist (the
collector found a real album, say) makes it due at once and starts the
count over; a successful tagging takes it off the list.

## Playlists → your real YT Music account

Track likes (the ♥ on any track row) and the Library's Playlists cards
compose playlists from your own state — liked songs, queued albums'
tracklists, a 4★ mix, each with year/genre variants, and a **random mix**:
the most-played track from each of 30 albums drawn from the feed's current
medium (hidden albums excluded), reshuffled on every tap, its size (30)
adjustable on the card. Its **scores only** toggle, on by default, drops
every track the collector marked as a song: a film or TV track credited
to someone other than the score composer (the album stays, its songs
leave). The same toggle sits under Medium in the feed and library filter
sheets, off by default, and hides songs from expanded rows, album pages
and the ♥ songs view; it reads on the chip ("filters · film, scores
only") and does nothing under games, which are scores by definition.
Custom playlists
sit above the recipes: **+ new playlist** names one and drops you on the
feed, and the **+** on any track row saves to it YT Music-style — the
first save opens a picker, then that playlist stays the target for ten
minutes of adds ("saved to X · change" to override).

**+ new recipe** builds a playlist from rules instead of picks: source
(catalog, library, queue), medium, genre, scores only (off by default), a
year range, a composer, a rating floor, hearted albums only, scope and
console for games, then how many tracks per album (all, the top N by
plays, or ♥ tracks only), a cap (four presets or any number from 1 to
200) and an order (most played, album, newest, shuffle). The sheet counts "N tracks from M albums" live
as you change rules, the name defaults to a description of them ("4★+
film scores only, top 2 each") and can
be typed over, and a saved recipe re-evaluates every time: rate something
new and it is in. Recipes and custom lists ride in backups and
publish/export exactly like the built-ins. The app exports each
one as `playlist-<name>.json`; a local companion publishes it, because
playlist creation needs an authenticated YTM session and credentials never
belong in a static page:

```
pip install ytmusicapi
ytmusicapi browser                # one-time: paste headers -> browser.json
mv browser.json companion/        # gitignored, never committed
python companion/make_playlists.py playlist-*.json
```

Idempotent: playlists it created carry a `# scorekeep` marker in their
description and get topped up, never duplicated; a same-named playlist
without the marker is reported and left alone. Playlists published before
the rename carry `vgm-finder · ` names and the old `# vgm-finder` marker:
both are still recognized, and such a playlist is topped up and renamed to
the `Scorekeep · ` prefix on its next publish. The random mix is the one
exception to topping up: its export carries `"replace": true`, so a
re-publish makes the playlist match the new draw instead of piling 30 more
tracks on. Tracks without a videoId are search-resolved with the
collector's strict matcher — anything it can't confidently place is listed
instead of guessed.

### Phone publish (one tap, no PC)

The Playlists view can send an export straight from the phone: a private
repo ([vgm-publisher](https://github.com/cjmerc39/vgm-publisher)) holds
`browser.json` as an Actions secret and runs the same companion script on
`repository_dispatch`. The app POSTs the export to that repo's dispatch
endpoint, so all it needs is a fine-grained GitHub token:

1. github.com → Settings → Developer settings → Personal access tokens →
   Fine-grained tokens → Generate new token.
2. Repository access: **only vgm-publisher**. Permissions: **Contents:
   read and write** (lets it dispatch) and **Actions: read** (lets the
   app report ✓/✗; skip it and publishes are fire-and-forget). Expiry:
   your call — a year is a fine trade against re-pasting.
3. Paste the token into the Playlists view's connect box.

The token lives in its own localStorage key, never rides along in state
backups, and "disconnect" forgets it. Kill switches: revoke the token
(GitHub → token settings) and sign out of the YTM session (Google
security → your devices) — either instantly disables publishing.

## Run the collector locally

```
pip install -r collector/requirements.txt
python collector/collect.py       # writes data/releases.json
python -m pytest collector companion   # collector + playlist-companion tests
```

## Run the front-end tests

```
npm i jsdom
node vgm-finder.test.js
```

## Icons

`icon-180/192/512.png` (an amber play glyph with scanlines) are generated by
`node make-icons.js` — no dependencies.

## Spec

The full build spec and data model are in `VGM-RADAR-SPEC.md`.
