"""Command line: neondeck-server, or python -m neondeck_server."""

import argparse
import getpass
import logging
import sys
from pathlib import Path

from . import __version__, backup, importer, manage
from .admin import set_admin_password
from .config import Config, ConfigError, load_config
from .db import Database, DatabaseError, get_setting
from .scanner import ScanError, Scanner

LISTS = {
    "user": ("user", "SELECT id, name FROM user ORDER BY id"),
    "folder": ("music_folder", "SELECT id, name, path FROM music_folder ORDER BY id"),
    "radio": ("radio", "SELECT id, name, stream_url FROM radio ORDER BY id"),
    "playlist": ("playlist", "SELECT l.id, l.name, u.name FROM playlist l "
                             "JOIN user u ON u.id = l.user_id ORDER BY l.id"),
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="neondeck-server", description=__import__(
        "neondeck_server").__doc__)
    parser.add_argument("--config", help="TOML configuration file")
    parser.add_argument("--verbose", action="store_true", help="log every request")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser("serve", help="start the server")
    serve.add_argument("--no-scan", action="store_true", help="do not scan at startup")
    commands.add_parser("scan", help="scan the music folders now")

    actions = {}
    for name in LISTS:
        group = commands.add_parser(name, help=f"manage {name}s")
        actions[name] = group.add_subparsers(dest="action", required=True)
        actions[name].add_parser("list")
        actions[name].add_parser("remove").add_argument("id", type=int)
    for action in ("add", "password"):
        command = actions["user"].add_parser(action)
        command.add_argument("name")
        command.add_argument("--password-stdin", action="store_true",
                             help="read the password from standard input")
    folder = actions["folder"].add_parser("add")
    folder.add_argument("path")
    folder.add_argument("--name")
    radio = actions["radio"].add_parser("add")
    radio.add_argument("name")
    radio.add_argument("url")
    radio.add_argument("--homepage")
    mode = radio.add_mutually_exclusive_group()
    mode.add_argument("--relay", dest="relayed", action="store_true", default=None,
                      help="send the audio through this server (default for http stations)")
    mode.add_argument("--direct", dest="relayed", action="store_false",
                      help="let players connect to the station (default for https stations)")
    admin = commands.add_parser("admin", help="manage the admin page")
    command = admin.add_subparsers(dest="action", required=True).add_parser("set-password")
    command.add_argument("--password-stdin", action="store_true",
                         help="read the password from standard input")
    playlist = actions["playlist"].add_parser("add", help="import an M3U file")
    playlist.add_argument("file")
    playlist.add_argument("--user", required=True)
    playlist.add_argument("--name")
    playlist.add_argument("--public", action="store_true")

    move = commands.add_parser(
        "import", help="copy playlists, favorites, and radio stations from another Subsonic server")
    move.add_argument("--url", required=True, help="address of the other server")
    move.add_argument("--user", required=True, help="user in the other server")
    move.add_argument("--to", help="user in this server (default: the same name)")
    move.add_argument("--replace", action="store_true",
                      help="update playlists that already exist here with the same name")
    move.add_argument("--dry-run", action="store_true", help="show the result without saving")
    move.add_argument("--password-stdin", action="store_true",
                      help="read the password from standard input")

    save = commands.add_parser("backup", help="copy the database, also while the server runs")
    save.add_argument("folder", nargs="?", type=Path,
                      help="where to save it (default: backups, in the data folder)")
    save.add_argument("--keep", type=int, metavar="N", help="delete older backups after the last N")
    load = commands.add_parser("restore", help="replace the database with a backup")
    load.add_argument("file", type=Path)
    return parser


def read_password(from_stdin: bool, repeat: bool = True) -> str:
    if from_stdin:
        # Piped text does not follow the console encoding on Windows.
        line = sys.stdin.buffer.readline()
        try:
            return line.decode("utf-8-sig").rstrip("\r\n")
        except UnicodeDecodeError as error:
            raise manage.ManageError("The password must be sent as UTF-8") from error
    password = getpass.getpass("Password: ")
    if repeat and password != getpass.getpass("Repeat password: "):
        raise manage.ManageError("The passwords do not match")
    return password


