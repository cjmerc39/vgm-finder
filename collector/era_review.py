"""Era review: tracklists and composers copied between same-name games of
different eras (God of War 2005 and 2018). A dry run: it reads the catalog,
asks the fallback catalogs which album each copied list came from, and
writes collector/era-review.md plus collector/era-plan.json. No row changes.

Pairs are found from the track files themselves, not from names (Evil
Genius and Evil Genius 2 share one list): two live game rows whose lists
share 80% or more of their titles, numbered placeholders ("Track 1", "P3")
left out. For each row the list's source is its own YouTube Music album,
or the album the fallbacks (Apple, Deezer, MusicBrainz) take for its game
name. A row keeps its list when the source is its album, or when the
fallback album passes collect.era_ok for it (out within two years of the
game, or crediting a composer the row knows); otherwise it is cleared back
to unchecked so the next daily run looks again with the era check. A few
pairs are judged by hand (JUDGED) where the rule cannot see the reason.

  python collector/era_review.py
"""
from __future__ import annotations

import collections
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import catchup
import collect
import fill_composers

OUT_MD = collect.ROOT / "collector" / "era-review.md"
OUT_PLAN = collect.ROOT / "collector" / "era-plan.json"
SHARE = 0.8
_PLACEHOLDER = re.compile(r"^\W*(?:track|tr|bgm|m|p|part|song|disc|cd)?\W*\d+\W*$")

# pairs judged by hand, where the rule cannot see the reason: {frozenset of
# both ids: (verdict, reason)}; verdict "keep" or "clear:<row id>"
_KEEP_LE = "the Legendary Edition remasters the trilogy with its original scores; its list holds all three"
JUDGED = {
    frozenset({"fight-songs-the-music-of-team-fortress-2", "team-fortress-2"}):
        ("keep", "Fight Songs (2017) is Team Fortress 2's own score album, released ten years on"),
    frozenset({"kingdom-hearts", "kingdom-hearts-hd-1-5-2-5-remix"}):
        ("keep", "the HD 1.5 + 2.5 ReMIX collection bundles Kingdom Hearts and Kingdom Hearts II; its list holds both"),
    frozenset({"kingdom-hearts-hd-1-5-2-5-remix", "kingdom-hearts-ii"}):
        ("keep", "the HD 1.5 + 2.5 ReMIX collection bundles Kingdom Hearts and Kingdom Hearts II; its list holds both"),
    frozenset({"mass-effect", "mass-effect-2021"}):
        ("keep", "mass-effect-2021 is the Legendary Edition remaster of Mass Effect, with the original score"),
    frozenset({"mass-effect", "mass-effect-legendary-edition"}): ("keep", _KEEP_LE),
    frozenset({"mass-effect-2", "mass-effect-legendary-edition"}): ("keep", _KEEP_LE),
    frozenset({"mass-effect-3", "mass-effect-legendary-edition"}): ("keep", _KEEP_LE),
    frozenset({"mass-effect-2021", "mass-effect-legendary-edition"}): ("keep", _KEEP_LE),
    frozenset({"super-mario-3d-world", "super-mario-3d-world-2021"}):
        ("keep", "the 2021 row is Super Mario 3D World + Bowser's Fury, a re-release carrying 3D World's music"),
    frozenset({"super-mario-galaxy-2", "super-mario-galaxy-2-2025"}):
        ("keep", "the 2025 row is the Switch re-release of Super Mario Galaxy 2, with the same music"),
    frozenset({"postal", "postal-2-2003"}):
        ("keep", "the 2022 album \"Postal & Postal 2 (Original Soundtrack)\" is both games' original music"),
    frozenset({"postal-2", "postal-2-2003"}):
        ("keep", "the 2022 album \"Postal & Postal 2 (Original Soundtrack)\" is both games' original music"),
    frozenset({"resident-evil-2", "resident-evil-2-1998"}):
        ("clear:resident-evil-2", "the list is the 1998 game's (\"The Front Hall\", \"Raccoon City\"); the 2019 remake is the copy"),
    frozenset({"tony-hawk-s-pro-skater-1-2-2020", "tony-hawk-s-pro-skater-2"}):
        ("keep", "THPS2's fifteen songs are the 2000 list, and the 1 + 2 remake (63 songs) carries most of them again"),
    frozenset({"evil-genius", "evil-genius-2-world-domination"}):
        ("clear:evil-genius", "the album on evil-genius is \"Evil Genius 2: World Domination (Original Soundtrack)\"; "
                              "the list is Evil Genius 2's (see Part 2: move the album to evil-genius-2-world-domination)"),
    frozenset({"half-life-2-episode-one", "half-life-2-episode-two"}):
        ("keep", "Episode Two's 22 tracks are its 12 new ones plus Episode One's 10, as Valve released them"),
    frozenset({"hollow-knight", "hollow-knight-gods-nightmares"}):
        ("clear:hollow-knight-gods-nightmares", "the list is Hollow Knight's main score (\"Enter Hallownest\", "
                                                "\"Dirtmouth\"); Gods & Nightmares is its own album"),
}


