# Merging duplicate rows: plan only

Status: a plan for sign-off. Nothing here is built yet, and no row has been
merged or retired.

## The duplicates

Checked across every live game row: rows sharing an IGDB game or Steam app
link, rows with the same game name and date, and pairs sharing 80% or more
of their track titles (from the era review). Separate albums of one game
(Dispatch Vols. 1 to 4, GTA V's two volumes, GTA VI's score and song album,
Genshin and Minecraft releases) are not duplicates and stay as they are.

**Same game, two rows: merge** (the row named first is retired into the second)

| retired row | survivor | why the survivor | tracklists |
|---|---|---|---|
| `the-outer-worlds-2` | `the-outer-worlds-2-official-game` | wears the album | 153 of 154 titles shared |
| `death-stranding-2-on-the-beach` | `death-stranding-2-on-the-beach-original-video-game-score` | wears the album | 51 of 56 shared |
| `date-everything` | `date-everything-official-game` | wears the album | retired row has no tracklist |
| `the-precinct` | `the-precinct-game` | wears the album | 6 of 6 shared |
| `devil-may-cry-5-2019` | `devil-may-cry-5` | the plain id, with the Steam source | 50 of 50 shared |
| `grounded-2-official-game` | `grounded-2` | both wear an album; `grounded-2`'s holds 35 tracks, all 16 of the other's among them | 16 of 16 shared |
| `call-of-duty-modern-warfare-3-2023` | `call-of-duty-modern-warfare-iii-2023` | wears the album | 24 of 24 shared |
| `tied-to-the-beat` | `tied-to-the-beat-song-survivors` | same Steam app (5544100), renamed on Steam a day later; wears the album | retired row has no tracklist |

**Same game, but the plain row holds a different album: keep both for now**

- `mina-the-hollower` and `mina-the-hollower-original-soundtrack-vol-1`
- `high-on-life-2` and `high-on-life-2-original-game-soundtrack-vol-1`

The plain rows' tracklists share no title with Vol. 1 (Apple gave them
another volume). Merging now would bury that list. They can merge later if
the other volume gets a row of its own.

**Not duplicates, but wrong: your call**

- `the-seven-deadly-sins` wears "The Seven Deadly Sins (Original Soundtrack)"
  by Hiroyuki Sawano, the anime's score, but carries the IGDB link of
  *The Seven Deadly Sins: Origin*, which has its own row
  (`the-seven-deadly-sins-origin`). The album is wrong, not doubled. The
  options are to retire the row like any other wrong album, or to merge it
  into the Origin row. Merging carries your diary entries over, but any ♥s
  would be on anime songs.
- `the-backrooms` wears "The Backrooms Original Soundtrack" (Iwakura) with
  *Backrooms: Escape Together*'s IGDB link. It may be another Backrooms game's
  album. Check it before merging.

**Rows that swallowed another game's links** (the opposite problem, for a
later fix): `devil-may-cry-5` carries the IGDB links of Devil May Cry (2001)
and Devil May Cry 4; `doom` (1993) carries DOOM 2016's IGDB link and Steam
soundtrack; `the-legend-of-zelda-ocarina-of-time` carries Majora's Mask's;
`kingdom-come-deliverance-ii` carries the first game's, and with it the
first game's date (2018). Each happened when a newcomer merged into the
wrong row. A merge keeps the earlier date, which is how a 2025 game came to
be dated 2018.

## Why IGDB made two rows for one game

Rows are matched by title, never by IGDB or Steam link. On 2026-07-29 at
04:55 UTC the backfill still titled each IGDB row with the album's own
name ("The Outer Worlds 2 (Official Game Soundtrack)", id
`the-outer-worlds-2-official-game`). Fourteen minutes later commit 08c03a4f
switched every path to the stable "<Game> Soundtrack" title. That evening
the gap sweep went over the same games and titled them "The Outer Worlds 2
Soundtrack". That slugs to `the-outer-worlds-2`, and "the outer worlds 2"
is too far from "the outer worlds 2 official game" for the fuzzy match
(0.92). So a second row was made, carrying the same IGDB link. Five of
the eight pairs above are this one-time switch.

Two other ways in:

- **The era rule.** Modern Warfare III (2023) matched the 2011 album name
  ("Modern Warfare 3" and "III" fold together), so the backfill made
  `call-of-duty-modern-warfare-3-2023`. The album row,
  `call-of-duty-modern-warfare-iii-2023`, came in a day earlier. When a
  newcomer's name belongs to a row of another era, `merge()` looks only at
  the exact year-suffixed id. It never looks at a same-era row whose name
  is spelled differently.
