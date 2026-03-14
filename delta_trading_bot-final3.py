"""
Delta Exchange Crypto Trading Bot
Supports BTC/ETH perpetual futures on testnet
Indicators: EMA, RSI, MACD, Bollinger Bands, ATR, Volume Profile
+ Gann Cosmogram (Square of Nine, Gann Angles, Gann Fan)
"""

import hashlib
import hmac
import time
import json
import math
import logging
import ssl
import threading
import platform
from datetime import datetime, timezone
from typing import Optional
import requests
import numpy as np
from dataclasses import dataclass, field
from collections import deque

# ── SSL certificate resolution ────────────────────────────────────────────────
# macOS ships Python without the system CA store wired in.
# We resolve the best cert bundle at import time so both REST and WebSocket
# connections use the same trusted root CAs.

def _resolve_cafile():
    """Return path to a trusted CA bundle, or None to use Python default."""
    # 1. certifi is the gold standard — works on all platforms
    try:
        import certifi
        return certifi.where()
    except ImportError:
        pass
    # 2. macOS fallback: the bundle created by 'Install Certificates.command'
    if platform.system() == "Darwin":
        import os
        for candidate in [
            "/etc/ssl/cert.pem",                              # usually present
            "/usr/local/etc/openssl/cert.pem",               # homebrew openssl
            "/opt/homebrew/etc/openssl@3/cert.pem",          # homebrew ARM
        ]:
            if os.path.exists(candidate):
                return candidate
    return None   # let Python use its compiled-in default


SSL_CAFILE = _resolve_cafile()

def _make_ssl_context() -> ssl.SSLContext:
    """Return an SSLContext that trusts the resolved CA bundle."""
    ctx = ssl.create_default_context()
    if SSL_CAFILE:
        ctx.load_verify_locations(cafile=SSL_CAFILE)
    return ctx

# ─── CONFIG ───────────────────────────────────────────────────────────────────

BASE_URL = "https://cdn-ind.testnet.deltaex.org"

# ⚠️  Replace with your testnet API keys from delta.exchange testnet
API_KEY    = "InYZLdk7XA4QmpLUEuSElsOqIcb841"
API_SECRET = "4qlC1jaoeWSadtS7SrnRMmQbWzkJKoCP3U1TtJGKFvjgFJImQJraiaAvF5X7"

# ─────────────────────────────────────────────────────────────────────────────
# FUTURES vs SPOT — what this bot trades
# ─────────────────────────────────────────────────────────────────────────────
# Delta Exchange is a DERIVATIVES exchange — it does NOT offer spot trading.
# Every product here is a derivative contract:
#
#   perpetual_futures  — no expiry, funding rate every 8h, can go long OR short
#   futures            — fixed expiry date (e.g. BTCUSD_30Jun)
#   options            — calls/puts (not used in this bot)
#   spreads            — calendar spreads (not used in this bot)
#
# This bot trades PERPETUAL FUTURES only (perpetual_futures).
# That means:
#   ✅  You can go LONG (buy) or SHORT (sell) on leverage
#   ✅  No delivery / expiry to worry about
#   ✅  Positions earn/pay funding every 8 hours
#   ❌  No actual BTC/ETH changes hands — it is purely cash-settled in USDT/USD
#   ❌  NOT spot trading — you are NOT buying real crypto
#
# SYMBOL NOTES — testnet vs live:
#   Testnet perpetuals use inverse (coin-margined) symbols:  BTCUSD, ETHUSD
#   Live perpetuals use USDT-margined symbols:               BTCUSDT, ETHUSDT
#   The bot auto-detects based on BASE_URL.  If you hit a 404 on products,
#   run diagnose.py to list available symbols and update SYMBOLS below.
# ─────────────────────────────────────────────────────────────────────────────

# Testnet uses coin-margined inverse perpetuals (BTCUSD / ETHUSD)
# Live uses USDT-margined perpetuals (BTCUSDT / ETHUSDT)
# Switch the correct set by commenting/uncommenting:

# ─────────────────────────────────────────────────────────────────────────────
# ASSET UNIVERSE
# ─────────────────────────────────────────────────────────────────────────────
# All symbols are PERPETUAL FUTURES on Delta Exchange.
# Testnet uses inverse (coin-margined) symbols: BTCUSD, ETHUSD, etc.
# Live uses USDT-margined symbols: BTCUSDT, ETHUSDT, etc.
#
# To disable a symbol temporarily, comment it out — no other changes needed.
# Max concurrent open positions is controlled by MAX_OPEN_POSITIONS below.
# ─────────────────────────────────────────────────────────────────────────────

MAX_OPEN_POSITIONS = 10   # never hold more than this many positions at once

if "testnet" in BASE_URL.lower():
    SYMBOLS = {
        # ── Large caps ────────────────────────────────────────────────────────
        "BTC":  "BTCUSD",      # Bitcoin        — highest liquidity
        "ETH":  "ETHUSD",      # Ethereum       — high liquidity
        # ── Mid caps ─────────────────────────────────────────────────────────
        "SOL":  "SOLUSD",      # Solana
        "BNB":  "BNBUSD",      # BNB Chain
        "XRP":  "XRPUSD",      # Ripple
        "DOGE": "DOGEUSD",     # Dogecoin
        # ── Alt caps ──────────────────────────────────────────────────────────
        "AVAX": "AVAXUSD",     # Avalanche
        "LINK": "LINKUSD",     # Chainlink
        "ARB":  "ARBUSD",      # Arbitrum
        "OP":   "OPUSD",       # Optimism
        "MATIC":"MATICUSD",    # Polygon
        "SUI":  "SUIUSD",      # Sui
    }
else:
    SYMBOLS = {
        "BTC":  "BTCUSDT",
        "ETH":  "ETHUSDT",
        "SOL":  "SOLUSDT",
        "BNB":  "BNBUSDT",
        "XRP":  "XRPUSDT",
        "DOGE": "DOGEUSDT",
        "AVAX": "AVAXUSDT",
        "LINK": "LINKUSDT",
        "ARB":  "ARBUSDT",
        "OP":   "OPUSDT",
        "MATIC":"MATICUSDT",
        "SUI":  "SUIUSDT",
    }

# ── Per-asset trading config ──────────────────────────────────────────────────
# size     = contracts per trade (adjust to your balance)
# leverage = requested leverage (if exchange rejects it, default is used)
# stop_pct = stop-loss distance from entry
# tp_pct   = take-profit distance from entry
# Higher-volatility alts get wider stops and smaller size.

TRADE_CONFIG = {
    "BTC":  {"size": 100,    "leverage": 200, "stop_pct": 0.015, "tp_pct": 0.030},
    "ETH":  {"size": 100,    "leverage": 100, "stop_pct": 0.018, "tp_pct": 0.036},
    "SOL":  {"size": 0.5,    "leverage": 20, "stop_pct": 0.025, "tp_pct": 0.050},
    "BNB":  {"size": 1,    "leverage": 20, "stop_pct": 0.020, "tp_pct": 0.040},
    "XRP":  {"size": 10,   "leverage": 20, "stop_pct": 0.025, "tp_pct": 0.050},
    "DOGE": {"size": 100,  "leverage": 100, "stop_pct": 0.030, "tp_pct": 0.060},
    "AVAX": {"size": 1,    "leverage": 3, "stop_pct": 0.028, "tp_pct": 0.056},
    "LINK": {"size": 1,    "leverage": 3, "stop_pct": 0.028, "tp_pct": 0.056},
    "ARB":  {"size": 10,   "leverage": 3, "stop_pct": 0.030, "tp_pct": 0.060},
    "OP":   {"size": 10,   "leverage": 3, "stop_pct": 0.030, "tp_pct": 0.060},
    "MATIC":{"size": 10,   "leverage": 3, "stop_pct": 0.030, "tp_pct": 0.060},
    "SUI":  {"size": 10,   "leverage": 3, "stop_pct": 0.035, "tp_pct": 0.070},
}

CANDLE_INTERVAL  = "5m"     # 5-minute candles
CANDLE_LOOKBACK  = 200      # Number of candles to fetch
POLL_INTERVAL_S  = 300       # Seconds between strategy ticks

# ── Multi-Timeframe (MTF) filter ──────────────────────────────────────────────
# Controls how the 15m trend affects 5m signals.
#
#   "strict"  — opposing 15m trend BLOCKS the trade entirely  ← default (safest)
#   "warn"    — opposing 15m trend reduces confidence by 30% but never blocks
#   "off"     — MTF filter completely disabled, all signals pass through
#
# During testing, use "off" or "warn" so orders always reach execution.
# Switch to "strict" for live trading to avoid counter-trend trades.
MTF_MODE = "off"    # "strict" | "warn" | "off"
MTF_INTERVAL = "15m" # timeframe to use for the higher-TF trend check

# ── Telegram (optional) ───────────────────────────────────────────────────────
# Get a bot token from @BotFather, then message your bot to get your chat_id
# Leave blank to disable
TELEGRAM_BOT_TOKEN = ""    # e.g. "7123456789:AAF..."
TELEGRAM_CHAT_ID   = ""    # e.g. "123456789"

# ── Trailing stop (per-symbol override, falls back to TRADE_CONFIG stop_pct) ──
TRAILING_STOP_PCT    = 0.012   # 1.2% trail distance once armed
TRAILING_ACTIVATE_PCT = 0.005  # arm after 0.5% profit

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("delta_bot.log"),
    ],
)
log = logging.getLogger("DeltaBot")


# ─── DELTA REST CLIENT ────────────────────────────────────────────────────────

