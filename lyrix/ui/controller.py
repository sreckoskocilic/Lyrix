"""Controller: catalog tree, lyrics display, Genius searches and batch actions.

Worker threads touch only the catalog (which locks internally) and report back
through signals, so every model mutation happens on the GUI thread.
"""

from __future__ import annotations

import difflib
import html
import logging
import os
import re
import threading
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QObject, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication

from ..catalog import (
    _SORT_LAST,
    CATALOG_PATH,
    SONGS_CATEGORY,
    Catalog,
    _extract_name,
    _release_year,
    _year_sort,
)
from . import state
from .models import CatalogModel, Node
from .theme import (
    LYRICS_SIZE_DEFAULT,
    LYRICS_SIZE_MAX,
    LYRICS_SIZE_MIN,
    PALETTE,
)

_log = logging.getLogger(__name__)

# Album names that stand for "not on an album" and must never be searched as one.
_PSEUDO_ALBUMS = {"", SONGS_CATEGORY.lower()}
_LISTED_TYPES = {"album", "ep"}
_FUZZY_THRESHOLD = 0.6
_FUZZY_MIN_QUERY = 3
_PARENTHETICAL = re.compile(r"\s*\([^)]*\)")
_EDITION = re.compile(
    r"\s*[(\[][^)\]]*\b(?:deluxe|edition|remaster(?:ed)?|expanded|anniversary|reissue|bonus)\b[^)\]]*[)\]]",
    re.IGNORECASE,
)
_PLACEHOLDER = "← Odaberi pjesmu iz kataloga"


def _fuzzy_match(query: str, text: str) -> bool:
    return (
        difflib.SequenceMatcher(None, query, text, autojunk=False).ratio()
        >= _FUZZY_THRESHOLD
    )


def _norm(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text.replace("&", " and ")).casefold()
    return "".join(c for c in folded if c.isalnum()) or text.lower().strip()


def _norm_artist(name: str) -> str:
    return _norm(_PARENTHETICAL.sub("", name) or name)


def _pick_album(
    hits: list[dict], artist: str, album: str, *, exact: bool
) -> dict | None:
    want_artist, want = _norm_artist(artist), _norm(album)
    by_artist = [
        h
        for h in hits
        if _norm_artist(_extract_name(h.get("artist"), "")) == want_artist
    ]
    for hit in by_artist:
        if _norm(hit["name"]) == want:
            return hit
    base = _norm(_EDITION.sub("", album))
    for hit in by_artist:
        if _norm(_EDITION.sub("", hit["name"])) == base:
            return hit
    if exact:
        return None
    for hit in by_artist:
        name = _norm(hit["name"])
        if want in name or _fuzzy_match(want, name):
            return hit
    return None


def _drop_editions(albums: list[dict]) -> list[dict]:
    """Hide deluxe, remastered and similar versions of an album already listed."""

    def base(album: dict) -> tuple[str, str]:
        return album["type"], _norm(_EDITION.sub("", album["name"]))

    seen = {base(a) for a in albums if not _EDITION.search(a["name"])}
    kept = []
    for album in albums:
        if _EDITION.search(album["name"]):
            if base(album) in seen:
                continue
            seen.add(base(album))
        kept.append(album)
    return kept


def _is_section(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith("[") and stripped.endswith("]")


def _lyrics_html(text: str, size: int, line_height: float) -> str:
    """Render lyrics as paragraphs so section headers get their own colour.

    Qt's rich text has no line-height, so the spacing is a per-paragraph margin.
    """
    gap = max(0, round(size * (line_height - 1)))
    body = PALETTE["text"]
    section = PALETTE["section"]
    small = max(LYRICS_SIZE_MIN, size - 2)
    parts = []
    for line in text.splitlines():
        if _is_section(line):
            style = f"color:{section}; font-size:{small}px;"
        else:
            style = f"color:{body}; font-size:{size}px;"
        content = html.escape(line) or "&nbsp;"
        parts.append(f'<p style="margin:0 0 {gap}px 0; {style}">{content}</p>')
    return "".join(parts)


def _build_track_entries(
    tracks, artist_name: str, album_name: str, album_year: str
) -> list[dict]:
    """Build catalog entry dicts from a Genius album tracks list."""
    entries = []
    for num, track in tracks:
        body = _song_body(track)
        entries.append(
            {
                "artist": artist_name,
                "title": track.title.strip(),
                "album": album_name,
                "year": album_year,
                "lyrics": track.to_text(),
                "track": num if isinstance(num, int) else 0,
                "genius_id": body.get("id"),
                "lyrics_updated_at": body.get("lyrics_updated_at"),
            }
        )
    return entries


def _song_body(song) -> dict:
    # lyricsgenius keeps the raw API fields (id, lyrics_updated_at) only here.
    return getattr(song, "_body", None) or {}


@dataclass
class _SyncResult:
    changed: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)

    def extend(self, other: _SyncResult) -> None:
        self.changed += other.changed
        self.added += other.added
        self.failed += other.failed
        self.kept += other.kept

    def summary(self, name: str) -> str:
        parts = []
        if self.changed:
            parts.append(f"{len(self.changed)} changed ({', '.join(self.changed)})")
        if self.added:
            parts.append(f"{len(self.added)} new")
        if self.failed:
            parts.append(f"{len(self.failed)} failed")
        if self.kept:
            parts.append(f"{len(self.kept)} edited kept")
        return f"{name}: " + (", ".join(parts) or "no changes")


