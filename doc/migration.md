# Moving from Subsonic to Neonsonic

This guide replaces a Subsonic server with the Neonsonic server on Linux. It also applies to Airsonic and other compatible servers. Both servers run side by side until the new one is ready, and nothing is changed in the old one, so you can go back at any time.

The full reference is in [server/README.md](../server/README.md). The examples use these values; replace them with yours:

| Example | Meaning |
| --- | --- |
| `4040` | Port of the old server |
| `4041` | Temporary port of Neonsonic |
| `music.example.com` | Your domain |
| `192.168.1.10` | Local address of the server |
| `/path/to/music` | Music folder |

## What Is Copied

| Data | Result |
| --- | --- |
| Playlists that the user can see | Copied, with their owner when that user exists in Neonsonic |
| Favorites: songs, albums, and artists | Copied for the user who runs the import |
| Internet radio stations | Copied; HTTP stations are relayed by the server, others play directly |
| Music, tags, and covers | Not copied: Neonsonic reads the same folders and never changes the files |
| Users and passwords | Create them again |
| Ratings, play counts, podcasts, bookmarks, and shares | Not copied. Podcasts, bookmarks, and shares are not supported |

## 1. Prepare

- Back up the old server's data folder. For Subsonic on Linux it is usually `/var/subsonic`.
- Write down its music folders, users, and port.
- Install Python 3.11 or later if the system does not have it. On openSUSE, for example, `sudo zypper install python313`.

## 2. Install on a Temporary Port

From the root of this repository, with the old server still running:

```bash
sudo sh server/deploy/install-linux.sh --port 4041
sudo /usr/local/bin/neonsonic admin set-password
```

The service runs as the user `neonsonic`, which must be able to read the music:

```bash
sudo runuser -u neonsonic -- ls /path/to/music
```

