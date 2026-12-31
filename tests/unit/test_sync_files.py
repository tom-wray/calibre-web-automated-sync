"""cps/sync_files.py: a copy made for one download serves the next, and unknown fingerprints cost little."""
import hashlib
import os
import sqlite3
from types import SimpleNamespace

import pytest
from flask import Flask
from werkzeug.datastructures import Headers

from cps import sync_files

pytestmark = pytest.mark.unit

LIBRARY = """
CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT);
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT);
CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT);
CREATE TABLE books_custom_column_1_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER);
CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT);
CREATE TABLE book_format_checksums (id INTEGER PRIMARY KEY, book INTEGER);
CREATE TABLE annotations (id INTEGER PRIMARY KEY, book INTEGER);
INSERT INTO books VALUES (1, 'Emma'), (2, 'Persuasion');
INSERT INTO tags VALUES (1, 'Classics'), (2, 'Other');
INSERT INTO books_tags_link VALUES (1, 1, 1);
INSERT INTO custom_columns VALUES (1, 'mood');
INSERT INTO custom_column_1 VALUES (1, 'calm');
INSERT INTO books_custom_column_1_link VALUES (1, 1, 1);
"""


@pytest.fixture
def library(tmp_path):
    path = str(tmp_path / "metadata.db")
    con = sqlite3.connect(path)
    con.executescript(LIBRARY)
    con.close()
    return path


def write(path, statement):
    con = sqlite3.connect(path)
    con.execute(statement)
    con.commit()
    con.close()


@pytest.mark.parametrize("statement, same", [
    ("UPDATE books SET title = 'Emma!' WHERE id = 1", False),
    ("UPDATE tags SET name = 'Novels' WHERE id = 1", False),
    ("INSERT INTO books_tags_link VALUES (2, 1, 2)", False),
    ("UPDATE custom_column_1 SET value = 'tense'", False),
    ("INSERT INTO preferences VALUES (1, 'plugboards', '{}')", False),
    ("UPDATE books SET title = 'x' WHERE id = 2", True),
    ("UPDATE tags SET name = 'x' WHERE id = 2", True),
    ("INSERT INTO book_format_checksums VALUES (1, 1)", True),
    ("INSERT INTO annotations VALUES (1, 1)", True),
])
def test_a_copy_is_good_until_something_in_it_changes(library, statement, same):
    before = sync_files.book_version(library, 1, [])
    write(library, statement)
    assert (sync_files.book_version(library, 1, []) == before) is same


def test_another_file_or_cover_makes_another_copy(library, tmp_path):
    book = tmp_path / "a.epub"
    book.write_bytes(b"one")
    before = sync_files.book_version(library, 1, [str(book), str(tmp_path / "cover.jpg")])
    assert before == sync_files.book_version(library, 1, [str(book), str(tmp_path / "cover.jpg")])
    (tmp_path / "cover.jpg").write_bytes(b"new cover")
    after = sync_files.book_version(library, 1, [str(book), str(tmp_path / "cover.jpg")])
    book.write_bytes(b"two!")
    assert len({before, after, sync_files.book_version(library, 1, [str(book), str(tmp_path / "cover.jpg")])}) == 3


@pytest.fixture
def cwa(tmp_path, monkeypatch):
    """CWA's download: each time it makes a new copy, sends it and deletes it."""
    state = SimpleNamespace(made=0, noted=0, version="v1", body=b"0123456789" * 100)

    def export(book_id, book_format):
        state.made += 1
        folder = tmp_path / f"export-{state.made}"
        folder.mkdir()
        (folder / f"x.{book_format}").write_bytes(state.body + str(state.made).encode())
        return str(folder), "x"

    def send(book, book_format, client, data, headers):
        folder, name = helper.do_calibre_export(book.id, book_format)
        path = os.path.join(folder, f"{name}.{book_format}")
        with open(path, "rb") as f:
            sent = app.response_class(f.read())
        os.remove(path)
        os.rmdir(folder)
        return sent

    config = SimpleNamespace(config_use_google_drive=False, config_binariesdir="/usr/bin")
    helper = SimpleNamespace(do_download_file=send, do_calibre_export=export, config=config, embed=True,
                             _embed_on_download=lambda fmt: helper.embed)
    exports = sync_files.Exports(lambda: str(tmp_path / "kept"))
    monkeypatch.setattr(exports, "_version", lambda *_: state.version)
    monkeypatch.setattr(exports, "_note_checksum", lambda *_: setattr(state, "noted", state.noted + 1))
    exports.install(helper)
    app = Flask(__name__)

    @app.route("/<fmt>")
    def download(fmt):
        headers = Headers({"Content-Type": "application/epub+zip", "Content-Disposition": "attachment; filename=Emma"})
        return helper.do_download_file(SimpleNamespace(id=1), fmt, "", SimpleNamespace(name="Emma"), headers)
    state.get, state.helper, state.exports, state.kept = app.test_client().get, helper, exports, tmp_path / "kept"
    return state


