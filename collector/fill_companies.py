"""Who made it: developer and publisher for games, studios for films, studios
and networks for shows, for the feed's "made by" filters.

Games: a row with an IGDB link reads IGDB's involved companies (developer
and publisher flags); a Steam row reads the store API for its own app,
which lists the developer and publisher. A row gains `publisher` (present
even when empty, so it is not looked up again) and, when it had none,
`company` (the developer). Film and TV rows read their TMDb details: films
gain `studios` (up to three production companies), shows gain `studios`
and `networks`. A lookup that fails leaves the row to a later run.

  python collector/fill_companies.py            # the one-time fill (companies.yml)
  python collector/fill_companies.py --recent   # the daily step (collect.yml)

Needs TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET for IGDB and TMDB_API_KEY.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collect
from fill_genres import IGDB_GAME, STEAM_APP, TMDB_TITLE, _chunks, _first_seen, _quoted, igdb_query, tmdb_details

RECENT_DAYS = 30
MAX_STUDIOS = 3
IGDB_FIELDS = "slug, involved_companies.company.name, involved_companies.developer, involved_companies.publisher"


def _recent(r, since):
    return since is None or _first_seen(r) >= since


def _names(items, cap=None):
    out = []
    for it in items or []:
        name = ((it.get("name") if isinstance(it, dict) else it) or "").strip()
        if name and name not in out:
            out.append(name)
    return out[:cap] if cap else out


def _set_game(r, developers, publishers):
    if not r.get("company") and developers:
        r["company"] = developers[0]
    r["publisher"] = publishers[0] if publishers else ""


def igdb_companies(g):
    """IGDB game -> (developer names, publisher names)."""
    inv = g.get("involved_companies") or []
    name = lambda c: ((c.get("company") or {}).get("name") or "").strip()
    return ([name(c) for c in inv if c.get("developer") and name(c)],
            [name(c) for c in inv if c.get("publisher") and name(c)])


def games_fill(releases, query, steam_app, since=None, log=print):
    """query(endpoint, body) -> IGDB results; steam_app(app id) -> the store
    API's data for that app, or None. -> rows filled."""
    rows = [r for r in releases if not r.get("retired") and (r.get("medium") or "game") == "game"
            and "publisher" not in r and _recent(r, since)]
    by_slug, by_app = {}, {}
    for r in rows:
        urls = [s.get("url") or "" for s in r.get("sources") or []]
        slug = next((m.group(1) for u in urls for m in [IGDB_GAME.search(u)] if m), None)
        app = next((m.group(1) for u in urls for m in [STEAM_APP.search(u)] if m), None)
        if slug:
            by_slug.setdefault(slug, []).append(r)
        elif app:
            by_app.setdefault(app, []).append(r)
    filled = {"IGDB": 0, "Steam": 0}
    for part in _chunks(sorted(by_slug)):
        for g in query("games", f"fields {IGDB_FIELDS}; where slug = ({_quoted(part)}); limit 500;"):
            devs, pubs = igdb_companies(g)
            for r in by_slug.get(g.get("slug"), []):
                _set_game(r, devs, pubs)
                filled["IGDB"] += 1
    for app, rows_ in sorted(by_app.items()):
        data = steam_app(app)
        if data is None:
            continue
        for r in rows_:
            _set_game(r, _names(data.get("developers")), _names(data.get("publishers")))
            filled["Steam"] += 1
    log(f"game companies: {len(rows)} rows looked up, {filled['IGDB']} filled from IGDB, "
        f"{filled['Steam']} from Steam, {len(rows) - sum(filled.values())} left for a later run")
    return filled


def screen_fill(releases, details, since=None, log=print):
    """details(kind, tmdb id) -> the title's TMDb details. -> rows filled."""
    done = failed = 0
    for r in releases:
        if r.get("retired") or r.get("medium") not in ("film", "tv") or "studios" in r or not _recent(r, since):
            continue
        m = next((TMDB_TITLE.search(s.get("url") or "") for s in r.get("sources") or []
                  if TMDB_TITLE.search(s.get("url") or "")), None)
        if not m:
            continue
        try:
            d = details(m.group(1), m.group(2))
        except Exception:
            failed += 1
            continue
        r["studios"] = _names(d.get("production_companies"), MAX_STUDIOS)
        if r["medium"] == "tv":
            r["networks"] = _names(d.get("networks"), MAX_STUDIOS)
        done += 1
    log(f"film and TV companies: {done} rows filled, {failed} lookups failed")
    return done


def steam_app(app, pause=1.6):
    """The store API's data for one app, or None. Paced for Steam's ~200 calls per 5 minutes."""
    for attempt in (1, 2, 3):
        time.sleep(pause)
        try:
            resp = collect.requests.get("https://store.steampowered.com/api/appdetails",
                                        params={"appids": app}, timeout=30)
        except Exception:
            continue
        if resp.status_code == 429:
            time.sleep(30 * attempt)
            continue
        if not resp.ok:
            return None
        return ((resp.json() or {}).get(str(app)) or {}).get("data")
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--recent", action="store_true", help=f"rows first seen in the last {RECENT_DAYS} days only")
    args = ap.parse_args(argv)
    data = collect.load_data(collect.DATA_PATH)
    before = json.dumps(data["releases"], sort_keys=True)
    since = None
    if args.recent:
        since = (datetime.now(timezone.utc) - timedelta(days=RECENT_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        games_fill(data["releases"], igdb_query(), steam_app, since=since)
    except RuntimeError as e:
        print(f"::warning::game companies skipped: {e}")  # no Twitch credentials: the run carries on
    if collect.os.environ.get("TMDB_API_KEY"):
        screen_fill(data["releases"], tmdb_details, since=since)
    else:
        print("::warning::film and TV companies skipped: TMDB_API_KEY not set")
    if json.dumps(data["releases"], sort_keys=True) != before:
        collect.DATA_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
