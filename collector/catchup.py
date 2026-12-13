"""One-time album catch-up for game rows. Dispatched by hand through
.github/workflows/catchup.yml, one step at a time:

  dry-run   Capped runs with a committed cursor. The first run queues every
            live game row without a YouTube Music album, whatever its age,
            newest first. Each run searches the next rows exactly as the
            daily resolver does (the exact-title match, then the within
            match, never an album another row wears or an earlier proposal
            took), reads each matched album for its artists, track count and
            plays, and rewrites collector/catchup/review.md. No row changes.
            Stops at "catch-up dry run complete" for the review.
  apply     After sign-off. Attaches each proposal still standing (the row
            still live and albumless, the album still unworn), minus the
            ids listed under "rejected" in collector/catchup/state.json,
            rebuilds the row's tracklist from the album and clears its moods
            so the moods step tags it again. A row that already has a
            tracklist (from Apple's catalog) takes the album only when every
            title on it is also on the album's, since the diary keys ♥s and
            saved playlist tracks by track title; otherwise it is left as it
            was and listed in collector/tracklist-review.md with the titles
            that would be lost.

  python collector/catchup.py dry-run --cap 400
  python collector/catchup.py apply
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collect

CATCHUP_DIR = collect.ROOT / "collector" / "catchup"
DRY_RUN_CAP = 400


def load_state(path):
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    return {"queue": list(d.get("queue") or []), "cursor": int(d.get("cursor") or 0),
            "proposals": dict(d.get("proposals") or {}), "rejected": list(d.get("rejected") or []),
            "applied": list(d.get("applied") or []), "runs": list(d.get("runs") or [])}


def save_state(state, path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(state, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def candidates(releases):
    """Live game rows with no album, newest first."""
    rows = [r for r in releases if collect._medium(r) == "game" and not r.get("retired")
            and not r.get("ytmAlbumUrl")]
    rows.sort(key=lambda r: (r.get("date") or "", r["id"]), reverse=True)
    return [r["id"] for r in rows]


def propose(r, resolve, album_fn, taken):
    """The strict resolver match for one row, read for the review, or None."""
    norm = collect.normalize_title(r["title"])
    year = int(r["date"][:4]) if (r.get("date") or "")[:4].isdigit() else None
    results = resolve(collect._query(r["title"]))
    how, hit = "exact", collect._match_album(results, norm, year=year)
    if not hit:
        how, hit = "within", collect._match_album_within(results, norm)
    if not hit or hit["url"] in taken:
        return None
    album = album_fn(hit["url"].rsplit("/", 1)[1]) or {}
    tracks = collect.ytm_tracks_from(album)
    return {"album": hit["url"], "albumTitle": hit["title"], "how": how,
            "albumArtists": collect.album_artists_of(album) or hit["composers"],
            "composers": hit["composers"], "art": hit["art"], "tracks": len(tracks),
            "plays": collect._plays_total(tracks), "rowTitle": r["title"], "rowDate": r.get("date"),
            "rowTracks": r.get("tracksN")}


def dry_run(releases, state, resolve, album_fn, cap=DRY_RUN_CAP, log=print):
    if not state["queue"]:
        state["queue"] = candidates(releases)
        state["cursor"] = 0
    by_id = {r["id"]: r for r in releases}
    taken = collect.claimed_albums(releases) | {p["album"] for p in state["proposals"].values()}
    start, searched, found, errors = state["cursor"], 0, 0, 0
    while state["cursor"] < len(state["queue"]) and searched < cap:
        rid = state["queue"][state["cursor"]]
        r = by_id.get(rid)
        if r is None or r.get("retired") or r.get("ytmAlbumUrl"):
            state["cursor"] += 1  # gone, or found an album another way since it was queued
            continue
        searched += 1
        try:
            p = propose(r, resolve, album_fn, taken)
        except Exception as exc:
            errors += 1
            if errors >= 5:
                log(f"::warning::catch-up stopped after 5 search errors (last: {exc}); the cursor holds")
                break
            continue  # this row is searched again on the next run
        state["cursor"] += 1
        if p:
            state["proposals"][rid] = p
            taken.add(p["album"])
            found += 1
    done = state["cursor"] >= len(state["queue"])
    state["runs"].append({"date": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "from": start,
                          "to": state["cursor"], "searched": searched, "found": found, "errors": errors})
    log(f"catch-up dry run: {searched} rows searched ({start}-{state['cursor']} of {len(state['queue'])}), "
        f"{found} matched, {len(state['proposals'])} proposals so far")
    if done:
        log("catch-up dry run complete: review collector/catchup/review.md before apply")
    return done


def _cell(s):
    return str(s if s is not None else "").replace("|", "/").replace("\n", " ")


def review_md(state):
    props = state["proposals"]
    rows = sorted(props.items(), key=lambda kv: (kv[1]["how"] != "within", -(kv[1]["plays"] or 0)))
    within = sum(1 for p in props.values() if p["how"] == "within")
    held = sum(1 for p in props.values() if (p.get("rowTracks") or 0) > 0)
    lines = [
        "# Game album catch-up: dry-run review",
        "",
        f"{state['cursor']} of {len(state['queue'])} rows "
        f"without an album searched; **{len(props)} proposed matches** "
        f"({len(props) - within} exact title, {within} title-inside).",
        "",
        f"{held} of the proposals are rows that already have a tracklist from Apple's catalog. "
        "Apply skips those unless it is told to replace tracklists, because hearts and saved "
        "playlist tracks are kept by track title.",
        "",
        "Title-inside matches come first: the album's name sits inside the row's title, the looser "
        "rule, so they are the ones to read most closely. To keep a match out, add its row id to "
        "`rejected` in collector/catchup/state.json.",
        "",
        "| row id | row title | date | proposed album | album artists | tracks | plays | match | row tracklist |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for rid, p in rows:
        lines.append("| " + " | ".join(_cell(x) for x in (
            rid, p["rowTitle"], p["rowDate"], p["albumTitle"], ", ".join(p["albumArtists"] or []),
            p["tracks"], f"{p['plays']:,}" if p["plays"] is not None else "", p["how"],
            p["rowTracks"] if p.get("rowTracks") is not None else "never checked")) + " |")
    return "\n".join(lines) + "\n"


def apply(releases, state, album_fn, itunes_fn, tracks_dir, games_state, playlist_fn=None, songs_pins=None,
          log=print):
    """Attach each reviewed proposal still standing. A row with no tracklist
    takes the album outright; a row that has one (from Apple's catalog)
    takes it only when every title on its list is on the album's
    (collect.attach_album_keeping_titles), else it goes to the tracklist
    review in `games_state` with the titles that would be lost."""
    by_id = {r["id"]: r for r in releases}
    claimed = collect.claimed_albums(releases)
    rejected = set(state["rejected"])
    done = set(state["applied"])
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    applied = kept = reviewed = stale = 0
    for rid, p in state["proposals"].items():
        if rid in rejected or rid in done:
            continue
        r = by_id.get(rid)
        if r is None or r.get("retired") or r.get("ytmAlbumUrl") or p["album"] in claimed:
            stale += 1
            continue
        had = (r.get("tracksN") or 0) > 0
        try:
            lost = collect.attach_album_keeping_titles(r, p["album"], p["albumTitle"], album_fn, tracks_dir,
                                                       playlist_fn, songs_pins)
        except Exception as exc:
            log(f"::warning::{rid}: album page failed ({exc}); left for the next apply")
            continue
        if lost:
            collect.note_review(games_state, r, p["album"], p["albumTitle"], lost, "catch-up", today)
            reviewed += 1
            continue
        if not r.get("art") and p.get("art"):
            r["art"] = p["art"]
        if not r.get("composers") and p.get("composers"):
            r["composers"] = list(p["composers"])
        claimed.add(p["album"])
        state["applied"].append(rid)
        applied += 1
        kept += had
    log(f"catch-up apply: {applied} albums attached ({applied - kept} rows had no tracklist, {kept} kept every "
        f"title of their Apple tracklist), {reviewed} to the tracklist review (titles would be lost), "
        f"{stale} stale (row or album changed since the review), {len(rejected)} rejected")
    return applied


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["dry-run", "apply"])
    ap.add_argument("--cap", type=int, default=DRY_RUN_CAP)
    args = ap.parse_args(argv)
    state_path = CATCHUP_DIR / "state.json"
    state = load_state(state_path)
    data = collect.load_data(collect.DATA_PATH)
    releases = data["releases"]
    if args.step == "dry-run":
        dry_run(releases, state, collect.ytm_resolve, collect.ytm_album, cap=args.cap)
        save_state(state, state_path)
        (CATCHUP_DIR / "review.md").write_text(review_md(state), encoding="utf-8")
        return 0
    before = json.dumps(releases, sort_keys=True, ensure_ascii=False)
    games_path = collect.ROOT / "collector" / "game-recheck-state.json"
    games_state = collect.load_game_recheck(games_path)
    apply(releases, state, collect.ytm_album, collect.catalog_tracks, collect.DATA_PATH.parent / "tracks",
          games_state, playlist_fn=collect.ytm_playlist,
          songs_pins=collect.screen_override_sets(collect.load_screen_overrides())["songs"])
    save_state(state, state_path)
    collect.save_game_recheck(games_state, games_path)
    if json.dumps(releases, sort_keys=True, ensure_ascii=False) != before:
        data["updatedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        collect.DATA_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
