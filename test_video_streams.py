#!/usr/bin/env python3
"""Dependency-free checks for music-video streams in build_dashboard.

Run: python test_video_streams.py
Verifies that Streaming_History_Video_*.json files are read (and move the export
coverage cutoff), video previews and video podcasts are excluded, music videos are
mapped onto their song's URI and album, and a play that switched between audio and
video counts as one stream.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest import mock

import build_dashboard as b


def row(ts, title, ms, uri, album="Album", reason_start="trackdone", reason_end="trackdone",
        artist="JENNIE", **extra):
    r = {"ts": ts, "ms_played": ms, "spotify_track_uri": uri,
         "master_metadata_track_name": title, "master_metadata_album_artist_name": artist,
         "master_metadata_album_album_name": album,
         "reason_start": reason_start, "reason_end": reason_end}
    r.update(extra)
    return r


def video(ts, title, ms, uri, **kw):
    return row(ts, title, ms, uri, _video=True, **kw)


def live(ts, title, ms, uri, **kw):
    return row(ts, title, ms, uri, platform="api", ms_played_resolved=True,
               reason_start=None, reason_end=None, **kw)


def test_previews_and_video_podcasts_excluded():
    assert not b.is_music_stream(video("2026-01-01T00:00:05Z", "GO", 3000, "spotify:track:v",
                                       reason_start="unknown")), "preview counted"
    assert not b.is_music_stream({"ts": "2026-01-01T00:00:05Z", "ms_played": 60000, "_video": True,
                                  "spotify_episode_uri": "spotify:episode:e"}), "video podcast counted"
    assert b.is_music_stream(video("2026-01-01T00:04:00Z", "GO", 200000, "spotify:track:v")), \
        "music video not counted"
    # Only video rows: an audio row with reason_start "unknown" still counts.
    assert b.is_music_stream(row("2026-01-01T00:04:00Z", "GO", 200000, "spotify:track:a",
                                 reason_start="unknown"))


def test_video_mapped_onto_song():
    rows = [
        row("2026-01-01T00:03:00Z", "Spicy", 180000, "spotify:track:album", album="MY WORLD"),
        row("2026-01-01T00:06:00Z", "Spicy", 180000, "spotify:track:album", album="MY WORLD"),
        row("2026-01-01T00:09:00Z", "Spicy", 100000, "spotify:track:single", album="Spicy"),
        video("2026-01-02T00:03:00Z", "Spicy", 190000, "spotify:track:mv", album="Spicy"),
        live("2026-12-01T00:03:00Z", "Spicy", 190000, "spotify:track:mv", album="Spicy"),
        video("2026-01-02T00:09:00Z", "Spicy - Performance Film", 190000, "spotify:track:pf",
              album="Spicy (Performance Film)"),
    ]
    b.map_videos_to_songs(rows)
    for r in rows[3:5]:
        assert (r["spotify_track_uri"], r["master_metadata_album_album_name"]) == \
            ("spotify:track:album", "MY WORLD"), r
    assert rows[5]["spotify_track_uri"] == "spotify:track:pf", "video-only title was remapped"
    assert rows[2]["spotify_track_uri"] == "spotify:track:single", "audio row was changed"


def test_video_uri_shared_with_audio_left_alone():
    rows = [
        row("2026-01-01T00:03:00Z", "GO", 180000, "spotify:track:same", album="Single"),
        row("2026-01-01T00:06:00Z", "GO", 900000, "spotify:track:other", album="Album"),
        video("2026-01-02T00:03:00Z", "GO", 190000, "spotify:track:same", album="Single"),
    ]
    b.map_videos_to_songs(rows)
    assert rows[2]["spotify_track_uri"] == "spotify:track:same"


def test_switch_chain_is_one_stream():
    # JENNIE - FALLEN ANGEL, 2026-08-28: audio → video → audio, all one play.
    rows = [
        row("2026-08-28T05:16:58Z", "HEAVEN", 864, "spotify:track:h"),
        row("2026-08-28T05:17:04Z", "FALLEN ANGEL", 5301, "spotify:track:fa",
            reason_start="fwdbtn", reason_end="switched-to-video"),
        video("2026-08-28T05:21:11Z", "FALLEN ANGEL", 244154, "spotify:track:fa",
              reason_start="switched-to-video", reason_end="endplay"),
        row("2026-08-28T05:21:11Z", "FALLEN ANGEL", 0, "spotify:track:fa",
            reason_start="switched-to-audio", reason_end="trackdone"),
        row("2026-08-28T05:21:26Z", "Handlebars", 14284, "spotify:track:hb"),
    ]
    before = json.dumps(rows, sort_keys=True)
    out = b.merge_switched_plays(rows)
    assert json.dumps(rows, sort_keys=True) == before, "input rows were modified"
    fa = [r for r in out if r["master_metadata_track_name"] == "FALLEN ANGEL"]
    assert len(fa) == 1, fa
    assert fa[0]["ms_played"] == 5301 + 244154 and fa[0]["ts"] == "2026-08-28T05:21:11Z", fa[0]
    assert len(out) == 3, [r["master_metadata_track_name"] for r in out]


def test_switch_not_joined_when_far_or_other_song():
    rows = [
        row("2026-01-01T10:00:00Z", "toxic till the end", 150000, "spotify:track:t"),
        # Starts 10 min after the song's previous play ended: a separate play.
        row("2026-01-01T10:12:36Z", "toxic till the end", 156000, "spotify:track:t",
            reason_start="switched-to-audio"),
        # Starts right after a different song.
        row("2026-01-01T10:15:30Z", "TOXIC", 170000, "spotify:track:x",
            reason_start="switched-to-video"),
    ]
    out = b.merge_switched_plays(rows)
    assert [r["ms_played"] for r in out] == [150000, 156000, 170000], out


def test_load_events_reads_video_files():
    with tempfile.TemporaryDirectory() as d:
        hist = Path(d)
        files = {
            "Streaming_History_Audio_2026.json": [
                row("2026-03-01T00:03:00Z", "Spicy", 180000, "spotify:track:album", album="MY WORLD")],
            "Streaming_History_Video_2026.json": [
                video("2026-03-02T00:03:00Z", "Spicy", 190000, "spotify:track:mv", album="Spicy"),
                video("2026-03-02T00:04:00Z", "GO", 3000, "spotify:track:go", reason_start="unknown")],
            "Streaming_History_Audio_live.json": [
                # Within the video file's coverage: the export is authoritative, so dropped.
                live("2026-03-02T00:00:00Z", "Spicy", 190000, "spotify:track:mv"),
                live("2026-03-05T00:00:00Z", "GO", 180000, "spotify:track:go")],
        }
        for name, data in files.items():
            for r in data:
                r.pop("_video", None)  # the tag comes from the file name, not the JSON
            (hist / name).write_text(json.dumps(data))
        with mock.patch.object(b, "HISTORY_DIR", hist):
            events = b.load_events()
    music = sorted((r["ts"], r["spotify_track_uri"]) for r in events if b.is_music_stream(r))
    assert music == [
        ("2026-03-01T00:03:00Z", "spotify:track:album"),
        ("2026-03-02T00:03:00Z", "spotify:track:album"),  # the video, mapped onto its song
        ("2026-03-05T00:00:00Z", "spotify:track:go"),
    ], music


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"\nAll {len(tests)} video stream checks passed.")


if __name__ == "__main__":
    main()
