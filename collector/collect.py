"""vgm-finder collector: folds curated VGM release feeds into data/releases.json.

Deterministic, append-only. Run from anywhere: python collector/collect.py
IGDB needs TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET in the environment; without
them that one source warns and the rest still run.
"""
from __future__ import annotations

import inspect
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from html import unescape
from pathlib import Path
from urllib.parse import quote_plus

import feedparser
import requests

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data" / "releases.json"
USER_AGENT = "vgm-finder collector (+https://github.com/cjmerc39/vgm-finder)"
FUZZY_THRESHOLD = 0.92
IGDB_URL = "igdb:recent-games"
IGDB_WINDOW_DAYS = 14
IGDB_HYPES_MIN = 5
IGDB_LIMIT = 25
RESOLVE_WINDOW_DAYS = 60
RESOLVE_CAP = 40
STEAM_RECHECK_DAYS = (1, 3, 7, 14, 30, 60, 90)  # a Steam soundtrack with no YT Music album is searched again at these ages
# about 10 Steam soundtracks a day x 7 checks = about 70 searches due a day: the cap sits above that
STEAM_WAIT_SEARCH_CAP = 80   # YouTube Music searches the Steam waiting list may spend in one run
STEAM_WAIT_RUNS_KEPT = 30    # recent runs kept to say how often the cap binds


def fetch_feed(url):
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
    resp.raise_for_status()
    return resp.content  # bytes: feedparser sniffs the declared encoding itself


def igdb_auth():
    """(client id, bearer token) for IGDB from the Twitch app credentials."""
    cid = os.environ.get("TWITCH_CLIENT_ID")
    secret = os.environ.get("TWITCH_CLIENT_SECRET")
    if not cid or not secret:
        raise RuntimeError("TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET not set")
    tok = requests.post("https://id.twitch.tv/oauth2/token", timeout=30, params={
        "client_id": cid, "client_secret": secret,
        "grant_type": "client_credentials"}).json()["access_token"]
    return cid, tok


def igdb_fetch():
    cid, tok = igdb_auth()
    now = int(time.time())
    start = now - IGDB_WINDOW_DAYS * 86400
    # game_type replaced the old (now dead) category field; 0/4/8/9 = main/expansion/remake/remaster
    query = (f"fields name, slug, first_release_date, hypes, game_type, cover.image_id, platforms, "
             f"genres.name, themes.name, involved_companies.company.name, involved_companies.developer; "
             f"where first_release_date >= {start} & first_release_date <= {now} "
             f"& game_type = (0,4,8,9) & hypes >= {IGDB_HYPES_MIN}; "
             f"sort hypes desc; limit {IGDB_LIMIT};")
    resp = requests.post("https://api.igdb.com/v4/games", data=query.encode(), timeout=30,
                         headers={"Client-ID": cid, "Authorization": f"Bearer {tok}"})
    resp.raise_for_status()
    return resp.content


def fetch_any(url):
    if url == IGDB_URL:
        return igdb_fetch()
    if url == "tmdb:film":
        return tmdb_film_fetch()
    if url == "tmdb:tv":
        return tmdb_tv_fetch()
    return fetch_feed(url)


_YT = None


def _ytm():
    global _YT
    if _YT is None:
        from ytmusicapi import YTMusic  # lazy: only the resolver path needs it
        _YT = YTMusic()
    return _YT


def _ytm_call(fn):
    """YTM rate-limits bursts by serving non-JSON, which ytmusicapi raises as
    JSONDecodeError; one bounded backoff usually clears it. Anything that
    survives the retries propagates — callers already treat errors as
    transient and try again next run."""
    import json as _json
    for wait in (15, 45):
        try:
            return fn()
        except _json.JSONDecodeError:
            time.sleep(wait)
    return fn()


def ytm_resolve(query, limit=5):
    return _ytm_call(lambda: _ytm().search(query, filter="albums", limit=limit))


def ytm_album(browse_id):
    return _ytm_call(lambda: _ytm().get_album(browse_id))


def ytm_playlist(playlist_id):
    return _ytm_call(lambda: _ytm().get_playlist(playlist_id, limit=None))


TRACKS_CAP = 25


def _itunes_album_matches(collection_name, want_norm):
    """Track names are the goal, so any artist is fine (even covers), but the
    album must be this game's music: exact name, or the game's name inside a
    music-flavored title ("Pokémon Diamond & Pokémon Pearl: Super Music
    Collection" for the game "Pokémon Diamond Version")."""
    cand = _numfold(normalize_title(collection_name or ""))
    wants = {_numfold(want_norm)}
    if want_norm.endswith(" version"):
        wants.add(_numfold(want_norm[: -len(" version")].strip()))
    for w in wants:
        if not w or len(w) < 6:
            continue
        if cand == w:
            return True
        if w in cand and ("music" in cand or "soundtrack" in cand or "ost" in cand):
            return True
    return False


CATALOG_YEAR_SLACK = 2   # a fallback album must come out within this many years of the game, unless a known composer is credited


def _year_int(text):
    m = re.match(r"((?:19|20)\d\d)", str(text or ""))
    return int(m.group(1)) if m else None


def era_ok(album, year=None, composers=()):
    """A fallback album fits the row when it came out within
    CATALOG_YEAR_SLACK years of the game, or credits one of the row's
    known composers. With no year to check against, anything fits (the old
    behaviour). Same-name games of other eras (God of War 2005 and 2018)
    otherwise share one tracklist."""
    if year is None:
        return True
    ay = album.get("year")
    if ay is not None and abs(ay - year) <= CATALOG_YEAR_SLACK:
        return True
    names = {normalize_title(c) for c in composers or [] if c}
    for a in album.get("artists") or []:
        n = normalize_title(a)
        if n in names or any(c and (c in n.split(" & ") or f" {c} " in f" {n} ") for c in names):
            return True
    return False


def itunes_albums(query):
    """Apple albums whose name fits the query, each with year, artists and a
    loader for its tracks, in search order."""
    resp = requests.get("https://itunes.apple.com/search", timeout=30,
                        params={"term": query, "entity": "album", "limit": 5},
                        headers={"User-Agent": USER_AGENT})
    resp.raise_for_status()
    want = normalize_title(query)
    for album in resp.json().get("results", []):
        if not _itunes_album_matches(album.get("collectionName"), want):
            continue

        def load(cid=album.get("collectionId")):
            lk = requests.get("https://itunes.apple.com/lookup", timeout=30,
                              params={"id": cid, "entity": "song"}, headers={"User-Agent": USER_AGENT})
            lk.raise_for_status()
            songs = [x for x in lk.json().get("results", []) if x.get("wrapperType") == "track"]
            songs.sort(key=lambda x: ((x.get("discNumber") or 1), (x.get("trackNumber") or 0)))
            return [{"title": x["trackName"], "plays": None} for x in songs if x.get("trackName")]
        yield {"source": "apple", "title": album.get("collectionName"), "year": _year_int(album.get("releaseDate")),
               "artists": [album.get("artistName")] if album.get("artistName") else [], "load": load}


def deezer_albums(query):
    resp = requests.get("https://api.deezer.com/search/album", timeout=30,
                        params={"q": query}, headers={"User-Agent": USER_AGENT})
    resp.raise_for_status()
    want = normalize_title(query)
    for album in resp.json().get("data", [])[:5]:
        if not _itunes_album_matches(album.get("title"), want):
            continue
        detail = requests.get(f"https://api.deezer.com/album/{album['id']}", timeout=30,
                              headers={"User-Agent": USER_AGENT})
        detail.raise_for_status()
        d = detail.json()

        def load(aid=album["id"]):
            tr = requests.get(f"https://api.deezer.com/album/{aid}/tracks", timeout=30,
                              params={"limit": 100}, headers={"User-Agent": USER_AGENT})
            tr.raise_for_status()
            return [{"title": t["title"], "plays": None} for t in tr.json().get("data", []) if t.get("title")]
        artists = [c.get("name") for c in d.get("contributors") or [] if c.get("name")] or \
            [(album.get("artist") or {}).get("name")]
        yield {"source": "deezer", "title": album.get("title"), "year": _year_int(d.get("release_date")),
               "artists": [a for a in artists if a], "load": load}


def musicbrainz_albums(query):
    """MusicBrainz catalogs the Japanese CD releases of console-era albums
    that no streaming service carries. Polite: ~1 request/second."""
    def mb(path, **params):
        time.sleep(1.1)
        resp = requests.get(f"https://musicbrainz.org/ws/2/{path}", timeout=30,
                            params={**params, "fmt": "json"},
                            headers={"User-Agent": USER_AGENT})
        resp.raise_for_status()
        return resp.json()

    want = normalize_title(query)
    for rg in mb("release-group", query=query, limit=5).get("release-groups", []):
        if not _itunes_album_matches(rg.get("title"), want):
            continue

        def load(rgid=rg["id"]):
            releases = mb("release", **{"release-group": rgid, "limit": 1}).get("releases", [])
            if not releases:
                return []
            detail = mb(f"release/{releases[0]['id']}", inc="recordings")
            return [{"title": t["title"], "plays": None}
                    for m in detail.get("media", []) for t in m.get("tracks", []) if t.get("title")]
        yield {"source": "musicbrainz", "title": rg.get("title"), "year": _year_int(rg.get("first-release-date")),
               "artists": [a.get("name") for a in rg.get("artist-credit") or [] if isinstance(a, dict) and a.get("name")],
               "load": load}


def _first_fit(albums, year, composers):
    for album in albums:
        if not era_ok(album, year, composers):
            continue
        tracks = album["load"]()
        if tracks:
            return tracks
    return None


def itunes_tracks(query, year=None, composers=()):
    """Full tracklist from Apple's free search API — the fallback for albums
    YTM doesn't carry (Nintendo, the Pokémon Super Music Collections)."""
    return _first_fit(itunes_albums(query), year, composers)


def deezer_tracks(query, year=None, composers=()):
    return _first_fit(deezer_albums(query), year, composers)


def musicbrainz_tracks(query, year=None, composers=()):
    return _first_fit(musicbrainz_albums(query), year, composers)


def catalog_tracks(query, year=None, composers=()):
    """Tracklist fallbacks in coverage order: Apple, Deezer, MusicBrainz.
    Each takes only an album that fits the game's era (era_ok): out within
    two years of it, or crediting a known composer; otherwise nothing."""
    for fn in (itunes_tracks, deezer_tracks, musicbrainz_tracks):
        try:
            got = fn(query, year=year, composers=composers)
        except Exception:
            continue
        if got:
            return got
    return None


def catalog_source(query):
    """The album the fallbacks took before the era check (the first that
    fits by name, in coverage order), with year and artists: used to judge
    tracklists already in the catalog. None when none fits."""
    for gen in (itunes_albums, deezer_albums, musicbrainz_albums):
        try:
            for album in gen(query):
                return album
        except Exception:
            continue
    return None


def album_release_date(title, year=None):
    """An album's full release date, YYYY-MM-DD, from Apple's catalog, then
    Deezer's: the normalized title must match exactly and, when YouTube
    Music gives a year, the date must fall within a year of it. None when
    neither catalog carries the album."""
    want = _numfold(normalize_title(title or ""))
    y = _year_of(year)

    def fits(name, date):
        return (bool(want) and _numfold(normalize_title(name or "")) == want and len(date) == 10
                and (y is None or abs(int(date[:4]) - y) <= 1))
    resp = requests.get("https://itunes.apple.com/search", timeout=30,
                        params={"term": title, "entity": "album", "limit": 25},
                        headers={"User-Agent": USER_AGENT})
    resp.raise_for_status()
    for a in resp.json().get("results", []):
        date = (a.get("releaseDate") or "")[:10]
        if fits(a.get("collectionName"), date):
            return date
    resp = requests.get("https://api.deezer.com/search/album", timeout=30,
                        params={"q": title}, headers={"User-Agent": USER_AGENT})
    resp.raise_for_status()
    for a in resp.json().get("data", [])[:10]:
        if _numfold(normalize_title(a.get("title") or "")) != want:
            continue
        detail = requests.get(f"https://api.deezer.com/album/{a['id']}", timeout=30,
                              headers={"User-Agent": USER_AGENT})
        detail.raise_for_status()
        date = (detail.json().get("release_date") or "")[:10]
        if fits(a.get("title"), date):
            return date
    return None


def _plays_num(text):
    m = re.match(r"([\d.,]+)\s*([KMB])?", str(text or "").strip(), re.IGNORECASE)
    if not m:
        return None
    try:
        n = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return n * {"K": 1e3, "M": 1e6, "B": 1e9}.get((m.group(2) or "").upper(), 1)


def ytm_tracks_from(album):
    out = []
    for t in (album or {}).get("tracks", []):
        if not t.get("title"):
            continue
        vid = t.get("videoId") or None
        vtype = t.get("videoType") or ""
        if vid and vtype and not vtype.endswith("ATV"):
            vid = None  # video edition: linking it opens Video mode, not the song
        out.append({"title": t["title"], "plays": t.get("views") or None, "videoId": vid,
                    "artists": [a["name"] for a in t.get("artists") or []
                                if isinstance(a, dict) and a.get("name")]})
    return out


def album_artists_of(album):
    return [a["name"] for a in (album or {}).get("artists") or [] if isinstance(a, dict) and a.get("name")]


def _patch_audio_ids(tracks, playlist):
    """Album pages link video editions (OMV) for some tracks — Volume Alpha
    carries 13 — and those ids get dropped. The album's audio playlist lists
    the audio id at every position, so nulls are patched from there."""
    pl = [t for t in (playlist or {}).get("tracks", []) if t.get("title")]
    if not pl:
        return
    by_title = {}
    for t in pl:
        by_title.setdefault(normalize_title(t["title"]), t.get("videoId"))
    aligned = len(pl) == len(tracks)
    for i, t in enumerate(tracks):
        if t["videoId"]:
            continue
        vid = (pl[i].get("videoId") if aligned else None) \
            or by_title.get(normalize_title(t["title"]))
        if vid:
            t["videoId"] = vid


def _plays_total(tracks):
    total, seen = 0.0, False
    for t in tracks:
        n = _plays_num(t.get("plays"))
        if n is not None:
            total, seen = total + n, True
    return int(total) if seen else None


