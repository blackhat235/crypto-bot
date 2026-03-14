"""
backtest.py — Strategy Backtester for Delta Exchange Bot
─────────────────────────────────────────────────────────
Fetches historical OHLCV candles from Delta testnet REST API and
runs the same Strategy logic used by the live bot across the full
history, simulating bracket orders (fixed SL/TP).

Usage:
    python backtest.py                          # BTC + ETH, last 7 days, 5m
    python backtest.py --symbol BTCUSDT --days 30 --interval 15m
    python backtest.py --symbol ETHUSDT --days 14 --plot

Output:
    • Console trade-by-trade log + summary table
    • backtest_results_<symbol>.json
    • (optional) equity curve chart via matplotlib
"""

import argparse
import json
import math
import time
import hashlib
import hmac
from datetime import datetime, timezone, timedelta
from dataclasses import dataclass, field
from typing import Optional

import requests
import numpy as np

# ── re-use indicator + strategy code from the main bot ────────────────────────
# We import selectively so this file is self-contained if needed.
try:
    from delta_trading_bot import (
        Indicators, GannCosmogram, Strategy, Signal,
        TRADE_CONFIG, SYMBOLS,
    )
    _imported = True
except ImportError:
    _imported = False

# ─── CONFIG ───────────────────────────────────────────────────────────────────

BASE_URL    = "https://cdn-ind.testnet.deltaex.org"
COMMISSION  = 0.0005   # 0.05% taker fee per side
SLIPPAGE    = 0.0002   # 0.02% estimated slippage per entry/exit
INITIAL_BAL = 10_000   # USDT

# ─── REST FETCH ───────────────────────────────────────────────────────────────

def fetch_candles(symbol: str, resolution: str, days: int) -> list[dict]:
    end   = int(time.time())
    start = end - days * 86400
    url   = f"{BASE_URL}/v2/history/candles"
    all_candles = []
    page_start  = start
    page_size   = 500   # Delta max per request

    res_map = {
        "1m": 60, "3m": 180, "5m": 300, "15m": 900,
        "30m": 1800, "1h": 3600, "4h": 14400,
    }
    step = res_map.get(resolution, 300) * page_size

    while page_start < end:
        page_end = min(page_start + step, end)
        try:
            resp = requests.get(url, params={
                "symbol": symbol, "resolution": resolution,
                "start": page_start, "end": page_end,
            }, timeout=15)
            resp.raise_for_status()
            data = resp.json().get("result", [])
            if not data:
                break
            for c in data:
                all_candles.append({
                    "time":   c.get("time",   c.get("t", 0)),
                    "open":   float(c.get("open",   c.get("o", 0))),
                    "high":   float(c.get("high",   c.get("h", 0))),
                    "low":    float(c.get("low",    c.get("l", 0))),
                    "close":  float(c.get("close",  c.get("c", 0))),
                    "volume": float(c.get("volume", c.get("v", 0))),
                })
            page_start = page_end + 1
        except Exception as e:
            print(f"  Fetch error ({page_start}–{page_end}): {e}")
            break

    # Deduplicate and sort by time
    seen   = set()
    unique = []
    for c in sorted(all_candles, key=lambda x: x["time"]):
        if c["time"] not in seen:
            seen.add(c["time"])
            unique.append(c)
    return unique


# ─── TRADE MODEL ──────────────────────────────────────────────────────────────

@dataclass
class BacktestTrade:
    idx:          int
    symbol:       str
    side:         str         # "buy" | "sell"
    entry_time:   str
    entry_price:  float
    size:         float
    sl_price:     float
    tp_price:     float
    exit_time:    str  = ""
    exit_price:   float = 0.0
    exit_reason:  str  = ""   # "TP" | "SL" | "END"
    pnl_raw:      float = 0.0
    pnl_net:      float = 0.0  # after commission + slippage
    status:       str  = "open"


# ─── BACKTESTER ───────────────────────────────────────────────────────────────

