"""The game rechecks: the resolver searches newest first and backs off rows
it keeps missing, and a tracklist check that found nothing is tried again
on a slow schedule."""
import json
from datetime import datetime, timedelta, timezone

import collect

NOW = datetime(2026, 12, 13, 10, 0, 0, tzinfo=timezone.utc)
ALBUM = {"resultType": "album", "browseId": "MPREb_new", "year": "2026",
         "title": "Newest Game (Original Soundtrack)", "artists": [{"name": "A Composer"}],
         "thumbnails": [{"url": "https://yt3.googleusercontent.com/new", "width": 544}]}


def row(title, date, **kw):
    return {"id": collect.slugify(title), "title": title, "medium": "game", "game": None, "composers": [],
            "date": date, "sources": [], "ytmSearchUrl": "x", "ytmAlbumUrl": None, "art": None, **kw}


def asking(log, albums=()):
    def resolve(query):
        log.append(query)
        return [a for a in albums if query.lower().startswith(a["title"].split(" (")[0].lower())]
    return resolve


def test_the_resolver_searches_newest_first_whatever_the_file_order():
    rows = [row(f"Game {d} Soundtrack", f"2026-12-{d:02d}") for d in (1, 9, 4, 12, 7)]
    asked = []
    collect.resolve_albums(rows, asking(asked), NOW, cap=3, state={})
    assert asked == [collect._query(f"Game {d} Soundtrack") for d in (12, 9, 7)]


def test_a_missed_row_backs_off_so_the_cap_reaches_the_rest():
    rows = [row(f"Game {d} Soundtrack", f"2026-12-{d:02d}") for d in range(1, 7)]
    state, asked = {}, []
    collect.resolve_albums(rows, asking(asked), NOW, cap=3, state=state)
    assert len(asked) == 3 and set(state["resolve"]) == {r["id"] for r in rows[3:]}
    asked.clear()
    collect.resolve_albums(rows, asking(asked), NOW, cap=3, state=state)  # same day: the missed three wait
    assert asked == [collect._query(f"Game {d} Soundtrack") for d in (3, 2, 1)]
    asked.clear()
    collect.resolve_albums(rows, asking(asked), NOW + timedelta(days=1), cap=10, state=state)
    assert len(asked) == 6  # a day later every first miss is due again
    assert all(e["n"] == 2 for e in state["resolve"].values())
    asked.clear()
    collect.resolve_albums(rows, asking(asked), NOW + timedelta(days=2), cap=10, state=state)
    assert asked == []  # a second miss waits two days
    asked.clear()
    collect.resolve_albums(rows, asking(asked), NOW + timedelta(days=3), cap=10, state=state)
    assert len(asked) == 6


def test_the_backoff_never_grows_past_its_ceiling():
    e = {"last": "2026-01-01", "n": 40}
    assert not collect._resolve_due(e, datetime(2026, 1, 16).date())
    assert collect._resolve_due(e, datetime(2026, 1, 17).date())


def test_a_match_clears_the_backoff_and_fills_the_row():
    r = row("Newest Game Soundtrack", "2026-12-10")
    state = {"resolve": {r["id"]: {"last": "2026-12-01", "n": 3}}}
    looked, filled = collect.resolve_albums([r], asking([], [ALBUM]), NOW, state=state)
    assert (looked, filled) == (1, 1) and r["ytmAlbumUrl"].endswith("MPREb_new") and state["resolve"] == {}


PAGE = {"audioPlaylistId": None, "tracks": [
    {"title": "Pokémon Theme", "videoId": "v1", "views": "2M", "artists": [{"name": "A Composer"}]},
    {"title": "battle!", "videoId": "v2", "views": "1M", "artists": [{"name": "A Composer"}]},
    {"title": "Ending", "videoId": "v3", "views": "5K", "artists": [{"name": "A Composer"}]}]}


def _apple(tmp_path, rid, titles):
    (tmp_path / f"{rid}.json").write_text(json.dumps([{"title": t, "plays": None} for t in titles]), encoding="utf-8")


def test_a_tracklist_whose_every_title_is_kept_takes_the_album(tmp_path):
    r = row("Newest Game Soundtrack", "2026-12-10", tracksN=2, game="Newest Game", moods=["tense"])
    _apple(tmp_path, r["id"], ["POKEMON THEME", "Battle!"])  # case and accents differ: the app's fold() matches them
    state = {}
    looked, filled = collect.resolve_albums([r], asking([], [ALBUM]), NOW, state=state, album_fn=lambda b: PAGE,
                                            tracks_dir=tmp_path, songs_pins={})
    assert filled == 1 and r["ytmAlbumUrl"].endswith("MPREb_new") and r["tracksN"] == 3 and "moods" not in r
    assert [t["title"] for t in json.loads((tmp_path / f"{r['id']}.json").read_text(encoding="utf-8"))][0] == "Pokémon Theme"
    assert state["retag"] == [r["id"]] and state["review"] == {}


def test_a_tracklist_that_would_lose_a_title_is_left_and_reviewed(tmp_path):
    r = row("Newest Game Soundtrack", "2026-12-10", tracksN=2, game="Newest Game")
    _apple(tmp_path, r["id"], ["Pokemon Theme", "Hidden Track"])
    state = {}
    looked, filled = collect.resolve_albums([r], asking([], [ALBUM]), NOW, state=state, album_fn=lambda b: PAGE,
                                            tracks_dir=tmp_path, songs_pins={})
    assert filled == 0 and r["ytmAlbumUrl"] is None and r["tracksN"] == 2
    e = state["review"][r["id"]]
    assert e["lost"] == ["Hidden Track"] and e["album"].endswith("MPREb_new") and e["source"] == "resolver"
    assert "Hidden Track" in collect.tracklist_review_md(state)
    asked = []
    collect.resolve_albums([r], asking(asked, [ALBUM]), NOW + timedelta(days=5), state=state, album_fn=lambda b: PAGE,
                           tracks_dir=tmp_path)
    assert asked == []  # a reviewed row waits for a person, not the resolver


