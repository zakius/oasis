import shutil
import sqlite3
import threading
import time

import pytest

from conftest import call, make_client, make_track
from oasis import accounts, playlists, recommend
from oasis.db import connect
from oasis.playlists import LISTENING_RADIO
from oasis.recommend import Recommender
from oasis.worker import Job, Worker
from oasis.scan import scan
from oasis.youtube import remember_song
from oasis.ytm import song


def item(video_id, title, artist="Gamma", album="Far Away", album_id="MPREb_far", duration=200):
    return {"videoId": video_id, "title": title, "artists": [{"name": artist}], "album": {"name": album, "id": album_id},
            "duration_seconds": duration, "thumbnails": [{"url": "https://img/x=w60-h60"}]}


class FakeYtm:
    account = None

    def __init__(self):
        self.radios = []

    def search(self, query, limit):
        rows = [song(item("s1", "Gamma Hit")), song(item("s2", "Other", artist="Someone"))]
        return [r for r in rows if r]

    def match(self, track):
        return {"One": "one-yt"}.get(track["title"])

    def find(self, artist, title, duration=None):
        return song(item("lf-" + title, title, artist=artist)) if artist == "Remote Band" else None

    def radio(self, video_id, limit):
        self.radios.append(video_id)
        # Every radio starts with a song the library has, then new ones unique to its seed.
        local_copy = song(item("two-yt", "Two", artist="Beta", album="First", duration=2))
        return [local_copy] + [song(item(f"{video_id}-{i}", f"{video_id} song {i}")) for i in range(limit - 1)]

    def cached(self, video_id):
        return None

    def fetch(self, video_id):
        pass

    def album(self, browse_id):
        return [song(item(f"alb{i}", f"Track {i}")) | {"track_no": i} for i in (1, 2, 3)]


class FakeLastFm:
    secret = None  # an API key alone: it reads, but signs no one in

    def similar(self, artist, title, limit):
        return [("The Alpha", "Song B"), ("Remote Band", "Tune")]

    def artist_info(self, name):
        return {"url": "https://last.fm/a", "bio": {"summary": "Bio text <a href=\"x\">more</a>"},
                "similar": {"artist": [{"name": "Beta"}, {"name": "Not In Library"}]}}


@pytest.fixture
def ytm():
    return FakeYtm()


@pytest.fixture
def client(library, tmp_path, ytm):
    with make_client(library, tmp_path / "oasis.db", ytm, turned_on=["ytm", "lastfm", "listenbrainz"]) as c:
        c.app.state.oasis.lastfm = FakeLastFm()
        yield c


@pytest.fixture
def api(client):
    return client.app.state.oasis


def song_id(client, title):
    return next(s["id"] for s in call(client, "search3", query="")["searchResult3"]["song"] if s["title"] == title)


def titles(songs):
    return [s["title"] for s in songs]


def test_similar_songs_mix_radio_with_library_methods(client, ytm):
    songs = call(client, "getSimilarSongs2", id=song_id(client, "One"), count=12)["similarSongs2"]["song"]
    assert ytm.radios == ["one-yt"]
    assert songs[0]["title"] == "Two" and songs[0]["id"] == song_id(client, "Two")  # radio's first pick, as the local copy
    titles_ = titles(songs)
    assert "one-yt song 0" in titles_ and "Song B" in titles_  # YouTube radio and Last.fm's library pick both come
    assert len(songs) == len(set(s["id"] for s in songs)) and song_id(client, "One") not in [s["id"] for s in songs]


def test_song_missing_on_youtube_still_gets_library_songs(client, ytm):
    songs = titles(call(client, "getSimilarSongs2", id=song_id(client, "Song A"))["similarSongs2"]["song"])
    assert ytm.radios == []
    assert "Song B" in songs                     # same artist
    assert {"One", "Two"} & set(songs)           # Last.fm's similar artist Beta


def similar_ids(client, title):
    return [s["id"] for s in call(client, "getSimilarSongs2", id=song_id(client, title))["similarSongs2"]["song"]]


def test_played_together_comes_from_history(client):
    a, c = song_id(client, "Song A"), song_id(client, "untagged")  # untagged: no artist or genre ties it to Song A
    assert c not in similar_ids(client, "Song A")
    for id, t in ((a, 1000), (c, 1100)):
        call(client, "scrobble", id=id, time=t * 1000)
    assert c in similar_ids(client, "Song A")


