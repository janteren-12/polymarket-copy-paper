# Polymarket paper copy-bot

Follows @xtxpleasecallme with **fake money**. Two portfolios run side by side every 5 min (GitHub Actions):

| Portfolio | Who decides | State file |
|---|---|---|
| Blind copy | Copies every trade he makes at the same % of equity (copies under $1 flagged as below the real minimum) | state.json (summary), book.json (ledger), logs/trades_YYYY-MM.jsonl (full history) |
| Claude | Claude (Claude Code on your Claude plan, web search) decides copy/skip, size 0.25-2x, and can sell after a daily review | state_grok.json (name kept for the 2-day report) |
| Limit orders | Same sizing as blind copy, but instead of buying at the current ask it places a simulated limit order at **his price**. It fills only when the real market later trades at that price (or better); unfilled orders are cancelled after 6 h. Tests whether copying works without paying the spread. Slightly optimistic: it ignores queue position. | state_maker.json |

Shared rules: $1,000 start - his % of book as base size - max 15% per market - mirror his sells - else hold to resolution - fills at the real orderbook.

Claude's instructions: `ai_prompt.md` (edit it to change how Claude trades).
Secret: `CLAUDE_CODE_OAUTH_TOKEN` - run `claude setup-token` once and store the token (Settings -> Secrets and variables -> Actions). Uses your Claude plan's usage limits, no API key. Optional variables: `CLAUDE_MODEL` (empty = plan default), `MAX_AI_CALLS_PER_DAY` (default 40).
Dashboard: GitHub Pages from `/docs`.