def test_without_an_album_reader_a_tracklist_is_never_swapped_blind():
    r = row("Newest Game Soundtrack", "2026-12-10", tracksN=12, game="Newest Game")
    collect.resolve_albums([r], asking([], [ALBUM]), NOW)
    assert r["ytmAlbumUrl"] is None and r["tracksN"] == 12


def test_rows_held_by_the_old_rule_get_the_title_rule_once(tmp_path):
    keep = row("Keep Soundtrack", "2026-12-01", tracksN=1)
    lose = row("Lose Soundtrack", "2026-12-01", tracksN=1)
    _apple(tmp_path, keep["id"], ["Ending"])
    _apple(tmp_path, lose["id"], ["Gone"])
    state = {"held": {keep["id"]: {"album": "https://music.youtube.com/browse/MPREb_k", "albumTitle": "Keep (OST)"},
                      lose["id"]: {"album": "https://music.youtube.com/browse/MPREb_l", "albumTitle": "Lose (OST)"}}}
    assert collect.settle_held([keep, lose], state, lambda b: PAGE, "2026-12-13", tmp_path, songs_pins={}) == (1, 1)
    assert keep["ytmAlbumUrl"].endswith("MPREb_k") and keep["tracksN"] == 3 and lose["ytmAlbumUrl"] is None
    assert state["held"] == {} and state["review"][lose["id"]]["lost"] == ["Gone"] and state["retag"] == [keep["id"]]


def test_fold_track_matches_the_app():
    # index.html: s.toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g, '')
    assert collect.fold_track("Pokémon THEME") == "pokemon theme"
    assert collect.fold_track("Ōkami – Été") == "okami – ete"
    assert collect.fold_track("Battle!") != collect.fold_track("Battle")  # punctuation counts, as in the app


def _empty(rid, date, game="Some Game"):
    return {"id": rid, "title": rid, "medium": "game", "game": game, "date": date, "sources": [],
            "ytmAlbumUrl": None, "tracksN": 0}


def test_an_empty_tracklist_is_tried_again_every_thirty_days(tmp_path):
    r = _empty("a", "2026-06-01")
    state, calls = {}, []

    def itunes(q):
        calls.append(q)
        return None
    looked, gained = collect.retry_empty_tracks([r], state, NOW, None, itunes, tracks_dir=tmp_path, songs_pins={})
    assert (looked, gained) == (1, 0) and r["tracksN"] == 0 and state["tracks"]["a"] == "2026-12-13"
    collect.retry_empty_tracks([r], state, NOW + timedelta(days=29), None, itunes, tracks_dir=tmp_path, songs_pins={})
    assert len(calls) == 1
    collect.retry_empty_tracks([r], state, NOW + timedelta(days=30), None, itunes, tracks_dir=tmp_path, songs_pins={})
    assert len(calls) == 2


def test_the_retry_writes_tracks_it_finds_and_forgets_the_row(tmp_path):
    r = _empty("b", "2026-06-01")
    state = {}
    tracks = [{"title": "Theme", "plays": None, "videoId": None}]
    looked, gained = collect.retry_empty_tracks([r], state, NOW, None, lambda q: tracks, tracks_dir=tmp_path,
                                                songs_pins={})
    assert (looked, gained) == (1, 1) and r["tracksN"] == 1 and state["retag"] == ["b"]  # old: tagged by name
    assert json.loads((tmp_path / "b.json").read_text(encoding="utf-8"))[0]["title"] == "Theme"
    collect.retry_empty_tracks([r], state, NOW + timedelta(days=1), None, lambda q: [], tracks_dir=tmp_path,
                               songs_pins={})
    assert "b" not in state["tracks"]


def test_the_retry_is_capped_never_tried_first_then_newest(tmp_path):
    rows = [_empty(f"r{n}", f"2026-0{n}-01") for n in range(1, 6)]
    state = {"tracks": {"r5": "2026-10-01"}}  # tried before, due again, but after the never-tried
    asked = []

    def itunes(q):
        asked.append(q)
        return None
    for r in rows:
        r["game"] = r["id"]
    looked, _ = collect.retry_empty_tracks(rows, state, NOW, None, itunes, cap=3, tracks_dir=tmp_path, songs_pins={})
    assert looked == 3 and asked == [collect._query(g) for g in ("r4", "r3", "r2")]


def test_a_transient_failure_keeps_the_marker(tmp_path):
    r = _empty("c", "2026-06-01")

    def boom(q):
        raise OSError("down")
    collect.retry_empty_tracks([r], {}, NOW, None, boom, tracks_dir=tmp_path, songs_pins={})
    assert r["tracksN"] == 0


def test_steam_rows_with_no_game_get_one_from_the_title():
    rows = [{"id": "k", "title": "Kepler 186F Soundtrack - Battlecry", "medium": "game", "game": None,
             "sources": [{"name": "steam"}]},
            {"id": "i", "title": "Incredibox Tracks", "medium": "game", "game": None, "sources": [{"name": "steam"}]},
            {"id": "h", "title": "A Headline: Soundtrack", "medium": "game", "game": None,
             "sources": [{"name": "nowplaying"}]}]
    assert collect.fill_steam_games(rows) == 1
    assert rows[0]["game"] == "Kepler 186F" and rows[1]["game"] is None and rows[2]["game"] is None
