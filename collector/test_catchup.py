"""The one-time game album catch-up: a capped dry run with a cursor that
writes a review and changes no row, then an apply that attaches only what
was reviewed."""
import json

import catchup
import collect

ALBUM = {"resultType": "album", "browseId": "MPREb_cat", "year": "2019",
         "title": "Old Game (Original Soundtrack)", "artists": [{"name": "Real Composer"}],
         "thumbnails": [{"url": "https://yt3.googleusercontent.com/cat", "width": 544}]}
ALBUM_PAGE = {"artists": [{"name": "Real Composer"}], "audioPlaylistId": None,
              "tracks": [{"title": "Main Theme", "videoId": "v1", "views": "1.2M", "artists": [{"name": "Real Composer"}]},
                         {"title": "Battle", "videoId": "v2", "views": "300K", "artists": [{"name": "Real Composer"}]}]}


def row(rid, title, date, **kw):
    return {"id": rid, "title": title, "medium": "game", "game": None, "composers": [], "date": date,
            "sources": [], "ytmAlbumUrl": None, "art": None, **kw}


def resolve(q):
    return [ALBUM] if q.lower().startswith("old game") else []


def test_the_dry_run_walks_every_age_newest_first_under_the_cap_and_changes_nothing():
    rels = [row("old-game", "Old Game Soundtrack", "2019-03-01"), row("new", "New Thing", "2026-12-01"),
            row("mid", "Mid Thing", "2023-01-01"),
            row("has", "Has Album", "2026-01-01", ytmAlbumUrl="https://music.youtube.com/browse/x")]
    before = json.dumps(rels, sort_keys=True)
    state, logs = catchup.load_state("missing.json"), []
    assert not catchup.dry_run(rels, state, resolve, lambda b: ALBUM_PAGE, cap=2, log=logs.append)
    assert state["queue"] == ["new", "mid", "old-game"] and state["cursor"] == 2 and state["proposals"] == {}
    assert catchup.dry_run(rels, state, resolve, lambda b: ALBUM_PAGE, cap=2, log=logs.append)
    assert "catch-up dry run complete" in logs[-1]
    p = state["proposals"]["old-game"]
    assert p["albumTitle"] == "Old Game (Original Soundtrack)" and p["tracks"] == 2 and p["how"] == "exact"
    assert p["albumArtists"] == ["Real Composer"]
    assert json.dumps(rels, sort_keys=True) == before  # a dry run never touches a row
    md = catchup.review_md(state)
    assert "**1 proposed matches**" in md and "| old-game | Old Game Soundtrack |" in md


def test_an_album_another_row_wears_is_never_proposed():
    rels = [row("old-game", "Old Game Soundtrack", "2019-03-01"),
            row("owner", "Old Game OST", "2019-03-01", ytmAlbumUrl="https://music.youtube.com/browse/MPREb_cat")]
    state = catchup.load_state("missing.json")
    catchup.dry_run(rels, state, resolve, lambda b: ALBUM_PAGE, log=lambda m: None)
    assert state["proposals"] == {}


def test_a_search_error_leaves_the_row_for_the_next_run():
    rels = [row("old-game", "Old Game Soundtrack", "2019-03-01")]
    state = catchup.load_state("missing.json")

    def down(q):
        raise OSError("ytm down")
    catchup.dry_run(rels, state, down, lambda b: ALBUM_PAGE, log=lambda m: None)
    assert state["cursor"] == 0