class DeltaClient:
    def __init__(self, base_url: str, api_key: str, api_secret: str):
        self.base_url   = base_url.rstrip("/")
        self.api_key    = api_key
        self.api_secret = api_secret
        self.session    = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})
        # Pin the CA bundle so macOS Python finds the right certs
        if SSL_CAFILE:
            self.session.verify = SSL_CAFILE
            log.debug(f"REST SSL CA: {SSL_CAFILE}")
        else:
            log.debug("REST SSL CA: Python default")

    def _sign(self, method: str, path: str, query: str, body: str, ts: str) -> str:
        # Delta Exchange signature: METHOD + timestamp + path + ?query + body
        msg = method.upper() + ts + path
        if query:
            msg += "?" + query
        msg += body
        return hmac.new(
            self.api_secret.encode("utf-8"),
            msg.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def _request(self, method: str, path: str, params=None, data=None, auth=False):
        url  = self.base_url + path
        body = json.dumps(data, separators=(",", ":")) if data else ""

        # Build query string in sorted order for consistent signing
        query = ""
        if params:
            query = "&".join(f"{k}={v}" for k, v in sorted(params.items()))

        ts = str(int(time.time()))

        headers = {"Content-Type": "application/json"}
        if auth:
            sig = self._sign(method.upper(), path, query, body, ts)
            headers.update({
                "api-key":   self.api_key,
                "timestamp": ts,
                "signature": sig,
            })

        resp = self.session.request(
            method, url,
            params=params,
            data=body if body else None,
            headers=headers,
            timeout=10,
        )

        # On error, include the response body in the exception for easier debugging
        if not resp.ok:
            try:
                err_body = resp.json()
            except Exception:
                err_body = resp.text
            raise requests.HTTPError(
                f"{resp.status_code} {resp.reason} — {err_body}",
                response=resp,
            )

        return resp.json()

    # ── Market Data ──────────────────────────────────────────────────────────

    def get_ticker(self, symbol: str) -> dict:
        return self._request("GET", f"/v2/tickers/{symbol}")

    def get_ohlcv(self, symbol: str, resolution: str, start: int, end: int) -> list:
        """Fetch OHLCV candles. resolution: 1, 3, 5, 15, 30, 60, 120, 240, 1D"""
        res = self._request("GET", "/v2/history/candles", params={
            "symbol":     symbol,
            "resolution": resolution,
            "start":      start,
            "end":        end,
        })
        return res.get("result", [])

    def get_orderbook(self, symbol: str) -> dict:
        return self._request("GET", f"/v2/l2orderbook/{symbol}")

    def get_products(self) -> list:
        res = self._request("GET", "/v2/products")
        return res.get("result", [])

    # ── Account ───────────────────────────────────────────────────────────────

    def get_wallet(self) -> list:
        res = self._request("GET", "/v2/wallet/balances", auth=True)
        return res.get("result", [])

    def get_user(self) -> dict:
        """Fetch authenticated user profile — used to verify API key is working."""
        res = self._request("GET", "/v2/profile", auth=True)
        return res.get("result", {})

    def get_positions(self) -> list:
        res = self._request("GET", "/v2/positions/margined", auth=True)
        return res.get("result", [])

    def get_position(self, product_id: int) -> Optional[dict]:
        res = self._request("GET", f"/v2/positions", params={"product_id": product_id}, auth=True)
        return res.get("result")

    # ── Orders ────────────────────────────────────────────────────────────────

    def place_order(self, product_id: int, side: str, size: float,
                    order_type: str = "market_order",
                    limit_price: float = None,
                    stop_price: float = None,
                    reduce_only: bool = False) -> dict:
        payload = {
            "product_id":  product_id,
            "side":        side,             # "buy" | "sell"
            "size":        str(size),
            "order_type":  order_type,
            "reduce_only": reduce_only,
        }
        if limit_price:
            payload["limit_price"] = str(limit_price)
        if stop_price:
            payload["stop_price"] = str(stop_price)

        return self._request("POST", "/v2/orders", data=payload, auth=True)

    def place_bracket_order(self, product_id: int, side: str, size: float,
                             stop_loss_pct: float, take_profit_pct: float,
                             entry_price: float) -> dict:
        """Place entry + bracket (SL + TP) order."""
        sl_price = entry_price * (1 - stop_loss_pct) if side == "buy" \
                   else entry_price * (1 + stop_loss_pct)
        tp_price = entry_price * (1 + take_profit_pct) if side == "buy" \
                   else entry_price * (1 - take_profit_pct)

        payload = {
            "product_id":         product_id,
            "side":               side,
            "size":               str(size),
            "order_type":         "market_order",
            "bracket_stop_loss_limit_price":   str(round(sl_price, 2)),
            "bracket_stop_loss_price":         str(round(sl_price, 2)),
            "bracket_take_profit_limit_price": str(round(tp_price, 2)),
            "bracket_take_profit_price":       str(round(tp_price, 2)),
        }
        return self._request("POST", "/v2/orders/bracket", data=payload, auth=True)

    def place_order_with_sl_tp(self, product_id: int, side: str, size: float,
                               sl_price: float, tp_price: float) -> dict:
        """
        Place a market entry order then immediately place bracket SL+TP orders.
        Delta's /v2/orders/bracket requires an existing position; this method
        opens the position first then attaches the bracket in one combined call
        using the bracket fields on a regular order — which is what Delta actually
        supports for new entries.
        """
        payload = {
            "product_id":  product_id,
            "side":        side,
            "size":        str(size),
            "order_type":  "market_order",
            # Bracket fields accepted on the entry order itself
            "bracket_stop_loss_limit_price":   str(round(sl_price, 2)),
            "bracket_stop_loss_price":         str(round(sl_price, 2)),
            "bracket_take_profit_limit_price": str(round(tp_price, 2)),
            "bracket_take_profit_price":       str(round(tp_price, 2)),
        }
        return self._request("POST", "/v2/orders", data=payload, auth=True)

    def cancel_all_orders(self, product_id: int) -> dict:
        return self._request("DELETE", "/v2/orders/all",
                             data={"product_id": product_id}, auth=True)

    def set_leverage(self, product_id: int, leverage: int) -> dict:
        # Correct endpoint: POST /v2/products/{id}/orders/leverage
        return self._request(
            "POST", f"/v2/products/{product_id}/orders/leverage",
            data={"leverage": str(leverage)},
            auth=True,
        )


# ─── TECHNICAL INDICATORS ────────────────────────────────────────────────────

class Indicators:

    @staticmethod
    def ema(data: np.ndarray, period: int) -> np.ndarray:
        k = 2 / (period + 1)
        result = np.zeros_like(data)
        result[0] = data[0]
        for i in range(1, len(data)):
            result[i] = data[i] * k + result[i - 1] * (1 - k)
        return result

    @staticmethod
    def rsi(close: np.ndarray, period: int = 14) -> np.ndarray:
        delta = np.diff(close)
        gain  = np.where(delta > 0, delta, 0.0)
        loss  = np.where(delta < 0, -delta, 0.0)
        avg_g = np.zeros(len(close))
        avg_l = np.zeros(len(close))
        avg_g[period] = gain[:period].mean()
        avg_l[period] = loss[:period].mean()
        for i in range(period + 1, len(close)):
            avg_g[i] = (avg_g[i - 1] * (period - 1) + gain[i - 1]) / period
            avg_l[i] = (avg_l[i - 1] * (period - 1) + loss[i - 1]) / period
        rs  = np.where(avg_l == 0, 100, avg_g / avg_l)
        rsi = 100 - (100 / (1 + rs))
        rsi[:period] = np.nan
        return rsi

    @staticmethod
    def macd(close: np.ndarray, fast=12, slow=26, signal=9):
        ema_fast   = Indicators.ema(close, fast)
        ema_slow   = Indicators.ema(close, slow)
        macd_line  = ema_fast - ema_slow
        signal_line = Indicators.ema(macd_line, signal)
        histogram  = macd_line - signal_line
        return macd_line, signal_line, histogram

    @staticmethod
    def bollinger_bands(close: np.ndarray, period=20, std_dev=2):
        n = len(close)
        sma   = np.full(n, np.nan)
        upper = np.full(n, np.nan)
        lower = np.full(n, np.nan)
        for i in range(period - 1, n):
            window = close[i - period + 1 : i + 1]
            m = window.mean()
            s = window.std(ddof=0)
            sma[i]   = m
            upper[i] = m + std_dev * s
            lower[i] = m - std_dev * s
        return upper, sma, lower

    @staticmethod
    def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period=14) -> np.ndarray:
        tr1 = high - low
        tr2 = np.abs(high[1:] - close[:-1])
        tr3 = np.abs(low[1:]  - close[:-1])
        tr  = np.maximum(tr1[1:], np.maximum(tr2, tr3))
        tr  = np.concatenate([[tr1[0]], tr])
        atr = np.zeros_like(tr)
        atr[period - 1] = tr[:period].mean()
        for i in range(period, len(tr)):
            atr[i] = (atr[i - 1] * (period - 1) + tr[i]) / period
        return atr

    @staticmethod
    def vwap(high, low, close, volume) -> np.ndarray:
        typical = (high + low + close) / 3
        cum_tp_vol = np.cumsum(typical * volume)
        cum_vol    = np.cumsum(volume)
        return cum_tp_vol / cum_vol

    @staticmethod
    def supertrend(high, low, close, period=10, multiplier=3.0):
        atr = Indicators.atr(high, low, close, period)
        hl2 = (high + low) / 2
        upper = hl2 + multiplier * atr
        lower = hl2 - multiplier * atr
        trend = np.ones(len(close))   # 1 = bullish, -1 = bearish
        for i in range(1, len(close)):
            if close[i] > upper[i - 1]:
                trend[i] = 1
            elif close[i] < lower[i - 1]:
                trend[i] = -1
            else:
                trend[i] = trend[i - 1]
        return trend, upper, lower

    @staticmethod
    def stoch_rsi(close: np.ndarray, rsi_period=14,
                  stoch_period=14, k_period=3, d_period=3):
        """Stochastic RSI — %K and %D lines, range 0-100."""
        rsi = Indicators.rsi(close, rsi_period)
        stoch_k = np.full_like(rsi, 50.0)
        for i in range(stoch_period, len(rsi)):
            window = rsi[i - stoch_period + 1: i + 1]
            lo, hi = np.nanmin(window), np.nanmax(window)
            if hi - lo > 0:
                stoch_k[i] = (rsi[i] - lo) / (hi - lo) * 100
        # Smooth %K
        k_smooth = np.convolve(stoch_k, np.ones(k_period) / k_period, mode="same")
        d_smooth = np.convolve(k_smooth, np.ones(d_period) / d_period, mode="same")
        return k_smooth, d_smooth

    @staticmethod
    def obv(close: np.ndarray, volume: np.ndarray) -> np.ndarray:
        """On-Balance Volume."""
        obv = np.zeros(len(close))
        for i in range(1, len(close)):
            if close[i] > close[i - 1]:
                obv[i] = obv[i - 1] + volume[i]
            elif close[i] < close[i - 1]:
                obv[i] = obv[i - 1] - volume[i]
            else:
                obv[i] = obv[i - 1]
        return obv

    @staticmethod
    def ichimoku(high: np.ndarray, low: np.ndarray, close: np.ndarray,
                 tenkan=9, kijun=26, senkou_b=52):
        """
        Ichimoku Cloud components:
        - tenkan_sen  (conversion line)
        - kijun_sen   (base line)
        - senkou_a    (leading span A, displaced 26 forward)
        - senkou_b    (leading span B, displaced 26 forward)
        - chikou_span (lagging span, close displaced -26)
        """
        def mid(h, l, p):
            result = np.full(len(h), np.nan)
            for i in range(p - 1, len(h)):
                result[i] = (h[i - p + 1:i + 1].max() + l[i - p + 1:i + 1].min()) / 2
            return result

        tenkan_sen  = mid(high, low, tenkan)
        kijun_sen   = mid(high, low, kijun)
        senkou_a    = (tenkan_sen + kijun_sen) / 2
        senkou_b_v  = mid(high, low, senkou_b)
        chikou_span = close.copy()
        return tenkan_sen, kijun_sen, senkou_a, senkou_b_v, chikou_span

    @staticmethod
    def williams_r(high: np.ndarray, low: np.ndarray,
                   close: np.ndarray, period=14) -> np.ndarray:
        """Williams %R — range -100 to 0.  < -80 oversold, > -20 overbought."""
        wr = np.full(len(close), np.nan)
        for i in range(period - 1, len(close)):
            hh = high[i - period + 1:i + 1].max()
            ll = low[i - period + 1:i + 1].min()
            if hh - ll > 0:
                wr[i] = (hh - close[i]) / (hh - ll) * -100
        return wr