def write_tracklist(r, tracks, tracks_dir):
    """The split convention in one place: the list lives in
    data/tracks/<id>.json, the row carries tracksN (0 marks a completed
    empty check, no file) and playsTotal when any track has plays."""
    r["tracksN"] = len(tracks)
    if not tracks:
        r.pop("scoresN", None)
    total = _plays_total(tracks)
    if total is not None:
        r["playsTotal"] = total
    else:
        r.pop("playsTotal", None)
    path = Path(tracks_dir) / f"{r['id']}.json"
    if tracks:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(tracks, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
    elif path.exists():
        path.unlink()  # a reset check must not leave a stale list behind
    return r


def fill_tracks(releases, album_fn, itunes_fn, cap=TRACKS_CAP, playlist_fn=ytm_playlist,
                tracks_dir=None, songs_pins=None):
    """Full tracklists, capped per run: YTM albums carry plays + per-track
    videoIds; game-named rows without a YTM album fall back to Apple's
    catalog. Lists land in per-release files via write_tracklist; tracksN
    is the completed-check marker, and legacy topTracks is retired. Film
    and TV tracks are judged scores or songs on the way in, with the songs
    pins of screen-overrides.json (read here when not given) applied last."""
    tracks_dir = Path(tracks_dir) if tracks_dir else DATA_PATH.parent / "tracks"
    if songs_pins is None:
        songs_pins = screen_override_sets(load_screen_overrides())["songs"]
    looked = 0
    for r in releases:
        if "tracksN" in r or "tracks" in r:
            continue
        if looked >= cap:
            break
        n = _track_lookup(r, album_fn, itunes_fn, playlist_fn, tracks_dir, songs_pins)
        if n is None:
            continue  # headline rows with no game name: nothing to look up
        looked += n
    return looked


def _call_catalog(fn, query, year, composers):
    """The fallback with the row's era when it takes one (stand-ins in tests may not)."""
    params = inspect.signature(fn).parameters
    if "year" in params or any(p.kind == p.VAR_KEYWORD for p in params.values()):
        return fn(query, year=year, composers=composers)
    return fn(query)


def _track_lookup(r, album_fn, itunes_fn, playlist_fn, tracks_dir, songs_pins, album=None):
    """One row's tracklist: its YTM album's (`album` when already read),
    else Apple's for the game name. -> 1 for a lookup (written, or a
    transient failure left for later), None when the row has nothing to
    look up."""
    if True:
        url = r.get("ytmAlbumUrl") or ""
        if "/browse/" in url:
            if album is None:
                try:
                    album = album_fn(url.rsplit("/", 1)[1])
                except Exception:
                    return 1  # transient: retry on a later run
            tracks = ytm_tracks_from(album)
            if _medium(r) != "game":
                r["albumArtists"] = album_artists_of(album)
            plid = (album or {}).get("audioPlaylistId")
            if plid:
                r["ytmPlaylistId"] = plid  # &list= makes track links open the song, not the video
                if playlist_fn and any(not t["videoId"] for t in tracks):
                    try:
                        _patch_audio_ids(tracks, playlist_fn(plid))
                    except Exception:
                        pass  # patch is best-effort: links fall back to search
            judge_tracks(r, tracks, songs_pins)
            write_tracklist(r, tracks, tracks_dir)
        elif r.get("game"):
            try:
                got = _call_catalog(itunes_fn, _query(r["game"]), _year_int(r.get("date")), r.get("composers") or [])
            except Exception:
                return 1
            write_tracklist(r, got or [], tracks_dir)
        else:
            return None
        r.pop("topTracks", None)
        return 1


def fold_track(title):
    """The app's fold() for track titles, which ♥s and saved playlist tracks
    are matched by: lower case, accents stripped."""
    s = unicodedata.normalize("NFD", (title or "").lower())
    return "".join(c for c in s if not 0x300 <= ord(c) <= 0x36F)


def lost_titles(current, incoming):
    """Titles on the current tracklist with no match on the incoming one."""
    have = {fold_track(t.get("title")) for t in incoming}
    return [t.get("title") for t in current if fold_track(t.get("title")) not in have]


def read_tracklist(rid, tracks_dir):
    try:
        got = json.loads((Path(tracks_dir) / f"{rid}.json").read_text(encoding="utf-8"))
        return got if isinstance(got, list) else []
    except (OSError, ValueError):
        return []


def attach_album_keeping_titles(r, url, album_title, album_fn, tracks_dir, playlist_fn=None, songs_pins=None):
    """Attach a matched album to a row that may already have a tracklist.
    The album's tracklist replaces the old one only when every old title is
    on it (the diary matches ♥s and saved playlist tracks by folded title),
    so nothing a listener marked is lost. -> [] when attached, else the
    titles that would be lost (the row is left as it was)."""
    album = album_fn(url.rsplit("/", 1)[1]) or {}
    lost = lost_titles(read_tracklist(r["id"], tracks_dir), ytm_tracks_from(album)) if r.get("tracksN") else []
    if lost:
        return lost
    r["ytmAlbumUrl"] = url
    if album_title and normalize_title(album_title) != normalize_title(r["title"]):
        r["albumTitle"] = album_title
    for k in ("tracks", "tracksN", "playsTotal", "ytmPlaylistId", "moods", "moodsN", "moodsV"):
        r.pop(k, None)  # the album's own tracklist, then the moods step tags it again
    _track_lookup(r, album_fn, None, playlist_fn, tracks_dir, songs_pins or {}, album=album)
    return []


def note_review(state, r, url, album_title, lost, source, today):
    state.setdefault("review", {})[r["id"]] = {
        "title": r["title"], "album": url, "albumTitle": album_title, "lost": lost,
        "tracksN": r.get("tracksN"), "source": source, "since": today}


def tracklist_review_md(state):
    review = state.get("review") or {}
    lines = ["# Albums held back to keep track titles", "",
             "Each row below matched a YouTube Music album, but its current tracklist (from Apple's "
             "catalog) has titles the album's tracklist lacks. ♥s and saved playlist tracks are kept "
             "by track title, so the row was left unchanged. Listed: the titles that would be lost.", "",
             f"{len(review)} rows.", ""]
    for rid, e in sorted(sorted(review.items()), key=lambda kv: kv[1].get("since") or "", reverse=True):
        lines.append(f"## {e.get('title')} (`{rid}`)")
        lines.append(f"Album: [{e.get('albumTitle')}]({e.get('album')}) · current tracklist {e.get('tracksN')} "
                     f"tracks · found by {e.get('source')} on {e.get('since')} · {len(e.get('lost') or [])} "
                     f"titles would be lost:")
        lines.extend(f"- {t}" for t in e.get("lost") or [])
        lines.append("")
    return "\n".join(lines)


def settle_held(releases, state, album_fn, today, tracks_dir, playlist_fn=None, songs_pins=None):
    """Rows the resolver used to hold forever get the title rule once:
    attached when every title is kept, else moved to the review. -> (attached, reviewed)."""
    held = state.get("held") or {}
    by_id = {r["id"]: r for r in releases}
    claimed = claimed_albums(releases)
    attached = reviewed = 0
    for rid, h in list(held.items()):
        r = by_id.get(rid)
        if r is None or r.get("retired") or r.get("ytmAlbumUrl") or h["album"] in claimed:
            del held[rid]
            continue
        try:
            lost = attach_album_keeping_titles(r, h["album"], h.get("albumTitle"), album_fn, tracks_dir,
                                               playlist_fn, songs_pins)
        except Exception:
            continue  # transient: tried again next run
        del held[rid]
        if lost:
            note_review(state, r, h["album"], h.get("albumTitle"), lost, "resolver", today)
            reviewed += 1
        else:
            claimed.add(h["album"])
            state.setdefault("retag", [])
            if rid not in state["retag"]:
                state["retag"].append(rid)
            attached += 1
    return attached, reviewed


TRACKS_RETRY_DAYS = 30   # a row whose tracklist check found nothing is checked again this often
TRACKS_RETRY_CAP = 40    # rows the empty-tracklist retry may look up in one run


def retry_empty_tracks(releases, state, now, album_fn, itunes_fn, cap=TRACKS_RETRY_CAP, playlist_fn=ytm_playlist,
                       tracks_dir=None, songs_pins=None):
    """tracksN 0 marks a check that found nothing, and nothing ever looked
    again. Such rows are looked up again every TRACKS_RETRY_DAYS, at most
    `cap` a run: never-retried rows first, then the longest waiting, newest
    release first within each. `state["tracks"]` keeps each row's last
    retry. -> (rows looked up, rows that gained tracks)."""
    tracks_dir = Path(tracks_dir) if tracks_dir else DATA_PATH.parent / "tracks"
    if songs_pins is None:
        songs_pins = screen_override_sets(load_screen_overrides())["songs"]
    last = state.setdefault("tracks", {})
    today = now.date()
    empty = [r for r in releases if r.get("tracksN") == 0 and not r.get("retired")]
    live = {r["id"] for r in empty}
    for rid in [k for k in last if k not in live]:
        del last[rid]  # gained tracks, or retired
    due = [r for r in empty if r["id"] not in last
           or today >= datetime.fromisoformat(last[r["id"]]).date() + timedelta(days=TRACKS_RETRY_DAYS)]
    due.sort(key=lambda r: (r["id"] in last, last.get(r["id"], ""), _neg_date(r.get("date"))))
    looked = gained = 0
    for r in due:
        if looked >= cap:
            break
        if not (r.get("ytmAlbumUrl") or r.get("game")):
            continue  # nothing to look up until it has a game name
        looked += 1
        last[r["id"]] = today.isoformat()
        backup = r.get("tracksN")
        del r["tracksN"]
        if _track_lookup(r, album_fn, itunes_fn, playlist_fn, tracks_dir, songs_pins) is None or "tracksN" not in r:
            r["tracksN"] = backup  # a transient failure keeps the old marker
        if r.get("tracksN"):
            gained += 1
            if r["id"] not in state.setdefault("retag", []):
                state["retag"].append(r["id"])  # older than the moods step's window: tag it by name
    return looked, gained


def _neg_date(d):
    """Sort key putting the newest date first."""
    return tuple(-ord(c) for c in (d or ""))


def entry_categories(entry):
    return {t.get("term", "") for t in entry.get("tags", [])}


def entry_date(entry):
    for key in ("published_parsed", "updated_parsed"):
        parsed = entry.get(key)
        if parsed:
            return datetime(*parsed[:6], tzinfo=timezone.utc).strftime("%Y-%m-%d")
    return None


def _item(entry):
    title = re.sub(r"\s+", " ", entry.get("title", "")).strip()
    return {"title": title, "url": entry.get("link"), "date": entry_date(entry)}


def _feed(raw, keep):
    feed = feedparser.parse(raw)
    if not feed.entries:
        raise RuntimeError("feed parsed to zero entries")
    return [_item(e) for e in feed.entries if entry_categories(e) & keep]


def parse_vgmo(raw, resolve=None):
    return _feed(raw, {"News", "Album Reviews"})


# editorial headlines carry the album name wrapped in news prose; these cuts
# recover a display label ("Atomic Owl vinyl reissue is now available from
# Ghost Mutt Records" -> "Atomic Owl"). Display-only: identity and dedupe
# always use the raw title.
_LEAD_CUTS = (" announces ", " reveals ", " to reissue ", " ready with preorders for ",
              " ready with ")
_TRAIL_CUTS = (" is now ", " is already ", " is out", " is finally", " has arrived",
               " have arrived", " finally hits", " hits ", " arrives", " debuts",
               " lands ", " drops ", " up for preorder", " now up for",
               " is now available", " available now", " out now", " via ",
               " on vinyl", " to vinyl", " teases ", " vinyl reissue", " 3lp", " 2lp")
_LEAD_ARTICLES = re.compile(r"^(?:the|a|an)\s+", re.IGNORECASE)


def headline_album(title):
    t = " ".join(title.split())
    low = t.lower()
    for cut in _LEAD_CUTS:
        i = low.find(cut)
        if i != -1:
            t = t[i + len(cut):]
            low = t.lower()
            break
    best = len(t)
    for cut in _TRAIL_CUTS:
        i = low.find(cut)
        if 0 < i < best:
            best = i
    t = t[:best].strip(" ,;:–—-")
    if " : " in t:  # spaced colon = editorial lead-in; "Title: Subtitle" albums use ": "
        head, _, tail = t.partition(" : ")
        if _SOUNDTRACKY.search(tail) and not _SOUNDTRACKY.search(head):
            t = tail.strip()
    t = _LEAD_ARTICLES.sub("", t).strip()
    return t if len(t) >= 4 and t.lower() != title.strip().lower() else None


def _headline_items(raw, keep):
    items = _feed(raw, keep)
    for it in items:
        alt = headline_album(it["title"])
        if alt:
            it["albumTitle"] = alt
    return items


def parse_nowplaying(raw, resolve=None):
    return _headline_items(raw, {"OST", "Vinyl"})


def parse_blipblop(raw, resolve=None):
    return _headline_items(raw, {"Confirmed Release"})


# Steam search rows: href sits before class in the <a>, so anchor on the pair
_STEAM_ROW = re.compile(
    r'href="(https://store\.steampowered\.com/app/[^"]+)"[^>]*class="search_result_row'
    r'[\s\S]*?<span class="title">([\s\S]*?)</span>'
    r'[\s\S]*?search_released[^>]*>\s*([^<]*)')
_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def _steam_date(text):
    m = re.match(r"([A-Z][a-z]{2}) (\d{1,2}), (\d{4})$", text.strip())
    if not m or m.group(1) not in _MONTHS:
        return None
    return f"{m.group(3)}-{_MONTHS[m.group(1)]:02d}-{int(m.group(2)):02d}"


# "«Game» Original/Official/etc Soundtrack" -> the game's display name
_GAME_SUFFIX = re.compile(
    r"\s*[-–—:]?\s*\(?\s*(?:(?:original|official|digital|complete|deluxe|additional|bonus)\s+)*"
    r"(?:(?:game|video\s*game)\s+)?(?:soundtrack|sound\s*track|ost|score)\s*\)?\s*$",
    re.IGNORECASE)


_MUSIC_OF = re.compile(r"\b(?:the\s+)?music\s+(?:of|from|for)\s+(.+)$", re.IGNORECASE)
_OST_WORD = re.compile(r"\s*[-–—:(+]*\s*(?:(?:original|official|complete|digital)\s+)*"
                       r"(?:soundtracks?|sound\s*track|\bost\b|\bscore\b)", re.IGNORECASE)
_STEAM_DASH = re.compile(r"\s+(?:-{1,2}|–|—)\s+")


def _steam_game(title):
    """The game a Steam soundtrack belongs to, from its title: a trailing
    soundtrack suffix comes off; failing that "The Music of X" gives X, a
    soundtrack word mid-title cuts there ("Kepler 186F Soundtrack -
    Battlecry"), and last a spaced dash does ("Brigador - Vol. I"), or,
    with nothing else to go on, a colon ("UNBEATABLE: DEMO TAPES")."""
    t = title.strip()
    game = _GAME_SUFFIX.sub("", t).strip(" -–—:")
    if game and game != t:
        return game
    m, cut = _MUSIC_OF.search(t), None
    if m:
        t = m.group(1).strip()
    else:
        cut = _OST_WORD.search(t)
        if cut and cut.start() > 0:
            t = t[:cut.start()]
    if _STEAM_DASH.search(t):
        t = _STEAM_DASH.split(t, maxsplit=1)[0]
    elif not m and not (cut and cut.start() > 0) and ": " in t:
        t = t.split(": ", 1)[0]
    t = _GAME_SUFFIX.sub("", t).strip(" -–—:+(")
    return t if len(t) >= 2 and t != title.strip() else None


_STEAM_HASHED = re.compile(r"/apps/\d+/[0-9a-f]{40}/")


def _steam_art(row_html):
    # an unhashed path takes the full-size header beside the search capsule; a
    # hashed path keeps the capsule, as its header sits under another hash
    m = re.search(r'<img[^>]*\ssrc="([^"]+)"', row_html)
    if not m:
        return None
    src = m.group(1).split("?")[0]
    return src if _STEAM_HASHED.search(src) else re.sub(r"/[^/]+$", "/header.jpg", src)


def parse_steam(raw, resolve=None):
    data = json.loads(raw)
    blob = data.get("results_html") or ""
    if not data.get("success") or not blob:
        raise RuntimeError("steam search returned no results_html")
    items = []
    for m in _STEAM_ROW.finditer(blob):
        date = _steam_date(m.group(3))
        if not date:
            continue  # "Coming soon" / quarter placeholders: not a release yet
        title = re.sub(r"\s+", " ", unescape(m.group(2))).strip()
        items.append({"title": title, "url": m.group(1).split("?")[0], "date": date,
                      "game": _steam_game(title), "art": _steam_art(m.group(0))})
    if not items:
        raise RuntimeError("steam rows parsed to zero items")
    return items


def _query(title):
    return title if "soundtrack" in title.lower() else f"{title} soundtrack"


_SOUNDTRACKY = re.compile(r"\b(soundtrack|ost|score|original sound|music (from|of))\b", re.IGNORECASE)

_ROMAN_TOKENS = {"ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8,
                 "ix": 9, "x": 10, "xi": 11, "xii": 12, "xiii": 13, "xiv": 14,
                 "xv": 15, "xvi": 16}  # not "i": too often the English word


def _numfold(norm):
    """Assassin's Creed II and Assassin's Creed 2 are the same name, and so
    are PERSONA5 and Persona 5: letter-digit boundaries split, romans fold."""
    norm = re.sub(r"(?<=[a-z])(?=[0-9])", " ", norm)
    norm = re.sub(r"(?<=[0-9])(?=[a-z])", " ", norm)
    return " ".join(str(_ROMAN_TOKENS[t]) if t in _ROMAN_TOKENS else t for t in norm.split())


# serial tribute acts: real artist names that are never the game's composer
_COVERS_ARTISTS = {"london music works", "city of prague philharmonic orchestra",
                   "vitamin string quartet", "geek music", "l'orchestra cinematique",
                   "rmaster", "video game players", "8-bit arcade", "piano tribute players",
                   "the marcus hedges trend orchestra", "magnus deus", "sheet music boss",
                   "music lah",  # its 2-track "Hades II OST: Coral Crown" sat on hades-ii; YTM has no Hades II OST
                   "memê no beat soundtracks"}  # its 1-track "Grand Theft Auto VI Soundtrack" sat on grand-theft-auto-vi

# publisher wording that marks an album as the official release
_OFFICIAL_WORDING = re.compile(
    r"\bsoundtracks?\b|\boriginal\s+(game\s+)?(music|score|sound)|\bthe score\b",
    re.IGNORECASE)


def _hit_from(r):
    n = normalize_title(r.get("title", ""))
    title = r.get("title", "")
    artists = [a["name"] for a in r.get("artists", []) if a.get("name")]
    if any(a.lower() in _COVERS_ARTISTS for a in artists):
        return None
    # movie-tie-in games share names with movie soundtracks (Shrek 2), and
    # the era guard can't tell them apart — a movie/film/stage album only
    # counts when the title itself says it's for the game (The LEGO Movie
    # Videogame). "Theatrical" caught a stage production wearing a game's
    # name (Synapse).
    if re.search(r"\b(motion picture|movie|film|theatrical|broadway|musical)\b",
                 title, re.IGNORECASE) \
            and not re.search(r"\b(video ?game|game)\b", title, re.IGNORECASE):
        return None
    composers = [a for a in artists
                 if a.lower() != "various artists" and normalize_title(a) != n]
    if not composers:
        if not any(a.lower() == "various artists" for a in artists):
            # the only credit is the album's own name. Publishers do run the
            # artist page under the game's name ("Horizon Forbidden West"),
            # so official soundtrack wording on a distinctive multi-word name
            # vouches for it; single-word self-credits ("Lifted" by Lifted)
            # collide with band namespaces and stay too ambiguous
            if len(n.split()) < 2 or not _OFFICIAL_WORDING.search(title) \
                    or _GAAS_BLACKLIST.search(title):
                return None
        # "Various Artists" is licensed-compilation convention (Hi-Fi Rush,
        # sports titles, "The Music of GTA V") — but fan tributes hide behind
        # it too ("Music from The Legend of Zelda"), so a VA-only credit must
        # carry official wording and dodge the tribute vocabulary
        elif not _OFFICIAL_WORDING.search(title) or _GAAS_BLACKLIST.search(title):
            return None
    thumbs = sorted((t for t in r.get("thumbnails", []) if t.get("url")),
                    key=lambda t: t.get("width") or 0)
    return {"title": r["title"], "composers": composers,
            "art": thumbs[-1]["url"] if thumbs else None,
            "url": "https://music.youtube.com/browse/" + r["browseId"]}


def _match_album(results, want_norm, year=None):
    """Strict: the album title must normalize to exactly the wanted name, must
    say it's a soundtrack, and must have a credited artist besides the game.
    With a year anchor, the album must sit within 2 years of it — franchises
    reuse titles (Tomb Raider 1996 vs 2013), and the reboot's album must not
    attach to the original game."""
    for r in results or []:
        if r.get("resultType") != "album" or not r.get("browseId"):
            continue
        if _numfold(normalize_title(r.get("title", ""))) != _numfold(want_norm):
            continue
        if not _SOUNDTRACKY.search(r.get("title", "")):
            continue
        if year is not None and _numeral_tail(want_norm) is None:
            # bare franchise names (Tomb Raider, DOOM) can belong to several
            # eras, so the album year must sit near the game. Numbered names
            # are unambiguous — publishers upload classics decades late
            # (the whole Civilization discography arrived in 2025).
            try:
                if r.get("year") and abs(int(r["year"]) - year) > 2:
                    continue
            except (TypeError, ValueError):
                pass  # unparseable year: don't punish the album for bad metadata
        hit = _hit_from(r)
        if hit:
            return hit
    return None


# bookkeeping words an album title may add without changing which music it is
_TOKENS_OK = {"the", "a", "an", "and", "of", "vol", "volume", "original", "official",
              "video", "videogame", "game", "soundtrack", "ost", "score", "music",
              "from", "complete", "deluxe", "edition", "remastered", "remaster",
              "inspired", "by", "alpha", "beta"}  # seed-vouched; alpha/beta are volume names (Minecraft)


def _match_album_tokens(results, game_name, year=None):
    """Seed-vouched relaxation: the album's content words must equal the
    game's content words — "Sly Cooper Vol. I: The Thievius Raccoonus
    (Original Videogame Soundtrack)" passes for Sly Cooper and the Thievius
    Raccoonus, while "Spyro Remixed" or "Pac-Man Fever" introduce foreign
    words and stay rejected."""
    def content(norm):
        folded = re.sub(r"\b(vol|volume)\s+\d+\b", " ", _numfold(norm))  # volume numbers aren't identity
        return {t for t in folded.split()
                if t not in _TOKENS_OK and t != "i"}  # game numerals stay: HM 2 is not HM
    wants = [content(normalize_title(game_name))]
    if ":" in game_name:
        # subtitles drop off album titles ("Hotline Miami 2 (Official
        # Soundtrack)" for Wrong Number) — but only a NUMBERED head names one
        # game. A bare franchise head is media-brand territory: "Naruto
        # Shippuden: Ultimate Ninja 4" must not wear the anime's TV score,
        # which is the same era and has no owner row to claim it first.
        head_norm = normalize_title(game_name.split(":", 1)[0])
        head = content(head_norm)
        if head and head not in wants and _numeral_tail(head_norm) is not None:
            wants.append(head)
    if not wants[0]:
        return None
    bare_name = _numeral_tail(normalize_title(game_name)) is None
    best = best_key = None
    for r in results or []:
        if r.get("resultType") != "album" or not r.get("browseId"):
            continue
        if not _SOUNDTRACKY.search(r.get("title", "")):
            continue
        cand = content(normalize_title(r.get("title", "")))
        if cand not in wants:
            continue
        if year is not None and bare_name:
            # same era rule as the strict tier: bare franchise names span
            # reboots (Tomb Raider 1996/2013), so a dated album must sit
            # near the game
            try:
                if r.get("year") and abs(int(r["year"]) - year) > 2:
                    continue
            except (TypeError, ValueError):
                pass
        hit = _hit_from(r)
        if not hit:
            continue
        # volume numbers are bookkeeping for matching, but not for choosing:
        # prefer the un-volumed album, then the lowest volume, over whatever
        # search happened to rank first (Sims 4 once drew Vol. 2)
        m = re.search(r"\b(?:vol|volume)\.?\s*(\d+)", r.get("title", ""), re.IGNORECASE)
        key = (1, int(m.group(1))) if m else (0, 0)
        if best is None or key < best_key:
            best, best_key = hit, key
    return best


def _match_album_contains(results, game_name, year=None):
    """Seed-vouched containment: the album title carries the full game name
    plus soundtrack wording ("Portal 2: Songs to Test By (Original Game
    Soundtrack)"), with the live-service blacklist applied."""
    want = {t for t in _numfold(normalize_title(game_name)).split()
            if t not in _TOKENS_OK and t != "i"}
    if not want:
        return None
    bare_name = _numeral_tail(normalize_title(game_name)) is None
    for r in results or []:
        if r.get("resultType") != "album" or not r.get("browseId"):
            continue
        title = r.get("title", "")
        if _GAAS_BLACKLIST.search(title) or not _SOUNDTRACKY.search(title):
            continue
        cand = {t for t in _numfold(normalize_title(title)).split()
                if t not in _TOKENS_OK and t != "i"}
        if not want.issubset(cand):
            continue
        if year is not None and bare_name:
            try:
                if r.get("year") and abs(int(r["year"]) - year) > 2:
                    continue
            except (TypeError, ValueError):
                pass
        hit = _hit_from(r)
        if hit:
            return hit
    return None


def _match_album_purename(results, want_norm, year):
    """Some official albums carry no soundtrack wording at all — Jesper Kyd's
    "Hitman: Blood Money" is just the game's name. Accept the exact name when
    a real composer is credited AND the album year sits on the game's era;
    the year anchor is mandatory, because a same-name band album with no year
    proximity is exactly the ZeroSpace/Kidneythieves trap."""
    if year is None:
        return None
    for r in results or []:
        if r.get("resultType") != "album" or not r.get("browseId"):
            continue
        if _numfold(normalize_title(r.get("title", ""))) != _numfold(want_norm):
            continue
        if _GAAS_BLACKLIST.search(r.get("title", "")):
            continue
        try:
            if not r.get("year") or abs(int(r["year"]) - year) > 2:
                continue
        except (TypeError, ValueError):
            continue
        hit = _hit_from(r)
        if hit and hit["composers"]:  # named composer only: VA or self-credit stays out
            return hit
    return None


def _match_album_within(results, hay_norm):
    """Containment: an editorial headline carries the album's name inside it
    ("Atomic Owl vinyl reissue is now available…" ⊇ "Atomic Owl (OST)").
    Multi-word names only — single words match far too much."""
    for r in results or []:
        if r.get("resultType") != "album" or not r.get("browseId"):
            continue
        if not _SOUNDTRACKY.search(r.get("title", "")):
            continue
        n = normalize_title(r.get("title", ""))
        if len(n) < 6 or " " not in n or _numfold(n) not in _numfold(hay_norm):
            continue
        hit = _hit_from(r)
        if hit:
            return hit
    return None


def company_of(game):
    companies = game.get("involved_companies") or []
    devs = [c for c in companies if c.get("developer")] or companies
    name = ((devs[0].get("company") or {}).get("name") or "").strip() if devs else ""
    return name or None


# IGDB platform ids that are NOT consoles; anything else (PlayStation, Xbox,
# Nintendo, handhelds, and any future id) counts as a console release
_NONCONSOLE_PLATFORMS = {3, 6, 13, 14, 34, 39, 82, 163}  # Linux, PC, DOS, Mac, Android, iOS, web, SteamVR


def is_console(game):
    platforms = game.get("platforms") or []
    if not platforms:
        return None  # unknown, not "PC-only"
    return any(p not in _NONCONSOLE_PLATFORMS for p in platforms)


def genres_of(game):
    names = [(g.get("name") or "").strip() for g in game.get("genres") or []]
    return [n for n in names if n][:3] or None


def themes_of(game):
    """IGDB's themes (Horror, Fantasy, Science fiction...), all of them: they
    say how a game feels, where its genres say how it plays."""
    names = [(t.get("name") or "").strip() for t in game.get("themes") or []]
    return [n for n in names if n]


def parse_igdb(raw, resolve):
    games = json.loads(raw)
    if not isinstance(games, list):
        raise RuntimeError("igdb returned non-list")
    items, errors = [], 0
    for g in games:
        name = (g.get("name") or "").strip()
        stamp = g.get("first_release_date")
        if not name or not stamp:
            continue
        when = datetime.fromtimestamp(stamp, tz=timezone.utc)
        try:
            hit = _match_album(resolve(_query(name)), normalize_title(name), year=when.year)
        except Exception:
            errors += 1
            continue
        if not hit:
            continue  # released game, but no confidently-matching album on YTM
        cover = (g.get("cover") or {}).get("image_id")
        items.append({
            "title": f"{name} Soundtrack", "albumTitle": hit["title"],
            "game": name, "composers": hit["composers"],
            "company": company_of(g), "console": is_console(g), "genres": genres_of(g), "themes": themes_of(g),
            "url": f"https://www.igdb.com/games/{g.get('slug') or g.get('id')}",
            "date": when.strftime("%Y-%m-%d"),
            "ytmAlbumUrl": hit["url"],
            "art": hit["art"] or (f"https://images.igdb.com/igdb/image/upload/t_cover_big/{cover}.jpg" if cover else None)})
    if errors and not items:
        raise RuntimeError(f"all {errors} album lookups failed")
    return items


# ---------------- film and TV (FILM-TV-SPEC Phase B, MATCHER-FIX-SPEC) ----------------
# The screen matcher is its own lane, separate from the game rules. Every
# YouTube Music album is judged against a TMDb title, then resolve_screen
# hands albums out across all the titles in a batch at once, one album to
# one row. Rules, numbered as in MATCHER-FIX-SPEC.md:
#   1 exact title with soundtrack wording: composer credited, or the album
#     year within the window. The year guard stays because without it a
#     re-recording ("Music from Rogue One: A Star Wars Story", 2022) passes.
#   2 exact title with no wording at all: composer credited, or enough
#     plays, and in both cases the year within the window (the window keeps
#     The Last of Us show off the 2013 game album). Only the plays path sets
#     weakMatch.
#   3 the title inside a longer album name (franchise prefix or suffix):
#     soundtrack wording, composer credited, year within the window.
#   4 a TMDb title longer than the album only by an episode marker: the
#     same conditions as 3.
#   5 ranking: credited first, then exact over extended, then fewer extra
#     words, then the closer year.
#   6 an album goes to the title that matches it best, exact claims before
#     tolerant ones, whatever order the titles arrive in.
#   7 Pt and Vol read as Part and Volume before the sequel guard.
#   8 a second search on TMDb's original title, soundtrack wording in
#     Chinese and Japanese, and composer names in any script.
# For TV the year window is measured against every season's air year, so a
# later season is never an era miss.

TMDB_FILM_WINDOW_DAYS = 14
TMDB_FILM_VOTES = 5
TMDB_TV_WINDOW_DAYS = 60   # season scores trail the premiere by weeks
TMDB_TV_VOTES = 10
TMDB_PAGES = 2             # discover pages per daily run, 20 titles each
TMDB_TV_MAX_PAGES = 50     # the TV window pages until done; 541 shows (28 pages) at 10 votes when probed
TV_WINDOW_RESEARCH_DAYS = 7  # a show inside the window is searched at most once a week
TV_WINDOW_SEARCH_CAP = 60    # YouTube Music searches the TV window may spend in one run
TV_WINDOW_RUNS_KEPT = 30     # recent runs kept to say how often the cap binds
FILM_RECHECK_DAYS = (30, 60, 90)  # a film that left the window without an album is searched again at these ages
FILM_RECHECK_SEARCH_CAP = 60      # YouTube Music searches the recheck may spend in one run
SCREEN_YEAR_WINDOW = 2
WEAK_PLAYS_MIN = 100_000   # rule 2 without a composer: total plays on the album
UNCREDITED_PLAYS_FLOOR = 1_000  # an uncredited album by an unrelated act needs this many plays

# suffix remnants left after normalize_title has eaten its own suffixes
# ("Original Motion Picture Soundtrack" loses only the trailing word), plus
# edition and series wording, catalogued from live YTM album titles
_SCREEN_TAILS = (
    "music from the original motion picture",
    "soundtrack from the motion picture",
    "music from the motion picture",
    "original motion picture score",
    "original motion picture",
    "music from the original",
    "original score from the television series",
    "original television series",
    "original television",
    "music from the original tv series",
    "music from the original series",
    "music from the tv series",
    "soundtrack from the tv series",
    "music from the hbo original series",
    "music from the hbo series",
    "hbo original series",
    "soundtrack from the hbo original series",
    "music from the limited event series",
    "limited event series",
    "soundtrack from the netflix original series",
    "a netflix original series",
    "netflix original series",
    "soundtrack from the animated series",
    "music from the series",
    "music from the netflix original series",
    "the complete recordings",
    "expanded edition",
    "deluxe edition",
    "deluxe version",
    "special edition",
    "collector s anniversary edition",
    "anniversary edition",
    "remastered",
    "the album",
    "u s version",
    "music from the",        # "(Music From The Original Soundtrack)" after its suffix drops
    "soundtrack from the",
    "score from the",
    "music from",
    "soundtrack from",
    "score from",
    "selections from the",   # "(Selections from the Original Motion Picture Soundtrack)"
    "highlights from the",
    "excerpts from the",
    "the",                   # "(The Original Soundtrack)" leaves its article stranded
)
_SCREEN_HEADS = ("music for the motion picture ", "soundtrack from the ", "soundtrack from ",
                 "music from the ", "music from ")

# streaming-era series wording, network agnostic: "(Original Max Series
# Soundtrack)", "(Adult Swim Original Series Soundtrack)", "(Soundtrack
# from the Apple Original Film)". Network words are a closed list, so a
# title word is never mistaken for one.
_NET = (r"(?:netflix|hbo|max|apple|tv|amazon|prime|video|disney|hulu|paramount|peacock"
        r"|adult|swim|starz|showtime|cinemax|fx|amc|bbc|itv|sky|crunchyroll|cartoon|network"
        r"|nickelodeon|nbc|abc|cbs|fox|syfy|cw|mgm|epix|tnt|tbs|freeform|britbox|channel\s+4)")
_FORM = r"(?:(?:tv|television|limited|animated|anime|event)\s+)?(?:series|film|movie|documentary|special)"
_NETWORK_TAIL = re.compile(
    rf"\s+(?:(?:a|an|the)\s+)?(?:{_NET}\s+){{0,3}}original\s+(?:{_NET}\s+){{0,3}}{_FORM}"
    r"(?:\s+(?:soundtrack|score|ost))?$")
_FROM_TAIL = re.compile(
    rf"\s+(?:original\s+)?(?:soundtrack|music|score)\s+from\s+(?:(?:a|an|the)\s+)?(?:{_NET}\s+){{0,3}}"
    rf"(?:original\s+)?(?:{_NET}\s+){{0,3}}{_FORM}$")
# "(Music from the Original Series on Prime Video)"
_ON_NETWORK_TAIL = re.compile(
    rf"\s+(?:original\s+)?(?:music|soundtrack|score)\s+from\s+(?:the\s+)?(?:original\s+)?{_FORM}"
    rf"\s+on\s+(?:{_NET}\s+){{0,2}}{_NET}$")
_EDITION_TAIL = re.compile(
    r"\s+(?:\d+\s+(?:st|nd|rd|th)\s+anniversary(?:\s+edition)?|\d{4}\s+(?:mix|remaster|remastered))$")
# "(Expanded Motion Picture Soundtrack)" and kin. A qualifier is required, so
# "Star Trek: The Motion Picture" keeps the words that are its name.
_PICTURE_TAIL = re.compile(
    r"\s+(?:(?:expanded|extended|complete|deluxe|remastered)\s+(?:original\s+)?|original\s+)"
    r"motion\s+picture(?:\s+(?:soundtrack|score|ost))?$")
# rule 8: soundtrack wording in Chinese and Japanese album titles
_CJK_TAIL = re.compile(
    r"\s*(?:電影|电影|映画|影視|影视|劇場版|剧场版|動畫|动画|劇集|剧集)?\s*"
    r"(?:原聲帶|原聲大碟|原聲專輯|原声带|原声大碟|原声专辑|原聲|原声"
    r"|オリジナル\s*サウンドトラック|サウンドトラック)$")

_SEASON_MARK = re.compile(r"\b(?:season|series|book)\s+(\d+)\b")  # Infinity Train counts Books
_VOL_MARK = re.compile(r"\b(?:vol|volume)\s+(\d+)\b")   # a volume, never a season: Andor's first season shipped in three
_CHAPTER_MARK = re.compile(r"\bchapters?\s+\d+(\s+\d+)?\b")  # episode markers, never a season
_EPISODE_RANGE = re.compile(r"\bepisodes?\s+\d+(\s+\d+)?\b")  # "(Episodes 1-4)", a stretch of one season
_EPISODE_MARK = re.compile(r"\bepisode\s+(?:\d+|i)\b")  # "Episode I - The Phantom Menace"
_WORD_NUMS = {w: i for i, w in enumerate(
    "one two three four five six seven eight nine ten eleven twelve".split(), 1)}
_NUMBERED = re.compile(r"\b(season|series|book|volume|vol|part|pt|chapter)\s+("
                       + "|".join(_WORD_NUMS) + r")\b")
_ABBREV = re.compile(r"\b(pt|vol)\b(?=\s+(?:\d|i\b))")  # rule 7
_SEQUEL_TAIL = re.compile(r"^(?:(?:part|volume|chapter)\s+)?\d")
_FIRST_VOLUME = re.compile(r"^volume\s+1$")
_FIRST_VOLUME_TAIL = re.compile(r"\s+volume\s+1$")


# a TV album's subtitle, joined to the show's name by a colon or a dash,
# names a spin-off unless it carries a season marker or is only season
# wording: "Outlander: Blood of My Blood" is another show, "The Bad Batch -
# The Final Season" and "Dark: Cycle 1" are the show's own. Words after the
# name without a colon or dash ("Chainsaw Man Original Soundtrack EP") are
# never a subtitle.
_SUBTITLE_SEP = re.compile(r"\s*[:：]\s*|\s+[-–—]+\s*|\s*[-–—]+\s+")
_BRACKETED = re.compile(r"[(\[（【][^)\]）】]*[)\]）】]")
_SEASON_MARKER = re.compile(r"\b(?:seasons?|series|book|volume|vol|part|chapters?|episodes?|cycle|year|class)\s+\d+\b"
                            r"|\bseason\b")
_SEASON_WORDS = frozenset(
    "the final season seasons part year book series volume vol chapter chapters episode episodes and cycle "
    "st nd rd th first second third fourth fifth sixth seventh eighth ninth tenth".split())


def _spin_off_subtitle(title, wants):
    """The subtitle an album joins to a show's name when it names another
    show, or None."""
    raw = _BRACKETED.sub(" ", title)
    names = {" ".join(w) for w, ep, _ in wants if not ep}
    for m in _SUBTITLE_SEP.finditer(raw):
        # compared without stripping wording, so "ONE PIECE ORIGINAL
        # SOUNDTRACK -NEW WORLD-" is an album subtitle, not a show's
        head = _numfold(re.sub(r"\s+", " ", _PUNCT.sub(" ", raw[:m.start()].lower())).strip())
        if head not in names:
            continue
        rest = raw[m.end():]
        if not rest.strip() or _SEASON_MARKER.search(_screen_base(rest)):
            return None
        words = normalize_screen(rest, "tv").split()
        if words and not all(t.isdigit() or t in _SEASON_WORDS or t in _WORDING_WORDS for t in words):
            return " ".join(words)
        return None
    return None


def _is_sequel_tail(tail):
    """A numeral right after the title marks a sequel (Jaws 2, Part II,
    Chapter 2), except a bare Vol. 1, which only ever opens the title's
    own soundtrack (The Housemaid, Vol. 1)."""
    text = " ".join(tail)
    return bool(_SEQUEL_TAIL.match(text)) and not _FIRST_VOLUME.match(text)

# an album title must say it is a soundtrack, in any of these scripts;
# only rule 2 lets an exact title through without it
_SCREEN_WORDING = re.compile(r"\b(?:soundtrack|score|music from|music for the motion picture|ost)\b"
                             r"|原聲|原声|サウンドトラック", re.IGNORECASE)
_SCREEN_REJECT = re.compile(
    r"\b(inspired|tribute|karaoke|remix(es|ed)?|covers?|lullab|8.?bit|lo.?fi"
    r"|music box|relaxing|piano (covers?|versions?|tributes?|renditions?)"
    r"|orchestral adaptation|the best of|reimagined|anniversary celebration"
    r"|video ?game|videogame)\b", re.IGNORECASE)

# serial screen-knockoff acts seen in discovery, the missing-titles
# investigation and the walk-3 review, same doctrine as _COVERS_ARTISTS.
# "album" is an uploader literally named Album (Dora, Pet Sematary); Vita
# records covers of Korean drama songs.
_SCREEN_TRIBUTE = {"the soundtrack studio stars", "the london film score orchestra",
                   "the original movies orchestra", "movie sounds unlimited",
                   "the hollywood symphony orchestra",
                   "the hollywood symphony orchestra and voices",
                   "the hollywood symphony orchetsra",
                   "the roy hamilton orchestra", "relaxing piano crew",
                   "the o'neill brothers group", "john beal", "pink spirit",
                   "rewindmusic", "the remix station", "chill bros studios",
                   "tv hits", "jerrik dizlop", "tmc movie tunez", "tv theme band",
                   "the city of prague philharmonic orchestra", "movie magic instrumental",
                   "hollywood soundstage orchestra", "music legends", "the big movie orchestra",
                   "the virtua philharmonic orchestra & singers",
                   "union of sound", "the academy allstars", "ultimate heroes",
                   "friday night at the movies", "anthony anderson orchestra", "sonny king",
                   "mileena rayne", "jennifer athena galatis", "songs in cinema", "vita", "album"}


# A studio's name in front of a title is TMDb's, not the album's: "Marvel's
# Luke Cage" is released as "Luke Cage (Original Soundtrack Album)", and
# "DC's Legends of Tomorrow" as "Legends of Tomorrow". The title answers to
# both forms and is searched under both. A closed list, like the networks,
# so no title word is mistaken for a studio.
_STUDIO = (r"(?:marvel(?:\s+studios)?|disney|dc|dreamworks|pixar|lucasfilm"
           r"|tyler\s+perry|stephen\s+king|jim\s+henson)")
_STUDIO_RAW = re.compile(rf"^{_STUDIO}(?:'s|s'|')\s+", re.IGNORECASE)
_STUDIO_BASE = re.compile(rf"^{_STUDIO}(?:\s+s)?\s+")


def without_studio(name, folded=False):
    """A title without its leading studio possessive, or "" when it has
    none (or when the studio is all there is)."""
    short = (_STUDIO_BASE if folded else _STUDIO_RAW).sub("", name or "", count=1).strip()
    return short if short and short != (name or "").strip() else ""


def _screen_base(text):
    """normalize_title with numerals folded and numbered markers made
    uniform, so "Pt. Three", "Pt 3" and "Part III" all read "part 3"."""
    t = _numfold(normalize_title(text or ""))
    t = _NUMBERED.sub(lambda m: f"{m.group(1)} {_WORD_NUMS[m.group(2)]}", t)
    return _ABBREV.sub(lambda m: "part" if m.group(1) == "pt" else "volume", t)


def normalize_screen(title, medium=None):
    """The comparable form of an album title. For TV, season, volume, chapter
    and episode-range markers fold away (films keep them: Vol. 2 is another film);
    motion-picture, series and edition tails drop, Chinese and Japanese
    soundtrack words drop, and a leading "Soundtrack From" unwraps.
    "Westworld: Season 1 (Music from the HBO Series)" comes out "westworld"."""
    base = _screen_base(title)
    t = base
    first_volume = _FIRST_VOLUME_TAIL if medium == "film" else None
    if medium != "film":
        t = _SEASON_MARK.sub(" ", t)
        t = _VOL_MARK.sub(" ", t)
        t = _CHAPTER_MARK.sub(" ", t)
        t = _EPISODE_RANGE.sub(" ", t)
    t = re.sub(r"\s+", " ", t).strip()
    stripped = True
    while stripped:
        stripped = False
        t2 = _screen_base(t)  # an edition tail can hide a plain suffix behind it
        if t2 and t2 != t:
            t, stripped = t2, True
        for tail in _SCREEN_TAILS:  # curated wording first, the general patterns after
            if t.endswith(" " + tail):
                t = t[: -len(tail)].strip()
                stripped = True
        for rx in (_ON_NETWORK_TAIL, _FROM_TAIL, _NETWORK_TAIL, _EDITION_TAIL, _PICTURE_TAIL, _CJK_TAIL,
                   first_volume):
            if rx is None:
                continue
            t2 = rx.sub("", t).strip()
            if t2 and t2 != t:
                t, stripped = t2, True
    for head in _SCREEN_HEADS:
        if t.startswith(head) and len(t) > len(head) + 3:
            t = t[len(head):]
            break
    return t or base


_SEASON_RANGE = re.compile(r"\bseasons?\s+\d+(?:\s+(?:and\s+|to\s+)?\d+)+\b|\bseasons\s+\d+\b")


def _season_of(title):
    """The season an album title names, or None. A title naming several
    seasons ("Season 1 & 2", "Seasons 5 - 6") names none. A volume is never
    read as a season; screen_slot places a volume the title gives no season."""
    base = _screen_base(title)
    if _SEASON_RANGE.search(base):
        return None
    m = _SEASON_MARK.search(base)
    return int(m.group(1)) if m else None


def _volume_of(title):
    """The volume an album title names, or None."""
    m = _VOL_MARK.search(_screen_base(title))
    return int(m.group(1)) if m else None


def _screen_wants(info):
    """The token lists a title answers to: its TMDb title and its original
    title, each also without an episode marker (rule 4). Each entry is
    (tokens, from_episode_strip, words_dropped)."""
    seen, out = set(), []
    for name in (info.get("name"), info.get("original")):
        if not name:
            continue
        full = _screen_base(name)
        if info.get("medium") == "film":
            full = _FIRST_VOLUME_TAIL.sub("", full).strip() or full  # same fold as the album side
        short = re.sub(r"\s+", " ", _EPISODE_MARK.sub(" ", full)).strip()
        for form, ep in ((full, False), (short, True), (without_studio(full, folded=True), False)):
            if form and form not in seen:
                seen.add(form)
                out.append((form.split(), ep, len(full.split()) - len(form.split())))
    return out


# words that only say an album is a soundtrack, or which edition it is. An
# album whose words beyond the title are all of these names the title
# itself: "Alien: Covenant (Original Soundtrack Album)". Numerals count only
# as an ordinal not right after "the" (Friday the 13th keeps its number), a
# remaster date, a collector's edition number, or one of the title's own
# years (King Kong's "Original 1933 Motion Picture Soundtrack"), so a sequel
# number never qualifies. "Motion picture" never counts right after "the"
# unless a soundtrack word sits beside it, so "Star Trek: The Motion
# Picture" still names another film than Star Trek. Special, film, movie
# and series stay out: Nowhere Special is not Nowhere, The Simpsons Movie
# is not The Simpsons.
_WORDING_WORDS = frozenset(
    "original soundtrack soundtracks score music from the album ost complete expanded extended "
    "deluxe collector collectors edition version remastered remaster restored recording "
    "anniversary collection official selections highlights excerpts".split())
_WORDING_PHRASES = re.compile(
    r"\b(?:(?<!the )\d+ (?:st|nd|rd|th)|remaster(?:ed)? \d{4}|\d{4} (?:remaster(?:ed)?|mix)"
    r"|collector s (?:anniversary )?edition(?: volume \d+)?|special edition"
    r"|(?:score|music|soundtrack|songs) from the motion pictures?"
    r"|motion pictures? (?:soundtrack|score|ost)|(?<!the )motion pictures?)\b")


def _only_wording(tokens, years=()):
    dates = {str(y) for y in years}
    rest = _WORDING_PHRASES.sub(" ", " ".join(t for t in tokens if t not in dates)).split()
    return bool(tokens) and all(t in _WORDING_WORDS for t in rest)


_REL_RANK = {"exact": 0, "episode": 1, "extended": 1}


def _relation(tokens, wants, years=()):
    """How an album's tokens relate to a title: ("exact", 0, []),
    ("episode", extra, tail) for rule 4, ("extended", extra, tail) for
    rule 3, or None when the album names a different work."""
    best = None
    for w, ep, dropped in wants:
        n = len(w)
        rel = None
        if tokens == w:
            rel = ("episode", dropped, []) if ep else ("exact", 0, [])
        else:
            for i in range(len(tokens) - n + 1):
                if tokens[i:i + n] == w:
                    head = tokens[:i]
                    # an article right before the title changes the name: The Invasion
                    if (not ep and not (head and head[-1] == "the") and not _only_wording(w)
                            and _only_wording(head + tokens[i + n:], years)):
                        rel = ("exact", 0, [])
                    else:
                        rel = ("episode" if ep else "extended", len(tokens) - n + dropped, tokens[i + n:])
                    break
        if rel and (best is None or (_REL_RANK[rel[0]], rel[1]) < (_REL_RANK[best[0]], best[1])):
            best = rel
    return best


def _has_cjk(text):
    return any(ord(ch) > 0x2E80 for ch in text)


def _name_in(short, long):
    if not short or not long:
        return False
    return len(short) >= (2 if _has_cjk(short) else 4) and short in long


def _name_forms(name):
    """A normalized name, plus the same name without spaces when it is
    written in Chinese or Japanese: TMDb spells 川井 憲次 with a space and
    YouTube Music credits 川井憲次 without one. Latin names lose their accents
    (TMDb credits Roque Baños, YouTube Music Roque Banos) and are joined only
    for the whole-name comparison in _credited."""
    n = normalize_title(name)
    if n and not _has_cjk(n):
        n = "".join(ch for ch in unicodedata.normalize("NFKD", n) if not unicodedata.combining(ch))
    return [n, n.replace(" ", "")] if (n and " " in n and _has_cjk(n)) else ([n] if n else [])


def _credited(artists, names):
    """Whether a TMDb-credited composer, under any of their names, appears
    among the album's artists. Spaces and hyphens never decide it: TMDb's
    Jung Jae-il is YouTube Music's jung jaeil, compared as whole names so
    Hans Zimmer never matches a longer run of letters."""
    keys = [k for n in names if n for k in _name_forms(n)]
    joined = {k.replace(" ", "") for k in keys if len(k.replace(" ", "")) >= 6}
    for a in artists:
        forms = _name_forms(a)
        if any(f == k for k in keys for f in forms):
            return True  # the same name exactly, however short: BT, Rob, Air
        if any(_name_in(k, f) or _name_in(f, k) for k in keys for f in forms):
            return True
        if any(f.replace(" ", "") in joined for f in forms):
            return True
    return False


def _album_plays(album_fn, browse_id):
    try:
        return _plays_total(ytm_tracks_from(album_fn(browse_id))) or 0
    except Exception:
        return None


def _album_plays_known(album_fn, browse_id):
    """Total plays on an album page, or None when the page cannot be read or
    carries no play counts. Unlike _album_plays, silence is not zero."""
    try:
        album = album_fn(browse_id)
    except Exception:
        return None
    return _plays_total(ytm_tracks_from(album)) if album else None


# an album that names the other medium is that medium's album: "M*A*S*H
# (Original Motion Picture Soundtrack)" is the film's, "Midnight Sun
# (Original Soundtrack from the TV Series)" the show's. A title whose own
# name carries the word (A Series of Unfortunate Events) is exempt.
_OTHER_MEDIUM = {
    "tv": re.compile(r"\bmotion pictures?\b|\bmovies?\b|\bfilms?\b|劇場版|映画", re.IGNORECASE),
    "film": re.compile(r"\bseries\b|\bseasons?\b", re.IGNORECASE),
}
# a video game's album, named in the title or the artist credit ("Original
# Game Soundtrack", "EA Games Soundtrack"), never lands on a film or TV row
# unless the title itself is about a game (Squid Game, Game Night)
_GAME_WORDING = re.compile(r"\b(?:original\s+)?games?\s+(?:soundtracks?|score|music|ost)\b|\boriginal\s+game\b",
                           re.IGNORECASE)


def weak_artist_ok(artists, info):
    """The plays-only path (rule 2 with no composer) is for albums credited
    to Various Artists or to the work itself (Infinity Train, The
    Intouchables), Disney included beside its cast (High School Musical). A
    bare title by any other act is someone else's record: the Royal
    Philharmonic's Bohemian Rhapsody, a dance act's Frozen, Simple Plan's
    live EP named Jimmy Kimmel Live!"""
    names = [_screen_base(n) for n in (info.get("name"), info.get("original")) if n]
    return bool(artists) and all(
        a.lower() in ("various artists", "disney") or any(n and n in _screen_base(a) for n in names)
        for a in artists)


def _year_of(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def screen_classify(results, info, album_fn=None):
    """Every album result judged against one title. Each entry carries a
    verdict: the rule that accepted it, or the first rule that turned it
    away. Accepted entries also carry what ranking and resolution need.
    info: medium, name, original, years, composers, aliases."""
    wants = _screen_wants(info)
    names = list(info.get("composers") or []) + list(info.get("aliases") or [])
    years = [y for y in info.get("years") or [] if y]
    medium = info.get("medium")
    out, seen = [], set()
    for rank, r in enumerate(results or []):
        title = r.get("title", "")
        artists = [a["name"] for a in r.get("artists", []) or [] if a.get("name")]
        e = {"title": title, "year": r.get("year"), "artists": artists, "rank": rank,
             "accepted": False}
        bid = r.get("browseId")
        if r.get("resultType") != "album" or not bid:
            out.append(dict(e, verdict="not an album result"))
            continue
        if bid in seen:
            continue
        seen.add(bid)
        e["url"] = "https://music.youtube.com/browse/" + bid
        m = _SCREEN_REJECT.search(title)
        if m:
            out.append(dict(e, verdict=f"reject vocabulary '{m.group(0)}'"))
            continue
        bad = next((a for a in artists if a.lower() in _COVERS_ARTISTS
                    or a.lower() in _SCREEN_TRIBUTE), None)
        if bad:
            out.append(dict(e, verdict=f"tribute artist '{bad}'"))
            continue
        if medium in ("film", "tv"):
            game = _GAME_WORDING.search(title) or next(
                (m for m in (_GAME_WORDING.search(a) for a in artists) if m), None)
            if game and "game" not in " ".join(n for n in (info.get("name"), info.get("original")) if n).lower():
                out.append(dict(e, verdict=f"medium: '{game.group(0)}' names a video game"))
                continue
        other = _OTHER_MEDIUM.get(medium)
        hit = other.search(title) if other else None
        if hit and not other.search(" ".join(n for n in (info.get("name"), info.get("original")) if n)):
            out.append(dict(e, verdict=f"medium: '{hit.group(0)}' names a {'film' if medium == 'tv' else 'series'}"))
            continue
        tokens = normalize_screen(title, medium).split()
        e["normalized"] = " ".join(tokens)
        rel = _relation(tokens, wants, years)
        if rel is None:
            out.append(dict(e, verdict="title: the album names a different work"))
            continue
        kind, extra, tail = rel
        if kind != "exact" and tail and _is_sequel_tail(tail):
            out.append(dict(e, verdict=f"sequel guard (tail '{' '.join(tail)}')"))
            continue
        spin = _spin_off_subtitle(title, wants) if medium == "tv" and kind == "extended" else None
        if spin:
            out.append(dict(e, verdict=f"spin-off: the subtitle '{spin}' names another show"))
            continue
        credited = _credited(artists, names)
        yr = _year_of(r.get("year"))
        if yr is None and album_fn and years:
            # a search result sometimes arrives without its year (The Wolf of
            # Wall Street on the Actions runner); the album page carries it
            try:
                yr = _year_of((album_fn(bid) or {}).get("year"))
            except Exception:
                yr = None
            if yr is not None:
                e.update(year=str(yr), yearFrom="album")
        gap = min(abs(yr - y) for y in years) if (yr is not None and years) else None
        near = gap is not None and gap <= SCREEN_YEAR_WINDOW
        if medium == "tv":
            # an album naming a season the show lacks belongs to a namesake
            # when the show could not have that season yet (beyond the next
            # one TMDb could add) or the album predates the show: "Doctor Who
            # Series 10" is the 2005 show's, not the 2024 show's, whose
            # seasons stop at 2. The next season is kept, since TMDb lists
            # anime seasons late (Frieren's second)
            named = _season_of(title)
            aired = {int(n): d for n, d in (info.get("seasons") or {}).items() if str(n).isdigit() and d}
            first = min((int(d[:4]) for d in aired.values() if d[:4].isdigit()), default=None)
            if named is not None and aired and named not in aired and (
                    named > max(aired) + 1 or (yr is not None and first and yr < first)):
                out.append(dict(e, verdict=f"season: the show has no season {named} (its seasons stop at {max(aired)})"))
                continue
        wording = bool(_SCREEN_WORDING.search(title))
        e.update(credited=credited, gap=gap, extra=extra, worded=wording)
        era = "is outside the window" if gap is not None else "is unknown"
        klass, weak, ok, why = "exact", False, False, ""
        if kind == "exact" and wording:
            rule, ok = "1 exact title", credited or near
            why = f"rule 1: no credited composer and the album year {era}"
        elif kind == "exact":
            if credited:
                rule, ok = "2 bare title, composer credited", near
                why = f"rule 2: composer credited but the album year {era}"
            elif not near:
                rule, why = "2 bare title", f"rule 2: no wording, no credited composer, and the album year {era}"
            elif not weak_artist_ok(artists, info):
                rule, klass, weak = "2 bare title by plays (weak)", "weak", True
                why = (f"weak guard: a bare title credited to {', '.join(artists) or 'no artist'}, "
                       f"neither Various Artists nor the work")
            else:
                plays = _album_plays(album_fn, bid) if album_fn else None
                e["plays"] = plays
                rule, klass, weak = "2 bare title by plays (weak)", "weak", True
                ok = plays is not None and plays >= WEAK_PLAYS_MIN
                why = (f"rule 2: no wording or credited composer, plays "
                       f"{plays if plays is not None else 'unknown'} below {WEAK_PLAYS_MIN}")
        else:
            klass = "extended"
            rule = "4 episode marker" if kind == "episode" else "3 franchise prefix or suffix"
            ok = wording and credited and near
            missing = [need for need, have in (
                ("soundtrack wording", wording), ("the credited composer", credited),
                ("the album year within the window" if gap is not None else "a known album year", near))
                if not have]
            why = f"rule {rule[0]}: needs " + ", ".join(missing)
        if not ok:
            out.append(dict(e, verdict=why))
            continue
        if not credited and not weak and album_fn and not weak_artist_ok(artists, info):
            # plays floor: an album by an act that is neither the composer,
            # Various Artists nor the work is someone else's record unless
            # people play it (Gringo by Antonio Mainenti, 37 plays)
            plays = _album_plays_known(album_fn, bid)
            e["plays"] = plays
            if plays is not None and plays < UNCREDITED_PLAYS_FLOOR:
                out.append(dict(e, verdict=f"plays floor: {plays} plays, no credited composer, "
                                           f"credited to {', '.join(artists)}"))
                continue
        people = [a for a in artists if a.lower() != "various artists"
                  and normalize_title(a) != normalize_title(info.get("name") or "")]
        thumbs = sorted((t for t in r.get("thumbnails", []) or [] if t.get("url")),
                        key=lambda t: t.get("width") or 0)
        out.append(dict(e, accepted=True, verdict="ACCEPTED by rule " + rule, rule=rule,
                        klass=klass, weak=weak,
                        url="https://music.youtube.com/browse/" + bid,
                        art=thumbs[-1]["url"] if thumbs else None,
                        season=_season_of(title) if medium != "film" else None,
                        volume=_volume_of(title) if medium != "film" else None,
                        composers=list(info.get("composers") or []) or people,
                        composersFrom="tmdb" if info.get("composers") else ("album" if people else None),
                        overlap=credited, dist=gap if gap is not None else 999))
    return out


def screen_matches(results, info, album_fn=None):
    return [c for c in screen_classify(results, info, album_fn) if c["accepted"]]


_COMPILATION_WORDING = re.compile(
    r"\bmusic from (?:and inspired by )?the (?:original )?(?:motion picture|film|movie)\b"
    r"|\bsongs? from\b", re.IGNORECASE)


def is_songs_album(c):
    """A licensed-song compilation rather than a score: no credited
    composer, and the album is credited only to Various Artists or its
    title uses compilation wording ("Music From The Motion Picture").
    A credited composer's album never counts, whatever its wording
    (Inception), and neither does one credited to the show itself
    (Infinity Train). Flag only: scores-only filtering can come later."""
    if c.get("credited"):
        return False
    artists = [a.lower() for a in c.get("artists") or []]
    various_only = bool(artists) and all(a == "various artists" for a in artists)
    return various_only or bool(_COMPILATION_WORDING.search(c.get("title") or ""))


# ---------------- scores versus songs, one track at a time ----------------
HIT_PLAYS = 50_000_000     # a track this played is a hit by a performer; no unknown composer's cue gets here
CO_ACT_PLAYS = 5_000_000   # once the credited composer is found on the album, an extra act is a co-composer only below this
_CAST_CREDIT = re.compile(r"\b(?:cast|elenco|ensemble|company)\b", re.IGNORECASE)


def _various_artist(name):
    n = (name or "").strip().lower()
    return n.startswith("various") or n.startswith("varios") or n in ("va", "v.a.")


def score_names(composers, aliases, album_artists, tracks, genres=(), medium=None):
    """The names a track must be credited to for it to count as score.
    TMDb's composers with their aliases always count. The album's own
    credited acts count too, so an album by a composer TMDb never listed
    (Fringe by Chris Tilton) or listed under another name (Zimmer credited,
    Balfe on the album) keeps its cues, minus the acts that are plainly
    performers: a cast credit, any act on a film TMDb files under Music
    (biopics and musicals), and any act with a hit on the album, HIT_PLAYS
    on one of its tracks. Bands and singers have hits; TV composers do not.
    When the credited composer is already found on the album's tracks, an
    extra act is a co-composer only while its tracks stay under CO_ACT_PLAYS:
    Kamen Rider's second composer does, Magnolia's Aimee Mann does not."""
    names = [n for n in (composers or []) if n] + [a for a in (aliases or []) if a]
    musical = medium == "film" and "Music" in (genres or [])
    found = bool(names) and any(_credited(_track_credits(t), names) for t in tracks or [])
    floor = CO_ACT_PLAYS if found else HIT_PLAYS
    for act in album_artists or []:
        if not act or _various_artist(act) or _CAST_CREDIT.search(act) or musical:
            continue
        top = max((_plays_num(t.get("plays")) or 0 for t in tracks or []
                   if _credited([a for a in t.get("artists") or [] if a], [act])), default=0)
        if top >= floor:
            continue
        if not _credited([act], names):
            names.append(act)
    return names


def _track_credits(t):
    """A track's named artists plus a classical byline ("Zimmer: Dear
    Clarice" by an orchestra), the names a composer can be found under."""
    artists = [a for a in t.get("artists") or [] if a and not _various_artist(a)]
    title = t.get("title") or ""
    return artists + ([title.split(":", 1)[0]] if artists and ":" in title else [])


def mark_songs(tracks, names):
    """song: true on every track credited to named artists none of whom is
    a score composer. A track credited to nobody, or only to Various
    Artists, carries no evidence and stays score. Returns (named, score):
    tracks with named artists, and those among them by a composer."""
    named = score = 0
    for t in tracks:
        t.pop("song", None)
        credits = _track_credits(t)
        if not credits:
            continue
        named += 1
        if names and _credited(credits, names):
            score += 1
        else:
            t["song"] = True
    return named, score


def judge_tracks(r, tracks, songs_pins=None):
    """A film or TV row's tracks judged one by one: song flags on the
    tracks, scoresN and songsAlbum on the row. songsAlbum now means fewer
    than half of the album's tracks are score (a track nobody is credited on
    counts as score, so one named song on an otherwise uncredited album
    never flags it). Rows whose composers are the album's own acts
    (composersFrom album) judge those acts like any album act, never as
    TMDb credits. A songs pin from screen-overrides.json (album url ->
    "score" | "songs") is applied after the rule: score clears every song
    mark, songs marks every track. Returns the tally, or None when the
    tracks carry no artists yet (fill_artists.py has not reached the row)."""
    if _medium(r) == "game" or not tracks or not all("artists" in t for t in tracks):
        return None
    tmdb = [] if r.get("composersFrom") == "album" else list(r.get("composers") or [])
    names = score_names(tmdb, r.get("composerAliases"), r.get("albumArtists"), tracks,
                        r.get("genres"), _medium(r))
    named, score = mark_songs(tracks, names)
    pin = (songs_pins or {}).get(r.get("ytmAlbumUrl") or "")
    if pin == "score":
        for t in tracks:
            t.pop("song", None)
    elif pin == "songs":
        for t in tracks:
            t["song"] = True
    r["scoresN"] = sum(1 for t in tracks if not t.get("song"))
    songs = r["scoresN"] * 2 < len(tracks)
    if songs:
        r["songsAlbum"] = True
    else:
        r.pop("songsAlbum", None)
    return {"named": named, "score": score, "songs": songs, "names": names, "pinned": pin}


def claimed_albums(releases):
    """Albums rows currently wear. A retired row keeps its album for the
    listener's history but no longer holds it against the row it belongs to."""
    return {r["ytmAlbumUrl"] for r in releases if r.get("ytmAlbumUrl") and not r.get("retired")}


_CLASS_RANK = {"exact": 0, "extended": 1, "weak": 2}


def _rank_key(c):
    """Rule 5, a title choosing among its albums: credited first, then exact
    over extended, fewer extra words, closer year. A dead heat goes to the
    album that says it is a soundtrack before search order decides, so
    Fellowship keeps its soundtrack album over the Complete Recordings."""
    return (not c["credited"], _CLASS_RANK[c["klass"]], c["extra"],
            c["gap"] if c["gap"] is not None else 99, not c.get("worded"), c["rank"])


def _claim_key(c, slot):
    """Rule 6, an album choosing among the titles that want it: an exact
    claim beats a tolerant one before anything else is compared."""
    return (_CLASS_RANK[c["klass"]], not c["credited"], c["extra"],
            c["gap"] if c["gap"] is not None else 99, not c.get("worded"), str(slot))


def resolve_screen(slots, reserved=()):
    """Hand albums out across every title in a batch at once. slots maps a
    row target, ("film", id) or ("tv", id, season, volume), to its accepted
    candidates. Each title takes its best album by rule 5; an album wanted
    by several goes to the best claim by rule 6, and the displaced title
    moves on to its next choice. Albums in reserved are never handed out.
    The outcome does not depend on the order titles arrive in. Returns
    (winner by slot, conflicts as (album url, winning slot, losing slot))."""
    reserved = set(reserved or ())
    prefs = {k: sorted((c for c in cands if c["url"] not in reserved), key=_rank_key)
             for k, cands in slots.items()}
    nxt = dict.fromkeys(prefs, 0)
    holder, conflicts = {}, []
    queue = sorted(prefs, key=str)
    while queue:
        k = queue.pop(0)
        while nxt[k] < len(prefs[k]):
            c = prefs[k][nxt[k]]
            nxt[k] += 1
            held = holder.get(c["url"])
            if held is None:
                holder[c["url"]] = (k, c)
                break
            hk, hc = held
            if _claim_key(c, k) < _claim_key(hc, hk):
                holder[c["url"]] = (k, c)
                conflicts.append((c["url"], k, hk))
                queue.append(hk)
                break
            conflicts.append((c["url"], hk, k))
    return {k: c for k, c in holder.values()}, conflicts


def screen_slot(info, c):
    """The row an accepted album fills, and where its season came from. A
    film is one row. A show has one row per album, season and volume read
    from the title ("Season 2 - Vol. 3"). A volume whose title names no
    season belongs to the most recent season that premiered on or before
    the album's release date (c["releaseDate"], from Apple or Deezer), or,
    with only a year to go on, before that year ended; a one-season show's
    volumes are its season. A volume the overrides mark season-less
    (volumesSeasonless: True for every volume of the show, or a set of
    album urls) and a volume released before any season aired stay
    season-less. Returns (slot, "title" | "release date" | "release year" |
    "only season" | "override" | "season-less" | None)."""
    if info["medium"] == "film":
        return ("film", info["id"]), None
    season, volume = c.get("season"), c.get("volume")
    if season is not None:
        return ("tv", info["id"], season, volume), "title"
    if volume is None:
        return ("tv", info["id"], None, None), None
    if _SEASON_RANGE.search(_screen_base(c.get("title") or "")):
        return ("tv", info["id"], None, volume), "several seasons"
    seasonless = info.get("volumesSeasonless")
    if seasonless is True or (seasonless and c.get("url") in seasonless):
        return ("tv", info["id"], None, volume), "override"
    seasons = {int(n): d for n, d in (info.get("seasons") or {}).items() if str(n).isdigit() and int(n) > 0}
    if len(seasons) == 1:
        return ("tv", info["id"], next(iter(seasons)), volume), "only season"
    date, how = (c.get("releaseDate") or "")[:10], "release date"
    if not date and _year_of(c.get("year")):
        date, how = f"{_year_of(c.get('year'))}-12-31", "release year"
    aired = sorted((d, n) for n, d in seasons.items() if d and date and d <= date)
    if aired:
        return ("tv", info["id"], aired[-1][1], volume), how
    return ("tv", info["id"], None, volume), "season-less"


def date_volumes(cands, date_fn):
    """Full release dates for volume albums whose titles name no season, so
    screen_slot can place them by season premiere dates. A failed lookup
    leaves the album to its year."""
    if not date_fn:
        return
    for c in cands:
        if c.get("volume") is not None and c.get("season") is None and not c.get("releaseDate"):
            try:
                c["releaseDate"] = date_fn(c["title"], c.get("year"))
            except Exception:
                pass


def screen_slots(info, cands):
    """Row targets for one title, each TV album tagged with where its season
    came from (seasonFrom)."""
    if info["medium"] == "film":
        return {("film", info["id"]): cands}
    out = {}
    for c in cands:
        slot, how = screen_slot(info, c)
        if how:
            c["seasonFrom"] = how
        out.setdefault(slot, []).append(c)
    return out


SCREEN_OVERRIDES_PATH = ROOT / "collector" / "screen-overrides.json"
YTM_BROWSE = "https://music.youtube.com/browse/"


def load_screen_overrides(path=None):
    """collector/screen-overrides.json, or no overrides when it is missing."""
    try:
        d = json.loads(Path(path or SCREEN_OVERRIDES_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def screen_override_sets(overrides):
    """screen-overrides.json as lookups every screen leg shares: excluded
    (medium, TMDb id, album url), season-less volume shows ({TMDb id: True,
    or a set of album urls}), pins by row slot, and the pinned album urls."""
    overrides = overrides or {}
    excluded = {(x["medium"], str(x["tmdb"]), YTM_BROWSE + x["album"]) for x in overrides.get("exclude", [])}
    seasonless = {str(x["tmdb"]): ({YTM_BROWSE + a for a in x["albums"]} if x.get("albums") else True)
                  for x in overrides.get("seasonlessVolumes", [])}
    pins = {}
    for medium in ("film", "tv"):
        for p in overrides.get(medium, []):
            tid = str(p["tmdb"])
            pins[("film", tid) if medium == "film" else ("tv", tid, p.get("season"), p.get("volume"))] = p
    songs = {YTM_BROWSE + x["album"]: x["verdict"] for x in overrides.get("songs", [])
             if x.get("album") and x.get("verdict") in ("score", "songs")}
    return {"excluded": excluded, "seasonless": seasonless, "pins": pins,
            "pinnedUrls": {YTM_BROWSE + p["album"] for p in pins.values()}, "songs": songs}


def pin_candidate(p, info, results, album_fn=None):
    """A pin as a winning candidate, built from the title's search result for
    that album when the search shows it, else from the album's own page, else
    from the pin itself. A search returns eight albums, so a pin for a later
    season or volume (Warrior seasons 2 and 3) is usually not among them, and
    its page is the only place its act and its art can come from."""
    result = next((r for r in results or [] if r.get("browseId") == p["album"]), None) or {}
    if not result and album_fn:
        page = album_fn(p["album"]) or {}
        result = {k: v for k, v in (("title", page.get("title")), ("year", page.get("year")),
                                    ("artists", page.get("artists")), ("thumbnails", page.get("thumbnails")))
                  if v}
    artists = [a["name"] for a in result.get("artists") or [] if a.get("name")]
    thumbs = sorted((t for t in result.get("thumbnails") or [] if t.get("url")), key=lambda t: t.get("width") or 0)
    names = list(info.get("composers") or []) + list(info.get("aliases") or [])
    tv = info.get("medium") == "tv"
    return {"title": result.get("title") or p.get("albumTitle"), "url": YTM_BROWSE + p["album"],
            "art": thumbs[-1]["url"] if thumbs else None, "rule": "pinned by screen-overrides.json",
            "klass": "exact", "credited": bool(names) and _credited(artists, names), "extra": 0, "gap": None,
            "worded": True, "weak": False, "accepted": True,
            "season": p.get("season") if tv else None, "volume": p.get("volume") if tv else None,
            "year": result.get("year"), "seasonFrom": "override" if tv else None,
            "composers": list(info.get("composers") or []) or [a for a in artists if a.lower() != "various artists"],
            "composersFrom": "tmdb" if info.get("composers") else "album",
            "rank": 0, "artists": artists, "plays": None, "pinned": True}


def screen_title_slots(info, results, album_fn, sets, date_fn=None):
    """One title's row slots with screen-overrides.json applied: an excluded
    album never lands on that title, an album pinned anywhere lands only on
    its pin, a season-less show's volumes stay season-less, and a pin takes
    its slot."""
    medium, tid = info["medium"], str(info["id"])
    if medium == "tv" and tid in sets["seasonless"]:
        info = dict(info, volumesSeasonless=sets["seasonless"][tid])
    cands = [c for c in screen_matches(results, info, album_fn)
             if (medium, tid, c["url"]) not in sets["excluded"] and c["url"] not in sets["pinnedUrls"]]
    date_volumes(cands, date_fn)
    slots = screen_slots(info, cands)
    for slot, p in sets["pins"].items():
        if slot[0] == medium and slot[1] == tid:
            slots[slot] = [pin_candidate(p, info, results)]
    return slots


def screen_queries(info):
    """Rule 8: the title's search, plus one on TMDb's original title when it
    reads differently, plus one without a leading studio possessive, whose
    albums carry the plain name ("Marvel's Luke Cage" -> Luke Cage)."""
    queries = [_query(info["name"])]
    orig = info.get("original")
    if orig and _screen_base(orig) != _screen_base(info["name"]):
        queries.append(_query(orig))
    for name in (info["name"], orig):
        short = without_studio(name)
        if short and _query(short) not in queries:
            queries.append(_query(short))
    return queries


def screen_search(resolve, info):
    """Every query for a title, results merged in order with repeats dropped."""
    merged, seen = [], set()
    for q in screen_queries(info):
        for r in resolve(q) or []:
            key = r.get("browseId") or id(r)
            if key not in seen:
                seen.add(key)
                merged.append(r)
    return merged


def match_film(results, name, year, composers, aliases=None, original=None, album_fn=None):
    """One film, one album, for callers holding search results already."""
    info = {"medium": "film", "id": "match", "name": name, "original": original,
            "years": [year] if year else [], "composers": list(composers or []),
            "aliases": list(aliases or [])}
    winners, _ = resolve_screen(screen_slots(info, screen_matches(results, info, album_fn)))
    return winners.get(("film", "match"))


def tv_season_albums(results, show, year, composers, season_years=None, aliases=None,
                     original=None, album_fn=None):
    """One album per row slot (season and volume), season-less albums sharing one slot."""
    info = {"medium": "tv", "id": "match", "name": show, "original": original,
            "years": sorted({y for y in [year, *(season_years or [])] if y}),
            "composers": list(composers or []), "aliases": list(aliases or [])}
    winners, _ = resolve_screen(screen_slots(info, screen_matches(results, info, album_fn)))
    return [winners[k] for k in sorted(winners, key=lambda k: (k[2] is None, k[2] or 0, k[3] or 0))]


TMDB_IMG = "https://image.tmdb.org/t/p/w500"


def _tmdb_get(path, **params):
    key = os.environ.get("TMDB_API_KEY", "")
    if not key:
        raise RuntimeError("TMDB_API_KEY not set")
    headers = {"User-Agent": USER_AGENT}
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    else:
        params["api_key"] = key
    resp = requests.get(f"https://api.themoviedb.org/3/{path}", params=params,
                        headers=headers, timeout=30)
    resp.raise_for_status()
    return resp.json()


_TMDB_GMAP = {}
_PERSON_AKA = {}


def _tmdb_genre_map(kind):
    if kind not in _TMDB_GMAP:
        _TMDB_GMAP[kind] = {g["id"]: g["name"]
                            for g in _tmdb_get(f"genre/{kind}/list").get("genres", [])}
    return _TMDB_GMAP[kind]


def _aliases(people):
    """Rule 8: every other name TMDb knows a composer by, any script."""
    names = []
    for p in people:
        pid = p.get("id")
        if pid is None:
            continue
        if pid not in _PERSON_AKA:
            try:
                _PERSON_AKA[pid] = [n for n in _tmdb_get(f"person/{pid}").get("also_known_as") or [] if n]
            except Exception:
                _PERSON_AKA[pid] = []  # aliases only widen a match; a miss costs nothing
        names.extend(_PERSON_AKA[pid])
    return names


def tmdb_credits(kind, tid):
    """Composer names and aliases: Original Music Composer for films,
    aggregate_credits for TV (18/20 in discovery vs 15/20 for plain credits)."""
    if kind == "movie":
        crew = _tmdb_get(f"movie/{tid}/credits").get("crew", [])
        people = [c for c in crew if c.get("job") == "Original Music Composer"]
    else:
        crew = _tmdb_get(f"tv/{tid}/aggregate_credits").get("crew", [])
        people = [c for c in crew if any("composer" in (j.get("job") or "").lower()
                                         for j in c.get("jobs", []))]
    return [c["name"] for c in people], _aliases(people)


def tmdb_seasons(tid):
    detail = _tmdb_get(f"tv/{tid}")
    return {str(x["season_number"]): x.get("air_date")
            for x in detail.get("seasons", []) if x.get("season_number")}


def _tmdb_bundle(kind, results, **extra):
    """Discover results plus everything the parser needs without network."""
    composers, aliases, seasons = {}, {}, {}
    for x in results:
        key = str(x["id"])
        composers[key], aliases[key] = tmdb_credits(kind, x["id"])
        if kind == "tv":
            seasons[key] = tmdb_seasons(x["id"])
    out = {"results": results, "genres": _tmdb_genre_map(kind),
           "composers": composers, "aliases": aliases}
    if kind == "tv":
        out["seasons"] = seasons
    out.update(extra)
    return json.dumps(out).encode()


def tmdb_film_catalog(page, floor):
    """One backfill page of films by vote count, bundled like the daily."""
    d = _tmdb_get("discover/movie", page=page,
                  **{"vote_count.gte": floor, "sort_by": "vote_count.desc"})
    return _tmdb_bundle("movie", d.get("results", []), total_pages=d.get("total_pages", 1))


def tmdb_tv_catalog(page, floor):
    """One backfill page of shows by vote count."""
    d = _tmdb_get("discover/tv", page=page,
                  **{"vote_count.gte": floor, "sort_by": "vote_count.desc"})
    return _tmdb_bundle("tv", d.get("results", []), total_pages=d.get("total_pages", 1))


def tmdb_film_fetch(now=None):
    """Recent films above the vote floor, bundled for the parser."""
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=TMDB_FILM_WINDOW_DAYS)).strftime("%Y-%m-%d")
    results = []
    for page in range(1, TMDB_PAGES + 1):
        d = _tmdb_get("discover/movie", page=page, **{
            "primary_release_date.gte": since,
            "primary_release_date.lte": now.strftime("%Y-%m-%d"),
            "vote_count.gte": TMDB_FILM_VOTES, "sort_by": "vote_count.desc"})
        results.extend(d.get("results", []))
        if page >= d.get("total_pages", 1):
            break
    return _tmdb_bundle("movie", results)


def tmdb_tv_fetch(now=None):
    """Shows whose season premiered inside the window, bundled for the window
    parser. discover/tv's air_date filter returns every show with an episode
    inside the window (the 2026-09-13 probe: 541 shows at 10 votes, about 40%
    of them real premieres, the rest mid-season), so each show's season air
    dates narrow it to the shows whose season premiered inside it. A new show
    arrives the same way, its first season premiering inside the window; an
    old one with a new season (Futurama's eleventh) no longer slips past.
    Credits are left for the parser, which reads them only for shows it
    searches."""
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=TMDB_TV_WINDOW_DAYS)).strftime("%Y-%m-%d")
    today = now.strftime("%Y-%m-%d")
    found, page, pages = [], 1, 1
    while page <= min(pages, TMDB_TV_MAX_PAGES):
        d = _tmdb_get("discover/tv", page=page, **{
            "air_date.gte": since, "air_date.lte": today,
            "vote_count.gte": TMDB_TV_VOTES, "sort_by": "vote_count.desc"})
        pages = int(d.get("total_pages") or 1)
        found.extend(d.get("results") or [])
        page += 1
    shows, seasons = [], {}
    for x in found:
        aired = tmdb_seasons(x["id"])
        premieres = [d for d in aired.values() if d and since <= d <= today]
        if premieres:
            shows.append(dict(x, premiere=max(premieres)))
            seasons[str(x["id"])] = aired
    return json.dumps({"results": shows, "genres": _tmdb_genre_map("tv"), "seasons": seasons,
                       "composers": {}, "aliases": {}, "discovered": len(found), "since": since}).encode()


