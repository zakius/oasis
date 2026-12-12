import mutagen
import pytest
from starlette.testclient import TestClient

from conftest import app_for, call, make_track
from oasis.config import Config
from oasis import accounts, musicbrainz
from oasis.enrich import Enrichment
from oasis.db import connect
from oasis.scan import scan
from oasis.tracks import make_id

RELEASE = {
    "id": "rel-1", "title": "Songs", "artist-credit": [{"name": "Various Artists", "artist": {"id": "va", "name": "Various Artists"}, "joinphrase": ""}],
    "label-info": [{"label": {"name": "Roswell Records"}}],
    "release-group": {"primary-type": "Album", "secondary-types": ["Compilation", "Soundtrack"], "first-release-date": "2017-09-15",
                      "genres": [{"name": "rock", "count": 3}, {"name": "hard rock", "count": 5}]},
    "relations": [{"type": "mix", "artist": {"id": "mixer", "name": "Darrell Thorp"}, "attributes": []}],
    "media": [{"tracks": [{
        "id": "track-1", "title": "Run",
        "artist-credit": [{"name": "Gura", "artist": {"id": "gura", "name": "Gawr Gura", "type": "Character"}, "joinphrase": " feat. "},
                          {"name": "Calli", "artist": {"id": "calli", "name": "Mori Calliope", "type": "Character"}, "joinphrase": ""}],
        "recording": {"id": "rec-1", "isrcs": ["USRW31700013"], "relations": [
            {"type": "instrument", "attributes": ["guitar"], "artist": {"id": "dave", "name": "Dave Grohl"}},
            {"type": "vocal", "attributes": ["lead vocals"], "artist": {"id": "dave", "name": "Dave Grohl"}},
            {"type": "producer", "attributes": [], "artist": {"id": "greg", "name": "Greg Kurstin"}, "target-credit": "G. Kurstin"},
            {"type": "performance", "work": {"title": "Run", "relations": [
                {"type": "writer", "artist": {"id": "dave", "name": "Dave Grohl"}},
                {"type": "composer", "artist": {"id": "taylor", "name": "Taylor Hawkins"}}]}}]}}]}],
}


@pytest.fixture(autouse=True)
def musicbrainz_knows(monkeypatch):
    """MusicBrainz has RELEASE under any id, and no artists."""
    monkeypatch.setattr(musicbrainz, "release_credits", lambda mbid: RELEASE)
    monkeypatch.setattr(musicbrainz, "artist", lambda mbid, db=None: {}[mbid])


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "music"
    make_track(root / "Songs/01.flac", title="Run", artist="Gura feat. Calli", albumartist="Various Artists", album="Songs",
               musicbrainz_albumid="rel-1", musicbrainz_releasetrackid="track-1", composer="Someone Already Tagged")
    make_track(root / "Other/01.flac", title="Plain", artist="Solo", album="Other", composer="Tag Composer", lyricist="Tag Lyricist")
    return root


@pytest.fixture
def client(library, tmp_path):
    config = Config(library=[library], users={"admin": "secret"}, database=tmp_path / "oasis.db")
    scan(connect(config.database), config.library)
    with TestClient(app_for(config, services={})) as c:
        yield c


def fill(client):
    credits = Enrichment(client.app.state.oasis.connect)
    assert credits.step()
    while credits.step():
        pass


def song_named(client, title):
    return next(s for s in call(client, "search3", query=title)["searchResult3"]["song"] if s["title"] == title)