def test_lastfm_picks_map_to_library_or_youtube(client):
    assert {song_id(client, "Song B"), "yt-lf-Tune"} <= set(similar_ids(client, "One"))


def test_top_songs_put_library_first(client):
    songs = call(client, "getTopSongs", artist="Gamma")["topSongs"]["song"]
    assert titles(songs) == ["Gamma Hit"]


def test_artist_info_from_lastfm_lists_library_artists_only(client):
    alpha = next(a for i in call(client, "getArtists")["artists"]["index"] for a in i["artist"] if a["name"] == "The Alpha")
    info = call(client, "getArtistInfo2", id=alpha["id"])["artistInfo2"]
    assert info["biography"] == "Bio text" and info["lastFmUrl"] == "https://last.fm/a"
    assert [a["name"] for a in info["similarArtist"]] == ["Beta"]


def entries(client, playlist_id):
    return titles(call(client, "getPlaylist", id=playlist_id)["playlist"].get("entry", []))


def test_radio_playlist_grows_as_it_is_played(api, client):
    radio = call(client, "createPlaylist", name="Radio from One", songId=song_id(client, "One"))["playlist"]
    api.recommender.top_up_pass()
    first = entries(client, radio["id"])
    # YouTube Music radio, Last.fm and the library's own methods take turns.
    assert first[0] == "One" and len(first) == 30 and len(set(first)) == 30
    assert {"Two", "one-yt song 0", "Song B", "Tune"} <= set(first)
    assert "one-yt song 1" not in {s["title"] for s in call(client, "search3", query="")["searchResult3"]["song"]}

    played = call(client, "getPlaylist", id=radio["id"])["playlist"]["entry"][20]
    call(client, "scrobble", id=played["id"])
    api.recommender.top_up_pass()
    grown = entries(client, radio["id"])
    assert grown[:30] == first and len(grown) == 51


def test_first_play_creates_a_radio_that_follows_listening(api, client):
    call(client, "scrobble", id=song_id(client, "One"))
    radio = next(p for p in call(client, "getPlaylists")["playlists"]["playlist"] if p["name"] == "Radio")
    assert radio["readonly"] is True and radio["owner"] == "oasis" and "oasisMix" not in radio
    oasis_radio = next(p for p in call(client, "getPlaylists", oasis="1")["playlists"]["playlist"] if p["name"] == "Radio")
    assert oasis_radio["oasisMix"] is True and oasis_radio["owner"] == "oasis" and oasis_radio["oasisShelf"] == "Mixes & radios"
    api.recommender.top_up_pass()
    queued = entries(client, radio["id"])
    assert queued[0] == "Two" and {"Song B", "one-yt song 0"} <= set(queued) and "One" not in queued


def fetched(client, sql: str, *args):
    """Waits until a fetch the answer didn't wait for is saved: sql finds a row."""
    db = client.app.state.oasis.connect()
    end = time.monotonic() + 5
    while not db.execute(sql, args).fetchone():
        assert time.monotonic() < end, "never fetched"
        time.sleep(0.01)


def test_other_uploads_of_a_song_merge_and_albums_place_them(api, client, ytm):
    db = api.connect()
    single = song(item("upload-a", "Track 2", album="Track 2", album_id=None))
    first = remember_song(db, single)
    assert remember_song(db, song(item("upload-b", "Track 2", album="Some Live Set"))) == first
    remote = call(client, "search3", query="gamma")["searchResult3"]["song"][0]
    # The first answer has the songs known so far; it doesn't wait for the rest of the album.
    assert titles(call(client, "getAlbum", id=remote["albumId"])["album"]["song"]) == ["Gamma Hit"]
    fetched(client, "select 1 from album_track where album_id = ?", remote["albumId"])
    album = call(client, "getAlbum", id=remote["albumId"])["album"]
    assert titles(album["song"]) == ["Track 1", "Track 2", "Track 3", "Gamma Hit"]
    assert next(s for s in album["song"] if s["title"] == "Track 2")["id"] == first