ANIME = "Anime"   # derived: TMDb files anime under Animation, and anime is Animation made in Japanese


def is_anime(genre_names, original_language):
    return "Animation" in genre_names and original_language == "ja"


def _tmdb_genres(entry, gmap):
    """A title's first three TMDb genres, plus Anime when its full list has
    Animation and its original language is Japanese (Animation itself may be
    past the three)."""
    names = [n for n in (gmap.get(str(g)) or gmap.get(g) for g in entry.get("genre_ids") or []) if n]
    out = names[:3]
    if is_anime(names, entry.get("original_language")):
        out.append(ANIME)
    return out or None


def film_info(entry, data):
    mid = str(entry.get("id"))
    date = entry.get("release_date") or entry.get("primary_release_date") or ""
    return {"medium": "film", "id": mid, "name": (entry.get("title") or "").strip(),
            "original": (entry.get("original_title") or "").strip() or None, "date": date,
            "years": [int(date[:4])] if date[:4].isdigit() else [],
            "composers": list(data.get("composers", {}).get(mid, [])),
            "aliases": list(data.get("aliases", {}).get(mid, []))}


def tv_info(entry, data):
    sid = str(entry.get("id"))
    aired = entry.get("first_air_date") or ""
    seasons = data.get("seasons", {}).get(sid, {})
    return {"medium": "tv", "id": sid, "name": (entry.get("name") or "").strip(),
            "original": (entry.get("original_name") or "").strip() or None, "date": aired,
            "years": sorted({int(d[:4]) for d in [aired, *seasons.values()] if d and d[:4].isdigit()}),
            "seasons": seasons,
            "composers": list(data.get("composers", {}).get(sid, [])),
            "aliases": list(data.get("aliases", {}).get(sid, []))}


