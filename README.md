# Polymarket paper bots

Twelve trading strategies compete on Polymarket with **fake money**, $1,000 each. Nothing here places real orders.
The repo name is historical: it began as a copy-bot, which was stopped on 13 December 2026 (see `archive/copy-bot`).

Dashboard: https://janteren-12.github.io/polymarket-copy-paper/ · Numbers for reports: `leaderboard.json`

| Bot | Idea |
|---|---|
| random | Coin-flip bets. The yardstick: a real strategy must beat it |
| favorites | Buys outcomes at 88-96c that end within 3 days |
| longshots | Buys outcomes at 3-10c that end within 3 days |
| last_penny | Buys almost decided outcomes at 96.5-99.3c and collects $1 |
| nothing_happens | Bets No on news events priced at 5-35% chance |
| momentum / reversal | Follows / bets against prices that moved 5c or more in an hour |
| market_maker | Waits with buy orders on both sides and earns the spread |
| arbitrage | Buys No on many outcomes when the set costs less than its sure payout |
| crypto_model | Own chance from live prices and volatility, bets when the market disagrees |
| weather_model | Own chance from about 80 forecast runs, bets when the market disagrees |
| claude | Claude researches a question without seeing the price, bets if it disagrees by 10c or more |

## Same rules for everyone
- Bets are 2% of equity, at most 40 open and 30 new per day, one or two per event. The market maker and arbitrage size differently.
- Orders fill against the live orderbook and pay the market's real taker fee. Exchange minimum sizes apply.
- Waiting orders fill only from real trades, after the shares already queued at that price.
- Equity = what we would get by selling now.

## Not simulated
Liquidity rewards, the effect of our own orders on the price, and the split second between the legs of an arbitrage.

## Reading the results
Ignore a bot until it has 30 finished bets (`enough_data`). Then compare `vs_random_pct`, and check
`realized_without_best_3`: if that is negative, a few lucky bets made the profit.

## Code
`engine.py` market data, fills, fees, settlement · `strategies.py` the bots · `run.py` one cycle · `loop.py` runs a cycle
every 2 minutes on GitHub Actions · `bots/` each bot's ledger · `logs/` every trade.
To add a bot, write one function in `strategies.py` and add a line to `BOTS`. Test with `python -m unittest`.

Secret: `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`. It uses the Claude plan (at most 8 questions a day), no paid API key.
