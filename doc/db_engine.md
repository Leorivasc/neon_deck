# Library Engine Proposal

Status: **all five phases implemented** in [server/](../server/README.md); the Linux installer and third-party phone apps have not been tested on real systems. The rest of this document is the design that was followed.

Measured on a Windows development PC with a generated library of 50,000 small MP3 files: 22 seconds for the first scan and 0.8 seconds for a scan without changes. Real files and network disks will be slower.

## Goal

The web player is a browser app, so it cannot read a music folder or maintain a library database by itself. Today it depends on a Subsonic or Airsonic server.

This proposal adds a small, optional, audio-only server that indexes the music and answers with the Subsonic REST API. The web player needs only small changes, and other Subsonic apps can connect too.

Compatibility is at the API level. The internal HSQLDB schema of Subsonic/Airsonic is not reproduced.

## Current Direction

| Topic | Choice |
| --- | --- |
| Engine | Optional; the web player keeps working with Subsonic, Airsonic, and other compatible servers |
| Clients | The web player and third-party Subsonic apps (JSON and XML) |
| Platforms | Linux/NAS and Windows |
| Migration | Playlists and radio stations from the current server |
| Media | Audio only; video is out of scope for the first stage |
| Administration | Web interface for users and library, protected by an admin password |
| Transport | HTTPS for the whole service: deck, API, streams, and administration |
| Access | Music from the internet through the owner's domain; administration only from the local network |
| Certificate | PEM certificate and key from any provider |
| Distribution | Generic: other people must be able to install it with their own domain, certificate, and library |
| Radio relay | Chosen for each station |
| Language | Python 3.11+ |
| License | GPLv3 |
| Location | `server/` folder in this repository |
| Reference library size | 10,000 to 50,000 songs |

## Evaluation

The project is viable with moderate effort. Airsonic Advanced has about 53,700 lines of Java in its main module, but much of it covers features this engine does not need: web interface, video, podcasts, Sonos, DLNA, and a much broader administration area.

At runtime the web player uses only 9 endpoints:

- `ping`
- `getIndexes`
- `getMusicDirectory`
- `getSong`
- `stream`
- `getCoverArt`
- `getPlaylists`
- `getPlaylist`
- `getInternetRadioStations`

`lib/subsonic.js` also defines calls to `getArtists`, `getArtist`, `getAlbum`, `search3`, and `getMusicFolders`, which the deck does not currently use.

### Language

| Language | For | Against | Verdict |
| --- | --- | --- | --- |
| **Python** | Mutagen for tags, bundled SQLite with full-text search, portable, little code | Requires Python 3.11+ | **Chosen** |
| Java | Airsonic code could be reused | Brings in Spring and GPLv3; the result would be another Airsonic | Only if maintaining a fork is the goal |
| C | Small binary, low memory use | HTTP, tags, and Unicode need much more work; memory-safety risk when parsing untrusted files | Rejected |

Most of the time goes into reading the disk and sending files, so C would not bring a noticeable improvement. Node is a reasonable fourth option because the project is already JavaScript, but Mutagen is the more mature tag library.

### Alternative Without Development

Navidrome and gonic are existing Subsonic-compatible servers. Building our own is justified by full control and tighter integration with the web player, not by a missing option.

### Effort

About 2,700 to 3,400 lines of code, including the admin interface, plus 1,300 lines of tests. If Claude Code builds it, the estimate is 45 to 65 minutes of working time for the five phases. The first scan of the real library and testing with real apps are additional.

## Design

Everything lives in a new `server/` folder in this repository. Dependencies: Starlette, Uvicorn, Mutagen, and Pillow. `ffmpeg` is optional.

| File in `server/neonsonic/` | Responsibility |
| --- | --- |
| `config.py`, `__main__.py` | TOML configuration and the `serve`, `scan`, `user add`, `admin set-password`, `backup`, `restore`, and `import` commands |
| `db.py` | SQLite schema (WAL), schema versions, accent-insensitive FTS5 search |
| `tags.py`, `scanner.py` | Tag reading and incremental scanning |
| `library.py` | Queries for folders, artists, albums, search, and playlists |
| `response.py` | One data tree serialized as JSON, JSONP, or XML |
| `auth.py`, `app.py` | Authentication and endpoints |
| `userdata.py` | Favorites, ratings, plays, play queue, and playlist changes |
| `media.py` | Audio with `Range` support, cover art, optional transcoding |
| `importer.py` | Playlist and radio import |
| `admin.py`, `admin_static/` | Admin sessions, admin API, and the web interface |
| `transcoder.py` | Conversion to MP3 of formats that browsers cannot play |
| `radio_relay.py` | Relay for the stations that have it enabled |

