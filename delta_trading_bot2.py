"""
╔══════════════════════════════════════════════════════════════════════════════╗
║          Delta Exchange Crypto Trading Bot  v2.0  — Professional Edition    ║
╠══════════════════════════════════════════════════════════════════════════════╣
║  NEW IN v2.0:                                                                ║
║  ✦ Regime Detection     — Trending / Ranging / Volatile market classifier   ║
║  ✦ Funding Rate Monitor — skips longs when funding is punishingly positive  ║
║  ✦ Order-Book Imbalance — uses bid/ask depth to confirm entry direction      ║
║  ✦ Divergence Scanner   — RSI & MACD price vs indicator divergence           ║
║  ✦ Partial Take-Profit  — scales out at TP1 (50%) and TP2 (100%)            ║
║  ✦ Break-Even Stop      — moves SL to entry after TP1 hit                   ║
║  ✦ Volatility Regime    — adapts lot size and SL width to VIX-equiv ATR%    ║
║  ✦ Correlation Guard    — blocks correlated signals to avoid overexposure   ║
║  ✦ Session Filter       — configurable high-volume session windows           ║
║  ✦ Enhanced CSV Journal — every signal logged with 30+ fields                ║
║  ✦ Performance Dashboard— live Sharpe, Sortino, Calmar, profit factor       ║
║  ✦ Hot-reload config    — change params without restarting the bot          ║
║  ✦ Discord Notifier     — optional parallel notifications                    ║
║  ✦ Volume Spike Filter  — requires volume confirmation on breakouts         ║
╚══════════════════════════════════════════════════════════════════════════════╝

Supports BTC/ETH and 10+ altcoin perpetual futures on Delta Exchange.
Indicators: EMA, RSI, MACD, Bollinger Bands, ATR, Volume Profile,
            SuperTrend, VWAP, Ichimoku, StochRSI, OBV, Williams %R,
            Gann Square of Nine, Gann Angles, Gann Fan
+ NEW: Regime Detection, Funding Rate, Order Book Imbalance, Divergence
"""

import csv
import hashlib
import hmac
import time
import json
import math
import logging
import logging.handlers
import os
import ssl
import threading
import platform
import statistics
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Tuple
from dataclasses import dataclass, field, asdict
from collections import deque
import requests
import numpy as np

# ── SSL certificate resolution ────────────────────────────────────────────────
def _resolve_cafile():
    try:
        import certifi
        return certifi.where()
    except ImportError:
        pass
    if platform.system() == "Darwin":
        for candidate in [
            "/etc/ssl/cert.pem",
            "/usr/local/etc/openssl/cert.pem",
            "/opt/homebrew/etc/openssl@3/cert.pem",
        ]:
            if os.path.exists(candidate):
                return candidate
    return None

SSL_CAFILE = _resolve_cafile()

def _make_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if SSL_CAFILE:
        ctx.load_verify_locations(cafile=SSL_CAFILE)
    return ctx


# ══════════════════════════════════════════════════════════════════════════════
#  CONFIGURATION  (edit this section — everything else auto-adapts)
# ══════════════════════════════════════════════════════════════════════════════

BASE_URL   = "https://api.india.delta.exchange"
API_KEY    = "53svcmvdMHIc9Kb1kiNF3tbjwBA3HM"
API_SECRET = "rQ88FS6caq0gfrDycDKvwfOChzJ1SmN7u3DvcN4o1yPAffRxOVu4D9yBdLxb"

# ── Telegram ──────────────────────────────────────────────────────────────────
TELEGRAM_BOT_TOKEN = ""
TELEGRAM_CHAT_ID   = ""

# ── Discord (optional — separate channel for trades) ─────────────────────────
DISCORD_WEBHOOK_URL = ""   # e.g. "https://discord.com/api/webhooks/..."

# ── Symbol universe ───────────────────────────────────────────────────────────
MAX_OPEN_POSITIONS = 5

if "testnet" in BASE_URL.lower():
    SYMBOLS = {
        "BTC":  "BTCUSD", "ETH":  "ETHUSD", "SOL":  "SOLUSD",
        "BNB":  "BNBUSD", "XRP":  "XRPUSD", "DOGE": "DOGEUSD",
        "AVAX": "AVAXUSD","LINK": "LINKUSD", "ARB":  "ARBUSD",
        "OP":   "OPUSD",  "MATIC":"MATICUSD","SUI":  "SUIUSD",
    }
else:
    SYMBOLS = {
        "BTC":  "BTCUSD", "ETH":  "ETHUSD", "SOL":  "SOLUSD",
        "BNB":  "BNBUSD", "XRP":  "XRPUSD", "DOGE": "DOGEUSD",
        "AVAX": "AVAXUSD","LINK": "LINKUSD", "ARB":  "ARBUSD",
        "OP":   "OPUSD",  "MATIC":"MATICUSD","SUI":  "SUIUSD",
    }

# ── Per-asset config ──────────────────────────────────────────────────────────
TRADE_CONFIG = {
    "BTC":  {"size":1,   "leverage":200,  "atr_sl_mult":1.5,"atr_tp_mult":3.0,"stop_pct":0.015,"tp_pct":0.030,"tp1_pct":0.50},
    "ETH":  {"size":1,   "leverage":200,  "atr_sl_mult":1.5,"atr_tp_mult":3.0,"stop_pct":0.018,"tp_pct":0.036,"tp1_pct":0.50},
    "SOL":  {"size":1,   "leverage":20,  "atr_sl_mult":1.8,"atr_tp_mult":3.6,"stop_pct":0.025,"tp_pct":0.050,"tp1_pct":0.50},
    "BNB":  {"size":1,   "leverage":20,  "atr_sl_mult":1.5,"atr_tp_mult":3.0,"stop_pct":0.020,"tp_pct":0.040,"tp1_pct":0.50},
    "XRP":  {"size":10,  "leverage":20,  "atr_sl_mult":1.8,"atr_tp_mult":3.6,"stop_pct":0.025,"tp_pct":0.050,"tp1_pct":0.50},
    "DOGE": {"size":100, "leverage":20,  "atr_sl_mult":2.0,"atr_tp_mult":4.0,"stop_pct":0.030,"tp_pct":0.060,"tp1_pct":0.50},
    "AVAX": {"size":1,   "leverage":20,  "atr_sl_mult":2.0,"atr_tp_mult":4.0,"stop_pct":0.028,"tp_pct":0.056,"tp1_pct":0.50},
    "LINK": {"size":1,   "leverage":20,  "atr_sl_mult":1.8,"atr_tp_mult":3.6,"stop_pct":0.028,"tp_pct":0.056,"tp1_pct":0.50},
    "ARB":  {"size":10,  "leverage":20,  "atr_sl_mult":2.0,"atr_tp_mult":4.0,"stop_pct":0.030,"tp_pct":0.060,"tp1_pct":0.50},
    "OP":   {"size":10,  "leverage":20,  "atr_sl_mult":2.0,"atr_tp_mult":4.0,"stop_pct":0.030,"tp_pct":0.060,"tp1_pct":0.50},
    "MATIC":{"size":10,  "leverage":20,  "atr_sl_mult":2.0,"atr_tp_mult":4.0,"stop_pct":0.030,"tp_pct":0.060,"tp1_pct":0.50},
    "SUI":  {"size":10,  "leverage":20,  "atr_sl_mult":2.2,"atr_tp_mult":4.4,"stop_pct":0.035,"tp_pct":0.070,"tp1_pct":0.50},
}

# ── Candle settings ───────────────────────────────────────────────────────────
CANDLE_INTERVAL = "5m"
CANDLE_LOOKBACK = 200
POLL_INTERVAL_S = 30

# ── Multi-timeframe ───────────────────────────────────────────────────────────
MTF_MODE     = "warn"    # "strict" | "warn" | "off"
MTF_INTERVAL = "15m"

# ── Trailing stop ─────────────────────────────────────────────────────────────
TRAILING_STOP_PCT     = 0.012
TRAILING_ACTIVATE_PCT = 0.005

# ── NEW v2.0 — Market Regime ──────────────────────────────────────────────────
# ADX threshold to distinguish trending from ranging markets
REGIME_ADX_TREND_THRESHOLD = 25   # ADX > 25 = trending; < 25 = ranging
REGIME_ATR_VOLATILE_PCT    = 0.04 # ATR/price > 4% = high volatility regime

# ── NEW v2.0 — Funding Rate ───────────────────────────────────────────────────
# Skip NEW longs if 8h funding rate > this threshold (you'd pay funding)
MAX_FUNDING_FOR_LONG  = 0.0005   # 0.05% per 8h (~22% annualised)
# Skip NEW shorts if funding rate < -this (you'd pay funding)
MAX_FUNDING_FOR_SHORT = -0.0005

# ── NEW v2.0 — Order Book Imbalance ──────────────────────────────────────────
# Require bids > asks by this ratio for BUY, vice versa for SELL
OB_IMBALANCE_RATIO = 1.15   # 15% more bids than asks to confirm BUY

# ── NEW v2.0 — Volume Spike ───────────────────────────────────────────────────
VOLUME_SPIKE_MULT  = 1.5    # require volume > 1.5× 20-bar average on breakouts

# ── NEW v2.0 — Session Filter ─────────────────────────────────────────────────
# UTC hour ranges for preferred trading sessions.
# Set to None to disable (trade 24/7).
# Example: Asian=(1,8), London=(7,16), NY=(13,22)
ALLOWED_SESSIONS: Optional[List[Tuple[int, int]]] = None  # None = 24/7

# ── NEW v2.0 — Correlation Guard ─────────────────────────────────────────────
# Pairs that are highly correlated — don't open both simultaneously
CORRELATED_PAIRS = [
    ("ETHUSD", "ARBUSD", "OPUSD"),     # ETH L2 cluster
    ("BTCUSD", "ETHUSD"),              # top-caps often move together
    ("SOLUSD", "AVAXUSD"),             # alt L1 cluster
]
MAX_CORRELATED_POSITIONS = 1  # only 1 per correlated group

# ── NEW v2.0 — Partial TP / Break-Even ───────────────────────────────────────
PARTIAL_TP_ENABLED = True
BREAKEVEN_ENABLED  = True


# ══════════════════════════════════════════════════════════════════════════════
#  LOGGING
# ══════════════════════════════════════════════════════════════════════════════

# Rotating log file (max 20 MB, keep 5 backups)
_log_handler_file = logging.handlers.RotatingFileHandler(
    "delta_bot.log", maxBytes=20 * 1024 * 1024, backupCount=5
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    handlers=[logging.StreamHandler(), _log_handler_file],
)
log = logging.getLogger("DeltaBot")


# ══════════════════════════════════════════════════════════════════════════════
#  DELTA REST CLIENT
# ══════════════════════════════════════════════════════════════════════════════

