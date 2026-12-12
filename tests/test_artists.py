import pytest
from starlette.testclient import TestClient

from conftest import app_for, call, make_track
from oasis import artists
from oasis.config import Config
from oasis import musicbrainz, releases
from oasis.enrich import Enrichment
from oasis.db import connect
from oasis.scan import scan
from oasis.tracks import make_id, remember


def release(id, artist, mbid, engineer_id):
    return {"id": id, "title": id, "artist-credit": [{"name": artist, "artist": {"id": mbid, "name": artist}, "joinphrase": ""}],
            "media": [{"tracks": [{"id": f"{id}-t", "title": "Song", "recording": {"id": f"{id}-r", "relations": [
                {"type": "recording", "attributes": [], "artist": {"id": engineer_id, "name": "John Bender"}}]}}]}]}


RELEASES = {"rel-k": release("rel-k", "米津玄師", "kenshi", "jb-1"), "rel-b": release("rel-b", "Band", "band", "jb-2"),
            "rel-h": release("rel-h", "ハチ", "hachi", "jb-1")}
ARTISTS = {
    "kenshi": {"id": "kenshi", "name": "米津玄師", "type": "Person",
               "aliases": [{"name": "Kenshi Yonezu", "type": "Artist name"}, {"name": "켄시 요네즈", "type": "Search hint"}],
               "relations": [{"type": "is person", "artist": {"id": "hachi", "name": "ハチ"}}]},
    "band": {"id": "band", "name": "Band", "type": "Group", "relations": [
        {"type": "member of band", "artist": {"id": "jb-2", "name": "John Bender"}},
        {"type": "tribute", "artist": {"id": "tribute", "name": "Band Tribute"}}]},
}


@pytest.fixture(autouse=True)
def musicbrainz_knows(monkeypatch):
    monkeypatch.setattr(musicbrainz, "release_credits", RELEASES.__getitem__)
    monkeypatch.setattr(musicbrainz, "artist", lambda mbid, db=None: ARTISTS[mbid])


def client_for(tmp_path, **settings):
    root = tmp_path / "music"
    for folder, artist, mbid, rel in (("Kenshi", "米津玄師", "kenshi", "rel-k"), ("Band", "Band", "band", "rel-b"), ("Hachi", "ハチ", "hachi", "rel-h")):
        make_track(root / folder / "01.flac", title="Song", artist=artist, albumartist=artist, album=folder,
                   musicbrainz_albumartistid=mbid, musicbrainz_albumid=rel, musicbrainz_releasetrackid=f"{rel}-t")
    for album, artist in (("Myth", "Mori Calliope"), ("Dice", "DEMONDICE"), ("One", "Beta"), ("Two", "Beta Band")):
        make_track(root / album / "01.flac", title=album, artist=artist, album=album)
    config = Config(library=[root], users={"admin": "secret"}, database=tmp_path / "oasis.db", artists=settings)
    db = connect(config.database)
    scan(db, config.library)
    # Seen before MusicBrainz said whose name it is: a starred stream under the English spelling.
    remember(db, {"id": "yt-v1", "source": "ytm", "ref": "v1", "title": "Lemon", "artist": "Kenshi Yonezu", "album_artist": "Kenshi Yonezu",
                  "album": "Lemon", "artist_id": make_id("ar-", "Kenshi Yonezu"), "album_id": make_id("al-", "Kenshi Yonezu", "Lemon"), "duration": 250})
    db.execute("insert into stat(user, id, starred) values ('admin', ?, 1)", (make_id("ar-", "Kenshi Yonezu"),))
    return TestClient(app_for(config, services={}))


def fill(client):
    credits = Enrichment(client.app.state.oasis.connect)
    while credits.step():
        pass