def titles(rid, tracks_dir):
    out = set()
    for t in collect.read_tracklist(rid, tracks_dir):
        f = collect.fold_track(t.get("title"))
        if f and not _PLACEHOLDER.match(f):
            out.add(f)
    return out


def find_pairs(releases, tracks_dir, share=SHARE):
    rows = [r for r in releases if not r.get("retired") and collect._medium(r) == "game" and (r.get("tracksN") or 0) >= 3]
    sets = {r["id"]: s for r in rows if len(s := titles(r["id"], tracks_dir)) >= 3}
    index = collections.defaultdict(set)
    for rid, s in sets.items():
        for t in s:
            index[t].add(rid)
    pairs = {}
    for rid, s in sets.items():
        common = collections.Counter(o for t in s if len(index[t]) < 50 for o in index[t] if o != rid)
        for o, n in common.items():
            if n / min(len(s), len(sets[o])) >= share:
                key = tuple(sorted((rid, o)))
                pairs[key] = (n, min(len(s), len(sets[o])))
    return pairs


def source_of(r, tracks_dir, lookup=collect.catalog_source):
    """Where the row's list came from: its album, or the fallback album its
    game name finds, with year, artists and how much of the list it holds."""
    if "/browse/" in (r.get("ytmAlbumUrl") or ""):
        return {"kind": "album", "title": r.get("albumTitle") or r["title"], "url": r["ytmAlbumUrl"]}
    album = lookup(collect._query(r.get("game") or r["title"]))
    if not album:
        return {"kind": "fallback", "title": None, "year": None, "artists": [], "holds": 0}
    have = titles(r["id"], tracks_dir)
    try:
        got = {collect.fold_track(t.get("title")) for t in album["load"]()}
    except Exception:
        got = set()
    return {"kind": "fallback", "source": album.get("source"), "title": album.get("title"), "year": album.get("year"),
            "artists": album.get("artists") or [], "holds": round(len(have & got) / max(len(have), 1), 2)}


_COVER = re.compile(catchup._OLDER_BLOCK.pattern[:-3] + r"|remakes?|played by|netflix|series)\b", re.IGNORECASE)
_OST_TAIL = re.compile(r"\b(?:the )?(?:original |official |complete |extended |super )*(?:video |game )*"
                       r"(?:sound ?tracks?|ost|score|music collection|music|edition|collection)\b.*$")


def _game_key(text):
    return collect._numfold(collect.normalize_title(text or ""))


def names_game(album_title, r):
    """The fallback album is named for the row's game: its title, less
    brackets, a leading "The Music of" and trailing soundtrack words, is the
    game's name, or one of the games an "&" joins (FireRed & LeafGreen)."""
    t = re.sub(r"\(.*?\)|\[.*?\]|（.*?）", " ", album_title or "")
    t = re.sub(r"(?i)^\s*the music of\s+", "", t)
    want = re.sub(r" version$", "", _game_key(r.get("game") or r["title"]))  # Pokémon FireRed Version
    for part in re.split(r"\s*(?:&|/)\s*", t):
        k = _OST_TAIL.sub("", _game_key(part)).strip()
        if k and k == want:
            return True
    return False