# ─── GANN COSMOGRAM ──────────────────────────────────────────────────────────

class GannCosmogram:
    """
    W.D. Gann – Square of Nine & Gann Angles
    ─────────────────────────────────────────
    Square of Nine: numbers spiral outward from 1.
    Key price levels are found where the square root of price ± 0.5 lands on
    cardinal / diagonal angles (0°, 45°, 90°, 135°, 180°, 225°, 270°, 315°).

    Gann Fan angles: 1×1, 2×1, 4×1, 8×1 (up-trend) and reverses (down-trend).
    The 1×1 (45°) is the most important.
    """

    ANGLES_DEG = [0, 45, 90, 135, 180, 225, 270, 315, 360]

    @staticmethod
    def square_of_nine_levels(price: float, steps: int = 8) -> dict:
        """
        Return support/resistance levels around price using Gann Square of Nine.
        Formula: level = (sqrt(price) ± n * 0.5)^2  for n = 1..steps
        Plus angles: every 45° bump = +0.125 on the root.
        """
        root = math.sqrt(price)
        levels = {}
        for n in range(1, steps + 1):
            for sign, label in [(+1, "R"), (-1, "S")]:
                r = root + sign * n * 0.125   # 0.125 = 45° increment
                lv = round(r * r, 2)
                levels[f"{label}{n}"] = lv
        return levels

    @staticmethod
    def gann_angles(anchor_price: float, anchor_time_idx: int,
                    current_time_idx: int,
                    price_scale: float = 1.0) -> dict:
        """
        Classic Gann Fan angles projected from anchor point.
        angle_price = anchor + dt * slope  (in price units per bar)

        price_scale: how many price units = 1 time unit (tune to asset).
        Default ratios: 1×1, 2×1, 4×1, 8×1 up and down.
        """
        dt = current_time_idx - anchor_time_idx
        slopes = {
            "8×1 up":   8 * price_scale,
            "4×1 up":   4 * price_scale,
            "2×1 up":   2 * price_scale,
            "1×1 up":   1 * price_scale,
            "1×2 up":   0.5 * price_scale,
            "1×1 down": -1 * price_scale,
            "2×1 down": -2 * price_scale,
        }
        return {name: round(anchor_price + dt * s, 2) for name, s in slopes.items()}

    @staticmethod
    def cardinal_cross(price: float) -> dict:
        """
        Find which Cardinal Cross position (N/S/E/W) the price falls on.
        These are the strongest Gann S/R levels.
        """
        root   = math.sqrt(price)
        frac   = root % 1.0          # fractional part of sqrt
        angle  = frac * 360          # map to 0-360°
        cross  = {
            "N (0°/360°)":  (angle < 22.5 or angle >= 337.5),
            "E (90°)":      (67.5 <= angle < 112.5),
            "S (180°)":     (157.5 <= angle < 202.5),
            "W (270°)":     (247.5 <= angle < 292.5),
            "NE (45°)":     (22.5 <= angle < 67.5),
            "SE (135°)":    (112.5 <= angle < 157.5),
            "SW (225°)":    (202.5 <= angle < 247.5),
            "NW (315°)":    (292.5 <= angle < 337.5),
        }
        active = [k for k, v in cross.items() if v]
        return {"angle": round(angle, 2), "position": active[0] if active else "?"}

    @staticmethod
    def gann_signal(price: float, prev_price: float, levels: dict) -> str:
        """
        Simple Gann signal: is price breaking through a key S9 level?
        Returns "BUY", "SELL", or "NEUTRAL"
        """
        r1 = levels.get("R1", price * 1.01)
        s1 = levels.get("S1", price * 0.99)
        if prev_price < r1 <= price:
            return "BUY"
        if prev_price > s1 >= price:
            return "SELL"
        return "NEUTRAL"


# ─── STRATEGY ────────────────────────────────────────────────────────────────

@dataclass
class Signal:
    direction: str       # "BUY" | "SELL" | "NEUTRAL"
    confidence: float    # 0.0 – 1.0
    reasons: list = field(default_factory=list)
    price: float = 0.0


class Strategy:
    """
    Multi-indicator confluence strategy:
    ─ EMA 9/21 cross  (trend)
    ─ RSI 14          (momentum / divergence)
    ─ MACD            (momentum confirm)
    ─ Bollinger Bands  (mean reversion / breakout)
    ─ ATR             (volatility filter)
    ─ SuperTrend      (trend filter)
    ─ VWAP            (institutional bias)
    ─ Gann S9 + Angles (S/R levels + timing)
    """

    MIN_CONFIDENCE = 0.20   # ⚠ TESTING ONLY — lower back to 0.55 before live trading

    def analyse(self, ohlcv: list, symbol: str) -> Signal:
        if len(ohlcv) < 50:
            return Signal("NEUTRAL", 0.0, ["Insufficient data"])

        c = np.array([x["close"] for x in ohlcv], dtype=float)
        h = np.array([x["high"]  for x in ohlcv], dtype=float)
        l = np.array([x["low"]   for x in ohlcv], dtype=float)
        v = np.array([x["volume"] for x in ohlcv], dtype=float)

        # ── Indicators ────────────────────────────────────────────────────────
        ema9  = Indicators.ema(c, 9)
        ema21 = Indicators.ema(c, 21)
        ema50 = Indicators.ema(c, 50)
        rsi   = Indicators.rsi(c, 14)
        macd_line, signal_line, hist = Indicators.macd(c)
        bb_u, bb_m, bb_l = Indicators.bollinger_bands(c)
        atr   = Indicators.atr(h, l, c)
        trend, st_up, st_dn = Indicators.supertrend(h, l, c)
        vwap  = Indicators.vwap(h, l, c, v)

        # ── Gann ──────────────────────────────────────────────────────────────
        cur_price  = c[-1]
        prev_price = c[-2]
        gann_levels = GannCosmogram.square_of_nine_levels(cur_price)
        gann_cross  = GannCosmogram.cardinal_cross(cur_price)
        gann_sig    = GannCosmogram.gann_signal(cur_price, prev_price, gann_levels)
        gann_angles = GannCosmogram.gann_angles(
            anchor_price=c[-50], anchor_time_idx=0,
            current_time_idx=49, price_scale=atr[-1]
        )

        # ── Additional indicators ─────────────────────────────────────────────
        stoch_k, stoch_d = Indicators.stoch_rsi(c)
        obv_line         = Indicators.obv(c, v)
        obv_ema          = Indicators.ema(obv_line, 21)
        wr               = Indicators.williams_r(h, l, c, 14)
        ten, kij, spa, spb, chi = Indicators.ichimoku(h, l, c)

        # ── Score each condition ──────────────────────────────────────────────
        bull_score = 0.0
        bear_score = 0.0
        reasons_bull: list[str] = []
        reasons_bear: list[str] = []
        total_checks = 14   # increased from 9

        # 1. EMA cross
        if ema9[-1] > ema21[-1] and ema9[-2] <= ema21[-2]:
            bull_score += 1; reasons_bull.append("EMA9 crossed above EMA21")
        elif ema9[-1] < ema21[-1] and ema9[-2] >= ema21[-2]:
            bear_score += 1; reasons_bear.append("EMA9 crossed below EMA21")
        elif ema9[-1] > ema21[-1]:
            bull_score += 0.5; reasons_bull.append("EMA9 > EMA21")
        else:
            bear_score += 0.5; reasons_bear.append("EMA9 < EMA21")

        # 2. RSI 14
        cur_rsi = rsi[-1]
        if cur_rsi < 30:
            bull_score += 1.0; reasons_bull.append(f"RSI deeply oversold ({cur_rsi:.1f})")
        elif cur_rsi < 45:
            bull_score += 0.5; reasons_bull.append(f"RSI oversold zone ({cur_rsi:.1f})")
        elif cur_rsi > 70:
            bear_score += 1.0; reasons_bear.append(f"RSI deeply overbought ({cur_rsi:.1f})")
        elif cur_rsi > 55:
            bear_score += 0.5; reasons_bear.append(f"RSI overbought zone ({cur_rsi:.1f})")

        # 3. MACD histogram
        if hist[-1] > 0 and hist[-2] <= 0:
            bull_score += 1; reasons_bull.append("MACD histogram bullish cross")
        elif hist[-1] < 0 and hist[-2] >= 0:
            bear_score += 1; reasons_bear.append("MACD histogram bearish cross")
        elif hist[-1] > hist[-2] > 0:
            bull_score += 0.5; reasons_bull.append("MACD histogram rising")
        elif hist[-1] < hist[-2] < 0:
            bear_score += 0.5; reasons_bear.append("MACD histogram falling")

        # 4. Bollinger Bands — use last non-NaN value
        valid_bb = ~np.isnan(bb_u) & ~np.isnan(bb_l) & ~np.isnan(bb_m)
        if valid_bb.any():
            last_bb = np.where(valid_bb)[0][-1]
            bbu, bbm, bbl = bb_u[last_bb], bb_m[last_bb], bb_l[last_bb]
            if cur_price < bbl:
                bull_score += 1; reasons_bull.append(f"Price below lower BB ({cur_price:.2f} < {bbl:.2f})")
            elif cur_price > bbu:
                bear_score += 1; reasons_bear.append(f"Price above upper BB ({cur_price:.2f} > {bbu:.2f})")
            elif cur_price > bbm:
                bull_score += 0.3; reasons_bull.append(f"Price above BB mid ({bbm:.2f})")
            else:
                bear_score += 0.3; reasons_bear.append(f"Price below BB mid ({bbm:.2f})")
        else:
            reasons_bull.append("BB: insufficient data")

        # 5. SuperTrend
        if trend[-1] == 1:
            bull_score += 1; reasons_bull.append("SuperTrend: bullish")
        else:
            bear_score += 1; reasons_bear.append("SuperTrend: bearish")

        # 6. VWAP
        if cur_price > vwap[-1]:
            bull_score += 0.5; reasons_bull.append(f"Above VWAP ({vwap[-1]:.2f})")
        else:
            bear_score += 0.5; reasons_bear.append(f"Below VWAP ({vwap[-1]:.2f})")

        # 7. EMA50 macro trend
        if cur_price > ema50[-1]:
            bull_score += 0.5; reasons_bull.append(f"Price > EMA50 ({ema50[-1]:.2f})")
        else:
            bear_score += 0.5; reasons_bear.append(f"Price < EMA50 ({ema50[-1]:.2f})")

        # 8. ATR volatility gate
        vol_ratio = atr[-1] / cur_price
        if vol_ratio < 0.002:
            reasons_bull.append("⚠ Very low volatility — confidence halved")
            bull_score *= 0.5; bear_score *= 0.5
        elif vol_ratio > 0.05:
            reasons_bull.append("⚠ Extreme volatility — confidence reduced")
            bull_score *= 0.8; bear_score *= 0.8

        # 9. Stochastic RSI
        sk, sd = stoch_k[-1], stoch_d[-1]
        if sk < 20 and sd < 20 and sk > sd:
            bull_score += 1; reasons_bull.append(f"StochRSI oversold cross-up (K={sk:.1f} D={sd:.1f})")
        elif sk > 80 and sd > 80 and sk < sd:
            bear_score += 1; reasons_bear.append(f"StochRSI overbought cross-down (K={sk:.1f} D={sd:.1f})")
        elif sk > sd and sk < 50:
            bull_score += 0.4; reasons_bull.append(f"StochRSI bullish ({sk:.1f})")
        elif sk < sd and sk > 50:
            bear_score += 0.4; reasons_bear.append(f"StochRSI bearish ({sk:.1f})")

        # 10. OBV trend
        obv_rising = obv_line[-1] > obv_ema[-1] and obv_line[-3] < obv_ema[-3]
        obv_falling = obv_line[-1] < obv_ema[-1] and obv_line[-3] > obv_ema[-3]
        if obv_rising:
            bull_score += 0.7; reasons_bull.append("OBV crossed above its EMA (accumulation)")
        elif obv_falling:
            bear_score += 0.7; reasons_bear.append("OBV crossed below its EMA (distribution)")
        elif obv_line[-1] > obv_ema[-1]:
            bull_score += 0.3
        else:
            bear_score += 0.3

        # 11. Williams %R
        wr_val = wr[-1] if not np.isnan(wr[-1]) else -50
        if wr_val < -80:
            bull_score += 0.8; reasons_bull.append(f"Williams %R oversold ({wr_val:.1f})")
        elif wr_val > -20:
            bear_score += 0.8; reasons_bear.append(f"Williams %R overbought ({wr_val:.1f})")

        # 12. Ichimoku Cloud
        if not np.isnan(spa[-1]) and not np.isnan(spb[-1]):
            cloud_top = max(spa[-1], spb[-1])
            cloud_bot = min(spa[-1], spb[-1])
            if cur_price > cloud_top:
                bull_score += 1; reasons_bull.append(f"Price above Ichimoku cloud ({cloud_top:.2f})")
            elif cur_price < cloud_bot:
                bear_score += 1; reasons_bear.append(f"Price below Ichimoku cloud ({cloud_bot:.2f})")
            else:
                reasons_bull.append("Price inside Ichimoku cloud (indecision)")
            # Tenkan/Kijun cross
            if not np.isnan(ten[-1]) and not np.isnan(kij[-1]):
                if ten[-1] > kij[-1] and ten[-2] <= kij[-2]:
                    bull_score += 0.5; reasons_bull.append("Ichimoku TK bullish cross")
                elif ten[-1] < kij[-1] and ten[-2] >= kij[-2]:
                    bear_score += 0.5; reasons_bear.append("Ichimoku TK bearish cross")

        # 13. Gann Square of Nine
        if gann_sig == "BUY":
            bull_score += 1; reasons_bull.append(
                f"Gann S9 breakout above R1={gann_levels['R1']} "
                f"[{gann_cross['position']} {gann_cross['angle']:.1f}°]"
            )
        elif gann_sig == "SELL":
            bear_score += 1; reasons_bear.append(
                f"Gann S9 breakdown below S1={gann_levels['S1']} "
                f"[{gann_cross['position']} {gann_cross['angle']:.1f}°]"
            )

        # 14. Gann Cardinal Cross bonus
        if gann_cross["position"] in ("N (0°/360°)", "E (90°)", "S (180°)", "W (270°)"):
            bonus_msg = f"Gann cardinal cross: {gann_cross['position']} (+0.5)"
            if bull_score >= bear_score:
                bull_score += 0.5; reasons_bull.append(bonus_msg)
            else:
                bear_score += 0.5; reasons_bear.append(bonus_msg)

        # ── Final decision ────────────────────────────────────────────────────
        if bull_score > bear_score:
            conf = min(bull_score / total_checks, 1.0)
            return Signal("BUY", conf, reasons_bull, cur_price)
        elif bear_score > bull_score:
            conf = min(bear_score / total_checks, 1.0)
            return Signal("SELL", conf, reasons_bear, cur_price)
        else:
            return Signal("NEUTRAL", 0.0, ["No clear direction"], cur_price)


