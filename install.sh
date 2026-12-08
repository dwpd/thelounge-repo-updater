#!/usr/bin/env bash
# Install and schedule The Lounge .deb mirror.
#
#   ./install.sh                         # sync now + daily cron job at 04:47
#   ./install.sh --mode systemd          # use a systemd user timer instead
#   ./install.sh --mode none             # sync now, do not schedule
#   ./install.sh --credential-file ~/domains/obsidian-repo/.git/credentials
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$SCRIPT_DIR/mirror.py"
PYTHON="$(command -v python3)"
DEST="${THELOUNGE_REPO_DIR:-$HOME/domains/thelounge-repo}"
REMOTE="${THELOUNGE_REPO_REMOTE:-https://github.com/dwpd/thelounge-repo.git}"
BASE_URL="${THELOUNGE_BASE_URL:-https://thelounge-repo.peterborough.dev/}"
WORKER_NAME="${THELOUNGE_WORKER_NAME:-thelounge-repo}"
KEEP=1
MODE=cron
TIME=04:47
CREDENTIAL_FILE=""
NO_GIT=0

usage() {
  sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dest) DEST="${2:?--dest needs a value}"; shift 2 ;;
    --remote) REMOTE="${2:?--remote needs a value}"; shift 2 ;;
    --base-url) BASE_URL="${2:?--base-url needs a value}"; shift 2 ;;
    --worker-name) WORKER_NAME="${2:?--worker-name needs a value}"; shift 2 ;;
    --keep) KEEP="${2:?--keep needs a value}"; shift 2 ;;
    --time) TIME="${2:?--time needs a value}"; shift 2 ;;
    --mode) MODE="${2:?--mode needs a value}"; shift 2 ;;
    --credential-file) CREDENTIAL_FILE="${2:?--credential-file needs a value}"; shift 2 ;;
    --no-git) NO_GIT=1; shift ;;
    -h|--help) usage 0 ;;
    *) echo "unknown argument: $1" >&2; usage 1 ;;
  esac
done

case "$MODE" in cron|systemd|none) ;; *) echo "--mode must be cron, systemd or none" >&2; exit 1 ;; esac
[[ "$KEEP" =~ ^[1-9][0-9]*$ ]] || { echo "--keep must be a positive integer" >&2; exit 1; }
[[ "$TIME" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] || { echo "--time must be HH:MM (24-hour)" >&2; exit 1; }

HOUR="${TIME%%:*}"
MINUTE="${TIME##*:}"
MINUTE=$((10#$MINUTE))
HOUR=$((10#$HOUR))
DEST="${DEST/#\~/$HOME}"
BASE_URL="${BASE_URL%/}/"

EXTRA=()
[[ -n "$CREDENTIAL_FILE" ]] && EXTRA+=(--credential-file "$CREDENTIAL_FILE")
[[ "$NO_GIT" == 1 ]] && EXTRA+=(--no-git)

echo "==> Syncing $DEST"
"$PYTHON" "$SCRIPT" --dest "$DEST" --remote "$REMOTE" --base-url "$BASE_URL" \
  --worker-name "$WORKER_NAME" --keep "$KEEP" "${EXTRA[@]}"

if [[ "$MODE" == none ]]; then
  echo "==> Skipping scheduler (--mode none)"
  exit 0
fi

if [[ "$MODE" == cron ]]; then
  LOG_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/thelounge-deb-mirror"
  mkdir -p "$LOG_DIR"
  CRON_LINE="$MINUTE $HOUR * * * $PYTHON \"$SCRIPT\" --dest \"$DEST\" --remote \"$REMOTE\" --base-url \"$BASE_URL\" --worker-name \"$WORKER_NAME\" --keep $KEEP"
  [[ -n "$CREDENTIAL_FILE" ]] && CRON_LINE+=" --credential-file \"$CREDENTIAL_FILE\""
  [[ "$NO_GIT" == 1 ]] && CRON_LINE+=" --no-git"
  CRON_LINE+=" >> \"$LOG_DIR/cron.log\" 2>&1 # managed: thelounge-deb-mirror"
  TMP="$(mktemp)"
  trap 'rm -f "$TMP"' EXIT
  crontab -l 2>/dev/null | grep -vF '# managed: thelounge-deb-mirror' > "$TMP" || true
  printf '%s\n' "$CRON_LINE" >> "$TMP"
  crontab "$TMP"
  echo "==> Installed crontab entry: daily at $TIME"
  echo "    Logs: $LOG_DIR/cron.log"
  echo "    Verify: crontab -l | grep thelounge-deb-mirror"
else
  UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  mkdir -p "$UNIT_DIR"
  {
    echo "[Unit]"
    echo "Description=Mirror The Lounge .deb releases into apt branches"
    echo "Documentation=file://$SCRIPT_DIR/README.md"
    echo "After=network-online.target"
    echo "Wants=network-online.target"
    echo
    echo "[Service]"
    echo "Type=oneshot"
    printf 'ExecStart=%s "%s" --dest "%s" --remote "%s" --base-url "%s" --worker-name "%s" --keep %s' \
      "$PYTHON" "$SCRIPT" "$DEST" "$REMOTE" "$BASE_URL" "$WORKER_NAME" "$KEEP"
    [[ -n "$CREDENTIAL_FILE" ]] && printf ' --credential-file "%s"' "$CREDENTIAL_FILE"
    [[ "$NO_GIT" == 1 ]] && printf ' --no-git'
    echo
    echo "Nice=10"
    echo "IOSchedulingClass=idle"
  } > "$UNIT_DIR/thelounge-deb-mirror.service"
  {
    echo "[Unit]"
    echo "Description=Daily refresh of The Lounge .deb mirror"
    echo
    echo "[Timer]"
    echo "OnCalendar=*-*-* $HOUR:$MINUTE:00"
    echo "RandomizedDelaySec=30m"
    echo "Persistent=true"
    echo "Unit=thelounge-deb-mirror.service"
    echo
    echo "[Install]"
    echo "WantedBy=timers.target"
  } > "$UNIT_DIR/thelounge-deb-mirror.timer"
  systemctl --user daemon-reload
  systemctl --user enable --now thelounge-deb-mirror.timer
  echo "==> Enabled systemd user timer: daily at $TIME (+ up to 30m jitter)"
  echo "    Logs: journalctl --user -u thelounge-deb-mirror.service"
  if [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null || true)" != yes ]]; then
    echo "    NOTE: user timers stop when you log out. To run while logged out:"
    echo "          sudo loginctl enable-linger $USER"
  fi
fi

cat <<EOF

Done. Flat site committed to main in:
  $DEST

Site root:
  index.html
  _redirects
  wrangler.jsonc
  stable/
  testing/

Channel URLs:
  ${BASE_URL}stable/
  ${BASE_URL}testing/

Point the Cloudflare Worker/Pages project at the main branch, using the
repository root as static assets.
EOF