- **A Steam rename.** Tied to the Beat's soundtrack page was renamed
  "Song Survivors" the next day: same app, new title, new row.
  `devil-may-cry-5-2019` is a fourth: an IGDB row titled "Devil May Cry 5
  Soundtrack" that could not join `devil-may-cry-5`. On 2026-07-28 that row
  was dated 2001-08-23, a date taken from the first game's IGDB link it had
  swallowed, so the era rule treated the 2019 game as another era's.
  (The row's date was later corrected to 2019; the duplicate stayed.)

**Prevention (built with the merge):** `merge()` first looks for a live row
of the same medium that already carries the newcomer's IGDB game or Steam
app link and is within two years of its date. Only then does it fall back
to the title. That catches every case above.

## How a merge keeps the diary

The diary (status, rating, ♥, notes, listen and queue dates, ♥ tracks, and
custom playlist tracks) lives in localStorage under `vgm-v1`, keyed by row id:

- `entries[rowId]`: status, rating, liked, note, listenedOn, queuedOn, likedTracks (track titles)
- `cpls[].tracks[]`: `{ id: rowId, t: title }`
- Recipes, follows and `cplLast` hold no row ids.

### Data side (collector)

A merged-away row stays in `releases.json`, as every retired row does
(append-only; its track number in the list never moves). It gains two fields:

```json
{ "id": "the-outer-worlds-2", "retired": true, "mergedInto": "the-outer-worlds-2-official-game", ... }
```

- Its track file stays, so its old ♥ titles can still be looked up.
- The survivor gains the retired row's sources (append-only). It keeps
  its own album, tracklist, moods and title.
- `merge()` follows `mergedInto`: anything that would have landed on the
  retired row lands on the survivor. Without that, the next IGDB sighting
  would find the id worn by a retired row and make a year-suffixed third row.
- Every daily step already skips retired rows.
- A one-off `collector/merge_rows.py` does it in two steps, like the older
  catch-up:
  1. `dry-run` writes `collector/merge-review.md`: each pair, the survivor,
     and the titles on the retired row's list that are not on the
     survivor's. Those are the only ♥s a merge could strand, so you check them.
  2. `apply` merges only the pairs you list as approved.

### App side (index.html)

The move runs once the catalog has arrived, in the same place `BYID` is
built. It is a pure function of the state and the catalog, so it can run
on every load. After the first time it finds nothing to do.

1. Build `{ retired id → survivor id }` from rows with `mergedInto`,
   following chains (A → B → C goes to C) and refusing loops.
2. Before the first change, copy the raw state to `vgm-v1-premerge` (once;
   it is never overwritten) so any merge can be undone by hand.
3. For each retired id with a diary entry, move it onto the survivor:
   - **No entry on the survivor:** the entry moves over whole.
   - **Both have one:**
     - Status: the furthest along wins (listened, then queued, then
       unsorted). Hidden wins only when both are hidden.
     - Rating: the survivor's if set, else the retired row's.
     - ♥ (liked): kept if either had it.
     - Notes: both kept, joined with " · " (cut at 200 characters).
     - listenedOn: the later date. queuedOn: the earlier.
     - ♥ tracks: the union, compared with `fold()` as the app compares
       titles, so nothing doubles.
   - The retired id's entry is then deleted.
4. In every custom playlist, `{ id: retired }` becomes `{ id: survivor }`, and
   a track that is then listed twice is dropped.
5. Save once, only if something moved.

A ♥ title that is not on the survivor's tracklist is still kept. The
liked-songs view already lists a ♥ it cannot find on the tracklist under its
bare title, so it is shown, not lost. The dry run's list is there so those
cases are seen before the merge, not after.

Imported backups go through the same path: an old backup still keyed by a
retired id is moved on the next catalog load.

### The state version stays 3

The comment above `fresh()` warns that bumping the version makes a
briefly-cached older page reject the state and overwrite it with a blank
one, costing the queue, the library and every playlist. The merge changes
no part of the state's shape. Entries are still keyed by row id, the way
a v3 page reads them; only which ids appear changes. An older cached page
that loads moved state simply sees the entries under the survivor, and the
retired row is already hidden by `!r.retired`. So `v` stays 3, and
nothing new is added to the state.

### Order of shipping

1. The app's move, with node tests: one-sided and two-sided entries, every
   field rule, playlist rewrite and de-duplication, chains, a loop guard,
   running twice changes nothing, the backup is written once, and the
   version is untouched. It is harmless while no row has `mergedInto`.
2. A day later, so every phone has the new page: the collector's
   `mergedInto` follow-through and link-first matching in `merge()`, with
   pytest, then the merge dry run for your review.
3. `apply` for the pairs you approve.
