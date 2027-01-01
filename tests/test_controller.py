from types import SimpleNamespace
from unittest import mock

import pytest
from PySide6.QtCore import QUrl
from PySide6.QtGui import QGuiApplication

from lyrix.catalog import Catalog
from lyrix.ui import state
from lyrix.ui.controller import Controller, _drop_editions, _norm, _pick_album
from lyrix.ui.models import CatalogModel


class FakeSong:
    def __init__(self, title, lyrics="", artist="Band", album=None, **body):
        self.title = title
        self.lyrics = lyrics
        self.artist = artist
        self.album = album
        self._body = {"lyrics_state": "complete", "url": title, **body}

    def to_text(self):
        return self.lyrics


class FakeGenius:
    def __init__(self):
        self.albums = {}
        self.pages = {}
        self.songs_by_id = {}
        self.search_result = None
        self.artists = []
        self.album_pages = []

    def add_album(self, id_, name, tracks, artist="Band"):
        self.albums[id_] = SimpleNamespace(
            name=name,
            artist={"name": artist},
            tracks=list(enumerate(tracks, 1)),
            release_date_for_display="1999",
        )

    def search_all(self, _term):
        hits = [
            {"index": "album", "result": {"id": i, "name": a.name, "artist": a.artist}}
            for i, a in self.albums.items()
        ]
        return {"sections": [{"hits": hits}]}

    def search(self, _term, per_page, type_):
        assert type_ == "artist"
        hits = [{"index": "artist", "result": a} for a in self.artists]
        return {"sections": [{"hits": hits[:per_page]}]}

    def artist_albums(self, artist_id, per_page, page):
        assert artist_id == 9
        more = page < len(self.album_pages)
        return {
            "albums": self.album_pages[page - 1],
            "next_page": page + 1 if more else None,
        }

    def search_album(self, album_id, fetch_lyrics):
        assert fetch_lyrics is False
        return self.albums[album_id]

    def search_song(self, title=None, artist="", song_id=None):
        return self.songs_by_id.get(song_id) if song_id else self.search_result

    def lyrics(self, song_url):
        return self.pages.get(song_url)


@pytest.fixture
def ctl(tmp_path, monkeypatch):
    app = QGuiApplication.instance() or QGuiApplication([])
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "settings.json")
    monkeypatch.delenv("GENIUS_TOKEN", raising=False)
    controller = Controller(CatalogModel(), tmp_path / "catalog.json")
    controller.genius = FakeGenius()
    controller.app = app
    controller.statuses, controller.errors = [], []
    controller.statusChanged.connect(controller.statuses.append)
    controller.errorRaised.connect(lambda _t, msg: controller.errors.append(msg))
    return controller


def stored(ctl):
    return {
        (e["artist"], e["album"], e["title"]): e["lyrics"]
        for e in ctl.catalog.all_entries()
    }


def choice(id_, name, year="", kind="album"):
    return {"id": id_, "type": kind, "name": name, "year": year, "stored": False}


def listed(id_, name, year=None, kind="album"):
    released = {"year": year} if year else None
    return {
        "id": id_,
        "name": name,
        "album_type": kind,
        "release_date_components": released,
    }


def test_artist_search_offers_albums_and_eps_without_importing(ctl):
    ctl.catalog.add("Band", "S", "Dim & Kingdoms", "", "words")
    ctl.genius.artists = [{"id": 1, "name": "Band Aid"}, {"id": 9, "name": "Band"}]
    ctl.genius.album_pages = [
        [
            listed(3, "Undated"),
            listed(2, "Late ", 2005, "ep"),
            listed(4, "Hit", 2001, "single"),
            listed(5, "On Stage", 2002, "live"),
        ],
        [listed(1, "Dim and Kingdoms", 1999)],
    ]
    found = []
    ctl.albumsFound.connect(lambda artist, albums: found.append((artist, albums)))
    ctl._run_list_albums("band")
    assert found == [
        (
            "Band",
            [
                {**choice(1, "Dim and Kingdoms", "1999"), "stored": True},
                choice(2, "Late", "2005", "ep"),
                choice(3, "Undated"),
            ],
        )
    ]
    assert len(stored(ctl)) == 1