class Backtester:
    WARMUP = 60   # candles needed before first signal

    def __init__(self, symbol: str, candles: list[dict],
                 stop_pct: float, tp_pct: float, size: float,
                 min_confidence: float = 0.55):
        self.symbol         = symbol
        self.candles        = candles
        self.stop_pct       = stop_pct
        self.tp_pct         = tp_pct
        self.size           = size
        self.min_confidence = min_confidence
        self.strategy       = Strategy()
        self.trades: list[BacktestTrade] = []
        self.equity: list[float] = [INITIAL_BAL]
        self.balance = INITIAL_BAL
        self._open_trade: Optional[BacktestTrade] = None
        self._last_trade_idx = -999   # for cooldown

    def _cost(self, price: float) -> float:
        """Commission + slippage for one side of a trade."""
        return price * self.size * (COMMISSION + SLIPPAGE)

    def run(self) -> dict:
        print(f"\n  Running backtest: {self.symbol}  "
              f"{len(self.candles)} candles  "
              f"SL={self.stop_pct:.1%}  TP={self.tp_pct:.1%}")

        for i in range(self.WARMUP, len(self.candles)):
            candle  = self.candles[i]
            window  = self.candles[max(0, i - 200):i + 1]

            # ── Check if open trade hit SL or TP ──────────────────────────────
            if self._open_trade:
                t     = self._open_trade
                high  = candle["high"]
                low   = candle["low"]
                close = candle["close"]
                ts    = datetime.fromtimestamp(candle["time"], tz=timezone.utc).isoformat()

                if t.side == "buy":
                    if low <= t.sl_price:
                        self._close_trade(t, t.sl_price, "SL", ts)
                    elif high >= t.tp_price:
                        self._close_trade(t, t.tp_price, "TP", ts)
                else:  # sell / short
                    if high >= t.sl_price:
                        self._close_trade(t, t.sl_price, "SL", ts)
                    elif low <= t.tp_price:
                        self._close_trade(t, t.tp_price, "TP", ts)

            # ── Generate signal ───────────────────────────────────────────────
            if not self._open_trade and (i - self._last_trade_idx) > 10:
                signal = self.strategy.analyse(window, self.symbol)
                if signal.confidence >= self.min_confidence and \
                   signal.direction != "NEUTRAL":
                    self._open_new_trade(i, candle, signal)

            self.equity.append(self.balance)

        # Close any still-open trade at end of data
        if self._open_trade:
            last   = self.candles[-1]
            ts_end = datetime.fromtimestamp(last["time"], tz=timezone.utc).isoformat()
            self._close_trade(self._open_trade, last["close"], "END", ts_end)

        return self._summary()

    def _open_new_trade(self, idx: int, candle: dict, signal: Signal):
        side  = "buy" if signal.direction == "BUY" else "sell"
        price = candle["close"]
        if side == "buy":
            sl = price * (1 - self.stop_pct)
            tp = price * (1 + self.tp_pct)
        else:
            sl = price * (1 + self.stop_pct)
            tp = price * (1 - self.tp_pct)

        ts = datetime.fromtimestamp(candle["time"], tz=timezone.utc).isoformat()
        t  = BacktestTrade(
            idx=idx, symbol=self.symbol, side=side,
            entry_time=ts, entry_price=price, size=self.size,
            sl_price=round(sl, 2), tp_price=round(tp, 2),
        )
        # Deduct entry cost
        entry_cost      = self._cost(price)
        self.balance   -= entry_cost
        self._open_trade    = t
        self._last_trade_idx = idx
        self.trades.append(t)

    def _close_trade(self, t: BacktestTrade, exit_price: float,
                     reason: str, ts: str):
        t.exit_price  = exit_price
        t.exit_time   = ts
        t.exit_reason = reason

        if t.side == "buy":
            t.pnl_raw = (exit_price - t.entry_price) * t.size
        else:
            t.pnl_raw = (t.entry_price - exit_price) * t.size

        exit_cost = self._cost(exit_price)
        t.pnl_net = t.pnl_raw - exit_cost - self._cost(t.entry_price)
        t.status  = "win" if t.pnl_net > 0 else "loss"

        self.balance       += t.pnl_net
        self._open_trade    = None

        arrow = "✅" if t.status == "win" else "❌"
        print(f"    {arrow}  #{t.idx:4d}  {t.side.upper():<5}  "
              f"entry={t.entry_price:>10.2f}  exit={exit_price:>10.2f}  "
              f"reason={reason:<4}  pnl={t.pnl_net:>+8.2f} USDT  "
              f"bal={self.balance:>10.2f}")

    def _summary(self) -> dict:
        closed = [t for t in self.trades if t.status != "open"]
        if not closed:
            print("  No closed trades.")
            return {}

        wins       = [t for t in closed if t.status == "win"]
        losses     = [t for t in closed if t.status == "loss"]
        total_pnl  = sum(t.pnl_net for t in closed)
        win_pnl    = sum(t.pnl_net for t in wins)
        loss_pnl   = sum(t.pnl_net for t in losses)
        avg_win    = win_pnl  / len(wins)   if wins   else 0
        avg_loss   = loss_pnl / len(losses) if losses else 0
        profit_factor = abs(win_pnl / loss_pnl) if loss_pnl != 0 else float("inf")

        # Max drawdown from equity curve
        peak = INITIAL_BAL
        max_dd = 0.0
        for eq in self.equity:
            if eq > peak:
                peak = eq
            dd = (peak - eq) / peak if peak > 0 else 0
            if dd > max_dd:
                max_dd = dd

        sharpe = self._sharpe()

        s = {
            "symbol":         self.symbol,
            "candles":        len(self.candles),
            "trades":         len(closed),
            "wins":           len(wins),
            "losses":         len(losses),
            "win_rate":       len(wins) / len(closed),
            "total_pnl":      round(total_pnl, 2),
            "total_return":   round((self.balance - INITIAL_BAL) / INITIAL_BAL, 4),
            "final_balance":  round(self.balance, 2),
            "avg_win":        round(avg_win, 2),
            "avg_loss":       round(avg_loss, 2),
            "profit_factor":  round(profit_factor, 2),
            "max_drawdown":   round(max_dd, 4),
            "sharpe_ratio":   round(sharpe, 2),
            "trades_detail":  [vars(t) for t in closed],
        }

        print(f"\n{'═'*64}")
        print(f"  BACKTEST RESULTS — {self.symbol}")
        print(f"{'═'*64}")
        print(f"  Candles analysed : {s['candles']}")
        print(f"  Total trades     : {s['trades']}  (W:{s['wins']} / L:{s['losses']})")
        print(f"  Win rate         : {s['win_rate']:.1%}")
        print(f"  Total PnL        : {s['total_pnl']:+.2f} USDT  ({s['total_return']:+.2%})")
        print(f"  Final balance    : ${s['final_balance']:,.2f}  (started ${INITIAL_BAL:,.0f})")
        print(f"  Avg win          : {s['avg_win']:+.2f} USDT")
        print(f"  Avg loss         : {s['avg_loss']:+.2f} USDT")
        print(f"  Profit factor    : {s['profit_factor']:.2f}")
        print(f"  Max drawdown     : {s['max_drawdown']:.2%}")
        print(f"  Sharpe ratio     : {s['sharpe_ratio']:.2f}")
        print(f"{'═'*64}\n")
        return s

    def _sharpe(self, rfr: float = 0.0) -> float:
        """Annualised Sharpe ratio from equity curve returns."""
        eq = np.array(self.equity, dtype=float)
        if len(eq) < 2:
            return 0.0
        rets = np.diff(eq) / eq[:-1]
        rets = rets[np.isfinite(rets)]
        if rets.std() == 0:
            return 0.0
        return float((rets.mean() - rfr) / rets.std() * math.sqrt(len(rets)))

    def plot(self):
        try:
            import matplotlib.pyplot as plt
            import matplotlib.dates as mdates
        except ImportError:
            print("  matplotlib not installed — skip plot.  pip install matplotlib")
            return

        timestamps = [
            datetime.fromtimestamp(c["time"], tz=timezone.utc)
            for c in self.candles[:len(self.equity)]
        ]

        fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(14, 8), sharex=True,
                                        gridspec_kw={"height_ratios": [2, 1]})
        fig.suptitle(f"Backtest — {self.symbol}", fontsize=14)

        # Price chart
        closes = [c["close"] for c in self.candles]
        ax1.plot(timestamps[:len(closes)], closes, linewidth=0.8,
                 color="#4f46e5", label="Price")
        ax1.set_ylabel("Price (USDT)")

        # Trade markers
        for t in self.trades:
            if t.status == "open":
                continue
            entry_dt = datetime.fromisoformat(t.entry_time)
            exit_dt  = datetime.fromisoformat(t.exit_time)
            color    = "#22c55e" if t.status == "win" else "#ef4444"
            marker   = "^" if t.side == "buy" else "v"
            ax1.scatter(entry_dt, t.entry_price, color=color, marker=marker,
                        s=60, zorder=5)
            ax1.scatter(exit_dt, t.exit_price, color=color, marker="x",
                        s=40, zorder=5)

        ax1.legend(fontsize=9)
        ax1.grid(alpha=0.2)

        # Equity curve
        ax2.plot(timestamps[:len(self.equity)], self.equity,
                 linewidth=1.2, color="#f59e0b", label="Equity")
        ax2.axhline(INITIAL_BAL, color="#888", linestyle="--",
                    linewidth=0.7, label=f"Start ${INITIAL_BAL:,.0f}")
        ax2.fill_between(timestamps[:len(self.equity)], INITIAL_BAL,
                         self.equity, alpha=0.15,
                         color="#22c55e" if self.balance >= INITIAL_BAL else "#ef4444")
        ax2.set_ylabel("Equity (USDT)")
        ax2.set_xlabel("Time")
        ax2.legend(fontsize=9)
        ax2.grid(alpha=0.2)

        ax2.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d"))
        plt.tight_layout()
        fname = f"backtest_{self.symbol}.png"
        plt.savefig(fname, dpi=150)
        print(f"  Chart saved: {fname}")
        plt.show()