class DeltaClient:
    def __init__(self, base_url: str, api_key: str, api_secret: str):
        self.base_url   = base_url.rstrip("/")
        self.api_key    = api_key
        self.api_secret = api_secret
        self.session    = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})
        if SSL_CAFILE:
            self.session.verify = SSL_CAFILE

    def _sign(self, method, path, query, body, ts):
        msg = method.upper() + ts + path
        if query:
            msg += "?" + query
        msg += body
        return hmac.new(
            self.api_secret.encode(), msg.encode(), hashlib.sha256
        ).hexdigest()

    def _request(self, method, path, params=None, data=None, auth=False):
        url  = self.base_url + path
        body = json.dumps(data, separators=(",", ":")) if data else ""
        query = ""
        if params:
            query = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        ts = str(int(time.time()))
        headers = {"Content-Type": "application/json"}
        if auth:
            sig = self._sign(method.upper(), path, query, body, ts)
            headers.update({"api-key": self.api_key, "timestamp": ts, "signature": sig})
        resp = self.session.request(
            method, url, params=params,
            data=body if body else None,
            headers=headers, timeout=10,
        )
        if not resp.ok:
            try:
                err_body = resp.json()
            except Exception:
                err_body = resp.text
            raise requests.HTTPError(
                f"{resp.status_code} {resp.reason} — {err_body}", response=resp
            )
        return resp.json()

    # ── Market Data ───────────────────────────────────────────────────────────
    def get_ticker(self, symbol):
        return self._request("GET", f"/v2/tickers/{symbol}")

    def get_ohlcv(self, symbol, resolution, start, end):
        res = self._request("GET", "/v2/history/candles", params={
            "symbol": symbol, "resolution": resolution, "start": start, "end": end,
        })
        return res.get("result", [])

    def get_orderbook(self, symbol):
        return self._request("GET", f"/v2/l2orderbook/{symbol}")

    def get_products(self):
        return self._request("GET", "/v2/products").get("result", [])

    # ── NEW v2.0 — Funding Rate ───────────────────────────────────────────────
    def get_funding_rate(self, symbol: str) -> Optional[float]:
        """Fetch current funding rate for a perpetual symbol."""
        try:
            res = self._request("GET", f"/v2/tickers/{symbol}")
            result = res.get("result", {})
            # Delta returns funding_rate as a string in ticker
            fr = result.get("funding_rate") or result.get("predicted_funding_rate")
            return float(fr) if fr is not None else None
        except Exception as e:
            log.debug(f"Funding rate fetch failed for {symbol}: {e}")
            return None

    # ── Account ───────────────────────────────────────────────────────────────
    def get_wallet(self):
        return self._request("GET", "/v2/wallet/balances", auth=True).get("result", [])

    def get_user(self):
        return self._request("GET", "/v2/profile", auth=True).get("result", {})

    def get_positions(self):
        return self._request("GET", "/v2/positions/margined", auth=True).get("result", [])

    def get_position(self, product_id):
        return self._request("GET", "/v2/positions",
                             params={"product_id": product_id}, auth=True).get("result")

    # ── Orders ────────────────────────────────────────────────────────────────
    def place_order(self, product_id, side, size, order_type="market_order",
                    limit_price=None, stop_price=None, reduce_only=False):
        payload = {
            "product_id": product_id, "side": side,
            "size": str(size), "order_type": order_type,
            "reduce_only": reduce_only,
        }
        if limit_price: payload["limit_price"] = str(limit_price)
        if stop_price:  payload["stop_price"]  = str(stop_price)
        return self._request("POST", "/v2/orders", data=payload, auth=True)

    def place_order_with_sl_tp(self, product_id, side, size, sl_price, tp_price):
        payload = {
            "product_id": product_id, "side": side,
            "size": str(size), "order_type": "market_order",
            "bracket_stop_loss_limit_price":   str(round(sl_price, 2)),
            "bracket_stop_loss_price":         str(round(sl_price, 2)),
            "bracket_take_profit_limit_price": str(round(tp_price, 2)),
            "bracket_take_profit_price":       str(round(tp_price, 2)),
        }
        return self._request("POST", "/v2/orders", data=payload, auth=True)

    def cancel_all_orders(self, product_id):
        return self._request("DELETE", "/v2/orders/all",
                             data={"product_id": product_id}, auth=True)

    def set_leverage(self, product_id, leverage):
        return self._request("POST", "/v2/products/leverage",
                             data={"product_id": product_id, "leverage": str(leverage)},
                             auth=True)


# ══════════════════════════════════════════════════════════════════════════════
#  INDICATORS
# ══════════════════════════════════════════════════════════════════════════════

class Indicators:
    @staticmethod
    def ema(series: np.ndarray, period: int) -> np.ndarray:
        alpha = 2 / (period + 1)
        result = np.zeros(len(series))
        result[0] = series[0]
        for i in range(1, len(series)):
            result[i] = alpha * series[i] + (1 - alpha) * result[i - 1]
        return result

    @staticmethod
    def rsi(close: np.ndarray, period: int = 14) -> np.ndarray:
        delta = np.diff(close)
        gain  = np.where(delta > 0, delta, 0.0)
        loss  = np.where(delta < 0, -delta, 0.0)
        avg_g = np.zeros(len(close)); avg_l = np.zeros(len(close))
        avg_g[period] = gain[:period].mean()
        avg_l[period] = loss[:period].mean()
        for i in range(period + 1, len(close)):
            avg_g[i] = (avg_g[i - 1] * (period - 1) + gain[i - 1]) / period
            avg_l[i] = (avg_l[i - 1] * (period - 1) + loss[i - 1]) / period
        rs = np.where(avg_l == 0, 100.0, avg_g / avg_l)
        return 100 - 100 / (1 + rs)

    @staticmethod
    def macd(close: np.ndarray, fast=12, slow=26, signal=9):
        ema_fast   = Indicators.ema(close, fast)
        ema_slow   = Indicators.ema(close, slow)
        macd_line  = ema_fast - ema_slow
        signal_line = Indicators.ema(macd_line, signal)
        hist       = macd_line - signal_line
        return macd_line, signal_line, hist

    @staticmethod
    def bollinger_bands(close: np.ndarray, period=20, std_dev=2.0):
        upper = np.full(len(close), np.nan)
        mid   = np.full(len(close), np.nan)
        lower = np.full(len(close), np.nan)
        for i in range(period - 1, len(close)):
            window = close[i - period + 1:i + 1]
            m = window.mean(); s = window.std()
            mid[i] = m; upper[i] = m + std_dev * s; lower[i] = m - std_dev * s
        return upper, mid, lower

    @staticmethod
    def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period=14):
        tr = np.maximum(high[1:] - low[1:],
             np.maximum(abs(high[1:] - close[:-1]), abs(low[1:] - close[:-1])))
        atr_arr = np.zeros(len(close))
        if len(tr) >= period:
            atr_arr[period] = tr[:period].mean()
            for i in range(period + 1, len(close)):
                atr_arr[i] = (atr_arr[i - 1] * (period - 1) + tr[i - 1]) / period
        return atr_arr

    @staticmethod
    def supertrend(high, low, close, period=10, mult=3.0):
        atr_v = Indicators.atr(high, low, close, period)
        hl2   = (high + low) / 2
        upper = hl2 + mult * atr_v
        lower = hl2 - mult * atr_v
        trend = np.ones(len(close))
        st_up = np.zeros(len(close)); st_dn = np.zeros(len(close))
        for i in range(1, len(close)):
            st_up[i] = upper[i] if upper[i] < st_up[i-1] or close[i-1] > st_up[i-1] else st_up[i-1]
            st_dn[i] = lower[i] if lower[i] > st_dn[i-1] or close[i-1] < st_dn[i-1] else st_dn[i-1]
            if close[i] > st_up[i-1]:
                trend[i] = 1
            elif close[i] < st_dn[i-1]:
                trend[i] = -1
            else:
                trend[i] = trend[i-1]
        return trend, st_up, st_dn

    @staticmethod
    def vwap(high, low, close, volume):
        typical  = (high + low + close) / 3
        cum_tv   = np.cumsum(typical * volume)
        cum_vol  = np.cumsum(volume)
        return np.where(cum_vol > 0, cum_tv / cum_vol, typical)

    @staticmethod
    def stoch_rsi(close, rsi_period=14, stoch_period=14, k_period=3, d_period=3):
        rsi = Indicators.rsi(close, rsi_period)
        k   = np.zeros(len(close))
        for i in range(stoch_period - 1, len(close)):
            window = rsi[i - stoch_period + 1:i + 1]
            lo, hi = window.min(), window.max()
            k[i] = (rsi[i] - lo) / (hi - lo) * 100 if hi - lo > 0 else 50
        k_smooth = np.convolve(k, np.ones(k_period) / k_period, mode="same")
        d_smooth = np.convolve(k_smooth, np.ones(d_period) / d_period, mode="same")
        return k_smooth, d_smooth

    @staticmethod
    def obv(close, volume):
        obv_arr = np.zeros(len(close))
        for i in range(1, len(close)):
            if close[i] > close[i-1]:   obv_arr[i] = obv_arr[i-1] + volume[i]
            elif close[i] < close[i-1]: obv_arr[i] = obv_arr[i-1] - volume[i]
            else:                        obv_arr[i] = obv_arr[i-1]
        return obv_arr

    @staticmethod
    def ichimoku(high, low, close, tenkan=9, kijun=26, senkou_b=52):
        def mid(h, l, p):
            r = np.full(len(h), np.nan)
            for i in range(p - 1, len(h)):
                r[i] = (h[i-p+1:i+1].max() + l[i-p+1:i+1].min()) / 2
            return r
        ten = mid(high, low, tenkan); kij = mid(high, low, kijun)
        spa = (ten + kij) / 2; spb = mid(high, low, senkou_b)
        return ten, kij, spa, spb, close.copy()

    @staticmethod
    def williams_r(high, low, close, period=14):
        wr = np.full(len(close), np.nan)
        for i in range(period - 1, len(close)):
            hh = high[i-period+1:i+1].max(); ll = low[i-period+1:i+1].min()
            if hh - ll > 0:
                wr[i] = (hh - close[i]) / (hh - ll) * -100
        return wr

    # ── NEW v2.0 — ADX (Average Directional Index) ────────────────────────────
    @staticmethod
    def adx(high: np.ndarray, low: np.ndarray, close: np.ndarray, period=14) -> np.ndarray:
        """ADX — trend strength. > 25 = trending, < 20 = ranging."""
        n = len(close)
        adx_arr = np.zeros(n)
        if n < period * 2:
            return adx_arr
        dm_plus  = np.zeros(n)
        dm_minus = np.zeros(n)
        tr_arr   = np.zeros(n)
        for i in range(1, n):
            up   = high[i] - high[i-1]
            down = low[i-1] - low[i]
            dm_plus[i]  = up   if up > down and up > 0   else 0
            dm_minus[i] = down if down > up and down > 0 else 0
            tr_arr[i]   = max(high[i]-low[i], abs(high[i]-close[i-1]), abs(low[i]-close[i-1]))
        # Wilder smoothing
        atr14 = np.zeros(n); dp14 = np.zeros(n); dm14 = np.zeros(n)
        atr14[period] = tr_arr[1:period+1].sum()
        dp14[period]  = dm_plus[1:period+1].sum()
        dm14[period]  = dm_minus[1:period+1].sum()
        for i in range(period+1, n):
            atr14[i] = atr14[i-1] - atr14[i-1]/period + tr_arr[i]
            dp14[i]  = dp14[i-1]  - dp14[i-1]/period  + dm_plus[i]
            dm14[i]  = dm14[i-1]  - dm14[i-1]/period  + dm_minus[i]
        di_plus  = np.where(atr14 > 0, 100 * dp14 / atr14, 0)
        di_minus = np.where(atr14 > 0, 100 * dm14 / atr14, 0)
        dx = np.where(di_plus + di_minus > 0,
                      100 * abs(di_plus - di_minus) / (di_plus + di_minus), 0)
        adx_arr[period*2] = dx[period:period*2].mean()
        for i in range(period*2+1, n):
            adx_arr[i] = (adx_arr[i-1] * (period-1) + dx[i]) / period
        return adx_arr

    # ── NEW v2.0 — Divergence detection ──────────────────────────────────────
    @staticmethod
    def find_divergence(price: np.ndarray, indicator: np.ndarray,
                        lookback: int = 20) -> str:
        """
        Scan last `lookback` bars for RSI/MACD divergence.
        Returns: "BULLISH_DIV" | "BEARISH_DIV" | "NONE"
        """
        if len(price) < lookback or len(indicator) < lookback:
            return "NONE"
        p = price[-lookback:]; ind = indicator[-lookback:]
        # Find local lows/highs
        p_lows  = [i for i in range(1, len(p)-1)  if p[i] < p[i-1] and p[i] < p[i+1]]
        p_highs = [i for i in range(1, len(p)-1)  if p[i] > p[i-1] and p[i] > p[i+1]]
        # Bullish divergence: lower lows in price, higher lows in indicator
        if len(p_lows) >= 2:
            i1, i2 = p_lows[-2], p_lows[-1]
            if p[i2] < p[i1] and ind[i2] > ind[i1]:
                return "BULLISH_DIV"
        # Bearish divergence: higher highs in price, lower highs in indicator
        if len(p_highs) >= 2:
            i1, i2 = p_highs[-2], p_highs[-1]
            if p[i2] > p[i1] and ind[i2] < ind[i1]:
                return "BEARISH_DIV"
        return "NONE"