def screen_row_title(name, season=None, volume=None):
    """A row title naming its season and volume, "Andor Season 1 Vol. 2
    Soundtrack", whose id slugs to tv-andor-season-1-vol-2."""
    return " ".join([name] + ([f"Season {season}"] if season is not None else [])
                    + ([f"Vol. {volume}"] if volume is not None else []) + ["Soundtrack"])


def screen_items(winners, titles):
    """Merge items for resolved slots, in title order then season order.
    titles: [(info, discover entry, genre map)]."""
    by_title = {}
    for k in winners:
        by_title.setdefault((k[0], k[1]), []).append(k)
    items = []
    for info, entry, gmap in titles:
        medium = info["medium"]
        keys = sorted(by_title.get((medium, info["id"]), []),
                      key=lambda k: (k[2] is None, k[2] or 0, k[3] or 0) if medium == "tv" else 0)
        for k in keys:
            hit = winners[k]
            n, v = (k[2], k[3]) if medium == "tv" else (None, None)
            name = info["name"]
            poster = entry.get("poster_path")
            item = {"title": screen_row_title(name, n, v),
                    "albumTitle": hit["title"], "medium": medium,
                    "game": name, "composers": hit["composers"],
                    "genres": _tmdb_genres(entry, gmap),
                    "url": f"https://www.themoviedb.org/{'movie' if medium == 'film' else 'tv'}/{info['id']}",
                    "date": (info.get("seasons", {}).get(str(n)) if n else None) or info["date"],
                    "ytmAlbumUrl": hit["url"],
                    "art": hit["art"] or (f"{TMDB_IMG}{poster}" if poster else None)}
            if hit.get("weak"):
                item["weakMatch"] = True
            if hit.get("composersFrom") == "album":
                item["composersFrom"] = "album"
            if info.get("aliases"):
                item["composerAliases"] = list(info["aliases"])
            items.append(item)
    return items


