import subprocess
import sys
from pathlib import Path


def run(config, *args, stdin=b""):
    return subprocess.run(
        [sys.executable, "-m", "neondeck_server", "--config", str(config), *args],
        input=stdin, capture_output=True, cwd=Path(__file__).resolve().parents[1], timeout=30)


def test_setup_from_command_line(tmp_path, music):
    config = tmp_path / "config.toml"
    config.write_text('data_dir = "cli"')
    assert run(config, "user", "add", "leo", "--password-stdin", stdin="contraseñ 1\n".encode()).returncode == 0
    assert run(config, "folder", "add", str(music)).returncode == 0
    assert b"5 songs: 5 added" in run(config, "scan").stdout
    assert run(config, "user", "list").stdout.split() == [b"1", b"leo"]
    again = run(config, "user", "add", "LEO", "--password-stdin", stdin=b"xxxxxxxxxx\n")
    assert again.returncode == 1 and b"already exists" in again.stderr

    import sqlite3
    conn = sqlite3.connect(tmp_path / "cli" / "library.db")
    assert conn.execute("SELECT password FROM user").fetchone() == ("contraseñ 1",)
    conn.close()