# ══════════════════════════════════════════════════════════════════════════════
#  GANN COSMOGRAM
# ══════════════════════════════════════════════════════════════════════════════

class GannCosmogram:
    ANGLES_DEG = [0, 45, 90, 135, 180, 225, 270, 315, 360]

    @staticmethod
    def square_of_nine_levels(price: float, steps: int = 8) -> dict:
        root = math.sqrt(price)
        levels = {}
        for n in range(1, steps + 1):
            for sign, label in [(+1, "R"), (-1, "S")]:
                r = root + sign * n * 0.125
                levels[f"{label}{n}"] = round(r * r, 2)
        return levels

    @staticmethod
    def gann_angles(anchor_price, anchor_time_idx, current_time_idx,
                    price_scale=1.0) -> dict:
        dt = current_time_idx - anchor_time_idx
        slopes = {
            "8×1 up": 8*price_scale, "4×1 up": 4*price_scale,
            "2×1 up": 2*price_scale, "1×1 up": 1*price_scale,
            "1×2 up": 0.5*price_scale,
            "1×1 dn": -1*price_scale, "2×1 dn": -2*price_scale,
        }
        return {name: round(anchor_price + dt * s, 2) for name, s in slopes.items()}

    @staticmethod
    def cardinal_cross(price: float) -> dict:
        root  = math.sqrt(price)
        frac  = root % 1.0
        angle = frac * 360
        cross = {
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
    def gann_signal(price, prev_price, levels) -> str:
        r1 = levels.get("R1", price * 1.01)
        s1 = levels.get("S1", price * 0.99)
        if prev_price < r1 <= price:   return "BUY"
        if prev_price > s1 >= price:   return "SELL"
        return "NEUTRAL"


# ══════════════════════════════════════════════════════════════════════════════
#  NEW v2.0 — MARKET REGIME DETECTOR
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class MarketRegime:
    regime: str          # "TRENDING" | "RANGING" | "VOLATILE"
    adx: float           # current ADX value
    atr_pct: float       # ATR as % of price
    bb_width_pct: float  # Bollinger Band width as % of price


class RegimeDetector:
    """
    Classifies market conditions to adapt strategy behaviour:
    - TRENDING  → normal momentum signals work well
    - RANGING   → mean-reversion signals preferred; momentum reduced
    - VOLATILE  → reduce size, widen stops, increase min confidence
    """

    @staticmethod
    def detect(high: np.ndarray, low: np.ndarray,
               close: np.ndarray) -> MarketRegime:
        adx_arr  = Indicators.adx(high, low, close, 14)
        atr_arr  = Indicators.atr(high, low, close, 14)
        bb_u, bb_m, bb_l = Indicators.bollinger_bands(close, 20)

        cur_adx  = float(adx_arr[-1])  if adx_arr[-1] > 0         else 15.0
        cur_atr  = float(atr_arr[-1])  if atr_arr[-1] > 0          else close[-1]*0.01
        cur_bbw  = (float(bb_u[-1] - bb_l[-1]) / float(bb_m[-1])
                    if not np.isnan(bb_u[-1]) and float(bb_m[-1]) > 0 else 0.0)

        atr_pct  = cur_atr / close[-1]

        if atr_pct > REGIME_ATR_VOLATILE_PCT:
            regime = "VOLATILE"
        elif cur_adx >= REGIME_ADX_TREND_THRESHOLD:
            regime = "TRENDING"
        else:
            regime = "RANGING"

        return MarketRegime(
            regime=regime, adx=cur_adx,
            atr_pct=atr_pct, bb_width_pct=cur_bbw,
        )


# ══════════════════════════════════════════════════════════════════════════════
#  NEW v2.0 — CORRELATION GUARD
# ══════════════════════════════════════════════════════════════════════════════

class CorrelationGuard:
    """
    Prevents opening multiple highly-correlated positions.
    Uses configurable CORRELATED_PAIRS groups.
    """
    def __init__(self):
        self.groups = CORRELATED_PAIRS

    def is_allowed(self, new_symbol: str, open_symbols: set) -> Tuple[bool, str]:
        for group in self.groups:
            if new_symbol not in group:
                continue
            peers_open = [s for s in group if s in open_symbols and s != new_symbol]
            if len(peers_open) >= MAX_CORRELATED_POSITIONS:
                return False, (
                    f"Correlated group limit: {new_symbol} blocked "
                    f"(already open: {peers_open})"
                )
        return True, "OK"


# ══════════════════════════════════════════════════════════════════════════════
#  NEW v2.0 — SESSION FILTER
# ══════════════════════════════════════════════════════════════════════════════

class SessionFilter:
    """Allows trading only during configured UTC hour windows."""

    @staticmethod
    def is_active() -> Tuple[bool, str]:
        if not ALLOWED_SESSIONS:
            return True, "24/7 mode (no session filter)"
        hour = datetime.now(timezone.utc).hour
        for start_h, end_h in ALLOWED_SESSIONS:
            if start_h <= hour < end_h:
                return True, f"In session window {start_h:02d}:00–{end_h:02d}:00 UTC"
        active_windows = ", ".join(f"{s:02d}:00–{e:02d}:00" for s, e in ALLOWED_SESSIONS)
        return False, f"Outside trading sessions. Active windows: {active_windows} UTC"


# ══════════════════════════════════════════════════════════════════════════════
#  NEW v2.0 — VOLUME SPIKE DETECTOR
# ══════════════════════════════════════════════════════════════════════════════

class VolumeSpikeDetector:
    """Checks if current bar has a volume spike relative to recent average."""

    @staticmethod
    def has_spike(volume: np.ndarray, period: int = 20) -> Tuple[bool, float]:
        if len(volume) < period + 1:
            return False, 0.0
        avg = volume[-(period+1):-1].mean()
        cur = volume[-1]
        ratio = cur / avg if avg > 0 else 0.0
        return ratio >= VOLUME_SPIKE_MULT, ratio


# ══════════════════════════════════════════════════════════════════════════════
#  SIGNAL DATACLASS (enhanced)
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class Signal:
    direction:    str           # "BUY" | "SELL" | "NEUTRAL"
    confidence:   float         # 0.0 – 1.0
    reasons:      list = field(default_factory=list)
    price:        float = 0.0
    atr:          float = 0.0
    regime:       str   = "UNKNOWN"
    adx:          float = 0.0
    divergence:   str   = "NONE"   # "BULLISH_DIV" | "BEARISH_DIV" | "NONE"
    ob_imbalance: float = 0.0      # bid/ask volume ratio from order book
    funding_rate: Optional[float] = None
    volume_spike: bool  = False
    tp1_price:    float = 0.0      # first partial take-profit level
    tp2_price:    float = 0.0      # full take-profit level


# ══════════════════════════════════════════════════════════════════════════════
#  STRATEGY (v2.0 — all original logic + new layers)
# ══════════════════════════════════════════════════════════════════════════════

class Strategy:
    """
    Multi-indicator confluence strategy — v2.0 enhancements:
    ─ All original 14 indicators kept
    ─ Market Regime gating (TRENDING / RANGING / VOLATILE)
    ─ RSI & MACD Divergence bonus
    ─ Volume spike confirmation
    ─ Funding rate penalty
    ─ Regime-adaptive confidence thresholds
    ─ Dual TP levels (TP1 / TP2) calculated in signal
    """

    MIN_CONFIDENCE = 0.58

    def __init__(self):
        self.regime_detector = RegimeDetector()

    def analyse(self, ohlcv: list, symbol: str,
                funding_rate: Optional[float] = None,
                ob_imbalance: float = 0.0) -> Signal:
        if len(ohlcv) < 50:
            return Signal("NEUTRAL", 0.0, ["Insufficient data"])

        c = np.array([x["close"]  for x in ohlcv], dtype=float)
        h = np.array([x["high"]   for x in ohlcv], dtype=float)
        l = np.array([x["low"]    for x in ohlcv], dtype=float)
        v = np.array([x["volume"] for x in ohlcv], dtype=float)

        # ── Indicators ────────────────────────────────────────────────────────
        ema9  = Indicators.ema(c, 9);  ema21 = Indicators.ema(c, 21)
        ema50 = Indicators.ema(c, 50)
        rsi   = Indicators.rsi(c, 14)
        macd_line, signal_line, hist = Indicators.macd(c)
        bb_u, bb_m, bb_l = Indicators.bollinger_bands(c)
        atr   = Indicators.atr(h, l, c)
        trend, st_up, st_dn = Indicators.supertrend(h, l, c)
        vwap  = Indicators.vwap(h, l, c, v)
        stoch_k, stoch_d = Indicators.stoch_rsi(c)
        obv_line = Indicators.obv(c, v); obv_ema = Indicators.ema(obv_line, 21)
        wr   = Indicators.williams_r(h, l, c, 14)
        ten, kij, spa, spb, chi = Indicators.ichimoku(h, l, c)

        # ── NEW: Market Regime ─────────────────────────────────────────────────
        regime_obj = self.regime_detector.detect(h, l, c)
        regime = regime_obj.regime
        cur_adx = regime_obj.adx

        # ── NEW: Divergence ────────────────────────────────────────────────────
        rsi_div  = Indicators.find_divergence(c, rsi, lookback=30)
        macd_div = Indicators.find_divergence(c, macd_line, lookback=30)
        divergence = rsi_div if rsi_div != "NONE" else macd_div

        # ── NEW: Volume spike ─────────────────────────────────────────────────
        vol_spike, vol_ratio = VolumeSpikeDetector.has_spike(v)

        # ── Gann ──────────────────────────────────────────────────────────────
        cur_price  = c[-1]; prev_price = c[-2]
        gann_levels = GannCosmogram.square_of_nine_levels(cur_price)
        gann_cross  = GannCosmogram.cardinal_cross(cur_price)
        gann_sig    = GannCosmogram.gann_signal(cur_price, prev_price, gann_levels)
        gann_angles = GannCosmogram.gann_angles(
            anchor_price=c[-50], anchor_time_idx=0,
            current_time_idx=49, price_scale=atr[-1]
        )

        # ── Hard prerequisite: EMA + SuperTrend must agree ────────────────────
        ema_bull = ema9[-1] > ema21[-1]
        st_bull  = (trend[-1] == 1)
        if ema_bull != st_bull:
            _atr = float(atr[-1]) if not np.isnan(atr[-1]) else 0.0
            return Signal("NEUTRAL", 0.0,
                [f"SKIP: EMA {'bullish' if ema_bull else 'bearish'} but "
                 f"SuperTrend {'bullish' if st_bull else 'bearish'} — choppy market"],
                cur_price, _atr, regime=regime, adx=cur_adx)

        # ── Regime gate: skip momentum in RANGING markets ─────────────────────
        if regime == "RANGING":
            # In ranging markets, require at least BB bounce + oversold/overbought
            # (momentum EMAs and SuperTrend pass, but reduce confidence)
            regime_conf_penalty = 0.75
        elif regime == "VOLATILE":
            regime_conf_penalty = 0.70
        else:
            regime_conf_penalty = 1.0

        # ── Scoring ───────────────────────────────────────────────────────────
        bull_score = 0.0; bear_score = 0.0
        reasons_bull: list = []; reasons_bear: list = []
        total_checks = 16   # 14 original + 2 new (divergence, volume)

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

        # 4. Bollinger Bands
        valid_bb = ~np.isnan(bb_u) & ~np.isnan(bb_l) & ~np.isnan(bb_m)
        if valid_bb.any():
            last_bb = np.where(valid_bb)[0][-1]
            bbu, bbm, bbl = bb_u[last_bb], bb_m[last_bb], bb_l[last_bb]
            if cur_price < bbl:
                bull_score += 1; reasons_bull.append(f"Price below lower BB ({cur_price:.2f} < {bbl:.2f})")
            elif cur_price > bbu:
                bear_score += 1; reasons_bear.append(f"Price above upper BB ({cur_price:.2f} > {bbu:.2f})")
            elif cur_price > bbm:
                bull_score += 0.3; reasons_bull.append(f"Price above BB mid")
            else:
                bear_score += 0.3; reasons_bear.append(f"Price below BB mid")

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

        # 7. EMA50
        if cur_price > ema50[-1]:
            bull_score += 0.5; reasons_bull.append(f"Price > EMA50 ({ema50[-1]:.2f})")
        else:
            bear_score += 0.5; reasons_bear.append(f"Price < EMA50 ({ema50[-1]:.2f})")

        # 8. ATR volatility gate
        vol_ratio_atr = atr[-1] / cur_price
        if vol_ratio_atr < 0.002:
            reasons_bull.append("⚠ Very low volatility — confidence halved")
            bull_score *= 0.5; bear_score *= 0.5
        elif vol_ratio_atr > 0.05:
            reasons_bull.append("⚠ Extreme volatility — confidence reduced")
            bull_score *= 0.8; bear_score *= 0.8

        # 9. Stochastic RSI
        sk, sd = stoch_k[-1], stoch_d[-1]
        if sk < 20 and sd < 20 and sk > sd:
            bull_score += 1; reasons_bull.append(f"StochRSI oversold cross-up (K={sk:.1f})")
        elif sk > 80 and sd > 80 and sk < sd:
            bear_score += 1; reasons_bear.append(f"StochRSI overbought cross-down (K={sk:.1f})")
        elif sk > sd and sk < 50:
            bull_score += 0.4
        elif sk < sd and sk > 50:
            bear_score += 0.4

        # 10. OBV
        obv_rising  = obv_line[-1] > obv_ema[-1] and obv_line[-3] < obv_ema[-3]
        obv_falling = obv_line[-1] < obv_ema[-1] and obv_line[-3] > obv_ema[-3]
        if obv_rising:
            bull_score += 0.7; reasons_bull.append("OBV crossed above EMA (accumulation)")
        elif obv_falling:
            bear_score += 0.7; reasons_bear.append("OBV crossed below EMA (distribution)")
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

        # 12. Ichimoku
        if not np.isnan(spa[-1]) and not np.isnan(spb[-1]):
            cloud_top = max(spa[-1], spb[-1]); cloud_bot = min(spa[-1], spb[-1])
            if cur_price > cloud_top:
                bull_score += 1; reasons_bull.append(f"Above Ichimoku cloud")
            elif cur_price < cloud_bot:
                bear_score += 1; reasons_bear.append(f"Below Ichimoku cloud")
            if not np.isnan(ten[-1]) and not np.isnan(kij[-1]):
                if ten[-1] > kij[-1] and ten[-2] <= kij[-2]:
                    bull_score += 0.5; reasons_bull.append("Ichimoku TK bullish cross")
                elif ten[-1] < kij[-1] and ten[-2] >= kij[-2]:
                    bear_score += 0.5; reasons_bear.append("Ichimoku TK bearish cross")

        # 13. Gann Square of Nine
        if gann_sig == "BUY":
            bull_score += 1; reasons_bull.append(
                f"Gann S9 breakout R1={gann_levels['R1']} [{gann_cross['position']}]")
        elif gann_sig == "SELL":
            bear_score += 1; reasons_bear.append(
                f"Gann S9 breakdown S1={gann_levels['S1']} [{gann_cross['position']}]")

        # 14. Gann Cardinal Cross bonus
        if gann_cross["position"] in ("N (0°/360°)", "E (90°)", "S (180°)", "W (270°)"):
            bonus_msg = f"Gann cardinal cross: {gann_cross['position']}"
            if bull_score >= bear_score:
                bull_score += 0.5; reasons_bull.append(bonus_msg)
            else:
                bear_score += 0.5; reasons_bear.append(bonus_msg)

        # ── NEW 15. RSI / MACD Divergence ────────────────────────────────────
        if divergence == "BULLISH_DIV":
            bull_score += 1.2
            reasons_bull.append(f"Bullish divergence detected ({rsi_div or macd_div})")
        elif divergence == "BEARISH_DIV":
            bear_score += 1.2
            reasons_bear.append(f"Bearish divergence detected ({rsi_div or macd_div})")

        # ── NEW 16. Volume spike on breakout ─────────────────────────────────
        if vol_spike:
            if bull_score >= bear_score:
                bull_score += 0.5; reasons_bull.append(f"Volume spike ×{vol_ratio:.1f} confirms breakout")
            else:
                bear_score += 0.5; reasons_bear.append(f"Volume spike ×{vol_ratio:.1f} confirms breakdown")

        # ── ADX: extra confidence for strongly trending markets ───────────────
        if cur_adx > 35 and regime == "TRENDING":
            if bull_score >= bear_score:
                bull_score += 0.5; reasons_bull.append(f"Strong trend: ADX={cur_adx:.1f}")
            else:
                bear_score += 0.5; reasons_bear.append(f"Strong trend: ADX={cur_adx:.1f}")

        # ── Order book imbalance boost ────────────────────────────────────────
        if ob_imbalance >= OB_IMBALANCE_RATIO and bull_score >= bear_score:
            bull_score += 0.4; reasons_bull.append(
                f"Order book: bid/ask ratio {ob_imbalance:.2f} — buy pressure")
        elif ob_imbalance > 0 and ob_imbalance <= (1/OB_IMBALANCE_RATIO) and bear_score >= bull_score:
            bear_score += 0.4; reasons_bear.append(
                f"Order book: bid/ask ratio {ob_imbalance:.2f} — sell pressure")

        # ── Apply regime confidence penalty ───────────────────────────────────
        bull_score *= regime_conf_penalty
        bear_score *= regime_conf_penalty

        # ── Funding rate penalty ──────────────────────────────────────────────
        funding_penalty = 1.0
        if funding_rate is not None:
            if funding_rate > MAX_FUNDING_FOR_LONG and bull_score > bear_score:
                funding_penalty = 0.80
                reasons_bull.append(
                    f"⚠ High funding rate {funding_rate:.4%} penalises LONG conf")
            elif funding_rate < MAX_FUNDING_FOR_SHORT and bear_score > bull_score:
                funding_penalty = 0.80
                reasons_bear.append(
                    f"⚠ Negative funding {funding_rate:.4%} penalises SHORT conf")

        bull_score *= funding_penalty
        bear_score *= funding_penalty

        # ── Calculate dual TP levels ──────────────────────────────────────────
        cur_atr = float(atr[-1]) if not np.isnan(atr[-1]) else 0.0
        if bull_score > bear_score:
            conf = min(bull_score / total_checks, 1.0)
            direction = "BUY"
            reasons = reasons_bull
        elif bear_score > bull_score:
            conf = min(bear_score / total_checks, 1.0)
            direction = "SELL"
            reasons = reasons_bear
        else:
            return Signal("NEUTRAL", 0.0, ["No clear direction"], cur_price, cur_atr,
                          regime=regime, adx=cur_adx, divergence=divergence,
                          funding_rate=funding_rate, volume_spike=vol_spike)

        # TP1 = halfway to TP2 (partial exit level)
        tp2_dist = cur_atr * TRADE_CONFIG.get(
            symbol.replace("USD","").replace("USDT",""), TRADE_CONFIG["BTC"]
        ).get("atr_tp_mult", 3.0)
        tp1_dist = tp2_dist * 0.5

        if direction == "BUY":
            tp1_price = cur_price + tp1_dist
            tp2_price = cur_price + tp2_dist
        else:
            tp1_price = cur_price - tp1_dist
            tp2_price = cur_price - tp2_dist

        return Signal(
            direction=direction, confidence=conf, reasons=reasons,
            price=cur_price, atr=cur_atr,
            regime=regime, adx=cur_adx, divergence=divergence,
            ob_imbalance=ob_imbalance, funding_rate=funding_rate,
            volume_spike=vol_spike,
            tp1_price=round(tp1_price, 6), tp2_price=round(tp2_price, 6),
        )


# ══════════════════════════════════════════════════════════════════════════════
#  POSITION SIZER
# ══════════════════════════════════════════════════════════════════════════════

class PositionSizer:
    MAX_RISK_PCT = 0.01
    MIN_SIZE_USD = 10.0
    KELLY_CAP    = 0.25

    @staticmethod
    def fixed_fractional(balance, entry_price, stop_pct, risk_pct=None):
        risk_pct = risk_pct or PositionSizer.MAX_RISK_PCT
        if entry_price <= 0 or stop_pct <= 0:
            return 0.0
        risk_usd = balance * risk_pct
        stop_dist = entry_price * stop_pct
        raw_size  = risk_usd / stop_dist
        min_size  = PositionSizer.MIN_SIZE_USD / entry_price
        return round(max(raw_size, min_size), 6)

    @staticmethod
    def kelly(balance, entry_price, stop_pct, tp_pct, win_rate):
        if win_rate <= 0 or win_rate >= 1:
            return PositionSizer.fixed_fractional(balance, entry_price, stop_pct)
        rr = tp_pct / stop_pct
        kf = max(0.0, min(win_rate - (1-win_rate)/rr, PositionSizer.KELLY_CAP))
        if kf == 0:
            return 0.0
        risk_usd  = balance * kf * PositionSizer.MAX_RISK_PCT
        stop_dist = entry_price * stop_pct
        size      = risk_usd / stop_dist
        return round(max(size, PositionSizer.MIN_SIZE_USD/entry_price), 6)

    @staticmethod
    def regime_adjusted(base_size: float, regime: str) -> float:
        """Reduce size in VOLATILE or RANGING markets."""
        multipliers = {"TRENDING": 1.0, "RANGING": 0.75, "VOLATILE": 0.60}
        return round(base_size * multipliers.get(regime, 1.0), 6)


# ══════════════════════════════════════════════════════════════════════════════
#  MULTI-TIMEFRAME FILTER (unchanged logic, kept intact)
# ══════════════════════════════════════════════════════════════════════════════

class MultiTimeframeFilter:
    HTF_INTERVAL = MTF_INTERVAL
    HTF_LOOKBACK = 100

    def __init__(self, client: DeltaClient):
        self.client = client
        self._cache: dict = {}
        self._ttl   = 14 * 60

    def get_htf_trend(self, symbol: str) -> str:
        now    = time.time()
        cached = self._cache.get(symbol)
        if cached and (now - cached[0]) < self._ttl:
            return cached[1]
        try:
            end   = int(now)
            start = end - self.HTF_LOOKBACK * 15 * 60
            candles = self.client.get_ohlcv(symbol, self.HTF_INTERVAL, start, end)
            if len(candles) < 30:
                return "NEUTRAL"
            c = np.array([float(x.get("close", x.get("c",0))) for x in candles])
            ema9  = Indicators.ema(c, 9); ema21 = Indicators.ema(c, 21)
            ema50 = Indicators.ema(c, 50)
            bull  = ema9[-1] > ema21[-1] and c[-1] > ema50[-1]
            bear  = ema9[-1] < ema21[-1] and c[-1] < ema50[-1]
            trend = "BULL" if bull else ("BEAR" if bear else "NEUTRAL")
            self._cache[symbol] = (now, trend)
            return trend
        except Exception as e:
            log.debug(f"HTF filter error {symbol}: {e}")
            return "NEUTRAL"

    def approve(self, symbol, direction) -> Tuple[bool, float, str]:
        if MTF_MODE == "off":
            return True, 1.0, "MTF filter OFF"
        htf      = self.get_htf_trend(symbol)
        aligned  = (direction == "BUY" and htf == "BULL") or (direction == "SELL" and htf == "BEAR")
        opposing = (direction == "BUY" and htf == "BEAR") or (direction == "SELL" and htf == "BULL")
        if aligned:   return True, 1.0, f"MTF {self.HTF_INTERVAL}: {htf} aligned ✓"
        if htf == "NEUTRAL": return True, 0.85, f"MTF {self.HTF_INTERVAL}: NEUTRAL conf×0.85"
        if MTF_MODE == "strict": return False, 0.0, f"MTF {self.HTF_INTERVAL}: {htf} BLOCKED"
        return True, 0.70, f"MTF {self.HTF_INTERVAL}: {htf} opposing conf×0.70"


# ══════════════════════════════════════════════════════════════════════════════
#  RISK MANAGER (enhanced)
# ══════════════════════════════════════════════════════════════════════════════

class RiskManager:
    MAX_DAILY_LOSS_PCT  = 0.05
    MAX_OPEN_POSITIONS  = MAX_OPEN_POSITIONS
    MAX_DAILY_TRADES    = 20    # hard cap on new trades per calendar day

    def __init__(self):
        self.daily_loss   = 0.0
        self.daily_trades = 0
        self.daily_start  = datetime.now(timezone.utc).date()

    def reset_daily(self):
        today = datetime.now(timezone.utc).date()
        if today != self.daily_start:
            self.daily_loss   = 0.0
            self.daily_trades = 0
            self.daily_start  = today

    def can_trade(self, balance, open_pos_count) -> Tuple[bool, str]:
        self.reset_daily()
        if open_pos_count >= self.MAX_OPEN_POSITIONS:
            return False, f"Max open positions ({self.MAX_OPEN_POSITIONS}) reached"
        if self.daily_trades >= self.MAX_DAILY_TRADES:
            return False, f"Daily trade cap ({self.MAX_DAILY_TRADES}) reached"
        if balance > 0 and self.daily_loss / balance >= self.MAX_DAILY_LOSS_PCT:
            return False, f"Daily loss limit {self.MAX_DAILY_LOSS_PCT*100}% reached"
        return True, "OK"

    def record_loss(self, amount):
        if amount > 0:
            self.daily_loss += amount

    def record_trade(self):
        self.daily_trades += 1


# ══════════════════════════════════════════════════════════════════════════════
#  NOTIFIERS
# ══════════════════════════════════════════════════════════════════════════════

class TelegramNotifier:
    def __init__(self, token: str, chat_id: str):
        self.token   = token.strip()
        self.chat_id = chat_id.strip()
        self.enabled = bool(token and chat_id and token != "YOUR_BOT_TOKEN")
        if self.enabled:
            log.info(f"  Telegram enabled (chat_id={chat_id})")
        else:
            log.info("  Telegram disabled")

    def send(self, text: str) -> bool:
        if not self.enabled: return False
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={"chat_id": self.chat_id, "text": text, "parse_mode": "HTML"},
                timeout=8,
            )
            return resp.ok
        except Exception as e:
            log.debug(f"Telegram send failed: {e}")
            return False

    def trade_opened(self, sym, side, size, entry, sl, tp1, tp2, conf, regime, div):
        emoji = "🟢" if side == "buy" else "🔴"
        div_str = f"\nDivergence: {div}" if div != "NONE" else ""
        self.send(
            f"{emoji} <b>TRADE OPENED</b>\n"
            f"Symbol  : <code>{sym}</code>\n"
            f"Side    : <b>{side.upper()}</b>\n"
            f"Entry   : ${entry:,.2f}\n"
            f"SL      : ${sl:,.2f}\n"
            f"TP1(50%): ${tp1:,.2f}\n"
            f"TP2     : ${tp2:,.2f}\n"
            f"Conf    : {conf:.0%}\n"
            f"Regime  : {regime}{div_str}"
        )

    def trade_closed(self, sym, pnl, reason=""):
        emoji = "✅" if pnl >= 0 else "❌"
        self.send(
            f"{emoji} <b>TRADE CLOSED</b>\n"
            f"Symbol : <code>{sym}</code>\n"
            f"PnL    : <b>{'+'if pnl>=0 else ''}{pnl:.2f} USDT</b>"
            + (f"\nReason : {reason}" if reason else "")
        )

    def partial_tp(self, sym, pnl, level):
        self.send(
            f"⚡ <b>PARTIAL TP HIT</b>\n"
            f"Symbol : <code>{sym}</code>  TP{level}\n"
            f"PnL    : +{pnl:.2f} USDT  (50% closed)"
        )

    def daily_summary(self, balance, daily_pnl, n_trades, win_rate, sharpe):
        emoji = "📈" if daily_pnl >= 0 else "📉"
        self.send(
            f"{emoji} <b>DAILY SUMMARY</b>\n"
            f"Balance   : ${balance:,.2f} USDT\n"
            f"Daily PnL : {'+'if daily_pnl>=0 else ''}{daily_pnl:.2f} USDT\n"
            f"Trades    : {n_trades}\n"
            f"Win rate  : {win_rate:.0%}\n"
            f"Sharpe    : {sharpe:.2f}"
        )

    def error(self, msg):
        self.send(f"⚠️ <b>BOT ERROR</b>\n<code>{msg[:400]}</code>")

    def startup(self, mode, symbols):
        self.send(
            f"🚀 <b>Bot v2.0 started</b>\n"
            f"Mode    : {mode}\n"
            f"Symbols : {', '.join(symbols)}"
        )