def test_stream_moves_to_its_new_local_copy(library, tmp_path, ytm):
    with make_client(library, tmp_path / "oasis.db", ytm) as client:
        db = client.app.state.oasis.connect()
        stream = remember_song(db, song(item("vidNew", "Brand New", artist="Beta", album="First", duration=2)))
        call(client, "star", id=stream)
        playlist = call(client, "createPlaylist", name="Mine", songId=stream)["playlist"]
        call(client, "scrobble", id=stream, time=5_000_000)
        extra = library / "Beta/First/09.flac"
        make_track(extra, title="Brand New", artist="Beta", album="First", tracknumber="9")
        try:
            scan(db, [library])
            local = next(s for s in call(client, "search3", query="Brand New")["searchResult3"]["song"] if s.get("path"))
            entry = call(client, "getPlaylist", id=playlist["id"], oasis="1")["playlist"]["entry"][0]
            assert entry["id"] == local["id"] and entry["starred"] and entry["playCount"] == 1 and entry["youtubeId"] == "vidNew"
            # The old stream id keeps working for clients that still hold it.
            assert call(client, "getSong", id=stream)["song"]["id"] == local["id"]
            call(client, "scrobble", id=stream)
            call(client, "unstar", id=stream)
            assert call(client, "getSong", id=local["id"])["song"]["playCount"] == 2
            assert "starred" not in call(client, "getSong", id=local["id"])["song"]
            response = client.get("/rest/stream", params={"u": "admin", "p": "secret", "id": stream})
            assert response.status_code == 200 and response.content == extra.read_bytes()
        finally:
            extra.unlink()
            scan(db, [library])


def test_artist_page_lists_the_whole_youtube_discography(client, ytm, monkeypatch):
    beta = next(a for i in call(client, "getArtists")["artists"]["index"] for a in i["artist"] if a["name"] == "Beta")
    pages = []
    def artist(name):
        pages.append(name)
        return {"name": "Beta", "description": "A band.", "image": "https://img/beta", "songs": "PLtop", "releases": [
            {"browse_id": "MPREb_first", "title": "First", "year": 2001, "type": "album", "cover": "https://img/first"},
            {"browse_id": "MPREb_new", "title": "Newer Album", "year": 2020, "type": "album", "cover": "https://img/new"},
            {"browse_id": "MPREb_single", "title": "A Single", "year": 2021, "type": "single", "cover": None}]}
    monkeypatch.setattr(ytm, "artist", artist, raising=False)
    monkeypatch.setattr(ytm, "playlist_rows", lambda playlist_id, limit: [song(item("top1", "Hit", artist="Beta"))], raising=False)
    # Beta has an album to show, so the first answer doesn't wait for the page.
    assert [a["name"] for a in call(client, "getArtist", id=beta["id"])["artist"]["album"]] == ["First"]
    fetched(client, "select 1 from ytm_artist where artist_id = ?", beta["id"])
    albums = call(client, "getArtist", id=beta["id"])["artist"]["album"]
    assert [a["name"] for a in albums] == ["First", "A Single", "Newer Album"]  # the local album once, then newest first
    assert albums[1]["releaseTypes"] == ["Single"] and albums[2]["year"] == 2020
    call(client, "getArtist", id=beta["id"])
    assert pages == ["Beta"]  # fetched once a day
    newer = albums[2]
    album = call(client, "getAlbum", id=newer["id"])["album"]
    assert titles(album["song"]) == ["Track 1", "Track 2", "Track 3"] and album["artistId"] == beta["id"]
    assert [s["title"] for s in call(client, "getTopSongs", artist="Beta")["topSongs"]["song"]][-1] == "Hit"
    info = call(client, "getArtistInfo2", id=beta["id"])["artistInfo2"]
    assert info["largeImageUrl"] == "https://img/beta"


