#!/bin/sh
# Installs or upgrades Neon Deck Server as a systemd service.
#
#   sudo sh server/deploy/install-linux.sh               install or upgrade
#   sudo sh server/deploy/install-linux.sh --uninstall   remove the program, keep the data
#
# PYTHON=/path/to/python3.13 chooses the interpreter.
set -eu

APP=/opt/neondeck
ETC=/etc/neondeck
DATA=/var/lib/neondeck
UNITS=/etc/systemd/system
COMMAND=/usr/local/bin/neondeck-server
ACCOUNT=neondeck

fail() {
    echo "Error: $*" >&2
    exit 1
}

[ "$(id -u)" -eq 0 ] || fail "run this script with sudo"
command -v systemctl >/dev/null || fail "this script needs systemd"

if [ "${1:-}" = "--uninstall" ]; then
    systemctl disable --now neondeck.service neondeck-backup.timer 2>/dev/null || true
    rm -f "$UNITS/neondeck.service" "$UNITS/neondeck-backup.service" \
        "$UNITS/neondeck-backup.timer" "$COMMAND"
    rm -rf "$APP"
    systemctl daemon-reload
    echo "Removed. The configuration ($ETC), the library ($DATA), and the user '$ACCOUNT' were kept."
    exit 0
fi
[ $# -eq 0 ] || fail "unknown option: $1"

REPO=$(cd "$(dirname "$0")/../.." && pwd)
[ -f "$REPO/index.html" ] && [ -f "$REPO/server/pyproject.toml" ] ||
    fail "run the script from a complete copy of the Neon Deck repository"

works() {
    "$1" -c 'import sys, venv, ensurepip, sqlite3, ssl; sys.exit(sys.version_info < (3, 11))' \
        2>/dev/null
}
if [ -n "${PYTHON:-}" ]; then
    works "$PYTHON" || fail "$PYTHON is not Python 3.11 or later with venv support"
else
    for name in python3 python3.14 python3.13 python3.12 python3.11; do
        if works "$name"; then
            PYTHON=$name
            break
        fi
    done
    [ -n "${PYTHON:-}" ] ||
        fail "Python 3.11 or later with venv support was not found. Install it (for example, python313 on openSUSE, or python3-venv on Debian and Ubuntu) and try again."
fi

# Everything is prepared aside, so a failed download leaves the old version running.
NEW=$APP.new
OLD=$APP.old
if [ ! -d "$APP" ] && [ -d "$OLD" ]; then
    mv "$OLD" "$APP"  # An earlier upgrade stopped halfway.
fi
rm -rf "$NEW" "$OLD"
trap 'rm -rf "$NEW"' EXIT
mkdir -p "$NEW/deck/dist" "$NEW/source"
chmod 755 "$NEW"
for item in index.html manifest.webmanifest sw.js assets lib; do
    cp -R "$REPO/$item" "$NEW/deck/"
done
cp "$REPO"/dist/app.bundle*.js "$NEW/deck/dist/"
cp -R "$REPO/server/neondeck_server" "$REPO/server/pyproject.toml" "$REPO/server/LICENSE" \
    "$NEW/source/"

echo "Creating the Python environment with $PYTHON"
"$PYTHON" -m venv "$NEW/venv"
if ! "$NEW/venv/bin/python" -m pip install --quiet --disable-pip-version-check \
    "$NEW/source[ffmpeg]"; then
    echo "The optional ffmpeg package is not available for this system; continuing without it."
    "$NEW/venv/bin/python" -m pip install --quiet --disable-pip-version-check "$NEW/source"
fi
rm -rf "$NEW/source"
# The environment records its own path in the start scripts.
sed "1s|$NEW|$APP|" "$NEW/venv/bin/neondeck-server" > "$NEW/start"
cat "$NEW/start" > "$NEW/venv/bin/neondeck-server"
rm "$NEW/start"
chown -R root:root "$NEW"
chmod -R u=rwX,go=rX "$NEW"

if ! id "$ACCOUNT" >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "$DATA" --no-create-home \
        --shell /sbin/nologin "$ACCOUNT"
fi
mkdir -p "$ETC" "$DATA"
chown "$ACCOUNT:$ACCOUNT" "$DATA"
chmod 700 "$DATA"
if [ ! -f "$ETC/config.toml" ]; then
    {
        echo "# Every option is explained in server/config.example.toml."
        echo "data_dir = \"$DATA\""
        echo "deck_dir = \"$APP/deck\""
        echo "# public_url = \"https://music.example.com\""
    } > "$ETC/config.toml"
fi
chown -R "root:$ACCOUNT" "$ETC"
chmod 750 "$ETC"
chmod 640 "$ETC/config.toml"

mkdir -p "$(dirname "$COMMAND")"
cat > "$COMMAND" <<END
#!/bin/sh
# Runs the server's commands as its own user, so it can always read its files.
[ "\$(id -u)" -eq 0 ] || { echo "Use: sudo $COMMAND" >&2; exit 1; }
exec runuser -u $ACCOUNT -- $APP/venv/bin/neondeck-server --config $ETC/config.toml "\$@"
END
chmod 755 "$COMMAND"

systemctl stop neondeck.service 2>/dev/null || true
if [ -d "$APP" ]; then
    mv "$APP" "$OLD"
fi
mv "$NEW" "$APP"
rm -rf "$OLD"
for unit in neondeck.service neondeck-backup.service neondeck-backup.timer; do
    cp "$REPO/server/deploy/systemd/$unit" "$UNITS/$unit"
    chmod 644 "$UNITS/$unit"
done
# SELinux decides what a service may run from the labels of its files.
if command -v restorecon >/dev/null; then
    restorecon -R "$APP" "$ETC" "$DATA" "$COMMAND" "$UNITS"/neondeck* || true
fi
systemctl daemon-reload
systemctl enable neondeck.service neondeck-backup.timer
systemctl restart neondeck.service neondeck-backup.timer
sleep 2
systemctl is-active --quiet neondeck.service ||
    fail "the service did not start. See: journalctl -u neondeck"

echo
echo "Neon Deck Server is running."
echo "  1. Set the admin password:  sudo $COMMAND admin set-password"
echo "  2. Open http://127.0.0.1:4040/admin on this computer, or see HTTPS in server/README.md."
echo "The user '$ACCOUNT' must be able to read the music folders."
