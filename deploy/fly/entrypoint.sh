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

# Dashboard snapshot publisher: pushes a read-only snapshot to the public Gist every 45s.
# Runs in a supervised loop so it restarts itself; failures never affect live-auto or the recorder.
if [[ -n "${KAIROS_GIST_TOKEN:-}" ]]; then
  echo "kairos: starting dashboard snapshot publisher in the background"
  (
    while true; do
      nice -n 10 python /app/scripts/publish_dashboard_snapshot.py \
        --gist-id "${KAIROS_GIST_ID:-627168659590f86c1a735348680b996b}" \
        --interval "${KAIROS_PUBLISH_INTERVAL:-45}" --heavy-every 10 || true
      echo "kairos: dashboard publisher exited; restarting in 30s"
      sleep 30
    done
  ) &
else
  echo "kairos: KAIROS_GIST_TOKEN not set; dashboard publisher disabled"
fi

echo "kairos: starting live-auto (starts disarmed)"
exec edgetrader live-auto --i-understand-real-money --db "${DATA_DIR}/kairos_live_auto.db"