def judge_pair(a, b, sa, sb, composers):
    """-> {row id: ("keep" | "clear" | "unsure", reason)} for one pair."""
    hand = JUDGED.get(frozenset({a["id"], b["id"]}))
    if hand:
        v, why = hand
        return {r["id"]: (("clear" if v == f"clear:{r['id']}" else "keep"), why) for r in (a, b)}
    ya, yb = int(a["date"][:4]), int(b["date"][:4])
    same_era = abs(ya - yb) <= collect.CATALOG_YEAR_SLACK
    aa, ab = sa["kind"] == "album", sb["kind"] == "album"
    if aa and ab:
        return {a["id"]: ("keep", "its own YouTube Music album"), b["id"]: ("keep", "its own YouTube Music album")}
    if aa or ab:
        own, other, so = (a, b, sb) if aa else (b, a, sa)
        out = {own["id"]: ("keep", "its own YouTube Music album")}
        if so.get("title") and names_game(so["title"], own) and not names_game(so["title"], other):
            out[other["id"]] = ("clear", f"its list came from \"{so['title']}\", {own['id']}'s album")
        elif not same_era:
            out[other["id"]] = ("clear", f"its list is {own['id']}'s album ({own['date'][:4]}), another era's")
        elif so.get("title") and names_game(so["title"], other):
            out[other["id"]] = ("keep", f"its own fallback album \"{so['title']}\" ({so.get('year')})")
        else:
            out[other["id"]] = ("keep", f"same game and era as {own['id']}: a duplicate row (see the duplicates plan)")
        return out
    src = sa if sa.get("title") else sb
    if not src.get("title") or (src.get("holds") or 0) < SHARE:
        return {r["id"]: ("unsure", "the fallback album that gave this list can no longer be found; left as it is")
                for r in (a, b)}
    name = f"\"{src['title']}\" ({src.get('year')})"
    if _COVER.search(src["title"]):
        return {r["id"]: ("clear", f"{name} is a cover or screen album, not the game's music") for r in (a, b)}
    na, nb = names_game(src["title"], a), names_game(src["title"], b)
    if na != nb:
        own, other = (a, b) if na else (b, a)
        return {own["id"]: ("keep", f"{name} is named for it"),
                other["id"]: ("clear", f"{name} is {own['id']}'s album, not this game's")}
    if same_era and na:
        return {r["id"]: ("keep", f"same era, and {name} is named for both") for r in (a, b)}
    out = {}
    for r in (a, b):
        y = int(r["date"][:4])
        if src.get("year") is not None and abs(src["year"] - y) <= collect.CATALOG_YEAR_SLACK:
            out[r["id"]] = ("keep", f"{name} fits {y}")
        elif collect.era_ok({"year": None, "artists": src.get("artists")}, y, composers.get(r["id"]) or []):
            out[r["id"]] = ("keep", f"{name} credits a known composer")
        else:
            out[r["id"]] = ("clear", f"{name} is another era's" if na else f"{name} is not this game's album")
    return out


def composer_fixes(releases, era, post=None):  # noqa: C901
    """Composers copied across eras. For each era pair sharing the same
    composer list, the row with its own album keeps it (the album credits
    them); the other is asked again of Wikidata with the year check, over
    every IGDB link it carries. Rows with several IGDB links whose composers
    came from Wikidata are asked again too. -> {id: {old, new, why, links}}."""
    by_id = {r["id"]: r for r in releases}
    suspects = {}
    for a, b in era:
        ca, cb = list(a.get("composers") or []), list(b.get("composers") or [])
        if ca and sorted(ca) == sorted(cb):
            # only Wikidata's credits can come from the wrong game; an album's
            # or a Steam page's own credits are that record's
            for r, o in ((a, b), (b, a)):
                if r.get("composersFrom") == "wikidata":
                    suspects[r["id"]] = f"same composers as {o['id']} ({o['date'][:4]})"
    for r in releases:
        if r.get("retired") or collect._medium(r) != "game" or r.get("composersFrom") != "wikidata":
            continue
        ss = {m.group(1) for m in (fill_composers.IGDB_GAME.search(s.get("url") or "") for s in r.get("sources") or []) if m}
        if len(ss) > 1:
            suspects.setdefault(r["id"], "composers from Wikidata, and the row carries several IGDB links")
    links = {}
    for rid in suspects:
        ss = [m.group(1) for m in (fill_composers.IGDB_GAME.search(s.get("url") or "") for s in by_id[rid].get("sources") or []) if m]
        links[rid] = list(dict.fromkeys(ss))
    years = {}
    found = fill_composers.wikidata_composers(sorted({s for ss in links.values() for s in ss}), post, years) if links else {}
    out = {}
    for rid, why in suspects.items():
        r = by_id[rid]
        pick = fill_composers.wikidata_pick(r, links[rid], found, years)
        new = fill_composers.credited(found[pick], r.get("game")) if pick else []
        old = list(r.get("composers") or [])
        if sorted(new) != sorted(old):
            out[rid] = {"old": old, "new": new, "why": why,
                        "links": {s: {"years": sorted(years.get(s, [])), "names": found.get(s, [])} for s in links[rid]}}
    return out


