#!/usr/bin/env bash
set -euo pipefail

service=instagram-mange
repo=https://github.com/ramin346/instagram-mange.git
data=/var/lib/instagram-mange
checkout="$data/app"
config=/etc/instagram-mange.env
unit=/etc/systemd/system/instagram-mange.service

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

if (( EUID != 0 )); then
    fail "Run the installation command as root or through sudo."
fi
if ! command -v apt-get >/dev/null || ! command -v systemctl >/dev/null || [[ ! -d /run/systemd/system ]]; then
    fail "This installer requires Ubuntu or Debian with a running systemd."
fi

token=
owner=
if [[ ! -f "$config" ]]; then
    [[ -c /dev/tty ]] || fail "Open an interactive SSH terminal to enter the Telegram credentials."
    read -r -s -p 'Telegram bot token: ' token </dev/tty || fail "No token received."
    printf '\n' >/dev/tty
    [[ "$token" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || fail "Enter the token issued by BotFather."
    read -r -p 'Your numeric Telegram user ID: ' owner </dev/tty || fail "No user ID received."
    [[ "$owner" =~ ^[1-9][0-9]*$ ]] || fail "Enter your numeric Telegram user ID."
fi

installer_files=$(mktemp -d)
trap 'rm -rf -- "$installer_files"' EXIT

if ! command -v git >/dev/null || ! command -v curl >/dev/null ||
   [[ ! -s /etc/ssl/certs/ca-certificates.crt ]]; then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends git curl ca-certificates
fi

if ! id "$service" >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "$data" --shell /usr/sbin/nologin "$service"
fi
install -d -m 0700 -o "$service" -g "$service" "$data"

as_service() (
    cd -- "$data" || return
    runuser -u "$service" -- env HOME="$data" UV_PYTHON_INSTALL_DIR="$data/python" "$@"
)

if [[ ! -x "$data/bin/uv" ]]; then
    curl -fsSL https://astral.sh/uv/install.sh -o "$installer_files/uv.sh"
    as_service env UV_INSTALL_DIR="$data/bin" UV_NO_MODIFY_PATH=1 sh <"$installer_files/uv.sh"
fi
as_service "$data/bin/uv" python install 3.12
python_path=$(as_service "$data/bin/uv" python find --managed-python 3.12)

if [[ ! -d "$checkout/.git" ]]; then
    as_service git clone "$repo" "$checkout"
elif [[ "$(as_service git -C "$checkout" remote get-url origin)" != "$repo" ]]; then
    fail "Existing checkout has an unexpected origin at $checkout."
fi

if [[ ! -f "$config" ]]; then
    (
        umask 077
        printf 'TELEGRAM_BOT_TOKEN=%s\nTELEGRAM_OWNER_ID=%s\n' "$token" "$owner" >"$installer_files/bot.env"
    )
    install -m 0600 -o root -g root "$installer_files/bot.env" "$config"
fi
unset token owner

cat >"$installer_files/bot.service" <<EOF
[Unit]
Description=Instagram cleanup Telegram bot
After=network-online.target
Wants=network-online.target

[Service]
User=$service
Group=$service
WorkingDirectory=$checkout
EnvironmentFile=$config
ExecStart=$python_path $checkout/launch.py
Restart=on-failure
RestartSec=10
UMask=0077

[Install]
WantedBy=multi-user.target
EOF
install -m 0644 "$installer_files/bot.service" "$unit"
systemctl daemon-reload
systemctl enable --now "$service"

printf 'Waiting for the bot to connect to Telegram…\n'
for ((attempt=0; attempt<72; attempt++)); do
    if [[ -f "$checkout/.runtime/ready" ]] && systemctl is-active --quiet "$service"; then
        printf 'Installed and running. Open your bot in Telegram and send /login.\n'
        exit 0
    fi
    sleep 5
done
fail "The service has not connected to Telegram. Check: journalctl -u $service -n 50 --no-pager"
