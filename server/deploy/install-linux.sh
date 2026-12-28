#!/bin/sh
# Installs or upgrades Neon Deck Server as a systemd service.
#
#   sudo sh server/deploy/install-linux.sh               install or upgrade
#   sudo sh server/deploy/install-linux.sh --uninstall   remove the program, keep the data
#
# The first installation asks for the program folder and the port. To answer in advance, or to
# change them later, add: --dir /srv/neondeck --port 4041
#
# PYTHON=/path/to/python3.13 chooses the interpreter.
set -eu

ETC=/etc/neondeck
DATA=/var/lib/neondeck
UNITS=/etc/systemd/system
COMMAND=/usr/local/bin/neondeck-server
ACCOUNT=neondeck
CONFIG=$ETC/config.toml

fail() {
    echo "Error: $*" >&2
    exit 1
}

# Only a folder created by this script may be replaced or deleted.
is_ours() {
    [ -f "$1/venv/bin/neondeck-server" ] && [ -f "$1/deck/index.html" ]
}

check_dir() {
    case $1 in
        *[!A-Za-z0-9._/-]*) echo "Use only letters without accents, digits, and . _ - / in the folder." ;;
        *//* | */./* | */../* | */. | */.. | */) echo "Write the folder in its simplest form, such as /srv/neondeck." ;;
        /tmp/* | /var/tmp/*) echo "The system deletes temporary folders." ;;
        "$DATA" | "$DATA"/* | "$ETC" | "$ETC"/*) echo "$1 is reserved for the server's data." ;;
        "${CURRENT:-//}"/*) echo "$1 is inside the current program folder, which will be replaced." ;;
        /*)
            if [ -e "$1" ] && ! is_ours "$1" && { [ ! -d "$1" ] || [ -n "$(ls -A "$1")" ]; }; then
                echo "$1 already has other content. Choose a new folder, such as $1/neondeck."
            else
                return 0
            fi ;;
        *) echo "Write the full path, such as /srv/neondeck." ;;
    esac
    return 1
}

check_port() {
    case $1 in
        "" | *[!0-9]* | 0* | ??????*) echo "The port must be a number from 1024 to 65535."; return 1 ;;
    esac
    if [ "$1" -lt 1024 ] || [ "$1" -gt 65535 ]; then
        echo "The port must be a number from 1024 to 65535."
        return 1
    fi
    if [ "$1" != "$RUNNING_PORT" ] && "$PYTHON" -c 'import socket, sys
sys.exit(socket.socket().connect_ex(("127.0.0.1", int(sys.argv[1]))))' "$1"; then
        echo "Another program already uses port $1."
        return 1
    fi
}

# ask QUESTION DEFAULT CHECK: leaves the accepted value in ANSWER.
ask() {
    while :; do
        printf '%s [%s]: ' "$1" "$2"
        read -r ANSWER || fail "no answer"
        ANSWER=${ANSWER:-$2}
        ANSWER=${ANSWER%/}
        if "$3" "$ANSWER"; then
            return 0
        fi
    done
}

# set_option NAME VALUE: changes one line of the configuration and keeps the rest.
set_option() {
    {
        grep -q "^$1 *=" "$CONFIG" || echo "$1 = $2"
        sed "s|^$1 *=.*|$1 = $2|" "$CONFIG"
    } > "$CONFIG.new"
    cat "$CONFIG.new" > "$CONFIG"
    rm "$CONFIG.new"
}

APP=
PORT=
UNINSTALL=
while [ $# -gt 0 ]; do
    case $1 in
        --uninstall) UNINSTALL=1 ;;
        --dir | --port)
            [ $# -ge 2 ] || fail "$1 needs a value"
            [ -n "${2%/}" ] || fail "$1 cannot be '$2'"
            if [ "$1" = --dir ]; then APP=${2%/}; else PORT=$2; fi
            shift ;;
        *) fail "unknown option: $1" ;;
    esac
    shift
done

[ "$(id -u)" -eq 0 ] || fail "run this script with sudo"
command -v systemctl >/dev/null || fail "this script needs systemd"

# The installed service tells where the program is.
CURRENT=
if [ -f "$UNITS/neondeck.service" ]; then
    CURRENT=$(sed -n 's|^ExecStart=\(/.*\)/venv/bin/neondeck-server .*|\1|p' "$UNITS/neondeck.service")
fi

if [ -n "$UNINSTALL" ]; then
    systemctl disable --now neondeck.service neondeck-backup.timer 2>/dev/null || true
    rm -f "$UNITS/neondeck.service" "$UNITS/neondeck-backup.service" \
        "$UNITS/neondeck-backup.timer" "$COMMAND"
    if [ -n "$CURRENT" ] && is_ours "$CURRENT"; then
        rm -rf "$CURRENT"
    fi
    systemctl daemon-reload
    echo "Removed. The configuration ($ETC), the library ($DATA), and the user '$ACCOUNT' were kept."
    exit 0
fi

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

SAVED_PORT=
if [ -f "$CONFIG" ]; then
    SAVED_PORT=$(sed -n 's/^port *= *\([0-9][0-9]*\).*/\1/p' "$CONFIG")