def serve(config: Config, scan: bool) -> None:
    import uvicorn

    from .app import create_app
    from .protocol import LimitedProtocol

    config.validate()
    app = create_app(config, scan)
    with app.state.database.connect() as conn:
        if not conn.execute("SELECT 1 FROM user").fetchone():
            print("There are no users yet. Add one with: user add NAME")
        if not conn.execute("SELECT 1 FROM music_folder").fetchone():
            print("There are no music folders yet. Add one with: folder add PATH")
        weak = [row["name"] for row in conn.execute("SELECT * FROM user WHERE enabled = 1")
                if len(row["password"]) < manage.MIN_PASSWORD]
        if weak:
            print(f"These users have a short password. Change it: {', '.join(weak)}")
        if not get_setting(conn, "admin_password"):
            print("The admin page has no password yet. Set it with: admin set-password")
    scheme = "https" if config.tls_cert else "http"
    host = f"[{config.host}]" if ":" in config.host else config.host
    print(f"Neon Deck server: {scheme}://{host}:{config.port}/", flush=True)
    # The access log is off because it would record credentials in the query.
    uvicorn.run(app, host=config.host, port=config.port, access_log=False, log_config=None,
                proxy_headers=False, server_header=False, http=LimitedProtocol,
                ssl_certfile=config.tls_cert, ssl_keyfile=config.tls_key,
                timeout_graceful_shutdown=5)


def default_backups(database: Path) -> Path:
    return database.parent / "backups"


def manage_library(database: Database, args) -> None:
    table, query = LISTS.get(args.command, (None, None))
    if args.command == "scan":
        summary = Scanner(database).run()
        print(f"{summary.songs} songs: {summary.added} added, {summary.updated} updated, "
              f"{summary.missing} missing, {len(summary.problems)} problems "
              f"({summary.seconds:.1f} s)")
    elif args.command == "admin":
        set_admin_password(database, read_password(args.password_stdin))
    elif args.command == "backup":
        if args.keep is not None and args.keep < 1:
            raise manage.ManageError("--keep must be at least 1")
        print(backup.create(database, args.folder or default_backups(database.path), args.keep))
    elif args.command == "import":
        password = read_password(args.password_stdin, repeat=False)
        source = importer.Source(args.url, args.user, password)
        plan = importer.migrate(
            database, source, args.to or args.user, args.replace, args.dry_run)
        print(importer.report(plan, args.dry_run))
    elif args.action == "list":
        with database.connect() as conn:
            for row in conn.execute(query):
                print("\t".join(str(value) for value in row))
    elif args.action == "remove":
        manage.remove(database, table, args.id)
    elif args.command == "user":
        password = read_password(args.password_stdin)
        action = manage.add_user if args.action == "add" else manage.set_password
        action(database, args.name, password)
    elif args.command == "folder":
        manage.add_folder(database, args.path, args.name)
    elif args.command == "radio":
        manage.add_radio(database, args.name, args.url, args.homepage, args.relayed)
    elif args.command == "playlist":
        added, missing = manage.import_m3u(
            database, args.file, args.user, args.name, args.public)
        print(f"{added} songs added, {len(missing)} not found")
        for line in missing:
            print(f"  not found: {line}")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream:  # Missing under pythonw.exe.
            stream.reconfigure(errors="backslashreplace")
    args = build_parser().parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.verbose:
        logging.getLogger("neondeck_server").setLevel(logging.DEBUG)
    try:
        config = load_config(args.config)
        if args.command == "serve":
            serve(config, not args.no_scan)
        elif args.command == "restore":
            saved = backup.restore(config.db_path, args.file, default_backups(config.db_path))
            print("Restored." + (f" The previous database is in {saved}" if saved else ""))
        else:
            database = Database(config.db_path)
            try:
                manage_library(database, args)
            finally:
                database.close()
    except (ConfigError, DatabaseError, ScanError, manage.ManageError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