def test_a_song_on_an_album_and_its_single_stays_on_both(client, ytm, monkeypatch):
    beta = next(a for i in call(client, "getArtists")["artists"]["index"] for a in i["artist"] if a["name"] == "Beta")
    monkeypatch.setattr(ytm, "artist", lambda name: {"name": "Beta", "description": None, "image": None, "songs": None, "releases": [
        {"browse_id": "MPREb_new", "title": "Newer Album", "year": 2020, "type": "album", "cover": None},
        {"browse_id": "MPREb_single", "title": "Track 2", "year": 2019, "type": "single", "cover": None}]}, raising=False)
    listings = {"MPREb_new": [(f"alb{i}", f"Track {i}", i) for i in (1, 2, 3)], "MPREb_single": [("alb2", "Track 2", 1)]}
    monkeypatch.setattr(ytm, "album", lambda browse_id: [
        song(item(v, t, artist="Beta", album="Newer Album" if browse_id == "MPREb_new" else "Track 2", album_id=browse_id)) | {"track_no": n}
        for v, t, n in listings[browse_id]])
    call(client, "getArtist", id=beta["id"])
    fetched(client, "select 1 from ytm_artist where artist_id = ?", beta["id"])
    albums = {a["name"]: a for a in call(client, "getArtist", id=beta["id"])["artist"]["album"]}
    first = call(client, "getAlbum", id=albums["Newer Album"]["id"])["album"]
    single = call(client, "getAlbum", id=albums["Track 2"]["id"])["album"]
    again = call(client, "getAlbum", id=albums["Newer Album"]["id"])["album"]
    assert titles(first["song"]) == titles(again["song"]) == ["Track 1", "Track 2", "Track 3"] and again["songCount"] == 3
    assert titles(single["song"]) == ["Track 2"] and single["songCount"] == 1 and single["song"][0]["id"] == first["song"][1]["id"]
    assert [x["track"] for x in again["song"]] == [1, 2, 3] and single["song"][0]["track"] == 1  # each album's own numbering
    counts = {a["name"]: a["songCount"] for a in call(client, "getArtist", id=beta["id"])["artist"]["album"]}
    assert counts["Track 2"] == 1


def test_a_youtube_single_lists_the_librarys_own_copies_of_its_songs(client, ytm, monkeypatch):
    beta = next(a for i in call(client, "getArtists")["artists"]["index"] for a in i["artist"] if a["name"] == "Beta")
    monkeypatch.setattr(ytm, "artist", lambda name: {"name": "Beta", "description": None, "image": None, "songs": None, "releases": [
        {"browse_id": "MPREb_single", "title": "Two", "year": 2003, "type": "single", "cover": None}]}, raising=False)
    monkeypatch.setattr(ytm, "album", lambda browse_id: [
        song(item(v, t, artist="Beta", album="Two", album_id=browse_id, duration=2)) | {"track_no": n} for v, t, n in (("two-yt", "Two", 1), ("one-yt", "One", 2))])
    call(client, "getArtist", id=beta["id"])
    fetched(client, "select 1 from ytm_artist where artist_id = ?", beta["id"])
    listed = next(a for a in call(client, "getArtist", id=beta["id"])["artist"]["album"] if a["name"] == "Two")
    single = call(client, "getAlbum", id=listed["id"])["album"]
    assert single["name"] == "Two" and single["songCount"] == 2
    assert [(s["id"], s["track"]) for s in single["song"]] == [(song_id(client, "Two"), 1), (song_id(client, "One"), 2)]
    first = call(client, "getAlbum", id=single["song"][0]["albumId"])["album"]
    assert first["name"] == "First" and {"One", "Two"} <= set(titles(first["song"]))  # the files stay on their own album


def test_a_youtube_release_whose_songs_cant_be_fetched_still_shows_its_info(client, ytm, monkeypatch):
    beta = next(a for i in call(client, "getArtists")["artists"]["index"] for a in i["artist"] if a["name"] == "Beta")
    monkeypatch.setattr(ytm, "artist", lambda name: {"name": "Beta", "description": None, "image": None, "songs": None, "releases": [
        {"browse_id": "MPREb_single", "title": "A Single", "year": 2003, "type": "single", "cover": "https://img/single"}]}, raising=False)
    def unavailable(browse_id):
        raise OSError("YouTube Music is down")
    monkeypatch.setattr(ytm, "album", unavailable)
    call(client, "getArtist", id=beta["id"])
    fetched(client, "select 1 from ytm_artist where artist_id = ?", beta["id"])
    listed = next(a for a in call(client, "getArtist", id=beta["id"])["artist"]["album"] if a["name"] == "A Single")
    album = call(client, "getAlbum", id=listed["id"])["album"]
    assert (album["name"], album["artist"], album["year"], album["coverArt"]) == ("A Single", "Beta", 2003, listed["id"])
    assert album["songCount"] == 0 and not album.get("song")


def test_search_lists_youtube_artists_and_albums_after_the_librarys(client):
    found = call(client, "search3", query="gamma")["searchResult3"]
    assert [a["name"] for a in found["artist"]] == ["Gamma"] and [a["name"] for a in found["album"]] == ["Far Away"]
    call(client, "getAlbum", id=found["album"][0]["id"])
    fetched(client, "select 1 from album_track where album_id = ?", found["album"][0]["id"])
    album = call(client, "getAlbum", id=found["album"][0]["id"])["album"]
    assert titles(album["song"]) == ["Track 1", "Track 2", "Track 3", "Gamma Hit"]  # opening it fetches the rest
    assert call(client, "getArtist", id=found["artist"][0]["id"])["artist"]["album"][0]["name"] == "Far Away"