Tables: `music_folder`, `media_file` (folders and songs), `album`, `artist`, `user`, `playlist`, `playlist_entry`, `radio`, `star`, `rating`, `play_queue`, `admin_session`, `setting`.

The TOML file keeps only what is needed to start: address, port, data folder, public URL, and optional TLS files. Users, music folders, radio stations, and scan settings live in the database and are managed from the web interface.

### Optional Engine

The deck and the engine share a repository but not a dependency. The Subsonic API is the only contract between them.

| Installation | What is needed |
| --- | --- |
| Deck with an existing server | Any static web server, as today. No Python, and `server/` can be ignored or deleted. |
| Deck with the engine | The engine serves the deck and the API from one address. |
| Engine only | Other Subsonic apps connect to it. Serving the deck can be turned off. |

Rules that keep it optional:

- Every deck function must work through the standard Subsonic API. No panel or control may require the engine.
- Engine extras, such as relayed stations, are additions. Without them the deck behaves as it does today.
- The login form always accepts any server URL, even when the engine serves the deck. A prefilled address is only a suggestion, and a failed probe is silent.
- The deck build does not include or run anything from `server/`.
- With other servers, HTTPS, CORS, users, and radio stations remain the responsibility of that server.

The deck also adapts to the API version (done in phase 1). It first announces 1.16.0. Servers with a lower minor version, such as the reviewed Airsonic Advanced source (1.15.0), reject it with error 30, and the deck then retries with the version the server announces and remembers it.

### Generic Installation

The engine may be shared, so nothing in it can assume one person's setup:

- Domain, port, certificate paths, music folders, and local network ranges are configuration, never code.
- The repository includes only sample configuration with placeholder values such as `music.example.com`. Real configuration, databases, certificates, and keys are excluded through `.gitignore`.
- Linux and Windows get the same features, and the documentation does not depend on a specific provider, router, or NAS.
- There are no default users or passwords.

### Compatibility Rules

- Serve both `/rest/X` and `/rest/X.view`, through GET and POST. Announce API version 1.16.1.
- Return errors with HTTP 200 and Subsonic codes (10, 20, 30, 40, 50, 70). IDs are strings, and JSON lists are always arrays.
- Provide two library views: by folder (`getIndexes`, `getMusicDirectory`), used by the web player's browser, and by tag (`getArtists`, `getAlbum`).
- `getIndexes` with an unknown `musicFolderId` returns every folder. The web player sends `0` and relies on this.
- An album is identified by its name plus album artist, or artist when the album artist is missing.
- Songs sort by disc, track, and path. A–Z indexes ignore articles such as "The", "El", "La", and "Los".
- Cover art comes from the folder image first, then the embedded image. Album, artist, and playlist covers use the `al-`, `ar-`, and `pl-` ID prefixes.
- `search3` with an empty query returns everything in pages, because some apps synchronize that way.

### Library Size

The design target is 50,000 songs:

- Tags are read by several workers, while a single writer saves to the database in batches.
- Later scans read tags only from new or changed files, based on size and modification time.
- The library stays usable during a scan, and an interrupted scan can be run again safely.
- Long lists are paged in SQL and use indexes. Resized covers are cached on disk with a size limit.

### Backup, Upgrades, and Recovery

- `backup` creates a consistent copy of the database while the engine is running. `restore` works only with the engine stopped.
- The library index can be rebuilt by scanning, but users, playlists, stations, stars, and ratings cannot. The backup covers both. It contains recoverable passwords, so it must be stored safely.
- The database records its schema version. On upgrade the engine makes a backup and then migrates it; it refuses to open a database from a newer version.
- A forgotten admin password is replaced with `admin set-password` on the server machine, which also closes the open admin sessions.

### Distribution

The first release is installed with `pip` in a virtual environment (`server/.venv`, excluded from Git), so it does not alter the system Python. The service and startup script call the environment's Python directly and do not rely on PATH. `deploy/install-linux.sh` installs it as a systemd service, and `deploy/install-windows.ps1` starts it when the user signs in. A Docker image can follow, mainly for NAS devices. A graphical installer is not planned.

### Admin Interface

A separate page at `/admin`, built with plain HTML, CSS, and JavaScript. It is not drawn with p5 and is not part of the deck bundle.

| Section | Functions |
| --- | --- |
| Users | Create, disable, delete, change password, and choose which music folders each user can access |
| Library | Add, disable, or remove music folders; start a scan; see progress, errors, and totals; list damaged files to review; set the scan schedule; purge missing files |
| Radio | Add, edit, and delete stations; choose direct or relayed playback for each one |

Access rules:

