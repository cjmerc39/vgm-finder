"""Same-name games of different eras must not share a tracklist or a
composer: the fallbacks and the Wikidata step check the year."""
import collect
import fill_composers


def test_era_ok_wants_the_games_years_or_a_known_composer():
    assert collect.era_ok({"year": 2006, "artists": []}, 2005)
    assert not collect.era_ok({"year": 2018, "artists": ["Bear McCreary"]}, 2005, ["Gerard Marino"])
    assert collect.era_ok({"year": 2020, "artists": ["Bobby Prince"]}, 1993, ["Bobby Prince"])  # a late reissue by the composer
    assert collect.era_ok({"year": 2020, "artists": ["Gerard Marino & Ron Fish"]}, 2005, ["Gerard Marino"])
    assert not collect.era_ok({"year": None, "artists": ["Someone"]}, 2005)  # no year, no composer: nothing
    assert collect.era_ok({"year": 2018, "artists": []}, None)  # no year on the row: as before


def test_the_fallback_skips_an_album_of_another_era_and_takes_one_that_fits():
    loaded = []

    def album(year, name):
        return {"year": year, "artists": [], "load": lambda: loaded.append(name) or [{"title": name}]}
    got = collect._first_fit(iter([album(2018, "new"), album(2005, "old")]), 2005, [])
    assert got == [{"title": "old"}] and loaded == ["old"]  # the 2018 album is never even read
    assert collect._first_fit(iter([album(2018, "new")]), 2005, []) is None


def test_fill_tracks_hands_the_rows_year_and_composers_to_the_fallback(tmp_path):
    seen = {}

    def catalog(query, year=None, composers=()):
        seen.update(query=query, year=year, composers=list(composers))
        return None
    r = {"id": "god-of-war", "title": "God of War Soundtrack", "medium": "game", "game": "God of War",
         "date": "2018-04-20", "composers": ["Bear McCreary"], "ytmAlbumUrl": None}
    collect.fill_tracks([r], None, catalog, tracks_dir=tmp_path, songs_pins={})
    assert seen == {"query": "God of War soundtrack", "year": 2018, "composers": ["Bear McCreary"]} and r["tracksN"] == 0


def test_wikidata_takes_the_link_whose_release_year_fits_the_row():
    doom = {"id": "doom", "date": "1993-12-10"}
    found = {"doom--2": ["Mick Gordon"], "doom": ["Bobby Prince"]}
    years = {"doom--2": {2016}, "doom": {1993}}
    assert fill_composers.wikidata_pick(doom, ["doom--2", "doom"], found, years) == "doom"
    assert fill_composers.wikidata_pick(doom, ["doom--2"], {"doom--2": ["Mick Gordon"]}, {"doom--2": {2016}}) is None
    assert fill_composers.wikidata_pick(doom, ["doom"], {"doom": ["Bobby Prince"]}, {}) == "doom"  # undated, one link
    assert fill_composers.wikidata_pick(doom, ["doom--2", "doom"], found, {}) is None  # two links, nothing to tell them apart


import json  # noqa: E402

import era_review  # noqa: E402


def _row(rid, game, date, album=False):
    return {"id": rid, "title": game + " Soundtrack", "game": game, "date": date, "medium": "game",
            "ytmAlbumUrl": f"https://music.youtube.com/browse/MPREb_{rid}" if album else None}


def test_pairs_are_found_from_the_track_files_even_when_the_names_differ(tmp_path):
    rows = [_row("evil-genius", "Evil Genius", "2004-09-28"), _row("evil-genius-2", "Evil Genius 2", "2021-03-30"),
            _row("other", "Other", "2020-01-01")]
    same = [{"title": t} for t in ("Main Theme", "From Max With Love", "Zalika", "Track 1", "Track 2")]
    for rid, tracks in (("evil-genius", same), ("evil-genius-2", same), ("other", [{"title": t} for t in "abcde"])):
        (tmp_path / f"{rid}.json").write_text(json.dumps(tracks), encoding="utf-8")
        next(r for r in rows if r["id"] == rid)["tracksN"] = len(tracks)
    assert era_review.find_pairs(rows, tmp_path) == {("evil-genius", "evil-genius-2"): (3, 3)}  # "Track 1" is not a title


def test_the_album_owner_keeps_and_the_other_era_is_cleared():
    gow, old = _row("god-of-war", "God of War", "2018-04-20"), _row("god-of-war-2005", "God of War", "2005-03-22", True)
    v = era_review.judge_pair(gow, old, {"kind": "fallback", "title": "God of War (2005)", "year": 2005, "holds": 1.0},
                              {"kind": "album"}, {})
    assert v["god-of-war-2005"][0] == "keep" and v["god-of-war"][0] == "clear"


def test_same_era_rows_keep_unless_the_list_is_named_for_the_other_game():
    adv = _row("sonic-rush-adventure", "Sonic Rush Adventure", "2007-09-13", True)
    rush = _row("sonic-rush", "Sonic Rush", "2005-11-15")
    v = era_review.judge_pair(rush, adv, {"kind": "fallback", "title": "Sonic Rush Adventure (Original Soundtrack)",
                                          "year": 2007, "holds": 0.94}, {"kind": "album"}, {})
    assert v["sonic-rush"][0] == "clear"
    dup = _row("the-precinct", "The Precinct", "2025-05-13")
    own = _row("the-precinct-game", "The Precinct", "2025-05-13", True)
    v = era_review.judge_pair(dup, own, {"kind": "fallback", "title": None}, {"kind": "album"}, {})
    assert v["the-precinct"][0] == "keep"  # a duplicate row: the merge plan's business, not this one's


def test_a_fallback_list_goes_to_the_row_its_album_names_and_a_cover_album_to_neither():
    a, b = _row("resident-evil-4", "Resident Evil 4", "2005-01-11"), _row("resident-evil-4-2023", "Resident Evil 4", "2023-03-24")
    src = {"kind": "fallback", "title": "RESIDENT EVIL 4 (Original Soundtrack)", "year": 2023, "artists": [], "holds": 1.0}
    v = era_review.judge_pair(a, b, src, src, {})
    assert v == {"resident-evil-4": ("clear", v["resident-evil-4"][1]), "resident-evil-4-2023": ("keep", v["resident-evil-4-2023"][1])}
    piano = dict(src, title="Super Mario Bros. Soundtracks for Piano: Played by Daigoro789", year=2014)
    v = era_review.judge_pair(_row("mario-bros", "Mario Bros.", "1983-07-14"), _row("super-mario-bros", "Super Mario Bros.", "1985-09-13"),
                              piano, piano, {})
    assert {x[0] for x in v.values()} == {"clear"}
    fr = _row("pokémon-firered-version", "Pokémon FireRed Version", "2004-01-29")
    lg = _row("pokémon-leafgreen-version", "Pokémon LeafGreen Version", "2004-01-29")
    coll = dict(src, title="Pokémon FireRed & Pokémon LeafGreen: Super Music Collection", year=2013)
    assert {x[0] for x in era_review.judge_pair(fr, lg, coll, coll, {}).values()} == {"keep"}
