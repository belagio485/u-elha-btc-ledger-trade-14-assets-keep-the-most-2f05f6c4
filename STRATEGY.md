# Strategy — selective trend following, BTC-first

The score is final BTC × (1 − worst drawdown), so this bot treats BTC
cash as the default position: cash never draws down in BTC terms, and
every trade pays 0.3% plus a one-candle fill lag. It only risks capital
when an asset (ETH, SOL or RAY, quoted in BTC) shows a clear uptrend,
and it exits as soon as that trend breaks.

## How it decides

For each asset it keeps the recent closes and compares a fast mean
(last 8 candles, 2 hours) with a slow mean (last 32 candles, 8 hours):

- **Buy** when the fast mean beats the slow mean by more than 0.3%
  (enough to cover the 0.3% fee) and the latest close is above the
  slow mean. Size scales with trend strength: 20% of holdings for a
  marginal cross, 30% for a solid one, 40% for a strong one
  (fast/slow ≥ 1.015).
- **Sell** (full exit; the harness caps a sell at the position held)
  when the fast mean falls below the slow mean × 0.999, or when the
  close drops 6% below the position's average entry price (stop-loss).
- **Hold** otherwise, including the first 32 candles of each asset
  while the slow mean warms up.

## Risk caps

- Alts together never exceed 60% of total holdings; one asset never
  exceeds 40%.
- After any order on an asset, a 24-line cooldown stops churn and fee
  bleed on that asset.
- The bot mirrors its own portfolio (fills simulated at the next
  candle's open less the 0.3% fee, exactly as the rules state) because
  the protocol gives no portfolio feedback; buys that would exceed the
  remaining BTC balance are skipped.

## Eligibility fallback

An entry with no filled trade ranks below every entry that traded and
takes no prize. If the trend rules never fire, after 600 lines the bot
places one minimum-size (20%) buy on the asset with the strongest
slow-window momentum, so the entry is always prize-eligible.

Deterministic throughout: no randomness, no network, no clock-based
decisions — two runs on the same candles give identical answers.