def test_one_musicbrainz_artist_is_one_page_and_namesakes_are_two(tmp_path):
    with client_for(tmp_path) as client:
        fill(client)
        kenshi = make_id("ar-", "米津玄師")
        page = call(client, "getArtist", id=make_id("ar-", "Kenshi Yonezu"))["artist"]  # an id a client kept from before
        assert page["id"] == kenshi and page["starred"]
        stream = call(client, "getSong", id="yt-v1")["song"]
        assert stream["artistId"] == kenshi
        later = {"id": "yt-v2", "source": "ytm", "ref": "v2", "title": "Uma to Shika", "artist": "Kenshi Yonezu", "album_artist": "Kenshi Yonezu",
                 "album": "x", "artist_id": make_id("ar-", "Kenshi Yonezu"), "album_id": make_id("al-", "Kenshi Yonezu", "x"), "duration": 250}
        db = client.app.state.oasis.connect()
        remember(db, later)
        assert call(client, "getSong", id="yt-v2")["song"]["artistId"] == kenshi
        hint = make_id("ar-", "켄시 요네즈")
        assert call(client, "getArtist", id=hint)["status"] == "failed"  # search hints aren't names it goes by

        engineers = {}
        for album in ("Kenshi", "Band"):
            id = db.execute("select id from track where album = ?", (album,)).fetchone()[0]
            engineer = next(c for c in call(client, "getSong", id=id)["song"]["contributors"] if c["role"] == "engineer")
            engineers[album] = engineer["artist"]["id"]
        assert engineers["Kenshi"] != engineers["Band"]  # two people called John Bender
        assert [a["name"] for a in call(client, "getArtist", id=engineers["Band"])["artist"]["album"]] == ["Band"]


def test_personas_related_artists_and_members_come_first_among_similar_artists(tmp_path):
    with client_for(tmp_path, related=[["Mori Calliope", "DEMONDICE"]]) as client:
        fill(client)
        similar = call(client, "getArtistInfo2", id=make_id("ar-", "米津玄師"), oasis="1")["artistInfo2"]["similarArtist"]
        assert [(a["name"], a["oasisLink"]) for a in similar] == [("ハチ", "persona")]
        similar = call(client, "getArtistInfo2", id=make_id("ar-", "DEMONDICE"), oasis="1")["artistInfo2"]["similarArtist"]
        assert [(a["name"], a["oasisLink"]) for a in similar] == [("Mori Calliope", "related")]
        band = call(client, "getArtistInfo2", id=make_id("ar-", "Band"), oasis="1")["artistInfo2"]["similarArtist"]
        assert [(a["name"], a["oasisLink"]) for a in band] == [("John Bender", "member")]  # tributes aren't links
        member = client.app.state.oasis.connect().execute("select artist_id from mb_artist where mbid = 'jb-2'").fetchone()[0]
        assert [(a["name"], a["oasisLink"]) for a in call(client, "getArtistInfo2", id=member, oasis="1")["artistInfo2"]["similarArtist"]] == [("Band", "member")]
        radio = call(client, "getSimilarSongs2", id=make_id("ar-", "Mori Calliope"))["similarSongs2"]["song"]
        assert "DEMONDICE" in [s["artist"] for s in radio]


def test_the_users_merges_and_splits_win(tmp_path):
    with client_for(tmp_path, merge=[["Beta", "Beta Band"]], separate=["Kenshi Yonezu"]) as client:
        fill(client)
        page = call(client, "getArtist", id=make_id("ar-", "Beta"))["artist"]
        assert [a["name"] for a in page["album"]] == ["One", "Two"]
        assert call(client, "getArtist", id=make_id("ar-", "Kenshi Yonezu"))["artist"]["id"] == make_id("ar-", "Kenshi Yonezu")


def test_artist_settings_on_the_dashboard_apply_at_once_and_can_be_taken_back(tmp_path, monkeypatch):
    monkeypatch.setattr(musicbrainz, "search_artist", lambda name: [])
    with client_for(tmp_path, related=[["Gawr Gura", "Senzawa"]]) as client:
        client.post("/login", data={"name": "admin", "password": "secret"})
        page = client.get("/admin/artists").text
        assert "<b>Gawr Gura</b></td><td>Senzawa" in page and "from oasis.toml" in page
        added = client.post("/admin/artists/related", data={"artist": "Mori Calliope", "other": "DEMONDICE"}).text
        assert "Mori Calliope and DEMONDICE are related now" in added
        similar = call(client, "getArtistInfo2", id=make_id("ar-", "DEMONDICE"), oasis="1")["artistInfo2"]["similarArtist"]
        assert [(a["name"], a["oasisLink"]) for a in similar] == [("Mori Calliope", "related")]
        client.post("/admin/artists/related/remove", data={"artist": "DEMONDICE", "other": "Mori Calliope"})  # either way round
        assert "similarArtist" not in call(client, "getArtistInfo2", id=make_id("ar-", "DEMONDICE"), oasis="1")["artistInfo2"]

        added = client.post("/admin/artists/names", data={"artist": "Beta", "name": "Beta Band"}).text
        assert "Beta Band is Beta now" in added and "<td>Beta Band" in added
        assert len(call(client, "getArtist", id=make_id("ar-", "Beta"))["artist"]["album"]) == 2
        client.post("/admin/artists/names/remove", data={"name": "Beta Band"})
        assert [a["name"] for a in call(client, "getArtist", id=make_id("ar-", "Beta"))["artist"]["album"]] == ["One"]
        assert [a["name"] for a in call(client, "getArtist", id=make_id("ar-", "Beta Band"))["artist"]["album"]] == ["Two"]
        assert "Saved" in client.post("/admin/artists", data={"separate": "Kenshi Yonezu"}).text
        assert "<span>artists</span>" in client.get("/").text and "Downloading" in client.get("/").text