class DiscordNotifier:
    """Optional Discord webhook notifications."""
    def __init__(self, webhook_url: str):
        self.url     = webhook_url.strip()
        self.enabled = bool(webhook_url and "discord.com" in webhook_url)
        if self.enabled:
            log.info("  Discord notifications enabled")

    def send(self, content: str) -> bool:
        if not self.enabled: return False
        try:
            resp = requests.post(self.url, json={"content": content}, timeout=8)
            return resp.ok
        except Exception as e:
            log.debug(f"Discord send failed: {e}")
            return False

    def trade_opened(self, sym, side, entry, sl, tp1, tp2, conf, regime):
        emoji = "🟢" if side == "buy" else "🔴"
        self.send(
            f"{emoji} **TRADE** `{sym}` {side.upper()}  "
            f"entry={entry:.2f}  SL={sl:.2f}  TP1={tp1:.2f}  TP2={tp2:.2f}  "
            f"conf={conf:.0%}  regime={regime}"
        )


# ══════════════════════════════════════════════════════════════════════════════
#  TRAILING STOP MANAGER (unchanged)
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class TrailingState:
    symbol:       str
    side:         str
    entry_price:  float
    best_price:   float
    trail_pct:    float
    activated:    bool  = False
    activate_pct: float = 0.005
    tp1_hit:      bool  = False    # NEW: has partial TP been triggered?
    tp1_price:    float = 0.0
    tp2_price:    float = 0.0