class TestDownloads:
    def test_the_next_download_gets_the_same_copy(self, cwa):
        first, second = cwa.get("/epub"), cwa.get("/epub")
        assert first.data == second.data == cwa.body + b"1" and cwa.made == 1
        assert first.headers["ETag"] == second.headers["ETag"] and not first.headers["ETag"].startswith("W/")
        assert second.headers["Content-Type"] == "application/epub+zip"
        assert second.headers["Content-Disposition"] == "attachment; filename=Emma"
        assert cwa.noted == 1  # so progress finds the book, as for a copy just made

    def test_a_download_that_broke_off_goes_on(self, cwa):
        whole = cwa.get("/epub")
        rest = cwa.get("/epub", headers={"Range": "bytes=500-", "If-Range": whole.headers["ETag"]})
        assert rest.status_code == 206 and whole.data[:500] + rest.data == whole.data

    def test_parts_of_two_copies_are_never_joined(self, cwa):
        old = cwa.get("/epub").headers["ETag"]
        for file in cwa.kept.iterdir():
            file.unlink()
        answer = cwa.get("/epub", headers={"Range": "bytes=500-", "If-Range": old})
        assert answer.status_code == 200 and answer.data == cwa.body + b"2"

    def test_a_changed_book_is_made_again(self, cwa):
        cwa.get("/epub")
        cwa.version = "v2"
        assert cwa.get("/epub").data == cwa.body + b"2"

    def test_a_book_that_changes_meanwhile_is_not_kept(self, cwa):
        versions = iter(["v1", "v2"])
        cwa.exports._version = lambda *_: next(versions)
        assert cwa.get("/epub").data == cwa.body + b"1" and not cwa.kept.exists()

    def test_when_the_version_is_unknown_cwa_does_it_alone(self, cwa):
        cwa.version = None
        assert [cwa.get("/epub").data[-1:] for _ in range(2)] == [b"1", b"2"] and not cwa.kept.exists()

    def test_other_downloads_are_left_to_cwa(self, cwa):
        cwa.get("/kepub")
        cwa.helper.embed = False
        cwa.get("/epub")
        assert cwa.made == 2 and not cwa.kept.exists()

    def test_the_copies_take_little_room(self, cwa, monkeypatch):
        monkeypatch.setattr(sync_files.Exports, "MAX_BYTES", 2500)
        for n in range(4):
            cwa.version = f"v{n}"
            cwa.get("/epub")
        assert len(list(cwa.kept.iterdir())) == 2
        monkeypatch.setattr(sync_files.Exports, "MAX_FILE", 10)
        cwa.version = "big"
        assert cwa.get("/epub").status_code == 200 and len(list(cwa.kept.iterdir())) == 2


def test_only_a_fingerprint_that_could_match_is_looked_up(monkeypatch):
    def md5(name):
        return hashlib.md5(name.encode()).hexdigest()
    asked = []
    names = SimpleNamespace(find_by_digest=lambda d: asked.append(d) or (1, "EPUB"), candidate_names=None, _md5=md5)
    state = SimpleNamespace(version=1, names=["Emma.epub"], read=0)

    def read(_names):
        state.read += 1
        return sorted(int(md5(n)[:16], 16) for n in state.names)
    index = sync_files.FileNames(lambda: state.version)
    monkeypatch.setattr(index, "_read", read)
    index.install(names)

    assert names.find_by_digest(md5("Emma.epub")) == (1, "EPUB")
    assert names.find_by_digest(md5("Other.epub")) is None and names.find_by_digest("f" * 32) is None
    assert len(asked) == 1 and state.read == 1
    state.names.append("Other.epub")
    state.version = 2
    assert names.find_by_digest(md5("Other.epub")) == (1, "EPUB")
    state.version = None  # can't be told: always ask
    assert names.find_by_digest("f" * 32) == (1, "EPUB")
