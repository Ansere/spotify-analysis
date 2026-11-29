#!/usr/bin/env python3

from __future__ import annotations

import heapq
import json
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import genres
import spotify_sync

# Global display timezone. All user-facing day/month/year buckets, the heatmap,
# and the date picker bounds project events into this zone (handles CST/CDT) so
# the dashboard reflects local calendar days instead of UTC days.
DISPLAY_TZ = ZoneInfo("America/Chicago")

BASE = Path(__file__).resolve().parent
HISTORY_DIR = BASE / "music-history"
TEMPLATE = BASE / "template.html"
OUT_HTML = BASE / "dashboard.html"
ART_CACHE_PATH = BASE / "art_cache.json"
LASTFM_CACHE_PATH = BASE / "lastfm_cache.json"

# Artist relationship graph: artists are "related" when they show up in the same
# listening session. Only artists with at least GRAPH_MIN_PLAYS plays (the long tail of
# one- and two-play artists adds clutter, not signal) are tracked. They are placed first in
# the artist list, so artist index i in a session/walk/link row is also DATA.artists[i] in the JS.
GRAPH_MIN_PLAYS = 3
GRAPH_ARTIST_CAP = 100_000  # hard ceiling on top of the play threshold
GRAPH_SESSION_GAP = timedelta(minutes=30)
GRAPH_MIN_PLAY_MS = 30_000

# Switching between a song and its music video mid-play splits the play into rows whose
# reason_start is one of these; a row like that joins the same song's row that ended at
# most SWITCH_MAX_GAP_S before it started (a little overlap is allowed too), looking back
# over the last SWITCH_LOOKBACK music rows.
SWITCH_REASONS = ("switched-to-audio", "switched-to-video")
SWITCH_MAX_GAP_S = 30
SWITCH_MAX_OVERLAP_S = 5
SWITCH_LOOKBACK = 5

logger = logging.getLogger(__name__)


def ym(d: datetime) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def parse_ts(s: str) -> datetime | None:
    if not s:
        return None
    try:
        # Normalize Spotify's UTC suffix for Python 3.10 as well as newer versions.
        return datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
    except ValueError:
        return None


def _row_is_export(r: dict) -> bool:
    """Export rows carry true ms_played + full metadata and lack the live-only
    `ms_played_resolved` key; live/API rows always have it."""
    return "ms_played_resolved" not in r


def dedup_rows(rows: list[dict]) -> list[dict]:
    """Collapse duplicate plays sharing a (normalized ts, spotify_track_uri) key.

    On collision the export copy wins over a live/API copy (true ms_played + full
    metadata); among same-kind rows the larger ms_played wins. Rows lacking a
    (ts, uri) key (podcasts / missing URI) are always kept as-is.
    """
    out: list[dict] = []
    index: dict[tuple[str, str], int] = {}
    collapsed = 0
    for r in rows:
        ts_raw = str(r.get("ts") or "").strip()
        uri = str(r.get("spotify_track_uri") or "").strip()
        if not ts_raw or not uri:
            out.append(r)
            continue
        key = (spotify_sync.normalize_ts_key(ts_raw), uri)
        pos = index.get(key)
        if pos is None:
            index[key] = len(out)
            out.append(r)
            continue
        collapsed += 1
        existing = out[pos]
        cand_export, exist_export = _row_is_export(r), _row_is_export(existing)
        if cand_export != exist_export:
            if cand_export:
                out[pos] = r
        elif int(r.get("ms_played") or 0) > int(existing.get("ms_played") or 0):
            out[pos] = r
    logger.info(
        "dedup_rows: %d -> %d rows (%d duplicate (ts,uri) collapsed)",
        len(rows), len(out), collapsed,
    )
    return out


