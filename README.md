# Polymarket paper copy-bot

Follows @xtxpleasecallme with **fake money**. Two portfolios run side by side every 5 min (GitHub Actions):

| Portfolio | Who decides | State file |
|---|---|---|
| Blind copy | Copies every buy >= $500 | state.json |
| Claude | Claude (Anthropic API, web search) decides copy/skip, size 0.25-2x, and can sell after a daily review | state_grok.json (name kept for the 2-day report) |

Shared rules: $1,000 start - his % of book as base size - max 15% per market - mirror his sells - else hold to resolution - fills at the real orderbook.

Claude's instructions: `ai_prompt.md` (edit it to change how Claude trades).
Secrets: `ANTHROPIC_API_KEY` (Settings -> Secrets and variables -> Actions). Optional variables: `CLAUDE_MODEL` (default claude-opus-5-5), `CLAUDE_EFFORT` (default high), `MAX_AI_CALLS_PER_DAY` (default 40).
Dashboard: GitHub Pages from `/docs`.
