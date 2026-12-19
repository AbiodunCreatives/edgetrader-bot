#!/usr/bin/env bash
# Kairos Fly.io entrypoint: runs live-auto in the foreground so Fly supervises it.
set -euo pipefail

DATA_DIR="${KAIROS_DATA_DIR:-/data}"
if [[ ! -d "$DATA_DIR" ]]; then
  echo "kairos: data directory $DATA_DIR is missing (volume not mounted?)" >&2
  exit 1
fi
if [[ ! -w "$DATA_DIR" ]]; then
  echo "kairos: data directory $DATA_DIR is not writable" >&2
  exit 1
fi

missing=()
for var in BAYSE_PUBLIC_KEY BAYSE_SECRET_KEY TELEGRAM_BOT_TOKEN TELEGRAM_ALLOWED_CHAT_IDS; do
  if [[ -z "${!var:-}" ]]; then
    missing+=("$var")
  fi
done
if (( ${#missing[@]} > 0 )); then
  echo "kairos: missing required secrets: ${missing[*]}" >&2
  exit 1
fi

if [[ "${ENABLE_RECORDER:-0}" == "1" ]]; then
  echo "kairos: starting recorder in the background"
  edgetrader record --db "${DATA_DIR}/bayse_btc15m.db" --interval 5 &
fi

echo "kairos: starting live-auto (starts disarmed)"
exec edgetrader live-auto --i-understand-real-money --db "${DATA_DIR}/kairos_live_auto.db"