def test_search_for_artists_and_albums_alone_still_asks_youtube(client):
    found = call(client, "search3", query="gamma", songCount=0)["searchResult3"]
    assert [a["name"] for a in found["artist"]] == ["Gamma"] and [a["name"] for a in found["album"]] == ["Far Away"]
    assert not found.get("song")


def test_one_automatic_radio_per_user_even_when_two_plays_race(tmp_path):
    path = tmp_path / "race.db"
    db = connect(path)
    db.execute("drop index one_radio")  # a database from before the index, where a race made two
    for _ in range(2):
        db.execute("insert into playlist(name, owner, created, changed, radio) values ('Radio', 'admin', 0, 0, 2)")
    db.close()
    shutil.copy(path, tmp_path / "reopened.db")  # opened as a new server would
    db = connect(tmp_path / "reopened.db")
    assert [tuple(r) for r in db.execute("select id, radio from playlist order by id")] == [(1, 2), (2, 1)]  # the extra stays, as a plain radio
    # Both racing plays found no radio: the second one's isn't made.
    assert playlists.create(db, "admin", "Radio", LISTENING_RADIO) is None
    assert [tuple(r) for r in db.execute("select id, radio from playlist order by id")] == [(1, 2), (2, 1)]


def test_a_failing_radio_pass_leaves_the_radio_worker_running(api):
    done, passes = threading.Event(), []

    def connect():
        passes.append(1)
        if len(passes) == 1:
            raise sqlite3.OperationalError("database is locked")
        done.set()
        return api.connect()
    recommender = Recommender(connect, None, None, api.sources)
    worker = Worker(api.connect, [Job(recommend.JOB, recommender.top_up_pass, recommend.EVERY)], {})
    worker.start()
    try:
        while not passes:
            time.sleep(0.01)
        db = api.connect()
        while db.execute("select state from task where key = ?", (recommend.JOB,)).fetchone()[0] != "queued":
            time.sleep(0.01)
        recommender.wake(db)
        assert done.wait(10)
    finally:
        worker.stop()


class LastFmUser(FakeLastFm):
    """A Last.fm that knows the user's top and loved tracks."""

    def __init__(self):
        self.asked = []

    def user_tracks(self, user, loved, period):
        self.asked.append((user, loved, period))
        return [("The Alpha", "Song A"), ("Remote Band", "Tune")] if not loved else [("Beta", "Two")]


def similar(client, source=None, oasis="1", seed="One"):
    params = {"oasis": oasis} | ({"oasisSource": source} if source else {})
    return call(client, "getSimilarSongs2", id=song_id(client, seed), **params)


def link(api, **values):
    db = api.connect()
    for column, value in values.items():
        db.execute(f"update user set {column} = ? where name = 'admin'", (value,))


def test_a_request_names_its_source_and_gets_that_source_alone(client, ytm):
    answer = similar(client, "library")
    assert answer["similarSongs2"]["oasisSource"] == "library" and titles(answer["similarSongs2"]["song"]) == ["Two"] and ytm.radios == []
    from_youtube = titles(similar(client, "ytm")["similarSongs2"]["song"])
    assert ytm.radios == ["one-yt"] and from_youtube[0] == "Two" and "one-yt song 0" in from_youtube and "Song B" not in from_youtube
    assert set(titles(similar(client, "lastfm")["similarSongs2"]["song"])) == {"Song B", "Tune", "Two"}  # similar tracks and artists
    plain = similar(client, "library", oasis="0")["similarSongs2"]  # without the extension the parameter does nothing
    assert "oasisSource" not in plain and "one-yt song 0" in titles(plain["song"])
    assert similar(client, "spotify")["error"]["message"].startswith("oasisSource must be one of")


def test_a_source_that_finds_nothing_gives_nothing_rather_than_another(api, client):
    api.lastfm = None
    assert similar(client, "lastfm")["similarSongs2"]["song"] == []
    assert similar(client, "listenbrainz")["similarSongs2"]["song"] == []  # no ListenBrainz token linked