# ─── POSITION SIZER ──────────────────────────────────────────────────────────

class PositionSizer:
    """
    Dynamic position sizing using fixed fractional risk (default 1% of balance).
    size = (balance × risk_pct) / (entry_price × stop_pct)

    Also implements a simplified Kelly Criterion estimate:
    kelly_fraction = win_rate - (1 - win_rate) / reward_risk_ratio
    Capped at 0.25 to avoid over-betting.
    """
    MAX_RISK_PCT   = 0.01    # 1% of balance per trade
    MIN_SIZE_USD   = 10.0    # minimum notional value
    KELLY_CAP      = 0.25

    @staticmethod
    def fixed_fractional(balance: float, entry_price: float,
                         stop_pct: float,
                         risk_pct: float = None) -> float:
        """
        Returns number of contracts sized so that if SL hits,
        we lose at most risk_pct of balance.
        """
        risk_pct = risk_pct or PositionSizer.MAX_RISK_PCT
        if entry_price <= 0 or stop_pct <= 0:
            return 0.0
        risk_usd      = balance * risk_pct
        stop_distance = entry_price * stop_pct
        raw_size      = risk_usd / stop_distance
        # Enforce minimum notional
        min_size = PositionSizer.MIN_SIZE_USD / entry_price
        size     = max(raw_size, min_size)
        return round(size, 6)

    @staticmethod
    def kelly(balance: float, entry_price: float,
              stop_pct: float, tp_pct: float,
              win_rate: float) -> float:
        """
        Kelly-sized position.  win_rate from recent TradeStats.
        Falls back to fixed_fractional if win_rate is unknown.
        """
        if win_rate <= 0 or win_rate >= 1:
            return PositionSizer.fixed_fractional(balance, entry_price, stop_pct)
        reward_risk = tp_pct / stop_pct
        kelly_f = win_rate - (1 - win_rate) / reward_risk
        kelly_f = max(0.0, min(kelly_f, PositionSizer.KELLY_CAP))
        if kelly_f == 0:
            return 0.0
        risk_usd      = balance * kelly_f * PositionSizer.MAX_RISK_PCT
        stop_distance = entry_price * stop_pct
        size          = risk_usd / stop_distance
        min_size      = PositionSizer.MIN_SIZE_USD / entry_price
        return round(max(size, min_size), 6)


# ─── MULTI-TIMEFRAME FILTER ───────────────────────────────────────────────────

class MultiTimeframeFilter:
    """
    Fetches a higher-timeframe candle series (default 15m) and checks
    whether the macro trend agrees with the signal from the 5m strategy.

    Logic:
    - Higher-TF bullish:  EMA9 > EMA21 on 15m  AND  price > EMA50 on 15m
    - Higher-TF bearish:  EMA9 < EMA21 on 15m  AND  price < EMA50 on 15m
    - Neutral:            conflicting signals

    A BUY signal on 5m is approved only if HTF is bullish or neutral.
    A SELL signal is approved only if HTF is bearish or neutral.
    Neutral HTF reduces confidence by 20% but does NOT block the trade.
    """
    HTF_INTERVAL  = MTF_INTERVAL  # set via MTF_INTERVAL config
    HTF_LOOKBACK  = 100     # candles

    def __init__(self, client: "DeltaClient"):
        self.client  = client
        self._cache: dict[str, tuple[float, str]] = {}  # sym → (ts, trend)
        self._ttl    = 14 * 60   # cache 14 minutes (slightly less than one 15m candle)

    def get_htf_trend(self, symbol: str) -> str:
        """Returns 'BULL', 'BEAR', or 'NEUTRAL'."""
        now = time.time()
        cached = self._cache.get(symbol)
        if cached and (now - cached[0]) < self._ttl:
            return cached[1]

        try:
            end   = int(now)
            start = end - self.HTF_LOOKBACK * 15 * 60
            candles = self.client.get_ohlcv(symbol, self.HTF_INTERVAL, start, end)
            if len(candles) < 30:
                return "NEUTRAL"

            c    = np.array([float(x.get("close", x.get("c", 0))) for x in candles])
            h    = np.array([float(x.get("high",  x.get("h", 0))) for x in candles])
            l    = np.array([float(x.get("low",   x.get("l", 0))) for x in candles])

            ema9  = Indicators.ema(c, 9)
            ema21 = Indicators.ema(c, 21)
            ema50 = Indicators.ema(c, 50)

            price = c[-1]
            bull = ema9[-1] > ema21[-1] and price > ema50[-1]
            bear = ema9[-1] < ema21[-1] and price < ema50[-1]

            trend = "BULL" if bull else ("BEAR" if bear else "NEUTRAL")
            self._cache[symbol] = (now, trend)
            return trend

        except Exception as e:
            log.debug(f"HTF filter error for {symbol}: {e}")
            return "NEUTRAL"

    def approve(self, symbol: str, signal_direction: str) -> tuple[bool, float, str]:
        """
        Returns (approved, confidence_multiplier, reason).

        Behaviour is controlled by the global MTF_MODE config:
          "off"    — always approve, multiplier = 1.0
          "warn"   — never block, opposing trend reduces conf by 30%
          "strict" — opposing trend blocks the trade entirely
        """
        # MTF completely off — pass everything through
        if MTF_MODE == "off":
            return True, 1.0, "MTF filter OFF"

        htf = self.get_htf_trend(symbol)
        aligned   = (signal_direction == "BUY"  and htf == "BULL") or                     (signal_direction == "SELL" and htf == "BEAR")
        opposing  = (signal_direction == "BUY"  and htf == "BEAR") or                     (signal_direction == "SELL" and htf == "BULL")
        neutral   = htf == "NEUTRAL"

        if aligned:
            return True, 1.0, f"MTF {self.HTF_INTERVAL}: {htf} — aligned ✓"

        if neutral:
            return True, 0.85, f"MTF {self.HTF_INTERVAL}: NEUTRAL — conf ×0.85"

        # opposing trend
        if MTF_MODE == "strict":
            return False, 0.0,                 f"MTF {self.HTF_INTERVAL}: {htf} — BLOCKED (strict mode)"
        else:  # "warn"
            return True, 0.70,                 f"MTF {self.HTF_INTERVAL}: {htf} — opposing, conf ×0.70 (warn mode)"


