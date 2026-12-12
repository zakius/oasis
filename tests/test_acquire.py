import email.message
import io
import json
import shutil
import threading
import time
import urllib.error
import urllib.parse

import pytest

from conftest import FakeTorBox, call, make_client, sign_in, tb
from oasis import accounts, acquire, api, cover, musicbrainz, prowlarr, remove
from oasis.acquire import Acquire, artist_names
from oasis.config import Acquisition, Prowlarr as ProwlarrSettings, TorBox as TorBoxSettings
from oasis.db import connect
from oasis.download import Downloads
from oasis.wants import Outcome


def group(id, title, kind="Album", date="2001", secondary=(), artist=("mb-beta", "Beta")):
    return {"id": id, "title": title, "primary-type": kind, "secondary-types": list(secondary), "first-release-date": date,
            "artist-credit": [{"name": artist[1], "artist": {"id": artist[0], "name": artist[1]}}]}


class MusicBrainz:
    """Answers acquire's requests like MusicBrainz: catalogues by artist, editions' songs by release group (None: no
    official edition), searches by query."""

    def __init__(self):
        self.catalogues, self.songs, self.artists, self.found, self.releases, self.asked, self.info = {}, {}, [], [], {}, [], {}
        self.pseudo = {}  # artist -> its pseudo-releases

    def __call__(self, url, db=None, keep=0, *, priority_until=0):
        self.asked.append(url)
        path, query = url.removeprefix(musicbrainz.MB).split("?", 1)
        q = dict(urllib.parse.parse_qsl(query))
        if path == "release-group" and "artist" in q:
            groups = self.catalogues.get(q["artist"], [])
            return {"release-groups": groups[int(q["offset"]):][:100], "release-group-count": len(groups)}
        if path == "release" and "artist" in q:
            found = self.pseudo.get(q["artist"], [])
            return {"releases": found[int(q["offset"]):][:100], "release-count": len(found)}
        if path == "release":
            songs = self.songs.get(q["release-group"])
            video = {"format": "DVD-Video", "tracks": [{"title": "Live"}]}  # the smallest edition, but not the album
            return {"releases": [] if songs is None else [{"media": [{"tracks": [{"title": s} for s in songs]}]}, {"media": [video]},
                                                          {"media": [{"tracks": [{"title": s} for s in songs + ["Bonus"]]}] * 2 + [video]}]}
        if path.startswith("release-group/"):
            return next(g for gs in self.catalogues.values() for g in gs if g["id"] == path.split("/")[1])
        if path.startswith("release/"):
            return {"release-group": {"id": self.releases[path.split("/")[1]]}}
        if path == "artist":
            return {"artists": self.artists}
        if path == "release-group":
            return {"release-groups": self.found}
        if path.startswith("artist/"):  # aliases, for the search
            return self.info.get(path.split("/")[1], {"name": "Beta", "aliases": []})
        raise AssertionError(url)


class FakeDownloads:
    def __init__(self):
        self.active, self.found, self.result, self.free = set(), [], Outcome.NOTHING_SENT, True
        self.bundled = []  # what bundle answers, in turn; then result

    def groups(self, db):
        return set(self.active)

    def room(self):
        return self.free

    def find(self, db, want, group):
        self.found.append(group)
        self.wants = getattr(self, "wants", []) + [want]
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def bundle(self, db, want, groups, wanted):
        self.found.append(("bundle", want["artist"], sorted(wanted)))
        self.groups_seen = [g["id"] for g in groups]
        return self.bundled.pop(0) if self.bundled else self.result


@pytest.fixture
def mb(monkeypatch):
    fake = MusicBrainz()
    monkeypatch.setattr(musicbrainz, "get", fake)
    return fake


@pytest.fixture
def client(library, tmp_path, mb):
    with make_client(library, tmp_path / "oasis.db") as c:
        c.app.state.oasis.acquire = Acquire(c.app.state.oasis.connect, FakeDownloads(), Acquisition(bundles=False))
        yield c


def sync(client):
    client.app.state.oasis.acquire.reconcile()


def artist_id(client, name):
    return next(a for i in call(client, "getArtists")["artists"]["index"] for a in i["artist"] if a["name"] == name)["id"]


def album_of(client, title):
    return next(a for a in call(client, "getAlbumList2", type="alphabeticalByName", size=50)["albumList2"]["album"] if a["name"] == title)


def wants(client) -> dict:
    db = client.app.state.oasis.connect()
    return {r["title"]: (r["state"], r["reason"], r["error"]) for r in db.execute("select * from want_album")}


def follow_beta(client, mb):
    db = client.app.state.oasis.connect()
    db.execute("update track set mb_release_group = 'g-first' where album = 'First'")
    db.execute("insert into mb_artist(mbid, artist_id, name) values ('mb-beta', ?, 'Beta')", (artist_id(client, "Beta"),))
    mb.catalogues["mb-beta"] = [
        group("g-first", "First", date="2001"), group("g-second", "Second", date="2003"),
        group("g-hits", "Greatest Hits", date="2005"), group("g-again", "Again", date="2006"),
        group("g-live", "Live at Home", date="2007", secondary=["Live"]), group("g-ost", "Film", date="2008", secondary=["Soundtrack"]),
        group("g-one", "One", "Single", "2001"), group("g-new", "New Song", "Single", "2009"), group("g-ep", "Promo", "EP", "2010"),
        group("g-deluxe", "Second (Deluxe)", date="2011")]
    mb.songs.update({"g-first": ["One", "Two"], "g-second": ["Three", "Four", "Five"], "g-hits": ["New"], "g-again": ["One", "Three", "Four", "Six"],
                     "g-ost": ["Theme"], "g-one": ["One (Radio Edit)"], "g-new": ["New", "One - Live"], "g-ep": None, "g-deluxe": ["Three"]})
    call(client, "star", artistId=artist_id(client, "Beta"))
    sync(client)


def test_a_followed_artists_catalogue_leaves_out_repackages_and_singles_with_nothing_new(client, mb, caplog):
    caplog.set_level("INFO", "oasis.acquire")
    follow_beta(client, mb)
    # Left out, so not wanted at all: Greatest Hits and Second (Deluxe) (repackages), Again (3 of 4 songs on earlier
    # releases), One (its songs are on the albums), Promo (no official release); live albums aren't in the catalogue.
    assert wants(client) == {
        "First": ("have", "followed", None),  # its 2 tracks are here, as many as the smallest edition has
        "Second": ("missing", "followed", None), "Film": ("missing", "followed", "searched, no release found yet"),  # newest first
        "New Song": ("missing", "followed", None)}  # a song on no album or EP kept
    assert "5 left out (2 a repackage, 1 its songs are on the artist's albums, 1 most of its songs are on earlier releases, 1 no official release)" in caplog.text
    db = client.app.state.oasis.connect()
    assert db.execute("select tracks, discs from mb_group where rg = 'g-second'").fetchone()[:] == (3, 2)
    assert db.execute("select state, catalogued is not null from want_item where kind = 'artist'").fetchone()[:] == ("followed", 1)

    db.execute("update track set mb_release_group = 'g-hits' where album = 'Second'")  # a repackage with files isn't left out
    mb.catalogues["mb-beta"] = mb.catalogues["mb-beta"][1:]  # nor is what the catalogue lost kept
    db.execute("update want_item set catalogued = 0")
    sync(client)
    assert wants(client)["Greatest Hits"] == ("have", "followed", None) and "First" not in wants(client)


def test_have_counts_library_tracks_and_maps_files_tagged_without_their_release_group(client, mb):
    follow_beta(client, mb)
    db = client.app.state.oasis.connect()
    db.execute("update track set mb_release_group = null, mb_release = 'r-first' where album = 'First'")
    db.execute("update track set mb_release_group = 'g-second', mb_track = 'same' where album = 'Second'")  # 2 files of one track
    mb.releases["r-first"] = "g-first"
    sync(client)
    assert wants(client)["First"][0] == "have" and wants(client)["Second"][0] == "missing"
    assert {r[0] for r in db.execute("select mb_release_group from track where album = 'First'")} == {"g-first"}