If that fails, see the permission example in [Linux Service](../server/README.md#linux-service).

## 3. Add the Music and the Users

At this point the server answers only on its own computer. Open `http://127.0.0.1:4041/admin` there. From another computer, use a tunnel and open the same address:

```bash
ssh -L 4041:127.0.0.1:4041 USER@192.168.1.10
```

1. In **Library**, add **the same music folders** that the old server uses, not a folder above or below them. Songs are matched first by their path inside the folder.
2. In **Users**, create each user, with the same name as in the old server. Use passwords that are not used anywhere else, because the Subsonic protocol requires the server to store them unencrypted.
3. Wait for the scan to finish. Without the songs, the import cannot match anything.

## 4. Import

Try it first. `--dry-run` changes nothing and lists the songs that were not found:

```bash
sudo /usr/local/bin/neonsonic import --url http://127.0.0.1:4040 --user NAME --dry-run
```

It asks for the password of that user **in the old server**. If the result is correct, repeat the command without `--dry-run`.

- Repeat it for each user, to copy their favorites and private playlists. Playlists that are already here are skipped.
- If the old server is behind a path, include it, as in `http://127.0.0.1:4040/subsonic`.
- If the user has another name in Neonsonic, add `--to NAME`.
- If playlists changed in the old server after the import, `--replace` copies them again and discards the changes made to them here.

Before continuing, sign in to the player at `http://127.0.0.1:4041/` and check the library, some playlists, and the radio stations.

## 5. Set Up HTTPS

Neonsonic refuses to listen on the network without HTTPS. Choose one of these options.

### Option A: Direct HTTPS

The server uses your certificate itself. It suits a server with its own port, and one domain shared with other services on other ports.

Copy the certificate, including its intermediate chain, and the private key to where only the service can read them:

```bash
sudo install -o root -g neonsonic -m 640 fullchain.pem /etc/neonsonic/fullchain.pem
sudo install -o root -g neonsonic -m 640 private.key /etc/neonsonic/private.key
```

Add this to `/etc/neonsonic/config.toml`, keeping the other lines:

```toml
host = "0.0.0.0"
tls_cert = "/etc/neonsonic/fullchain.pem"
tls_key = "/etc/neonsonic/private.key"
```

- `0.0.0.0` accepts connections on every IPv4 address of the computer.
- **Leave `public_url` unset if the domain has other services that use plain HTTP.** With it, browsers are told to use only HTTPS for that domain, on any port.
- The port must be 1024 or higher, because the service has no permission for lower ones. For port 443, use option B.
- When the certificate is renewed, copy both files again and restart the service.

### Option B: HTTPS Proxy

Caddy, nginx, or another proxy on the same computer holds the certificate, and Neonsonic stays on `127.0.0.1`. It suits a domain of its own on port 443, or a certificate that renews automatically. Follow [HTTPS and Internet Access](../server/README.md#https-and-internet-access).

### Restart and Check

```bash
sudo systemctl restart neonsonic
systemctl status neonsonic
```

If the computer has a firewall, open the HTTPS port. With firewalld:

```bash
sudo firewall-cmd --permanent --add-port=4041/tcp
sudo firewall-cmd --reload
```

With option A, open `https://music.example.com:4041/` from another computer at home. If the router does not let local visits reach the public domain, point the domain to `192.168.1.10` in your local DNS.

## 6. Replace the Old Server

With option A, Neonsonic can take over the old port, so the router rule and the address in the apps stay the same. If the old server used HTTP, change `http` to `https` in the apps.

1. Stop the old server. The name of the service can vary:

   ```bash
   sudo systemctl disable --now subsonic
   ```

2. Change `port` in `/etc/neonsonic/config.toml` to the old port.
3. Restart Neonsonic and check that it is the program using the port:

   ```bash
   sudo systemctl restart neonsonic
   sudo ss -ltnp | grep 4040
   ```

4. Close port 4041 in the firewall if you opened it, and open the final one.

With option B, stop the old server and point the router to the proxy's HTTPS port instead.

The browser treats a new address or port as a different site. Sign in to the player again there; the saved layout, theme, and queue start from zero.

## 7. Check Before Relying on It

- [ ] The player works from outside, for example on a phone without Wi-Fi.
- [ ] **`/admin` is refused from outside.** Open it on a phone without Wi-Fi.
- [ ] `/admin` opens from the local network.
- [ ] Your Subsonic apps connect with the new user and password.
- [ ] Playlists and favorites are complete.
- [ ] The daily backup is scheduled: `systemctl list-timers neonsonic-backup.timer`.
- [ ] The router has no rule left for a port that is no longer used.

Backups are kept in `/var/lib/neonsonic/backups`. Copy them to another disk; they contain the user passwords.

## Going Back

The old server was not changed. Stop Neonsonic and start it again:

```bash
sudo systemctl disable --now neonsonic
sudo systemctl enable --now subsonic
```

Playlists and favorites changed in Neonsonic are not copied back. Keep the old server installed, but stopped, until you have used the new one for some weeks.

## Common Problems

For any problem with the service, look first at `sudo journalctl -u neonsonic -n 50`.

| Problem | Cause and solution |
| --- | --- |
| It works on `localhost` but not from the network | The server listens only on its own computer until HTTPS is set up. See step 5. |
| `Refusing to listen on ... without HTTPS` | `host` was changed without `tls_cert` and `tls_key`. |
| `Unknown settings: ...` | A name in `config.toml` is not valid. There are no sections such as `[tls]`; use `tls_cert` and `tls_key`. All the names are in [config.example.toml](../server/config.example.toml). |
| `File not found` or `Permission denied` for a certificate that exists | The user `neonsonic` cannot reach it. Copy it to `/etc/neonsonic` as in step 5. |
| The import says that there are no songs, or lists all of them as not found | The scan has not finished, or the music folders are not the same as in the old server. |
| Only some songs are not found | They were moved, renamed, or deleted, or have different tags. Check the damaged files in **Library**. |
| A music folder is empty after the scan | The user `neonsonic` cannot read it, or the disk is not mounted. |
| `/admin` is refused at home | The router makes the visit look external. Point the domain to the server's local address in your local DNS. |
| An app does not connect | Check `https`, the port, and that the certificate includes its intermediate chain. Some apps reject an incomplete one that a browser accepts. |
| The player behaves oddly after an upgrade | The browser kept old files. Reload the page without the cache, with Ctrl+Shift+R. |
| Podcasts or bookmarks fail in an app | They are not supported. |