# ─── RISK MANAGER ─────────────────────────────────────────────────────────────

class RiskManager:
    MAX_DAILY_LOSS_PCT = 0.05   # 5% of balance
    MAX_OPEN_POSITIONS = MAX_OPEN_POSITIONS  # set in config (default 5)

    def __init__(self):
        self.daily_loss  = 0.0
        self.daily_start = datetime.now(timezone.utc).date()

    def reset_daily(self):
        today = datetime.now(timezone.utc).date()
        if today != self.daily_start:
            self.daily_loss  = 0.0
            self.daily_start = today

    def can_trade(self, balance: float, open_pos_count: int) -> tuple[bool, str]:
        self.reset_daily()
        if open_pos_count >= self.MAX_OPEN_POSITIONS:
            return False, f"Max open positions ({self.MAX_OPEN_POSITIONS}) reached"
        if balance > 0 and self.daily_loss / balance >= self.MAX_DAILY_LOSS_PCT:
            return False, f"Daily loss limit {self.MAX_DAILY_LOSS_PCT * 100}% reached"
        return True, "OK"

    def record_loss(self, amount: float):
        if amount > 0:
            self.daily_loss += amount


# ─── TELEGRAM NOTIFIER ───────────────────────────────────────────────────────

class TelegramNotifier:
    """
    Optional Telegram notifications for trades, errors, and daily PnL summaries.
    Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in config to enable.
    Leave as empty strings to disable silently.
    """
    def __init__(self, token: str, chat_id: str):
        self.token   = token.strip()
        self.chat_id = chat_id.strip()
        self.enabled = bool(token and chat_id and token != "YOUR_BOT_TOKEN")
        if self.enabled:
            log.info(f"  Telegram notifications enabled (chat_id={chat_id})")
        else:
            log.info("  Telegram notifications disabled (set TELEGRAM_BOT_TOKEN to enable)")

    def send(self, text: str) -> bool:
        if not self.enabled:
            return False
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        try:
            resp = requests.post(url, json={
                "chat_id":    self.chat_id,
                "text":       text,
                "parse_mode": "HTML",
            }, timeout=8)
            return resp.ok
        except Exception as e:
            log.debug(f"Telegram send failed: {e}")
            return False

    def trade_opened(self, sym: str, side: str, size: float,
                     entry: float, sl: float, tp: float, conf: float):
        emoji = "🟢" if side == "buy" else "🔴"
        self.send(
            f"{emoji} <b>TRADE OPENED</b>\n"
            f"Symbol : <code>{sym}</code>\n"
            f"Side   : <b>{side.upper()}</b>\n"
            f"Size   : {size}\n"
            f"Entry  : ${entry:,.2f}\n"
            f"SL     : ${sl:,.2f}\n"
            f"TP     : ${tp:,.2f}\n"
            f"Conf   : {conf:.0%}"
        )

    def trade_closed(self, sym: str, pnl: float):
        emoji = "✅" if pnl >= 0 else "❌"
        self.send(
            f"{emoji} <b>TRADE CLOSED</b>\n"
            f"Symbol : <code>{sym}</code>\n"
            f"PnL    : <b>{'+'if pnl>=0 else ''}{pnl:.2f} USDT</b>"
        )

    def daily_summary(self, balance: float, daily_pnl: float,
                      n_trades: int, win_rate: float):
        emoji = "📈" if daily_pnl >= 0 else "📉"
        self.send(
            f"{emoji} <b>DAILY SUMMARY</b>\n"
            f"Balance   : ${balance:,.2f} USDT\n"
            f"Daily PnL : {'+'if daily_pnl>=0 else ''}{daily_pnl:.2f} USDT\n"
            f"Trades    : {n_trades}\n"
            f"Win rate  : {win_rate:.0%}"
        )

    def error(self, msg: str):
        self.send(f"⚠️ <b>BOT ERROR</b>\n<code>{msg[:400]}</code>")

    def startup(self, mode: str, symbols: list):
        self.send(
            f"🚀 <b>Bot started</b>\n"
            f"Mode    : {mode}\n"
            f"Symbols : {', '.join(symbols)}"
        )


# ─── TRAILING STOP MANAGER ────────────────────────────────────────────────────

@dataclass
class TrailingState:
    symbol:       str
    side:         str
    entry_price:  float
    best_price:   float
    trail_pct:    float
    activated:    bool = False
    activate_pct: float = 0.005


class TrailingStopManager:
    """
    Software trailing stop. Arms after activate_pct profit, then trails by trail_pct.
    Closes position via reduce-only market order when triggered.
    """
    def __init__(self, client: "DeltaClient", product_map: dict):
        self.client      = client
        self.product_map = product_map
        self.states: dict[str, TrailingState] = {}

    def register(self, symbol: str, side: str, entry_price: float,
                 trail_pct: float = 0.012, activate_pct: float = 0.005):
        self.states[symbol] = TrailingState(
            symbol=symbol, side=side,
            entry_price=entry_price, best_price=entry_price,
            trail_pct=trail_pct, activate_pct=activate_pct,
        )
        log.info(f"  TrailingStop registered: {symbol} {side.upper()} "
                 f"entry={entry_price:.2f} trail={trail_pct:.1%} "
                 f"activate={activate_pct:.1%}")

    def unregister(self, symbol: str):
        self.states.pop(symbol, None)

    def update(self, symbol: str, mark_price: float, size: float) -> Optional[str]:
        state = self.states.get(symbol)
        if not state or size == 0:
            return None
        if state.side == "buy":
            if mark_price > state.best_price:
                state.best_price = mark_price
            gain_pct = (mark_price - state.entry_price) / state.entry_price
            if not state.activated and gain_pct >= state.activate_pct:
                state.activated = True
                log.info(f"  TrailingStop ARMED: {symbol} best={mark_price:.2f}")
            if state.activated:
                trail_price = state.best_price * (1 - state.trail_pct)
                if mark_price <= trail_price:
                    log.info(f"  TrailingStop HIT: {symbol} mark={mark_price:.2f} trail={trail_price:.2f}")
                    self._close(symbol, "sell", size)
                    return "CLOSE"
        else:
            if mark_price < state.best_price:
                state.best_price = mark_price
            gain_pct = (state.entry_price - mark_price) / state.entry_price
            if not state.activated and gain_pct >= state.activate_pct:
                state.activated = True
                log.info(f"  TrailingStop ARMED: {symbol} best={mark_price:.2f}")
            if state.activated:
                trail_price = state.best_price * (1 + state.trail_pct)
                if mark_price >= trail_price:
                    log.info(f"  TrailingStop HIT: {symbol} mark={mark_price:.2f} trail={trail_price:.2f}")
                    self._close(symbol, "buy", size)
                    return "CLOSE"
        return None

    def _close(self, symbol: str, close_side: str, size: float):
        pid = self.product_map.get(symbol)
        if not pid:
            log.error(f"TrailingStop: no product_id for {symbol}")
            return
        try:
            self.client.place_order(
                product_id=pid, side=close_side,
                size=size, order_type="market_order", reduce_only=True,
            )
            self.states.pop(symbol, None)
            log.info(f"  TrailingStop closed {symbol} via market order")
        except Exception as e:
            log.error(f"  TrailingStop close failed: {e}")


# ─── SIGNAL DEDUPLICATOR ──────────────────────────────────────────────────────

class SignalDeduplicator:
    """Prevents re-entering a symbol within COOLDOWN_S of a previous trade."""
    COOLDOWN_S = 300

    def __init__(self):
        self._last_trade: dict[str, float] = {}

    def should_trade(self, symbol: str, signal: "Signal",
                     open_symbols: set) -> tuple[bool, str]:
        if symbol in open_symbols:
            return False, f"Position already open for {symbol}"
        last    = self._last_trade.get(symbol, 0)
        elapsed = time.time() - last
        if elapsed < self.COOLDOWN_S:
            remaining = int(self.COOLDOWN_S - elapsed)
            return False, f"Cooldown active for {symbol} ({remaining}s remaining)"
        return True, "OK"

    def record_trade(self, symbol: str):
        self._last_trade[symbol] = time.time()


# ─── TRADE STATS ──────────────────────────────────────────────────────────────

@dataclass
class TradeRecord:
    symbol:      str
    side:        str
    entry_time:  str
    exit_time:   str   = ""
    entry_price: float = 0.0
    exit_price:  float = 0.0
    size:        float = 0.0
    pnl:         float = 0.0
    status:      str   = "open"


class TradeStats:
    """Tracks realised trade history, win rate, avg PnL, and max drawdown."""

    def __init__(self):
        self.records: list[TradeRecord] = []
        self._peak_balance  = 0.0
        self._max_drawdown  = 0.0

    def open_trade(self, symbol: str, side: str, entry_price: float, size: float):
        self.records.append(TradeRecord(
            symbol=symbol, side=side, size=size,
            entry_price=entry_price,
            entry_time=datetime.now(timezone.utc).isoformat(),
        ))

    def close_trade(self, symbol: str, exit_price: float, pnl: float):
        for r in reversed(self.records):
            if r.symbol == symbol and r.status == "open":
                r.exit_price = exit_price
                r.exit_time  = datetime.now(timezone.utc).isoformat()
                r.pnl        = pnl
                r.status     = "win" if pnl > 0 else "loss"
                break

    def update_drawdown(self, balance: float):
        if balance > self._peak_balance:
            self._peak_balance = balance
        if self._peak_balance > 0:
            dd = (self._peak_balance - balance) / self._peak_balance
            if dd > self._max_drawdown:
                self._max_drawdown = dd

    def summary(self) -> dict:
        closed = [r for r in self.records if r.status != "open"]
        if not closed:
            return {"trades": 0, "win_rate": 0.0, "avg_pnl": 0.0,
                    "total_pnl": 0.0, "max_drawdown": self._max_drawdown}
        wins      = sum(1 for r in closed if r.status == "win")
        total_pnl = sum(r.pnl for r in closed)
        return {
            "trades":       len(closed),
            "wins":         wins,
            "losses":       len(closed) - wins,
            "win_rate":     wins / len(closed),
            "avg_pnl":      total_pnl / len(closed),
            "total_pnl":    total_pnl,
            "max_drawdown": self._max_drawdown,
        }

    def log_summary(self):
        s = self.summary()
        log.info("── Trade Stats ──────────────────────────────────────────")
        log.info(f"  Trades   : {s['trades']}  (W:{s.get('wins',0)} / L:{s.get('losses',0)})")
        log.info(f"  Win rate : {s['win_rate']:.0%}")
        log.info(f"  Avg PnL  : {s['avg_pnl']:+.2f} USDT")
        log.info(f"  Total    : {s['total_pnl']:+.2f} USDT")
        log.info(f"  Max DD   : {s['max_drawdown']:.2%}")
        log.info("─────────────────────────────────────────────────────────")

    def save(self, path: str = "trade_stats.json"):
        data = {
            "summary":  self.summary(),
            "records":  [vars(r) for r in self.records],
            "saved_at": datetime.now(timezone.utc).isoformat(),
        }
        with open(path, "w") as f:
            json.dump(data, f, indent=2)
        log.info(f"Trade stats saved: {path}")