def test_missing_albums_are_searched_in_order_and_again_ever_further_apart(client, mb, monkeypatch):
    follow_beta(client, mb)
    acq, now = client.app.state.oasis.acquire, [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])

    def search():
        now[0] += acquire.SEARCH_GAP
        sync(client)
        return acq.downloads.found[-1] if acq.downloads.found else None
    assert acq.downloads.found == ["g-ost"]  # newest album first; singles after albums and EPs
    assert search() == "g-second"
    assert search() == "g-new"
    assert search() == "g-new" and len(acq.downloads.found) == 3  # nothing due: no search
    db = client.app.state.oasis.connect()
    row = db.execute("select * from want_album where rg = 'g-ost'").fetchone()
    assert (row["tries"], row["next_search"] - row["searched"], row["error"]) == (1, 6 * 3600, "searched, no release found yet")
    assert db.execute("select next_search - searched from want_album where rg = 'g-new'").fetchone()[0] == 7 * 86400
    now[0] += 6 * 3600
    assert search() == "g-ost"
    assert db.execute("select next_search - searched from want_album where rg = 'g-ost'").fetchone()[0] == 12 * 3600
    acq.downloads.free = False
    now[0] += 7 * 86400
    assert search() == "g-ost" and len(acq.downloads.found) == 4  # TorBox full: nothing starts
    acq.downloads.free, acq.downloads.result = True, Outcome.NO_SLOT
    search()
    assert db.execute("select tries, next_search - ? from want_album where rg = ?", (now[0], acq.downloads.found[-1])).fetchone()[:] \
        in [(1, acquire.RETRY_FULL), (2, acquire.RETRY_FULL)]  # no free slot: soon again, not counted as a try
    acq.downloads.result = Outcome.SENT
    sent = search()
    acq.downloads.active.add(sent)
    sync(client)
    assert wants(client)[db.execute("select title from want_album where rg = ?", (sent,)).fetchone()[0]][0] == "downloading"
    want = acq.downloads.wants[-1]
    assert want["artist"] == "Beta" and want["names"] == ["Beta"] and "Greatest Hits" in want["others"] and want["upgrade"] is False


def test_a_release_out_less_than_four_weeks_is_searched_again_daily_even_a_single(client, mb, monkeypatch):
    follow_beta(client, mb)
    acq, db = client.app.state.oasis.acquire, client.app.state.oasis.connect()
    db.execute("update want_album set first_date = ?, next_search = 0, tries = 3 where rg = 'g-new'", (time.strftime("%Y-%m-%d"),))
    acq.search(db, db.execute("select * from want_album where rg = 'g-new'").fetchone())
    assert db.execute("select next_search - searched from want_album where rg = 'g-new'").fetchone()[0] == 86400


def test_a_search_prowlarr_couldnt_answer_is_due_again_soon_without_counting_as_a_try(client, mb, monkeypatch):
    follow_beta(client, mb)
    acq, db = client.app.state.oasis.acquire, client.app.state.oasis.connect()
    db.execute("update want_album set next_search = null, tries = 0")
    acq.downloads.result, acq.last_search = OSError("Prowlarr: no music indexer enabled and unpaused"), 0
    sync(client)
    rg = acq.downloads.found[-1]
    row = db.execute("select * from want_album where rg = ?", (rg,)).fetchone()
    assert (row["tries"], row["searched"], row["error"]) == (0, None, "search failed: Prowlarr: no music indexer enabled and unpaused")
    assert row["next_search"] - time.time() == pytest.approx(acquire.RETRY_ERROR, abs=5)
    acq.downloads.result, acq.last_search = LookupError("gone from MusicBrainz"), 0
    db.execute("update want_album set next_search = 0 where rg = ?", (rg,))
    sync(client)
    assert db.execute("select tries from want_album where rg = ?", (acq.downloads.found[-1],)).fetchone()[0] == 1  # MusicBrainz doesn't have it: a try