fi
RUNNING_PORT=
if [ -n "$CURRENT" ]; then
    RUNNING_PORT=${SAVED_PORT:-4040}
fi
if [ -z "$APP" ]; then
    APP=${CURRENT:-/opt/neondeck}
    if [ -z "$CURRENT" ] && [ -t 0 ]; then
        ask "Program folder" "$APP" check_dir
        APP=$ANSWER
    fi
fi
if [ -z "$PORT" ]; then
    PORT=${SAVED_PORT:-4040}
    if [ -z "$CURRENT" ] && [ -t 0 ]; then
        ask "Port" "$PORT" check_port
        PORT=$ANSWER
    fi
fi

# Everything is prepared aside, so a failed download leaves the old version running.
NEW=$APP.neondeck-new
OLD=$APP.neondeck-old
if [ ! -d "$APP" ] && [ -d "$OLD" ]; then
    mv "$OLD" "$APP"  # An earlier upgrade stopped halfway.
fi
PROBLEM=$(check_dir "$APP") || fail "$PROBLEM"
if [ "$PORT" != "$RUNNING_PORT" ]; then
    PROBLEM=$(check_port "$PORT") || fail "$PROBLEM"
fi
echo "Installing in $APP, port $PORT"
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
runuser -u "$ACCOUNT" -- test -r "$NEW/deck/index.html" ||
    fail "the user '$ACCOUNT' cannot enter $(dirname "$APP"). Choose another folder with --dir."
mkdir -p "$ETC" "$DATA"
chown "$ACCOUNT:$ACCOUNT" "$DATA"
chmod 700 "$DATA"
if [ ! -f "$CONFIG" ]; then
    {
        echo "# Every option is explained in server/config.example.toml."
        echo "data_dir = \"$DATA\""
        echo "deck_dir = \"$APP/deck\""
        echo "port = $PORT"
        echo "# public_url = \"https://music.example.com\""
    } > "$CONFIG"
else
    if [ "$PORT" != "${SAVED_PORT:-4040}" ]; then
        set_option port "$PORT"
    fi
    # Follows the program to another folder, but respects a deck kept elsewhere.
    DECK=$(sed -n 's|^deck_dir *= *"\(.*\)".*|\1|p' "$CONFIG")
    if [ -n "$DECK" ] && [ "$DECK" != "$APP/deck" ] &&
        { [ "$DECK" = "$CURRENT/deck" ] || [ ! -d "$DECK" ]; }; then
        set_option deck_dir "\"$APP/deck\""
    fi
fi
chown -R "root:$ACCOUNT" "$ETC"
chmod 750 "$ETC"
chmod 640 "$CONFIG"

mkdir -p "$(dirname "$COMMAND")"
cat > "$COMMAND" <<END
#!/bin/sh
# Runs the server's commands as its own user, so it can always read its files.
[ "\$(id -u)" -eq 0 ] || { echo "Use: sudo $COMMAND" >&2; exit 1; }
exec runuser -u $ACCOUNT -- $APP/venv/bin/neondeck-server --config $CONFIG "\$@"
END
chmod 755 "$COMMAND"

systemctl stop neondeck.service 2>/dev/null || true
if [ -d "$APP" ]; then
    mv "$APP" "$OLD"
fi
mv "$NEW" "$APP"
rm -rf "$OLD"
for unit in neondeck.service neondeck-backup.service neondeck-backup.timer; do
    sed "s|/opt/neondeck/|$APP/|" "$REPO/server/deploy/systemd/$unit" > "$UNITS/$unit"
    chmod 644 "$UNITS/$unit"
done
# SELinux decides what a service may run from the labels of its files.
if command -v restorecon >/dev/null; then
    restorecon -R "$APP" "$ETC" "$DATA" "$COMMAND" "$UNITS"/neondeck* || true
    # Outside /opt, the default label does not let systemd start the program.
    chcon -R -t bin_t "$APP/venv/bin" 2>/dev/null || true
fi
systemctl daemon-reload
systemctl enable neondeck.service neondeck-backup.timer
systemctl restart neondeck.service neondeck-backup.timer
sleep 2
systemctl is-active --quiet neondeck.service ||
    fail "the service did not start. See: journalctl -u neondeck"
if [ -n "$CURRENT" ] && [ "$CURRENT" != "$APP" ] && is_ours "$CURRENT"; then
    rm -rf "$CURRENT"  # The program moved to another folder.
fi

echo
echo "Neon Deck Server is running."
echo "  1. Set the admin password:  sudo $COMMAND admin set-password"
echo "  2. Open http://127.0.0.1:$PORT/admin on this computer, or see HTTPS in server/README.md."
echo "The configuration is in $CONFIG, and the library in $DATA."
echo "The user '$ACCOUNT' must be able to read the music folders."
