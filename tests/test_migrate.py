import json
import shutil
import sqlite3
from pathlib import Path

from oasis import db as database

FIXTURES = Path(__file__).parent / "fixtures"


def older(path, commit, *rows):
    """A database made by the oasis of that commit (its SCHEMA, kept in fixtures/), holding rows: SQL statements."""
    legacy = sqlite3.connect(path)
    legacy.executescript((FIXTURES / f"schema-{commit}.sql").read_text())
    for row in rows:
        legacy.execute(row)
    legacy.commit()
    legacy.close()
    return path


def reopened(db, path):
    """The migrated database opened as a new server would: its file copied to a path not opened yet."""
    db.close()
    again = path.with_name(f"again-{path.name}")
    shutil.copy(path, again)
    return database.connect(again)


def test_song_revision_trigger_picks_up_new_detail_columns(tmp_path):
    path = tmp_path / "old.db"
    db = database.connect(path)
    db.execute("insert into track(id, source, ref) values ('tr-1', 'local', '/a.mp3')")
    db.execute("drop trigger song_revision_track_update")
    db.execute("create trigger song_revision_track_update after update of ref on track "
               "begin update song_revision set revision = revision + 1; end")
    db = reopened(db, path)
    before = db.execute("select revision from song_revision").fetchone()[0]
    db.execute("update track set isrc = 'NEW'")
    assert db.execute("select revision from song_revision").fetchone()[0] == before + 1


def test_database_from_an_older_oasis_gains_new_columns(tmp_path):
    path = older(tmp_path / "old.db", "18b9e5e", "insert into track(id, source, ref, title) values ('tr-1', 'local', '/a.mp3', 'Old')",
                 "insert into playlist(name, owner, created, changed) values ('Mine', 'admin', 0, 0)")
    db = database.connect(path)
    track = db.execute("select title, library, ytm_album from track").fetchone()
    assert tuple(track) == ("Old", 1, None)
    assert tuple(db.execute("select radio, played_pos, mix from playlist").fetchone()) == (0, -1, None)
    db.execute("insert into outbox(user, service, track_id, played, next_try) values ('admin', 'lastfm', 'tr-1', 1, 0)")


def test_stars_and_follows_keep_their_rows_under_the_new_table_name(tmp_path):
    path = older(tmp_path / "old.db", "c581826",
                 "insert into lidarr_item(kind, ref, state, mbid, lidarr_id, updated) values ('artist', 'ar-1', 'followed', 'mb-1', 7, 0)")
    db = database.connect(path)
    assert tuple(db.execute("select kind, ref, state, mbid from want_item").fetchone()) == ("artist", "ar-1", "followed", "mb-1")
    assert not db.execute("select 1 from sqlite_master where name = 'lidarr_item'").fetchone()
    assert "lidarr_id" not in {row[1] for row in db.execute("pragma table_info(want_item)")}


def test_global_stats_go_to_every_admin_once(tmp_path):
    path = older(tmp_path / "old.db", "8e15d09",
                 "insert into user(name, password, admin, created) values ('ann', 'pw', 1, 0), ('bob', 'pw', 0, 0), ('cat', 'pw', 1, 0)",
                 "insert into stat(id, starred, rating, play_count, played) values ('tr-1', 5, 4, 3, 6)")
    db = database.connect(path)
    assert [tuple(r) for r in db.execute("select * from stat order by user")] == [("ann", "tr-1", 5, 4, 3, 6), ("cat", "tr-1", 5, 4, 3, 6)]
    assert not db.execute("select 1 from sqlite_master where name = 'stat_global'").fetchone()
    assert len(reopened(db, path).execute("select * from stat").fetchall()) == 2  # once only


def test_global_stats_wait_for_a_user(tmp_path):
    path = tmp_path / "old.db"
    legacy = sqlite3.connect(path)
    legacy.execute("create table stat(id text primary key, starred real, rating int, play_count int not null default 0, played real)")
    legacy.execute("insert into stat(id, play_count) values ('tr-1', 2)")
    legacy.commit()
    legacy.close()

    db = database.connect(path)
    assert db.execute("select play_count from stat_global").fetchone()[0] == 2 and not db.execute("select * from stat").fetchall()
    db.execute("insert into user(name, password, created) values ('solo', 'pw', 0)")
    assert [tuple(r) for r in reopened(db, path).execute("select user, id, play_count from stat")] == [("solo", "tr-1", 2)]