class Controller(QObject):
    statusChanged = Signal(str)
    countsChanged = Signal(str)
    busyChanged = Signal(bool)
    songLoaded = Signal(dict)
    errorRaised = Signal(str, str)
    geniusReady = Signal(bool)
    currentIndexChanged = Signal(int, bool)
    editingChanged = Signal(bool)
    albumsFound = Signal(str, list)

    _refreshRequested = Signal()
    _showRequested = Signal(str, str, str)

    def __init__(self, model: CatalogModel, path: Path = CATALOG_PATH) -> None:
        super().__init__()
        self._model = model
        self.catalog = Catalog(path)
        self.genius = self._create_genius_client()

        saved = state.read_state()
        self._filter = ""
        self._expanded: set[str] = {
            raw.lower().strip()
            for raw in (saved.get("expanded_artists") or [])
            if isinstance(raw, str)
        }
        self._expanded_albums: set[tuple[str, str]] = {
            (parts[0], parts[1])
            for raw in (saved.get("expanded_albums") or [])
            if isinstance(raw, str) and len(parts := raw.split("\t")) == 2
        }
        self._current: dict | None = None
        self._pending_restore: dict | None = saved.get("last_selected") or None
        if self._pending_restore:
            self._expanded.add(self._pending_restore.get("artist", "").lower().strip())
            self._expanded_albums.add(
                (
                    self._pending_restore.get("artist", "").lower().strip(),
                    self._pending_restore.get("album", "").lower().strip(),
                )
            )
        self._pending_remove: dict | None = None
        self._editing = False
        self._busy = False
        self._closing = False
        size = saved.get("lyrics_size")
        self._lyrics_size = (
            size
            if isinstance(size, int) and LYRICS_SIZE_MIN <= size <= LYRICS_SIZE_MAX
            else LYRICS_SIZE_DEFAULT
        )

        self._refreshRequested.connect(self.refresh)
        self._showRequested.connect(self._show_key)

    # ── Genius ────────────────────────────────────────────────────────────────

    def _create_genius_client(self):
        token = os.getenv("GENIUS_TOKEN", "").strip()
        if not token:
            return None
        from lyricsgenius import Genius

        return Genius(token, timeout=10, retries=2)

    def _require_genius(self) -> bool:
        if self.genius is None:
            self.errorRaised.emit(
                "Genius", "GENIUS_TOKEN is missing, so Genius searches are disabled."
            )
            return False
        return True

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    @Slot()
    def start(self) -> None:
        self.geniusReady.emit(self.genius is not None)
        self.refresh()

    @Slot()
    def shutdown(self) -> None:
        self._closing = True
        patch: dict[str, object] = {
            "expanded_artists": sorted(self._expanded),
            "expanded_albums": sorted(
                f"{artist}\t{album}" for artist, album in self._expanded_albums
            ),
            "lyrics_size": self._lyrics_size,
        }
        if self._current:
            patch["last_selected"] = {
                "artist": self._current["artist"],
                "title": self._current["title"],
                "album": self._current.get("album", ""),
            }
        state.write_state(patch)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        if busy and self._editing:
            self.cancel_edit()
        self.busyChanged.emit(busy)

    def _idle(self) -> None:
        self._busy = False
        self.busyChanged.emit(False)

    # ── Tree ──────────────────────────────────────────────────────────────────

    @Slot(str)
    def set_filter(self, text: str) -> None:
        self._filter = text.strip().lower()
        self.refresh()

    @Slot()
    def refresh(self, center: bool = True) -> None:
        self.catalog.reload()
        raw_entries = self.catalog.all_entries()
        total = len(raw_entries)

        keyed = [
            (
                e,
                e["artist"].lower().strip(),
                e["title"].lower().strip(),
                (e.get("album") or "").lower().strip(),
            )
            for e in raw_entries
        ]
        artist_total = len({t[1] for t in keyed})

        if self._filter:
            use_fuzzy = len(self._filter) >= _FUZZY_MIN_QUERY
            keyed = [
                t
                for t in keyed
                if self._filter in t[1]
                or self._filter in t[2]
                or self._filter in t[3]
                or (
                    use_fuzzy
                    and (
                        _fuzzy_match(self._filter, t[1])
                        or _fuzzy_match(self._filter, t[2])
                        or _fuzzy_match(self._filter, t[3])
                    )
                )
            ]

        canon_year: dict[tuple, str] = {}
        tagged = []
        for entry, al, tl, alb in keyed:
            bucket = (al, alb)
            if not canon_year.get(bucket):
                canon_year[bucket] = entry.get("year", "")
            tagged.append((entry, al, tl, alb, bucket))

        tagged.sort(
            key=lambda x: (
                x[1],
                _year_sort(canon_year.get(x[4], "")),
                x[3],
                x[0].get("track") or _SORT_LAST,
                x[2],
            )
        )

        artist_counts = Counter(t[1] for t in tagged)
        album_counts = Counter(t[4] for t in tagged)

        rows: list[Node] = []
        seen_artists: set[str] = set()
        seen_albums: set[tuple] = set()
        filtering = bool(self._filter)

        for entry, al, _tl, _alb, bucket in tagged:
            artist = entry["artist"] or "Unknown Artist"
            album = entry.get("album") or SONGS_CATEGORY
            year = canon_year.get(bucket, "")
            # A filter is a search: open everything it matched.
            artist_open = filtering or al in self._expanded
            album_open = filtering or bucket in self._expanded_albums

            if al not in seen_artists:
                seen_artists.add(al)
                rows.append(
                    {
                        "kind": "artist",
                        "depth": 0,
                        "name": artist,
                        "meta": str(artist_counts[al]),
                        "num": "",
                        "expanded": artist_open,
                        "artist": artist,
                        "title": "",
                        "album": "",
                    }
                )
            if not artist_open:
                continue
            if bucket not in seen_albums:
                seen_albums.add(bucket)
                # Pad to two digits so the year column lines up across albums.
                count = str(album_counts[bucket]).rjust(2)
                rows.append(
                    {
                        "kind": "album",
                        "depth": 1,
                        "name": album,
                        "meta": f"{year} · {count}" if year else count,
                        "num": "",
                        "expanded": album_open,
                        "artist": artist,
                        "title": "",
                        "album": entry.get("album") or "",
                    }
                )
            if not album_open:
                continue
            track = entry.get("track", 0)
            rows.append(
                {
                    "kind": "song",
                    "depth": 2,
                    "name": entry["title"],
                    "meta": "",
                    "num": str(track) if track else "",
                    "expanded": False,
                    "artist": entry["artist"],
                    "title": entry["title"],
                    "album": entry.get("album") or "",
                }
            )

        self._model.set_rows(rows)
        if not filtering:
            # Drop artists/albums that no longer exist. Never do this while
            # filtering: the filtered-out ones are hidden, not gone.
            self._expanded &= {t[1] for t in tagged}
            self._expanded_albums &= {t[4] for t in tagged}

        if self._filter:
            shown = sum(1 for r in rows if r["kind"] == "song")
            self.countsChanged.emit(f"{shown} of {total} songs")
        else:
            self.countsChanged.emit(f"{artist_total} artists · {total} songs")

        self._restore_selection(center)

    def _restore_selection(self, center: bool) -> None:
        restore = self._pending_restore
        self._pending_restore = None
        if restore is None and self._current:
            restore = {
                "artist": self._current["artist"],
                "title": self._current["title"],
                "album": self._current.get("album", ""),
            }
        if restore is None:
            if self._current is None:
                self.cancel_edit()
                self._show_placeholder()
            return
        entry = self.catalog.get(
            restore.get("artist", ""),
            restore.get("title", ""),
            restore.get("album", ""),
        )
        if entry is None:
            self._current = None
            self.cancel_edit()
            self._show_placeholder()
            return
        self._current = entry
        self._emit_song(entry)
        index = self._model.index_of_song(
            entry["artist"], entry["title"], entry.get("album", "")
        )
        self.currentIndexChanged.emit(index, center)

    @Slot(int)
    def toggle(self, index: int) -> None:
        row = self._model.row_at(index)
        if row is None:
            return
        if row["kind"] == "artist":
            name = str(row["artist"]).lower().strip()
            if name in self._expanded:
                self._expanded.discard(name)
            else:
                self._expanded.add(name)
            self.refresh(center=False)
            self.currentIndexChanged.emit(index, False)
        elif row["kind"] == "album":
            bucket = (
                str(row["artist"]).lower().strip(),
                str(row["album"]).lower().strip(),
            )
            if bucket in self._expanded_albums:
                self._expanded_albums.discard(bucket)
            else:
                self._expanded_albums.add(bucket)
            self.refresh(center=False)
            self.currentIndexChanged.emit(index, False)

    @Slot(int)
    def expand(self, index: int) -> None:
        row = self._model.row_at(index)
        if row is not None and not row["expanded"] and row["kind"] != "song":
            self.toggle(index)

    @Slot(int)
    def collapse(self, index: int) -> None:
        row = self._model.row_at(index)
        if row is not None and row["expanded"] and row["kind"] != "song":
            self.toggle(index)

    @Slot(int)
    def click(self, index: int) -> None:
        row = self._model.row_at(index)
        if row is None or row["kind"] != "song":
            return
        entry = self.catalog.get(
            str(row["artist"]), str(row["title"]), str(row["album"])
        )
        if entry is None:
            return
        if self._editing:
            self.cancel_edit()
        self._current = entry
        self._emit_song(entry)

    # ── Lyrics display ────────────────────────────────────────────────────────

    def _emit_song(self, entry: dict) -> None:
        # Rendering would swap the editor to rich text and Save would store HTML.
        if self._editing:
            return
        lyrics = entry.get("lyrics", "")
        self.songLoaded.emit(
            {
                "empty": False,
                "title": entry["title"],
                "lyrics": lyrics,
                "html": _lyrics_html(lyrics, self._lyrics_size, 1.30),
            }
        )

    def _show_placeholder(self) -> None:
        self.songLoaded.emit(
            {
                "empty": True,
                "title": "",
                "lyrics": "",
                "html": (
                    f'<p style="margin:0; color:{PALETTE["faint"]};">{_PLACEHOLDER}</p>'
                ),
            }
        )

    @Slot(str, str, str)
    def _show_key(self, artist: str, title: str, album: str) -> None:
        entry = self.catalog.get(artist, title, album)
        if entry is None:
            return
        self._current = entry
        self._emit_song(entry)

    @Slot(int, result=int)
    def change_lyrics_size(self, delta: int) -> int:
        size = max(LYRICS_SIZE_MIN, min(LYRICS_SIZE_MAX, self._lyrics_size + delta))
        if size != self._lyrics_size:
            self._lyrics_size = size
            if self._current is not None:
                self._emit_song(self._current)
        return self._lyrics_size

    # ── Edit ──────────────────────────────────────────────────────────────────

    @Slot()
    def start_edit(self) -> None:
        if self._current is None or self._busy:
            return
        self._editing = True
        self.editingChanged.emit(True)

    @Slot()
    def cancel_edit(self) -> None:
        if not self._editing:
            return
        self._editing = False
        self.editingChanged.emit(False)
        if self._current is not None:
            self._emit_song(self._current)

    @Slot(str)
    def save_edit(self, lyrics: str) -> None:
        if self._current is None:
            self.cancel_edit()
            return
        entry = self._current
        try:
            self.catalog.add(
                entry["artist"],
                entry["title"],
                entry.get("album", ""),
                entry.get("year", ""),
                lyrics,
                track=entry.get("track", 0),
                edited=bool(entry.get("edited")) or lyrics != entry.get("lyrics", ""),
            )
        except Exception as exc:
            self.errorRaised.emit(
                "Save Error", f"Could not save lyrics to catalog:\n{exc}"
            )
            return
        self._current = self.catalog.get(
            entry["artist"], entry["title"], entry.get("album", "")
        )
        self._editing = False
        self.editingChanged.emit(False)
        self.refresh()
        self.statusChanged.emit(f"Saved: {entry['title']}")

    # ── Clipboard & file ──────────────────────────────────────────────────────

    @Slot()
    def copy_lyrics(self) -> None:
        if self._current is None:
            return
        text = self._current.get("lyrics", "")
        if not text.strip():
            return
        QGuiApplication.clipboard().setText(text)
        self.statusChanged.emit("Copied to clipboard.")

    @Slot(str)
    def save_lyrics_to(self, url: str) -> None:
        if self._current is None:
            return
        lyrics = self._current.get("lyrics", "").strip()
        if not lyrics:
            self.errorRaised.emit("Save", "There are no lyrics to save.")
            return
        path = Path(QUrl(url).toLocalFile() or url)
        try:
            path.write_text(lyrics, encoding="utf-8")
        except OSError as exc:
            self.errorRaised.emit("Save Error", f"Could not write file:\n{exc}")
            return
        self.statusChanged.emit(f"Saved: {path.name}")

    # ── Remove ────────────────────────────────────────────────────────────────

    @Slot(int, result=str)
    def remove_prompt(self, index: int) -> str:
        row = self._model.row_at(index)
        self._pending_remove = None
        if row is None:
            return ""
        self._pending_remove = {
            "kind": str(row["kind"]),
            "artist": str(row["artist"]),
            "title": str(row["title"]),
            "album": str(row["album"]),
        }
        if row["kind"] == "song":
            return f'Remove "{row["title"]}" from catalog?'
        if row["kind"] == "album":
            count = len(self.catalog.find_album(str(row["artist"]), str(row["album"])))
            return f"Remove all {count} song(s) in this album from the catalog?"
        count = len(self.catalog.find_by_artist(str(row["artist"])))
        return f'Remove all {count} song(s) by "{row["artist"]}" from the catalog?'

    @Slot()
    def remove_confirmed(self) -> None:
        row = self._pending_remove
        self._pending_remove = None
        if row is None:
            return
        artist, title, album = row["artist"], row["title"], row["album"]
        kind = row["kind"]
        if kind == "song":
            self.catalog.remove(artist, title, album)
            if self._current and (
                self._current["artist"],
                self._current["title"],
                self._current.get("album", ""),
            ) == (artist, title, album):
                self._current = None
            self.statusChanged.emit(f"Removed: {title}")
        elif kind == "album":
            removed = self.catalog.remove_album(artist, album)
            self._expanded_albums.discard(
                (artist.lower().strip(), album.lower().strip())
            )
            self._current = None
            self.statusChanged.emit(f"Removed {removed} songs")
        else:
            artist_lower = artist.lower().strip()
            removed = self.catalog.remove_artist(artist)
            self._expanded_albums -= {
                key for key in self._expanded_albums if key[0] == artist_lower
            }
            self._current = None
            self.statusChanged.emit(f"Removed {removed} songs")
        self.refresh()

    # ── Genius search ─────────────────────────────────────────────────────────

    @Slot(str, str)
    def search_song(self, artist: str, song: str) -> None:
        artist, song = artist.strip(), song.strip()
        if self._busy or not self._require_genius():
            return
        if not artist:
            self.errorRaised.emit("Error", "Artist is required!")
            return
        if not song:
            self.errorRaised.emit("Error", "Song is required!")
            return
        self._set_busy(True)
        self.statusChanged.emit(f"Searching: {artist} — {song}…")
        self._spawn(self._run_search_song, artist, song)

    def _run_search_song(self, artist: str, song: str) -> None:
        ss = self.genius.search_song(song, artist)
        if not ss:
            self.statusChanged.emit(f"Not found: {song}")
            return
        title = ss.title.strip()
        album_data = getattr(ss, "album", {}) or {}
        album_name = (album_data.get("name") or "").strip() or SONGS_CATEGORY
        artist_name, album_name = self._stored_names(ss.artist, album_name)
        existing = self.catalog.get(artist_name, title, album_name) or {}
        if existing.get("edited"):
            self.statusChanged.emit(f"Already in catalog, your edit kept: {title}")
        else:
            self.catalog.add(
                artist_name,
                title,
                album_name,
                _release_year(album_data) or existing.get("year", ""),
                ss.to_text(),
                track=existing.get("track", 0),
                genius_id=_song_body(ss).get("id"),
            )
            self.statusChanged.emit(f"Found and imported: {title}")
        self._showRequested.emit(artist_name, title, album_name)
        self._refreshRequested.emit()

    @Slot(str, str)
    def search_album(self, artist: str, album: str) -> None:
        artist, album = artist.strip(), album.strip()
        if self._busy or not self._require_genius():
            return
        if not artist:
            self.errorRaised.emit("Error", "Artist is required!")
            return
        if not album:
            self.errorRaised.emit("Error", "Album is required!")
            return
        self._set_busy(True)
        self.statusChanged.emit(f"Searching: {artist} — {album}…")
        self._spawn(self._run_search_album, artist, album)

    def _run_search_album(self, artist: str, album: str) -> None:
        ss = self._find_album(artist, album, exact=False)
        if ss is None:
            self.statusChanged.emit(f"Album not found: {album}")
            return
        artist_name, album_name = self._stored_names(
            _extract_name(ss.artist, artist), ss.name.strip() or album
        )
        result = self._sync_album(ss, artist_name, album_name)
        self.statusChanged.emit(result.summary(album_name))
        self._refreshRequested.emit()

    @Slot(str)
    def search_artist(self, artist: str) -> None:
        artist = artist.strip()
        if self._busy or not self._require_genius():
            return
        if not artist:
            self.errorRaised.emit("Error", "Artist is required!")
            return
        self._set_busy(True)
        self.statusChanged.emit(f"Finding albums for: {artist}…")
        self._spawn(self._run_list_albums, artist)

    # ── Update ────────────────────────────────────────────────────────────────

    @Slot(int, result=str)
    def update_prompt(self, index: int) -> str:
        row = self._model.row_at(index)
        if row is None or row["kind"] != "song":
            return ""
        entry = self.catalog.get(
            str(row["artist"]), str(row["title"]), str(row["album"])
        )
        if not entry or not entry.get("edited"):
            return ""
        return f'You edited "{row["title"]}". Replace it with the Genius version?'

    @Slot(int)
    def update_selected(self, index: int) -> None:
        row = self._model.row_at(index)
        if row is None or not self._require_genius() or self._busy:
            return
        kind = row["kind"]
        if kind == "song":
            self._set_busy(True)
            self.statusChanged.emit(f"Updating: {row['title']}…")
            self._spawn(
                self._run_update_song,
                str(row["artist"]),
                str(row["title"]),
                str(row["album"]),
            )
        elif kind == "album":
            self._set_busy(True)
            self.statusChanged.emit(f"Updating album: {row['album']}…")
            self._spawn(self._run_update_album, str(row["artist"]), str(row["album"]))
        else:
            artist_name = str(row["artist"])
            album_map: dict[str, list] = {}
            for entry in self.catalog.find_by_artist(artist_name):
                album_map.setdefault(entry.get("album") or "", []).append(
                    (entry["artist"], entry["title"])
                )
            if not album_map:
                return
            total = sum(len(songs) for songs in album_map.values())
            self._set_busy(True)
            self.statusChanged.emit(f"Updating {total} songs…")
            self._spawn(self._run_update_artist, artist_name, album_map)

    def _fetch_song_update(self, artist: str, title: str, album: str) -> dict | None:
        existing = self.catalog.get(artist, title, album) or {}
        genius_id = existing.get("genius_id")
        if genius_id:
            ss = self.genius.search_song(song_id=genius_id)
        else:
            ss = self.genius.search_song(title, artist)
            # Without an exact hit Genius returns some other song by the artist.
            if ss and _norm(ss.title) != _norm(title):
                ss = None
        if not ss:
            return None
        album_data = getattr(ss, "album", {}) or {}
        new_album, year = album, existing.get("year", "")
        if album.lower().strip() in _PSEUDO_ALBUMS and album_data.get("name"):
            _, new_album = self._stored_names(artist, album_data["name"].strip())
            year = _release_year(album_data) or year
        return {
            "artist": artist,
            "title": ss.title.strip(),
            "album": new_album,
            "year": year or _release_year(album_data),
            "lyrics": ss.to_text(),
            "track": existing.get("track", 0),
            "genius_id": _song_body(ss).get("id"),
            "lyrics_updated_at": existing.get("lyrics_updated_at"),
        }

    def _hits_other_edit(
        self, entry: dict, artist: str, title: str, album: str
    ) -> bool:
        """True when a renamed or moved song would land on another edited entry."""
        target = (entry["artist"], entry["title"], entry["album"])
        if Catalog._key(*target) == Catalog._key(artist, title, album):
            return False
        return bool((self.catalog.get(*target) or {}).get("edited"))

    def _run_update_song(self, artist: str, title: str, album: str) -> None:
        entry = self._fetch_song_update(artist, title, album)
        if entry is None:
            self.statusChanged.emit(f"Not found: {title}")
            return
        if self._closing:
            return
        if self._hits_other_edit(entry, artist, title, album):
            self.statusChanged.emit(f"Already in catalog, your edit kept: {title}")
            return
        existing = self.catalog.get(artist, title, album)
        # Write the replacement first: a failure then leaves the old entry
        # intact instead of losing the song.
        self.catalog.add_many([entry])
        new_title, new_album = entry["title"], entry["album"]
        # Keys ignore case: a case-only rename already overwrote the old entry.
        if Catalog._key(artist, new_title, new_album) != Catalog._key(
            artist, title, album
        ):
            self.catalog.remove(artist, title, album)
        if existing and existing.get("lyrics") == entry["lyrics"]:
            self.statusChanged.emit(f"{new_title}: no changes")
        else:
            self.statusChanged.emit(f"Updated: {new_title}")
        self._showRequested.emit(artist, new_title, new_album)
        self._refreshRequested.emit()

    def _stored_names(self, artist: str, album: str) -> tuple[str, str]:
        """Names the catalog already uses for this album, or the given ones."""
        want = (_norm_artist(artist), _norm(album))
        for entry in self.catalog.all_entries():
            stored_album = entry.get("album") or ""
            if (_norm_artist(entry["artist"]), _norm(stored_album)) == want:
                return entry["artist"], stored_album
        return artist, album

    def _find_album(self, artist: str, album: str, *, exact: bool):
        # Genius.search_album ignores the artist and falls back to the first hit.
        response = self.genius.search_all(f"{album} {artist}")
        hits = [
            hit["result"]
            for section in response["sections"]
            for hit in section["hits"]
            if hit["index"] == "album"
        ]
        hit = _pick_album(hits, artist, album, exact=exact)
        if hit is None:
            return None
        ss = self.genius.search_album(album_id=hit["id"], fetch_lyrics=False)
        return ss if ss and ss.tracks else None

    def _sync_album(
        self, ss, artist_name: str, album_name: str, year_fallback: str = ""
    ) -> _SyncResult:
        result = _SyncResult()
        stale = []
        for num, track in ss.tracks:
            if self._closing:
                break
            title = track.title.strip()
            body = _song_body(track)
            stamp = body.get("lyrics_updated_at")
            has_lyrics = body.get("lyrics_state") == "complete" and not body.get(
                "instrumental"
            )
            existing = self.catalog.get(artist_name, title, album_name)
            if existing and existing.get("edited"):
                result.kept.append(title)
                continue
            if (
                existing
                and stamp
                and existing.get("lyrics_updated_at") == stamp
                and (existing.get("lyrics") or not has_lyrics)
            ):
                continue
            if has_lyrics:
                try:
                    track.lyrics = self.genius.lyrics(song_url=body["url"]) or ""
                except Exception as exc:
                    _log.warning(
                        "Lyrics fetch failed for %s / %s: %s", artist_name, title, exc
                    )
                    result.failed.append(title)
                    continue
                if not track.lyrics.strip():
                    _log.warning("No lyrics on page: %s / %s", artist_name, title)
                    result.failed.append(title)
                    continue
            if existing and existing.get("lyrics") and not track.lyrics:
                _log.warning(
                    "Empty lyrics from Genius, keeping stored: %s / %s",
                    artist_name,
                    title,
                )
                continue
            stale.append((num, track, existing))
        entries = _build_track_entries(
            [(num, track) for num, track, _ in stale],
            artist_name,
            album_name,
            _release_year(ss) or year_fallback,
        )
        self.catalog.add_many(entries)
        for entry, (_, _, existing) in zip(entries, stale, strict=True):
            if not existing:
                result.added.append(entry["title"])
            elif existing.get("lyrics") != entry["lyrics"]:
                result.changed.append(entry["title"])
        if result.changed:
            _log.info("Lyrics changed in %s: %s", album_name, ", ".join(result.changed))
        return result

    def _update_album(self, artist: str, album: str) -> _SyncResult | None:
        ss = self._find_album(artist, album, exact=True)
        if ss is None:
            return None
        year = next(
            (
                e["year"]
                for e in self.catalog.find_album(artist, album)
                if e.get("year")
            ),
            "",
        )
        return self._sync_album(ss, artist, album, year)

    def _run_update_album(self, artist: str, album: str) -> None:
        result = self._update_album(artist, album)
        if result is None:
            self.statusChanged.emit(f"Album not found: {album}")
            return
        self.statusChanged.emit(result.summary(album))
        self._refreshRequested.emit()

    def _run_update_artist(self, artist: str, album_map: dict) -> None:
        total = _SyncResult()
        for album_name, songs in album_map.items():
            if self._closing:
                break
            self.statusChanged.emit(f"Updating: {artist} — {album_name or 'singles'}…")
            if album_name.lower() not in _PSEUDO_ALBUMS:
                try:
                    result = self._update_album(artist, album_name)
                except Exception as exc:
                    _log.warning(
                        "Album update failed for %s / %s: %s", artist, album_name, exc
                    )
                    total.failed += [title for _, title in songs]
                    continue
                if result is not None:
                    total.extend(result)
                    self._refreshRequested.emit()
                    continue
            # Singles and albums Genius has no page for fall back to per-song
            # lookups below.
            song_entries: list[dict] = []
            moved: list[tuple] = []
            for song_artist, title in songs:
                if self._closing:
                    break
                existing = self.catalog.get(song_artist, title, album_name) or {}
                if existing.get("edited"):
                    total.kept.append(title)
                    continue
                try:
                    entry = self._fetch_song_update(song_artist, title, album_name)
                except Exception as exc:
                    _log.warning(
                        "Song fetch failed for %s / %s: %s", song_artist, title, exc
                    )
                    total.failed.append(title)
                    continue
                if entry is None:
                    # Genius has no lyrics for it, and there were none to refresh.
                    if existing.get("lyrics"):
                        total.failed.append(title)
                    continue
                if self._hits_other_edit(entry, song_artist, title, album_name):
                    total.kept.append(title)
                    continue
                if Catalog._key(
                    song_artist, entry["title"], entry["album"]
                ) != Catalog._key(song_artist, title, album_name):
                    moved.append((song_artist, title, album_name))
                if existing.get("lyrics") != entry["lyrics"]:
                    total.changed.append(entry["title"])
                song_entries.append(entry)
            self.catalog.add_many(song_entries)
            if moved:
                self.catalog.remove_album_entries(moved)
            if song_entries:
                self._refreshRequested.emit()
        self.statusChanged.emit(total.summary(artist))
        self._refreshRequested.emit()

    # ── Artist import ─────────────────────────────────────────────────────────

    def _find_artist(self, artist: str) -> tuple[dict | None, list[str]]:
        """Best match, plus the other artists Genius lists under the same name."""
        response = self.genius.search(artist, per_page=20, type_="artist")
        hits = [
            hit["result"] for section in response["sections"] for hit in section["hits"]
        ]
        same = [h for h in hits if _norm_artist(h["name"]) == _norm_artist(artist)]
        found = next(iter(same or hits), None)
        # Genius tells namesakes apart by a suffix, e.g. "Martyr (QC)".
        if _PARENTHETICAL.search(artist):
            found = next((h for h in same if _norm(h["name"]) == _norm(artist)), found)
        return found, [h["name"].strip() for h in same if h is not found]

    def _run_list_albums(self, artist: str) -> None:
        found, namesakes = self._find_artist(artist)
        if found is None:
            self.statusChanged.emit(f"Artist not found: {artist}")
            return
        artist_name = found["name"].strip()
        stored = {
            (_norm_artist(a), _norm(alb))
            for a, alb in self.catalog.all_artist_album_pairs()
        }
        albums: dict[int, dict] = {}
        page = 1
        while page and not self._closing:
            data = self.genius.artist_albums(found["id"], per_page=50, page=page)
            for album in data["albums"]:
                if album.get("album_type") not in _LISTED_TYPES:
                    continue
                name = album["name"].strip()
                released = album.get("release_date_components") or {}
                albums[album["id"]] = {
                    "id": album["id"],
                    "type": album["album_type"],
                    "name": name,
                    "year": str(released.get("year") or ""),
                    "stored": (_norm_artist(artist_name), _norm(name)) in stored,
                }
            page = data.get("next_page")
        if self._closing:
            return
        if not albums:
            self.statusChanged.emit(f"No albums or EPs found for: {artist_name}")
            return
        releases = _drop_editions(
            sorted(albums.values(), key=lambda a: a["year"] or "9999")
        )
        message = f"{artist_name}: {len(releases)} releases found"
        if namesakes:
            message += f". Same name: {', '.join(namesakes)}"
        self.statusChanged.emit(message)
        self.albumsFound.emit(artist_name, releases)

    @Slot(str, "QVariantList")
    def import_albums(self, artist: str, albums: list[dict]) -> None:
        if self._busy or not albums or not self._require_genius():
            return
        self._set_busy(True)
        self._spawn(self._run_import_albums, artist, albums)

    def _run_import_albums(self, artist: str, albums: list[dict]) -> None:
        total = _SyncResult()
        unavailable = 0
        for i, album in enumerate(albums, 1):
            if self._closing:
                break
            name = album["name"]
            self.statusChanged.emit(f"[{i}/{len(albums)}] Importing: {name}…")
            try:
                ss = self.genius.search_album(
                    album_id=int(album["id"]), fetch_lyrics=False
                )
                if not ss or not ss.tracks:
                    unavailable += 1
                    continue
                result = self._sync_album(
                    ss, *self._stored_names(artist, name), album["year"]
                )
            except Exception as exc:
                _log.warning("Album import failed for %s / %s: %s", artist, name, exc)
                unavailable += 1
                continue
            total.extend(result)
            self._refreshRequested.emit()
        message = total.summary(artist)
        if unavailable:
            message += f", {unavailable} albums could not be imported"
        self.statusChanged.emit(message)
        self._refreshRequested.emit()

    # ── Threads ───────────────────────────────────────────────────────────────

    def _spawn(self, target, *args) -> None:
        threading.Thread(target=self._work, args=(target, *args), daemon=True).start()

    def _work(self, target, *args) -> None:
        try:
            target(*args)
        except Exception as exc:
            _log.exception("%s failed", target.__name__)
            self.statusChanged.emit("")
            self.errorRaised.emit("Error", f"The operation failed:\n{exc}")
        finally:
            self._idle()