def test_looking_an_artist_up_shows_what_musicbrainz_has_locked_beside_the_users_own_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(musicbrainz, "search_artist", lambda name: ["kenshi"] if name == "Kenshi Yonezu" else [])
    with client_for(tmp_path) as client:
        fill(client)
        client.post("/login", data={"name": "admin", "password": "secret"})
        page = client.get("/admin/artists", params={"look": "Kenshi Yonezu"}).text  # by an alias: MusicBrainz finds whose
        assert "<h2>米津玄師</h2>" in page and "Person" in page
        assert "<b>Kenshi Yonezu</b></td><td><div class=\"muted\">Artist name</div>" in page
        assert "Search hint · oasis doesn&#x27;t use it" in page  # 켄시 요네즈
        assert "<b>ハチ</b></td><td><div class=\"muted\">is person</div>" in page
        assert page.count('<span class="muted">from MusicBrainz</span>') == 4 and "Remove" not in page  # its name, two aliases, ハチ: all locked

        known = client.post("/admin/artists/related", data={"artist": "米津玄師", "other": "ハチ", "look": "Kenshi Yonezu"})
        assert "MusicBrainz already links 米津玄師 and ハチ (is person)" in known.text
        added = client.post("/admin/artists/names", data={"artist": "米津玄師", "name": "켄시 요네즈", "look": "Kenshi Yonezu"})
        assert "look=Kenshi%20Yonezu" in str(added.url) and "<h2>米津玄師</h2>" in added.text
        assert "<b>켄시 요네즈</b></td><td><div class=\"muted\">Yours, another name of 米津玄師</div>" in added.text
        client.post("/admin/artists/related", data={"artist": "米津玄師", "other": "Mori Calliope"})
        assert "<b>Mori Calliope</b></td><td><div class=\"muted\">Yours</div>" in client.get("/admin/artists", params={"look": "米津玄師"}).text
        assert "MusicBrainz knows no artist called Nobody" in client.get("/admin/artists", params={"look": "Nobody"}).text


def test_names_musicbrainz_or_spelling_already_join_are_not_added(tmp_path, monkeypatch):
    monkeypatch.setattr(musicbrainz, "search_artist", lambda name: [])
    with client_for(tmp_path, merge=[["Beta", "Beta Band"]]) as client:
        fill(client)
        client.post("/login", data={"name": "admin", "password": "secret"})
        known = client.post("/admin/artists/names", data={"artist": "米津玄師", "name": "Kenshi Yonezu"}).text
        assert "MusicBrainz already lists both as names of 米津玄師" in known
        spelled = client.post("/admin/artists/names", data={"artist": "Agnieszka Chylińska", "name": "Agnieszka Chylinska"}).text
        assert "Only case, accents or punctuation differ" in spelled
        hint = client.post("/admin/artists/names", data={"artist": "米津玄師", "name": "켄시 요네즈"}).text  # a search hint isn't a name it goes by
        assert "켄시 요네즈 is 米津玄師 now" in hint and "from oasis.toml" in hint  # Beta Band, which only oasis.toml can take back
        db = client.app.state.oasis.connect()
        assert [tuple(r) for r in db.execute("select name, artist, source from same_artist order by name")] == [
            ("Beta Band", "Beta", "config"), ("켄시 요네즈", "米津玄師", "dashboard")]
        client.post("/admin/artists/names/remove", data={"name": "Beta Band"})
        assert db.execute("select count(*) from same_artist").fetchone()[0] == 2


def test_an_artists_other_names_come_with_any_of_its_names_and_search_its_albums_again(tmp_path):
    db = connect(tmp_path / "oasis.db")
    artists.from_config(db, {"merge": [["Stachursky", "Stachurski", "Jacek Stachursky"]]})
    assert artists.declared(db, ["stachurski"]) == ["Stachursky", "Stachurski", "Jacek Stachursky"]
    assert artists.declared(db, ["Someone"]) == []
    assert releases.aliases(db, "Stachurski", None, []) == ["Stachurski", "Stachursky", "Jacek Stachursky"]

    db.execute("insert into want_album(rg, artist_mbid, artist, title, reason, state, next_search) values "
               "('g-1', 'mb-1', 'Agnieszka Chylińska', 'Album', 'followed', 'missing', 9e9)")
    artists.add_name(db, "Agnieszka Chylinska", "Chylińska")
    assert db.execute("select next_search from want_album").fetchone()[0] == 0