def test_musicbrainz_credits_reach_clients_and_fill_the_files_tags(client, library):
    fill(client)
    s = song_named(client, "Run")
    assert s["displayArtist"] == "Gura feat. Calli"  # characters stay credited as such
    assert s["artists"] == [{"id": make_id("ar-", "Gawr Gura"), "name": "Gura"}, {"id": make_id("ar-", "Mori Calliope"), "name": "Calli"}]
    assert {(c["role"], c.get("subRole"), c["artist"]["name"]) for c in s["contributors"]} == {
        ("performer", "guitar", "Dave Grohl"), ("performer", "lead vocals", "Dave Grohl"), ("producer", None, "G. Kurstin"),
        ("writer", None, "Dave Grohl"), ("composer", None, "Taylor Hawkins"), ("mixer", None, "Darrell Thorp")}
    assert s["displayComposer"] == "Taylor Hawkins" and s["isrc"] == ["USRW31700013"] and s["musicBrainzId"] == "rec-1"
    assert [g["name"] for g in s["genres"]] == ["hard rock", "rock"]

    a = call(client, "getAlbum", id=s["albumId"])["album"]
    assert a["isCompilation"] and a["releaseTypes"] == ["Album", "Compilation", "Soundtrack"]
    assert a["recordLabels"] == [{"name": "Roswell Records"}] and a["originalReleaseDate"] == {"year": 2017, "month": 9, "day": 15}

    tags = mutagen.File(library / "Songs/01.flac").tags
    assert tags["COMPOSER"] == ["Someone Already Tagged"]  # what the file had stays
    assert tags["PERFORMER"] == ["Dave Grohl (guitar)", "Dave Grohl (lead vocals)"] and tags["WRITER"] == ["Dave Grohl"]
    assert tags["ARTISTS"] == ["Gura", "Calli"] and tags["LABEL"] == ["Roswell Records"] and tags["ISRC"] == ["USRW31700013"]


def test_a_member_only_credited_on_songs_has_an_artist_page(client):
    fill(client)
    page = call(client, "getArtist", id=make_id("ar-", "Dave Grohl"))["artist"]
    assert page["name"] == "Dave Grohl" and [a["name"] for a in page["album"]] == ["Songs"]


def test_song_details_follow_other_connections_and_keep_users_and_spellings_separate(client):
    fill(client)
    db = client.app.state.oasis.connect()
    id = song_named(client, "Run")["id"]
    db.execute("update track set isrc = 'NEW' where id = ?", (id,))
    assert song_named(client, "Run")["isrc"] == ["NEW"]
    db.execute("update credit set name = 'Singer' where track_id = ? and name = 'Gura'", (id,))
    assert song_named(client, "Run")["artists"][0]["name"] == "Singer"
    db.execute("insert into spelling values ('Singer', 'SINGER')")
    assert song_named(client, "Run")["artists"][0]["name"] == "SINGER"
    db.execute("delete from spelling")
    assert song_named(client, "Run")["artists"][0]["name"] == "Singer"

    accounts.create(db, "bob", "pw")
    accounts.add_app(db, "bob", "tests", "other")
    db.execute("insert into stat(user, id, play_count) values ('admin', ?, 7)", (id,))
    assert call(client, "getSong", id=id)["song"]["playCount"] == 7
    assert call(client, "getSong", id=id, u="bob", p="other")["song"]["playCount"] == 0


def test_credits_survive_rescans_and_files_without_musicbrainz_use_their_tags(client, library):
    fill(client)
    scan(client.app.state.oasis.connect(), [library])  # writing the tags changed the file
    assert any(c["role"] == "producer" for c in song_named(client, "Run")["contributors"])
    plain = song_named(client, "Plain")
    assert plain["displayComposer"] == "Tag Composer"
    assert {(c["role"], c["artist"]["name"]) for c in plain["contributors"]} == {("composer", "Tag Composer"), ("lyricist", "Tag Lyricist")}


