"""cps/metadata_match.py: only details for the same book may be applied on import."""
import importlib.util
from dataclasses import dataclass, field
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "metadata_match", Path(__file__).parents[2] / "cps" / "metadata_match.py")
mm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mm)


@dataclass
class Rec:
    title: str
    authors: list = field(default_factory=list)


def pick(title, author, *found):
    return mm.pick_match(title, [author], [Rec(t, a) for t, a in found])


@pytest.mark.parametrize("title,author,found", [
    # The three real wrong names, then the three Hardcover would have given
    ("Northanger Abbey", "Jane Austen", ("Northanger Abbey Jane Austen Classic (annotated)", ["Jane Austen"])),
    ("The Lost World", "Sir Arthur Conan Doyle",
     ("The Lost World (Sir Arthur Conan Doyle Classics Collection)", ["Sir Arthur Conan Doyle"])),
    ("Complete Works of Jane Austen", "Jane Austen", ("Jane Austen: Her Heart Did Whisper#1 - GN", ["Jane Austen"])),
    ("Warbreaker", "Brandon Sanderson",
     ("Brandon Sanderson Collection Set: Arcanum Unbounded, Elantris, Warbreaker", ["Brandon Sanderson"])),
    ("The Name of the Rose", "Umberto Eco", ("The Name of the Rose by Umberto Eco", ["Bright Summaries"])),
    ("The Four Agreements", "Don Miguel Ruiz",
     ("Summary of The Four Agreements by Don Miguel Ruiz", ["Best Self Audio"])),
    # Same name, different book
    ("Dune", "Frank Herbert", ("Dune", ["Brian Herbert"])),
    ("Dune: House Atreides", "Brian Herbert", ("Dune", ["Brian Herbert"])),
    ("Dune", "Frank Herbert", ("Dune Messiah", ["Frank Herbert"])),
    ("Dune", "Frank Herbert", ("Dune: The Graphic Novel", ["Frank Herbert"])),
    ("Saga (Vol. 1)", "Brian K. Vaughan", ("Saga (Vol. 2)", ["Brian K. Vaughan"])),
    ("Saga 1", "Brian K. Vaughan", ("Saga 2", ["Brian K. Vaughan"])),
    ("Emma", "Unknown", ("Emma", ["Jane Austen"])),
    ("Emma", "Jane Austen", ("Emma", [])),
])
def test_wrong_books_are_refused(title, author, found):
    assert pick(title, author, found) is None


@pytest.mark.parametrize("title,author,found", [
    ("Complete Works of Jane Austen", "Jane Austen", ("The Complete Works of Jane Austen", ["Jane Austen"])),
    ("The Lost World", "Sir Arthur Conan Doyle", ("The Lost World", ["Arthur Conan Doyle"])),
    ("Fool’s Quest", "Robin Hobb", ("Fool's Quest", ["Robin Hobb"])),
    ("The Hobbit", "Tolkien, J. R. R.", ("The Hobbit", ["John Ronald Reuel Tolkien"])),
    ("The Three-Body Problem", "Cixin Liu", ("The Three-Body Problem", ["Liu Cixin"])),
    ("Tigana", "Guy Gavriel Kay", ("Tigana: A Novel", ["Guy Gavriel Kay"])),
    ("Cien años de soledad", "Gabriel García Márquez", ("Cien Anos de Soledad", ["Gabriel Garcia Marquez"])),
    ("Война и мир", "Лев Толстой", ("Война и мир", ["Лев Толстой"])),
    ("Dune (Dune #1)", "Frank Herbert", ("Dune", ["Frank Herbert"])),
])
def test_right_books_are_accepted(title, author, found):
    assert pick(title, author, found) is not None


def test_looks_past_the_first_result_and_prefers_the_exact_title():
    r = pick("Sapiens", "Yuval Noah Harari",
             ("Summary of Sapiens", ["Quick Reads"]),
             ("Sapiens: A Brief History of Humankind", ["Yuval Noah Harari"]))
    assert r.title == "Sapiens: A Brief History of Humankind"
    r = pick("Mistborn", "Brandon Sanderson",
             ("Mistborn: Secret History", ["Brandon Sanderson"]), ("Mistborn", ["Brandon Sanderson"]))
    assert r.title == "Mistborn"


def test_keeps_our_author_and_ignores_series_notes_in_titles():
    r = pick("Throne of Jade", "Naomi Novik", ("Throne of Jade (Temeraire, #2)", ["Naomi Novik", "A Translator"]))
    assert r.title == "" and r.authors == []


def test_no_results():
    assert mm.pick_match("Emma", ["Jane Austen"], []) is None
    assert mm.pick_match("Emma", [], [Rec("Emma", ["Jane Austen"])]) is None