def test_listenbrainz_radio_resolves_like_lastfm_and_its_failures_give_nothing(api, client, ytm, monkeypatch):
    from oasis import recommend
    asked = []
    monkeypatch.setattr(recommend, "lb_radio", lambda token, artist: asked.append((token, artist)) or [("The Alpha", "Song B"), ("Remote Band", "Tune")])
    link(api, listenbrainz_token="lb-token")
    assert titles(similar(client, "listenbrainz")["similarSongs2"]["song"]) == ["Song B", "Tune"] and asked == [("lb-token", "Beta")]

    def broken(token, artist):
        raise OSError("HTTP 500")
    monkeypatch.setattr(recommend, "lb_radio", broken)
    assert titles(similar(client, "listenbrainz")["similarSongs2"]["song"]) == ["Song B", "Tune"]  # the answer is kept a while
    api.connect().execute("delete from answer")
    assert similar(client, "listenbrainz")["similarSongs2"]["song"] == []
    assert "one-yt song 0" in titles(similar(client)["similarSongs2"]["song"])  # the mix goes on without it


def test_oasis_radio_lists_what_the_user_can_choose(api, client):
    radio = call(client, "oasisRadio")["oasisRadio"]
    assert radio == {"defaultSource": "all", "station": [], "source": [{"id": "all", "name": "Everything mixed"}, {"id": "lastfm", "name": "Last.fm"},
                                                                        {"id": "ytm", "name": "YouTube Music"}, {"id": "library", "name": "Your library"}]}
    link(api, listenbrainz_token="t", lastfm_session="s", lastfm_name="me")
    radio = call(client, "oasisRadio")["oasisRadio"]
    assert [s["id"] for s in radio["source"]][-1] == "listenbrainz"
    assert radio["station"] == [{"id": "lastfm-top", "name": "Last.fm top tracks", "period": ["7day", "1month", "3month", "6month", "12month", "overall"],
                                 "defaultPeriod": "3month"}, {"id": "lastfm-loved", "name": "Last.fm loved tracks"}]


def test_the_dashboards_default_source_serves_requests_that_name_none(api, client, ytm):
    client.post("/login", data={"name": "admin", "password": "secret"})
    assert "Not available: ListenBrainz" in client.get("/").text
    client.post("/account/radio", data={"source": "listenbrainz"})  # not linked: not taken
    client.post("/account/radio", data={"source": "library"})
    assert call(client, "oasisRadio")["oasisRadio"]["defaultSource"] == "library"
    assert titles(call(client, "getSimilarSongs", id=song_id(client, "One"))["similarSongs"]["song"]) == ["Two"] and ytm.radios == []


def test_a_radio_started_with_a_source_keeps_it_and_fills_at_once(api, client, ytm):
    radio = call(client, "createPlaylist", oasis="1", name="Beta only", oasisSource="library", songId=song_id(client, "One"))["playlist"]
    assert radio["readonly"] is True and radio["oasisSource"] == "library" and titles(radio["entry"]) == ["One", "Two"] and ytm.radios == []
    assert "oasisSource" not in call(client, "getPlaylist", id=radio["id"])["playlist"]  # the extension's field
    call(client, "updatePlaylist", playlistId=radio["id"], name="Still a radio")
    db = api.connect()
    assert db.execute("select radio, radio_source from playlist where id = ?", (radio["id"],)).fetchone()[:] == (1, "library")
    assert call(client, "createPlaylist", oasis="1", name="x", oasisSource="listenbrainz")["error"]["message"].startswith("oasisSource listenbrainz isn't available")
    named = call(client, "createPlaylist", oasis="1", name="Radio from One", songId=song_id(client, "One"))["playlist"]
    assert named["oasisSource"] == "all" and titles(named["entry"]) == ["One"]  # by name, as before: filled in the background