# ─── ENTRY POINT ──────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Delta Exchange Strategy Backtester")
    parser.add_argument("--symbol",     default=None,
                        help="e.g. BTCUSDT  (default: both BTC + ETH)")
    parser.add_argument("--days",       type=int, default=7,
                        help="Historical days to fetch (default: 7)")
    parser.add_argument("--interval",   default="5m",
                        choices=["1m","3m","5m","15m","30m","1h","4h"],
                        help="Candle interval (default: 5m)")
    parser.add_argument("--confidence", type=float, default=0.55,
                        help="Min signal confidence (default: 0.55)")
    parser.add_argument("--plot",       action="store_true",
                        help="Show equity curve chart (requires matplotlib)")
    args = parser.parse_args()

    if not _imported:
        print("ERROR: Could not import from delta_trading_bot.py")
        print("Make sure backtest.py is in the same folder as delta_trading_bot.py")
        return

    symbols_to_test = (
        {args.symbol: args.symbol}
        if args.symbol
        else SYMBOLS   # {"BTC": "BTCUSDT", "ETH": "ETHUSDT"}
    )

    all_results = {}
    for asset, sym in symbols_to_test.items():
        cfg = TRADE_CONFIG.get(asset, TRADE_CONFIG.get("BTC"))

        print(f"\n{'─'*64}")
        print(f"  Fetching {sym}  interval={args.interval}  days={args.days}")
        candles = fetch_candles(sym, args.interval, args.days)
        if len(candles) < 100:
            print(f"  Not enough candles ({len(candles)}) — skipping {sym}")
            continue
        print(f"  Fetched {len(candles)} candles  "
              f"({datetime.fromtimestamp(candles[0]['time'],tz=timezone.utc).strftime('%Y-%m-%d')} "
              f"→ {datetime.fromtimestamp(candles[-1]['time'],tz=timezone.utc).strftime('%Y-%m-%d')})")

        bt = Backtester(
            symbol=sym,
            candles=candles,
            stop_pct=cfg["stop_pct"],
            tp_pct=cfg["tp_pct"],
            size=cfg["size"],
            min_confidence=args.confidence,
        )
        results = bt.run()
        all_results[sym] = results

        if args.plot:
            bt.plot()

        # Save per-symbol JSON
        fname = f"backtest_results_{sym}.json"
        with open(fname, "w") as f:
            json.dump(results, f, indent=2, default=str)
        print(f"  Results saved: {fname}")

    # Combined summary
    if len(all_results) > 1:
        print(f"\n{'═'*64}")
        print("  COMBINED SUMMARY")
        print(f"{'═'*64}")
        for sym, r in all_results.items():
            if r:
                print(f"  {sym:<12}  "
                      f"trades={r['trades']:>3}  "
                      f"wr={r['win_rate']:.0%}  "
                      f"pnl={r['total_pnl']:>+8.2f}  "
                      f"sharpe={r['sharpe_ratio']:>5.2f}  "
                      f"dd={r['max_drawdown']:.2%}")
        print(f"{'═'*64}\n")


if __name__ == "__main__":
    main()