def load_events() -> list[dict]:
    export_rows: list[dict] = []
    live_rows: list[dict] = []
    export_max_ts: str = ""

    files = spotify_sync.history_files(HISTORY_DIR)
    for fp in files:
        is_live = Path(fp).name == spotify_sync.LIVE_FILENAME
        is_video = Path(fp).name.startswith("Streaming_History_Video_")
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError, TypeError) as e:
            logger.warning("Skipping malformed or unreadable JSON %s: %s", fp, e)
            continue
        if not isinstance(data, list):
            logger.warning("Skipping %s: expected list at top level, got %s", fp, type(data).__name__)
            continue
        if is_live:
            live_rows.extend(data)
        else:
            if is_video:
                for r in data:
                    r["_video"] = True
            export_rows.extend(data)
            for r in data:
                ts = str(r.get("ts") or "")
                if ts > export_max_ts:
                    export_max_ts = ts

    # Spotify's recently-played API timestamps run 0–3s later than the export for
    # the same play, so exact (ts, uri) dedup fails to merge them. For any period
    # covered by an export file, the export is authoritative — drop live rows that
    # predate the export coverage (with a 4s buffer for the observed max offset).
    if export_max_ts:
        cutoff_dt = spotify_sync.parse_ts(export_max_ts)
        if cutoff_dt:
            cutoff = (cutoff_dt + timedelta(seconds=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
            before = len(live_rows)
            live_rows = [r for r in live_rows if (str(r.get("ts") or "")) > cutoff]
            dropped = before - len(live_rows)
            if dropped:
                logger.info(
                    "load_events: dropped %d live rows within export coverage (cutoff %s)",
                    dropped, cutoff,
                )

    rows = dedup_rows(export_rows + live_rows)
    map_videos_to_songs(rows)
    return merge_switched_plays(rows)


def _row_track_key(r: dict) -> str:
    return canon_track_key(
        (r.get("master_metadata_track_name") or "Unknown Track").strip(),
        (r.get("master_metadata_album_artist_name") or "Unknown Artist").strip(),
    )


def map_videos_to_songs(rows: list[dict]) -> None:
    """Point music-video plays at their song, in place.

    A music video has its own track URI (one that no audio export row uses) and is
    usually filed under the single rather than the song's album. Each video export row,
    and each live row playing one of those video URIs, whose title + artist match an
    audio song takes that song's URI and album (the pair with the most minutes).
    Video-only titles ("… - Performance Film") keep their own metadata.
    """
    audio_uris = {r.get("spotify_track_uri") for r in rows if _row_is_export(r) and not r.get("_video")}
    video_uris = {r["spotify_track_uri"] for r in rows if r.get("_video") and r.get("spotify_track_uri")}
    video_uris -= audio_uris
    if not video_uris:
        return
    songs: defaultdict[str, defaultdict[tuple, int]] = defaultdict(lambda: defaultdict(int))
    for r in rows:
        if is_music_stream(r) and not r.get("_video") and r["spotify_track_uri"] not in video_uris:
            pair = (r["spotify_track_uri"], r.get("master_metadata_album_album_name"))
            songs[_row_track_key(r)][pair] += int(r.get("ms_played") or 0)
    mapped = 0
    for r in rows:
        if r.get("spotify_track_uri") not in video_uris:
            continue
        song = songs.get(_row_track_key(r))
        if song:
            r["spotify_track_uri"], r["master_metadata_album_album_name"] = max(song, key=song.get)
            mapped += 1
    logger.info("map_videos_to_songs: %d music-video rows mapped onto their song", mapped)


def merge_switched_plays(rows: list[dict]) -> list[dict]:
    """Count a play that switched between audio and music video as one stream.

    The switch splits one play into rows of different URIs, e.g. audio ending
    "switched-to-video", the video starting "switched-to-video", audio again starting
    "switched-to-audio". Walking music rows by start time, a row starting with a switch
    joins the same song's row that ended just before (SWITCH_MAX_GAP_S): its ms_played
    is added, and the joined row takes the later end `ts` and its reason_end. Returns a
    new list; the input rows are not modified.
    """
    music = []
    for i, r in enumerate(rows):
        end = parse_ts(str(r.get("ts") or ""))
        if end and is_music_stream(r):
            music.append((end - timedelta(milliseconds=int(r.get("ms_played") or 0)), end, i))
    music.sort()

    out = list(rows)
    dropped: set[int] = set()
    recent: list[list] = []  # [end, track key, index] of the last SWITCH_LOOKBACK kept rows
    for start, end, i in music:
        r = rows[i]
        key = _row_track_key(r)
        target = None
        if r.get("reason_start") in SWITCH_REASONS:
            for entry in reversed(recent):
                gap = (start - entry[0]).total_seconds()
                if entry[1] == key and -SWITCH_MAX_OVERLAP_S <= gap <= SWITCH_MAX_GAP_S:
                    target = entry
                    break
        if target is None:
            recent = (recent + [[end, key, i]])[-SWITCH_LOOKBACK:]
            continue
        j = target[2]
        if out[j] is rows[j]:
            out[j] = dict(rows[j])
        joined = out[j]
        joined["ms_played"] = int(joined.get("ms_played") or 0) + int(r.get("ms_played") or 0)
        if end > target[0]:
            joined["ts"], joined["reason_end"] = r["ts"], r.get("reason_end")
            target[0] = end
        dropped.add(i)
    logger.info("merge_switched_plays: %d audio/video switch rows joined onto their play", len(dropped))
    return [r for i, r in enumerate(out) if i not in dropped]


def latest_timestamp(events: list[dict]) -> datetime | None:
    """Newest `ts` among all rows (any stream type), for export freshness."""
    latest: datetime | None = None
    for r in events:
        dt = parse_ts(r.get("ts") or "")
        if dt and (latest is None or dt > latest):
            latest = dt
    return latest


def is_music_stream(r: dict) -> bool:
    if r.get("spotify_episode_uri"):
        return False
    if r.get("audiobook_uri"):
        return False
    # Music-video previews: videos auto-playing for a few seconds while scrolling (always
    # reason_start "unknown" and under 30 s; the live API doesn't report them either).
    if r.get("_video") and r.get("reason_start") == "unknown":
        return False
    return bool(r.get("spotify_track_uri"))


def normalize_platform(raw: str) -> str:
    p = (raw or "unknown").lower().strip()
    if p.startswith("web_player"):
        return "Web"
    if p.startswith("osx"):
        return "macOS"
    if p.startswith("ios"):
        return "iOS"
    return p[:1].upper() + p[1:] if p.isalpha() else p


def canon_track_key(track_name: str, artist_name: str) -> str:
    """Merge duplicate Spotify URIs for the same normalized title + artist."""
    t = track_name.strip().lower()
    a = artist_name.strip().lower()
    return f"{t}\u0001{a}"


def canon_album_key(album_name: str, artist_name: str) -> str:
    a = artist_name.strip().lower()
    al = album_name.strip().lower()
    return f"{al}\u0001{a}"


def day_index(day_iso: str, epoch: date) -> int:
    """Days since epoch (calendar math only; matches Chicago wall dates in the bundle)."""
    return (datetime.fromisoformat(day_iso).date() - epoch).days


def load_art_cache() -> dict:
    """Read-only lookup into art_cache.json (populated by art_sync.py). Missing
    or unparsable cache just means no art yet -- the frontend falls back to a
    colored initial tile, so this never raises."""
    try:
        with open(ART_CACHE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def load_lastfm_cache() -> dict:
    """Read-only lookup into lastfm_cache.json (populated by lastfm_sync.py).
    Missing or unparsable just means no tags/similar links yet; never raises."""
    try:
        with open(LASTFM_CACHE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def build_lastfm_links(top_artists: list[str], lastfm: dict) -> list[list]:
    """`[i, j, match]` (i < j, indices into the top GRAPH_ARTIST_CAP artists) for
    Last.fm similar-artist pairs where both artists are in the library. When both
    directions are cached the stronger match wins."""
    idx = {a.lower(): i for i, a in enumerate(top_artists[:GRAPH_ARTIST_CAP])}
    best: dict[tuple[int, int], float] = {}
    for name, i in idx.items():
        for other, match in (lastfm.get(f"artist:{name}") or {}).get("similar") or []:
            j = idx.get(str(other).lower())
            if j is None or j == i:
                continue
            key = (min(i, j), max(i, j))
            best[key] = max(best.get(key, 0.0), float(match))
    return [[i, j, round(m, 3)] for (i, j), m in sorted(best.items())]


def build_map_walk(
    play_log: list[tuple[datetime, str]],
    artist_idx: dict[str, int],
    epoch_date: date | None,
) -> list[list]:
    """`[day_index, [minute_of_day, artist_idx, ...]]` per local day, plays in order,
    for the top GRAPH_ARTIST_CAP artists. Drives the taste map's daily walk."""
    if epoch_date is None:
        return []
    days: dict[int, list[int]] = {}
    for dt, name in sorted(play_log, key=lambda x: x[0]):
        idx = artist_idx.get(name)
        if idx is None:
            continue
        local = dt.astimezone(DISPLAY_TZ)
        days.setdefault((local.date() - epoch_date).days, []).extend((local.hour * 60 + local.minute, idx))
    return [[d, flat] for d, flat in sorted(days.items())]


def build_artist_sessions(
    play_log: list[tuple[datetime, str]],
    artist_idx: dict[str, int],
    epoch_date: date | None,
) -> list[list]:
    """Split plays into sessions (gap > GRAPH_SESSION_GAP) and return
    `[day_index, [artist_idx, ...]]` for each session containing 2+ tracked
    artists. The frontend turns these into co-listening links for any date range."""
    if epoch_date is None:
        return []
    out: list[list] = []
    cur: set[int] = set()
    start: datetime | None = None
    last: datetime | None = None

    def flush() -> None:
        if start is not None and len(cur) >= 2:
            day = start.astimezone(DISPLAY_TZ).date().isoformat()
            out.append([day_index(day, epoch_date), sorted(cur)])

    for dt, name in sorted(play_log, key=lambda x: x[0]):
        if last is None or dt - last > GRAPH_SESSION_GAP:
            flush()
            cur = set()
            start = dt
        last = dt
        idx = artist_idx.get(name)
        if idx is not None:
            cur.add(idx)
    flush()
    return out


def top_recent_streams(events: list[dict], n: int = 20) -> list[dict]:
    """Most recent `n` music plays by `ts` (O(n log k) over the event list)."""

    def entries():
        for r in events:
            if not is_music_stream(r):
                continue
            dt = parse_ts(str(r.get("ts") or ""))
            if not dt:
                continue
            if int(r.get("ms_played") or 0) <= 0:
                continue
            track_name = (r.get("master_metadata_track_name") or "Unknown Track").strip()
            artist_name = (r.get("master_metadata_album_artist_name") or "Unknown Artist").strip()
            album_name = (r.get("master_metadata_album_album_name") or "Unknown Album").strip()
            yield (
                dt,
                {
                    "ts_utc": dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "track": track_name,
                    "artist": artist_name,
                    "album": album_name,
                },
            )

    rows = heapq.nlargest(n, entries(), key=lambda x: x[0])
    return [row for _, row in rows]


def main() -> None:
    if not logging.root.handlers:
        logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    events = load_events()
    latest_event_any = latest_timestamp(events)

    skipped_n = shuffle_n = 0

    glob_day_ms: defaultdict[str, int] = defaultdict(int)
    glob_day_n: defaultdict[str, int] = defaultdict(int)
    glob_month_ms: defaultdict[str, int] = defaultdict(int)
    glob_month_n: defaultdict[str, int] = defaultdict(int)
    glob_year_ms: defaultdict[str, int] = defaultdict(int)
    glob_year_n: defaultdict[str, int] = defaultdict(int)

    plat_ms: defaultdict[str, int] = defaultdict(int)
    country_ms: defaultdict[str, int] = defaultdict(int)
    reason_end_ms: defaultdict[str, int] = defaultdict(int)

    weekday_hour_ms = [[0] * 24 for _ in range(7)]

    artist_ms: defaultdict[str, int] = defaultdict(int)
    artist_n: defaultdict[str, int] = defaultdict(int)

    track_bucket: defaultdict[str, dict] = defaultdict(
        lambda: {"title": "", "artist": "", "album": "", "uri": "", "ms": 0, "n": 0}
    )
    album_bucket: defaultdict[str, dict] = defaultdict(
        lambda: {"album": "", "artist": "", "ms": 0, "n": 0}
    )

    artist_daily: defaultdict[str, defaultdict[str, tuple[int, int]]] = defaultdict(
        lambda: defaultdict(lambda: (0, 0))
    )
    track_daily: defaultdict[str, defaultdict[str, tuple[int, int]]] = defaultdict(
        lambda: defaultdict(lambda: (0, 0))
    )
    album_daily: defaultdict[str, defaultdict[str, tuple[int, int]]] = defaultdict(
        lambda: defaultdict(lambda: (0, 0))
    )

    play_log: list[tuple[datetime, str]] = []

    earliest: datetime | None = None
    latest: datetime | None = None

    excluded = total_ms_all = total_n_all = 0

    for r in events:
        if not is_music_stream(r):
            excluded += 1
            continue
        ts_raw = r.get("ts") or ""
        dt = parse_ts(ts_raw)
        if not dt:
            continue
        ms = int(r.get("ms_played") or 0)
        if ms <= 0:
            continue

        total_ms_all += ms
        total_n_all += 1

        if earliest is None or dt < earliest:
            earliest = dt
        if latest is None or dt > latest:
            latest = dt

        dt_local = dt.astimezone(DISPLAY_TZ)
        dkey = dt_local.date().isoformat()
        mkey = ym(dt_local)
        ykey = str(dt_local.year)

        glob_day_ms[dkey] += ms
        glob_day_n[dkey] += 1
        glob_month_ms[mkey] += ms
        glob_month_n[mkey] += 1
        glob_year_ms[ykey] += ms
        glob_year_n[ykey] += 1

        if r.get("skipped"):
            skipped_n += 1
        if r.get("shuffle"):
            shuffle_n += 1

        plat = normalize_platform(r.get("platform") or "")
        plat_ms[plat] += ms

        cc = (r.get("conn_country") or "unknown").strip() or "unknown"
        country_ms[cc] += ms

        re = (r.get("reason_end") or "unknown").strip() or "unknown"
        reason_end_ms[re] += ms

        wd = dt_local.weekday()  # Mon=0 in display timezone
        weekday_hour_ms[wd][dt_local.hour] += ms

        artist_name = (r.get("master_metadata_album_artist_name") or "Unknown Artist").strip()
        track_name = (r.get("master_metadata_track_name") or "Unknown Track").strip()
        album_name = (r.get("master_metadata_album_album_name") or "Unknown Album").strip()
        uri = r.get("spotify_track_uri") or ""

        tkey = canon_track_key(track_name, artist_name)

        tb = track_bucket[tkey]
        if not tb["title"]:
            tb["title"] = track_name
            tb["artist"] = artist_name
            tb["album"] = album_name
        if uri and not tb.get("uri"):
            tb["uri"] = uri
        tb["ms"] += ms
        tb["n"] += 1

        alb_key = canon_album_key(album_name, artist_name)
        ab = album_bucket[alb_key]
        if not ab["album"]:
            ab["album"] = album_name
            ab["artist"] = artist_name
        ab["ms"] += ms
        ab["n"] += 1

        artist_ms[artist_name] += ms
        artist_n[artist_name] += 1
        if ms >= GRAPH_MIN_PLAY_MS and artist_name != "Unknown Artist":
            play_log.append((dt, artist_name))

        ad = artist_daily[artist_name]
        cms, cn = ad[dkey]
        ad[dkey] = (cms + ms, cn + 1)

        td = track_daily[tkey]
        cms, cn = td[dkey]
        td[dkey] = (cms + ms, cn + 1)

        ald = album_daily[alb_key]
        cms, cn = ald[dkey]
        ald[dkey] = (cms + ms, cn + 1)

    # Derived: daily sorted list for frontend (compact day index `i` vs day_epoch)
    all_days_sorted = sorted(glob_day_ms.keys())
    epoch_date = datetime.fromisoformat(all_days_sorted[0]).date() if all_days_sorted else None
    day_series = []
    if epoch_date is not None:
        for d in all_days_sorted:
            day_series.append(
                {"i": day_index(d, epoch_date), "ms": glob_day_ms[d], "n": glob_day_n[d]}
            )

    month_keys_sorted = sorted(glob_month_ms.keys())
    month_series = [{"m": m, "ms": glob_month_ms[m], "n": glob_month_n[m]} for m in month_keys_sorted]

    year_keys_sorted = sorted(glob_year_ms.keys(), key=int)
    year_series = [{"y": y, "ms": glob_year_ms[y], "n": glob_year_n[y]} for y in year_keys_sorted]

    def compact_days(days_raw: dict[str, tuple[int, int]]) -> list[list[int]]:
        if epoch_date is None:
            return []
        return [
            [day_index(dk, epoch_date), dv[0], dv[1]]
            for dk, dv in sorted(days_raw.items())
        ]

    art_cache = load_art_cache()
    lastfm_cache = load_lastfm_cache()

    # Graph-worthy artists first (each group by minutes), so they form a prefix of the list.
    top_artists = sorted(artist_ms.keys(), key=lambda a: (artist_n[a] < GRAPH_MIN_PLAYS, -artist_ms[a], a.lower()))
    graph_n = min(GRAPH_ARTIST_CAP, sum(1 for a in top_artists if artist_n[a] >= GRAPH_MIN_PLAYS))
    artists_out = []
    for a in top_artists:
        days_raw = artist_daily[a]
        entry = {
            "name": a,
            "ms": artist_ms[a],
            "n": artist_n[a],
            "image": art_cache.get(f"artist:{a.lower()}"),
            "days": compact_days(days_raw),
        }
        tags = (lastfm_cache.get(f"artist:{a.lower()}") or {}).get("tags")
        if tags:
            entry["tags"] = tags
        artists_out.append(entry)

    # One genre per graph artist (merged tag families, specific over generic, neighbours fill the gaps).
    graph_links = build_lastfm_links(top_artists[:graph_n], lastfm_cache)
    genre_names, genre_idx, genre_inferred = genres.assign_genres(
        [e.get("tags", []) for e in artists_out[:graph_n]],
        [e["ms"] / 60000 for e in artists_out[:graph_n]],
        graph_links,
    )
    for e, g, inferred in zip(artists_out[:graph_n], genre_idx, genre_inferred):
        if g is not None:
            e["g"] = g
            if inferred:
                e["gi"] = 1

    artist_sessions = build_artist_sessions(
        play_log,
        {a: i for i, a in enumerate(top_artists[:graph_n])},
        epoch_date,
    )

    artist_idx = {a: i for i, a in enumerate(top_artists[:graph_n])}
    map_walk = build_map_walk(play_log, artist_idx, epoch_date)

    top_track_keys = sorted(track_bucket.keys(), key=lambda k: (-track_bucket[k]["ms"], k))
    tracks_out = []
    for k in top_track_keys:
        b = track_bucket[k]
        days_raw = track_daily[k]
        tracks_out.append(
            {
                "key": k,
                "title": b["title"],
                "artist": b["artist"],
                "album": b["album"],
                "uri": b["uri"],
                "ms": b["ms"],
                "n": b["n"],
                "image": art_cache.get(f"track:{k}"),
                "days": compact_days(days_raw),
            }
        )

    top_album_keys = sorted(album_bucket.keys(), key=lambda k: (-album_bucket[k]["ms"], k))
    albums_out = []
    for k in top_album_keys:
        b = album_bucket[k]
        days_raw = album_daily[k]
        albums_out.append(
            {
                "key": k,
                "album": b["album"],
                "artist": b["artist"],
                "ms": b["ms"],
                "n": b["n"],
                "image": art_cache.get(f"album:{k}"),
                "days": compact_days(days_raw),
            }
        )

    unique_artists = len(artist_ms)
    unique_tracks = len(track_bucket)
    unique_albums = len(album_bucket)

    # Longest listening streak (days with ms > 0)
    day_set = set(glob_day_ms.keys())
    last_d = None
    cur_start = streak_start_best = streak_end_best = None
    cur_streak_len = max_streak_len = 0
    for d_iso in sorted(day_set):
        d = datetime.fromisoformat(d_iso).date()
        if last_d is None:
            cur_streak_len = 1
            cur_start = d
            cur_end = d
        elif d == last_d + timedelta(days=1):
            cur_streak_len += 1
            cur_end = d
        else:
            if cur_streak_len > max_streak_len:
                max_streak_len = cur_streak_len
                streak_start_best, streak_end_best = cur_start, cur_end
            cur_streak_len = 1
            cur_start = cur_end = d
        last_d = d
    if last_d is not None and cur_streak_len > max_streak_len:
        max_streak_len = cur_streak_len
        streak_start_best, streak_end_best = cur_start, cur_end

    plat_list = [{"p": k, "ms": v} for k, v in sorted(plat_ms.items(), key=lambda x: -x[1])][:12]
    country_list = [{"c": k, "ms": v} for k, v in sorted(country_ms.items(), key=lambda x: -x[1])][:12]
    reason_list = [{"r": k, "ms": v} for k, v in sorted(reason_end_ms.items(), key=lambda x: -x[1])]

    recent_streams = top_recent_streams(events, 25)

    now_ct = datetime.now(DISPLAY_TZ)
    bundle = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "coverage": {
            "earliest_utc": earliest.isoformat().replace("+00:00", "Z") if earliest else None,
            "latest_utc": latest.isoformat().replace("+00:00", "Z") if latest else None,
            "earliest_day": all_days_sorted[0] if all_days_sorted else None,
            "latest_day": all_days_sorted[-1] if all_days_sorted else None,
            "day_epoch": all_days_sorted[0] if all_days_sorted else None,
            "as_of_day_chicago": now_ct.date().isoformat(),
            "display_timezone": str(DISPLAY_TZ),
            "first_play_chicago": earliest.astimezone(DISPLAY_TZ).strftime("%Y-%m-%d %H:%M %Z")
            if earliest
            else None,
            "last_play_chicago": latest.astimezone(DISPLAY_TZ).strftime("%Y-%m-%d %H:%M %Z")
            if latest
            else None,
            "latest_event_utc": latest_event_any.isoformat().replace("+00:00", "Z")
            if latest_event_any
            else None,
            "included_streams": total_n_all,
            "excluded_non_music": excluded,
            "skipped_streams": skipped_n,
            "shuffle_streams": shuffle_n,
        },
        "totals": {
            "minutes": round(total_ms_all / 60000, 1),
            "ms": total_ms_all,
            "streams": total_n_all,
            "unique_artists": unique_artists,
            "unique_tracks": unique_tracks,
            "unique_albums": unique_albums,
        },
        "streak_best_days": max_streak_len if max_streak_len else 0,
        "streak_best_span": {
            "from": streak_start_best.isoformat() if streak_start_best else None,
            "to": streak_end_best.isoformat() if streak_end_best else None,
        },
        "series": {"day": day_series, "month": month_series, "year": year_series},
        "weekday_hour_ms": weekday_hour_ms,
        "platforms": plat_list,
        "countries": country_list,
        "reason_end": reason_list,
        "artists": artists_out,
        "tracks": tracks_out,
        "albums": albums_out,
        "recent_streams": recent_streams,
        "artist_sessions": artist_sessions,
        "graph_artist_cap": graph_n,
        "graph_artists": top_artists[:graph_n],
        "lastfm_links": graph_links,
        "genres": genre_names,
        "map_walk": map_walk,
        "notes": (
            "Spotify Extended Streaming History does not include genre metadata; podcast/audiobook rows excluded. "
            "Tracks and albums collapse duplicate rows that match the same normalized title + performer "
            "(case-insensitive); distinct titles (e.g. alternate versions with different titles) remain separate."
        ),
    }

    tmpl = TEMPLATE.read_text(encoding="utf-8")
    json_blob = json.dumps(bundle, ensure_ascii=False, separators=(",", ":"))
    escaped = json_blob.replace("</script", "<\\/script")
    merged = tmpl.replace("__DATA_JSON__", escaped)

    OUT_HTML.write_text(merged, encoding="utf-8")
    kb = OUT_HTML.stat().st_size / 1024
    print(f"Wrote {OUT_HTML.name} (~{kb:.1f} KB)")


if __name__ == "__main__":
    main()