def test_editions_are_hidden_only_when_the_album_is_still_listed():
    names = [
        "Load (Remastered Deluxe Box Set)",
        "Load",
        "Solo (Deluxe Edition)",
        "Solo [2020 Remaster]",
        "Tongue",
        "Tongue (Swedish Version)",
        "Self Titled",
        "Self Titled",
    ]
    albums = [choice(i, name) for i, name in enumerate(names)]
    albums.append(choice(8, "Load (Japanese Edition)", kind="ep"))
    assert [a["id"] for a in _drop_editions(albums)] == [1, 2, 4, 5, 6, 7, 8]


def test_artist_search_handles_namesakes(ctl):
    names = ["Martyr Defiled", "Martyr (QC)", "Martyr (FRA)", "martyr"]
    ctl.genius.artists = [{"id": i, "name": n} for i, n in enumerate(names)]

    def find(text):
        found, others = ctl._find_artist(text)
        return found["name"], others

    assert find("martyr") == ("Martyr (QC)", ["Martyr (FRA)", "martyr"])
    assert find("martyr (fra)") == ("Martyr (FRA)", ["Martyr (QC)", "martyr"])
    assert find("martyr defild") == ("Martyr Defiled", [])


def test_artist_search_reports_when_nothing_is_found(ctl):
    ctl._run_list_albums("Ghost")
    ctl.genius.artists = [{"id": 9, "name": "Band"}]
    ctl.genius.album_pages = [[]]
    ctl._run_list_albums("Band")
    assert ctl.statuses == [
        "Artist not found: Ghost",
        "No albums or EPs found for: Band",
    ]


def test_import_takes_only_chosen_albums_and_survives_a_failure(ctl):
    ctl.catalog.add("Band", "Old", "Dim & Kingdoms", "", "words")
    ctl.genius.add_album(1, "Dim and Kingdoms", [FakeSong("X")])
    ctl.genius.add_album(2, "Unwanted", [FakeSong("Y")])
    ctl.genius.pages = {"X": "x", "Y": "y"}
    ctl._run_import_albums("Band", [choice(404, "Gone"), choice(1, "Dim and Kingdoms")])
    assert stored(ctl) == {
        ("Band", "Dim & Kingdoms", "Old"): "words",
        ("Band", "Dim & Kingdoms", "X"): "x",
    }
    assert ctl.statuses[-1] == "Band: 1 new, 1 albums could not be imported"


def test_update_song_never_swaps_in_another_song(ctl):
    ctl.catalog.add("Band", "Rare", "Alb", "2000", "mine")
    ctl.genius.search_result = FakeSong("Big Hit", "other words")
    ctl._run_update_song("Band", "Rare", "Alb")
    assert stored(ctl) == {("Band", "Alb", "Rare"): "mine"}
    assert ctl.statuses == ["Not found: Rare"]


def test_update_song_uses_genius_id_and_keeps_album(ctl):
    ctl.catalog.add("Band", "Old Name", "Alb", "2000", "old", track=3, genius_id=7)
    ctl.genius.songs_by_id[7] = FakeSong(
        "New Name", "new", album={"name": "Greatest Hits"}, id=7
    )
    ctl._run_update_song("Band", "Old Name", "Alb")
    assert stored(ctl) == {("Band", "Alb", "New Name"): "new"}
    entry = ctl.catalog.get("Band", "New Name", "Alb")
    assert (entry["track"], entry["year"]) == (3, "2000")


def test_update_moves_single_to_its_album(ctl):
    ctl.catalog.add("Band", "S", "Songs", "", "old", genius_id=7)
    ctl.genius.songs_by_id[7] = FakeSong("S", "new", album={"name": "Alb"}, id=7)
    ctl._run_update_song("Band", "S", "Songs")
    assert stored(ctl) == {("Band", "Alb", "S"): "new"}


def test_update_does_not_move_onto_edited_song(ctl):
    ctl.catalog.add("Band", "S", "Songs", "", "old", genius_id=7)
    ctl.catalog.add("Band", "S", "Alb", "", "my edit", edited=True)
    ctl.genius.songs_by_id[7] = FakeSong("S", "new", album={"name": "Alb"}, id=7)
    before = stored(ctl)
    ctl._run_update_song("Band", "S", "Songs")
    assert stored(ctl) == before
    ctl._run_update_artist("Band", {"Songs": [("Band", "S")]})
    assert stored(ctl) == before