def _screen_batch(raw, resolve, medium, album_fn, date_fn=None, overrides=None):
    """Search, judge, and resolve every title in a bundle together, with
    screen-overrides.json applied."""
    return _screen_batch_data(json.loads(raw), resolve, medium, album_fn, date_fn, overrides)[0]


def _screen_batch_data(data, resolve, medium, album_fn, date_fn=None, overrides=None):
    """_screen_batch on a parsed bundle -> (items, TMDb ids that won an album)."""
    gmap = data.get("genres", {})
    sets = screen_override_sets(load_screen_overrides() if overrides is None else overrides)
    slots, titles, errors = {}, [], 0
    for entry in data.get("results", []):
        info = film_info(entry, data) if medium == "film" else tv_info(entry, data)
        if not info["name"] or not info["date"]:
            continue
        try:
            slots.update(screen_title_slots(info, screen_search(resolve, info), album_fn, sets, date_fn))
        except Exception:
            errors += 1
            continue
        titles.append((info, entry, gmap))
    winners, _ = resolve_screen(slots)
    items = screen_items(winners, titles)
    if errors and not items:
        raise RuntimeError(f"all {errors} album lookups failed")
    return items, {k[1] for k in winners}


def parse_tmdb_film(raw, resolve, album_fn=None, date_fn=None):
    return _screen_batch(raw, resolve, "film", album_fn)