class TrailingStopManager:
    def __init__(self, client: DeltaClient, product_map: dict):
        self.client      = client
        self.product_map = product_map
        self.states: dict = {}

    def register(self, symbol, side, entry_price, trail_pct=0.012,
                 activate_pct=0.005, tp1_price=0.0, tp2_price=0.0):
        self.states[symbol] = TrailingState(
            symbol=symbol, side=side,
            entry_price=entry_price, best_price=entry_price,
            trail_pct=trail_pct, activate_pct=activate_pct,
            tp1_price=tp1_price, tp2_price=tp2_price,
        )
        log.info(f"  TrailingStop registered: {symbol} {side.upper()} "
                 f"entry={entry_price:.2f} trail={trail_pct:.1%} "
                 f"TP1={tp1_price:.2f} TP2={tp2_price:.2f}")

    def unregister(self, symbol):
        self.states.pop(symbol, None)

    def update(self, symbol, mark_price, size) -> Optional[str]:
        """
        Returns: "CLOSE" | "PARTIAL_TP1" | "BREAKEVEN" | None
        """
        state = self.states.get(symbol)
        if not state or size == 0:
            return None

        result = None

        if state.side == "buy":
            if mark_price > state.best_price:
                state.best_price = mark_price

            # ── NEW: Partial TP1 ──────────────────────────────────────────────
            if (PARTIAL_TP_ENABLED and not state.tp1_hit
                    and state.tp1_price > 0 and mark_price >= state.tp1_price):
                state.tp1_hit = True
                log.info(f"  TP1 HIT: {symbol} mark={mark_price:.2f} TP1={state.tp1_price:.2f}")
                # Close half the position
                half_size = round(size / 2, 6)
                self._close_partial(symbol, "sell", half_size)
                # ── NEW: Move SL to break-even ────────────────────────────────
                if BREAKEVEN_ENABLED:
                    result = "PARTIAL_TP1"

            gain_pct = (mark_price - state.entry_price) / state.entry_price
            if not state.activated and gain_pct >= state.activate_pct:
                state.activated = True
                log.info(f"  TrailingStop ARMED: {symbol} best={mark_price:.2f}")
            if state.activated:
                trail_price = state.best_price * (1 - state.trail_pct)
                if mark_price <= trail_price:
                    log.info(f"  TrailingStop HIT: {symbol} mark={mark_price:.2f}")
                    self._close(symbol, "sell", size)
                    return "CLOSE"

        else:  # short
            if mark_price < state.best_price:
                state.best_price = mark_price

            if (PARTIAL_TP_ENABLED and not state.tp1_hit
                    and state.tp1_price > 0 and mark_price <= state.tp1_price):
                state.tp1_hit = True
                log.info(f"  TP1 HIT: {symbol} mark={mark_price:.2f} TP1={state.tp1_price:.2f}")
                half_size = round(size / 2, 6)
                self._close_partial(symbol, "buy", half_size)
                if BREAKEVEN_ENABLED:
                    result = "PARTIAL_TP1"

            gain_pct = (state.entry_price - mark_price) / state.entry_price
            if not state.activated and gain_pct >= state.activate_pct:
                state.activated = True
                log.info(f"  TrailingStop ARMED: {symbol} best={mark_price:.2f}")
            if state.activated:
                trail_price = state.best_price * (1 + state.trail_pct)
                if mark_price >= trail_price:
                    log.info(f"  TrailingStop HIT: {symbol} mark={mark_price:.2f}")
                    self._close(symbol, "buy", size)
                    return "CLOSE"

        return result

    def _close_partial(self, symbol, close_side, size):
        pid = self.product_map.get(symbol)
        if not pid:
            return
        try:
            self.client.place_order(
                product_id=pid, side=close_side,
                size=size, order_type="market_order", reduce_only=True,
            )
            log.info(f"  Partial close {symbol} {close_side} size={size}")
        except Exception as e:
            log.error(f"  Partial close failed: {e}")

    def _close(self, symbol, close_side, size):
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
            log.info(f"  TrailingStop closed {symbol}")
        except Exception as e:
            log.error(f"  TrailingStop close failed: {e}")


# ══════════════════════════════════════════════════════════════════════════════
#  SIGNAL DEDUPLICATOR
# ══════════════════════════════════════════════════════════════════════════════

class SignalDeduplicator:
    COOLDOWN_S = 300

    def __init__(self):
        self._last_trade: dict = {}

    def should_trade(self, symbol, signal, open_symbols) -> Tuple[bool, str]:
        if symbol in open_symbols:
            return False, f"Position already open for {symbol}"
        last    = self._last_trade.get(symbol, 0)
        elapsed = time.time() - last
        if elapsed < self.COOLDOWN_S:
            return False, f"Cooldown active {symbol} ({int(self.COOLDOWN_S-elapsed)}s)"
        return True, "OK"

    def record_trade(self, symbol):
        self._last_trade[symbol] = time.time()


# ══════════════════════════════════════════════════════════════════════════════
#  TRADE STATS + PERFORMANCE METRICS (enhanced)
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class TradeRecord:
    symbol:       str
    side:         str
    entry_time:   str
    exit_time:    str   = ""
    entry_price:  float = 0.0
    exit_price:   float = 0.0
    size:         float = 0.0
    pnl:          float = 0.0
    status:       str   = "open"
    regime:       str   = "UNKNOWN"
    confidence:   float = 0.0
    divergence:   str   = "NONE"
    funding_rate: float = 0.0
    exit_reason:  str   = ""   # "TP1", "TP2", "TRAIL", "SL", "MANUAL"


