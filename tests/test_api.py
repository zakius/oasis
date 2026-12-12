import hashlib
from xml.etree import ElementTree

from conftest import NS, PNG, call, make_track
from oasis.db import connect
from oasis.scan import read, scan
from oasis.tracks import keep_old_id, track_id


def ids_by_title(client):
    return {s["title"]: s for s in call(client, "search3", query="")["searchResult3"]["song"]}


def test_auth(client):
    salt = "abc123"
    token = hashlib.md5(b"secret" + salt.encode()).hexdigest()
    ok = client.get("/rest/ping", params={"u": "admin", "t": token, "s": salt, "f": "json"}).json()
    assert ok["subsonic-response"]["status"] == "ok"
    assert call(client, "ping", p="enc:" + b"secret".hex())["status"] == "ok"
    bad = call(client, "ping", p="nope")
    assert bad["status"] == "failed" and bad["error"]["code"] == 40


def test_artists_indexed_ignoring_articles(client):
    index = call(client, "getArtists")["artists"]["index"]
    names = {i["name"]: [a["name"] for a in i["artist"]] for i in index}
    assert names == {"A": ["The Alpha"], "B": ["Beta"], "U": ["Unknown Artist"]}


def test_album_tracks_ordered_with_tags(client):
    beta = next(a for i in call(client, "getArtists")["artists"]["index"] for a in i["artist"] if a["name"] == "Beta")
    albums = call(client, "getArtist", id=beta["id"])["artist"]["album"]
    assert [a["name"] for a in albums] == ["First"]
    album = call(client, "getAlbum", id=albums[0]["id"])["album"]
    assert [s["title"] for s in album["song"]] == ["One", "Two"]
    assert album["song"][0]["year"] == 2001 and album["song"][0]["genre"] == "Rock"
    assert album["song"][0]["path"] == "Beta/First/01.flac"


def test_untagged_file_falls_back_to_names(client):
    song = ids_by_title(client)["untagged"]
    assert song["album"] == "Loose" and song["artist"] == "Unknown Artist" and song["suffix"] == "ogg"


def test_cover_art_embedded_and_folder(client):
    songs = ids_by_title(client)
    for title in ("One", "Song A"):
        response = client.get("/rest/getCoverArt", params={"u": "admin", "p": "secret", "id": songs[title]["coverArt"]})
        assert response.status_code == 200 and response.content == PNG
    assert "coverArt" not in songs["untagged"]


def test_stream_supports_range(client, library):
    song = ids_by_title(client)["One"]
    response = client.get("/rest/stream", params={"u": "admin", "p": "secret", "id": song["id"]}, headers={"Range": "bytes=0-9"})
    assert response.status_code == 206
    assert response.content == (library / "Beta/First/01.flac").read_bytes()[:10]


def test_search_terms_match_across_fields(client):
    result = call(client, "search3", query="beta two")["searchResult3"]
    assert [s["title"] for s in result["song"]] == ["Two"]
    assert [a["name"] for a in result["artist"]] == []
    assert len(call(client, "search3", query='""')["searchResult3"]["song"]) == 5


def test_star_rate_scrobble(client):
    song = ids_by_title(client)["Two"]
    call(client, "star", id=song["id"], albumId=song["albumId"])
    call(client, "setRating", id=song["id"], rating=4)
    call(client, "scrobble", id=song["id"], time=1_700_000_000_000)
    starred = call(client, "getStarred2")["starred2"]
    assert [s["title"] for s in starred["song"]] == ["Two"] and [a["name"] for a in starred["album"]] == ["First"]
    updated = call(client, "getSong", id=song["id"])["song"]
    assert updated["userRating"] == 4 and updated["playCount"] == 1 and updated["played"].startswith("2023-11-14")
    frequent = call(client, "getAlbumList2", type="frequent")["albumList2"]["album"]
    assert [a["name"] for a in frequent] == ["First"]


def test_album_lists(client):
    def names(**params):
        return [a["name"] for a in call(client, "getAlbumList2", size=10, **params)["albumList2"]["album"]]
    assert names(type="alphabeticalByName") == ["First", "Loose", "Second"]
    assert names(type="byYear", fromYear=2000, toYear=1990) == ["Second"]
    assert names(type="byGenre", genre="Rock") == ["First"]


def test_playlists(client):
    songs = ids_by_title(client)
    created = call(client, "createPlaylist", name="Mix", songId=[songs["One"]["id"], songs["Song A"]["id"]])["playlist"]
    call(client, "updatePlaylist", playlistId=created["id"], songIndexToRemove=0, songIdToAdd=songs["Two"]["id"], name="Mix 2")
    playlist = call(client, "getPlaylist", id=created["id"])["playlist"]
    assert playlist["name"] == "Mix 2" and [s["title"] for s in playlist["entry"]] == ["Song A", "Two"]
    call(client, "deletePlaylist", id=created["id"])
    assert call(client, "getPlaylists")["playlists"]["playlist"] == []