def test_update_after_import_does_not_duplicate_album(ctl):
    ctl.genius.add_album(1, "Dim & Kingdoms", [FakeSong("S")])
    ctl.genius.pages = {"S": "v1"}
    ctl._run_import_albums("Band", [choice(1, "Dim and Kingdoms")])
    ctl.genius.pages = {"S": "v2"}
    ctl._run_update_album("Band", "Dim and Kingdoms")
    ctl._run_search_album("band", "dim & kingdoms")
    assert stored(ctl) == {("Band", "Dim and Kingdoms", "S"): "v2"}


def test_unreadable_page_fails_and_is_retried(ctl):
    ctl.genius.add_album(1, "Alb", [FakeSong("S", lyrics_updated_at=5)])
    ctl._run_search_album("Band", "Alb")
    assert ctl.statuses[-1] == "Alb: 1 failed"
    assert stored(ctl) == {}
    ctl.genius.pages = {"S": "words"}
    ctl._run_search_album("Band", "Alb")
    assert stored(ctl) == {("Band", "Alb", "S"): "words"}


def test_already_empty_song_is_refetched_despite_same_stamp(ctl):
    ctl.catalog.add("Band", "S", "Alb", "", "", lyrics_updated_at=5)
    ctl.genius.add_album(1, "Alb", [FakeSong("S", lyrics_updated_at=5)])
    ctl.genius.pages = {"S": "words"}
    ctl._run_update_album("Band", "Alb")
    assert stored(ctl) == {("Band", "Alb", "S"): "words"}


def test_instrumental_is_stored_empty_without_failure(ctl):
    ctl.genius.add_album(1, "Alb", [FakeSong("S", instrumental=True)])
    ctl._run_search_album("Band", "Alb")
    assert stored(ctl) == {("Band", "Alb", "S"): ""}
    assert ctl.statuses[-1] == "Alb: 1 new"


def test_edited_lyrics_survive_every_batch_path(ctl):
    ctl.catalog.add("Band", "S", "Alb", "", "orig")
    ctl.catalog.add("Band", "One", "Songs", "", "orig", genius_id=7)
    for title, album in (("S", "Alb"), ("One", "Songs")):
        ctl._current = ctl.catalog.get("Band", title, album)
        ctl.start_edit()
        ctl.save_edit("my edit")
    ctl.genius.add_album(1, "Alb", [FakeSong("S")])
    ctl.genius.pages = {"S": "genius"}
    ctl.genius.songs_by_id[7] = FakeSong("One", "genius")
    ctl.genius.search_result = FakeSong("S", "genius", album={"name": "Alb"})
    ctl._run_update_album("Band", "Alb")
    ctl._run_search_song("Band", "S")
    ctl._run_update_artist("Band", {"Alb": [("Band", "S")], "Songs": [("Band", "One")]})
    assert set(stored(ctl).values()) == {"my edit"}
    assert ctl.statuses[-1] == "Band: 2 edited kept"


def test_updating_edited_song_asks_then_replaces(ctl):
    ctl.catalog.add("Band", "S", "Alb", "", "my edit", genius_id=7, edited=True)
    ctl._expanded, ctl._expanded_albums = {"band"}, {("band", "alb")}
    ctl.refresh()
    assert "You edited" in ctl.update_prompt(2)
    ctl.genius.songs_by_id[7] = FakeSong("S", "genius", id=7)
    ctl._run_update_song("Band", "S", "Alb")
    assert stored(ctl) == {("Band", "Alb", "S"): "genius"}
    assert ctl.update_prompt(2) == ""


def test_worker_failure_clears_busy_and_reports(ctl):
    ctl.catalog.add("Band", "One", "Songs", "", "old", genius_id=7)
    ctl.genius.songs_by_id[7] = FakeSong("One", "new")
    ctl._set_busy(True)
    with mock.patch.object(ctl.catalog, "_save", side_effect=OSError("disk full")):
        ctl._work(ctl._run_update_artist, "Band", {"Songs": [("Band", "One")]})
    assert ctl._busy is False
    assert "disk full" in ctl.errors[0]


def test_toggle_keeps_selection_on_toggled_row(ctl):
    for artist in "ABC":
        ctl.catalog.add(artist, "s", "x", "", "l")
    ctl._current = ctl.catalog.get("A", "s", "x")
    ctl.refresh()
    indexes = []
    ctl.currentIndexChanged.connect(lambda i, _c: indexes.append(i))
    ctl.toggle(2)
    assert indexes[-1] == 2


