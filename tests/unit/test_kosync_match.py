"""cps/kosync_match.py: a client that knows its book can get an unknown checksum matched to it."""
import importlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cps import kosync_match

REPO = Path(__file__).parents[2]
PATCH = REPO / "sync-image" / "patch_kosync.py"
KOSYNC = REPO / "cps" / "progress_syncing" / "protocols" / "kosync.py"
OLD_COPY = "042eb3c5ec49c941c5da2d35147397e5"
BOOK = {"calibre_book_uuid": "u1", "calibre_book_format": "epub"}


@pytest.fixture
def cwa(monkeypatch):
    """Stands in for the library (book 7, uuid u1) and records what gets stored."""
    import cps
    from cps.progress_syncing import checksums

    # The package also has a blueprint of this name, so ask for the module itself.
    kosync = importlib.import_module("cps.progress_syncing.protocols.kosync")

    state = SimpleNamespace(known=None, formats=["EPUB", "AZW3"], stored=[], moved=[], commits=0)

    class Query:
        def filter(self, *_):
            return self

        def update(self, values, **_):
            state.moved.append(values["document"])

    def commit():
        state.commits += 1

    book = lambda uuid: SimpleNamespace(
        id=7, data=[SimpleNamespace(format=f) for f in state.formats]) if uuid == "u1" else None
    monkeypatch.setattr(cps, "calibre_db", SimpleNamespace(get_book_by_uuid=book))
    monkeypatch.setattr(cps.ub, "session", SimpleNamespace(
        query=lambda *_: Query(), commit=commit, rollback=lambda: None))
    monkeypatch.setattr(kosync, "get_book_by_checksum", lambda _: (state.known, None, None, None, None))
    monkeypatch.setattr(checksums, "store_checksum", lambda *a: state.stored.append(a) or True)
    return state


def learn(data, document=OLD_COPY):
    kosync_match.learn(SimpleNamespace(id=1), document, data)


@pytest.mark.unit
class TestLearn:
    def test_unknown_checksum_is_recorded_and_its_place_moves_to_the_book(self, cwa):
        learn(BOOK)
        assert cwa.stored == [(7, "EPUB", OLD_COPY)]
        assert cwa.moved == ["7"] and cwa.commits == 1

    def test_known_checksum_is_left_alone(self, cwa):
        cwa.known = 3
        learn(BOOK)
        assert cwa.stored == [] and cwa.moved == []

    @pytest.mark.parametrize("data", [
        {}, {"calibre_book_uuid": None}, {"calibre_book_uuid": ["u1"]}, {"calibre_book_uuid": "other"},
        {"calibre_book_uuid": "u1", "calibre_book_format": "pdf"},
    ])
    def test_not_enough_to_go_on(self, cwa, data):
        learn(data)
        assert cwa.stored == []

    def test_only_format_needs_no_naming(self, cwa):
        cwa.formats = ["EPUB"]
        learn({"calibre_book_uuid": "u1"})
        assert cwa.stored == [(7, "EPUB", OLD_COPY)]

    def test_filename_ids_are_not_checksums(self, cwa):
        learn(BOOK, "A Book.epub")
        assert cwa.stored == []

    def test_failure_never_reaches_the_reader(self, cwa, monkeypatch):
        import cps
        monkeypatch.setattr(cps, "calibre_db", None)
        learn(BOOK)


@pytest.mark.unit
class TestPatch:
    def run(self, path):
        return subprocess.run([sys.executable, str(PATCH), str(path)], capture_output=True, text=True)

    def test_applies_once(self, tmp_path):
        target = tmp_path / "kosync.py"
        target.write_text(KOSYNC.read_text(encoding="utf-8"), encoding="utf-8")
        assert self.run(target).returncode == 0
        once = target.read_text(encoding="utf-8")
        assert once.count("kosync_match.learn(") == 1
        assert self.run(target).returncode == 0
        assert target.read_text(encoding="utf-8") == once

    def test_fails_when_cwa_changes(self, tmp_path):
        target = tmp_path / "kosync.py"
        changed = KOSYNC.read_text(encoding="utf-8").replace("# Enrich response with", "# Add")
        target.write_text(changed, encoding="utf-8")
        assert self.run(target).returncode != 0
        assert target.read_text(encoding="utf-8") == changed
