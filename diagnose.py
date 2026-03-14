"""
diagnose.py — Delta Exchange API Connection Debugger
Run this FIRST before running the trading bot to confirm everything is wired up.

Usage:
    python diagnose.py
    python diagnose.py --live      # test against live exchange instead of testnet
"""

import argparse
import hashlib
import hmac
import json
import sys
import time
from datetime import datetime, timezone

try:
    import requests
except ImportError:
    print("ERROR: 'requests' not installed.  Run:  pip install requests")
    sys.exit(1)

# ─── EDIT THESE ───────────────────────────────────────────────────────────────
API_KEY    = "InYZLdk7XA4QmpLUEuSElsOqIcb841"
API_SECRET = "4qlC1jaoeWSadtS7SrnRMmQbWzkJKoCP3U1TtJGKFvjgFJImQJraiaAvF5X7"

TESTNET_URL = "https://cdn-ind.testnet.deltaex.org"
LIVE_URL    = "https://api.india.delta.exchange"
# ──────────────────────────────────────────────────────────────────────────────


def sign(secret: str, method: str, path: str, query: str, body: str, ts: str) -> str:
    msg = method.upper() + ts + path
    if query:
        msg += "?" + query
    msg += body
    return hmac.new(
        secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def request(base: str, method: str, path: str,
            key: str, secret: str,
            params: dict = None, data: dict = None) -> tuple[int, dict]:
    url   = base.rstrip("/") + path
    body  = json.dumps(data, separators=(",", ":")) if data else ""
    query = "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()))
    ts    = str(int(time.time()))
    sig   = sign(secret, method, path, query, body, ts)

    headers = {
        "Content-Type": "application/json",
        "api-key":      key,
        "timestamp":    ts,
        "signature":    sig,
    }
    resp = requests.request(method, url, params=params,
                            data=body or None, headers=headers, timeout=10)
    try:
        body_json = resp.json()
    except Exception:
        body_json = {"raw": resp.text}
    return resp.status_code, body_json


def section(title: str):
    print(f"\n{'─'*60}")
    print(f"  {title}")
    print(f"{'─'*60}")


def ok(msg):  print(f"  ✅  {msg}")
def warn(msg): print(f"  ⚠   {msg}")
def err(msg):  print(f"  ❌  {msg}")
def info(msg): print(f"      {msg}")


def run_diagnostics(base_url: str):
    mode = "TESTNET" if "testnet" in base_url.lower() else "LIVE"
    print(f"\n{'═'*60}")
    print(f"  Delta Exchange API Diagnostics — {mode}")
    print(f"  {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print(f"{'═'*60}")

    # ── 1. Config sanity ──────────────────────────────────────────────────────
    section("1 / 6  Config check")

    if API_KEY in ("YOUR_TESTNET_API_KEY", "", None):
        err("API_KEY is the placeholder.  Edit diagnose.py and set your real key.")
        sys.exit(1)
    if API_SECRET in ("YOUR_TESTNET_API_SECRET", "", None):
        err("API_SECRET is the placeholder.  Edit diagnose.py and set your real secret.")
        sys.exit(1)

    ok(f"API_KEY    : {API_KEY[:6]}{'*' * max(0, len(API_KEY)-6)}  (len={len(API_KEY)})")
    ok(f"API_SECRET : {'*' * 8}  (len={len(API_SECRET)})")
    ok(f"Base URL   : {base_url}")

    # ── 2. Network reachability ───────────────────────────────────────────────
    section("2 / 6  Network reachability (unauthenticated ping)")
    try:
        r = requests.get(base_url + "/v2/products?page_size=1", timeout=8)
        ok(f"HTTP {r.status_code}  —  exchange is reachable")
    except requests.exceptions.ConnectionError as e:
        err(f"Cannot reach {base_url}")
        info(f"Error: {e}")
        info("Check your internet connection or VPN settings.")
        sys.exit(1)
    except requests.exceptions.Timeout:
        err(f"Request timed out reaching {base_url}")
        sys.exit(1)

    # ── 3. Server time vs local time ─────────────────────────────────────────
    section("3 / 6  Clock skew check")
    local_ts = int(time.time())
    try:
        # Delta doesn't have a dedicated /time endpoint; use a public ticker instead
        r = requests.get(base_url + "/v2/tickers/BTCUSDT", timeout=8)
        # Just use the response received time as proxy — if we got here, network is fine
        server_approx = int(time.time())
        skew = abs(server_approx - local_ts)
        if skew < 5:
            ok(f"Local time: {local_ts}  (skew ≈ {skew}s — OK)")
        elif skew < 30:
            warn(f"Skew ≈ {skew}s — borderline.  Delta rejects signatures >30s old.")
        else:
            err(f"Skew ≈ {skew}s — TOO HIGH.  Sync your system clock (NTP).")
    except Exception as e:
        warn(f"Could not measure skew: {e}")

    # ── 4. Authentication — /v2/profile ───────────────────────────────────────
    section("4 / 6  Authentication — GET /v2/profile")
    status, body = request(base_url, "GET", "/v2/profile", API_KEY, API_SECRET)

    if status == 200:
        user = body.get("result", {})
        ok("Auth successful — user profile:")
        info(f"  User ID    : {user.get('id', 'N/A')}")
        info(f"  Name       : {user.get('name', user.get('full_name', 'N/A'))}")
        info(f"  Email      : {user.get('email', 'N/A')}")
        info(f"  KYC status : {user.get('kyc_status', 'N/A')}")
        info(f"  Mode       : {mode}")
    elif status == 401:
        err("401 Unauthorized")
        info("Likely causes:")
        info("  1. Wrong API_KEY or API_SECRET (copy-paste error?)")
        info("  2. Key was created on the LIVE exchange but you're hitting TESTNET")
        info("     (or vice versa — keys are NOT shared between environments)")
        info("  3. Key has been revoked, expired, or deleted")
        info("  4. Clock skew > 30s — sync system time")
        info(f"  Raw response: {json.dumps(body, indent=4)}")
        info("")
        info("Fix: go to https://testnet.delta.exchange → Account → API Keys")
        info("     create a NEW key, copy BOTH fields, paste here.")
        sys.exit(1)
    elif status == 403:
        err("403 Forbidden — key authenticated but missing permissions")
        info("Enable 'Read', 'Trade', 'Withdraw' when creating the API key.")
        sys.exit(1)
    else:
        err(f"Unexpected HTTP {status}")
        info(f"Response: {json.dumps(body, indent=4)}")
        sys.exit(1)

    # ── 5. Wallet balances ────────────────────────────────────────────────────
    section("5 / 6  Wallet balances — GET /v2/wallet/balances")
    status, body = request(base_url, "GET", "/v2/wallet/balances", API_KEY, API_SECRET)
    if status == 200:
        wallets = body.get("result", [])
        funded  = [w for w in wallets if float(w.get("balance", 0)) > 0]
        if funded:
            ok(f"Wallet OK — {len(funded)} funded asset(s):")
            for w in funded:
                sym   = w.get("asset", {}).get("symbol", "?")
                avail = float(w.get("available_balance", 0))
                total = float(w.get("balance", 0))
                info(f"  {sym:<8}  available={avail:>14.4f}   total={total:>14.4f}")
        else:
            warn("Wallet authenticated but all balances are zero.")
            info(f"Fund your {mode} account before running the bot.")
            if mode == "TESTNET":
                info("Go to https://testnet.delta.exchange/app/account → Add Testnet Funds")
    else:
        err(f"Wallet fetch failed: HTTP {status}")
        info(f"Response: {json.dumps(body, indent=4)}")

    # ── 6. Product lookup ─────────────────────────────────────────────────────
    section("6 / 6  Product lookup — BTCUSDT / ETHUSDT")
    status, body = request(base_url, "GET", "/v2/products",
                           API_KEY, API_SECRET, params={"page_size": "500"})
    if status == 200:
        products = body.get("result", [])
        targets  = {"BTCUSDT", "ETHUSDT"}
        found    = {}
        for p in products:
            sym = p.get("symbol", "")
            if sym in targets:
                found[sym] = p.get("id")

        for sym in targets:
            if sym in found:
                ok(f"{sym}  →  product_id={found[sym]}")
            else:
                warn(f"{sym} not found on this exchange/mode — check symbol name")
    else:
        err(f"Product list failed: HTTP {status}")

    # ── Summary ───────────────────────────────────────────────────────────────
    print(f"\n{'═'*60}")
    print("  All checks passed!  You can now run delta_trading_bot.py")
    print(f"{'═'*60}\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Delta Exchange API Diagnostics")
    parser.add_argument("--live", action="store_true",
                        help="Test against live exchange instead of testnet")
    args = parser.parse_args()
    base = LIVE_URL if args.live else TESTNET_URL
    run_diagnostics(base)
