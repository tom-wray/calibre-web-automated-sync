"""cps/sync_speed.py: quick answers for sync apps that are never out of date."""
import gzip
import os
import shutil
import sqlite3
from types import SimpleNamespace

import pytest
from flask import Flask, Response

from cps import sync_speed as speed

pytestmark = pytest.mark.unit


def write(path, *statements):
    """What another program does: its own connection, committed and closed."""
    con = sqlite3.connect(path)
    for statement in statements:
        con.execute(statement)
    con.commit()
    con.close()


class TestPasswordMemory:
    @pytest.fixture
    def cwa(self):
        """CWA's check, counting how often it's asked."""
        state = SimpleNamespace(asked=0, now=0.0, user=SimpleNamespace(password="hash of right"))

        def matches(user, password):
            state.asked += 1
            return user.password == "hash of " + password
        state.matches = speed.PasswordMemory(ttl=60, size=2, clock=lambda: state.now).wrap(matches)
        return state

    def test_a_right_password_is_checked_once(self, cwa):
        assert all(cwa.matches(cwa.user, "right") for _ in range(5))
        assert cwa.asked == 1

    def test_a_wrong_one_is_checked_every_time(self, cwa):
        cwa.matches(cwa.user, "right")
        assert not any(cwa.matches(cwa.user, "wrong") for _ in range(3))
        assert cwa.asked == 4

    def test_a_changed_password_counts_at_once(self, cwa):
        assert cwa.matches(cwa.user, "right")
        cwa.user.password = "hash of other"
        assert not cwa.matches(cwa.user, "right")
        assert cwa.matches(cwa.user, "other")

    def test_an_account_without_a_password_is_never_remembered(self, cwa):
        cwa.user.password = ""
        assert not cwa.matches(cwa.user, "") and not cwa.matches(cwa.user, "")
        assert cwa.asked == 2

    def test_it_is_checked_again_after_a_while_and_few_are_kept(self, cwa):
        cwa.matches(cwa.user, "right")
        cwa.now = 61
        assert cwa.matches(cwa.user, "right") and cwa.asked == 2
        for name in ("a", "b"):
            cwa.matches(SimpleNamespace(password="hash of " + name), name)
        assert cwa.matches(cwa.user, "right") and cwa.asked == 5

    def test_a_hash_replaced_during_the_check_is_not_remembered(self):
        user = SimpleNamespace(password="$2b$old")

        def matches(user, password):
            user.password = "scrypt:new"
            return True
        memory = speed.PasswordMemory()
        assert memory.wrap(matches)(user, "right")
        assert not memory.knows("$2b$old", "right") and not memory.knows("scrypt:new", "right")


class TestLibraryState:
    @pytest.fixture
    def files(self, tmp_path):
        library, app = str(tmp_path / "metadata.db"), str(tmp_path / "app.db")
        write(library, "CREATE TABLE books (id INTEGER, title TEXT)", "INSERT INTO books VALUES (1, 'Emma')",
              "CREATE TABLE book_format_checksums (id INTEGER)")
        write(app, "CREATE TABLE user (id INTEGER, denied_tags TEXT)", "INSERT INTO user VALUES (1, '')",
              "CREATE TABLE archived_book (id INTEGER)", "CREATE TABLE kosync_progress (id INTEGER)",
              "CREATE TABLE library (id INTEGER, rules TEXT)",
              "CREATE TABLE book_read_link (id INTEGER, book_id INTEGER, user_id INTEGER, read_status INTEGER)",
              "INSERT INTO book_read_link VALUES (1, 1, 1, 0)")
        state = speed.LibraryState()

        def now():
            st = os.stat(files.opened)
            return state.current((library, st.st_dev, files.inode or st.st_ino), app)
        files = SimpleNamespace(library=library, app=app, now=now, opened=library, inode=None)
        return files

    def test_nothing_changed(self, files):
        assert files.now() is not None and files.now() == files.now()

    @pytest.mark.parametrize("which, statement", [
        ("library", "UPDATE books SET title = 'Persuasion'"),
        ("library", "DELETE FROM books"),
        ("library", "CREATE TABLE custom_column_1 (id INTEGER)"),
        ("app", "INSERT INTO archived_book VALUES (1)"),
        ("app", "UPDATE user SET denied_tags = 'x'"),
        ("app", "CREATE TABLE added_by_a_later_cwa (id INTEGER)"),
        ("app", "INSERT INTO book_read_link VALUES (2, 2, 1, 0)"),
    ])
    def test_a_change_from_another_program_is_noticed(self, files, which, statement):
        before = files.now()
        write(getattr(files, which), statement)
        assert files.now() not in (None, before)

    @pytest.mark.parametrize("which, statement", [
        ("library", "INSERT INTO book_format_checksums VALUES (1)"),
        ("app", "INSERT INTO kosync_progress VALUES (1)"),
        ("app", "UPDATE book_read_link SET read_status = 2"),
    ])
    def test_reading_and_downloading_change_nothing(self, files, which, statement):
        before = files.now()
        write(getattr(files, which), statement)
        assert files.now() == before

    def test_a_replaced_library_counts_once_cwa_has_opened_it(self, files):
        before = files.now()
        files.inode = os.stat(files.library).st_ino
        shutil.copy(files.library, files.library + ".new")
        write(files.library + ".new", "UPDATE books SET title = 'Persuasion'")
        os.replace(files.library + ".new", files.library)
        assert files.now() is None
        files.inode = None
        assert files.now() not in (None, before)

    def test_libraries_with_rules_are_left_to_cwa(self, files):
        before = files.now()
        write(files.app, "INSERT INTO library VALUES (1, 'null')")
        assert files.now() not in (None, before)
        write(files.app, """INSERT INTO library VALUES (2, '{"condition": "AND"}')""")
        assert files.now() is None

    def test_a_missing_file_is_no_error(self, files):
        files.now()
        os.remove(files.app)
        assert files.now() is None