def test_after_a_search_that_added_nothing_to_torbox_the_next_may_start_sooner(client, mb, monkeypatch):
    follow_beta(client, mb)
    acq, now = client.app.state.oasis.acquire, [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    assert acq.downloads.found == ["g-ost"] and acq.gap == acquire.MISS_GAP  # nothing found: only Prowlarr was asked
    now[0] += acquire.MISS_GAP
    acq.downloads.result = Outcome.SENT
    sync(client)
    assert acq.downloads.found == ["g-ost", "g-second"] and acq.gap == acquire.SEARCH_GAP  # sent to TorBox: its rate limit's gap
    now[0] += acquire.MISS_GAP
    sync(client)
    assert len(acq.downloads.found) == 2
    acq.downloads.result = Outcome.REFUSED  # TorBox wouldn't take it: asked all the same
    now[0] += acquire.SEARCH_GAP
    sync(client)
    assert len(acq.downloads.found) == 3 and acq.gap == acquire.SEARCH_GAP


def test_a_search_knows_the_albums_other_titles_from_its_aliases_and_pseudo_releases(client, mb, monkeypatch):
    follow_beta(client, mb)
    second = next(g for g in mb.catalogues["mb-beta"] if g["id"] == "g-second")
    second["aliases"] = [{"name": "Zweite", "type": "Release group name"}, {"name": "2nd", "type": "Search hint"}]
    mb.pseudo["mb-beta"] = [{"title": t, "release-group": {"id": rg}} for t, rg in
                            [("Sekando", "g-second"), ("Second (Instrumental)", "g-second"), ("Film", "g-second"), ("Sekando", "g-second"),
                             ("Fuirumu", "g-ost"), ("Elsewhere", "g-unknown")]]
    acq, now = client.app.state.oasis.acquire, [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    for rg in ("g-second", "g-ost"):
        acq.search_soon(client.app.state.oasis.connect(), rg)
        now[0] += acquire.SEARCH_GAP
        sync(client)
    assert acq.downloads.found[-2:] == ["g-second", "g-ost"]
    assert [w["other_titles"] for w in acq.downloads.wants[-2:]] == [["Zweite", "Sekando"], ["Fuirumu"]]


def test_an_artist_with_gaps_gets_a_weekly_bundle_search_in_an_album_searchs_place(client, mb, monkeypatch):
    follow_beta(client, mb)
    acq, now = client.app.state.oasis.acquire, [time.time()]
    acq.bundles, acq.downloads.found = True, []
    acq.downloads.active.add("g-second")  # downloading on its own
    monkeypatch.setattr(time, "time", lambda: now[0])
    now[0] += acquire.SEARCH_GAP
    sync(client)
    assert acq.downloads.found == [("bundle", "Beta", ["g-new", "g-ost"])]  # Film was searched, for nothing yet
    now[0] += acquire.SEARCH_GAP
    sync(client)
    assert len(acq.downloads.found) == 2 and acq.downloads.found[1][0] != "bundle"  # an album search: the bundle one is weekly
    now[0] += acquire.BUNDLE_AGAIN
    sync(client)
    assert acq.downloads.found[2][0] == "bundle"


def test_singles_whose_song_is_on_the_albums_or_that_are_another_version_arent_wanted(client, mb):
    follow_beta(client, mb)
    singles = {"g-two": ("Two", ["Two", "Drive Me Wild"]),  # wanted only for its B-side
               "g-ab": ("Three / Four", ["Three", "Four", "Dear Lover"]),  # a double A-side
               "g-seven": ("Seven (Acoustic)", ["Seven (Acoustic)"]), "g-dash": ("Seven - Live at Home", ["Seven"]),
               "g-drug": ("The Drug in Me Is Reimagined", ["The Drug in Me Is Reimagined"]),
               "g-bond": ("Live and Let Die", ["Live and Let Die"]), "g-star": ("Eight (Remix)", ["Eight (Remix)"])}
    for id, (title, songs) in singles.items():
        mb.catalogues["mb-beta"].append(group(id, title, "Single", "2012"))
        mb.songs[id] = songs
    db = client.app.state.oasis.connect()
    db.execute("insert into want_item(kind, ref, mbid, state, updated) values ('album', 'al-mb-g-star', 'g-star', 'wanted', 0)")
    db.execute("insert into wanted(kind, ref, user) values ('album', 'al-mb-g-star', 'admin')")
    db.execute("update want_item set catalogued = 0 where kind = 'artist'")
    sync(client)
    found = {rg for (rg,) in db.execute("select rg from want_album where rg like 'g-%'")} & set(singles)
    assert found == {"g-bond", "g-star"}  # a song on no album, and a starred version


def test_guest_appearances_are_skipped_unless_starred_and_joint_credits_count(client, mb):
    follow_beta(client, mb)
    credit = lambda *parts: [{"name": n, "joinphrase": j, "artist": {"id": i, "name": n}} for i, n, j in parts]
    guests = {"g-feat": credit(("mb-b", "Beyoncé", " feat. "), ("mb-beta", "Beta", "")),
              "g-with": credit(("mb-b", "Beyoncé", " With "), ("mb-beta", "Beta", "")),
              "g-joint": credit(("mb-k", "Kanye", " & "), ("mb-beta", "Beta", "")),
              "g-slash": credit(("mb-beta", "Beta", " / "), ("mb-lp", "Linkin Park", "")),
              "g-lead": credit(("mb-beta", "Beta", " featuring "), ("mb-g", "Gwen", ""))}
    for id, artists in guests.items():
        mb.catalogues["mb-beta"].append({**group(id, id, date="2012"), "artist-credit": artists})
        mb.songs[id] = [id]
    db = client.app.state.oasis.connect()
    db.execute("update want_item set catalogued = 0")
    sync(client)
    found = {rg: (state, error) for rg, state, error in db.execute("select rg, state, error from want_album where rg in (%s)" % ",".join("?" * 5), list(guests))}
    assert set(found) == {"g-joint", "g-slash", "g-lead"}  # guest appearances aren't wanted

    db.execute("insert into want_item(kind, ref, mbid, state, updated) values ('album', 'al-mb-g-feat', 'g-feat', 'wanted', 0)")
    db.execute("insert into wanted(kind, ref, user) values ('album', 'al-mb-g-feat', 'admin')")
    db.execute("update want_item set catalogued = 0 where kind = 'artist'")
    sync(client)
    assert db.execute("select state, reason, error from want_album where rg = 'g-feat'").fetchone()[:] == ("missing", "starred", None)


def test_an_artist_missing_only_singles_gets_a_bundle_search_too(client, mb, monkeypatch):
    follow_beta(client, mb)
    acq, now = client.app.state.oasis.acquire, [time.time()]
    acq.bundles, acq.downloads.found = True, []
    db = client.app.state.oasis.connect()
    db.execute("delete from want_album where primary_type != 'Single'")  # no album or EP missing
    db.execute("insert into want_album(rg, artist_mbid, artist, title, primary_type, reason, state) values ('g-b', 'mb-beta', 'Beta', 'B-Side', 'Single', 'followed', 'missing')")
    monkeypatch.setattr(time, "time", lambda: now[0])
    now[0] += acquire.SEARCH_GAP
    sync(client)
    assert acq.downloads.found == [("bundle", "Beta", ["g-b", "g-new"])]


def test_bundles_go_one_a_pass_till_none_holds_more_then_album_searches_with_bundle_first_kinds_last(client, mb, monkeypatch):
    follow_beta(client, mb)
    acq, now = client.app.state.oasis.acquire, [time.time()]
    acq.bundles, acq.downloads.found, acq.downloads.bundled = True, [], [Outcome.SENT, Outcome.SENT, Outcome.NOTHING_SENT]
    monkeypatch.setattr(time, "time", lambda: now[0])
    for _ in range(3):
        now[0] += acquire.SEARCH_GAP
        sync(client)
        acq.downloads.active.add("g-ost")  # the first bundle holds Film
    assert [f[0] for f in acq.downloads.found] == ["bundle"] * 3  # not weekly: again after each that sent one
    assert acq.downloads.found[1] == ("bundle", "Beta", ["g-new", "g-second"])
    now[0] += acquire.SEARCH_GAP
    sync(client)
    assert acq.downloads.found[3] == "g-second"  # the bundle searches are done for the week

    # Till the artist's bundles are searched, its singles, EPs, live and demo releases wait.
    db = client.app.state.oasis.connect()
    db.execute("update bundle_search set searched = 0")
    db.execute("update want_album set next_search = 0, searched = null where rg in ('g-second', 'g-new')")
    acq.downloads.active.add("g-second")
    now[0] += acquire.SEARCH_GAP
    sync(client)
    assert acq.downloads.found[4][0] == "bundle"
    now[0] += acquire.SEARCH_GAP
    sync(client)
    assert acq.downloads.found[5] == "g-new"


def test_one_missing_ep_or_single_gets_a_bundle_search_first_and_starred_groups_of_any_type_count(client, mb, monkeypatch):
    follow_beta(client, mb)
    acq, now = client.app.state.oasis.acquire, [time.time()]
    acq.bundles, acq.downloads.found = True, []
    db = client.app.state.oasis.connect()
    db.execute("delete from want_album where rg != 'g-new'")
    db.execute("update want_album set searched = null, next_search = null")
    monkeypatch.setattr(time, "time", lambda: now[0])
    now[0] += acquire.SEARCH_GAP
    sync(client)
    assert acq.downloads.found == [("bundle", "Beta", ["g-new"])]
    db.execute("insert into want_album(rg, artist_mbid, artist, title, primary_type, secondary_types, reason, state) "
               "values ('g-live', 'mb-beta', 'Beta', 'Live at Home', 'Album', 'Live', 'starred', 'missing')")
    db.execute("delete from bundle_search")
    now[0] += acquire.SEARCH_GAP
    sync(client)
    assert acq.downloads.found[1] == ("bundle", "Beta", ["g-live", "g-new"]) and "g-live" in acq.downloads.groups_seen  # not a type followed, but wanted


def test_collaboration_credits_split_into_artist_names():
    assert artist_names("SawanoHiroyuki[nZk]:mizuki") == ["SawanoHiroyuki[nZk]:mizuki", "SawanoHiroyuki[nZk]", "SawanoHiroyuki", "mizuki"]
    assert artist_names("Falling In Reverse, Corey Taylor, Serj Tankian")[:2] == ["Falling In Reverse, Corey Taylor, Serj Tankian", "Falling In Reverse"]
    assert artist_names("A feat. B")[1:] == ["A", "B"] and artist_names("X × Y")[1:] == ["X", "Y"]


def test_a_new_star_resolves_through_musicbrainz_search_exact_matches_only(client, mb):
    db = client.app.state.oasis.connect()
    db.execute("insert into ytm_artist(artist_id, name, fetched) values ('ar-yt', 'Kenshi Yonezu', 0)")
    db.execute("insert into ytm_release values ('al-yt', 'ar-yt', 'MPRE', 'STRAY SHEEP', 2020, 'Album', null)")
    mb.artists = [{"id": "mb-other", "name": "Kenshi Yonezu Tribute", "aliases": []},
                  {"id": "mb-kenshi", "name": "米津玄師", "aliases": [{"name": "Kenshi Yonezu"}]}]
    mb.found = [group("g-live", "STRAY SHEEP (Live)", artist=("mb-kenshi", "米津玄師")), group("g-ss", "Stray Sheep", artist=("mb-kenshi", "米津玄師"))]
    mb.catalogues["mb-kenshi"] = mb.found
    mb.songs["g-ss"] = ["感電", "Lemon"]
    call(client, "star", albumId="al-yt")
    sync(client)
    assert any("arid%3Amb-kenshi" in u for u in mb.asked) and not any("arid%3Amb-other" in u for u in mb.asked)
    assert wants(client) == {"Stray Sheep": ("missing", "starred", "searched, no release found yet")}  # searched at once: starred first
    item = db.execute("select state, mbid, error from want_item").fetchone()
    assert item[:] == ("wanted", "g-ss", "waiting for its search")
    sync(client)
    assert db.execute("select error from want_item").fetchone()[0] == "searched, no release found yet"
    assert db.execute("select artist from want_album").fetchone()[0] == "米津玄師"

    mb.artists, mb.found = [], []  # an artist MusicBrainz doesn't know: failed, looked up again later
    call(client, "star", artistId=artist_id(client, "The Alpha"))
    sync(client)
    row = db.execute("select state, error, retry_at > ? from want_item where kind = 'artist'", (time.time(),)).fetchone()
    assert row[:] == ("failed", "no MusicBrainz artist named The Alpha", 1)

    call(client, "unstar", albumId="al-yt")
    sync(client)
    assert wants(client) == {}


def test_unfollowing_drops_the_catalogue_but_keeps_starred_albums_and_unstarring_gives_them_back(client, mb):
    follow_beta(client, mb)
    db = client.app.state.oasis.connect()
    db.execute("insert into want_item(kind, ref, state, mbid, updated) values ('album', 'al-x', 'wanted', 'g-hits', 0)")
    db.execute("insert into wanted values ('admin', 'album', 'al-x')")
    sync(client)
    assert wants(client)["Greatest Hits"] == ("missing", "starred", None)  # starred: never left out
    call(client, "unstar", artistId=artist_id(client, "Beta"))
    sync(client)
    assert list(wants(client)) == ["Greatest Hits"]
    call(client, "star", artistId=artist_id(client, "Beta"))
    sync(client)
    db.execute("delete from wanted where ref = 'al-x'")
    sync(client)
    sync(client)
    assert "Greatest Hits" not in wants(client)  # back in the catalogue, left out again


def test_what_lidarr_searched_and_looked_for_still_counts_once_it_is_gone(client, mb):
    db = client.app.state.oasis.connect()
    searched = time.time() - 3600
    db.executemany("insert into catalogue_search(album_id, searched, mbid) values (?, ?, ?)",
                   [(12, searched, "g-second"), (14, 0, "g-again"), (15, 0, "g-one")])  # as carried over from Lidarr
    follow_beta(client, mb)
    row = db.execute("select * from want_album where rg = 'g-second'").fetchone()
    assert (row["searched"], row["tries"], row["next_search"]) == (searched, 1, searched + acquire.RESEARCH)
    assert db.execute("select searched from want_album where rg = 'g-ost'").fetchone()[0] is not None  # never searched: first
    assert wants(client)["Again"] == ("missing", "followed", None)  # Lidarr looked for it: not left out
    assert "One" not in wants(client)  # singles go by the singles rule


def test_catalogue_reads_keep_musicbrainzs_pace(tmp_path, monkeypatch):
    sent = []

    def urlopen(request, timeout):
        sent.append(time.monotonic())
        assert request.get_header("User-agent") == musicbrainz.USER_AGENT
        if "release-group?artist" in request.full_url:
            return io.BytesIO(json.dumps({"release-groups": [group(f"g{i}", f"T{i}") for i in range(2)], "release-group-count": 2}).encode())
        return io.BytesIO(json.dumps({"releases": [{"media": [{"tracks": [{"title": "x"}]}]}]}).encode())

    monkeypatch.setattr(musicbrainz.urllib.request, "urlopen", urlopen)
    db = connect(tmp_path / "oasis.db")
    db.execute("insert into want_item(kind, ref, state, mbid, updated) values ('artist', 'ar-b', 'followed', 'mb-beta', 0)")
    db.execute("insert into wanted(kind, ref, user) values ('artist', 'ar-b', 'admin')")
    downloads = FakeDownloads()
    downloads.free = False  # no search: the catalogue's reads only
    acq = Acquire(lambda: connect(tmp_path / "oasis.db"), downloads, Acquisition(bundles=False))
    reader = threading.Thread(target=acq.reconcile)
    other = threading.Thread(target=lambda: musicbrainz.get("https://musicbrainz.org/ws/2/release/r?fmt=json"))
    reader.start(), other.start()
    reader.join(), other.join()
    gaps = [b - a for a, b in zip(sorted(sent), sorted(sent)[1:])]
    assert len(sent) == 4 and min(gaps) >= 1.0


def test_downloads_failing_make_the_album_due_again(tmp_path):
    db = connect(tmp_path / "oasis.db")
    db.execute("insert into want_album(rg, artist_mbid, title, reason, state, next_search) values ('g', 'a', 'T', 'followed', 'downloading', 9e9)")
    db.execute("insert into download(hash, album_id, album_mbid, title, state, created, updated) values ('h', 0, 'g', 'T', 'added', 0, 0)")

    class TorBox:
        def delete_torrent(self, id):
            pass
    made = Downloads(lambda: connect(tmp_path / "oasis.db"), TorBox, None, None, TorBoxSettings("", downloads=str(tmp_path / "dl")))
    assert made.groups(db) == {"g"}
    made.fail(db, db.execute("select * from download").fetchone(), "dead torrent")
    assert db.execute("select next_search, error from want_album").fetchone()[:] == (None, "download failed: dead torrent") and made.groups(db) == set()


KENSHI, STRAY, LEMON, BOOTLEG = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222", \
    "33333333-3333-4333-8333-333333333333", "44444444-4444-4444-8444-444444444444"


def kenshi(mb):
    """An artist only MusicBrainz has, found by an alias in another script."""
    credit = (KENSHI, "米津玄師")
    mb.artists = [{"id": KENSHI, "name": "米津玄師", "type": "Person", "country": "JP", "life-span": {"begin": "1991-03-10"},
                   "disambiguation": "J-pop", "aliases": [{"name": "Kenshi Yonezu"}]}]
    mb.info[KENSHI] = {**mb.artists[0], "aliases": []}
    mb.catalogues[KENSHI] = [group(STRAY, "STRAY SHEEP", date="2020-08-05", artist=credit), group(LEMON, "Lemon", "Single", "2018", artist=credit),
                             group(BOOTLEG, "BOOTLEG", date="2017", artist=credit)]
    mb.found = mb.catalogues[KENSHI][:1]
    mb.songs.update({STRAY: ["感電", "Lemon"], LEMON: ["Lemon"], BOOTLEG: ["灰色と青"]})


def test_musicbrainz_searches_are_cached_and_their_words_escaped(tmp_path, monkeypatch):
    sent = []

    def urlopen(request, timeout):
        sent.append(request.full_url)
        return io.BytesIO(json.dumps({"artists": [{"id": KENSHI, "name": "米津玄師"}]}).encode())
    monkeypatch.setattr(musicbrainz.urllib.request, "urlopen", urlopen)
    db = connect(tmp_path / "oasis.db")
    assert musicbrainz.find("artist", 'Kenshi "Yonezu":', db) == musicbrainz.find("artist", "kenshi yonezu", db) == [{"id": KENSHI, "name": "米津玄師"}]
    assert sent == [musicbrainz.MB + "artist?query=kenshi%20yonezu&limit=25&fmt=json"]  # once
    assert musicbrainz.find("album", "?!", db) == [] and len(sent) == 1


def test_the_dashboard_finds_follows_and_wants_any_artist_or_album(client, mb):
    kenshi(mb)
    sign_in(client)
    found = client.get("/music", params={"q": "Kenshi Yonezu"}).text
    assert f'href="/music/artist/{KENSHI}">米津玄師</a>' in found and "Person · JP · 1991 · J-pop" in found
    page = client.get(f"/music/artist/{KENSHI}").text
    assert page.index("STRAY SHEEP") < page.index("<h2>Singles</h2>") < page.index("Lemon") and "Follow</button>" in page
    page = client.post("/music/want", data={"kind": "artist", "mbid": KENSHI, "on": "1", "next": f"/music/artist/{KENSHI}"}).text
    assert "Followed" in page and '"pill accent">followed<' in page and "Unfollow</button>" in page
    sync(client)
    assert wants(client) == {"STRAY SHEEP": ("missing", "followed", "searched, no release found yet"), "BOOTLEG": ("missing", "followed", None)}
    page = client.get(f"/music/artist/{KENSHI}").text
    line = page[page.index("STRAY SHEEP"):page.index("</li>", page.index("STRAY SHEEP"))]
    assert f'action="/music/wanted/{STRAY}/give-up"' in line and "Unwant</button>" in line  # searched for: the follow wants it
    page = client.post("/music/want", data={"kind": "album", "mbid": LEMON, "on": "1", "next": f"/music/artist/{KENSHI}"}).text
    assert "Wanted: it is searched for" in page
    sync(client)
    assert wants(client)["Lemon"] == ("missing", "starred", None)  # wanting is starring: never left out
    db = client.app.state.oasis.connect()
    assert [tuple(r) for r in db.execute("select user, kind, ref from wanted order by kind")] == [("admin", "album", "al-mb-" + LEMON), ("admin", "artist", "ar-mb-" + KENSHI)]
    assert db.execute("select starred is not null from stat where id = ?", ("al-mb-" + LEMON,)).fetchone()[0] == 1  # as clients see it
    found = client.get("/music", params={"q": "stray sheep", "kind": "album"}).text
    assert f'— <a href="/music/artist/{KENSHI}">米津玄師</a>' in found and "Album · 2020" in found and '"pill accent">wanted<' in found
    page = client.post(f"/music/wanted/{STRAY}/give-up", data={"next": f"/music/artist/{KENSHI}"}).text
    assert "Unwanted 米津玄師 – STRAY SHEEP" in page and "Unfollow</button>" in page  # back on the artist's page
    sync(client)
    assert "STRAY SHEEP" not in wants(client)
    client.post("/music/want", data={"kind": "album", "mbid": LEMON, "next": "/music"})
    client.post("/music/want", data={"kind": "artist", "mbid": KENSHI, "next": "https://elsewhere"})
    sync(client)
    assert wants(client) == {} and db.execute("select count(*) from wanted").fetchone()[0] == 0
    assert "MusicBrainz has no such artist" in client.get("/music/artist/nope").text


def test_the_wanted_page_shows_each_albums_state_and_searches_blocks_or_gives_up(client, mb, monkeypatch):
    kenshi(mb)
    sign_in(client)
    api, now = client.app.state.oasis, time.time()
    client.post("/music/want", data={"kind": "artist", "mbid": KENSHI, "on": "1"})
    client.post("/music/want", data={"kind": "album", "mbid": LEMON, "on": "1"})
    sync(client)
    db = api.connect()
    db.execute("update want_album set error = 'download failed: dead torrent' where rg = ?", (LEMON,))
    db.execute("update want_album set searched = ?, next_search = ? where rg = ?", (now, now + 3600, STRAY))
    db.execute("insert into download(hash, album_id, album_mbid, title, state, created, updated) values ('h', 0, ?, 'B', 'downloading', ?, ?)",
               (BOOTLEG, now, now))
    db.execute("update download set torbox_id = 7")
    torbox = FakeTorBox()
    torbox.list = [tb(7, "h", progress=0.42)]
    api.downloads = Downloads(api.connect, lambda: torbox, None, None, TorBoxSettings("", downloads="dl"))
    api.downloads.cycle()
    api.acquire.downloads.active.add(BOOTLEG)
    sync(client)
    page = client.get("/music/wanted").text
    assert page.index("Failed, trying again") < page.index("Lemon") < page.index("Downloading") < page.index("BOOTLEG") \
        < page.index("Not found yet") < page.index("STRAY SHEEP")  # what needs a look first
    assert "42%" in page and "download failed: dead torrent" in page and "searched 0 min ago" in page
    waits = "Albums and EPs: 1 searched, nothing found; next try in 59 min. Singles: 1 searched, nothing found; next try in 6 days."
    assert "searched 0 min ago · next try in 59 min" in page and waits in page and "<b>1</b><span>albums & EPs to find" in page
    dashboard = client.get("/").text
    assert waits in dashboard and "<b>1</b><span>albums & EPs to find" in dashboard and "<b>1</b><span>singles to find" in dashboard
    assert "searches ahead of schedule every 5 min" in dashboard
    db.execute("update want_album set next_search = null where rg = ?", (LEMON,))
    assert "Singles: 1 due for a search." in (dashboard := client.get("/").text) and "ahead of schedule" not in dashboard
    assert f'href="/music/library/album/al-mb-{BOOTLEG}"' in page  # each album opens its page
    album = client.get(f"/music/library/album/al-mb-{BOOTLEG}").text
    assert "灰色と青" in album and "<h2>Wanted</h2>" in album and "the artist is followed" not in album and "its artist is followed" in album
    assert "<h3>Downloads</h3>" in album and "downloading on TorBox" in album and "Try another" in album
    assert ">Unwant</button>" in album and ">Want</button>" not in album  # a followed artist's album can be unwanted too
    stray = client.get(f"/music/library/album/al-mb-{STRAY}").text
    assert "<h2>Wanted</h2>" in stray, stray[stray.find("<main"):][:1500]
    gone = client.get("/music/library/album/al-mb-55555555-5555-4555-8555-555555555555").text
    assert "That album isn&#x27;t here" in gone, gone[gone.find("<main"):][:600]
    filtered = client.get("/music/wanted", params={"type": "Single", "q": "stray"}).text
    assert "STRAY SHEEP" not in filtered and "Lemon" not in filtered
    assert "STRAY SHEEP" in client.get("/music/wanted", params={"q": "stray"}).text
    singles = client.get("/music/wanted", params={"type": "Single"}).text
    assert "Lemon" in singles and "STRAY SHEEP" not in singles
    library = client.get("/music/library").text
    assert "米津玄師" in library and f"/music/library/artist/{KENSHI}" in library
    artist = client.get(f"/music/library/artist/{KENSHI}").text
    assert "Lemon" in artist and "downloading" in artist and f"/music/cover/al-mb-{LEMON}" in artist
    song_id = db.execute("select id from track where source = 'local' limit 1").fetchone()[0]
    album_id = db.execute("select album_id from track where id = ?", (song_id,)).fetchone()[0]
    title = db.execute("select title from track where id = ?", (song_id,)).fetchone()[0]
    assert title in client.get(f"/music/library/album/{album_id}").text
    song = client.get(f"/music/library/song/{song_id}").text
    assert "Format" in song and "File" in song

    assert "searched next" in client.post(f"/music/wanted/{STRAY}/search").text
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + acquire.SEARCH_GAP)
    sync(client)
    assert api.acquire.downloads.found[-1] == STRAY  # before the starred album

    assert "Blocked that release" in client.post(f"/music/wanted/{BOOTLEG}/block").text
    assert db.execute("select state from download").fetchone()[0] == "failed" and db.execute("select 1 from release_block where hash = 'h'").fetchone()
    assert "Nothing is downloading" in client.post(f"/music/wanted/{BOOTLEG}/block").text
    api.acquire.downloads.active.clear()

    assert "Unwanted 米津玄師 – BOOTLEG" in client.post(f"/music/wanted/{BOOTLEG}/give-up").text
    client.post(f"/music/wanted/{LEMON}/give-up")
    assert "Unwanted 1 album" in client.post("/music/wanted/give-up", data={"rgs": STRAY}).text
    db.execute("delete from given_up where rg = ?", (STRAY,))  # wanted again
    db.execute("update want_item set catalogued = 0")
    sync(client)
    sync(client)
    assert {t: w[:2] for t, w in wants(client).items()} == {"STRAY SHEEP": ("missing", "followed")}  # given up: not wanted
    assert ">Want</button>" in client.get(f"/music/library/album/al-mb-{BOOTLEG}").text  # unwanted: it can be wanted again
    assert db.execute("select count(*) from wanted where kind = 'album'").fetchone()[0] == 0
    client.post("/music/want", data={"kind": "album", "mbid": BOOTLEG, "on": "1"})
    sync(client)
    assert wants(client)["BOOTLEG"][:2] == ("missing", "starred")  # wanted again after all


def test_search3_offers_musicbrainz_artists_and_albums_that_starring_wants_and_that_keep_their_ids_once_here(client, mb, monkeypatch):
    kenshi(mb)
    mb.artists.append({"id": "mb-beta", "name": "Beta"})  # in the library: left out
    client.app.state.oasis.connect().execute("insert into mb_artist(mbid, artist_id, name) values ('mb-beta', ?, 'Beta')", (artist_id(client, "Beta"),))
    assert call(client, "search3", query="Kenshi Yonezu")["searchResult3"] == {"artist": [], "album": [], "song": []}  # only for oasis=1
    found = call(client, "search3", query="Kenshi Yonezu", oasis="1")["searchResult3"]
    assert [a["id"] for a in found["artist"]] == ["ar-mb-" + KENSHI] and [a["id"] for a in found["album"]] == ["al-mb-" + STRAY]
    db = client.app.state.oasis.connect()
    db.execute("update track set album_artist = 'Kenshi Yonezu' where album = 'Second'")  # by another name: left out
    assert call(client, "search3", query="Kenshi Yonezu", oasis="1")["searchResult3"]["artist"][0]["name"] == "Kenshi Yonezu"
    assert len(call(client, "search3", query="Kenshi Yonezu", oasis="1")["searchResult3"]["artist"]) == 1
    db.execute("update track set album_artist = 'The Alpha' where album = 'Second'")
    assert found["album"][0]["artistId"] == "ar-mb-" + KENSHI and found["album"][0]["year"] == 2020
    asked = len(mb.asked)
    assert call(client, "search3", query="Ke", oasis="1")["searchResult3"]["artist"] == [] and len(mb.asked) == asked  # too short to ask

    artist = call(client, "getArtist", id="ar-mb-" + KENSHI)["artist"]
    assert artist["name"] == "米津玄師" and [a["name"] for a in artist["album"]] == ["BOOTLEG", "Lemon", "STRAY SHEEP"]
    call(client, "star", albumId="al-mb-" + STRAY)
    call(client, "star", artistId="ar-mb-" + KENSHI)
    sync(client)
    album = call(client, "getAlbum", id="al-mb-" + STRAY, oasis="1")["album"]
    assert album["song"] == [] and album["oasisWanted"] == "wanted" and album["starred"]
    assert album["coverArt"] == "al-mb-" + STRAY
    covers = []

    def urlopen(request, timeout):
        covers.append(url := request.full_url)
        if STRAY not in url:
            raise urllib.error.HTTPError(url, 404, "no cover", {}, None)
        response = io.BytesIO(b"jpeg")
        response.headers = email.message.Message()
        response.headers["Content-Type"] = "image/jpeg"
        return response

    monkeypatch.setattr(cover.urllib.request, "urlopen", urlopen)
    params = {"u": "admin", "p": "secret"}
    response = client.get("/rest/getCoverArt", params={**params, "id": "al-mb-" + STRAY})
    assert (response.status_code, response.content, response.headers["content-type"]) == (200, b"jpeg", "image/jpeg")
    assert covers == [f"https://coverartarchive.org/release-group/{STRAY}/front-500"] and "max-age" in response.headers["cache-control"]
    assert client.get("/rest/getCoverArt", params={**params, "id": "al-mb-" + LEMON, "f": "json"}).status_code == 404  # none there
    assert wants(client)["STRAY SHEEP"][:2] == ("missing", "starred") and wants(client)["BOOTLEG"][1] == "followed"
    for method, key in (("getStarred2", "starred2"), ("getStarred", "starred")):
        assert call(client, method)[key] == {"artist": [], "album": [], "song": []}  # only for oasis=1
        starred = call(client, method, oasis="1")[key]
        assert [(a["id"], a["name"]) for a in starred["artist"]] == [("ar-mb-" + KENSHI, "米津玄師")]
        assert [(a["id"], a["name"], a["artistId"], a["oasisWanted"]) for a in starred["album"]] == \
               [("al-mb-" + STRAY, "STRAY SHEEP", "ar-mb-" + KENSHI, "wanted")] and starred["album"][0]["starred"]

    # it arrives
    db.execute("update track set mb_release_group = ? where album = 'First'", (STRAY,))
    beta = artist_id(client, "Beta")
    db.execute("insert into mb_artist(mbid, artist_id, name) values (?, ?, '米津玄師')", (KENSHI, beta))
    sync(client)
    local = album_of(client, "First")["id"]
    assert [r[0] for r in db.execute("select ref from wanted order by kind")] == [local, beta] and wants(client)["STRAY SHEEP"][0] == "have"
    asked, response = len(covers), client.get("/rest/getCoverArt", params={**params, "id": "al-mb-" + STRAY})
    assert len(covers) == asked and response.status_code == 200 and \
           response.content == client.get("/rest/getCoverArt", params={**params, "id": local}).content  # the library's now
    assert call(client, "getAlbum", id="al-mb-" + STRAY)["album"]["id"] == local and call(client, "getArtist", id="ar-mb-" + KENSHI)["artist"]["id"] == beta
    assert album_of(client, "First")["starred"] and call(client, "search3", query="Kenshi Yonezu", oasis="1")["searchResult3"]["artist"] == []
    call(client, "unstar", albumId="al-mb-" + STRAY)
    assert db.execute("select count(*) from wanted where kind = 'album'").fetchone()[0] == 0


def album_on_artist_page(client, title: str) -> str:
    page = client.get(f"/music/artist/{KENSHI}").text
    return page[page.index(title):page.index("</li>", page.index(title))]


def test_an_album_here_that_nobody_wants_any_more_is_removed_once_an_admin_confirms(library, tmp_path, mb):
    music = tmp_path / "music"  # its files are deleted: a copy of the shared library
    shutil.copytree(library, music)
    kenshi(mb)
    with make_client(music, tmp_path / "oasis.db") as client:
        oasis = client.app.state.oasis
        oasis.acquire = Acquire(oasis.connect, FakeDownloads(), Acquisition(bundles=False))
        db = oasis.connect()
        db.execute("update track set mb_release_group = ? where album = 'First'", (STRAY,))
        accounts.create(db, "bob", "pw")
        sign_in(client, "bob", "pw")
        assert "Remove</button>" not in album_on_artist_page(client, "STRAY SHEEP") and "Unwant" not in album_on_artist_page(client, "STRAY SHEEP")
        client.post("/music/want", data={"kind": "album", "mbid": STRAY, "on": "1", "next": f"/music/artist/{KENSHI}"})
        line = album_on_artist_page(client, "STRAY SHEEP")
        assert "Unwant</button>" in line and "Remove</button>" not in line  # bob keeps it here; only admins remove
        page = client.post(f"/music/wanted/{STRAY}/give-up", data={"next": f"/music/artist/{KENSHI}"}).text
        assert "an admin is asked whether to delete its files" in page
        assert client.post(f"/music/remove/{STRAY}", data={"next": "/music/wanted"}).status_code == 200 and (music / "Beta/First").exists()

        client.cookies.clear()
        sign_in(client)
        assert "Remove</button>" in album_on_artist_page(client, "STRAY SHEEP")
        page = client.get("/music/wanted").text
        assert "Asked to remove" in page and "unwanted by bob" in page
        assert "Kept" in client.post(f"/music/remove/{STRAY}", data={"keep": "1", "next": "/music/wanted"}).text
        assert "Asked to remove" not in client.get("/music/wanted").text and (music / "Beta/First/01.flac").exists()
        remove.ask(db, "bob", STRAY)
        client.post("/music/want", data={"kind": "album", "mbid": STRAY, "on": "1", "next": "/music"})
        assert "Asked to remove" not in client.get("/music/wanted").text  # wanted again: the request is dropped
        page = client.post(f"/music/wanted/{STRAY}/give-up", data={"next": "/music/wanted"}).text
        assert "its files stay until you remove it" in page and db.execute("select count(*) from removal").fetchone()[0] == 0

        page = client.post(f"/music/remove/{STRAY}", data={"next": f"/music/artist/{KENSHI}"}).text
        assert "Removed: 2 files deleted" in page
        assert not (music / "Beta").exists() and (music / "The Alpha/Second/a.mp3").exists()  # the artist's folder went with its only album
        assert db.execute("select count(*) from track where album = 'First'").fetchone()[0] == 0
        assert db.execute("select count(*) from given_up where rg = ?", (STRAY,)).fetchone()[0] == 1  # a follow won't bring it back
        assert "in the library." in client.post(f"/music/remove/{STRAY}", data={"next": "/music/wanted"}).text  # nothing left to remove


def test_search3_answers_without_musicbrainz_when_it_is_slow(client, mb, monkeypatch):
    kenshi(mb)
    answered = threading.Event()

    def slow(url, db=None, keep=0, *, priority_until=0):
        answered.wait(10)
        return mb(url, db, keep)
    monkeypatch.setattr(musicbrainz, "get", slow)
    monkeypatch.setattr(api, "FIND_WAIT", 0.05)
    found = call(client, "search3", query="Beta", oasis="1")["searchResult3"]
    assert [a["name"] for a in found["artist"]] == ["Beta"] and [s["title"] for s in found["song"]] == ["One", "Two"]  # the library's, at once
    answered.set()
    monkeypatch.setattr(api, "FIND_WAIT", 10)
    found = call(client, "search3", query="Beta", oasis="1")["searchResult3"]
    assert [a["id"] for a in found["artist"]][1:] == ["ar-mb-" + KENSHI] and [a["id"] for a in found["album"]][1:] == ["al-mb-" + STRAY]


def test_an_album_searched_before_waits_behind_every_album_not_tried_yet(client, mb, monkeypatch):
    follow_beta(client, mb)
    acq, now = client.app.state.oasis.acquire, [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    assert acq.downloads.found == ["g-ost"]
    db = client.app.state.oasis.connect()
    db.execute("update want_album set next_search = null where rg = 'g-ost'")  # its download failed: due again at once
    db.execute("update want_album set reason = 'starred' where rg = 'g-ost'")  # starred, even
    now[0] += acquire.SEARCH_GAP
    sync(client)
    assert acq.downloads.found[-1] == "g-second"


def test_with_nothing_due_and_room_it_searches_early_without_touching_backoff(client, mb, monkeypatch, caplog):
    follow_beta(client, mb)
    acq, now = client.app.state.oasis.acquire, [time.time() + 3600]
    monkeypatch.setattr(time, "time", lambda: now[0])
    db = client.app.state.oasis.connect()
    h = 3600
    for rg, searched, due, tries in (("g-ost", 7 * h, 2 * 86400, 3), ("g-second", h, 3 * 86400, 2), ("g-new", 2 * h, 30 * h, 1)):
        db.execute("update want_album set searched = ?, next_search = ?, tries = ? where rg = ?", (now[0] - searched, now[0] + due, tries, rg))
    db.commit()
    backoff = db.execute("select rg, next_search, tries from want_album order by rg").fetchall()
    assert db.execute("select primary_type from want_album where rg = 'g-new'").fetchone()[0] == "Single"

    def step(seconds):
        now[0] += seconds
        sync(client)
        return acq.downloads.found[-1] if acq.downloads.found[n:] else None
    n = len(acq.downloads.found)
    with caplog.at_level("INFO"):
        assert step(acquire.EARLY_GAP) == "g-ost"  # searched 7 h ago: early, though its next try is in 2 days
    assert "nothing due; next search at" in caplog.text
    assert db.execute("select rg, next_search, tries from want_album order by rg").fetchall() == backoff  # backoff untouched
    assert step(acquire.EARLY_GAP) == "g-ost" and len(acq.downloads.found) == n + 1  # the others were searched too lately
    # An album 6 h after its last search; the single, though its next try is soonest, waits a day.
    assert step(5 * h) == "g-second" and len(acq.downloads.found) == n + 2
    acq.downloads.free = False
    step(22 * h)
    assert len(acq.downloads.found) == n + 2  # TorBox full: no early search
    acq.downloads.free = True
    assert step(acquire.EARLY_GAP) == "g-new"  # the single: a day since its last search


def test_an_item_musicbrainz_answers_oddly_for_is_tried_again_later_and_the_pass_goes_on(client, mb):
    db = client.app.state.oasis.connect()
    bad = group("g-bad", "Bad")
    bad["artist-credit"] = None
    mb.catalogues["mb-beta"] = [bad, group("g-good", "Good")]
    for ref, rg in (("al-bad", "g-bad"), ("al-good", "g-good")):
        db.execute("insert into want_item(kind, ref, state, mbid, updated) values ('album', ?, 'wanted', ?, 0)", (ref, rg))
        db.execute("insert into wanted values ('admin', 'album', ?)", (ref,))
    sync(client)
    row = db.execute("select state, retry_at - ? from want_item where ref = 'al-bad'", (time.time(),)).fetchone()
    assert row[0] == "wanted" and row[1] == pytest.approx(acquire.RETRY_ERROR, abs=5)
    assert "Good" in wants(client)


def test_the_indexers_page_shows_prowlarrs_view_oasiss_downloads_and_seeding_rules(client, mb, tmp_path):
    sign_in(client)
    oasis = client.app.state.oasis

    class Prowlarr(prowlarr.Prowlarr):
        def call(self, path):
            return {"indexer": [{"id": 22, "name": "Open-Index", "enable": True, "privacy": "public", "tags": [2], "protocol": "torrent",
                                 "indexerUrls": ["https://open-index.example/"]},
                                {"id": 38, "name": "Cookie-Tracker", "enable": True, "privacy": "semiPrivate", "tags": [2], "protocol": "torrent",
                                 "indexerUrls": ["https://cookie-tracker.example/"]},
                                {"id": 40, "name": "Ratio-Tracker", "enable": True, "privacy": "semiPrivate", "tags": [2], "protocol": "torrent", "indexerUrls": []},
                                {"id": 36, "name": "Local-DHT", "enable": True, "privacy": "private", "tags": [2], "protocol": "torrent",
                                 "definitionName": "Torznab", "indexerUrls": ["http://local-dht:3333/torznab"]}],
                    "indexerstatus": [], "tag": [{"id": 2, "label": "music"}],
                    "indexerstats": {"indexers": [{"indexerId": 22, "numberOfQueries": 50, "numberOfFailedQueries": 2, "numberOfGrabs": 4,
                                                   "numberOfFailedGrabs": 0, "averageResponseTime": 1500},
                                                  {"indexerId": 38, "numberOfQueries": 1, "numberOfFailedQueries": 0, "numberOfGrabs": 1,
                                                   "numberOfFailedGrabs": 0, "averageResponseTime": 900}]}}[path]
    found = Prowlarr(ProwlarrSettings("http://p", "k"))
    found.logins = {38: "Cookie-Tracker", 40: "Ratio-Tracker"}
    oasis.downloads = Downloads(oasis.connect, None, None, found, TorBoxSettings("", downloads=str(tmp_path / "dl")),
                                seeding={"Ratio-Tracker": {"mode": "seed", "days": 14, "min_ratio": 0.7}})
    db = oasis.connect()
    found.errors = {38: (time.time(), "Prowlarr search: 400 redirected to https://cookie-tracker.example/login.php")}
    oasis.downloads.keep_errors(db)  # as a search does
    db.execute("insert into want_album(rg, artist_mbid, title, reason, state) values ('g-1', 'a', 'One', 'followed', 'have')")
    db.executemany("insert into download(hash, guid, album_id, album_mbid, title, state, error, created, updated, indexer, tracker, downloaded, uploaded) "
                   "values (?, ?, 0, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)", [
                       ("a", "https://open-index.example/x.html", "g-1", "A", "done", None, time.time(), None, None, None, None),  # before oasis noted it
                       ("b", None, None, "B", "failed", "dead torrent: no seeds, no progress", 0, 22, None, None, None),
                       ("c", None, None, "C", "done", None, 0, 40, "Ratio-Tracker", 1000, 500)])
    db.executemany("insert into search_stat values (date('now'), ?, ?, ?, ?)", [(22, 30, 4, 2), (38, 1, 1, 1)])
    page = client.get("/music/indexers").text
    assert "50 queries (2 failed)<br>4 grabs (0 failed)<br>1.5 s a query" in page and "30 results<br>4 the album<br>2 usable" in page
    assert "1 query (0 failed)<br>1 grab (0 failed)" in page and "1 result<br>" in page
    assert "2 sent, 1 imported<br>failed: 1 dead torrent" in page and "1 wanted album arrived" in page
    assert "<b>Local-DHT</b><div class=\"muted\">local · music" in page and "#36</span>" in page
    assert page.count("torbox: TorBox's setting <span class=\"muted\">(default)</span>") == 2  # the public and the local one
    assert '<div class="scroll"><table class="grid indexers">' in page
    assert "login expired, needs a new cookie" in page and "seed · ratio 1 · 7 days <span class=\"muted\">(default)</span>" in page
    assert "seed · ratio 1 · 14 days · min_ratio 0.7 <span class=\"muted\">(oasis.toml)</span>" in page and "ratio 0.50" in page
    assert 'href="/music/indexers"' in client.get("/").text


class ManagedProwlarr(prowlarr.Prowlarr):
    """Prowlarr's indexer API as the indexers page uses it: each save replaces the stored indexer."""

    def __init__(self):
        super().__init__(ProwlarrSettings("http://prowlarr:9696", "k"))
        self.logins = {51: "Some-Tracker"}
        cookie = {"name": "cookie", "type": "textbox", "privacy": "normal", "label": "Cookie", "value": "uid=291; pass=storedsecret"}
        self.stored = [
            {"id": 50, "name": "Public Index 2", "enable": True, "privacy": "public", "tags": [2, 3], "protocol": "torrent", "priority": 25, "indexerUrls": ["https://public-index.example/"],
             "fields": [{"name": "baseSettings.queryLimit", "type": "number", "value": None}, {"name": "baseSettings.grabLimit", "type": "number", "value": 10},
                        {"name": "baseSettings.limitsUnit", "type": "select", "value": 0, "selectOptions": [{"value": 0, "name": "Day"}, {"value": 1, "name": "Hour"}]}]},
            {"id": 51, "name": "Some-Tracker", "enable": True, "privacy": "semiPrivate", "tags": [1, 2], "protocol": "torrent", "priority": 25, "indexerUrls": ["https://some.example/"],
             "fields": [cookie, {"name": "password", "type": "password", "privacy": "password", "label": "Password", "value": "********"},
                        {"name": "useragent", "type": "textbox", "privacy": "normal", "label": "User-Agent", "value": ""},
                        {"name": "info_cookie", "type": "info", "label": "How to get the cookie", "value": "Copy it from your browser."}]},
            {"id": 52, "name": "Anime Only", "enable": True, "privacy": "public", "tags": [1], "protocol": "torrent", "indexerUrls": []},
            {"id": 53, "name": "Usenet Index", "enable": False, "privacy": "private", "tags": [1], "protocol": "usenet", "indexerUrls": []}]
        self.saved, self.tested, self.failing = [], [], None

    def call(self, path, body=None, method=None):
        if path.startswith("indexer/"):
            return json.loads(json.dumps(next(i for i in self.stored if i["id"] == int(path.split("/")[1]))))
        return {"indexer": json.loads(json.dumps(self.stored)), "indexerstatus": [], "indexerstats": {"indexers": []},
                "tag": [{"id": 1, "label": "anime"}, {"id": 2, "label": "music"}, {"id": 3, "label": "flaresolverr"}]}[path]

    def save(self, indexer, force=False):
        if self.failing:
            raise OSError(self.failing)
        self.saved.append((indexer, force))
        self.stored = [indexer if i["id"] == indexer["id"] else i for i in self.stored]

    def test(self, indexer):
        self.tested.append(indexer)
        if self.failing:
            raise OSError(self.failing)


@pytest.fixture
def managed(client, tmp_path):
    sign_in(client)
    oasis = client.app.state.oasis
    oasis.downloads = Downloads(oasis.connect, None, None, ManagedProwlarr(), TorBoxSettings("", downloads=str(tmp_path / "dl")))
    return oasis.downloads.prowlarr


def post(client, id, action, **form):
    response = client.post(f"/music/indexers/{id}/{action}", data=form, follow_redirects=False)
    assert response.status_code == 303
    return urllib.parse.unquote(response.headers["location"])


def test_the_indexers_page_shows_who_stores_what_and_never_a_credential(client, mb, managed):
    page = client.get("/music/indexers").text
    assert "Prowlarr does" in page and "oasis does" in page and 'href="http://testserver:9696/"' in page and "Add in Prowlarr" in page
    assert "Stored in Prowlarr" in page and "Stored in oasis" in page and '<span class="pill">oasis database</span>' in page
    assert "storedsecret" not in page and "********" not in page and "uid=291" not in page
    assert 'Cookie <span class="pill good">set</span>' in page and 'User-Agent <span class="pill">not set</span>' in page and "Copy it from your browser." in page
    assert "Prowlarr&#x27;s next sync removes it from Sonarr." in page and "Disable Public Index 2 in Prowlarr?" in page and "forceSave" in page
    unused = page[page.find('id="unused"'):]
    assert "Anime Only" in unused and "Use for music" in unused and "usenet: oasis searches torrents only" in unused and "Public Index 2" not in unused
    assert page.count('<select name="mode">') == 2 and "torbox: TorBox&#x27;s account setting decides" in page  # each one oasis uses, login or not
    assert "Now: default (torbox)" in page and "Now: default (a login tracker: seed)" in page


def test_only_admins_manage_indexers(client, mb, managed):
    db = client.app.state.oasis.connect()
    accounts.create(db, "guest", "pw")
    db.commit()
    client.post("/logout")
    sign_in(client, "guest", "pw")
    assert "Manage" not in client.get("/music/indexers").text
    assert "Only admins" in post(client, 50, "enable", on="")
    assert managed.saved == []


def test_indexer_changes_go_to_prowlarr_as_it_stored_them(client, mb, managed):
    assert "Public Index 2: disabled in Prowlarr." in post(client, 50, "enable", on="")
    assert managed.saved[-1][0]["enable"] is False and managed.saved[-1][1] is False
    post(client, 50, "limits", priority="10", **{"baseSettings.queryLimit": "100", "baseSettings.grabLimit": "", "baseSettings.limitsUnit": "1"}, force="1")
    saved, force = managed.saved[-1]
    assert force and saved["priority"] == 10 and [f["value"] for f in saved["fields"]] == [100, None, 1]
    assert "Priority is a number from 1 to 50." in post(client, 50, "limits", priority="99")
    post(client, 52, "tag", tag="2", on="1")
    post(client, 50, "tag", tag="3", on="")
    assert [i["tags"] for i, _ in managed.saved[-2:]] == [[1, 2], [2]]
    assert "Anime Only" in client.get("/music/indexers").text.split('id="unused"')[0]  # tagged music: oasis uses it


def test_credentials_are_write_only_and_only_new_values_replace_prowlarrs(client, mb, managed, caplog):
    assert "Nothing to save" in post(client, 51, "credentials", **{"field.cookie": "", "field.password": ""})
    assert "Cookie saved" in post(client, 51, "credentials", **{"field.cookie": "uid=291; pass=newsecret", "field.password": ""})
    fields = {f["name"]: f["value"] for f in managed.saved[-1][0]["fields"]}
    assert fields["cookie"] == "uid=291; pass=newsecret" and fields["password"] == "********"  # masked: Prowlarr keeps its own
    assert "newsecret" not in caplog.text and "newsecret" not in client.get("/music/indexers").text
    managed.failing = "Prowlarr: Unable to connect to indexer with uid=291; pass=newsecret"
    message = post(client, 51, "test")
    assert "Unable to connect to indexer" in message and "newsecret" not in message and "•••" in message
    managed.failing = None
    assert "Prowlarr's test passed" in post(client, 51, "test")


def test_seeding_rules_set_in_oasis_win_till_reset(client, mb, managed):
    downloads = client.app.state.oasis.downloads
    assert downloads.rule_source("Some-Tracker") == "default"
    assert "Saved Some-Tracker" in post(client, 51, "seeding", mode="off", ratio="2", days="3", min_hours="1", min_ratio="")
    assert downloads.rule("Some-Tracker") == {"mode": "off", "ratio": 2.0, "days": 3.0, "min_hours": 1.0, "min_ratio": None}
    assert downloads.rule_source("Some-Tracker") == "oasis database" and "Reset to default" in client.get("/music/indexers").text
    assert "Ratio and days need a number" in post(client, 51, "seeding", mode="seed", ratio="", days="3")
    assert "Mode is torbox, seed or off" in post(client, 51, "seeding", mode="sometimes", ratio="1", days="3")
    post(client, 51, "reset-seeding")
    assert downloads.rule("Some-Tracker")["mode"] == "seed" and downloads.rule_source("Some-Tracker") == "default"
    assert managed.saved == []  # oasis's own: nothing went to Prowlarr


def test_clearing_an_indexers_blocks_lifts_only_its_releases(client, mb, managed):
    db = client.app.state.oasis.connect()
    db.executemany("insert into download(hash, guid, album_id, title, state, created, updated, indexer) values (?, ?, 0, ?, 'failed', 0, 0, ?)",
                   [("a", None, "A", 51), ("b", "https://some.example/t/2", "B", None), ("c", None, "C", 50)])
    db.executemany("insert into release_block(hash, reason, at) values (?, 'dead torrent', 0)", [("a",), ("https://some.example/t/2",), ("c",)])
    db.commit()
    assert "2 releases blocked" in client.get("/music/indexers").text
    assert "Cleared 2 blocks from Some-Tracker." in post(client, 51, "unblock")
    assert [r[0] for r in db.execute("select hash from release_block")] == ["c"]
