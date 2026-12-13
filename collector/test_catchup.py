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