def test_playlist_reread_reflects_stats_and_track_edits(client):
    song = ids_by_title(client)["One"]
    playlist = call(client, "createPlaylist", name="Mix", songId=song["id"])["playlist"]
    assert "starred" not in playlist["entry"][0]
    call(client, "star", id=song["id"])
    assert call(client, "getPlaylist", id=playlist["id"])["playlist"]["entry"][0]["starred"]
    client.app.state.oasis.connect().execute("update track set title = 'Renamed' where id = ?", (song["id"],))
    assert call(client, "getPlaylist", id=playlist["id"])["playlist"]["entry"][0]["title"] == "Renamed"


def test_xml_format(client):
    root = ElementTree.fromstring(call(client, "getGenres", fmt="xml").content)
    assert root.tag == NS + "subsonic-response" and root.get("status") == "ok"
    genre = root.find(f"{NS}genres/{NS}genre")
    assert genre.text == "Rock" and genre.get("songCount") == "2"


def test_unknown_method_fails(client):
    assert call(client, "_db")["status"] == "failed"


def test_rescan_picks_up_changes(client, library):
    db = client.app.state.oasis.connect()
    extra = library / "Beta/First/03.flac"
    make_track(extra, title="Three", artist="Beta", album="First", tracknumber="3")
    try:
        assert scan(db, [library]) == 1
        assert "Three" in ids_by_title(client)
    finally:
        extra.unlink()
    assert scan(db, [library]) == 1
    assert "Three" not in ids_by_title(client)


def test_a_compact_date_gives_its_year_and_numbers_read_four_digits_at_most(tmp_path):
    path = make_track(tmp_path / "a.flac", date="20010502", tracknumber="12345/20", discnumber="2")
    found = read(path, tmp_path, {})
    assert (found["year"], found["track_no"], found["disc_no"]) == (2001, 1234, 2)


def test_a_local_tracks_old_id_follows_it_once_dedupe_gave_the_copy_another_format(client):
    one = ids_by_title(client)["One"]["id"]
    old = track_id("/music/Beta/First/01.mp3")
    keep_old_id(client.app.state.oasis.connect(), old, one)
    assert call(client, "getSong", id=old)["song"]["title"] == "One"
    assert client.get("/rest/getCoverArt", params={"u": "admin", "p": "secret", "id": old}).content == PNG


def test_oasis_fields_only_with_the_oasis_extension(client):
    album = call(client, "getAlbumList2", type="alphabeticalByName")["albumList2"]["album"][0]
    db = client.app.state.oasis.connect()
    db.execute("insert into want_item(kind, ref, state, error, updated) values ('album', ?, 'failed', 'nothing found', 0)", (album["id"],))
    db.execute("insert into want_item(kind, ref, state, updated) values ('artist', ?, 'wanted', 0)", (album["artistId"],))
    db.execute("update track set ytm_id = 'vid' where album_id = ?", (album["id"],))
    assert {"name": "oasis", "versions": [0]} in call(client, "getOpenSubsonicExtensions")["openSubsonicExtensions"]
    for params in ({}, {"oasis": "0"}, {"oasis": "1"}):
        got = call(client, "getAlbum", id=album["id"], **params)["album"]
        artist = call(client, "getArtist", id=album["artistId"], **params)["artist"]
        fields = {k for x in (got, *got["song"], artist) for k in x}
        oasis = {"oasisWanted", "oasisWantedError", "youtubeId"}
        assert fields & oasis == (oasis if params == {"oasis": "1"} else set())


def test_search_reads_the_romanized_names_the_search_index_job_keeps(client, tmp_path):
    from oasis.latin import SOURCE
    other = connect(tmp_path / "oasis.db")  # another connection: it sees only what was committed
    call(client, "search3", query="")
    assert other.execute("select count(*) from track_latin").fetchone()[0] == 0
    [job] = [j for j in client.app.state.oasis.jobs() if j.name == "search index"]
    job.step()
    stale = f"select count(*) from track t left join track_latin l on l.id = t.id where t.library = 1 and l.source is not {SOURCE}"
    assert other.execute(stale).fetchone()[0] == 0 and other.execute("select count(*) from track_latin").fetchone()[0] == 5
    assert call(client, "search3", query="", songCount=500, songOffset=500)["searchResult3"].get("song", []) == []
