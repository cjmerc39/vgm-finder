"""The Steam intake gate: a Steam soundtrack joins the catalog only once it
matches a YT Music album, and waits, searched at fixed ages, until then."""
from datetime import datetime, timezone

import collect

NOW = datetime(2026, 12, 13, 10, 0, 0, tzinfo=timezone.utc)
ALBUM = {"resultType": "album", "browseId": "MPREb_found", "year": "2026",
         "title": "Found Game (Original Soundtrack)", "artists": [{"name": "Some Composer"}],
         "thumbnails": [{"url": "https://yt3.googleusercontent.com/found", "width": 544}]}


def item(title, date, n=1):
    return {"title": title, "url": f"https://store.steampowered.com/app/{n}/x/", "date": date,
            "game": collect._steam_game(title), "art": f"https://steam/{n}/header.jpg"}


def resolver(albums=(), log=None):
    def resolve(query):
        if log is not None:
            log.append(query)
        return [a for a in albums if collect.normalize_title(a["title"]) in collect.normalize_title(query)
                or collect.normalize_title(query).startswith(collect.normalize_title(a["title"]).split(" original")[0])]
    return resolve


def test_an_unmatched_item_waits_and_is_searched_only_at_its_milestones():
    state, asked = {}, []
    out = collect.steam_gate([item("Quiet Hours Soundtrack", "2026-12-10")], [], resolver(log=asked), state, NOW,
                             log=lambda m: None)
    assert out == [] and len(asked) == 1  # three days old: the 1- and 3-day checks fall due at once
    w = state["items"]["https://store.steampowered.com/app/1/x/"]
    assert w["checked"] == [1, 3] and w["firstSeen"] == "2026-12-13" and w["game"] == "Quiet Hours"
    collect.steam_gate([], [], resolver(log=asked), state, datetime(2026, 12, 15, tzinfo=timezone.utc), log=lambda m: None)
    assert len(asked) == 1  # five days: nothing due until day 7
    collect.steam_gate([], [], resolver(log=asked), state, datetime(2026, 12, 17, tzinfo=timezone.utc), log=lambda m: None)
    assert len(asked) == 2 and w["checked"] == [1, 3, 7]


def test_after_the_last_check_an_item_is_dropped_and_named():
    state, logs = {}, []
    collect.steam_gate([item("Old Game Soundtrack", "2026-08-01")], [], resolver(), state, NOW, log=logs.append)
    assert state["items"] == {}  # 134 days: every milestone is past, one search, then out
    assert any("dropped after the 90-day check" in m and "Old Game Soundtrack" in m for m in logs)


def test_due_items_are_searched_newest_first_under_the_cap():
    state, asked, logs = {}, [], []
    items = [item(f"Game {n} Soundtrack", f"2026-12-{n:02d}", n) for n in range(1, 11)]
    collect.steam_gate(items, [], resolver(log=asked), state, NOW, cap=3, log=logs.append)
    assert asked == [collect._query(f"Game {n} Soundtrack") for n in (12 - 2, 12 - 3, 12 - 4)]  # Dec 10, 9, 8
    assert len(state["items"]) == 10
    assert "3 searched of 3" in logs[0] and "7 left for the next run by the cap" in logs[0]
    assert state["runs"][-1]["deferred"] == 7


def test_a_match_joins_as_a_new_row_dated_by_steam_and_first_seen_today():
    state, releases = {}, []
    out = collect.steam_gate([item("Found Game Soundtrack", "2026-12-08")], releases, resolver([ALBUM]), state, NOW,
                             log=lambda m: None)
    assert state["items"] == {} and len(out) == 1
    assert out[0]["ytmAlbumUrl"] == "https://music.youtube.com/browse/MPREb_found"
    assert out[0]["composers"] == ["Some Composer"] and "albumTitle" not in out[0]  # same name once normalized
    seen = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    collect.merge(releases, out, {"name": "steam", "type": "catalog"}, seen)
    r = releases[0]
    assert r["date"] == "2026-12-08" and r["sources"][0]["seenAt"] == seen and r["art"].startswith("https://yt3")


def test_an_album_another_row_wears_is_never_taken():
    owner = {"id": "found-game", "title": "Found Game OST", "medium": "game", "retired": False, "sources": [],
             "ytmAlbumUrl": "https://music.youtube.com/browse/MPREb_found", "date": "2026-12-01"}
    state = {}
    out = collect.steam_gate([item("Found Game: Deluxe Soundtrack", "2026-12-08")], [owner], resolver([ALBUM]),
                             state, NOW, log=lambda m: None)
    assert out == [] and len(state["items"]) == 1


def test_items_that_already_have_a_row_pass_straight_to_merge():
    row = {"id": "known-soundtrack", "title": "Known Soundtrack", "medium": "game", "date": "2026-11-01",
           "sources": [{"url": "https://store.steampowered.com/app/5/x/"}]}
    state, asked = {"items": {"https://store.steampowered.com/app/5/x/": {"date": "2026-11-01", "checked": []}}}, []
    it = item("Known Soundtrack", "2026-11-01", 5)
    out = collect.steam_gate([it], [row], resolver(log=asked), state, NOW, log=lambda m: None)
    assert out == [it] and asked == [] and state["items"] == {}