def test_names_match_across_spellings():
    assert _norm("Mind’s Mirrors") == _norm("Mind's Mirrors")
    assert _norm("Ænima") == _norm("ænima")
    assert _norm("!!!") == "!!!"
    hits = [
        {"name": "Alb (Live)", "artist": {"name": "Band"}},
        {"name": "Alb (Deluxe Edition)", "artist": {"name": "Band (SWE)"}},
    ]
    assert _pick_album(hits, "Band", "Alb", exact=True) is hits[1]
    assert _pick_album(hits, "Band", "Nope", exact=False) is None
    assert _pick_album(hits, "Band", "al", exact=False) is hits[0]


def show_all(ctl):
    ctl._expanded = {e["artist"].lower() for e in ctl.catalog.all_entries()}
    ctl._expanded_albums = {
        (e["artist"].lower(), e["album"].lower()) for e in ctl.catalog.all_entries()
    }
    ctl.refresh()


def row_of(ctl, kind, name):
    return next(
        i
        for i, row in enumerate(ctl._model._rows)
        if (row["kind"], row["name"]) == (kind, name)
    )


@pytest.mark.parametrize(
    ("kind", "name", "left"),
    [
        ("song", "One", {"Two", "Three", "Four"}),
        ("album", "Alb", {"Three", "Four"}),
        ("artist", "Band", {"Four"}),
    ],
)
def test_remove_deletes_only_what_was_confirmed(ctl, tmp_path, kind, name, left):
    ctl.catalog.add("Band", "One", "Alb", "", "l")
    ctl.catalog.add("Band", "Two", "Alb", "", "l")
    ctl.catalog.add("Band", "Three", "Other", "", "l")
    ctl.catalog.add("Else", "Four", "Alb", "", "l")
    show_all(ctl)
    assert ctl.remove_prompt(row_of(ctl, kind, name)).startswith("Remove")
    assert len(ctl.catalog) == 4
    ctl.remove_confirmed()
    on_disk = Catalog(tmp_path / "catalog.json").all_entries()
    assert {e["title"] for e in on_disk} == left


def test_filter_opens_matches_and_hides_the_rest(ctl):
    ctl.catalog.add("Band", "Needle", "Alb", "", "l")
    ctl.catalog.add("Else", "Hay", "Stack", "", "l")
    ctl.set_filter(" NEEDLE ")
    assert [row["name"] for row in ctl._model._rows] == ["Band", "Alb", "Needle"]
    ctl.set_filter("")
    assert [row["name"] for row in ctl._model._rows] == ["Band", "Else"]


def test_save_lyrics_writes_the_shown_song(ctl, tmp_path):
    ctl.catalog.add("Band", "S", "Alb", "", "čšž words")
    show_all(ctl)
    ctl.click(row_of(ctl, "song", "S"))
    target = tmp_path / "S.txt"
    ctl.save_lyrics_to(QUrl.fromLocalFile(str(target)).toString())
    assert target.read_text(encoding="utf-8") == "čšž words"


def test_selection_and_font_size_survive_restart(ctl, tmp_path):
    ctl.catalog.add("Band", "S", "Alb", "", "words")
    show_all(ctl)
    ctl.click(row_of(ctl, "song", "S"))
    size = ctl.change_lyrics_size(2)
    ctl.shutdown()
    again = Controller(CatalogModel(), tmp_path / "catalog.json")
    shown = []
    again.songLoaded.connect(shown.append)
    again.start()
    assert shown[-1]["title"] == "S"
    assert again.change_lyrics_size(0) == size


def test_unchanged_lyrics_are_not_downloaded_again(ctl):
    ctl.catalog.add("Band", "Same", "Alb", "", "old", lyrics_updated_at=5)
    ctl.catalog.add("Band", "Newer", "Alb", "", "old", lyrics_updated_at=5)
    ctl.genius.add_album(
        1,
        "Alb",
        [FakeSong("Same", lyrics_updated_at=5), FakeSong("Newer", lyrics_updated_at=6)],
    )
    with mock.patch.object(ctl.genius, "lyrics", return_value="new") as fetch:
        ctl._run_update_album("Band", "Alb")
    fetch.assert_called_once_with(song_url="Newer")
    assert ctl.statuses[-1] == "Alb: 1 changed (Newer)"