def era_pairs(releases):
    """Live game rows sharing a normalized game name, dated more than two years apart."""
    groups = collections.defaultdict(list)
    for r in releases:
        if not r.get("retired") and collect._medium(r) == "game" and r.get("date"):
            groups[collect._numfold(collect.normalize_title(r.get("game") or r["title"]))].append(r)
    out = []
    for rows in groups.values():
        for i, a in enumerate(rows):
            for b in rows[i + 1:]:
                if abs(int(a["date"][:4]) - int(b["date"][:4])) > collect.CATALOG_YEAR_SLACK:
                    out.append((a, b))
    return out


def preview_album(rid, url, album_fn=collect.ytm_album):
    album = album_fn(url.rsplit("/", 1)[1]) or {}
    tracks = collect.ytm_tracks_from(album)
    return {"row": rid, "album": url, "tracks": len(tracks), "plays": collect._plays_total(tracks),
            "artists": collect.album_artists_of(album), "year": album.get("year"),
            "first": [t["title"] for t in tracks[:6]]}


def wearers(by_id, tracks_dir, album_fn=collect.ytm_album):
    """Part 2 of the review: rows wearing another game's album, checked
    against the album itself. -> list of {row, album, verdict lines}."""
    def album_of(rid):
        url = by_id[rid].get("ytmAlbumUrl") or ""
        if "/browse/" not in url:
            return None
        a = album_fn(url.rsplit("/", 1)[1]) or {}
        return {"url": url, "title": a.get("title"), "year": a.get("year"), "artists": collect.album_artists_of(a),
                "titles": {collect.fold_track(t["title"]) for t in collect.ytm_tracks_from(a)}}
    out = []
    eg, eg2 = by_id.get("evil-genius"), by_id.get("evil-genius-2-world-domination")
    if eg and eg2 and (al := album_of("evil-genius")):
        have2 = titles(eg2["id"], tracks_dir)
        out.append({"head": "evil-genius (2004) wears the Evil Genius 2 album", "lines": [
            f"Its album is \"{al['title']}\" by {', '.join(al['artists'])} (YouTube Music gives no year), "
            f"{len(al['titles'])} tracks; evil-genius-2-world-domination's own list shares "
            f"{len(al['titles'] & have2)} of its {len(have2)} titles with it.",
            "**Proposal:** move the album link, album title and tracklist to `evil-genius-2-world-domination` "
            "(it has no album and no composer; it would gain James Hannigan from the album), and clear "
            "`evil-genius` back to unchecked so the 2004 game is looked up again with the era check. "
            "James Hannigan scored both games, so the 2004 row's composer stays."]})
    a, b, c = (by_id.get(i) for i in ("call-of-duty-modern-warfare-3", "call-of-duty-modern-warfare-3-2023",
                                      "call-of-duty-modern-warfare-iii-2023"))
    if a and b and c:
        tb, tc, ta = titles(b["id"], tracks_dir), titles(c["id"], tracks_dir), titles(a["id"], tracks_dir)
        al = album_of(a["id"])
        igdb = {r["id"]: [s["url"].rsplit("/", 1)[1] for s in r["sources"] if "igdb.com" in s["url"]] for r in (a, b, c)}
        out.append({"head": "Call of Duty: Modern Warfare 3", "lines": [
            f"`call-of-duty-modern-warfare-3` ({a['date'][:4]}) is right: its album is \"{al['title'] if al else '?'}\" "
            f"({al['year'] if al else '?'}, {', '.join(al['artists']) if al else '?'}), with the 2011 game's tracks "
            f"(\"Prague Hostilities\" is {'on' if collect.fold_track('Prague Hostilities') in ta else 'not on'} its list).",
            f"`call-of-duty-modern-warfare-3-2023` is a duplicate of `call-of-duty-modern-warfare-iii-2023`: same date "
            f"({b['date']}), same IGDB game ({', '.join(igdb[b['id']])} on both), and its {len(tb)} titles are "
            f"{len(tb & tc)} of the other row's {len(tc)}. It has no album; its title, \"{b['title']}\", is the 2011 "
            "album's wording, which is why it got its own id. **Confirmed.** It goes in the duplicates plan; "
            "its tracklist is the right game's, so the era review keeps it."]})
    sh, sh24 = by_id.get("silent-hill-2"), by_id.get("silent-hill2-2024")
    if sh and (al := album_of("silent-hill-2")):
        own = titles(sh["id"], tracks_dir)
        old_words = [t for t in ("White Noiz", "Promise (Reprise)", "Theme of Laura") if collect.fold_track(t) in al["titles"]]
        out.append({"head": "silent-hill-2 (2001)", "lines": [
            f"Its album is \"{al['title']}\", {al['year']}, by {', '.join(al['artists'])}, {len(al['titles'])} tracks "
            f"({'; '.join(old_words)} among them), and its list is that album's ({len(own & al['titles'])} of {len(own)} titles). "
            "**It is the 2001 original, not the remake**, so the 2001 row keeps it. The remake's album is "
            "\"SILENT HILL 2 ORIGINAL SOUNDTRACK -2024-\" (93 tracks), proposed above for `silent-hill2-2024`."
            + (f" The 2024 row's own title, \"{sh24['title']}\", is the 2001 album's name, which is how its list "
               "was copied." if sh24 else "")]})
    return out