- The admin password is separate from the music users and does not work in the Subsonic API. It is stored only as a salted `scrypt` hash.
- It is set for the first time with `admin set-password` on the server machine. There is no default password and no open setup page.
- Login creates an expiring session in a `Secure`, `HttpOnly`, `SameSite=Strict` cookie. Changes require a CSRF token, and repeated failed logins are slowed down.
- Removing a folder or purging missing files changes only the database. The interface never deletes, moves, or edits music files.
- User passwords can be replaced but are never displayed.

### HTTPS

The same HTTPS address serves the deck, `/rest/`, and `/admin`. It also allows the PWA to be installed from other devices, because service workers require HTTPS or localhost.

```text
Browser or Subsonic app
  -> https://music.example.com
  -> HTTPS proxy, such as Caddy (certificate from any trusted provider)
  -> engine on localhost (HTTP)
```

The design does not depend on a certificate provider:

| Certificate source | Renewal | Network needs |
| --- | --- | --- |
| Provided by the owner: any trusted authority, single-domain or wildcard | The owner replaces the files, or the provider's tool does | Only the chosen HTTPS port, which can be other than 443 |
| Automatic (ACME): Let's Encrypt or another compatible authority | Handled by the proxy | Usually port 80 or 443 reachable from the internet, or DNS validation |

- PEM is the standard format: a certificate file with its intermediate chain and a private key file. Their paths are configurable and their names are free. The documentation will include a short note on converting PFX/P12 files.
- The private key stays outside the repository and the published folders, readable only by the service account. It is never uploaded or shown in `/admin`.
- `/admin` shows the certificate's issuer, domains, and expiry date as seen at the public URL, and warns 30 days before it expires.
- Caddy is the suggested proxy because it supports both sources and runs on Linux and Windows. Nginx, Apache, or IIS can be used instead. The repository will include sample Caddy configurations for both sources.
- The domain must point to the server and be covered by the certificate.
- The engine listens only on `localhost` and refuses other addresses without TLS. It can also load a provided certificate and key directly, without a proxy; replacing them then requires restarting the engine.
- The engine accepts forwarded client addresses only from the local proxy. Login limits for `/rest/` and `/admin` depend on the real client address.
- `/admin` answers only to clients on the local network. The engine itself enforces this using the last address in `X-Forwarded-For`, so the proxy must overwrite that header or append the visitor to it. A proxy that omits the header gets a refusal, but one that passes on a header written by the visitor would let them pretend to be local; the sample configurations avoid this. When `public_url` is set, `/admin` must be opened through that address. The default ranges are loopback and private addresses, and the installer can adjust them.
- Some routers make local visits to the public domain look external. In that case, local DNS must point the domain to the server's internal address.
- Access logs in both the proxy and the engine must omit the query string, because Subsonic credentials travel in it.

Browser storage belongs to each origin. Moving the deck to the new address means logging in again and losing the saved layout, theme, and queue in that browser.

### Radio Relay

A page served over HTTPS may be unable to play HTTP stations. Each station therefore has its own playback mode in the admin interface:

| Mode | Behavior | Trade-off |
| --- | --- | --- |
| Direct | The client connects to the station | No server load; HTTP stations may be blocked, and effects need CORS from the station |
| Relayed | The engine forwards the audio | Works over HTTPS with effects and visualizers; uses server bandwidth for each listener |

- New HTTPS stations default to direct and new HTTP stations to relayed. The admin can change either one.
- For a relayed station, `getInternetRadioStations` returns an engine URL signed for that user and station. Third-party apps can use it without changes, and it stops working if the user is disabled.
- The relay opens only the configured station URL. It never accepts a URL from the client, and it checks redirects so that it cannot be used to reach the private network.
- Song titles: `lib/radiometadata.js` asks the stream's own origin for `/status-json.xsl`. For relayed stations the engine must provide that information, which needs a small change in that file.

### Risks

| Risk | Approach |
| --- | --- |
| Recoverable passwords | The token is `md5(password + salt)`, so the server must store a recoverable password. Use one exclusive to this server, restrict file permissions, and never log the `p`, `t`, or `s` parameters. HTTPS protects them in transit, not on disk. |
| Unmounted disk | If a root folder is missing or empty, the scan skips it and does not mark its music as deleted. |
| Stable IDs | Missing files are marked, not removed. A moved or renamed file gets a new ID. |
| Audio formats | Browsers cannot generally decode WMA or APE. These need `ffmpeg`; without it, the original file is sent. |
| Licensing | The project will use GPLv3, the same license as Subsonic and Airsonic. They are used mainly as behavior references; any adapted code must keep its copyright notices. Check the license of every dependency before the first release. |
| Admin access | Anyone with the admin password can index any folder the server process can read. Run it under a limited account with read-only access to the music. |
| Internet exposure | Keep the engine on `localhost` behind the HTTPS proxy, limit failed logins, and accept `/admin` only from the local network. |