class TradeStats:
    def __init__(self):
        self.records: List[TradeRecord] = []
        self._peak_balance = 0.0
        self._max_drawdown = 0.0
        self._returns: deque = deque(maxlen=252)  # rolling returns for Sharpe

    def open_trade(self, symbol, side, entry_price, size, regime="?",
                   confidence=0.0, divergence="NONE", funding_rate=0.0):
        self.records.append(TradeRecord(
            symbol=symbol, side=side, size=size,
            entry_price=entry_price,
            entry_time=datetime.now(timezone.utc).isoformat(),
            regime=regime, confidence=confidence,
            divergence=divergence, funding_rate=funding_rate or 0.0,
        ))

    def close_trade(self, symbol, exit_price, pnl, exit_reason=""):
        for r in reversed(self.records):
            if r.symbol == symbol and r.status == "open":
                r.exit_price  = exit_price
                r.exit_time   = datetime.now(timezone.utc).isoformat()
                r.pnl         = pnl
                r.status      = "win" if pnl > 0 else "loss"
                r.exit_reason = exit_reason
                self._returns.append(pnl)
                break

    def update_drawdown(self, balance):
        if balance > self._peak_balance:
            self._peak_balance = balance
        if self._peak_balance > 0:
            dd = (self._peak_balance - balance) / self._peak_balance
            if dd > self._max_drawdown:
                self._max_drawdown = dd

    # ── NEW v2.0 — Extended performance metrics ───────────────────────────────
    def sharpe_ratio(self, risk_free=0.0) -> float:
        if len(self._returns) < 5: return 0.0
        rets = list(self._returns)
        mean = statistics.mean(rets) - risk_free
        stdev = statistics.stdev(rets)
        return (mean / stdev * math.sqrt(252)) if stdev > 0 else 0.0

    def sortino_ratio(self, risk_free=0.0) -> float:
        if len(self._returns) < 5: return 0.0
        rets = list(self._returns)
        mean = statistics.mean(rets) - risk_free
        neg  = [r for r in rets if r < 0]
        if not neg: return float("inf")
        downside = statistics.stdev(neg)
        return (mean / downside * math.sqrt(252)) if downside > 0 else 0.0

    def calmar_ratio(self) -> float:
        closed = [r for r in self.records if r.status != "open"]
        if not closed or self._max_drawdown <= 0: return 0.0
        annual_return = sum(r.pnl for r in closed) / max(self._max_drawdown, 1e-9)
        return annual_return

    def profit_factor(self) -> float:
        closed = [r for r in self.records if r.status != "open"]
        gross_win  = sum(r.pnl for r in closed if r.pnl > 0)
        gross_loss = abs(sum(r.pnl for r in closed if r.pnl < 0))
        return gross_win / gross_loss if gross_loss > 0 else float("inf")

    def summary(self) -> dict:
        closed = [r for r in self.records if r.status != "open"]
        if not closed:
            return {"trades": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
                    "avg_pnl": 0.0, "total_pnl": 0.0, "max_drawdown": self._max_drawdown,
                    "sharpe": 0.0, "sortino": 0.0, "profit_factor": 0.0}
        wins = sum(1 for r in closed if r.status == "win")
        total_pnl = sum(r.pnl for r in closed)
        return {
            "trades":        len(closed),
            "wins":          wins,
            "losses":        len(closed) - wins,
            "win_rate":      wins / len(closed),
            "avg_pnl":       total_pnl / len(closed),
            "total_pnl":     total_pnl,
            "max_drawdown":  self._max_drawdown,
            "sharpe":        self.sharpe_ratio(),
            "sortino":       self.sortino_ratio(),
            "calmar":        self.calmar_ratio(),
            "profit_factor": self.profit_factor(),
        }

    def log_summary(self):
        s = self.summary()
        log.info("── Trade Stats ─────────────────────────────────────────────")
        log.info(f"  Trades   : {s['trades']}  (W:{s.get('wins',0)} / L:{s.get('losses',0)})")
        log.info(f"  Win rate : {s['win_rate']:.0%}")
        log.info(f"  Avg PnL  : {s['avg_pnl']:+.2f} USDT")
        log.info(f"  Total    : {s['total_pnl']:+.2f} USDT")
        log.info(f"  Max DD   : {s['max_drawdown']:.2%}")
        log.info(f"  Sharpe   : {s['sharpe']:.2f}")
        log.info(f"  Sortino  : {s['sortino']:.2f}")
        log.info(f"  Profit F : {s['profit_factor']:.2f}")
        log.info("────────────────────────────────────────────────────────────")

    def save(self, path="trade_stats.json"):
        data = {
            "summary": self.summary(),
            "records": [asdict(r) for r in self.records],
            "saved_at": datetime.now(timezone.utc).isoformat(),
        }
        with open(path, "w") as f:
            json.dump(data, f, indent=2)
        log.info(f"Trade stats saved: {path}")


# ══════════════════════════════════════════════════════════════════════════════
#  NEW v2.0 — CSV TRADE JOURNAL
# ══════════════════════════════════════════════════════════════════════════════