_RECHECK_ENTRY_KEYS = ("id", "title", "original_title", "release_date", "vote_count", "genre_ids", "poster_path")


def parse_tmdb_film_window(raw, resolve, album_fn=None, date_fn=None, state=None, now=None, have=(),
                           cap=FILM_RECHECK_SEARCH_CAP, overrides=None):
    """The daily film leg plus the recheck. The window's titles are searched
    as before; any that leaves without an album is remembered (its discover
    entry and credits, so a recheck costs no TMDb call) and searched again
    30, 60 and 90 days after release, highest-voted first, at most `cap`
    searches a run; a film the cap defers waits for the next run. A film is
    dropped the moment it has an album, from the window, a recheck, or a
    row that arrived another way (`have`, TMDb ids of film rows wearing an
    album). After the 90-day check it leaves the list for the vote-band
    walks. `state` (film-recheck-state.json) keeps the list and the recent
    runs, so the summary can say how often the cap binds."""
    data = json.loads(raw)
    now = now or datetime.now(timezone.utc)
    today = now.date()
    state = state if state is not None else {}
    films = state.setdefault("films", {})
    runs = state.setdefault("runs", [])
    have = {str(x) for x in have}
    items, won = _screen_batch_data(data, resolve, "film", album_fn, date_fn, overrides)
    window_ids, recorded = set(), 0
    for entry in data.get("results", []):
        fid = str(entry.get("id"))
        window_ids.add(fid)
        if fid in won or fid in have:
            films.pop(fid, None)
        elif fid not in films and (entry.get("release_date") or "")[:4].isdigit():
            films[fid] = {"entry": {k: entry.get(k) for k in _RECHECK_ENTRY_KEYS},
                          "composers": list(data.get("composers", {}).get(fid, [])),
                          "aliases": list(data.get("aliases", {}).get(fid, [])), "checked": []}
            recorded += 1
    for fid in [f for f in films if f in have]:
        del films[fid]

    def age(f):
        return (today - datetime.fromisoformat(f["entry"]["release_date"]).date()).days

    def milestones(f):
        return [m for m in FILM_RECHECK_DAYS if m not in f["checked"] and age(f) >= m]
    due = sorted((fid for fid, f in films.items() if fid not in window_ids and milestones(f)),
                 key=lambda fid: -(films[fid]["entry"].get("vote_count") or 0))
    calls = [0]

    def counted(query):
        calls[0] += 1
        return resolve(query)
    batch, deferred = [], 0
    for n, fid in enumerate(due):
        entry = films[fid]["entry"]
        queries = screen_queries({"name": (entry.get("title") or "").strip(),
                                  "original": (entry.get("original_title") or "").strip() or None})
        if calls[0] + len(queries) > cap:
            deferred = len(due) - n
            break
        calls[0] += len(queries)
        batch.append(fid)
    calls[0] = 0
    found = 0
    if batch:
        recheck = {"results": [films[fid]["entry"] for fid in batch], "genres": data.get("genres", {}),
                   "composers": {fid: films[fid]["composers"] for fid in batch},
                   "aliases": {fid: films[fid]["aliases"] for fid in batch}}
        more, won_now = _screen_batch_data(recheck, counted, "film", album_fn, date_fn, overrides)
        items = items + more
        for fid in batch:
            if fid in won_now:
                del films[fid]
                found += 1
                continue
            f = films[fid]
            f["checked"] = sorted(set(f["checked"]) | {m for m in FILM_RECHECK_DAYS if age(f) >= m})
            if FILM_RECHECK_DAYS[-1] in f["checked"]:
                del films[fid]  # the last recheck: the vote-band walks take it from here
    runs.append({"date": today.isoformat(), "recorded": recorded, "tracked": len(films), "due": len(due),
                 "searched": len(batch), "searches": calls[0], "found": found, "deferred": deferred})
    del runs[:-TV_WINDOW_RUNS_KEPT]
    bound = sum(1 for r in runs if r.get("deferred"))
    print(f"tmdb-film recheck: {recorded} films left the window without an album, {len(films)} tracked; "
          f"{len(due)} due at {'/'.join(str(m) for m in FILM_RECHECK_DAYS)} days, {len(batch)} searched using "
          f"{calls[0]} of {cap} searches, {found} found, {deferred} left for the next run by the cap; "
          f"the cap bound on {bound} of the last {len(runs)} runs")
    return items


def screen_tmdb_id(row):
    """The TMDb id a film or TV row was collected from, or None."""
    for s in row.get("sources", []):
        m = re.search(r"themoviedb\.org/(?:movie|tv)/(\d+)", s.get("url", ""))
        if m:
            return m.group(1)
    return None