def _cell(x):
    return str(x if x is not None else "").replace("|", "/").replace("\n", " ")


def write_md(plan, by_id, path=OUT_MD):
    clear = plan["clear"]
    review = set(plan.get("inReview") or [])
    L = ["# Era review: tracklists and composers copied between eras", "",
         "A dry run. Nothing is changed until it is signed off. "
         f"**{len(plan['pairs'])} pairs** of live game rows share 80% or more of their track titles "
         "(numbered placeholders like \"Track 1\" left out). "
         f"**{len(clear)} rows would be cleared** back to unchecked, so the next daily run looks their "
         f"tracklist up again with the new era check; **{len(plan['keep'])} rows keep** theirs; "
         f"{len(plan['unsure'])} are left as they are because the album that gave their list can no longer be found.",
         "", "Clearing a copied list is not held to the track-title rule: any ♥ on it is on another game's song.", ""]
    if review:
        L += ["Rows also waiting in collector/tracklist-review.md: " + ", ".join(f"`{r}`" for r in sorted(review)) +
              ". Clearing their list only removes the copied one; what album they then get is still your call there.", ""]
    L += ["## Rows to clear", "", "| row | date | its list belongs to | why |", "|---|---|---|---|"]
    for rid, (owner, why) in sorted(clear.items()):
        L.append(f"| `{rid}` | {by_id[rid]['date']} | {_cell(owner)} | {_cell(why)} |")
    L += ["", "## Every pair", "", "| row A | date | verdict | row B | date | verdict | shared | why |",
          "|---|---|---|---|---|---|---|---|"]
    for p in plan["pairs"]:
        a, b = p["rows"]
        va, vb = p["verdicts"][a], p["verdicts"][b]
        why = va[1] if va[1] == vb[1] else f"A: {va[1]}; B: {vb[1]}"
        L.append(f"| `{a}` | {by_id[a]['date'][:4]} | {va[0]} | `{b}` | {by_id[b]['date'][:4]} | {vb[0]} | "
                 f"{p['shared'][0]}/{p['shared'][1]} | {_cell(why)}{' (judged by hand)' if p['judged'] else ''} |")
    L += ["", "## What God of War (2018) and Silent Hill 2 (2024) would get", "",
          "With the copied list cleared, the track-title rule no longer stands in the way, so each would take "
          "the album proposed for it:", ""]
    for pv in plan["previews"]:
        L.append(f"- `{pv['row']}` → [{pv['title']}]({pv['album']}) · {pv['year']} · {', '.join(pv['artists'] or [])} · "
                 f"{pv['tracks']} tracks · {pv['plays'] or 0:,} plays · first tracks: {'; '.join(pv['first'])}")
    L += ["", "## Composers", "",
          "Wikidata is now asked with a year check over every IGDB link a row carries. The cause: a row can carry "
          "the IGDB link of a same-name game of another era (the 1993 `doom` row also carries `doom--2`, the 2016 "
          "game, picked up in a merge), and the old step used the first link it found.", "",
          "| row | date | now | would be | why | Wikidata links (years) |", "|---|---|---|---|---|---|"]
    for rid, f in sorted(plan["composers"].items()):
        links = "; ".join(f"{s} ({', '.join(map(str, v['years'])) or '?'}): {', '.join(v['names']) or '—'}"
                          for s, v in f["links"].items())
        L.append(f"| `{rid}` | {by_id[rid]['date'][:4]} | {_cell(', '.join(f['old']))} | "
                 f"{_cell(', '.join(f['new']) or '(none: cleared for the daily fill)')} | {_cell(f['why'])} | {_cell(links)} |")
    if plan.get("wearers"):
        L += ["", "## Wrong album wearers", ""]
        for w in plan["wearers"]:
            L += [f"### {w['head']}", ""] + [f"- {x}" for x in w["lines"]] + [""]
    Path(path).write_text("\n".join(L).rstrip("\n") + "\n", encoding="utf-8")