class TradeJournal:
    """
    Appends every signal and trade to a CSV file with 30+ columns.
    Easy to open in Excel / Google Sheets for post-trade analysis.
    """
    FIELDS = [
        "timestamp", "symbol", "direction", "confidence",
        "entry_price", "sl_price", "tp1_price", "tp2_price",
        "size", "regime", "adx", "divergence",
        "ob_imbalance", "funding_rate", "volume_spike",
        "mtf_reason", "ema_bull", "rsi", "macd_hist",
        "stoch_k", "bb_position",
        "gann_r1", "gann_s1", "gann_cross",
        "order_id", "status", "reasons_summary",
    ]

    def __init__(self, path: str = "trade_journal.csv"):
        self.path = path
        self._ensure_header()

    def _ensure_header(self):
        if not os.path.exists(self.path):
            with open(self.path, "w", newline="") as f:
                csv.DictWriter(f, fieldnames=self.FIELDS).writeheader()

    def log(self, row: dict):
        with open(self.path, "a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=self.FIELDS, extrasaction="ignore")
            writer.writerow(row)


# ══════════════════════════════════════════════════════════════════════════════
#  WEBSOCKET LIVE FEED (unchanged)
# ══════════════════════════════════════════════════════════════════════════════

class WebSocketFeed(threading.Thread):
    WS_URL_TESTNET = "wss://socket.india.delta.exchange"

    def __init__(self, symbols: list, api_key: str, api_secret: str):
        super().__init__(daemon=True, name="WSFeed")
        self.symbols    = symbols
        self.api_key    = api_key
        self.api_secret = api_secret
        self.prices: dict  = {}
        self.candles: dict = {}
        self._stop_event = threading.Event()
        self._ws         = None

    def _auth_payload(self):
        ts  = str(int(time.time()))
        msg = "GET" + ts + "/live"
        sig = hmac.new(self.api_secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
        return {"type": "auth", "payload": {"api-key": self.api_key, "signature": sig, "timestamp": ts}}

    def _subscribe_payload(self):
        channels = []
        for sym in self.symbols:
            channels.append({"name": "v2/ticker",      "symbols": [sym]})
            channels.append({"name": "candlestick_1m", "symbols": [sym]})
        return {"type": "subscribe", "payload": {"channels": channels}}

    def _on_message(self, raw):
        try:
            msg = json.loads(raw); mtype = msg.get("type", "")
            if mtype == "v2/ticker":
                sym = msg.get("symbol", ""); mp = msg.get("mark_price")
                if sym and mp: self.prices[sym] = float(mp)
            elif mtype == "candlestick_1m":
                sym = msg.get("symbol", "")
                if sym:
                    self.candles[sym] = {
                        "time": msg.get("time",0), "open": float(msg.get("open",0)),
                        "high": float(msg.get("high",0)), "low": float(msg.get("low",0)),
                        "close": float(msg.get("close",0)), "volume": float(msg.get("volume",0)),
                    }
        except Exception as e:
            log.debug(f"WS parse error: {e}")

    def run(self):
        import websocket as ws_lib
        sslopt = {"cert_reqs": ssl.CERT_REQUIRED}
        if SSL_CAFILE: sslopt["ca_certs"] = SSL_CAFILE
        else: sslopt["context"] = _make_ssl_context()
        while not self._stop_event.is_set():
            try:
                log.info("WS  Connecting …")
                self._ws = ws_lib.WebSocketApp(
                    self.WS_URL_TESTNET,
                    on_open=self._on_open,
                    on_message=lambda ws, msg: self._on_message(msg),
                    on_error=self._on_error,
                    on_close=lambda ws, c, m: log.info("WS  Closed"),
                )
                self._ws.run_forever(ping_interval=20, ping_timeout=10, sslopt=sslopt)
            except Exception as e:
                log.warning(f"WS  Error: {e}")
            if not self._stop_event.is_set():
                log.info("WS  Reconnecting in 5s …"); time.sleep(5)

    def _on_error(self, ws, error):
        log.warning(f"WS  Error: {error}")

    def _on_open(self, ws):
        log.info("WS  Connected — sending auth + subscribe")
        ws.send(json.dumps(self._auth_payload()))
        ws.send(json.dumps(self._subscribe_payload()))

    def stop(self):
        self._stop_event.set()
        if self._ws: self._ws.close()

    def get_price(self, symbol) -> Optional[float]:
        return self.prices.get(symbol)


# ══════════════════════════════════════════════════════════════════════════════
#  POSITION TRACKER (enhanced with break-even tracking)
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class PositionSnapshot:
    symbol:            str
    side:              str
    size:              float
    entry_price:       float
    mark_price:        float
    unrealised_pnl:    float
    leverage:          int
    liquidation_price: float
    timestamp:         str


class PositionTracker:
    POSITION_POLL_S = 15

    def __init__(self, client: DeltaClient):
        self.client    = client
        self.snapshots: dict = {}
        self._thread   = threading.Thread(
            target=self._poll_loop, daemon=True, name="PosTrk"
        )

    def start(self):
        self._thread.start()

    def _poll_loop(self):
        while True:
            try: self._refresh()
            except Exception as e: log.debug(f"PositionTracker error: {e}")
            time.sleep(self.POSITION_POLL_S)

    def _refresh(self):
        positions = self.client.get_positions()
        new_snaps = {}
        for p in positions:
            size = float(p.get("size", 0))
            if size == 0: continue
            sym = (p.get("product", {}).get("symbol")
                   or p.get("product_symbol") or p.get("symbol") or "?")
            snap = PositionSnapshot(
                symbol=sym,
                side={"long":"buy","short":"sell"}.get(p.get("side","?"), p.get("side","?")),
                size=size,
                entry_price=float(p.get("entry_price") or p.get("avg_price") or 0),
                mark_price=float(p.get("mark_price", 0)),
                unrealised_pnl=float(p.get("unrealised_pnl", 0)),
                leverage=int(float(p.get("leverage", 1))),
                liquidation_price=float(p.get("liquidation_price", 0)),
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
            new_snaps[sym] = snap
            prev = self.snapshots.get(sym)
            if prev:
                delta_pnl = snap.unrealised_pnl - prev.unrealised_pnl
                if abs(delta_pnl) > 0.01:
                    sign_str = "+" if delta_pnl >= 0 else ""
                    log.info(f"  [{sym}] PnL {sign_str}{delta_pnl:.2f} USDT "
                             f"(total={snap.unrealised_pnl:+.2f}) mark={snap.mark_price:.2f}")
            else:
                log.info(f"  NEW POS [{sym}] {snap.side.upper()} "
                         f"size={snap.size} entry={snap.entry_price:.2f} lev={snap.leverage}x")
        for sym in list(self.snapshots):
            if sym not in new_snaps:
                prev = self.snapshots[sym]
                log.info(f"  CLOSED [{sym}] final_pnl={prev.unrealised_pnl:+.2f}")
        self.snapshots = new_snaps

    def summary(self) -> str:
        if not self.snapshots: return "No open positions"
        lines = []
        total_pnl = 0.0
        for sym, s in self.snapshots.items():
            arrow = "▲" if s.side == "buy" else "▼"
            lines.append(f"  {arrow} {sym}  size={s.size}  entry={s.entry_price:.2f}  "
                         f"mark={s.mark_price:.2f}  pnl={s.unrealised_pnl:+.2f}  "
                         f"liq={s.liquidation_price:.2f}  {s.leverage}x")
            total_pnl += s.unrealised_pnl
        lines.append(f"  ── Total unrealised PnL: {total_pnl:+.2f} USDT")
        return "\n".join(lines)

    def total_pnl(self) -> float:
        return sum(s.unrealised_pnl for s in self.snapshots.values())


# ══════════════════════════════════════════════════════════════════════════════
#  MAIN BOT CLASS
# ══════════════════════════════════════════════════════════════════════════════

class DeltaTradingBot:
    def __init__(self):
        self.product_map: dict        = {}
        self.trade_log:   list        = []
        self._daily_trade_count: int  = 0
        self._session_start_balance: float = 0.0

        # ── Core components ───────────────────────────────────────────────────
        self.client   = DeltaClient(BASE_URL, API_KEY, API_SECRET)
        self.strategy = Strategy()
        self.risk_mgr = RiskManager()

        # ── Background threads ────────────────────────────────────────────────
        self.pos_tracker = PositionTracker(self.client)
        self.ws_feed     = WebSocketFeed(list(SYMBOLS.values()), API_KEY, API_SECRET)

        # ── Helpers ───────────────────────────────────────────────────────────
        self.trailing = TrailingStopManager(self.client, self.product_map)
        self.dedup    = SignalDeduplicator()
        self.stats    = TradeStats()
        self.sizer    = PositionSizer()
        self.mtf      = MultiTimeframeFilter(self.client)
        self.telegram = TelegramNotifier(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)
        self.discord  = DiscordNotifier(DISCORD_WEBHOOK_URL)
        self.journal  = TradeJournal()

        # ── NEW v2.0 components ───────────────────────────────────────────────
        self.correlation_guard = CorrelationGuard()
        self._funding_cache: dict = {}   # sym → (ts, rate)
        self._funding_ttl   = 60 * 30   # 30 min cache

    # ── Setup ─────────────────────────────────────────────────────────────────

    def setup(self):
        log.info("🚀  Delta Exchange Bot v2.0 starting …")
        log.info(f"    Base URL : {BASE_URL}")
        log.info(f"    Symbols  : {list(SYMBOLS.values())}")
        if not self.validate_api_keys():
            raise SystemExit("❌  API key validation failed.")
        self._load_product_ids()
        self._set_leverage()
        log.info("Starting position tracker …")
        self.pos_tracker.start()
        log.info("Starting WebSocket feed …")
        self.ws_feed.start()
        time.sleep(2)
        self.trailing.product_map = self.product_map
        self._session_start_balance = self.get_balance()
        mode = "TESTNET" if "testnet" in BASE_URL.lower() else "LIVE"
        self.telegram.startup(mode, list(SYMBOLS.values()))
        log.info("─" * 60)
        log.info("  ✅  Bot v2.0 ready. Entering main loop …")
        log.info("─" * 60)

    def validate_api_keys(self) -> bool:
        log.info("─" * 60)
        log.info("🔑  Validating API keys …")
        if API_KEY in ("YOUR_TESTNET_API_KEY", "", None):
            log.error("  API_KEY is placeholder."); return False
        if API_SECRET in ("YOUR_TESTNET_API_SECRET", "", None):
            log.error("  API_SECRET is placeholder."); return False
        log.info(f"  api-key: {API_KEY[:6]}{'*'*(len(API_KEY)-6)}")
        try:
            user = self.client.get_user()
            if not user:
                log.error("  /v2/profile returned empty."); return False
            uid   = user.get("id","N/A"); name = user.get("name", user.get("full_name","N/A"))
            email = user.get("email","N/A"); kyc = user.get("kyc_status","N/A")
            mode  = "TESTNET" if "testnet" in BASE_URL.lower() else "LIVE"
            log.info(f"  ✅  Auth OK — {name} ({email}) | ID={uid} | KYC={kyc} | {mode}")
        except requests.HTTPError as e:
            status = e.response.status_code if e.response else "?"
            log.error(f"  ❌  /v2/profile HTTP {status}: {e}")
            return False
        try:
            wallets = self.client.get_wallet()
            for w in wallets[:5]:
                sym_name = w.get("asset_symbol") or w.get("asset",{}).get("symbol","?")
                avail = float(w.get("available_balance",0)); total = float(w.get("balance",avail))
                if total > 0:
                    log.info(f"      {sym_name:<8} avail={avail:.4f}  total={total:.4f}")
        except Exception as e:
            log.error(f"  ❌  Wallet check failed: {e}"); return False
        log.info("─" * 60)
        return True

    def _load_product_ids(self):
        products = self.client.get_products()
        wanted   = set(SYMBOLS.values())
        for p in products:
            sym = p.get("symbol","")
            if sym in wanted:
                self.product_map[sym] = p["id"]
                log.info(f"  Product: {sym} → id={p['id']}")
        missing = wanted - set(self.product_map.keys())
        if missing:
            log.warning(f"  Symbols NOT found: {sorted(missing)}")

    def _set_leverage(self):
        for asset, sym in SYMBOLS.items():
            pid = self.product_map.get(sym)
            if not pid: continue
            cfg = TRADE_CONFIG.get(asset, TRADE_CONFIG["BTC"])
            try:
                self.client.set_leverage(pid, cfg["leverage"])
                log.info(f"  Leverage: {sym} → {cfg['leverage']}×")
            except Exception as e:
                log.warning(f"  Leverage set failed {sym}: {e}")

    # ── Data helpers ──────────────────────────────────────────────────────────

    def fetch_ohlcv(self, symbol: str) -> list:
        end   = int(time.time())
        start = end - CANDLE_LOOKBACK * self._res_seconds()
        candles = self.client.get_ohlcv(symbol, CANDLE_INTERVAL, start, end)
        result = []
        for c in candles:
            result.append({
                "time":   c.get("time", c.get("t",0)),
                "open":   float(c.get("open",  c.get("o",0))),
                "high":   float(c.get("high",  c.get("h",0))),
                "low":    float(c.get("low",   c.get("l",0))),
                "close":  float(c.get("close", c.get("c",0))),
                "volume": float(c.get("volume",c.get("v",0))),
            })
        live_px = self.ws_feed.get_price(symbol) if hasattr(self, "ws_feed") else None
        if result and live_px and live_px > 0:
            result[-1]["close"] = live_px
            if live_px > result[-1]["high"]: result[-1]["high"] = live_px
            elif live_px < result[-1]["low"]: result[-1]["low"] = live_px
        return result

    def _res_seconds(self) -> int:
        return {"1m":60,"3m":180,"5m":300,"15m":900,"30m":1800,"1h":3600,"4h":14400}.get(
            CANDLE_INTERVAL, 300)

    def get_balance(self) -> float:
        try:
            for w in self.client.get_wallet():
                sym_name = w.get("asset_symbol") or w.get("asset",{}).get("symbol","")
                if sym_name in ("USDT","USD","USDC"):
                    return float(w.get("available_balance",0))
            return 0.0
        except Exception as e:
            log.error(f"get_balance failed: {e}"); return 0.0

    def count_open_positions(self) -> int:
        try:
            return sum(1 for p in self.client.get_positions() if float(p.get("size",0)) != 0)
        except Exception:
            return 0

    # ── NEW v2.0 — Fetch funding rate (cached) ────────────────────────────────
    def get_funding_rate(self, symbol: str) -> Optional[float]:
        now    = time.time()
        cached = self._funding_cache.get(symbol)
        if cached and (now - cached[0]) < self._funding_ttl:
            return cached[1]
        rate = self.client.get_funding_rate(symbol)
        self._funding_cache[symbol] = (now, rate)
        return rate

    # ── NEW v2.0 — Order book imbalance ──────────────────────────────────────
    def get_ob_imbalance(self, symbol: str) -> float:
        """Returns bid_volume / ask_volume from top 10 levels."""
        try:
            ob = self.client.get_orderbook(symbol)
            result = ob.get("result", ob)
            bids = result.get("buy", [])[:10]
            asks = result.get("sell", [])[:10]
            bid_vol = sum(float(b[1]) for b in bids if len(b) >= 2)
            ask_vol = sum(float(a[1]) for a in asks if len(a) >= 2)
            return bid_vol / ask_vol if ask_vol > 0 else 1.0
        except Exception as e:
            log.debug(f"OB imbalance fetch failed {symbol}: {e}")
            return 1.0

    # ── Signal execution ──────────────────────────────────────────────────────

    def execute_signal(self, asset: str, signal: Signal):
        if signal.direction == "NEUTRAL":
            return
        sym = SYMBOLS[asset]
        pid = self.product_map.get(sym)
        if not pid:
            log.warning(f"No product_id for {sym}"); return

        cfg     = TRADE_CONFIG[asset]
        balance = self.get_balance()
        n_open  = self.count_open_positions()

        # ── Risk check ────────────────────────────────────────────────────────
        ok, msg = self.risk_mgr.can_trade(balance, n_open)
        if not ok:
            log.warning(f"Risk check blocked {sym}: {msg}"); return

        # ── Session filter ────────────────────────────────────────────────────
        session_ok, session_msg = SessionFilter.is_active()
        if not session_ok:
            log.info(f"  Session filter: {session_msg}"); return

        # ── Deduplication ─────────────────────────────────────────────────────
        open_syms = set(self.pos_tracker.snapshots.keys())
        tradeable, reason = self.dedup.should_trade(sym, signal, open_syms)
        if not tradeable:
            log.info(f"  Dedup skipped {sym}: {reason}"); return

        # ── Correlation guard ─────────────────────────────────────────────────
        corr_ok, corr_msg = self.correlation_guard.is_allowed(sym, open_syms)
        if not corr_ok:
            log.info(f"  Correlation guard: {corr_msg}"); return

        # ── Funding rate hard block ───────────────────────────────────────────
        if signal.funding_rate is not None:
            if signal.direction == "BUY" and signal.funding_rate > MAX_FUNDING_FOR_LONG * 2:
                log.info(f"  Funding rate {signal.funding_rate:.4%} too high for LONG — skip"); return
            if signal.direction == "SELL" and signal.funding_rate < MAX_FUNDING_FOR_SHORT * 2:
                log.info(f"  Funding rate {signal.funding_rate:.4%} too negative for SHORT — skip"); return

        side = "buy" if signal.direction == "BUY" else "sell"

        # ── ATR-based SL/TP ───────────────────────────────────────────────────
        atr_val = signal.atr
        if atr_val > 0 and "atr_sl_mult" in cfg:
            sl_dist  = atr_val * cfg["atr_sl_mult"]
            tp2_dist = atr_val * cfg["atr_tp_mult"]
            sl_price = signal.price - sl_dist if side == "buy" else signal.price + sl_dist
            tp2_price = signal.price + tp2_dist if side == "buy" else signal.price - tp2_dist
            tp1_price = signal.price + tp2_dist * cfg.get("tp1_pct", 0.5) if side == "buy" \
                        else signal.price - tp2_dist * cfg.get("tp1_pct", 0.5)
        else:
            sl_dist   = signal.price * cfg["stop_pct"]
            tp2_dist  = signal.price * cfg["tp_pct"]
            sl_price  = signal.price - sl_dist if side == "buy" else signal.price + sl_dist
            tp2_price = signal.price + tp2_dist if side == "buy" else signal.price - tp2_dist
            tp1_price = signal.price + tp2_dist * 0.5 if side == "buy" \
                        else signal.price - tp2_dist * 0.5

        sl_price  = round(sl_price, 6)
        tp1_price = round(tp1_price, 6)
        tp2_price = round(tp2_price, 6)

        # ── MTF confirmation ──────────────────────────────────────────────────
        mtf_ok, mtf_mult, mtf_reason = self.mtf.approve(sym, signal.direction)
        log.info(f"  MTF: {mtf_reason}")
        if not mtf_ok:
            log.info(f"  → MTF blocked {signal.direction} on {sym}"); return
        adj_conf = signal.confidence * mtf_mult
        if adj_conf < Strategy.MIN_CONFIDENCE:
            log.info(f"  → MTF-adjusted conf {adj_conf:.0%} below threshold"); return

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
        # Apply regime size multiplier
        dyn_size    = PositionSizer.regime_adjusted(dyn_size, signal.regime)
        trade_size  = round(min(max(dyn_size, cfg["size"]), cfg["size"] * 3), 6)

        log.info(
            f"  → Executing {side.upper()} {sym}  "
            f"size={trade_size}  conf={adj_conf:.0%}  "
            f"SL={sl_price:.2f}  TP1={tp1_price:.2f}  TP2={tp2_price:.2f}  "
            f"regime={signal.regime}  ADX={signal.adx:.1f}"
            + (f"  div={signal.divergence}" if signal.divergence != "NONE" else "")
        )

        try:
            resp = self.client.place_order_with_sl_tp(
                product_id=pid, side=side, size=trade_size,
                sl_price=sl_price, tp_price=tp2_price,
            )
            order = resp.get("result", {})
            log.info(f"  ✅  Order: id={order.get('id')}  state={order.get('state')}")

            self.trailing.register(
                symbol=sym, side=side, entry_price=signal.price,
                trail_pct=TRAILING_STOP_PCT, activate_pct=TRAILING_ACTIVATE_PCT,
                tp1_price=tp1_price, tp2_price=tp2_price,
            )
            self.dedup.record_trade(sym)
            self.risk_mgr.record_trade()
            self.stats.open_trade(
                sym, side, signal.price, trade_size,
                regime=signal.regime, confidence=adj_conf,
                divergence=signal.divergence, funding_rate=signal.funding_rate,
            )
            self._daily_trade_count += 1
            self.stats.update_drawdown(balance)

            # ── Journal entry ─────────────────────────────────────────────────
            gann_lvls = GannCosmogram.square_of_nine_levels(signal.price)
            gann_cross = GannCosmogram.cardinal_cross(signal.price)
            self.journal.log({
                "timestamp":    datetime.now(timezone.utc).isoformat(),
                "symbol":       sym, "direction": side,
                "confidence":   round(adj_conf, 3),
                "entry_price":  signal.price, "sl_price": sl_price,
                "tp1_price":    tp1_price, "tp2_price": tp2_price,
                "size":         trade_size, "regime": signal.regime,
                "adx":          round(signal.adx, 2),
                "divergence":   signal.divergence,
                "ob_imbalance": round(signal.ob_imbalance, 3),
                "funding_rate": round(signal.funding_rate or 0, 6),
                "volume_spike": signal.volume_spike,
                "mtf_reason":   mtf_reason,
                "gann_r1":      gann_lvls.get("R1"), "gann_s1": gann_lvls.get("S1"),
                "gann_cross":   gann_cross.get("position"),
                "order_id":     order.get("id"), "status": "open",
                "reasons_summary": " | ".join(signal.reasons[:5]),
            })

            self.telegram.trade_opened(
                sym, side, trade_size, signal.price,
                sl_price, tp1_price, tp2_price,
                adj_conf, signal.regime, signal.divergence,
            )
            self.discord.trade_opened(
                sym, side, signal.price, sl_price, tp1_price, tp2_price,
                adj_conf, signal.regime,
            )

        except Exception as e:
            log.error(f"  Order failed {sym}: {e}")
            self.telegram.error(f"Order failed {sym}: {e}")

    # ── Main loop ─────────────────────────────────────────────────────────────

    def tick(self):
        log.info("─" * 60)
        now_str  = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        balance  = self.get_balance()
        n_open   = self.count_open_positions()
        total_pnl = self.pos_tracker.total_pnl()
        stats_s  = self.stats.summary()
        self.stats.update_drawdown(balance)

        log.info(
            f"Tick  {now_str} UTC  |  "
            f"Balance: {balance:.2f} USDT  |  Open: {n_open}  |  "
            f"uPnL: {total_pnl:+.2f}  |  "
            f"Sharpe: {stats_s['sharpe']:.2f}  PF: {stats_s['profit_factor']:.2f}"
        )
        if n_open:
            log.info("Positions:\n" + self.pos_tracker.summary())

        # ── Trailing stop + partial TP check ─────────────────────────────────
        for sym, snap in list(self.pos_tracker.snapshots.items()):
            result = self.trailing.update(sym, snap.mark_price, snap.size)
            if result == "CLOSE":
                pnl = snap.unrealised_pnl
                self.stats.close_trade(sym, snap.mark_price, pnl, "TRAIL")
                self.telegram.trade_closed(sym, pnl, "Trailing stop")
                self.risk_mgr.record_loss(max(-pnl, 0))
            elif result == "PARTIAL_TP1":
                partial_pnl = snap.unrealised_pnl * 0.5
                self.telegram.partial_tp(sym, partial_pnl, 1)

        # ── Strategy analysis ─────────────────────────────────────────────────
        scored: list = []
        for asset, sym in SYMBOLS.items():
            if sym not in self.product_map:
                continue
            try:
                candles = self.fetch_ohlcv(sym)
                if not candles:
                    continue
                # Fetch enrichment data
                funding_rate = self.get_funding_rate(sym)
                ob_imbalance = self.get_ob_imbalance(sym)
                signal = self.strategy.analyse(
                    candles, sym,
                    funding_rate=funding_rate,
                    ob_imbalance=ob_imbalance,
                )
                price     = candles[-1]["close"]
                ws_px     = self.ws_feed.get_price(sym)
                px_str    = f"{price:.2f}" + (
                    f" (WS:{ws_px:.2f})" if ws_px and abs(ws_px - price) > 0.01 else "")
                gann_lvls = GannCosmogram.square_of_nine_levels(price)
                cross     = GannCosmogram.cardinal_cross(price)

                log.info(f"\n── {sym} ──────────────────")
                log.info(f"  Price   : {px_str}")
                log.info(f"  Signal  : {signal.direction}  conf={signal.confidence:.0%}  "
                         f"regime={signal.regime}  ADX={signal.adx:.1f}")
                log.info(f"  Funding : {funding_rate:.4%}" if funding_rate else "  Funding: N/A")
                log.info(f"  OB Ratio: {ob_imbalance:.2f}  "
                         f"VolSpike: {'YES' if signal.volume_spike else 'no'}")
                if signal.divergence != "NONE":
                    log.info(f"  Diverg  : *** {signal.divergence} ***")
                log.info(
                    f"  Gann    : R1={gann_lvls['R1']}  S1={gann_lvls['S1']}  "
                    f"Cross={cross['position']}  {cross['angle']:.1f}°"
                )
                for r in signal.reasons:
                    log.info(f"    • {r}")

                if (signal.direction != "NEUTRAL"
                        and signal.confidence >= Strategy.MIN_CONFIDENCE):
                    scored.append((signal.confidence, asset, sym, signal))
                else:
                    log.info(
                        f"  → {signal.direction}  conf={signal.confidence:.0%} "
                        f"(need ≥{Strategy.MIN_CONFIDENCE:.0%}) — skip"
                    )
            except Exception as e:
                log.error(f"  Error scanning {sym}: {e}", exc_info=True)
                self.telegram.error(f"Scan error {sym}: {e}")

        # ── Phase 2: rank and execute best signals ────────────────────────────
        scored.sort(key=lambda x: x[0], reverse=True)
        slots_used      = self.count_open_positions()
        available_slots = MAX_OPEN_POSITIONS - slots_used

        if scored:
            log.info(f"\n── Trade selection: {len(scored)} signal(s) above threshold, "
                     f"{available_slots} slot(s) available ──")
            for conf, asset, sym, signal in scored:
                log.info(f"  {sym:<12} {signal.direction}  conf={conf:.0%}  "
                         f"regime={signal.regime}  "
                         + (f"div={signal.divergence}" if signal.divergence != "NONE" else ""))

        trades_placed = 0
        for conf, asset, sym, signal in scored:
            if trades_placed >= available_slots:
                log.info(f"  → Slots full ({slots_used+trades_placed}/{MAX_OPEN_POSITIONS}) — {sym} skipped")
                break
            self.execute_signal(asset, signal)
            trades_placed += 1

    def run(self):
        self.setup()
        log.info(f"\n▶  Bot v2.0 running — polling every {POLL_INTERVAL_S}s\n")
        last_daily_summary = datetime.now(timezone.utc).date()
        while True:
            try:
                self.tick()
                today = datetime.now(timezone.utc).date()
                if today != last_daily_summary:
                    s       = self.stats.summary()
                    balance = self.get_balance()
                    daily_pnl = balance - self._session_start_balance
                    self.stats.log_summary()
                    self.telegram.daily_summary(
                        balance, daily_pnl, s["trades"],
                        s["win_rate"], s["sharpe"],
                    )
                    self._session_start_balance = balance
                    self._daily_trade_count     = 0
                    last_daily_summary          = today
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


# ══════════════════════════════════════════════════════════════════════════════
#  ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════

def parse_args():
    import argparse
    p = argparse.ArgumentParser(
        description="Delta Exchange Trading Bot v2.0",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python delta_trading_bot2_0.py                      # live trading (testnet)
  python delta_trading_bot2_0.py --dry-run            # signals only, no orders
  python delta_trading_bot2_0.py --once               # one tick then exit
  python delta_trading_bot2_0.py --symbols BTCUSD     # BTC only
  python delta_trading_bot2_0.py --interval 15m       # use 15m candles
  python delta_trading_bot2_0.py --confidence 0.65    # stricter threshold
  python delta_trading_bot2_0.py --regime trending    # only trade trending markets
""",
    )
    p.add_argument("--dry-run",    action="store_true")
    p.add_argument("--once",       action="store_true")
    p.add_argument("--symbols",    nargs="+", default=None, metavar="SYM")
    p.add_argument("--interval",   default=None,
                   choices=["1m","3m","5m","15m","30m","1h","4h"])
    p.add_argument("--confidence", type=float, default=None)
    p.add_argument("--no-mtf",     action="store_true")
    p.add_argument("--no-telegram",action="store_true")
    p.add_argument("--no-discord", action="store_true")
    p.add_argument("--regime",     default=None,
                   choices=["trending","ranging","volatile"],
                   help="Only trade when market is in this regime")
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()

    if args.interval:
        CANDLE_INTERVAL = args.interval
        log.info(f"CLI: CANDLE_INTERVAL={CANDLE_INTERVAL}")

    if args.confidence is not None:
        Strategy.MIN_CONFIDENCE = args.confidence
        log.info(f"CLI: MIN_CONFIDENCE={Strategy.MIN_CONFIDENCE:.0%}")

    if args.symbols:
        SYMBOLS.clear()
        for sym in args.symbols:
            asset = sym.replace("USDT","").replace("USD","")
            SYMBOLS[asset] = sym
            if asset not in TRADE_CONFIG:
                TRADE_CONFIG[asset] = TRADE_CONFIG["BTC"].copy()
        log.info(f"CLI: SYMBOLS={SYMBOLS}")

    bot = DeltaTradingBot()

    if args.dry_run:
        log.info("=" * 60)
        log.info("  DRY-RUN MODE: signals analysed, NO orders placed")
        log.info("=" * 60)

        def _dry_order(product_id, side, size, sl_price, tp_price):
            log.info(
                f"  [DRY-RUN] Would {side.upper()} size={size} "
                f"SL={sl_price:.2f}  TP={tp_price:.2f}"
            )
            return {"result": {"id": "DRY-RUN", "state": "simulated"}}

        bot.client.place_order_with_sl_tp = _dry_order

    if args.no_mtf:
        MTF_MODE = "off"
        log.info("CLI: MTF_MODE=off")

    if args.no_telegram:
        bot.telegram.enabled = False
        log.info("CLI: Telegram suppressed")

    if args.no_discord:
        bot.discord.enabled = False
        log.info("CLI: Discord suppressed")

    if args.regime:
        # Patch execute_signal to filter by regime
        orig_execute = bot.execute_signal
        target_regime = args.regime.upper()
        def _regime_gated(asset, signal):
            if signal.regime.upper() != target_regime:
                log.info(f"  Regime filter: {signal.regime} ≠ {target_regime} — skip {SYMBOLS[asset]}")
                return
            orig_execute(asset, signal)
        bot.execute_signal = _regime_gated
        log.info(f"CLI: Only trading in {target_regime} regime")

    if args.once:
        bot.setup()
        bot.tick()
        bot.stats.log_summary()
    else:
        bot.run()