# ─── TRADING BOT ─────────────────────────────────────────────────────────────

class DeltaTradingBot:
    def __init__(self):
        # ── Declare data structures FIRST so nothing references an undefined attr ──
        self.product_map: dict[str, int]  = {}
        self.trade_log:   list[dict]      = []
        self._daily_trade_count: int      = 0
        self._session_start_balance: float = 0.0

        # ── Core components ───────────────────────────────────────────────────
        self.client      = DeltaClient(BASE_URL, API_KEY, API_SECRET)
        self.strategy    = Strategy()
        self.risk_mgr    = RiskManager()

        # ── Background threads (not started yet — setup() starts them) ────────
        self.pos_tracker = PositionTracker(self.client)
        self.ws_feed     = WebSocketFeed(
            list(SYMBOLS.values()), API_KEY, API_SECRET
        )

        # ── Trading logic helpers (product_map is empty here; populated in setup) ──
        self.trailing = TrailingStopManager(self.client, self.product_map)
        self.dedup    = SignalDeduplicator()
        self.stats    = TradeStats()
        self.sizer    = PositionSizer()
        self.mtf      = MultiTimeframeFilter(self.client)
        self.telegram = TelegramNotifier(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)

    # ── Setup ─────────────────────────────────────────────────────────────────

    def setup(self):
        log.info("🚀  Delta Exchange Testnet Bot starting …")
        log.info(f"    Base URL : {BASE_URL}")
        log.info(f"    Symbols  : {list(SYMBOLS.values())}")
        if not self.validate_api_keys():
            raise SystemExit("❌  API key validation failed. Fix keys before running.")
        self._load_product_ids()
        self._set_leverage()
        log.info("Starting position tracker …")
        self.pos_tracker.start()
        log.info("Starting WebSocket feed …")
        self.ws_feed.start()
        time.sleep(2)  # give WS a moment to connect
        # Wire trailing stop to the now-populated product_map
        self.trailing.product_map = self.product_map
        # Record session start balance for daily summary
        self._session_start_balance = self.get_balance()
        # Notify Telegram
        mode = "TESTNET" if "testnet" in BASE_URL.lower() else "LIVE"
        self.telegram.startup(mode, list(SYMBOLS.values()))

    def validate_api_keys(self) -> bool:
        """
        Validate API keys by:
        1. Checking keys are not placeholder strings
        2. Calling /v2/profile to verify auth works → prints user info
        3. Fetching wallet balance as a second auth check
        Returns True if everything is OK, False otherwise.
        """
        log.info("─" * 60)
        log.info("🔑  Validating API keys …")

        # ── Step 1: placeholder check ─────────────────────────────────────────
        if API_KEY in ("YOUR_TESTNET_API_KEY", "", None):
            log.error("  API_KEY is still the placeholder value.")
            log.error("  → Edit delta_trading_bot.py and set your real testnet API key.")
            log.error("  → Get keys at: https://testnet.delta.exchange → Account → API Keys")
            return False

        if API_SECRET in ("YOUR_TESTNET_API_SECRET", "", None):
            log.error("  API_SECRET is still the placeholder value.")
            log.error("  → Edit delta_trading_bot.py and set your real testnet API secret.")
            return False

        log.info(f"  api-key  : {API_KEY[:6]}{'*' * (len(API_KEY) - 6)}  (length {len(API_KEY)})")
        log.info(f"  api-secret: {'*' * min(len(API_SECRET), 8)}  (length {len(API_SECRET)})")

        # ── Step 2: /v2/profile auth check ───────────────────────────────────
        try:
            user = self.client.get_user()
            if not user:
                log.error("  /v2/profile returned empty — unexpected response.")
                return False

            uid    = user.get("id",         "N/A")
            email  = user.get("email",      "N/A")
            name   = user.get("name",       user.get("full_name", "N/A"))
            kyc    = user.get("kyc_status", "N/A")
            mode   = "TESTNET" if "testnet" in BASE_URL.lower() else "LIVE"

            log.info("  ✅  Auth OK — user profile:")
            log.info(f"      User ID    : {uid}")
            log.info(f"      Name       : {name}")
            log.info(f"      Email      : {email}")
            log.info(f"      KYC status : {kyc}")
            log.info(f"      Mode       : {mode}")

        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else "?"
            log.error(f"  ❌  /v2/profile failed with HTTP {status}")
            if status == 401:
                log.error("      → 401 Unauthorized. Likely causes:")
                log.error("        1. Wrong API_KEY or API_SECRET")
                log.error("        2. Key created on LIVE exchange but bot is pointed at TESTNET (or vice versa)")
                log.error("        3. Key has been revoked or expired")
                log.error("        4. Clock skew >30s — ensure your system time is synced (NTP)")
                log.error(f"        5. Bot base URL: {BASE_URL}")
                log.error("        → Create fresh testnet keys at: https://testnet.delta.exchange")
            elif status == 403:
                log.error("      -> 403 Forbidden. The key exists but lacks Read permission.")
                log.error("        Enable Read, Trade, Withdraw permissions on the API key.")
            else:
                log.error(f"      → Full error: {e}")
            return False

        except Exception as e:
            log.error(f"  ❌  Unexpected error during auth check: {e}")
            return False

        # ── Step 3: wallet balance check ─────────────────────────────────────
        try:
            wallets = self.client.get_wallet()
            if wallets:
                log.info("  ✅  Wallet access OK:")
                for w in wallets[:5]:  # show first 5 assets
                    # Delta returns asset_symbol at top level on testnet
                    asset_sym = (w.get("asset_symbol")
                                 or w.get("asset", {}).get("symbol")
                                 or "?")
                    avail     = float(w.get("available_balance", 0))
                    total     = float(w.get("balance", avail))
                    if total > 0:
                        log.info(f"      {asset_sym:<8} available={avail:.4f}  total={total:.4f}")
            else:
                log.warning("  ⚠  Wallet returned empty (no funded assets on testnet yet)")
                log.warning("      → Fund your testnet account at: https://testnet.delta.exchange/app/account")
        except requests.HTTPError as e:
            log.error(f"  ❌  Wallet check failed: {e}")
            return False

        log.info("─" * 60)
        return True

    def _load_product_ids(self):
        products = self.client.get_products()
        wanted = set(SYMBOLS.values())
        for p in products:
            sym = p.get("symbol", "")
            if sym in wanted:
                self.product_map[sym] = p["id"]
                log.info(f"  Product: {sym} → id={p['id']}")
        # Warn about any symbols not found on this exchange/mode
        missing = wanted - set(self.product_map.keys())
        if missing:
            log.warning(f"  Symbols NOT found on exchange: {sorted(missing)}")
            log.warning("  → These will be skipped. Check symbol names with diagnose.py")

    def _set_leverage(self):
        for asset, sym in SYMBOLS.items():
            pid = self.product_map.get(sym)
            if not pid:
                continue
            cfg = TRADE_CONFIG.get(asset, TRADE_CONFIG["BTC"])
            try:
                self.client.set_leverage(pid, cfg["leverage"])
                log.info(f"  Leverage set: {sym} → {cfg['leverage']}×")
            except requests.HTTPError as e:
                status = e.response.status_code if e.response is not None else "?"
                log.warning(f"  Could not set leverage for {sym}: HTTP {status}")
                if status == 404:
                    log.warning(
                        "  → 404: leverage endpoint not supported for this product type. "
                        "Bot will trade at the exchange default leverage. "
                        "Set leverage manually in the Delta Exchange UI if needed."
                    )
                elif status == 400:
                    try:
                        log.warning(f"  → 400 detail: {e.response.json()}")
                    except Exception:
                        pass
            except Exception as e:
                log.warning(f"  Could not set leverage for {sym}: {e}")

    # ── Data ──────────────────────────────────────────────────────────────────

    def fetch_ohlcv(self, symbol: str) -> list:
        end   = int(time.time())
        start = end - CANDLE_LOOKBACK * self._res_seconds()
        candles = self.client.get_ohlcv(symbol, CANDLE_INTERVAL, start, end)
        # Normalize field names
        result = []
        for c in candles:
            result.append({
                "time":   c.get("time", c.get("t", 0)),
                "open":   float(c.get("open",  c.get("o", 0))),
                "high":   float(c.get("high",  c.get("h", 0))),
                "low":    float(c.get("low",   c.get("l", 0))),
                "close":  float(c.get("close", c.get("c", 0))),
                "volume": float(c.get("volume", c.get("v", 0))),
            })
        # Patch last close with live WS price if available
        live_px = self.ws_feed.get_price(symbol) if hasattr(self, "ws_feed") else None
        if result and live_px and live_px > 0:
            result[-1]["close"] = live_px
            if live_px > result[-1]["high"]: result[-1]["high"] = live_px
            elif live_px < result[-1]["low"]: result[-1]["low"] = live_px
        return result

    def _res_seconds(self) -> int:
        return {"1m": 60, "3m": 180, "5m": 300, "15m": 900,
                "30m": 1800, "1h": 3600, "4h": 14400}.get(CANDLE_INTERVAL, 300)

    # ── Execution ─────────────────────────────────────────────────────────────

    def get_balance(self) -> float:
        try:
            wallets = self.client.get_wallet()
            for w in wallets:
                sym_name = (w.get("asset_symbol")
                             or w.get("asset", {}).get("symbol", ""))
                if sym_name in ("USDT", "USD", "USDC"):
                    return float(w.get("available_balance", 0))
            return 0.0
        except Exception as e:
            log.error(f"get_balance failed: {e}")
            return 0.0

    def count_open_positions(self) -> int:
        try:
            pos = self.client.get_positions()
            return sum(1 for p in pos if float(p.get("size", 0)) != 0)
        except Exception:
            return 0

    def execute_signal(self, asset: str, signal: Signal):
        if signal.direction == "NEUTRAL":
            return

        sym = SYMBOLS[asset]
        pid = self.product_map.get(sym)
        if not pid:
            log.warning(f"No product_id for {sym}")
            return

        cfg     = TRADE_CONFIG[asset]
        balance = self.get_balance()
        n_open  = self.count_open_positions()

        # ── Risk check ────────────────────────────────────────────────────────
        ok, msg = self.risk_mgr.can_trade(balance, n_open)
        if not ok:
            log.warning(f"Risk check blocked {sym}: {msg}")
            return

        # ── Deduplication check ───────────────────────────────────────────────
        open_syms = set(self.pos_tracker.snapshots.keys())
        tradeable, reason = self.dedup.should_trade(sym, signal, open_syms)
        if not tradeable:
            log.info(f"  Dedup skipped {sym}: {reason}")
            return

        side = "buy" if signal.direction == "BUY" else "sell"
        sl_price = signal.price * (1 - cfg["stop_pct"]) if side == "buy" \
                   else signal.price * (1 + cfg["stop_pct"])
        tp_price = signal.price * (1 + cfg["tp_pct"]) if side == "buy" \
                   else signal.price * (1 - cfg["tp_pct"])

        # ── Multi-timeframe confirmation ──────────────────────────────────────
        mtf_ok, mtf_mult, mtf_reason = self.mtf.approve(sym, signal.direction)
        log.info(f"  MTF: {mtf_reason}")
        if not mtf_ok:
            log.info(f"  -> MTF blocked {signal.direction} on {sym}")
            return
        adj_conf = signal.confidence * mtf_mult
        if adj_conf < Strategy.MIN_CONFIDENCE:
            log.info(f"  -> MTF-adjusted conf {adj_conf:.0%} below threshold, skipping")
            return

        # ── Dynamic position sizing ───────────────────────────────────────────
        stats_s  = self.stats.summary()
        win_rate = stats_s.get("win_rate", 0.0)
        if stats_s["trades"] >= 10:
            dyn_size = PositionSizer.kelly(
                balance, signal.price, cfg["stop_pct"], cfg["tp_pct"], win_rate
            )
        else:
            dyn_size = PositionSizer.fixed_fractional(
                balance, signal.price, cfg["stop_pct"]
            )
        trade_size = round(min(max(dyn_size, cfg["size"]), cfg["size"] * 3), 6)

        log.info(f"  -> Executing {side.upper()} on {sym}  "
                 f"size={trade_size}  conf={adj_conf:.0%}  "
                 f"SL={sl_price:.2f}  TP={tp_price:.2f}  wr={win_rate:.0%}")

        try:
            resp = self.client.place_order_with_sl_tp(
                product_id=pid,
                side=side,
                size=trade_size,
                sl_price=sl_price,
                tp_price=tp_price,
            )
            order = resp.get("result", {})
            log.info(f"  OK Order placed: id={order.get('id')}  state={order.get('state')}")

            self.trailing.register(
                symbol=sym, side=side, entry_price=signal.price,
                trail_pct=TRAILING_STOP_PCT,
                activate_pct=TRAILING_ACTIVATE_PCT,
            )
            self.dedup.record_trade(sym)
            self.stats.open_trade(sym, side, signal.price, trade_size)
            self._daily_trade_count += 1
            self.stats.update_drawdown(balance)

            self.trade_log.append({
                "time":     datetime.now(timezone.utc).isoformat(),
                "symbol":   sym,
                "side":     side,
                "price":    signal.price,
                "size":     trade_size,
                "sl":       round(sl_price, 2),
                "tp":       round(tp_price, 2),
                "conf":     round(adj_conf, 3),
                "mtf":      mtf_reason,
                "order_id": order.get("id"),
                "reasons":  signal.reasons,
            })

            self.telegram.trade_opened(
                sym, side, trade_size, signal.price,
                sl_price, tp_price, adj_conf,
            )

        except Exception as e:
            log.error(f"  Order failed for {sym}: {e}")
            self.telegram.error(f"Order failed {sym}: {e}")

    # ── Main Loop ─────────────────────────────────────────────────────────────

    def tick(self):
        log.info("─" * 60)
        now_str = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        log.info(f"Tick  {now_str} UTC")
        balance   = self.get_balance()
        n_open    = self.count_open_positions()
        total_pnl = self.pos_tracker.total_pnl()
        self.stats.update_drawdown(balance)
        log.info(
            f"Balance: {balance:.2f} USDT  |  "
            f"Open pos: {n_open}  |  "
            f"Unrealised PnL: {total_pnl:+.2f} USDT  |  "
            f"Trades today: {self._daily_trade_count}"
        )
        if n_open:
            log.info("Positions:\n" + self.pos_tracker.summary())

        # ── Run trailing stop check on each open position ─────────────────────
        for sym, snap in list(self.pos_tracker.snapshots.items()):
            result = self.trailing.update(sym, snap.mark_price, snap.size)
            if result == "CLOSE":
                pnl = snap.unrealised_pnl
                self.stats.close_trade(sym, snap.mark_price, pnl)
                self.telegram.trade_closed(sym, pnl)
                log.info(f"  Trailing stop closed {sym}  pnl={pnl:+.2f}")

        # ── Strategy analysis — scan ALL symbols, rank by confidence ───────────
        # Phase 1: collect signals from every available symbol
        scored: list[tuple[float, str, str, object]] = []  # (conf, asset, sym, signal)
        for asset, sym in SYMBOLS.items():
            if sym not in self.product_map:
                log.debug(f"  {sym} not in product_map — skipping")
                continue
            try:
                candles = self.fetch_ohlcv(sym)
                if not candles:
                    continue
                signal = self.strategy.analyse(candles, sym)
                price  = candles[-1]["close"]
                ws_px  = self.ws_feed.get_price(sym)
                px_str = f"{price:.2f}" + (
                    f"  (WS: {ws_px:.2f})" if ws_px and abs(ws_px - price) > 0.01 else ""
                )
                gann_lvls = GannCosmogram.square_of_nine_levels(price)
                cross     = GannCosmogram.cardinal_cross(price)

                log.info(f"\n── {sym} ──────────────────")
                log.info(f"  Price  : {px_str}")
                log.info(f"  Signal : {signal.direction}  conf={signal.confidence:.0%}")
                log.info(
                    f"  Gann   : R1={gann_lvls['R1']}  S1={gann_lvls['S1']}  "
                    f"Cross={cross['position']}  {cross['angle']:.1f}°"
                )
                for r in signal.reasons:
                    log.info(f"    • {r}")

                if signal.direction != "NEUTRAL" and                    signal.confidence >= Strategy.MIN_CONFIDENCE:
                    scored.append((signal.confidence, asset, sym, signal))
                else:
                    log.info(
                        f"  → {signal.direction}  conf={signal.confidence:.0%} "
                        f"(need ≥{Strategy.MIN_CONFIDENCE:.0%}) — skip"
                    )
            except Exception as e:
                log.error(f"  Error scanning {sym}: {e}", exc_info=True)
                self.telegram.error(f"Scan error {sym}: {e}")

        # Phase 2: sort by confidence descending, execute best signals first
        # until MAX_OPEN_POSITIONS is reached
        scored.sort(key=lambda x: x[0], reverse=True)
        slots_used = self.count_open_positions()
        available_slots = MAX_OPEN_POSITIONS - slots_used

        if scored:
            log.info(
                f"\n── Trade selection: {len(scored)} signal(s) above threshold, "
                f"{available_slots} slot(s) available ──"
            )
            for conf, asset, sym, signal in scored:
                log.info(f"  {sym:<12} {signal.direction}  conf={conf:.0%}")

        trades_placed = 0
        for conf, asset, sym, signal in scored:
            if trades_placed >= available_slots:
                log.info(
                    f"  → Max positions reached "
                    f"({slots_used + trades_placed}/{MAX_OPEN_POSITIONS}) "
                    f"— {sym} skipped"
                )
                break
            self.execute_signal(asset, signal)
            trades_placed += 1

    def run(self):
        self.setup()
        log.info(f"\n▶  Bot running – polling every {POLL_INTERVAL_S}s\n")
        last_daily_summary = datetime.now(timezone.utc).date()
        while True:
            try:
                self.tick()

                # Daily summary at midnight UTC
                today = datetime.now(timezone.utc).date()
                if today != last_daily_summary:
                    s = self.stats.summary()
                    balance = self.get_balance()
                    daily_pnl = balance - self._session_start_balance
                    self.stats.log_summary()
                    self.telegram.daily_summary(
                        balance, daily_pnl,
                        s["trades"], s["win_rate"],
                    )
                    self._session_start_balance = balance
                    self._daily_trade_count = 0
                    last_daily_summary = today

            except KeyboardInterrupt:
                log.info("\nBot stopped by user.")
                self.stats.log_summary()
                self._save_trade_log()
                self.stats.save()
                self.ws_feed.stop()
                break
            except Exception as e:
                log.error(f"Unexpected error: {e}", exc_info=True)
                self.telegram.error(str(e))
            time.sleep(POLL_INTERVAL_S)

    def _save_trade_log(self):
        fname = f"trade_log_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.json"
        with open(fname, "w") as f:
            json.dump(self.trade_log, f, indent=2)
        log.info(f"Trade log saved: {fname}")


