"""cps/reading_notes.py: highlights and saved words, kept in step across devices."""
from contextlib import closing

import pytest

from cps import reading_notes as notes


@pytest.fixture
def con(tmp_path):
    with closing(notes.open_store(str(tmp_path / notes.FILE_NAME))) as c:
        yield c


def item(ident="a", updated=100, **more):
    return {"id": ident, "kind": "highlight", "book": "u1", "updated": updated, "data": {"text": "The man was dying"}, **more}


def ids(answer):
    return [i["id"] for i in answer["items"]]


@pytest.mark.unit
class TestExchange:
    def test_another_device_gets_what_changed_since_it_last_asked(self, con):
        first = notes.exchange(con, 1, 0, [item("a"), item("b", kind="word", book=None)])
        assert ids(first) == ["a", "b"] and not first["more"]
        assert first["items"][0] == {"id": "a", "kind": "highlight", "book": "u1", "updated": 100, "deleted": False, "data": {"text": "The man was dying"}}
        assert ids(notes.exchange(con, 1, first["seq"], [])) == []
        second = notes.exchange(con, 1, first["seq"], [item("a", 200, data={"text": "x", "note": "é"})])
        assert ids(second) == ["a"] and second["seq"] > first["seq"]
        assert second["items"][0]["data"]["note"] == "é"

    def test_notes_about_people_are_kept_too(self, con):
        data = {"name": "Mr Marlow", "note": "Owns the boat", "sameAs": None, "apart": "", "person": True}
        notes.exchange(con, 1, 0, [item("p", kind="person", data=data)])
        got = notes.exchange(con, 1, 0, [])["items"][0]
        assert got["kind"] == "person" and got["data"] == data

    def test_the_newest_change_wins_whichever_arrives_last(self, con):
        notes.exchange(con, 1, 0, [item(updated=200, data={"v": "new"})])
        assert notes.exchange(con, 1, 0, [item(updated=150, data={"v": "old"})])["items"][0]["data"] == {"v": "new"}
        assert notes.exchange(con, 1, 0, [item(updated=200, data={"v": "same time"})])["items"][0]["data"] == {"v": "new"}

    def test_deleting_leaves_a_marker_without_the_text(self, con):
        seq = notes.exchange(con, 1, 0, [item()])["seq"]
        answer = notes.exchange(con, 1, seq, [item(updated=300, deleted=True)])
        assert answer["items"][0]["deleted"] and answer["items"][0]["data"] == {}

    def test_nobody_sees_anyone_elses(self, con):
        notes.exchange(con, 1, 0, [item()])
        assert notes.exchange(con, 2, 0, [])["items"] == []
        notes.exchange(con, 2, 0, [item(updated=900, data={"mine": 1})])
        assert notes.exchange(con, 1, 0, [])["items"][0]["data"] == {"text": "The man was dying"}

    def test_a_deleted_accounts_items_go(self, con):
        notes.exchange(con, 1, 0, [item()])
        notes.exchange(con, 2, 0, [item()])
        notes.forget_missing(con, [2, 5])
        assert notes.exchange(con, 1, 0, [])["items"] == [] and ids(notes.exchange(con, 2, 0, [])) == ["a"]

    def test_long_lists_come_in_parts(self, con):
        notes.exchange(con, 1, 0, [item(str(i)) for i in range(7)])
        got, since, more = [], 0, True
        while more:
            answer = notes.exchange(con, 1, since, [], limit=3)
            got += ids(answer)
            since, more = answer["seq"], answer["more"]
        assert got == [str(i) for i in range(7)]

    def test_a_number_is_never_used_twice(self, con):
        seq = notes.exchange(con, 1, 0, [item()])["seq"]
        notes.forget_missing(con, [9])
        assert notes.exchange(con, 1, 0, [item()])["seq"] > seq

    def test_the_store_keeps_its_name_until_it_is_lost(self, tmp_path):
        def name(path):
            with closing(notes.open_store(str(path))) as c:
                return notes.exchange(c, 1, 0, [])["store"]
        assert name(tmp_path / "x.db") == name(tmp_path / "x.db") != name(tmp_path / "y.db")

    @pytest.mark.parametrize("bad", [
        "a", {}, item(""), item("a" * 65), item(kind="other"), item(book=5), item(updated="1"), item(updated=True), item(updated=0),
        item(data=None), item(data=[]), item(data={"t": "x" * notes.MAX_DATA}),
    ])
    def test_nothing_is_stored_when_an_item_makes_no_sense(self, con, bad):
        with pytest.raises(notes.Invalid):
            notes.exchange(con, 1, 0, [item("ok"), bad])
        assert notes.exchange(con, 1, 0, [])["items"] == []
