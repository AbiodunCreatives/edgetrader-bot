# Kairos on Oracle Cloud Always Free

Runs Kairos 24/7 on a free Oracle Cloud VM: `live-auto` (`@kairos15_bot`), the
Bayse + BTC recorder, the dashboard publisher, and optionally the paper runner.

## 1. Create the VM

1. Sign in at <https://cloud.oracle.com> and open **Compute > Instances > Create instance**.
2. Image: **Canonical Ubuntu 24.04**.
3. Shape: **VM.Standard.A1.Flex** (Ampere Arm, up to 4 OCPU / 24 GB free) or
   **VM.Standard.E2.1.Micro** (AMD, 1 GB). If A1 says "out of capacity", try
   another availability domain or use E2.1.Micro.
4. Add your SSH public key, create, and note the **public IP**.

## 2. Log in and install

```bash
ssh ubuntu@YOUR_PUBLIC_IP
sudo apt-get update -y && sudo apt-get install -y git
git clone --branch rebuild/v2-python https://github.com/AbiodunCreatives/edgetrader-bot.git
sudo bash edgetrader-bot/deploy/oracle/setup.sh
```

`setup.sh` is idempotent: run it again to pull updates and reinstall the units.
It installs the units but does **not** start them.

## 3. Add your keys

```bash
sudo nano /etc/kairos/kairos.env
```

Fill in `BAYSE_PUBLIC_KEY`, `BAYSE_SECRET_KEY`, `TELEGRAM_BOT_TOKEN`,
`TELEGRAM_ALLOWED_CHAT_IDS`, `GIST_ID` and `GITHUB_TOKEN`. Keep `TRADING_MODE=live`.
The file is readable only by root and the service.

## 4. Stop the old runner first

Only **one** process may poll `@kairos15_bot`. Stop the `live-auto` runner on the
previous machine **before** starting Oracle's `live-auto`, otherwise the two
Telegram pollers conflict and commands or receipts get lost.

## 5. Start

```bash
sudo systemctl enable --now kairos-live-auto kairos-recorder kairos-dashboard
sudo systemctl enable --now kairos-paper   # optional
```

`live-auto` always starts **disarmed**. Send `/auto on` in `@kairos15_bot` to arm it.

## 6. Check

```bash
systemctl status kairos-live-auto kairos-recorder kairos-dashboard
journalctl -u kairos-live-auto -f
journalctl -u kairos-recorder -n 50
```

Databases live in `/opt/kairos/data/`. To carry over existing history, copy
`kairos_live_auto.db`, `bayse_btc15m.db` and `kairos_paper.db` there while the
services are stopped, owned by `ubuntu`.

## Updating

```bash
cd edgetrader-bot && git pull --ff-only
sudo bash deploy/oracle/setup.sh
sudo systemctl restart kairos-live-auto kairos-recorder kairos-dashboard
```