# ─── WEBSOCKET LIVE FEED ─────────────────────────────────────────────────────

class WebSocketFeed(threading.Thread):
    """
    Subscribes to Delta Exchange WebSocket for live ticker + candlestick data.
    Runs in a background thread. Prices are stored in self.prices dict.
    Candlestick data updates self.latest_candle per symbol.

    Reconnects automatically on disconnect.
    """
    WS_URL_TESTNET = "wss://socket.india.delta.exchange"

    def __init__(self, symbols: list[str], api_key: str, api_secret: str):
        super().__init__(daemon=True, name="WSFeed")
        self.symbols     = symbols
        self.api_key     = api_key
        self.api_secret  = api_secret
        self.prices: dict[str, float]  = {}
        self.candles: dict[str, dict]  = {}
        self._stop_event = threading.Event()
        self._ws         = None

    def _auth_payload(self) -> dict:
        ts  = str(int(time.time()))
        msg = "GET" + ts + "/live"
        sig = hmac.new(
            self.api_secret.encode("utf-8"),
            msg.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return {
            "type": "auth",
            "payload": {"api-key": self.api_key, "signature": sig, "timestamp": ts},
        }

    def _subscribe_payload(self) -> dict:
        channels = []
        for sym in self.symbols:
            channels.append({"name": "v2/ticker",      "symbols": [sym]})
            channels.append({"name": "candlestick_1m", "symbols": [sym]})
        return {"type": "subscribe", "payload": {"channels": channels}}

    def _on_message(self, raw: str):
        try:
            msg  = json.loads(raw)
            mtype = msg.get("type", "")

            if mtype == "v2/ticker":
                sym = msg.get("symbol", "")
                mp  = msg.get("mark_price")
                if sym and mp:
                    self.prices[sym] = float(mp)

            elif mtype == "candlestick_1m":
                sym = msg.get("symbol", "")
                if sym:
                    self.candles[sym] = {
                        "time":   msg.get("time", 0),
                        "open":   float(msg.get("open",   0)),
                        "high":   float(msg.get("high",   0)),
                        "low":    float(msg.get("low",    0)),
                        "close":  float(msg.get("close",  0)),
                        "volume": float(msg.get("volume", 0)),
                    }
        except Exception as e:
            log.debug(f"WS message parse error: {e}")

    def run(self):
        """Reconnect loop with SSL cert handling for macOS / Windows."""
        import websocket as ws_lib  # pip install websocket-client

        # Build sslopt so websocket-client trusts the right CA bundle
        sslopt: dict = {"cert_reqs": ssl.CERT_REQUIRED}
        if SSL_CAFILE:
            sslopt["ca_certs"] = SSL_CAFILE
            log.debug(f"WS SSL CA: {SSL_CAFILE}")
        else:
            # Last-resort: use the ssl context approach
            sslopt["context"] = _make_ssl_context()

        while not self._stop_event.is_set():
            try:
                log.info("WS  Connecting to Delta WebSocket …")
                self._ws = ws_lib.WebSocketApp(
                    self.WS_URL_TESTNET,
                    on_open=self._on_open,
                    on_message=lambda ws, msg: self._on_message(msg),
                    on_error=self._on_error,
                    on_close=lambda ws, c, m: log.info("WS  Connection closed"),
                )
                self._ws.run_forever(
                    ping_interval=20,
                    ping_timeout=10,
                    sslopt=sslopt,
                )
            except ssl.SSLCertVerificationError as e:
                log.error(
                    f"WS  SSL certificate error: {e}\n"
                    f"    Fix: pip install certifi  then restart the bot.\n"
                    "    macOS also: open /Applications/Python 3.x/ and run"
                    " Install Certificates.command"
                )
                time.sleep(15)   # back off longer on cert errors
            except Exception as e:
                log.warning(f"WS  Thread error: {e}")
            if not self._stop_event.is_set():
                log.info("WS  Reconnecting in 5s …")
                time.sleep(5)

    def _on_error(self, ws, error):
        if isinstance(error, ssl.SSLCertVerificationError):
            log.error(
                f"WS  SSL CERT ERROR: {error}\n"
                f"    Quick fix:  pip install --upgrade certifi\n"
                f"    macOS fix:  run 'Install Certificates.command' inside "
                f"your Python.app folder, e.g.:\n"
                f"    open /Applications and find your Python folder, run Install Certificates.command"
            )
        else:
            log.warning(f"WS  Error: {error}")

    def _on_open(self, ws):
        log.info("WS  Connected — sending auth + subscribe")
        ws.send(json.dumps(self._auth_payload()))
        ws.send(json.dumps(self._subscribe_payload()))

    def stop(self):
        self._stop_event.set()
        if self._ws:
            self._ws.close()

    def get_price(self, symbol: str) -> Optional[float]:
        return self.prices.get(symbol)


# ─── POSITION TRACKER ─────────────────────────────────────────────────────────

@dataclass
class PositionSnapshot:
    symbol:     str
    side:       str       # "buy" | "sell"
    size:       float
    entry_price: float
    mark_price:  float
    unrealised_pnl: float
    leverage:    int
    liquidation_price: float
    timestamp:  str


class PositionTracker:
    """
    Polls /v2/positions/margined every POSITION_POLL_S seconds.
    Maintains a snapshot dict and logs PnL changes.
    """
    POSITION_POLL_S = 15

    def __init__(self, client: "DeltaClient"):
        self.client    = client
        self.snapshots: dict[str, PositionSnapshot] = {}
        self._thread   = threading.Thread(
            target=self._poll_loop, daemon=True, name="PosTrk"
        )

    def start(self):
        self._thread.start()

    def _poll_loop(self):
        while True:
            try:
                self._refresh()
            except Exception as e:
                log.debug(f"PositionTracker error: {e}")
            time.sleep(self.POSITION_POLL_S)

    def _refresh(self):
        positions = self.client.get_positions()
        new_snaps = {}
        for p in positions:
            size = float(p.get("size", 0))
            if size == 0:
                continue
            sym = (p.get("product", {}).get("symbol")
                   or p.get("product_symbol")
                   or p.get("symbol")
                   or "?")
            snap = PositionSnapshot(
                symbol     = sym,
                side       = {"long": "buy", "short": "sell"}.get(
                                 p.get("side", "?"), p.get("side", "?")),
                size       = size,
                # Delta uses entry_price; avg_price is a fallback
                entry_price = float(p.get("entry_price") or p.get("avg_price") or 0),
                mark_price  = float(p.get("mark_price",        0)),
                unrealised_pnl = float(p.get("unrealised_pnl", 0)),
                leverage    = int(float(p.get("leverage",       1))),
                liquidation_price = float(p.get("liquidation_price", 0)),
                timestamp   = datetime.now(timezone.utc).isoformat(),
            )
            new_snaps[sym] = snap

            # Log PnL change if position already existed
            prev = self.snapshots.get(sym)
            if prev:
                delta_pnl = snap.unrealised_pnl - prev.unrealised_pnl
                if abs(delta_pnl) > 0.01:
                    sign_str = "+" if delta_pnl >= 0 else ""
                    log.info(
                        f"  [{sym}] PnL {sign_str}{delta_pnl:.2f} USDT  "
                        f"(total={snap.unrealised_pnl:+.2f})  "
                        f"mark={snap.mark_price:.2f}"
                    )
            else:
                log.info(
                    f"  NEW POSITION [{sym}] {snap.side.upper()} "
                    f"size={snap.size}  entry={snap.entry_price:.2f}  "
                    f"liq={snap.liquidation_price:.2f}  lev={snap.leverage}x"
                )

        # Log closed positions
        for sym in list(self.snapshots):
            if sym not in new_snaps:
                prev = self.snapshots[sym]
                log.info(
                    f"  CLOSED [{sym}]  final_pnl={prev.unrealised_pnl:+.2f} USDT"
                )

        self.snapshots = new_snaps

    def summary(self) -> str:
        if not self.snapshots:
            return "No open positions"
        lines = []
        total_pnl = 0.0
        for sym, s in self.snapshots.items():
            arrow = "▲" if s.side == "buy" else "▼"
            lines.append(
                f"  {arrow} {sym}  size={s.size}  entry={s.entry_price:.2f}  "
                f"mark={s.mark_price:.2f}  pnl={s.unrealised_pnl:+.2f}  "
                f"liq={s.liquidation_price:.2f}  {s.leverage}x"
            )
            total_pnl += s.unrealised_pnl
        lines.append(f"  ── Total unrealised PnL: {total_pnl:+.2f} USDT")
        return "\n".join(lines)

    def total_pnl(self) -> float:
        return sum(s.unrealised_pnl for s in self.snapshots.values())


# ─── ENTRY POINT ──────────────────────────────────────────────────────────────

def parse_args():
    import argparse
    p = argparse.ArgumentParser(
        description="Delta Exchange BTC/ETH Trading Bot",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python delta_trading_bot.py                    # live trading (testnet)
  python delta_trading_bot.py --dry-run          # signals only, no orders
  python delta_trading_bot.py --once             # run one tick then exit
  python delta_trading_bot.py --symbols BTCUSDT  # trade only BTC
  python delta_trading_bot.py --interval 15m     # use 15m candles
  python delta_trading_bot.py --confidence 0.65  # stricter signal threshold
""",
    )
    p.add_argument("--dry-run",    action="store_true",
                   help="Analyse signals but never place orders (safe mode)")
    p.add_argument("--once",       action="store_true",
                   help="Run a single tick then exit")
    p.add_argument("--symbols",    nargs="+", default=None,
                   metavar="SYM",
                   help="Override trading symbols, e.g. --symbols BTCUSDT")
    p.add_argument("--interval",   default=None,
                   choices=["1m","3m","5m","15m","30m","1h","4h"],
                   help="Override candle interval (default: 5m)")
    p.add_argument("--confidence", type=float, default=None,
                   help="Override min signal confidence 0-1 (default: 0.55)")
    p.add_argument("--no-mtf",     action="store_true",
                   help="Disable multi-timeframe filter (same as MTF_MODE=off)")
    p.add_argument("--no-telegram", action="store_true",
                   help="Suppress all Telegram notifications this session")
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()

    # Apply CLI overrides to global config
    if args.interval:
        CANDLE_INTERVAL = args.interval
        log.info(f"CLI override: CANDLE_INTERVAL={CANDLE_INTERVAL}")

    if args.confidence is not None:
        Strategy.MIN_CONFIDENCE = args.confidence
        log.info(f"CLI override: MIN_CONFIDENCE={Strategy.MIN_CONFIDENCE:.0%}")

    if args.symbols:
        # Rebuild SYMBOLS dict from CLI args
        SYMBOLS.clear()
        for sym in args.symbols:
            asset = sym.replace("USDT", "").replace("USD", "")
            SYMBOLS[asset] = sym
            if asset not in TRADE_CONFIG:
                TRADE_CONFIG[asset] = TRADE_CONFIG["BTC"].copy()
        log.info(f"CLI override: SYMBOLS={SYMBOLS}")

    bot = DeltaTradingBot()

    # Dry-run mode: monkey-patch place_bracket_order to be a no-op
    if args.dry_run:
        log.info("=" * 60)
        log.info("  DRY-RUN MODE: signals analysed, NO orders will be placed")
        log.info("=" * 60)

        def _dry_order(product_id, side, size, sl_price, tp_price):
            log.info(
                f"  [DRY-RUN] Would place {side.upper()} market order  "
                f"size={size}  SL={sl_price:.2f}  TP={tp_price:.2f}"
            )
            return {"result": {"id": "DRY-RUN", "state": "simulated"}}

        bot.client.place_order_with_sl_tp = _dry_order

    if args.no_mtf:
        MTF_MODE = "off"
        log.info("CLI override: MTF_MODE=off")

    if args.no_telegram:
        bot.telegram.enabled = False
        log.info("CLI override: Telegram notifications suppressed")

    if args.once:
        bot.setup()
        bot.tick()
        bot.stats.log_summary()
    else:
        bot.run()
