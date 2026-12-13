# Roadmap

Deferred by choice, not forgotten. Ordered roughly by pull.

(Track likes → YT Music playlists shipped 2026-07-30: per-track ♥s,
the Liked-songs view, the Playlists builder in Library, and
`companion/make_playlists.py`. Usage lives in the README.)

(The year recap, follows, in-app previews and compact rows shipped
2026-11-01; see "Recap, follows and previews" in the README.)

(The Steam intake gate shipped 2026-12-13: Steam soundtracks join only once
they match a YT Music album and wait in `collector/steam-waiting.json`
until then; see the README. The same day the resolver went newest first with
a per-row backoff, empty tracklists started a 30-day retry, Steam rows with
no game name got one, and the one-time game album catch-up was built; its
dry-run review was signed off with 14 rejections. A row with an Apple
tracklist takes an album only when every track title is kept. A looser
rule for pre-2026 classics is in a dry-run review (review-older.md). Loading: the catalog fetches
revalidate with no-cache instead of skipping the cache, and a network-first
service worker keeps an offline copy, off with ?nosw. The tracklist
fallbacks and the Wikidata composer step now check the game's era; the rows
already wearing another era's list are in a dry-run review, era-review.md.
How to merge duplicate rows without losing diary entries is planned in
MERGE-PLAN.md, not built. Albums whose mood reply tags no track are asked
again weekly, or at once when their tracklist changes, and stop after four
empty replies.)

## Themed lists
User-curated lists (per CATALOG-SPEC's "not in this pass"). Cheap once
wanted: personal state already keys by stable release ids.

## Smaller knobs
- Deeper catalog: raise `IGDB_BAR` / `NOALBUM_BAR` / `STEAM_TARGET` in
  collector/backfill.py and dispatch until "backfill complete". For film
  and TV the same lever is `FILM_BAR` (vote_count floor, 500) and
  `TV_BAR` (300), walked through the re-walk (`WALK_BARS` in
  collector/rewalk.py) with a review stop before apply, then matched in
  backfill.
- Apple Music secondary links (declined for now — YTM-only listener).
- Franchise-artist credit cleanup ("Assassin's Creed" listed among
  composers on some YTM albums).