def test_albums_an_older_oasis_left_out_lose_their_rows(tmp_path):
    path = older(tmp_path / "old.db", "8e15d09",
                 "insert into want_album(rg, artist_mbid, title, reason, state) values ('g-1', 'mb-1', 'Kept', 'followed', 'missing'), "
                 "('g-2', 'mb-1', 'Hits', 'followed', 'skipped')")
    db = database.connect(path)
    assert [r[0] for r in db.execute("select rg from want_album")] == ["g-1"]


def test_dashboard_merges_and_related_groups_move_to_their_own_tables(tmp_path):
    path = tmp_path / "old.db"
    legacy = sqlite3.connect(path)
    legacy.execute("create table setting(key text primary key, value text)")
    legacy.execute("insert into setting values ('artists', ?)",
                   (json.dumps({"related": [["A", "B", "C"]], "merge": [["Beta", "Beta Band", "BB"]], "separate": ["D"]}),))
    legacy.commit()
    legacy.close()
    db = database.connect(path)
    assert [tuple(r) for r in db.execute("select name, artist, source from same_artist order by name")] == [
        ("BB", "Beta", "dashboard"), ("Beta Band", "Beta", "dashboard")]
    assert [tuple(r) for r in db.execute("select artist, other from related_artist order by 1, 2")] == [("A", "B"), ("A", "C"), ("B", "C")]
    assert json.loads(db.execute("select value from setting where key = 'artists'").fetchone()[0]) == {"separate": ["D"]}


def test_services_set_up_for_everyone_go_and_every_user_keeps_youtube_music_last_fm_and_their_links(tmp_path):
    path = older(tmp_path / "old.db", "8e15d09",
                 "insert into user(name, password, admin, created, ytm_auth, lastfm_session, listenbrainz_token) values "
                 "('ann', 'pw', 1, 0, '{}', 'sk', null), ('bob', 'pw', 0, 0, null, null, 'tok')",
                 """insert into setting values ('service.qobuz', '{"token": "t"}'), ('service.bandcamp', '1'), ('artists', '{}')""")
    db = database.connect(path)
    on = lambda db: sorted(tuple(r) for r in db.execute("select user, service from user_service"))
    assert on(db) == [("ann", "lastfm"), ("ann", "ytm"), ("bob", "lastfm"), ("bob", "listenbrainz"), ("bob", "ytm")]
    assert [r[0] for r in db.execute("select key from setting")] == ["artists"]
    assert db.execute("select ytm_auth from user where name = 'ann'").fetchone()[0] == "{}"  # the linked account stays
    db.execute("delete from user_service where user = 'bob' and service = 'ytm'")  # bob turns it off
    assert ("bob", "ytm") not in on(reopened(db, path))  # once only


def test_waiting_plays_stay_plays(tmp_path):
    path = older(tmp_path / "old.db", "8e15d09",
                 "insert into outbox(user, service, track_id, played, next_try) values ('admin', 'lastfm', 'tr-1', 5, 0)")
    db = database.connect(path)
    assert tuple(db.execute("select service, track_id, played, action from outbox").fetchone()) == ("lastfm", "tr-1", 5, "play")


def test_processes_starting_at_once_add_new_columns_once(tmp_path):
    import threading
    import time
    path = tmp_path / "old.db"
    other, failed = sqlite3.connect(path, isolation_level=None), []
    database.create(other)
    other.execute("alter table want_album drop column soon")  # a database from before that column
    other.execute("begin immediate")  # another process migrating: it adds the column this one lacks too

    def start():
        try:
            database.create(sqlite3.connect(path, timeout=30, isolation_level=None))
        except sqlite3.Error as e:
            failed.append(e)
    starting = threading.Thread(target=start)
    starting.start()
    time.sleep(0.5)
    other.execute("alter table want_album add column soon real")
    other.execute("commit")
    starting.join()
    assert failed == []