class TestAnswerCache:
    def test_another_state_empties_it(self):
        cache = speed.AnswerCache()
        cache.get("a", None)
        cache.put("a", "k", b"x", "e", "t")
        assert cache.get("a", "k") == (b"x", "e", "t")
        assert cache.get("b", "k") is None and cache.get("a", "k") is None

    def test_an_answer_made_from_an_earlier_state_is_not_kept(self):
        cache = speed.AnswerCache()
        cache.get("b", None)
        cache.put("a", "k", b"old", "e", "t")
        assert cache.get("b", "k") is None

    def test_it_stays_small_and_drops_what_is_used_least(self):
        cache = speed.AnswerCache(max_bytes=10)
        cache.get("a", None)
        cache.put("a", 1, b"1234", "e", "t")
        cache.put("a", 2, b"1234", "e", "t")
        cache.get("a", 1)
        cache.put("a", 3, b"1234", "e", "t")
        cache.put("a", 4, b"x" * 11, "e", "t")
        assert [bool(cache.get("a", k)) for k in (1, 2, 3, 4)] == [True, False, True, False]


class TestAnswers:
    BODY = b'{"rows": [' + b'"a book",' * 500 + b'"last"], "server_time": "%s"}'

    @pytest.fixture
    def client(self):
        app, made = Flask(__name__), []

        @app.route("/list")
        def books():
            made.append(1)
            return Response(self.BODY.replace(b"%s", str(len(made)).encode()), mimetype="application/json")

        @app.route("/file")
        def file():
            return Response(b"x" * 5000, mimetype="application/epub+zip")

        @app.route("/error")
        def error():
            return Response(b'{"message": "' + b"x" * 5000 + b'"}', status=500, mimetype="application/json")

        app.after_request(speed.finish)
        return app.test_client()

    def test_an_app_that_takes_gzip_gets_the_same_text_smaller(self, client):
        plain = client.get("/list")
        assert "Content-Encoding" not in plain.headers and plain.data.startswith(b'{"rows"')
        small = client.get("/list", headers={"Accept-Encoding": "gzip"})
        assert small.headers["Content-Encoding"] == "gzip" and "Accept-Encoding" in small.headers["Vary"]
        assert len(small.data) < 500 and small.content_length == len(small.data)
        assert gzip.decompress(small.data).replace(b'"2"', b'"1"') == plain.data

    def test_the_same_list_made_later_is_not_sent_again(self, client):
        etag = client.get("/list").headers["ETag"]
        again = client.get("/list", headers={"If-None-Match": etag, "Accept-Encoding": "gzip"})
        assert again.status_code == 304 and again.data == b"" and again.headers["ETag"] == etag
        assert client.get("/list", headers={"If-None-Match": 'W/"another"'}).status_code == 200

    def test_books_and_errors_are_sent_as_they_are(self, client):
        for path in ("/file", "/error"):
            answer = client.get(path, headers={"Accept-Encoding": "gzip"})
            assert "Content-Encoding" not in answer.headers or path == "/error"
            assert "ETag" not in answer.headers and len(answer.data) >= 5000

    def test_only_the_time_is_left_out_of_the_etag(self):
        feed = b"<feed><updated>%s</updated><entry><title>%s</title></entry></feed>"
        assert speed.etag_of(feed % (b"1", b"Emma")) == speed.etag_of(feed % (b"2", b"Emma"))
        assert speed.etag_of(feed % (b"1", b"Emma")) != speed.etag_of(feed % (b"1", b"Persuasion"))

    def test_the_day_a_book_was_added_counts(self):
        feed = b"<feed><updated>%s</updated><entry><title>Emma</title><updated>%s</updated></entry></feed>"
        assert speed.etag_of(feed % (b"1", b"5")) == speed.etag_of(feed % (b"2", b"5"))
        assert speed.etag_of(feed % (b"1", b"5")) != speed.etag_of(feed % (b"1", b"6"))
        links = b"<feed><updated>%s</updated><entry><title>New</title><updated>%s</updated></entry></feed>"
        assert speed.etag_of(links % (b"1", b"1")) == speed.etag_of(links % (b"2", b"2"))


def test_it_can_be_switched_off(monkeypatch):
    app = Flask(__name__)
    monkeypatch.setenv("CWA_SYNC_SPEED", "off")
    assert speed.install(app) is None and not app.after_request_funcs


def test_a_part_that_cwa_does_not_have_is_left_out(monkeypatch):
    """Another CWA must still start, and answer, if what this hooks onto is gone."""
    from cps import helper
    from cps.db import CalibreDB
    # put back afterwards
    monkeypatch.setattr(CalibreDB, "fill_indexpage_with_archived_books", CalibreDB.fill_indexpage_with_archived_books)
    monkeypatch.setattr(helper, "do_calibre_export", helper.do_calibre_export)
    monkeypatch.delattr(helper, "do_download_file")
    app = Flask(__name__)
    assert speed.install(app) is not None and app.after_request_funcs