def test_apply_attaches_reviewed_albums_and_keeps_every_title_or_reviews(tmp_path):
    rels = [row("old-game", "Old Game Soundtrack", "2019-03-01", tracksN=0, moods=[], moodsN=[]),
            row("kept", "Kept Soundtrack", "2019-03-01", tracksN=1, moods=["tense"]),
            row("hearted", "Hearted Soundtrack", "2019-03-01", tracksN=2),
            row("nope", "Nope Soundtrack", "2019-03-01")]
    (tmp_path / "kept.json").write_text(json.dumps([{"title": "MAIN THEME"}]), encoding="utf-8")
    (tmp_path / "hearted.json").write_text(json.dumps([{"title": "Main Theme"}, {"title": "Secret Song"}]), encoding="utf-8")
    page = lambda b: ALBUM_PAGE  # noqa: E731
    state, games = catchup.load_state("missing.json"), {}
    for rid in ("old-game", "kept", "hearted", "nope"):
        state["proposals"][rid] = {"album": f"https://music.youtube.com/browse/MPREb_{rid}",
                                   "albumTitle": "Old Game (Original Soundtrack)", "how": "exact",
                                   "albumArtists": ["Real Composer"], "composers": ["Real Composer"], "art": "a",
                                   "tracks": 2, "plays": 1, "rowTitle": rid, "rowDate": "2019", "rowTracks": None}
    state["rejected"] = ["nope"]
    logs = []
    n = catchup.apply(rels, state, page, lambda q: None, tmp_path, games, log=logs.append)
    a, k, h, x = rels
    assert n == 2 and a["ytmAlbumUrl"].endswith("MPREb_old-game") and a["tracksN"] == 2
    assert "moods" not in a and "moodsN" not in a and "moods" not in k  # the moods step tags them again
    assert (tmp_path / "old-game.json").exists() and a["composers"] == ["Real Composer"]
    assert k["ytmAlbumUrl"].endswith("MPREb_kept") and k["tracksN"] == 2  # its one title is on the album
    assert h["ytmAlbumUrl"] is None and h["tracksN"] == 2  # "Secret Song" would be lost
    assert games["review"]["hearted"]["lost"] == ["Secret Song"] and games["review"]["hearted"]["source"] == "catch-up"
    assert x["ytmAlbumUrl"] is None  # rejected in review
    assert "2 albums attached (1 rows had no tracklist, 1 kept every title" in logs[-1]
    assert catchup.apply(rels, state, page, lambda q: None, tmp_path, games, log=lambda m: None) == 0


# ---- the looser rule for older rows ----

def album(title, artists, year, bid="b"):
    return {"resultType": "album", "browseId": bid, "title": title, "year": str(year),
            "artists": [{"name": a} for a in artists], "thumbnails": [{"url": "https://yt3/x", "width": 544}]}


def page(plays):
    return lambda b: {"tracks": [{"title": "T", "videoId": "v", "views": f"{plays}", "artists": []}]}


def old_row(rid, game, date, **kw):
    return row(rid, f"{game} Soundtrack", date, game=game, **kw)


def test_older_rule_takes_label_words_and_a_composer_credit():
    r = old_row("god-of-war", "God of War", "2018-04-20", composers=["Bear McCreary"])
    p, _ = catchup.older_match(r, [album("God of War (PlayStation Soundtrack)", ["Bear McCreary"], 2018)], page(10), set())
    assert p and p["evidence"] == "composer"


def test_older_rule_takes_a_bare_name_credited_to_the_developer_years_late():
    r = old_row("half-life-2", "Half-Life 2", "2004-11-16", company="Valve", publisher="Valve Corporation")
    p, _ = catchup.older_match(r, [album("Half-Life 2", ["Valve"], 2020)], page(10), set())
    assert p and p["evidence"] == "developer/publisher"


def test_older_rule_ignores_a_bracketed_japanese_copy_of_the_title():
    r = old_row("botw", "The Legend of Zelda: Breath of the Wild", "2017-03-03", composers=["Manaka Kataoka"])
    t = "The Legend of Zelda: Breath of the Wild (Original Soundtrack)「ゼルダの伝説 ブレス オブ ザ ワイルド（オリジナル・サウンドトラック）」"
    p, _ = catchup.older_match(r, [album(t, ["maats", "Manaka Kataoka"], 2026)], page(10), set())
    assert p and p["evidence"] == "composer"


def test_older_rule_takes_plays_alone_only_with_soundtrack_wording():
    r = old_row("mass-effect", "Mass Effect", "2007-11-20")
    va = [album("Mass Effect (EA Games Soundtrack)", ["Various Artists"], 2007)]
    assert catchup.older_match(r, va, page(2_000_000), set())[0]["evidence"] == "plays"
    assert catchup.older_match(r, va, page(900_000), set())[0] is None
    bare = [album("Mass Effect", ["Someone Else"], 2007)]
    assert catchup.older_match(r, bare, page(50_000_000), set())[0] is None  # no wording: plays are not enough


def test_older_rule_refuses_covers_tributes_film_and_the_anime_album():
    r = old_row("botw", "The Legend of Zelda: Breath of the Wild", "2017-03-03", composers=["Manaka Kataoka"])
    p, why = catchup.older_match(r, [album("The Legend of Zelda: Breath of the Wild", ["The Versions"], 2017)],
                                 page(5_000_000), set())
    assert p is None and "no evidence" in why["The Legend of Zelda: Breath of the Wild"]
    p, why = catchup.older_match(r, [album("The Legend of Zelda: Breath of the Wild (Piano Covers)", ["Kataoka Fan"], 2017)],
                                 page(5_000_000), set())
    assert p is None
    n = old_row("naruto", "Naruto Shippuden: Ultimate Ninja Storm 4", "2016-02-04")
    p, why = catchup.older_match(n, [album("NARUTO SHIPPUDEN ORIGINAL SOUNDTRACK", ["Yasuharu Takanashi"], 2016)],
                                 page(300_000_000), set())
    assert p is None and why["NARUTO SHIPPUDEN ORIGINAL SOUNDTRACK"] == "name"
    s = old_row("sa", "San Andreas", "2004-10-26")
    p, _ = catchup.older_match(s, [album("San Andreas (Original Motion Picture Soundtrack)", ["Andrew Lockington"], 2015)],
                               page(5_000_000), set())
    assert p is None


