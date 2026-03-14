# Delta Exchange Crypto Trading Bot
### BTC + ETH Perpetuals · Testnet · Multi-Indicator + Gann Cosmogram

---

## Quick Start

### 1. Install dependencies
```bash
pip install -r requirements.txt
```

### 2. Set your testnet API keys
Edit `delta_trading_bot.py`:
```python
#API_KEY    = "InYZLdk7XA4QmpLUEuSElsOqIcb841"
#API_SECRET = "4qlC1jaoeWSadtS7SrnRMmQbWzkJKoCP3U1TtJGKFvjgFJImQJraiaAvF5X7"
```
Get keys from: https://testnet.delta.exchange → Account → API Keys

### 3. Run the bot
```bash
python delta_trading_bot.py
```

---

## Strategy: Multi-Indicator Confluence

The bot scores bullish/bearish signals from 9 independent sources.
A trade is placed only when **confidence ≥ 55%** (configurable).

| Indicator        | Role                              |
|------------------|-----------------------------------|
| EMA 9/21 cross   | Trend direction                   |
| EMA 50           | Macro trend filter                |
| RSI 14           | Momentum / overbought-oversold    |
| MACD (12/26/9)   | Momentum confirmation             |
| Bollinger Bands  | Breakout / mean-reversion         |
| ATR 14           | Volatility filter & position size |
| SuperTrend 10/3  | Trend continuation filter         |
| VWAP             | Institutional price bias          |
| **Gann S9 + Angles** | **Key S/R levels + timing**   |

---

## Gann Cosmogram Details

### Square of Nine (S9)
- Computes support/resistance by spiraling outward from `sqrt(price)` in 45° increments (0.125 root units).
- **R1–R8**: Resistance levels above current price
- **S1–S8**: Support levels below current price
- A break above R1 or below S1 triggers a Gann signal.

### Cardinal Cross
- Maps `sqrt(price) % 1` to 0–360°.
- Prices landing near 0°/90°/180°/270° (cardinal cross) or 45°/135°/225°/315° (diagonal cross) act as the strongest S/R zones.
- Bot adds extra confluence weight when price is on a cardinal cross.

### Gann Fan Angles
- Projects 1×1, 2×1, 4×1, 8×1 lines from recent anchor points.
- Used for visual confirmation of trend alignment.

---

## Risk Management

| Rule                      | Value        |
|---------------------------|--------------|
| Max open positions        | 2            |
| Daily loss limit          | 5% of balance|
| Stop loss (BTC/ETH)       | 1.5% / 1.8%  |
| Take profit (BTC/ETH)     | 3.0% / 3.6%  |
| Leverage (BTC/ETH)        | 5× / 5×      |

All orders use **bracket orders** (entry + SL + TP in one request).

---

## Configuration

Edit `TRADE_CONFIG` in the bot:
```python
TRADE_CONFIG = {
    "BTC": {
        "size":      0.001,   # Contract size per trade
        "leverage":  5,
        "stop_pct":  0.015,   # 1.5% stop loss
        "tp_pct":    0.03,    # 3.0% take profit
    },
    ...
}
```

Adjust `POLL_INTERVAL_S` (default 30s) and `CANDLE_INTERVAL` (default "5m") as needed.

---

## Testnet API
- Base URL: `https://cdn-ind.testnet.deltaex.org`
- All orders go to the **testnet** — no real money is at risk.

---

## Disclaimer
This bot is for educational and research purposes on testnet only.
Always test thoroughly before deploying any real-money trading strategy.
