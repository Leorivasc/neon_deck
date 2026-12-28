import os
import shutil
import sqlite3

import pytest
from conftest import AIRSONIC, make_song

from neondeck_server import manage, scanner
from neondeck_server.db import Database, DatabaseError
from neondeck_server.scanner import ScanError, Scanner, process_lock
from neondeck_server.tags import Tags, _asf_picture, _year, read_tags


def rows(database, where="1=1"):
    with database.connect() as conn:
        return {row["path"]: dict(row) for row in conn.execute(
            f"SELECT * FROM media_file WHERE {where}")}


def test_reads_tags_and_folder_details(library):
    items = rows(library)
    song = items["The Ñandú/Canción/b.wav"]
    assert (song["title"], song["track"], song["year"], song["genre"]) == ("Dos", 2, 1999, "Rock")
    assert (song["album_artist"], song["duration"]) == ("The Ñandú", 1)
    album = items["The Ñandú/Canción"]
    assert (album["is_album"], album["cover"]) == (1, "The Ñandú/Canción/cover.jpg")
    assert items["Árbol/Verde"]["cover"] == "Árbol/Verde/01 - Hoja.wav"
    assert "sin musica" not in items


def test_guesses_from_path_without_tags(library):
    song = rows(library)["Árbol/Verde/01 - Hoja.wav"]
    assert (song["title"], song["track"]) == ("Hoja", 1)
    assert (song["album"], song["artist"]) == ("Verde", "Árbol")


@pytest.mark.parametrize("name,title,track", [
    ("99 Luftballons", "Luftballons", 99), ("1979", "1979", None), ("03. Tres", "Tres", 3),
    ("2001 Odisea", "2001 Odisea", None), ("Tema", "Tema", None)])
def test_title_from_file_name(name, title, track):
    tags = Tags()
    scanner.apply_path_defaults(tags, f"{name}.mp3")
    assert (tags.title, tags.track) == (title, track)


def test_rescan_reads_only_changes(library, music, monkeypatch):
    before = rows(library)
    read = []
    monkeypatch.setattr(scanner, "read_tags", lambda path: read.append(path.name) or read_tags(path))
    summary = Scanner(library).run()
    assert read == [] and (summary.songs, summary.added, summary.updated) == (5, 0, 0)
    assert rows(library) == before

    path = music / "The Ñandú" / "Canción" / "b.wav"
    make_song(path, title="Cambiada", artist="The Ñandú", album="Canción")
    os.utime(path, (1, 1))
    summary = Scanner(library).run()
    assert read == ["b.wav"] and summary.updated == 1
    after = rows(library)["The Ñandú/Canción/b.wav"]
    assert after["title"] == "Cambiada"
    assert after["id"] == before["The Ñandú/Canción/b.wav"]["id"]


def test_deleted_file_is_marked_and_returns_with_same_id(library, music):
    path = music / "The Ñandú" / "Canción" / "b.wav"
    hidden = music.parent / "b.wav"
    before = rows(library)
    path.rename(hidden)
    assert Scanner(library).run().missing == 1
    assert rows(library, "present = 0").keys() == {"The Ñandú/Canción/b.wav"}
    hidden.rename(path)
    Scanner(library).run()
    assert rows(library)["The Ñandú/Canción/b.wav"] == before["The Ñandú/Canción/b.wav"]


def test_deleted_album_disappears(library, music):
    shutil.rmtree(music / "Árbol")
    Scanner(library).run()
    with library.connect() as conn:
        assert [r["name"] for r in conn.execute("SELECT name FROM album WHERE present")] == ["Canción"]
        assert not conn.execute("SELECT present FROM artist WHERE name = 'Árbol'").fetchone()[0]


@pytest.mark.parametrize("empty", [True, False])
def test_unmounted_root_keeps_library(library, music, empty):
    music.rename(music.parent / "elsewhere")
    if empty:
        music.mkdir()
    summary = Scanner(library).run()
    assert summary.missing == 0 and "Skipped" in summary.problems[-1]
    assert not rows(library, "present = 0")


def test_unreadable_folder_keeps_its_songs(library, music, monkeypatch):
    real = os.scandir

    def scandir(path):
        if str(path).endswith("Verde"):
            raise PermissionError("denied")
        return real(path)
    monkeypatch.setattr(os, "scandir", scandir)
    summary = Scanner(library).run()
    assert summary.missing == 0 and len(summary.problems) == 1
    assert not rows(library, "present = 0")
    assert rows(library)["Árbol/Verde"]["cover"]


def test_damaged_file_does_not_stop_scan(library, music):
    (music / "roto.mp3").write_bytes(b"not audio")
    summary = Scanner(library).run()
    assert summary.added == 1 and "roto.mp3" in summary.problems[0]
    assert rows(library)["roto.mp3"]["title"] == "roto"


def test_link_loop_ends(library, music):
    try:
        os.symlink(music, music / "Árbol" / "bucle", target_is_directory=True)
    except OSError:
        pytest.skip("Symbolic links are not allowed here")
    assert Scanner(library).run().songs == 5


def test_only_one_scan_at_a_time(library):
    with process_lock(library.path.with_name("scan.lock")):
        with pytest.raises(ScanError):
            Scanner(library).run()
    Scanner(library).run()


def test_folder_rules(library, music):
    for path in (music, music / "Árbol", music.parent):
        with pytest.raises(manage.ManageError, match="overlaps"):
            manage.add_folder(library, str(path))
    with pytest.raises(manage.ManageError, match="not found"):
        manage.add_folder(library, str(music / "nada"))


def test_m3u_import(library, music):
    file = music / "lista.m3u"
    file.write_text("#EXTM3U\nsuelta.wav\nThe Ñandú\\Canción\\b.wav\nnada.mp3\n", encoding="utf-8")
    assert manage.import_m3u(library, str(file), "leo") == (2, ["nada.mp3"])


def test_newer_database_is_refused(tmp_path):
    path = tmp_path / "x.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    with pytest.raises(DatabaseError, match="newer"):
        Database(path)


def test_small_parsers():
    assert [_year([v]) for v in ("1999-01-02", "19990102", "abc", "12")] == [1999, 1999, None, None]
    picture = b"\x03" + (4).to_bytes(4, "little") + "image/png\0\0".encode("utf-16-le") + b"DATA"
    assert _asf_picture(picture) == b"DATA"


@pytest.mark.skipif(not AIRSONIC.is_dir(), reason="Airsonic Advanced is not checked out")
def test_airsonic_sample_music(database):
    media = AIRSONIC / "airsonic-main/src/test/resources/MEDIAS"
    for name in ("Music", "Music2", "Music3"):
        manage.add_folder(database, str(media / name))
    summary = Scanner(database).run()
    assert not summary.problems
    songs = rows(database, "is_dir = 0")
    assert {"flac", "ogg", "mp3"} <= {song["suffix"] for song in songs.values()}
    flac = next(s for path, s in songs.items() if "01 - Bach" in path)
    assert flac["album_artist"] and flac["album"] and flac["track"] == 1 and flac["title"]