def test_older_rule_keeps_a_reboot_album_with_its_own_row():
    old = old_row("god-of-war-2005", "God of War", "2005-03-22", composers=["Bear McCreary"])
    reboot = album("God of War (PlayStation Soundtrack)", ["Bear McCreary"], 2018)
    p, why = catchup.older_match(old, [reboot], page(10), set(), same_game_years=[2018])
    assert p is None and "nearer another row" in why[reboot["title"]]
    named = album("God of War (2005) (Original Soundtrack from the Video Game)", ["Gerard Marino"], 2025)
    p, _ = catchup.older_match(dict(old, composers=["Gerard Marino"]), [named], page(10), set(), same_game_years=[2018])
    assert p and p["evidence"] == "composer"  # the title names the game's year
    new = old_row("god-of-war", "God of War", "2018-04-20", composers=["Gerard Marino"])
    assert catchup.older_match(new, [named], page(10), set(), same_game_years=[2005])[0] is None


def test_older_rule_never_takes_an_album_another_row_wears_or_an_older_album():
    r = old_row("x", "Some Classic", "2010-01-01", composers=["A Composer"])
    a = album("Some Classic (Original Soundtrack)", ["A Composer"], 2010, bid="worn")
    assert catchup.older_match(r, [a], page(10), {"https://music.youtube.com/browse/worn"})[0] is None
    assert catchup.older_match(r, [album("Some Classic (Original Soundtrack)", ["A Composer"], 2005)], page(10), set())[0] is None


def test_the_older_dry_run_changes_no_row_and_writes_the_review():
    rels = [old_row("half-life-2", "Half-Life 2", "2004-11-16", company="Valve"),
            old_row("new", "Brand New", "2026-05-01")]
    before = json.dumps(rels, sort_keys=True)
    ostate, logs = {}, []
    done = catchup.older_dry_run(rels, ostate, lambda q: [album("Half-Life 2", ["Valve"], 2020)], page(10), log=logs.append)
    assert done and ostate["queue"] == ["half-life-2"] and json.dumps(rels, sort_keys=True) == before
    md = catchup.review_older_md(ostate)
    assert "**1 matches proposed**: 1 on developer/publisher" in md and "| half-life-2 |" in md


def test_older_rule_compares_words_in_order_so_numbers_stay_put():
    # the 2026 album for the new Modern Warfare 4 must not wear the 2007 Call of Duty 4 row
    r = old_row("call-of-duty-4-modern-warfare", "Call of Duty 4: Modern Warfare", "2007-11-05",
                composers=["Stephen Barton", "Harry Gregson-Williams"])
    mw4 = album("Call of Duty: Modern Warfare 4 (Original Score)", ["Stephen Barton", "Jason Graves"], 2026)
    p, why = catchup.older_match(r, [mw4], page(10), set())
    assert p is None and why[mw4["title"]] == "name"
    right = album("Call of Duty 4: Modern Warfare (Original Soundtrack)", ["Stephen Barton"], 2007)
    assert catchup.older_match(r, [right], page(10), set())[0]["evidence"] == "composer"


def test_apply_can_be_limited_to_approved_ids_from_another_proposal_set(tmp_path):
    rels = [row("a", "A Soundtrack", "2010-01-01"), row("b", "B Soundtrack", "2010-01-01")]
    props = {rid: {"album": f"https://music.youtube.com/browse/MPREb_{rid}", "albumTitle": f"{rid.upper()} (OST)",
                   "composers": [], "art": None} for rid in ("a", "b")}
    state, games, logs = catchup.load_state("missing.json"), {}, []
    n = catchup.apply(rels, state, lambda b: ALBUM_PAGE, lambda q: None, tmp_path, games, log=logs.append,
                      proposals=props, only={"a"}, label="older")
    assert n == 1 and rels[0]["ytmAlbumUrl"].endswith("MPREb_a") and rels[1]["ytmAlbumUrl"] is None
    assert logs[-1].startswith("older apply: 1 albums attached") and state["applied"] == ["a"]