def stream(id, artist, title, guest=""):
    return {"id": f"yt-{id}", "source": "ytm", "ref": id, "title": title, "artist": artist + guest, "album_artist": artist, "album": title,
            "artist_id": make_id("ar-", artist), "album_id": make_id("al-", artist, title), "duration": 200, "library": 1}


def spelled_client(tmp_path, streams):
    config = Config(library=[tmp_path / "music"], users={"admin": "secret"}, database=tmp_path / "oasis.db")
    client = TestClient(app_for(config, services={}))
    db = connect(config.database)
    for s in streams:
        remember(db, s)
    return db, client


def test_remembering_the_same_stream_keeps_cached_song_details(tmp_path):
    db = connect(tmp_path / "oasis.db")
    track = stream("a1", "Artist", "Song")
    remember(db, track)
    before = db.execute("select revision from song_revision").fetchone()[0]
    remember(db, track)
    assert db.execute("select revision from song_revision").fetchone()[0] == before
    remember(db, {**track, "album_by": "Guest"})
    assert db.execute("select revision from song_revision").fetchone()[0] == before + 1


def test_spellings_of_one_name_are_one_artist_under_the_accented_one_on_a_tie(tmp_path):
    plain, accented = "Agnieszka Chylinska", "Agnieszka Chylińska"
    db, client = spelled_client(tmp_path, [stream("a1", accented, "Zero"), stream("a2", accented, "Hand"),
                                           stream("p1", plain, "Kiedy"), stream("p2", plain, "Duet", ", Guest")])
    db.execute("insert into stat(user, id, starred) values ('admin', ?, 1)", (make_id("ar-", plain),))
    with client:
        artists.unify(db)
        index = call(client, "getArtists")["artists"]["index"]
        found = [a for i in index for a in i["artist"]]
        assert [(a["id"], a["name"]) for a in found] == [(make_id("ar-", accented), accented)]
        old = call(client, "getArtist", id=make_id("ar-", plain))["artist"]  # an id a client kept from before
        assert old["id"] == make_id("ar-", accented) and old["starred"] and old["name"] == accented
        songs = {s["id"]: s for s in call(client, "search3", query="Chylinska")["searchResult3"].get("song", [])}
        assert {s["artist"] for s in songs.values()} == {accented, f"{accented}, Guest"}
        assert {s["artistId"] for s in songs.values()} == {make_id("ar-", accented)}
        # A new spelling from YouTube Music joins the artist as it arrives.
        assert remember(db, stream("p3", "AGNIESZKA CHYLINSKA", "Nowa")) == "yt-p3"
        assert call(client, "getSong", id="yt-p3")["song"]["artistId"] == make_id("ar-", accented)


def test_youtubes_stylization_loses_to_the_spelling_on_more_tracks_and_musicbrainz_names_the_artist(tmp_path):
    db, client = spelled_client(tmp_path, [stream("y1", "Jaÿ‐Z", "Run This Town"), stream("j1", "Jay‐Z", "Izzo"),
                                           stream("j2", "Jay‐Z", "Encore"), stream("u1", "JAY‐Z", "99 Problems")])
    jay = make_id("ar-", "Jaÿ‐Z")  # the spelling seen first gave the artist its id, and it keeps it
    with client:
        artists.unify(db)
        assert [(a["id"], a["name"]) for i in call(client, "getArtists")["artists"]["index"] for a in i["artist"]] == [(jay, "Jay‐Z")]
        assert {(s["artistId"], s["artist"]) for s in (call(client, "getSong", id=f"yt-{v}")["song"] for v in ("y1", "u1"))} == {(jay, "Jay‐Z")}
        db.execute("insert into mb_artist(mbid, artist_id, name) values ('jayz', ?, 'JAŸ-Z')", (jay,))  # MusicBrainz's name for him
        artists.unify(db)
        assert [(a["id"], a["name"]) for i in call(client, "getArtists")["artists"]["index"] for a in i["artist"]] == [(jay, "JAŸ-Z")]
        assert call(client, "getSong", id="yt-y1")["song"]["artist"] == "JAŸ-Z"
