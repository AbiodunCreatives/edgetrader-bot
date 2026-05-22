"""
Quick manual test for the live price fetching logic.
Mirrors what src/services/price/crypto.ts does.

Run: python test_price.py
"""

import requests
from datetime import datetime, timezone

COINGECKO_URL = "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd"
BINANCE_URL   = "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT"

# ── Fetch live price ─────────────────────────────────────────────────────────

def fetch_coingecko() -> float:
    r = requests.get(COINGECKO_URL, timeout=5)
    r.raise_for_status()
    return r.json()["bitcoin"]["usd"]

def fetch_binance() -> float:
    r = requests.get(BINANCE_URL, timeout=5)
    r.raise_for_status()
    return float(r.json()["price"])

def fetch_live_price():
    try:
        price = fetch_coingecko()
        return price, "CoinGecko"
    except Exception as e:
        print(f"  CoinGecko failed: {e} — trying Binance...")

    try:
        price = fetch_binance()
        return price, "Binance"
    except Exception as e:
        raise RuntimeError(f"Both sources failed. Last error: {e}")

# ── Tests ────────────────────────────────────────────────────────────────────

def test_live_price():
    print("\n[TEST 1] Fetch live BTC price")
    price, source = fetch_live_price()
    fetched_at = datetime.now(timezone.utc).isoformat()
    print(f"  Price:     ${price:,.2f}")
    print(f"  Source:    {source}")
    print(f"  Fetched:   {fetched_at}")
    assert price > 0, "Price must be positive"
    print("  PASS")
    return price, source

def test_required_move(live_price: float):
    print("\n[TEST 2] Calculate required move for BTC $150,000 market")
    target = 150_000
    required_move_pct = ((target - live_price) / live_price) * 100
    direction = "gain" if required_move_pct >= 0 else "decline"
    print(f"  Live price:     ${live_price:,.2f}")
    print(f"  Target:         ${target:,.2f}")
    print(f"  Required move:  {abs(required_move_pct):.1f}% {direction}")
    assert required_move_pct != 0, "Required move should not be zero"
    print("  PASS")

def test_stale_price_detection():
    """
    Simulates the bot receiving a hardcoded/cached price of $103,000
    and checks it differs from the live price.
    """
    print("\n[TEST 3] Stale price detection (hardcoded $103,000 vs live)")
    hardcoded = 103_000
    live_price, _ = fetch_live_price()
    diff_pct = abs((live_price - hardcoded) / hardcoded) * 100
    print(f"  Hardcoded:  ${hardcoded:,.2f}")
    print(f"  Live:       ${live_price:,.2f}")
    print(f"  Divergence: {diff_pct:.1f}%")
    if diff_pct > 1.0:
        print("  FLAGGED — prices differ by more than 1%. Stale data would skew analysis.")
    else:
        print("  OK — prices are within 1% (market may actually be near $103k right now).")
    print("  PASS")

def test_both_sources_independently():
    print("\n[TEST 4] Both sources independently")
    try:
        cg = fetch_coingecko()
        print(f"  CoinGecko:  ${cg:,.2f}  PASS")
    except Exception as e:
        print(f"  CoinGecko:  FAIL ({e})")

    try:
        bn = fetch_binance()
        print(f"  Binance:    ${bn:,.2f}  PASS")
    except Exception as e:
        print(f"  Binance:    FAIL ({e})")

# ── Main ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("=" * 50)
    print("  BTC Live Price — Manual Test")
    print("=" * 50)

    live_price, source = test_live_price()
    test_required_move(live_price)
    test_stale_price_detection()
    test_both_sources_independently()

    print("\n" + "=" * 50)
    print("  All tests done.")
    print("=" * 50)