def main():
    data = collect.load_data(collect.DATA_PATH)
    releases = data["releases"]
    by_id = {r["id"]: r for r in releases}
    tracks_dir = collect.DATA_PATH.parent / "tracks"
    pairs = find_pairs(releases, tracks_dir)
    era = era_pairs(releases)
    cfix = composer_fixes(releases, era)
    composers = {r["id"]: (cfix[r["id"]]["new"] if r["id"] in cfix else list(r.get("composers") or [])) for r in releases}
    sources = {}
    if OUT_PLAN.exists():  # the fallback catalogs answer a little differently each run: reuse the last answers
        for p in json.loads(OUT_PLAN.read_text(encoding="utf-8")).get("pairs", []):
            sources.update(p.get("sources") or {})
    for a, b in pairs:
        for rid in (a, b):
            if rid not in sources:
                sources[rid] = source_of(by_id[rid], tracks_dir)
    plan = {"clear": {}, "keep": {}, "unsure": {}, "composers": cfix, "pairs": [], "previews": []}
    for (a, b), (n, of) in sorted(pairs.items()):
        verdicts = judge_pair(by_id[a], by_id[b], sources[a], sources[b], composers)
        plan["pairs"].append({"rows": [a, b], "shared": [n, of], "verdicts": verdicts,
                              "judged": frozenset({a, b}) in JUDGED, "sources": {a: sources[a], b: sources[b]}})
        for rid, (v, why) in verdicts.items():
            other = b if rid == a else a
            if v == "clear":
                plan["clear"][rid] = (other if verdicts[other][0] == "keep" else "neither row", why)
            elif v == "unsure":
                plan["unsure"][rid] = why
            else:
                plan["keep"][rid] = why
    for rid in plan["clear"]:
        plan["keep"].pop(rid, None)
        plan["unsure"].pop(rid, None)
    for rid in plan["keep"]:
        plan["unsure"].pop(rid, None)
    games = collect.load_game_recheck(collect.ROOT / "collector" / "game-recheck-state.json")
    plan["inReview"] = sorted(set(plan["clear"]) & set(games.get("review") or {}))
    for rid in ("god-of-war", "silent-hill2-2024"):
        e = (games.get("review") or {}).get(rid)
        if e:
            pv = preview_album(rid, e["album"])
            pv["title"] = e["albumTitle"]
            plan["previews"].append(pv)
    plan["wearers"] = wearers(by_id, tracks_dir)
    plan["move"] = {"evil-genius": "evil-genius-2-world-domination"}
    OUT_PLAN.write_text(json.dumps(plan, indent=1, ensure_ascii=False, default=list) + "\n", encoding="utf-8")
    write_md(plan, by_id)
    print(f"era review: {len(pairs)} pairs, {len(plan['clear'])} rows to clear, {len(plan['keep'])} kept, "
          f"{len(plan['unsure'])} unsure, {len(cfix)} composer fixes")
    return plan


if __name__ == "__main__":
    main()
