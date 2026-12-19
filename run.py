"""One cycle: fetch the market once, let every bot trade, then write the leaderboard and dashboard data.
Usage: python run.py [bot names...]   (no names = all bots)"""
import os, signal, sys, time
import engine as E
from strategies import BOTS, RETIRED

SETTLE_EVERY_S = 600
BOT_LIMIT_S, CLAUDE_LIMIT_S = 60, 330
MIN_CLOSED = 30       # fewer finished bets than this says nothing about a strategy
OUT = os.environ.get("OUT_DIR", E.HERE)


def guard(bot, label, fn):
    """One bot's failure must never stop the others."""
    try:
        return fn()
    except Exception as e:
        bot.s["errors"].append(f"{E.iso(E.now())} {label}: {type(e).__name__}: {e}"[:400])
        print(f"[{bot.name}] {label} failed: {e}", flush=True)


class Slow(BaseException):
    """Not an Exception, so a strategy's own error handling cannot swallow it."""


def timed(fn, seconds):
    """Stop a bot that takes too long, so it cannot hold up the others (no-op on Windows)."""
    if not hasattr(signal, "SIGALRM"):
        return fn()
    def stop(*_):
        raise Slow()
    signal.signal(signal.SIGALRM, stop)
    signal.alarm(seconds)
    try:
        return fn()
    except Slow:
        raise TimeoutError(f"stopped after {seconds}s, continues next cycle") from None
    finally:
        signal.alarm(0)


def row(bot):
    title, idea, _ = BOTS[bot.name]
    st, eq = bot.s["stats"], bot.equity()
    peak = drop = 0.0
    for _, v in bot.s["equity_history"]:
        peak = max(peak, v); drop = max(drop, (peak - v) / peak)
    return {"bot": bot.name, "title": title, "retired": bot.name in RETIRED, "idea": idea, "started": E.iso(bot.s["started"]),
            "equity": round(eq, 2), "return_pct": round((eq / E.START - 1) * 100, 2), "cash": round(bot.cash, 2),
            "open_positions": len(bot.pos), "open_orders": len(bot.s["orders"]), "buys": st["buys"],
            "closed": st["closed"], "won": st["won"], "realized": round(st["realized"], 2),
            "realized_without_best_3": round(st["realized"] - sum(x for x in bot.s["best"] if x > 0), 2),
            "fees": round(st["fees"], 2), "max_drop_pct": round(drop * 100, 2),
            "enough_data": st["closed"] >= MIN_CLOSED, "last_error": (bot.s["errors"] or [None])[-1]}


def main(names):
    t0 = time.time()
    markets = E.snapshot()
    if len(markets) < 500:
        raise SystemExit(f"only {len(markets)} markets in the feed, skipping this cycle")
    bots = [E.Bot(n) for n in BOTS if not names or n in names]

    ids = [o["m"]["id"] for b in bots for o in b.s["orders"]]
    if ids:
        since = min(o["checked"] for b in bots for o in b.s["orders"])
        try:
            trades = E.recent_trades(ids, since)
            for b in bots:
                guard(b, "order fills", lambda: b.match(trades))
        except Exception as e:
            print("trade feed failed, retried next cycle:", e, flush=True)

    held = {t for b in bots for t in b.pos}
    stamp = os.path.join(E.HERE, ".cache", "settled")
    if held and (not os.path.exists(stamp) or time.time() - os.path.getmtime(stamp) >= SETTLE_EVERY_S):
        pay = E.payouts_for(held)
        for b in bots:
            b.settle(pay)
        os.makedirs(os.path.dirname(stamp), exist_ok=True)
        open(stamp, "w").close()

    def mark(bs):
        tokens = {t for b in bs for t in b.pos}
        bk = E.books(tokens) if tokens else {}
        for b in bs:
            for t, p in b.pos.items():
                if t in bk and (bk[t]["bids"] or bk[t]["asks"]):      # no book at all: keep the last known value
                    p["mark"] = bk[t]["bids"][0][0] if bk[t]["bids"] else 0.0
    try:
        mark(bots)
    except Exception as e:
        print("marks failed, using the last ones:", e, flush=True)

    print(f"{len(markets)} markets ready after {time.time() - t0:.0f}s", flush=True)
    for b in bots:
        t1 = time.time()
        if b.name in ("claude", "claude_trader"):     # can take minutes: publish everyone else first
            b.save()
            publish(bots)
        if b.name in RETIRED:
            for o in list(b.s["orders"]):
                b.cancel(o)
            b.save()
            continue
        guard(b, "strategy", lambda: timed(lambda: BOTS[b.name][2](b, markets),
                                           CLAUDE_LIMIT_S if b.name == "claude" else 450 if b.name == "claude_trader" else BOT_LIMIT_S))
        b.save()
        if time.time() - t1 > 5:
            print(f"  {b.name} took {time.time() - t1:.0f}s", flush=True)
    publish(bots)
    print(f"cycle done in {time.time() - t0:.0f}s | " + " ".join(f"{b.name}={b.s['equity']}" for b in bots), flush=True)


def publish(bots):
    """Write the leaderboard and the dashboard data."""
    rows = sorted((row(b) for b in bots), key=lambda r: -r["equity"])
    base = next((r["return_pct"] for r in rows if r["bot"] == "random"), None)
    for r in rows:
        r["vs_random_pct"] = None if base is None else round(r["return_pct"] - base, 2)
    board = {"updated": E.iso(E.now()), "start_bankroll": E.START, "min_closed_for_a_verdict": MIN_CLOSED, "bots": rows}
    E.write_json(os.path.join(OUT, "leaderboard.json"), board, indent=1)
    detail = {}
    for b in bots:
        h = b.s["equity_history"]
        top = sorted(b.pos.values(), key=lambda p: -p["shares"] * p["mark"])[:40]
        detail[b.name] = {"equity": h[::max(1, len(h) // 300)] + h[-1:], "trades": b.s["trades"][-40:][::-1],
                          "errors": b.s["errors"][-3:], "notes": b.s["memo"].get("playbook", ""),
                          "note": b.s["memo"].get("last_note", ""),
                          "positions": [{k: p[k] for k in ("title", "outcome", "why")} |
                                        {"cost": round(p["cost"], 2), "value": round(p["shares"] * p["mark"], 2)} for p in top]}
    E.write_json(os.path.join(OUT, "docs", "data.json"), {**board, "detail": detail}, separators=(",", ":"))


if __name__ == "__main__":
    main(sys.argv[1:])
