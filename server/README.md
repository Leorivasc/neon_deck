# Neonsonic Server

The optional audio library server of Neonsonic. It indexes your music folders and answers with the Subsonic API. The web player also works with Subsonic, Airsonic, and other compatible servers; in that case this folder is not needed.

It serves the web player and other Subsonic apps, and has a web admin page. The design is in [db_engine.md](../doc/db_engine.md).

## Install

Python 3.11 or later is required.

### Linux Service

On a distribution with systemd, such as openSUSE, Debian, Ubuntu, or Fedora, this installs the server and the web player and starts them with the system. Run it from the repository root. It asks for the program folder (`/opt/neonsonic` by default) and the port (4040 by default), and writes the configuration:

```bash
sudo sh server/deploy/install-linux.sh
sudo /usr/local/bin/neonsonic admin set-password
```

To upgrade, update the repository and run the installer again; it keeps the folder, the port, and the configuration. An installation with the earlier name, `neondeck`, is renamed, with its data, settings, and permissions; see [Earlier Name](#earlier-name). To answer in advance, or to change them later, use options:

```bash
sudo sh server/deploy/install-linux.sh --dir /srv/neonsonic --port 4041
```

| Item | Location |
| --- | --- |
| Configuration | `/etc/neonsonic/config.toml`; restart after changing it |
| Database, covers, and daily backups | `/var/lib/neonsonic` |
| Commands | `sudo /usr/local/bin/neonsonic ...`, which adds `--config` and uses the service account |
| Restart, status, and log | `sudo systemctl restart neonsonic`, `systemctl status neonsonic`, `sudo journalctl -u neonsonic` |
| Remove the program and keep the data | `sudo sh server/deploy/install-linux.sh --uninstall` |

- **The service runs as the user `neonsonic`, which must be able to read the music.** Test a folder with `sudo runuser -u neonsonic -- ls /path/to/music`. If it fails, grant access with a group or an ACL, for example `sudo setfacl -R -m u:neonsonic:rX,d:u:neonsonic:rX /path/to/music`, and make sure the parent folders can be entered.
- `/admin` is available at `http://127.0.0.1:4040/admin` on that computer. On a computer without a screen, use an SSH tunnel: `ssh -L 4040:127.0.0.1:4040 USER@SERVER`. For normal use, set up HTTPS as described below.
- With SELinux enforcing, a web server may need permission to reach the service: `sudo setsebool -P httpd_can_network_connect 1`.
- Subsonic also uses port 4040 by default. The installer detects a busy port; choose another one while both are running. The examples here use 4040.

### Manual

From the repository root:

```powershell
# Windows
py -m venv server\.venv
server\.venv\Scripts\python.exe -m pip install -e server
```

```bash
# Linux
python3 -m venv server/.venv
server/.venv/bin/python -m pip install -e server
```

To start the server in the background when you sign in to Windows, run `powershell -ExecutionPolicy Bypass -File server\deploy\install-windows.ps1` after that. Add `-Config FILE` if you use a configuration file, or `-Uninstall` to undo it.

The manual installation creates the `neonsonic` command in `server\.venv\Scripts\` or `server/.venv/bin/`. The examples below use only its name; write the full path if the environment is not active.

## First Run

```text
neonsonic admin set-password
neonsonic serve
```

Open `http://127.0.0.1:4040/admin`, sign in with the admin password, and add a music folder and a user. Then open `http://127.0.0.1:4040/` and sign in to the player with that user. The library is scanned every time the server starts, and songs appear as they are indexed. Press `↻` in `BROWSER` to refresh the list.

User passwords must be recoverable because of how Subsonic tokens work, so they are stored unencrypted in the database. **Use passwords that are not used anywhere else.** The admin password is separate and only its hash is stored.

## Admin Page

| Tab | Functions |
| --- | --- |
| Library | Totals, scan progress and problems, scan schedule, music folders, damaged files to review, and forgetting missing songs |
| Users | Add, disable, or delete users, change passwords, and choose the music folders each one can use |
| Radio | Add, edit, or delete stations, and choose direct or relayed playback |
| Server | Certificate expiry, audio conversion status, and admin password |

- `/admin` answers only to the local network. Set `admin_networks` to change the allowed ranges, or to allow only some computers.
- A relayed station plays through this server, so an HTTP station works on an HTTPS page with effects and visualizers. It uses the server's bandwidth for each listener. The URL must be the audio stream itself, not a `.pls` or `.m3u` file.
- If you forget the admin password, run `admin set-password` again. It also closes the open admin sessions.

## Move from Another Server

To replace a Subsonic server completely, follow the step-by-step guide in [migration.md](../doc/migration.md). This section describes only the import.

`import` copies playlists, favorites, and radio stations from Subsonic, Airsonic, or another compatible server. It only reads from that server, and does not copy music files, users, or ratings. Add the music folders here and scan them first.

```text
neonsonic import --url http://OTHER-SERVER:4040 --user NAME --dry-run
neonsonic import --url http://OTHER-SERVER:4040 --user NAME
```

It asks for the password of that user in the other server. `--dry-run` shows the result, including songs that were not found, without saving anything.

- Both servers can run at the same time if they use different ports.
- Songs are matched by their path inside the music folder, then by artist, title, album, and duration.
- Only playlists that the user can see are copied. They go to the local user with the same name as their owner. Use `--to NAME` for a different local user; playlists whose owner does not exist here also go to that user.
- Repeating the import skips playlists with the same name and stations with the same address. `--replace` updates those playlists and discards changes made to them here.

## Commands

Everything except the admin password can also be done on the admin page.

| Command | Purpose |
| --- | --- |
| `serve [--no-scan]` | Start the server |
| `admin set-password` | Set or replace the admin password |
| `scan` | Scan now; also works while the server is running |
| `user add NAME`, `user password NAME` | Create a user or change the password |
| `folder add PATH [--name NAME]` | Add a music folder |
| `radio add NAME URL [--homepage URL] [--relay \| --direct]` | Add an internet radio station; HTTP stations are relayed by default |
| `playlist add FILE.m3u --user NAME [--name NAME] [--public]` | Import a playlist; scan the music first |
| `backup [FOLDER] [--keep N]`, `restore FILE` | Save or recover the database |
| `import --url URL --user NAME [--to NAME] [--replace] [--dry-run]` | Copy playlists and stations from another server |
| `user`, `folder`, `radio`, `playlist` + `list` or `remove ID` | List or remove items |

Removing a user also removes their playlists. Removing a music folder removes its songs from the library and from playlists. Music files are never changed.

Global options go before the command: `--config FILE` and `--verbose`, which logs each request without its credentials.

## Configuration

Everything has a default. To change something, copy [config.example.toml](config.example.toml) to `config.toml` and add `--config server/config.toml` to every command.

The database is stored in `%LOCALAPPDATA%\neonsonic` on Windows and `~/.local/share/neonsonic` on Linux, unless `data_dir` is set.

The server listens only on this computer. It refuses any other address unless `tls_cert` and `tls_key` point to a PEM certificate and its key.

## HTTPS and Internet Access

The suggested setup is an HTTPS proxy on the same machine, with this server behind it on `127.0.0.1`:

1. Point your domain to the machine and open the HTTPS port in the router. Do not open port 4040.
2. Configure the proxy from a sample in [deploy/](deploy/), changing the domain and paths:
   - [Caddyfile.own-certificate](deploy/Caddyfile.own-certificate): your own PEM certificate and key, from any provider.
   - [Caddyfile.automatic](deploy/Caddyfile.automatic): Caddy obtains and renews the certificate.
   - [nginx.conf](deploy/nginx.conf): your own certificate with nginx.
3. Set `public_url` in `config.toml` to the address people use, and restart the server.

After that, open `/admin` through the public address, from the local network. `http://127.0.0.1:4040/admin` is refused when `public_url` is set.

- **The proxy must overwrite `X-Forwarded-For` or append the visitor's address to it.** The server uses it to limit logins and to keep `/admin` local. If the proxy leaves the header out, `/admin` is refused. If it passes on what the visitor sent, the visitor could pretend to be local.
- The proxy must run on the same machine; forwarding headers from other addresses are ignored.
- If `/admin` is refused at home, the router may be making local visits look external, or as coming from the router itself. On Linux, visits with the router's address are refused, because internet visitors can look the same. Point the domain to the server's internal address in your local DNS.
- **Before relying on it, open `/admin` from a phone without Wi-Fi: it must be refused.**
- The server can also use `tls_cert` and `tls_key` without a proxy, on a port from 1024 up. See [Direct HTTPS](../doc/migration.md#option-a-direct-https). Prefer the proxy for port 443 or for a certificate that renews automatically.
- With `public_url`, browsers are told to use only HTTPS for that domain, on any port.
- Keep the key outside this repository, readable only by the proxy account. Restart or reload the proxy after replacing a certificate.
- Do not log query strings in the proxy, because Subsonic credentials travel in them.
- To convert a PFX file: `openssl pkcs12 -in cert.pfx -nokeys -out fullchain.pem` and `openssl pkcs12 -in cert.pfx -nocerts -nodes -out private.key`.

Failed logins are limited in 10-minute windows: 10 for each user and address, 50 for each address, and 5 for the admin page. Each one is logged with its address. Passwords need at least 10 characters; the server warns about older ones that are shorter.

A connection has 15 seconds to send a request. Each address can keep 64 connections open, and the server 1,000 in total. Behind a proxy, only the total applies.

## Other Subsonic Apps

Use the address of the server with a user name and password from the admin page. Apps on other devices need HTTPS; see above. Both XML and JSON are supported, with password or token login, as API version 1.16.1.

| Function | Available |
| --- | --- |
| Browsing by folder, artist, album, and genre; album lists; random songs | Yes |
| Search | Yes; ignores accents and matches the start of words |
| Favorites, ratings, play counts, now playing, and saved play queue | Yes, separate for each user |
| Playlists | Create, change, and delete your own; read the public ones |
| Download | Original file, one song at a time |
| Artist biographies, similar songs, and lyrics | Answered as empty |
| Podcasts, bookmarks, shares, video, jukebox, chat, and user management | No; answered with an error |

Play counts come from the apps that report them. The web player does not report plays.

## Audio Conversion

Browsers cannot play WMA, APE, WavPack, Musepack, TTA, Shorten, DSF, AIFF, or Apple Lossless reliably. With `ffmpeg` the server converts them to MP3 while they play. The files are not changed. Without it, the original file is sent and those songs may not play.

There are two ways to get `ffmpeg`; restart the server afterwards:

- Install it from your system. On openSUSE, `sudo zypper install ffmpeg-7`. The distribution's build may leave out some formats, such as WMA Pro and WMA Lossless.
- Install a complete build only for this server: `python -m pip install -e "server[ffmpeg]"`, with the environment's Python. It is used first when both are present.

The **Server** tab in `/admin` shows which one is in use and any format it cannot read. MP3 files that begin with zeros, a WAV header, or other data are also repaired while they play, because Firefox rejects them.

Set `ffmpeg` or `transcode_bit_rate` in `config.toml` to change the defaults. Apps can also ask for MP3 or a lower bit rate with the standard `format` and `maxBitRate` parameters, and `format=raw` always returns the original.

## Backups

`backup` saves a dated copy of the database in `backups`, inside the data folder, or in the folder you choose. It works while the server is running. The Linux service does it every day and keeps the last 14.

```text
neonsonic backup
neonsonic restore FILE
```

Stop the server before `restore`. The current database is saved first, as `before-restore-…db`. Backups include users, playlists, stations, and settings, but not music or `config.toml`. They contain the user passwords, so store them safely; copy them to another disk to be protected if this one fails.

## Upgrades

The database is upgraded when the new version first opens it. A copy named `library-schema…db` is saved next to it first. It contains the user passwords, so delete it when you no longer need it.

## Earlier Name

This server was first called Neon Deck Server, and used `neondeck` in its folders, command, service, and user.

- **Linux service:** the installer renames everything, including the user, so its access to the music is kept. `/opt/neondeck` becomes `/opt/neonsonic`; a program folder you chose yourself stays. Update anything of your own that uses the old paths, such as a proxy or a certificate renewal script that points to `/etc/neondeck`.
- **Manual installation:** run `python -m pip uninstall neondeck-server` and then `python -m pip install -e server`, with the environment's Python and the server stopped. The data folder `neondeck-server` is still used if it exists and there is no `neonsonic` folder.
- **Windows task:** run `install-windows.ps1` again; it replaces the old task.

Sign in to `/admin` again afterwards. The settings `deck_dir` and `serve_deck` keep their names.

## Library Rules

- Missing files are hidden but keep their ID, so they return to playlists if they come back. A renamed or moved file is a new song.
- If a music folder is missing or has no music, it is skipped and its songs are kept. This protects the library when a disk is not mounted.
- Files without tags use their folders, as in `Artist/Album/01 - Title.mp3`.
- The cover is an image in the album folder, preferably `cover` or `folder`, or else the embedded one.

## License

GNU General Public License, version 3. See [LICENSE](LICENSE).

## Tests

```text
python -m pip install -e "server[test]"
cd server
python -m pytest
```

The conversion tests are skipped without `ffmpeg`. Some tests use an `airsonic-advanced` checkout next to this repository and are skipped without it.