def test_one_performance_entered_twice_in_musicbrainz_shares_its_credits_but_not_its_artist_credit(client, library, monkeypatch):
    other_release = {**RELEASE, "id": "rel-2", "label-info": [], "media": [{"tracks": [{
        "id": "track-2", "title": "Run", "artist-credit": [{"name": "Gawr Gura", "artist": {"id": "gura", "name": "Gawr Gura"}, "joinphrase": ""}],
        "recording": {"id": "rec-2", "relations": [{"type": "instrument", "attributes": ["bass"], "artist": {"id": "nate", "name": "Nate Mendel"}}]}}]}]}
    make_track(library / "Single/01.flac", title="Run", artist="Gawr Gura", album="Single",
               musicbrainz_albumid="rel-2", musicbrainz_releasetrackid="track-2")
    db = client.app.state.oasis.connect()
    scan(db, [library])
    first, second = str(library / "Songs/01.flac"), str(library / "Single/01.flac")
    db.execute("insert into audio_pair values (?, ?, 0, 0, 1)", tuple(sorted((first, second))))  # dedupe found one stream
    releases = {"rel-1": RELEASE, "rel-2": other_release}
    monkeypatch.setattr(musicbrainz, "release_credits", releases.__getitem__)
    credits = Enrichment(client.app.state.oasis.connect)
    while credits.step():
        pass

    run = next(s for s in call(client, "search3", query="Run")["searchResult3"]["song"] if s["album"] == "Songs")
    single = next(s for s in call(client, "search3", query="Run")["searchResult3"]["song"] if s["album"] == "Single")
    assert ("performer", "bass", "Nate Mendel") in {(c["role"], c.get("subRole"), c["artist"]["name"]) for c in run["contributors"]}
    assert ("performer", "guitar", "Dave Grohl") in {(c["role"], c.get("subRole"), c["artist"]["name"]) for c in single["contributors"]}
    assert run["displayArtist"] == "Gura feat. Calli" and single["displayArtist"] == "Gawr Gura"  # as each release prints it
    assert "Nate Mendel (bass)" in mutagen.File(first).tags["PERFORMER"]  # filled first, extended when the other came
    assert "Dave Grohl (guitar)" in mutagen.File(second).tags["PERFORMER"]
    assert mutagen.File(first).tags["COMPOSER"] == ["Someone Already Tagged"]
    db.execute("delete from audio_pair")
    assert "Nate Mendel" not in {c["artist"]["name"] for c in call(client, "getSong", id=run["id"])["song"]["contributors"]}


def test_a_tagged_performer_and_the_same_audios_musicbrainz_performer_of_that_name_list_once(client, library):
    make_track(library / "Tagged/01.flac", title="Run", artist="Gura", album="Tagged", performer="Dave Grohl (guitar)")
    db = client.app.state.oasis.connect()
    scan(db, [library])
    pair = sorted((str(library / "Songs/01.flac"), str(library / "Tagged/01.flac")))
    db.execute("insert into audio_pair values (?, ?, 0, 0, 1)", tuple(pair))
    fill(client)
    tagged = next(s for s in call(client, "search3", query="Run")["searchResult3"]["song"] if s["album"] == "Tagged")
    found = [(c["role"], c.get("subRole"), c["artist"]["name"]) for c in tagged["contributors"]]
    assert found.count(("performer", "guitar", "Dave Grohl")) == 1 and ("performer", "lead vocals", "Dave Grohl") in found


def test_a_releases_credits_are_written_at_once_and_its_tags_after(client, tmp_path, monkeypatch):
    from oasis import credits, db as database
    other, seen, begun = connect(tmp_path / "oasis.db"), [], []
    write_tags = credits.write_tags

    def watched(path, fields, found):
        # another connection sees every credit when the files are written: the transaction is over
        seen.append(other.execute("select count(*) from credit where source = 'musicbrainz'").fetchone()[0])
        return write_tags(path, fields, found)
    monkeypatch.setattr(credits, "write_tags", watched)
    transaction = database.transaction
    monkeypatch.setattr(credits, "transaction", lambda db: begun.append(1) or transaction(db))
    db = connect(tmp_path / "oasis.db")
    assert credits.step(db)
    assert seen == [9] and len(begun) == 2  # the credits, then the files' records after their tags were written
