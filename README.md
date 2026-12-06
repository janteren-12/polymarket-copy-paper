# Polymarket paper copy-bot

Follows @xtxpleasecallme with **fake money**. Two portfolios run side by side every 5 min (GitHub Actions):

| Portfolio | Who decides | State file |
|---|---|---|
| Blind copy | Copies every buy >= $500 | state.json |
| Grok | Grok (xAI API, web + X search) decides copy/skip, size 0.25-2x, and can sell after a daily review | state_grok.json |

Shared rules: $1,000 start - his % of book as base size - max 15% per market - mirror his sells - else hold to resolution - fills at the real orderbook.

Grok's instructions: `grok_prompt.md` (edit it to change how Grok trades).
Secrets: `XAI_API_KEY` (Settings -> Secrets and variables -> Actions). Optional variable `GROK_MODEL` (default grok-4.7).
Dashboard: GitHub Pages from `/docs`.