def parse_tmdb_tv(raw, resolve, album_fn=None, date_fn=None):
    return _screen_batch(raw, resolve, "tv", album_fn, date_fn)


def parse_tmdb_tv_window(raw, resolve, album_fn=None, date_fn=None, state=None, now=None,
                         credits_fn=None, cap=TV_WINDOW_SEARCH_CAP, overrides=None):
    """The daily TV leg on CJ's spend rules: a show whose season premiered
    in the last 60 days is searched at most once every 7 days, and the leg
    spends at most `cap` YouTube Music searches a run, highest-voted shows
    first; when the next show's searches would pass the cap, it and every
    show after it wait for the next run. `state` (tv-window-state.json)
    keeps each show's last search and the recent runs, so the summary can
    say how often the cap binds."""
    data = json.loads(raw)
    now = now or datetime.now(timezone.utc)
    today = now.date()
    state = state if state is not None else {}
    shows = state.setdefault("shows", {})
    runs = state.setdefault("runs", [])
    since = data.get("since") or (now - timedelta(days=TMDB_TV_WINDOW_DAYS)).strftime("%Y-%m-%d")
    for sid in [k for k, v in shows.items() if (v.get("premiere") or "") < since]:
        del shows[sid]  # its premiere left the window
    credits_fn = credits_fn or tmdb_credits
    sets = screen_override_sets(load_screen_overrides() if overrides is None else overrides)
    composers, aliases = data.setdefault("composers", {}), data.setdefault("aliases", {})
    gmap = data.get("genres", {})
    premiered = data.get("results", [])
    due, waiting = [], 0
    for entry in premiered:
        last = (shows.get(str(entry.get("id"))) or {}).get("searched")
        if last and (today - datetime.fromisoformat(last).date()).days < TV_WINDOW_RESEARCH_DAYS:
            waiting += 1
        else:
            due.append(entry)
    due.sort(key=lambda x: -(x.get("vote_count") or 0))
    calls = [0]

    def counted(query):
        calls[0] += 1
        return resolve(query)
    slots, titles, searched, deferred, errors = {}, [], 0, 0, 0
    for n, entry in enumerate(due):
        sid = str(entry.get("id"))
        queries = screen_queries({"name": (entry.get("name") or "").strip(),
                                  "original": (entry.get("original_name") or "").strip() or None})
        if calls[0] + len(queries) > cap:
            deferred = len(due) - n
            break
        if sid not in composers:
            composers[sid], aliases[sid] = credits_fn("tv", entry["id"])
        info = tv_info(entry, data)
        if not info["name"] or not info["date"]:
            continue
        try:
            title_slots = screen_title_slots(info, screen_search(counted, info), album_fn, sets, date_fn)
        except Exception:
            errors += 1  # not recorded as searched: due again next run
            continue
        searched += 1
        shows[sid] = {"premiere": entry.get("premiere") or info["date"], "searched": today.isoformat()}
        slots.update(title_slots)
        titles.append((info, entry, gmap))
    runs.append({"date": today.isoformat(), "premiered": len(premiered), "due": len(due),
                 "searched": searched, "searches": calls[0], "deferred": deferred})
    del runs[:-TV_WINDOW_RUNS_KEPT]
    bound = sum(1 for r in runs if r.get("deferred"))
    print(f"tmdb-tv window: {data.get('discovered', len(premiered))} shows aired in the last {TMDB_TV_WINDOW_DAYS} days, "
          f"{len(premiered)} with a season premiere; {len(due)} due, {waiting} searched in the last "
          f"{TV_WINDOW_RESEARCH_DAYS} days; {searched} searched using {calls[0]} of {cap} searches, "
          f"{deferred} left for the next run by the cap; the cap bound on {bound} of the last {len(runs)} runs")
    winners, _ = resolve_screen(slots)
    items = screen_items(winners, titles)
    if errors and not items:
        raise RuntimeError(f"all {errors} album lookups failed")
    return items

SOURCES = [
    # nowplaying.cool dropped 2026-07-30 at CJ's request: headline rows with
    # no art or game anchor read as noise next to catalog rows (the parser
    # stays for the tests and in case the verdict ever reverses).
    # blipblop.net dropped 2026-09-18 at CJ's request for the same reason:
    # its 40 rows were vinyl and preorder headlines, none with a YT Music
    # album; they were retired, not deleted, so every TRACK number holds.
    # vgmonline.net dropped the same day, also at CJ's request: four of its
    # five rows had no album and were retired; Final Symphony II, which has
    # one, stays. The r/gamemusic feed went on 2026-07-28 and its ten
    # leftover post rows were retired with them.
    {"name": "steam", "type": "catalog",
     "url": "https://store.steampowered.com/search/results/"
            "?query&start=0&count=25&category1=990&sort_by=Released_DESC&infinite=1&l=english&cc=US",
     "parse": parse_steam, "gate": True},  # joins only once it matches an album: steam_gate
    {"name": "igdb", "type": "catalog", "url": IGDB_URL, "parse": parse_igdb},
    # film and TV: TMDb plays the role IGDB plays; a missing TMDB_API_KEY
    # warns and skips these two while everything else still runs
    {"name": "tmdb-film", "type": "catalog", "url": "tmdb:film", "parse": parse_tmdb_film_window,
     "albums": True, "recheck": True},
    {"name": "tmdb-tv", "type": "catalog", "url": "tmdb:tv", "parse": parse_tmdb_tv_window,
     "albums": True, "window": True},
]

_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)
# longest first so "original soundtrack" goes before "soundtrack" etc.
_SUFFIXES = (
    "original video game soundtrack",
    "original videogame soundtrack",
    "music from the video game",
    "original game soundtrack",
    "video game soundtrack",
    "videogame soundtrack",
    "music from the game",
    "original sound track",
    "original soundtrack",
    "official soundtrack",
    "original score",
    "soundtrack",
    "ost",
)


def normalize_title(title):
    t = _PUNCT.sub(" ", title.lower())
    t = re.sub(r"\s+", " ", t).strip()
    base = t
    stripped = True
    while stripped:
        stripped = False
        for suffix in _SUFFIXES:
            if t.endswith(" " + suffix):
                t = t[: -len(suffix)].strip()
                stripped = True
    return t or base  # a title that IS just "OST" shouldn't normalize to nothing


def slugify(title):
    return "-".join(normalize_title(title).split()) or "untitled"


def ytm_search_url(title, game):
    parts = [title]
    if game and _numfold(normalize_title(game)) not in _numfold(normalize_title(title)):
        parts.append(game)  # only when the title doesn't already name the game
    if not any(_SOUNDTRACKY.search(p) for p in parts):
        parts.append("soundtrack")
    q = " ".join(p for p in parts if p)
    return "https://music.youtube.com/search?q=" + quote_plus(re.sub(r"\s+", " ", q).strip())


_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7,
          "viii": 8, "ix": 9, "x": 10, "xi": 11, "xii": 12, "xiii": 13,
          "xiv": 14, "xv": 15, "xvi": 16}


def _numeral_tail(norm):
    tail = norm.rsplit(" ", 1)[-1] if " " in norm else ""
    if tail.isdigit() and len(tail) <= 2:
        return int(tail)
    return _ROMAN.get(tail)


def _medium(r):
    return r.get("medium") or "game"


def _fuzzy_find(norm, releases, norms, med="game"):
    best, best_ratio = None, 0.0
    tail = _numeral_tail(norm)
    digits = re.findall(r"\d+", norm)
    for r in releases:
        if _medium(r) != med or r.get("retired"):
            continue  # mediums never fuzzy-merge, and retired rows never merge at all
        other = norms[id(r)]
        if _numeral_tail(other) != tail:
            continue  # Mass Effect 2 and 3 are near-identical strings and different albums
        if med != "game" and re.findall(r"\d+", other) != digits:
            continue  # every number counts on screen rows: Andor Season 1 Vol. 2 is not Season 2 Vol. 2
        m = SequenceMatcher(None, norm, other)
        if m.real_quick_ratio() < FUZZY_THRESHOLD or m.quick_ratio() < FUZZY_THRESHOLD:
            continue
        ratio = m.ratio()
        if ratio > best_ratio:
            best, best_ratio = r, ratio
    return best if best_ratio >= FUZZY_THRESHOLD else None


def _far_apart(a, b):
    try:
        return abs(int(str(a)[:4]) - int(str(b)[:4])) > 3
    except (TypeError, ValueError):
        return False


_TMDB_TITLE = re.compile(r"themoviedb\.org/(movie|tv)/(\d+)")


def _tmdb_other(row, url):
    """Whether a row belongs to a different TMDb title than this url."""
    m = _TMDB_TITLE.search(url or "")
    ids = {x.groups() for s in row.get("sources", []) for x in [_TMDB_TITLE.search(s.get("url") or "")] if x}
    return bool(m and ids) and m.groups() not in ids


