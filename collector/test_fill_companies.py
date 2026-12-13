"""Who made it: developer and publisher for games, studios and networks for
film and TV, each row looked up once and a failed lookup left for later."""
import fill_companies

SEEN = "2026-09-19T08:00:00Z"
OLD = "2026-01-01T08:00:00Z"


def _game(rid, url, **kw):
    return {"id": rid, "title": rid, "medium": "game", "sources": [{"name": "x", "url": url, "seenAt": kw.pop("seen", SEEN)}], **kw}


def _screen(rid, medium, tid, **kw):
    kind = "movie" if medium == "film" else "tv"
    return {"id": rid, "title": rid, "medium": medium,
            "sources": [{"name": "tmdb-" + medium, "url": f"https://www.themoviedb.org/{kind}/{tid}", "seenAt": SEEN}], **kw}


def test_games_read_igdb_flags_or_the_steam_store_and_keep_a_known_developer():
    rows = [_game("celeste", "https://www.igdb.com/games/celeste"),
            _game("hades", "https://www.igdb.com/games/hades", company="Supergiant Games"),
            _game("dredge", "https://store.steampowered.com/app/2194120/DREDGE_Soundtrack/"),
            _game("gone", "https://store.steampowered.com/app/999/Gone/"),        # Steam answers nothing: left for later
            _game("ytm-only", "https://music.youtube.com/browse/MPREb_x"),        # no way to look it up: untouched
            _game("done", "https://www.igdb.com/games/done", publisher=""),       # already looked up
            {"id": "film-x", "title": "x", "medium": "film", "sources": []}]
    igdb = [{"slug": "celeste", "involved_companies": [
                {"company": {"name": "Maddy Makes Games"}, "developer": True, "publisher": True},
                {"company": {"name": "Extremely OK Games"}, "developer": True, "publisher": False}]},
            {"slug": "hades", "involved_companies": [
                {"company": {"name": "Supergiant"}, "developer": True, "publisher": False},
                {"company": {"name": "Private Division"}, "developer": False, "publisher": True}]}]
    bodies = []

    def query(endpoint, body):
        bodies.append(body)
        return igdb
    steam = {"2194120": {"developers": ["Black Salt Games"], "publishers": ["Team17"]}}
    filled = fill_companies.games_fill(rows, query, steam.get, log=lambda m: None)
    assert filled == {"IGDB": 2, "Steam": 1}
    assert rows[0]["company"] == "Maddy Makes Games" and rows[0]["publisher"] == "Maddy Makes Games"
    assert rows[1]["company"] == "Supergiant Games" and rows[1]["publisher"] == "Private Division"  # the known developer stays
    assert rows[2]["company"] == "Black Salt Games" and rows[2]["publisher"] == "Team17"
    assert "publisher" not in rows[3] and "publisher" not in rows[4] and "done" not in "".join(bodies)


def test_a_game_with_no_publisher_listed_is_marked_looked_up():
    rows = [_game("solo", "https://www.igdb.com/games/solo")]
    fill_companies.games_fill(rows, lambda e, b: [{"slug": "solo", "involved_companies": [
        {"company": {"name": "One Person"}, "developer": True}]}], lambda a: None, log=lambda m: None)
    assert rows[0] == {**rows[0], "company": "One Person", "publisher": ""}


def test_recent_only_looks_at_rows_first_seen_since():
    rows = [_game("new", "https://store.steampowered.com/app/1/New/"),
            _game("old", "https://store.steampowered.com/app/2/Old/", seen=OLD)]
    asked = []
    fill_companies.games_fill(rows, lambda e, b: [], lambda a: asked.append(a) or {"developers": [], "publishers": []},
                              since="2026-09-01T00:00:00Z", log=lambda m: None)
    assert asked == ["1"] and rows[0]["publisher"] == "" and "publisher" not in rows[1]


def test_films_get_up_to_three_studios_and_shows_also_get_networks():
    rows = [_screen("film-dune", "film", "438631"),
            _screen("tv-severance", "tv", "95396"),
            _screen("film-broken", "film", "1"),
            _screen("film-done", "film", "2", studios=["A24"])]
    details = {("movie", "438631"): {"production_companies": [{"name": "Legendary Pictures"}, {"name": "Villeneuve Films"},
                                                              {"name": "Legendary Pictures"}, {"name": "A"}, {"name": "B"}]},
               ("tv", "95396"): {"production_companies": [{"name": "Red Hour"}], "networks": [{"name": "Apple TV+"}]}}
    asked = []

    def lookup(kind, tid):
        asked.append((kind, tid))
        if (kind, tid) not in details:
            raise RuntimeError("404")
        return details[(kind, tid)]
    assert fill_companies.screen_fill(rows, lookup, log=lambda m: None) == 2
    assert rows[0]["studios"] == ["Legendary Pictures", "Villeneuve Films", "A"] and "networks" not in rows[0]
    assert rows[1]["studios"] == ["Red Hour"] and rows[1]["networks"] == ["Apple TV+"]
    assert "studios" not in rows[2] and ("movie", "2") not in asked