## Phases

1. **Web player working:** configuration, database, scanner, authentication, JSON/XML, and the 9 runtime endpoints, plus `getMusicFolders`, `startScan`, and `getScanStatus`. The server also delivers the web app, which avoids CORS problems for the library API. It publishes only `index.html`, `manifest.webmanifest`, `sw.js`, `assets/`, `lib/`, and the `dist/` bundles.
2. **HTTPS and administration:** proxy configuration, admin login, users, music folders, scanning, radio stations, and the per-station relay. Until this phase, setup is done from the command line, and the server must not be exposed to the internet.
3. **Migration:** `import --url … --user …` calls `ping`, adopts the API version the server announces, and copies playlists, favorites, and radio stations. Songs are matched by relative path, then by artist, album, title, and duration. Unmatched songs are listed, and `--dry-run` is supported. The first migration is from Subsonic 6.1.6.
4. **Subsonic apps:**
   - Browsing: `getArtists`, `getArtist`, `getAlbum`, `search2`, `search3`, `getAlbumList`, `getAlbumList2`, `getGenres`, `getSongsByGenre`, `getRandomSongs`.
   - User data: `star`, `unstar`, `getStarred`, `getStarred2`, `setRating`, `scrobble`, `getNowPlaying`, `getUser`, `getLicense`, `getPlayQueue`, `savePlayQueue`.
   - Editing and files: `createPlaylist`, `updatePlaylist`, `deletePlaylist`, `download`.
   - Unsupported calls return a valid Subsonic error.
5. **Completion:** `ffmpeg` transcoding, backup and restore, a systemd service, a Windows startup script, the GPLv3 `LICENSE` file, and documentation.

Out of scope: video, podcasts, share links, jukebox, chat, DLNA, and Sonos.

### Web Player Changes

- `showSubsonicConfigForm()` in `lib/sketch.js`: prefill the server URL when `/rest/ping` answers on the same origin, keeping it editable.
- `sw.js`: bump `CACHE_NAME` and exclude `/admin`. It already keeps `/rest/` out of the cache.
- `lib/radiometadata.js`: get song titles for relayed stations from the engine; direct stations keep the current behavior.
- Rebuild `dist/` with `dist/build-bundle.sh` and update the existing documentation.
- `lib/subsonic.js` and the login flow in `lib/sketch.js`: retry with the server's API version after error 30, and store it with the login data.

## Findings

- **API versions:** the reviewed source trees announce API 1.13.0 (Subsonic) and 1.15.0 (Airsonic Advanced). Both reject clients with a higher minor version, and the web player always sent 1.16.0 before phase 1. A server that worked with the deck then must be a different version, which is why the importer negotiates it.
- **Fixed bug:** clicking a song at the library root did not add it to the queue, so the player rejected it. `FileBrowser.playFromItem()` now handles root and folder songs in the same way.

## Verification Plan

1. **Automated tests** with `pytest`, using the sample music in Airsonic Advanced (`airsonic-main/src/test/resources/MEDIAS`) from a sibling checkout, skipped when absent. Cover tags, sorting, accents, unchanged rescans, deleted files, unmounted roots, authentication, `Range`, and malicious paths.
2. **API contract:** validate XML responses against `subsonic-rest-api.xsd` from Airsonic Advanced and check that JSON carries the same data.
3. **Administration and HTTPS:** check that admin routes reject requests without a session or CSRF token, music users cannot enter, clients outside the local network are refused even with forged forwarding headers, a disabled user loses API access, folder permissions apply to every endpoint, the server refuses non-local HTTP, and the relay rejects altered URLs and private-network redirects. Test the interface in a browser.
4. **Web player in the browser:** log in, browse folders, play, show cover art, load a playlist, open direct and relayed radio stations, and reload with the queue restored.
5. **Deck without the engine:** serve the deck from a static web server with `server/` removed, and connect it to Subsonic, Airsonic, or another compatible server, including one that announces an API version below 1.16. Repeat the previous browser checks.
6. **Migration:** run `--dry-run` against the real server, review unmatched songs, then import.
7. **Third-party apps:** test at least one that uses XML and one that uses JSON.
8. **Backup and upgrade:** restore a backup on a clean installation and migrate a database from an older schema.
9. **Scale:** measure scans and searches with a generated library of 50,000 songs.
10. **Real library:** measure the first and incremental scans, and start the server on both Windows and Linux.

## Open Questions

None of these block the first phase:

- Which Subsonic apps should be tested first?
- Does the library contain WMA, APE, or other formats that browsers cannot decode?
- Is a Docker image needed for the first release?
