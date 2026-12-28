import os
import sqlite3

import pytest

from neondeck_server import backup, manage
from neondeck_server.db import SCHEMA, Database


def names(path):
    conn = sqlite3.connect(path)
    try:
        return [row[0] for row in conn.execute("SELECT name FROM user ORDER BY id")]
    finally:
        conn.close()


def test_backup_and_restore(library, config, tmp_path):
    folder = tmp_path / "copias ñ"
    saved = backup.create(library, folder)
    assert names(saved) == ["leo"] and os.listdir(folder) == [saved.name]
    if os.name == "posix":
        assert saved.stat().st_mode & 0o077 == 0
    manage.add_user(library, "ana", "x" * 10)

    with pytest.raises(manage.ManageError, match="Stop the server"):
        backup.restore(config.db_path, saved, folder)
    assert names(config.db_path) == ["leo", "ana"]
    library.close()
    previous = backup.restore(config.db_path, saved, folder)
    assert names(config.db_path) == ["leo"] and names(previous) == ["leo", "ana"]

    fresh = tmp_path / "new" / "library.db"
    assert backup.restore(fresh, saved, folder) is None
    assert names(fresh) == ["leo"]


def test_keeps_only_the_last_backups(library, tmp_path):
    for day in range(1, 5):
        (tmp_path / f"library-2020010{day}-000000.db").touch()
    others = [tmp_path / "library-schema1-1.db", tmp_path / "before-restore-20200101-000000-1.db"]
    for other in others:
        other.touch()
    saved = backup.create(library, tmp_path, keep=2)
    assert sorted(p.name for p in tmp_path.glob(backup.PATTERN)) == [
        "library-20200104-000000.db", saved.name]
    assert all(other.exists() for other in others)


def test_rejects_other_files(library, config, tmp_path):
    library.close()
    text, empty, newer = (tmp_path / name for name in ("a.db", "b.db", "c.db"))
    text.write_text("not a database" * 100)
    empty.touch()
    backup._copy(config.db_path, newer)
    conn = sqlite3.connect(newer)
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    for file in (text, empty, newer, tmp_path / "missing.db"):
        with pytest.raises(manage.ManageError):
            backup.restore(config.db_path, file, tmp_path)
    assert names(config.db_path) == ["leo"]


def test_restores_an_older_schema(tmp_path):
    old = tmp_path / "old.db"
    conn = sqlite3.connect(old)
    conn.executescript(SCHEMA + "INSERT INTO user (name, password) VALUES ('eva', 'x'); PRAGMA user_version = 1;")
    conn.close()
    path = tmp_path / "data" / "library.db"
    backup.restore(path, old, tmp_path)
    database = Database(path)
    with database.connect() as conn:
        assert conn.execute("SELECT name, enabled FROM user").fetchone()[:] == ("eva", 1)
    database.close()
