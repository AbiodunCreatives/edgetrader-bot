#!/usr/bin/env bash
# Idempotent Kairos setup for Oracle Cloud Always Free (Ubuntu 22.04 / 24.04).
# Installs dependencies, the repo, venv and systemd units. Does NOT start live-auto.
set -euo pipefail

REPO_URL="https://github.com/AbiodunCreatives/edgetrader-bot.git"
BRANCH="rebuild/v2-python"
APP_DIR="/opt/kairos/edgetrader-bot"
DATA_DIR="/opt/kairos/data"
ENV_DIR="/etc/kairos"
ENV_FILE="${ENV_DIR}/kairos.env"
RUN_USER="${SUDO_USER:-$USER}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo bash deploy/oracle/setup.sh" >&2
  exit 1
fi

echo "== Installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y git curl ca-certificates python3 python3-venv python3-pip

PY=python3
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "== python3 is older than 3.11, installing python3.11"
  apt-get install -y software-properties-common
  add-apt-repository -y ppa:deadsnakes/ppa
  apt-get update -y
  apt-get install -y python3.11 python3.11-venv
  PY=python3.11
fi

if ! command -v gh >/dev/null 2>&1; then
  echo "== Installing GitHub CLI (dashboard publisher)"
  apt-get install -y gh || echo "WARN: gh not installed; dashboard publishing will be disabled"
fi

echo "== Fetching Kairos (${BRANCH})"
install -d -o "$RUN_USER" -g "$(id -gn "$RUN_USER")" /opt/kairos "$DATA_DIR"
if [[ -d "${APP_DIR}/.git" ]]; then
  sudo -u "$RUN_USER" git -C "$APP_DIR" fetch origin "$BRANCH"
  sudo -u "$RUN_USER" git -C "$APP_DIR" checkout "$BRANCH"
  sudo -u "$RUN_USER" git -C "$APP_DIR" pull --ff-only origin "$BRANCH"
elif [[ -f "${HERE}/../../pyproject.toml" ]]; then
  # Running from a checkout: use it as the source.
  SRC="$(cd "${HERE}/../.." && pwd)"
  if [[ "$SRC" != "$APP_DIR" ]]; then
    sudo -u "$RUN_USER" git clone --branch "$BRANCH" "$SRC" "$APP_DIR" || cp -a "$SRC" "$APP_DIR"
    chown -R "$RUN_USER" "$APP_DIR"
  fi
else
  sudo -u "$RUN_USER" git clone --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
fi

echo "== Creating virtualenv"
if [[ ! -x "${APP_DIR}/.venv/bin/python" ]]; then
  sudo -u "$RUN_USER" "$PY" -m venv "${APP_DIR}/.venv"
fi
sudo -u "$RUN_USER" "${APP_DIR}/.venv/bin/python" -m pip install --upgrade pip
sudo -u "$RUN_USER" "${APP_DIR}/.venv/bin/python" -m pip install -e "$APP_DIR"

# The dashboard publisher and live-auto read fixed /workspace paths.
install -d /workspace
install -d -o "$RUN_USER" /workspace/edgetrader-data /workspace/edgetrader-bot

echo "== Environment file"
install -d -m 750 "$ENV_DIR"
if [[ ! -f "$ENV_FILE" ]]; then
  install -m 600 "${HERE}/kairos.env.example" "$ENV_FILE"
  echo "Created ${ENV_FILE} from the example. Fill in your keys before starting."
else
  chmod 600 "$ENV_FILE"
  echo "${ENV_FILE} already exists; left unchanged."
fi

echo "== Installing systemd units (User=${RUN_USER})"
for unit in kairos-live-auto kairos-recorder kairos-paper kairos-dashboard; do
  sed "s/__KAIROS_USER__/${RUN_USER}/g" "${HERE}/${unit}.service" > "/etc/systemd/system/${unit}.service"
  chmod 644 "/etc/systemd/system/${unit}.service"
done
systemctl daemon-reload

cat <<MSG

Kairos is installed. Services are NOT started yet.

Next steps:
  1. Stop the old live-auto runner on the previous machine first, so two
     Telegram pollers never fight over @kairos15_bot.
  2. Edit the secrets file:   sudo nano ${ENV_FILE}
  3. Start the services:      sudo systemctl enable --now kairos-live-auto kairos-recorder kairos-dashboard
     (optional paper runner): sudo systemctl enable --now kairos-paper
  4. Watch logs:              journalctl -u kairos-live-auto -f

live-auto always starts DISARMED. Send /auto on in Telegram to arm it.
MSG