def test_lastfm_stations_seed_from_the_users_top_or_loved_tracks(api, client):
    api.lastfm = lastfm = LastFmUser()
    assert call(client, "createPlaylist", oasis="1", oasisStation="lastfm-top")["error"]["message"].startswith("oasisStation lastfm-top isn't available")
    link(api, lastfm_session="s", lastfm_name="me")
    station = call(client, "createPlaylist", oasis="1", oasisStation="lastfm-top", oasisPeriod="1month", oasisSource="library")["playlist"]
    assert station["name"] == "Last.fm top tracks" and station["oasisStation"] == "lastfm-top" and station["oasisPeriod"] == "1month"
    got = titles(station["entry"])
    assert set(got) == {"Song A", "Song B", "Tune"} and got.index("Song B") == got.index("Song A") + 1  # each of the user's songs, then like ones
    assert lastfm.asked == [("me", False, "1month")] and len(got) == len(set(got))
    loved = call(client, "createPlaylist", oasis="1", oasisStation="lastfm-loved", name="Loved")["playlist"]
    assert loved["name"] == "Loved" and titles(loved["entry"])[0] == "Two" and "oasisPeriod" not in loved
    assert call(client, "createPlaylist", oasis="1", oasisStation="lastfm-top", oasisPeriod="week")["error"]["message"].startswith("oasisPeriod must be")


def test_a_slow_source_is_left_out_rather_than_waited_for(client, ytm, monkeypatch):
    from oasis import api as subsonic
    monkeypatch.setattr(subsonic, "SIMILAR_WAIT", 0.5)
    slow_radio = ytm.radio
    monkeypatch.setattr(ytm, "radio", lambda video_id, limit: time.sleep(3) or slow_radio(video_id, limit))
    start = time.monotonic()
    songs = titles(similar(client)["similarSongs2"]["song"])
    assert time.monotonic() - start < 2
    assert "Song B" in songs and "one-yt song 0" not in songs  # Last.fm and the library came; YouTube Music didn't


def test_a_slow_source_gives_the_songs_it_found_by_the_deadline(api, client, ytm, monkeypatch):
    import threading, time
    from oasis import recommend
    release, quick = threading.Event(), ytm.find

    def find(artist, title, duration=None):
        if title == "Slow":
            release.wait(5)
        return quick(artist, title, duration)
    monkeypatch.setattr(api.recommender.ytm, "find", find, raising=False)
    monkeypatch.setattr(recommend, "lb_radio", lambda token, artist: [("Remote Band", "Tune"), ("Remote Band", "Slow")])
    link(api, listenbrainz_token="lb-token")
    db = api.connect()
    seed = db.execute("select * from track where title = 'Song A'").fetchone()
    started = time.monotonic()
    ids = api.recommender.similar(db, seed, 10, accounts.get(db, "admin"), source="listenbrainz", wait=1.5)
    release.set()
    assert time.monotonic() - started < 1.5
    assert [db.execute("select title from track where id = ?", (i,)).fetchone()[0] for i in ids] == ["Tune"]


def test_a_worker_asks_the_other_services_and_the_api_answers_the_same(library, tmp_path):
    """search3's YouTube Music search, getAlbum's completion, getArtist's page, getArtistInfo2 and getSimilarSongs2 ask
    other services through a worker when one is alive, and answer as when the API asks them itself."""
    answers = []
    for through_worker in (False, True):
        with make_client(library, tmp_path / f"{through_worker}.db", FakeYtm(), turned_on=["ytm", "lastfm"]) as client:
            api = client.app.state.oasis
            api.lastfm = FakeLastFm()
            worker = Worker(api.connect, [], api.kinds())
            if through_worker:
                worker.start()
            try:
                found = call(client, "search3", query="gamma")["searchResult3"]
                call(client, "getAlbum", id=found["album"][0]["id"])
                fetched(client, "select 1 from album_track where album_id = ?", found["album"][0]["id"])
                album = call(client, "getAlbum", id=found["album"][0]["id"])["album"]
                artist = call(client, "getArtist", id=found["artist"][0]["id"])["artist"]
                beta = call(client, "search3", query="beta")["searchResult3"]["artist"][0]
                info = call(client, "getArtistInfo2", id=beta["id"])["artistInfo2"]
                similar = call(client, "getSimilarSongs2", id=song_id(client, "One"), count=5, oasisSource="ytm")["similarSongs2"]
            finally:
                worker.stop()
            answers.append((titles(found["song"]), titles(album["song"]), [a["name"] for a in artist["album"]], info["biography"],
                            sorted(a["name"] for a in info["similarArtist"]), titles(similar["song"])))
            kinds = {r[0] for r in api.connect().execute("select kind from task where worker = ? and state = 'done'", (worker.id,))}
            assert kinds == ({"youtube", "artist info", "similar"} if through_worker else set())
    assert answers[0] == answers[1] and answers[0][1] == ["Track 1", "Track 2", "Track 3", "Gamma Hit"]
