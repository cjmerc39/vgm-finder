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

  older     A dry run only, for rows dated before 2026: the looser rule in
            older_match (see its docstring) over every such row still
            without an album, results kept in collector/catchup/older-state.json
            and the matches written to collector/catchup/review-older.md,
            weakest evidence first. No row changes.
  older-apply  After sign-off: applies the older proposals whose ids are
            listed under "approved" in older-state.json, by the same rules
            as apply (track titles kept or the tracklist review).

  python collector/catchup.py dry-run --cap 400
  python collector/catchup.py apply
  python collector/catchup.py older --cap 1500
  python collector/catchup.py older-apply
"""
from __future__ import annotations

import argparse
import json
import re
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
          log=print, proposals=None, only=None, label="catch-up"):
    """Attach each reviewed proposal still standing. A row with no tracklist
    takes the album outright; a row that has one (from Apple's catalog)
    takes it only when every title on its list is on the album's
    (collect.attach_album_keeping_titles), else it goes to the tracklist
    review in `games_state` with the titles that would be lost.
    `proposals` defaults to the dry run's; `only`, when given, limits the
    apply to those row ids (the older pass applies only what was approved)."""
    by_id = {r["id"]: r for r in releases}
    claimed = collect.claimed_albums(releases)
    rejected = set(state["rejected"])
    done = set(state["applied"])
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    applied = kept = reviewed = stale = 0
    for rid, p in (state["proposals"] if proposals is None else proposals).items():
        if rid in rejected or rid in done or (only is not None and rid not in only):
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
            collect.note_review(games_state, r, p["album"], p["albumTitle"], lost, label, today)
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
    log(f"{label} apply: {applied} albums attached ({applied - kept} rows had no tracklist, {kept} kept every "
        f"title of their Apple tracklist), {reviewed} to the tracklist review (titles would be lost), "
        f"{stale} stale (row or album changed since the review), {len(rejected)} rejected")
    return applied


# ---------------- the looser rule for older rows (dry run only) ----------------

OLDER_BEFORE = "2026"
OLDER_PLAYS_FLOOR = 1_000_000
# words an older album title adds without naming different music: platform and label names
_OLDER_IGNORE = collect._TOKENS_OK | {"playstation", "xbox", "nintendo", "switch", "ps1", "ps2", "ps3", "ps4",
                                     "ps5", "pc", "steam", "ea", "games", "sound", "track", "tracks", "with"}
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_CJK_GROUP = re.compile(r"[「『【〔（(][^」』】〕）)]*[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af][^」』】〕）)]*[」』】〕）)]")
_OLDER_BLOCK = re.compile(r"\b(covers?|tribute|remix(es|ed)?|medley|lullab\w*|lo-?fi|8-?bit|chill|movie|motion picture"
                          r"|film|anime|animation|tv series|orchestrat\w*|piano|acoustic|unofficial|inspired"
                          r"|playlist|arrange\w*|fan)\b", re.IGNORECASE)
_CORP = re.compile(r"\b(corporation|corp|inc|ltd|llc|co|entertainment|studios?|games|interactive|software"
                   r"|productions|music)\b")


def _older_words(title, year=None):
    """The title's words in order, less the ignored ones: order counts, so a
    number must sit where the game's does (Call of Duty 4: Modern Warfare is
    not Call of Duty: Modern Warfare 4)."""
    t = _CJK_GROUP.sub(" ", title)
    words = collect._numfold(collect.normalize_title(t)).split()
    out = []
    for w in words:
        if w in _OLDER_IGNORE or w == "i" or _CJK.search(w):
            continue
        if year and re.fullmatch(r"(19|20)\d\d", w) and abs(int(w) - year) <= 1:
            continue  # "God of War (2005)" on the 2005 game names its year, not other music
        out.append(w)
    return tuple(out)


def _maker(name):
    return " ".join(_CORP.sub(" ", collect.normalize_title(name or "")).split())


def older_match(row, results, album_fn, taken, same_game_years=()):
    """The looser rule for rows dated before 2026. Classic albums carry words
    the strict rule refuses ("God of War (PlayStation Soundtrack)", "Mass
    Effect (EA Games Soundtrack)"), a Japanese copy of the title (Breath of
    the Wild), no soundtrack wording at all ("Half-Life 2" by Valve), and
    upload years far from the game's. Accepted when all hold:
      name      the album's words in order, less platform and label words
                and any bracketed Japanese, Chinese or Korean copy, equal the
                game's (a number must sit in the same place);
      clean     the collector's own album checks pass (covers acts, film and
                stage wording, self-credits) and the title carries no cover,
                tribute, remix, arrangement, piano, orchestrated, lo-fi,
                anime, film or fan wording;
      era       the album is not older than the game by more than 2 years,
                an album naming a year in its title must name the game's,
                and one uploaded long after goes to the row nearest its year
                among rows of the same game (a reboot keeps its own);
      evidence  a credited artist is one of the row's composers, or is the
                row's developer or publisher, or the album has 1,000,000+
                plays; an album without soundtrack wording needs one of the
                first two.
    -> a proposal dict, or (None, reasons by album title)."""
    game = row.get("game") or row["title"]
    year = int(row["date"][:4])
    want = _older_words(game, year)
    composers = {collect.normalize_title(c) for c in row.get("composers") or []}
    makers = {_maker(m) for m in (row.get("company"), row.get("publisher")) if m} - {""}
    why = {}
    for r in results or []:
        title = r.get("title", "")
        if r.get("resultType") != "album" or not r.get("browseId"):
            continue
        url = "https://music.youtube.com/browse/" + r["browseId"]
        if not want or _older_words(title, year) != want:
            why[title] = "name"
            continue
        if url in taken:
            why[title] = "album worn by another row"
            continue
        if _OLDER_BLOCK.search(title):
            why[title] = "cover/tribute/arrangement/film wording"
            continue
        wording = bool(collect._SOUNDTRACKY.search(_CJK_GROUP.sub(" ", title)))
        hit = collect._hit_from(r) if wording else collect._hit_from(dict(r, title=title + " (Original Soundtrack)"))
        if not hit:
            why[title] = "collector album checks (covers act, film wording or self-credit)"
            continue
        ay = int(r["year"]) if str(r.get("year") or "").isdigit() else None
        if ay is not None and ay < year - 2:
            why[title] = f"album ({ay}) older than the game"
            continue
        named = [int(y) for y in re.findall(r"\b((?:19|20)\d\d)\b", title)]
        if named and not any(abs(y - year) <= 1 for y in named):
            why[title] = f"album names another year ({named[0]})"
            continue
        if not named and ay is not None and ay > year + 2 and any(abs(y - ay) < abs(year - ay) for y in same_game_years):
            why[title] = f"album ({ay}) nearer another row of the same game"
            continue
        artists = [a["name"] for a in r.get("artists", []) if a.get("name")]
        ev = None
        if any(collect.normalize_title(a) in composers for a in artists):
            ev = "composer"
        elif any(_maker(a) and _maker(a) in makers for a in artists):
            ev = "developer/publisher"
        album = album_fn(r["browseId"]) or {}
        tracks = collect.ytm_tracks_from(album)
        plays = collect._plays_total(tracks)
        if ev is None and wording and (plays or 0) >= OLDER_PLAYS_FLOOR:
            ev = "plays"
        if ev is None:
            why[title] = "no evidence (no known composer or maker credited, plays under 1M or no soundtrack wording)"
            continue
        return {"album": url, "albumTitle": title, "evidence": ev, "albumYear": ay,
                "albumArtists": collect.album_artists_of(album) or artists, "composers": hit["composers"],
                "art": hit["art"], "tracks": len(tracks), "plays": plays, "rowTitle": row["title"],
                "rowDate": row.get("date"), "rowTracks": row.get("tracksN")}, why
    return None, why


def _slim(results):
    return [{"title": r.get("title"), "browseId": r.get("browseId"), "year": r.get("year"),
             "resultType": r.get("resultType"), "artists": [{"name": a.get("name")} for a in r.get("artists") or []],
             "thumbnails": [{"url": t.get("url"), "width": t.get("width")} for t in (r.get("thumbnails") or [])[-1:]]}
            for r in results or []]


def older_dry_run(releases, ostate, resolve, album_fn, skip=(), cap=1500, log=print):
    """Search every albumless game row dated before 2026 and judge it with
    older_match. Search results are kept so the rule can be judged again
    without searching. Changes no row."""
    if not ostate.get("queue"):
        ostate["queue"] = [rid for rid in candidates(releases)
                           if (next(r for r in releases if r["id"] == rid).get("date") or "9") < OLDER_BEFORE]
        ostate["cursor"] = 0
    ostate.setdefault("results", {})
    by_id = {r["id"]: r for r in releases}
    years = {}
    for r in releases:
        if collect._medium(r) == "game" and not r.get("retired") and r.get("date"):
            years.setdefault(collect.normalize_title(r.get("game") or r["title"]), []).append((r["id"], int(r["date"][:4])))
    searched = errors = 0
    while ostate["cursor"] < len(ostate["queue"]) and searched < cap:
        rid = ostate["queue"][ostate["cursor"]]
        r = by_id.get(rid)
        if r is None or r.get("retired") or r.get("ytmAlbumUrl") or rid in skip:
            ostate["cursor"] += 1
            continue
        searched += 1
        try:
            ostate["results"][rid] = _slim(resolve(collect._query(r["title"])))
        except Exception as exc:
            errors += 1
            if errors >= 5:
                log(f"::warning::older pass stopped after 5 search errors (last: {exc}); the cursor holds")
                break
            continue
        ostate["cursor"] += 1
    done = ostate["cursor"] >= len(ostate["queue"])
    log(f"older pass: {searched} rows searched ({ostate['cursor']} of {len(ostate['queue'])})")
    judge_older(releases, ostate, album_fn, years, skip, log)
    if done:
        log("older pass complete: review collector/catchup/review-older.md; nothing is applied")
    return done


def judge_older(releases, ostate, album_fn, years, skip=(), log=print):
    by_id = {r["id"]: r for r in releases}
    taken = set(collect.claimed_albums(releases))
    props = {}
    order = sorted(ostate["results"], key=lambda rid: ((by_id.get(rid) or {}).get("date") or "", rid), reverse=True)
    for rid in order:
        r = by_id.get(rid)
        if r is None or r.get("retired") or r.get("ytmAlbumUrl") or rid in skip:
            continue
        same = [y for i, y in years.get(collect.normalize_title(r.get("game") or r["title"]), []) if i != rid]
        try:
            p, _ = older_match(r, ostate["results"][rid], album_fn, taken, same)
        except Exception:
            continue
        if p:
            props[rid] = p
            taken.add(p["album"])
    ostate["proposals"] = props
    log(f"older pass: {len(props)} matches proposed from {len(ostate['results'])} rows searched")


_EV_ORDER = {"plays": 0, "developer/publisher": 1, "composer": 2}


def review_older_md(ostate, rejected=()):
    props = ostate.get("proposals") or {}
    by_ev = {}
    for p in props.values():
        by_ev[p["evidence"]] = by_ev.get(p["evidence"], 0) + 1
    rows = sorted(props.items(), key=lambda kv: (_EV_ORDER[kv[1]["evidence"]], kv[1]["plays"] or 0))
    lines = ["# Older albums: looser-rule dry run", "",
             f"{len(ostate.get('results') or {})} game rows dated before 2026 without an album were searched; "
             f"**{len(props)} matches proposed**: " + ", ".join(f"{n} on {k}" for k, n in
                                                                sorted(by_ev.items(), key=lambda kv: _EV_ORDER[kv[0]])) + ".",
             "", "Nothing is applied. The rule: the album's words in order, less platform and label words and any "
             "bracketed Japanese, Chinese or Korean copy, equal the game's; no cover, tribute, remix, "
             "arrangement, piano, orchestrated, lo-fi, anime, film or fan wording; not older than the "
             "game; and evidence: a credited artist is the row's composer or its developer or publisher, "
             "or 1,000,000+ plays. Looser matches come first: plays alone, then developer or publisher, "
             "then composer.", "",
             "| row id | row title | date | proposed album | album artists | album year | tracks | plays | evidence | row tracklist |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for rid, p in rows:
        mark = " (rejected earlier)" if rid in rejected else ""
        lines.append("| " + " | ".join(_cell(x) for x in (
            rid + mark, p["rowTitle"], p["rowDate"], p["albumTitle"], ", ".join(p["albumArtists"] or []),
            p["albumYear"], p["tracks"], f"{p['plays']:,}" if p["plays"] is not None else "", p["evidence"],
            p["rowTracks"] if p.get("rowTracks") is not None else "never checked")) + " |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["dry-run", "apply", "older", "older-apply"])
    ap.add_argument("--cap", type=int, default=DRY_RUN_CAP)
    args = ap.parse_args(argv)
    state_path = CATCHUP_DIR / "state.json"
    state = load_state(state_path)
    data = collect.load_data(collect.DATA_PATH)
    releases = data["releases"]
    if args.step == "older-apply":
        ostate = json.loads((CATCHUP_DIR / "older-state.json").read_text(encoding="utf-8"))
        games_path = collect.ROOT / "collector" / "game-recheck-state.json"
        games_state = collect.load_game_recheck(games_path)
        before = json.dumps(releases, sort_keys=True, ensure_ascii=False)
        apply(releases, state, collect.ytm_album, collect.catalog_tracks, collect.DATA_PATH.parent / "tracks",
              games_state, playlist_fn=collect.ytm_playlist,
              songs_pins=collect.screen_override_sets(collect.load_screen_overrides())["songs"],
              proposals=ostate.get("proposals") or {}, only=set(ostate.get("approved") or []), label="older")
        save_state(state, state_path)
        collect.save_game_recheck(games_state, games_path)
        if json.dumps(releases, sort_keys=True, ensure_ascii=False) != before:
            data["updatedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            collect.DATA_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return 0
    if args.step == "older":
        opath = CATCHUP_DIR / "older-state.json"
        try:
            ostate = json.loads(opath.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            ostate = {}
        games = collect.load_game_recheck(collect.ROOT / "collector" / "game-recheck-state.json")
        skip = set(games.get("review") or {})  # already matched, waiting on the track-title review
        older_dry_run(releases, ostate, collect.ytm_resolve, collect.ytm_album, skip=skip, cap=args.cap)
        opath.write_text(json.dumps(ostate, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        (CATCHUP_DIR / "review-older.md").write_text(review_older_md(ostate, state["rejected"]), encoding="utf-8")
        return 0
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
