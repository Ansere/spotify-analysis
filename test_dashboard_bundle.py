"""Verify the merged graph/walk data contract using a synthetic library. No network."""
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

import build_dashboard as build


def test_graph_and_walk_keep_artists_beyond_upstreams_cap():
    events = []
    for i in range(405):
        for minute in range(3):
            events.append({
                "ts": f"2024-01-02T18:{minute:02}:00Z",
                "ms_played": 60000,
                "spotify_track_uri": f"spotify:track:synthetic{i}",
                "master_metadata_album_artist_name": f"Synthetic Artist {i:03}",
                "master_metadata_track_name": f"Synthetic Track {i:03}",
                "master_metadata_album_album_name": "Synthetic Album",
            })
    cache = {f"artist:synthetic artist {i:03}": {"tags": ["rock"]} for i in range(405)}
    with tempfile.TemporaryDirectory() as temp:
        template, output = Path(temp) / "template.html", Path(temp) / "dashboard.html"
        template.write_text("__DATA_JSON__", encoding="utf-8")
        with patch.object(build, "load_events", return_value=events), \
                patch.object(build, "load_art_cache", return_value={}), \
                patch.object(build, "load_lastfm_cache", return_value=cache), \
                patch.object(build, "TEMPLATE", template), patch.object(build, "OUT_HTML", output):
            build.main()
        bundle = json.loads(output.read_text(encoding="utf-8"))
    assert bundle["graph_artist_cap"] == 405
    assert bundle["graph_artists"] == [a["name"] for a in bundle["artists"][:405]]
    assert all("g" in artist for artist in bundle["artists"])
    walk_indices = {idx for _, flat in bundle["map_walk"] for idx in flat[1::2]}
    assert walk_indices == set(range(405)), "walk lost artists outside the old cap"
    assert max(bundle["artist_sessions"][0][1]) == 404


if __name__ == "__main__":
    test_graph_and_walk_keep_artists_beyond_upstreams_cap()
    print("Dashboard bundle checks passed: 405 artists, graph identities, genres, sessions, and map walk.")