def _future(date, seen_at):
    """A date past tomorrow (a day of slack for time zones) as of seen_at. An
    album isn't out before it's out, so such a date is a mistake: Ahsoka's
    Season 1 Vol. 2 once took the premiere date of Season 2, still to air."""
    if not date or not seen_at:
        return False
    tomorrow = (datetime.strptime(seen_at[:10], "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    return date[:10] > tomorrow


def drop_future_dates(releases, seen_at):
    """Rows already dated in the future lose the date (it sorts as undated)
    rather than sit on top of the newest-first feed until that day. Returns
    the ids touched."""
    out = []
    for r in releases:
        if _future(r.get("date"), seen_at):
            r["date"] = None
            out.append(r["id"])
    return out


def merge(releases, items, source, seen_at):
    """Fold one source's items in. Append-only: existing entries only ever gain
    a source, an earlier date, or a fill for a still-null enrichment field;
    id and title never change. Mediums never mix: a film and a game sharing a
    name are different releases by definition, so medium is part of the
    dedupe key and non-game slugs carry a medium prefix."""
    by_id = {r["id"]: r for r in releases}
    norms = {id(r): normalize_title(r["title"]) for r in releases}
    by_numfold = {}
    for r in releases:
        if not r.get("retired"):  # a retired row is history, never a merge target
            by_numfold.setdefault((_medium(r), _numfold(norms[id(r)])), r)
    added = merged = 0
    for it in items:
        if not it["title"] or not it["url"]:
            continue
        if _future(it.get("date"), seen_at):
            it = dict(it, date=None)  # no date beats a wrong one: an earlier real date can still fill it
        med = it.get("medium") or "game"
        slug = slugify(it["title"]) if med == "game" else f"{med}-{slugify(it['title'])}"
        norm = normalize_title(it["title"])
        target = by_id.get(slug)
        if target is not None and (_medium(target) != med or target.get("retired")):
            target = None  # another medium's row, or a retired one: never merge
        # numeral variants (II vs 2) are the same name exactly — never left to fuzzy odds
        target = target or by_numfold.get((med, _numfold(norm))) or _fuzzy_find(norm, releases, norms, med)
        if target is not None and _tmdb_other(target, it["url"]):
            # one name, two TMDb titles (21 and 22 Jump Street, Pinocchio 2019
            # and 2022): never one row. The newcomer takes its own id,
            # year-suffixed when the plain one is worn
            target = None
            if slug in by_id:
                slug = f"{slug}-{it['date'][:4]}" if it.get("date") else slug
                target = by_id.get(slug)
                if target is not None and (_medium(target) != med or target.get("retired")
                                           or _tmdb_other(target, it["url"])):
                    target = None
        if target is not None and it["date"] and target.get("date") and _far_apart(it["date"], target["date"]):
            # same name, different era: Tomb Raider 1996 is not Tomb Raider 2013.
            # The newcomer gets a year-suffixed id; reruns find it there again.
            slug = f"{slug}-{it['date'][:4]}"
            target = by_id.get(slug)
            if target is not None and (_medium(target) != med or target.get("retired")):
                target = None
            if target is not None and target.get("date") and _far_apart(it["date"], target["date"]):
                target = None
        src = {"name": source["name"], "type": source["type"],
               "url": it["url"], "seenAt": seen_at}
        if target is not None:
            if not any(s["url"] == it["url"] for s in target["sources"]):
                target["sources"].append(src)
                merged += 1
            if it["date"] and (not target["date"] or it["date"] < target["date"]):
                target["date"] = it["date"]
            if not target.get("albumTitle") and it.get("albumTitle"):
                target["albumTitle"] = it["albumTitle"]
            if not target.get("company") and it.get("company"):
                target["company"] = it["company"]
            if target.get("console") is None and it.get("console") is not None:
                target["console"] = it["console"]
            if not target.get("genres") and it.get("genres"):
                target["genres"] = list(it["genres"])
            if target.get("themes") is None and it.get("themes") is not None:
                target["themes"] = list(it["themes"])
            if not target.get("game") and it.get("game"):
                target["game"] = it["game"]
            if not target.get("composers") and it.get("composers"):
                target["composers"] = list(it["composers"])
                if it.get("composersFrom") == "album":
                    target["composersFrom"] = "album"
                if it.get("composerAliases"):
                    target["composerAliases"] = list(it["composerAliases"])
            if not target.get("ytmAlbumUrl") and it.get("ytmAlbumUrl"):
                target["ytmAlbumUrl"] = it["ytmAlbumUrl"]
                if it.get("weakMatch"):
                    target["weakMatch"] = True
                if it.get("songsAlbum"):
                    target["songsAlbum"] = True
                target.pop("tracks", None)  # a real album arrived: refresh the tracklist with plays
                target.pop("tracksN", None)
                target.pop("playsTotal", None)
                target.pop("ytmPlaylistId", None)
            if not target.get("art") and it.get("art"):
                target["art"] = it["art"]
        else:
            if slug in by_id:
                # the id is worn by a row this item must not merge with (a
                # cross-medium name collision): year-suffix like the era rule,
                # and skip rather than ever duplicate an id
                alt = f"{slug}-{it['date'][:4]}" if it.get("date") else None
                if not alt or alt in by_id:
                    continue
                slug = alt
            entry = {"id": slug, "title": it["title"], "medium": med, "game": it.get("game"),
                     "composers": list(it.get("composers") or []),
                     "date": it["date"], "sources": [src],
                     "ytmSearchUrl": ytm_search_url(it["title"], it.get("game")),
                     "ytmAlbumUrl": it.get("ytmAlbumUrl"), "art": it.get("art"), "notable": True}
            if it.get("albumTitle"):
                entry["albumTitle"] = it["albumTitle"]
            if it.get("company"):
                entry["company"] = it["company"]
            if it.get("console") is not None:
                entry["console"] = it["console"]
            if it.get("genres"):
                entry["genres"] = list(it["genres"])
            if it.get("themes") is not None:
                entry["themes"] = list(it["themes"])  # a game's IGDB themes; present, even empty, once looked up
            if it.get("weakMatch"):
                entry["weakMatch"] = True  # rule 2 by plays alone: auditable later
            if it.get("songsAlbum"):
                entry["songsAlbum"] = True  # licensed songs, not a score
            if it.get("composersFrom") == "album":
                entry["composersFrom"] = "album"  # the album's own acts stood in for TMDb's credits
            if it.get("composerAliases"):
                entry["composerAliases"] = list(it["composerAliases"])
            releases.append(entry)
            by_id[slug] = entry
            norms[id(entry)] = normalize_title(entry["title"])
            by_numfold.setdefault((med, _numfold(norms[id(entry)])), entry)
            added += 1
    return added, merged


def _steam_known(releases, it):
    """The Steam item already has a row: its store link is a source, or its
    id or numeral-folded name is worn by a live game row."""
    slug, fold = slugify(it["title"]), _numfold(normalize_title(it["title"]))
    for r in releases:
        if r.get("retired") or _medium(r) != "game":
            continue
        if r["id"] == slug or any(s.get("url") == it["url"] for s in r.get("sources") or []):
            return True
        if _numfold(normalize_title(r["title"])) == fold:
            return True
    return False


def steam_album_hit(it, resolve, claimed):
    """The strict resolver match for one Steam soundtrack, or None: the
    exact-title match, then the within match, and never an album some row
    already wears."""
    norm = normalize_title(it["title"])
    year = int(it["date"][:4]) if (it.get("date") or "")[:4].isdigit() else None
    results = resolve(_query(it["title"]))
    hit = _match_album(results, norm, year=year) or _match_album_within(results, norm)
    return hit if hit and hit["url"] not in claimed else None


def steam_gate(items, releases, resolve, state, now, cap=STEAM_WAIT_SEARCH_CAP, log=print):
    """Steam lists every soundtrack it sells, most of them never reach YT
    Music, so a Steam item joins the catalog only once it matches an album.
    Items that already have a row pass straight to merge. The rest wait in
    `state` (steam-waiting.json) and are searched at 1, 3, 7, 14, 30, 60 and
    90 days after their Steam release date, at most `cap` searches a run,
    the most overdue check first, so a check the cap defers runs next time
    ahead of the day's new ones; a late check covers every milestone it
    passed. After the last check an item is dropped and named in the log. A match comes back as an item carrying its album, so merge adds it
    as a normal row first seen today, which the app shows as NEW. Returns
    the items to merge."""
    waiting = state.setdefault("items", {})
    runs = state.setdefault("runs", [])
    today = now.date()
    out, new = [], 0
    for it in items:
        if _steam_known(releases, it):
            out.append(it)
            waiting.pop(it["url"], None)
        elif it["url"] not in waiting and it.get("date"):
            waiting[it["url"]] = {**{k: it.get(k) for k in ("title", "url", "date", "game", "art")},
                                  "firstSeen": today.isoformat(), "checked": []}
            new += 1

    def age(w):
        return (today - datetime.fromisoformat(w["date"]).date()).days

    def milestones(w):
        return [m for m in STEAM_RECHECK_DAYS if m not in w["checked"] and age(w) >= m]
    def due_on(w):  # the day its earliest unrun milestone fell due
        return datetime.fromisoformat(w["date"]).date() + timedelta(days=milestones(w)[0])
    due = sorted((u for u, w in waiting.items() if milestones(w)),
                 key=lambda u: (due_on(waiting[u]), _neg_date(waiting[u]["date"]), u))
    claimed = claimed_albums(releases)
    searched = found = 0
    dropped = []
    for u in due:
        if searched >= cap:
            break
        searched += 1
        w = waiting[u]
        try:
            hit = steam_album_hit(w, resolve, claimed)
        except Exception:
            continue  # transient: still due on the next run
        if hit:
            claimed.add(hit["url"])
            item = {k: w.get(k) for k in ("title", "url", "date", "game")}
            item.update(ytmAlbumUrl=hit["url"], art=hit["art"] or w.get("art"), composers=hit["composers"])
            if normalize_title(hit["title"]) != normalize_title(w["title"]):
                item["albumTitle"] = hit["title"]
            out.append(item)
            del waiting[u]
            found += 1
            continue
        w["checked"] = sorted(set(w["checked"]) | {m for m in STEAM_RECHECK_DAYS if age(w) >= m})
        if STEAM_RECHECK_DAYS[-1] in w["checked"]:
            dropped.append(w["title"])
            del waiting[u]
    deferred = len(due) - searched
    runs.append({"date": today.isoformat(), "new": new, "waiting": len(waiting), "due": len(due),
                 "searched": searched, "found": found, "dropped": len(dropped), "deferred": deferred})
    del runs[:-STEAM_WAIT_RUNS_KEPT]
    bound = sum(1 for r in runs if r.get("deferred"))
    log(f"steam waiting list: {new} new, {len(waiting)} waiting; {len(due)} due at "
        f"{'/'.join(str(m) for m in STEAM_RECHECK_DAYS)} days, {searched} searched of {cap}, {found} found, "
        f"{deferred} left for the next run by the cap; the cap bound on {bound} of the last {len(runs)} runs")
    if dropped:
        log(f"steam waiting list: {len(dropped)} dropped after the {STEAM_RECHECK_DAYS[-1]}-day check with no album: "
            + "; ".join(dropped))
    return out


RESOLVE_BACKOFF_MAX = 16   # days: a row the resolver keeps missing is searched after 1, 2, 4, 8, then every 16 days


def _resolve_due(entry, today):
    if not entry:
        return True
    wait = min(2 ** max(entry.get("n", 1) - 1, 0), RESOLVE_BACKOFF_MAX)
    return today >= datetime.fromisoformat(entry["last"]).date() + timedelta(days=wait)


def resolve_albums(releases, resolve, now, cap=RESOLVE_CAP, state=None, album_fn=None, tracks_dir=None,
                   playlist_fn=None, songs_pins=None):
    """Fill ytmAlbumUrl for recent game rows that lack one (or lack art),
    with the same strict matcher: newest first, at most `cap` lookups a run.
    With `state` (game-recheck-state.json), a row that misses backs off
    (searched again after 1, 2, 4, 8, then every 16 days) so the cap reaches
    new rows instead of the same old ones every day. A row that already
    has a tracklist from Apple's catalog takes the album only when every
    title on that list is also on the album's (attach_album_keeping_titles:
    the diary keys ♥s and saved playlist tracks by track title); otherwise
    it is left as it was and written to the review in state. Unresolved
    rows retry until they age out of the window."""
    today = now.date()
    tracks_dir = Path(tracks_dir) if tracks_dir else DATA_PATH.parent / "tracks"
    cutoff = (now - timedelta(days=RESOLVE_WINDOW_DAYS)).strftime("%Y-%m-%d")
    backoff = state.setdefault("resolve", {}) if state is not None else {}
    review = state.setdefault("review", {}) if state is not None else {}
    claimed = claimed_albums(releases)
    cands = [r for r in releases if _medium(r) == "game" and not r.get("retired")
             and r.get("date") and r["date"] >= cutoff and not (r.get("ytmAlbumUrl") and r.get("art"))
             and r["id"] not in review]
    live = {r["id"] for r in cands}
    for rid in [k for k in backoff if k not in live]:
        del backoff[rid]  # found, held, or aged out of the window
    cands.sort(key=lambda r: (r["date"], r["id"]), reverse=True)
    looked = filled = 0
    for r in cands:
        if looked >= cap:
            break
        if not _resolve_due(backoff.get(r["id"]), today):
            continue
        looked += 1
        norm = normalize_title(r["title"])
        year = None
        try:
            year = int(r["date"][:4])
        except (TypeError, ValueError):
            pass
        try:
            results = resolve(_query(r["title"]))
        except Exception:
            continue
        hit = _match_album(results, norm, year=year) or _match_album_within(results, norm)
        if not hit or (not r.get("ytmAlbumUrl") and hit["url"] in claimed):
            if state is not None:  # one album, one row: a claimed album counts as a miss
                e = backoff.get(r["id"]) or {"n": 0}
                backoff[r["id"]] = {"last": today.isoformat(), "n": e["n"] + 1}
            continue
        backoff.pop(r["id"], None)
        if not r.get("ytmAlbumUrl") and (r.get("tracksN") or 0) > 0 and state is not None and album_fn:
            try:
                lost = attach_album_keeping_titles(r, hit["url"], hit["title"], album_fn, tracks_dir,
                                                   playlist_fn, songs_pins)
            except Exception:
                continue  # the album page failed to load: searched again next time
            if lost:
                note_review(state, r, hit["url"], hit["title"], lost, "resolver", today.isoformat())
                continue
            claimed.add(hit["url"])
            if r["id"] not in state.setdefault("retag", []):
                state["retag"].append(r["id"])
            filled += 1
        elif not r.get("ytmAlbumUrl"):
            if (r.get("tracksN") or 0) > 0:
                continue  # no album reader: never swap out a tracklist blind
            claimed.add(hit["url"])
            r["ytmAlbumUrl"] = hit["url"]
            r.pop("tracks", None)  # refresh with the album's own tracklist
            r.pop("tracksN", None)
            r.pop("playsTotal", None)
            r.pop("ytmPlaylistId", None)
            filled += 1
        if normalize_title(hit["title"]) != norm:
            r["albumTitle"] = hit["title"]  # YTM's canonical name overrides any headline-derived label
        if not r.get("art") and hit["art"]:
            r["art"] = hit["art"]
        if not r.get("composers") and hit["composers"]:
            r["composers"] = hit["composers"]
    return looked, filled


# tribute wording that disqualifies an album from a live-service scan
_GAAS_BLACKLIST = re.compile(
    r"\b(covers?|tribute|remix(es)?|medley|lullab|lo-?fi|8-?bit|chill"
    r"|movie|motion picture|film|bonus songs|roblox)\b", re.IGNORECASE)


def gaas_names(path=None):
    try:
        d = json.loads(Path(path or ROOT / "collector" / "seeds.json").read_text(encoding="utf-8"))
        return [s for s in d.get("multiAlbum", []) if isinstance(s, str) and s]
    except (OSError, ValueError):
        return []


def gaas_albums(releases, resolve, seen_at, names=None):
    """Live-service games release album after album: one row per qualifying
    album, so each season's soundtrack stands alone and reruns pick up new
    ones automatically."""
    names = gaas_names() if names is None else names
    # an album already worn by some other row (a plain game row, usually a
    # spin-off like Rocket League Sideswipe) must not spawn a twin album row
    claimed = {}
    for x in releases:
        if x.get("ytmAlbumUrl") and not x.get("retired"):
            claimed[x["ytmAlbumUrl"]] = x["id"]
    added = merged = 0
    for name in names:
        try:
            results = resolve(_query(name), limit=25)
        except TypeError:
            results = resolve(_query(name))
        except Exception:
            continue
        want = {t for t in _numfold(normalize_title(name)).split()
                if t not in _TOKENS_OK and t != "i"}
        items = []
        for r in results or []:
            if r.get("resultType") != "album" or not r.get("browseId"):
                continue
            title = r.get("title", "")
            if _GAAS_BLACKLIST.search(title):
                continue
            cand = {t for t in _numfold(normalize_title(title)).split()
                    if t not in _TOKENS_OK and t != "i"}
            if not want or not want.issubset(cand):
                continue  # the album must name the game
            if not _SOUNDTRACKY.search(title) and cand != want:
                continue  # soundtrack wording, or a pure-name album (Minecraft - Volume Alpha)
            hit = _hit_from(r)
            if not hit:
                continue
            if not hit["composers"] and not re.search(r"original .*soundtrack", title, re.IGNORECASE):
                continue  # VA with vague naming: fan-compilation territory
            owner = claimed.get(hit["url"])
            if owner and owner != slugify(hit["title"]):
                continue  # another row already wears this album
            year = str(r.get("year") or "")
            items.append({"title": hit["title"], "game": name, "composers": hit["composers"],
                          "url": hit["url"], "date": f"{year}-01-01" if year.isdigit() else None,
                          "ytmAlbumUrl": hit["url"], "art": hit["art"]})
        a, m = merge(releases, items, {"name": "ytm", "type": "catalog"}, seen_at)
        added += a
        merged += m
    return added, merged


def drop_claimed_newcomers(releases, preexisting_ids):
    """One album, one row, across mediums: a row born this run wearing an
    album an earlier row already wears is dropped before it is ever
    written. This is what keeps a film or TV row from stealing its
    namesake game's album (The Last of Us, The Witcher). A retired row
    holds no claim. Returns (dropped row id, owner row id) pairs, so every
    drop is logged by name."""
    owner = {}
    kept, dropped = [], []
    for r in releases:
        url = None if r.get("retired") else r.get("ytmAlbumUrl")
        if url and url in owner and r["id"] not in preexisting_ids:
            dropped.append((r["id"], owner[url]))
            continue
        if url:
            owner.setdefault(url, r["id"])
        kept.append(r)
    releases[:] = kept
    return dropped


def weak_match_summary(releases):
    """The run summary's weakMatch line: rows matched on plays alone
    (rule 2 without a composer), kept observable run to run."""
    live = [r for r in releases if r.get("weakMatch") and not r.get("retired")]
    film = sum(1 for r in live if r.get("medium") == "film")
    return f"weakMatch rows: {len(live)} ({film} film, {len(live) - film} tv)"


def load_window_state(path):
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return {"shows": dict(d.get("shows") or {}), "runs": list(d.get("runs") or [])}
    except (OSError, ValueError):
        pass
    return {"shows": {}, "runs": []}


def load_recheck_state(path):
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return {"films": dict(d.get("films") or {}), "runs": list(d.get("runs") or [])}
    except (OSError, ValueError):
        pass
    return {"films": {}, "runs": []}


def load_game_recheck(path):
    """game-recheck-state.json: the resolver's per-row backoff
    {id: {last, n}}, the empty-tracklist retry's last look {id: date}, the
    albums held back to keep track titles (`review`, rendered to
    collector/tracklist-review.md), rows whose tracklist was rebuilt and
    wait for mood tags (`retag`), and `held`, the old hold-forever list,
    emptied by settle_held."""
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    d = d if isinstance(d, dict) else {}
    out = {k: dict(d.get(k) or {}) for k in ("resolve", "held", "tracks", "review")}
    out["retag"] = [x for x in d.get("retag") or [] if isinstance(x, str)]
    return out


def save_game_recheck(state, path):
    """Write the state and its review file beside it."""
    if not state.get("held"):
        state.pop("held", None)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(state, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    (Path(path).parent / "tracklist-review.md").write_text(tracklist_review_md(state), encoding="utf-8")


def fill_steam_games(releases):
    """Name the game on live Steam rows that have none, from the title
    (_steam_game), so their tracklist check has something to look up."""
    n = 0
    for r in releases:
        if (not r.get("game") and not r.get("retired") and _medium(r) == "game"
                and any(s.get("name") == "steam" for s in r.get("sources") or [])):
            game = _steam_game(r["title"])
            if game:
                r["game"] = game
                n += 1
    return n


def load_steam_waiting(path):
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return {"items": dict(d.get("items") or {}), "runs": list(d.get("runs") or [])}
    except (OSError, ValueError):
        pass
    return {"items": {}, "runs": []}


def load_data(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("releases"), list):
            return data
    except (OSError, ValueError):
        pass
    return {"updatedAt": None, "releases": []}


def run(fetch_fn=fetch_any, resolve_fn=ytm_resolve, album_fn=ytm_album,
        itunes_fn=catalog_tracks, data_path=DATA_PATH, now=None, date_fn=album_release_date,
        window_path=None, recheck_path=None, waiting_path=None, games_path=None):
    now = now or datetime.now(timezone.utc)
    seen_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    data = load_data(data_path)
    releases = data["releases"]
    before = json.dumps(releases, sort_keys=True, ensure_ascii=False)
    preexisting = {r["id"] for r in releases}

    # the TV window's weekly searches and the film recheck list live beside the collector
    collector_dir = Path(data_path).parent.parent / "collector"
    window_path = Path(window_path) if window_path else collector_dir / "tv-window-state.json"
    window_state = load_window_state(window_path)
    window_before = json.dumps(window_state, sort_keys=True)
    recheck_path = Path(recheck_path) if recheck_path else collector_dir / "film-recheck-state.json"
    recheck_state = load_recheck_state(recheck_path)
    recheck_before = json.dumps(recheck_state, sort_keys=True)
    waiting_path = Path(waiting_path) if waiting_path else collector_dir / "steam-waiting.json"
    waiting_state = load_steam_waiting(waiting_path)
    waiting_before = json.dumps(waiting_state, sort_keys=True)
    games_path = Path(games_path) if games_path else collector_dir / "game-recheck-state.json"
    games_state = load_game_recheck(games_path)
    games_before = json.dumps(games_state, sort_keys=True)
    have = {screen_tmdb_id(r) for r in releases
            if r.get("medium") == "film" and r.get("ytmAlbumUrl") and not r.get("retired")} - {None}
    ok = 0
    for source in SOURCES:
        try:
            # rule 2 reads plays; TV volumes read their release dates
            extra = {"album_fn": album_fn, "date_fn": date_fn} if source.get("albums") else {}
            if source.get("window"):
                extra.update(state=window_state, now=now)
            if source.get("recheck"):
                extra.update(state=recheck_state, now=now, have=have)
            items = source["parse"](fetch_fn(source["url"]), resolve_fn, **extra)
            if source.get("gate"):
                items = steam_gate(items, releases, resolve_fn, waiting_state, now)
            added, merged = merge(releases, items, source, seen_at)
            print(f"{source['name']}: {len(items)} items -> {added} new, {merged} merged")
            ok += 1
        except Exception as exc:  # one bad source must not kill the others
            print(f"::warning::{source['name']} failed: {exc}")
    if json.dumps(window_state, sort_keys=True) != window_before:
        window_path.parent.mkdir(parents=True, exist_ok=True)
        window_path.write_text(json.dumps(window_state, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    if json.dumps(waiting_state, sort_keys=True) != waiting_before:
        waiting_path.parent.mkdir(parents=True, exist_ok=True)
        waiting_path.write_text(json.dumps(waiting_state, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
                                encoding="utf-8")
    if json.dumps(recheck_state, sort_keys=True) != recheck_before:
        recheck_path.parent.mkdir(parents=True, exist_ok=True)
        recheck_path.write_text(json.dumps(recheck_state, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    if ok == 0:
        print("::error::every source failed")
        return 1
    future = drop_future_dates(releases, seen_at)
    if future:
        print(f"future dates cleared: {', '.join(future)}")
    dropped = drop_claimed_newcomers(releases, preexisting)
    if dropped:
        print(f"claimed-album guard: {len(dropped)} newcomer rows dropped: "
              + "; ".join(f"{d} (album worn by {o})" for d, o in dropped))

    named = fill_steam_games(releases)
    if named:
        print(f"steam game names: {named} rows named")
    tracks_dir = Path(data_path).parent / "tracks"
    if games_state.get("held"):
        ok_n, rev_n = settle_held(releases, games_state, album_fn, now.date().isoformat(), tracks_dir)
        print(f"held albums: {ok_n} attached (every track title kept), {rev_n} to the tracklist review")
    looked, filled = resolve_albums(releases, resolve_fn, now, state=games_state, album_fn=album_fn,
                                    tracks_dir=tracks_dir)
    print(f"album resolver: {looked} lookups, {filled} filled, {len(games_state['resolve'])} backing off, "
          f"{len(games_state['review'])} in the tracklist review (an album whose tracklist would drop titles)")
    ga, gm = gaas_albums(releases, resolve_fn, seen_at)
    print(f"live-service albums: {ga} new, {gm} merged")
    fetched = fill_tracks(releases, album_fn, itunes_fn, cap=TRACKS_CAP,
                          tracks_dir=Path(data_path).parent / "tracks")
    print(f"tracklists: {fetched} looked up")
    retried, gained = retry_empty_tracks(releases, games_state, now, album_fn, itunes_fn,
                                         tracks_dir=Path(data_path).parent / "tracks")
    print(f"empty tracklists: {retried} looked up again, {gained} gained tracks")
    live = {r["id"]: r for r in releases}
    games_state["retag"] = [x for x in games_state["retag"]
                            if x in live and "moods" not in live[x] and (live[x].get("tracksN") or 0) > 0]
    if json.dumps(games_state, sort_keys=True) != games_before:
        save_game_recheck(games_state, games_path)
    print(weak_match_summary(releases))

    if json.dumps(releases, sort_keys=True, ensure_ascii=False) != before:
        data["updatedAt"] = seen_at
        path = Path(data_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote {path.as_posix()}: {len(releases)} releases")
    else:
        print("no changes")  # leaves the file untouched so the Action commits nothing
    return 0


if __name__ == "__main__":
    sys.exit(run())
