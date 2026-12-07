"""
Polymarket paper copy-trader - follows ONE wallet (@xtxpleasecallme) with fake money.

Rules (agreed with Jannik, Dec 2026):
- Copy only BUYS of >= $500 made after the bot started (no old positions).
- Size = same % of bankroll as he uses (his trade $ / his portfolio $) x our equity.
- Max 15% of our equity in any one market.
- Exit: mirror his sells (same fraction) - otherwise hold to resolution.
- Fills: walk the real orderbook at the moment the bot sees the trade (incl. delay + slippage).
- Start bankroll $1,000, profits reinvested.

Runs every few minutes from GitHub Actions; all state lives in state.json.
"""
import json, os, time, sys
from datetime import datetime, timezone
import urllib.request, urllib.parse, urllib.error

TARGET = "0xad5353afe30c2da57709e2704ef3ccdcf67eef24"   # @xtxpleasecallme
START_BANKROLL = 1000.0
MIN_HIS_TRADE_USD = 500.0
MAX_MARKET_PCT = 0.15
MIN_ORDER_USD = 1.0
# "copy" = blind copy, "grok" = the AI-decided portfolio. It now runs on Claude, not Grok.
# The mode name and the *_grok.json file names stay so the external 2-day report keeps working.
MODE = os.environ.get("MODE", "copy")
STATE_FILE = os.environ.get("STATE_FILE", "state.json" if MODE == "copy" else "state_grok.json")
DASH_FILE = os.environ.get("DASH_FILE", "docs/data.json" if MODE == "copy" else "docs/data_grok.json")
# Claude runs through the Claude Code CLI (`claude -p`) on the user's Claude plan.
# Credential: CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token` (no paid API key needed).
AI_KEY = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY", "")
AI_MODEL = os.environ.get("CLAUDE_MODEL", "")   # empty = the plan's default model
AI_TIMEOUT_S = 600
MAX_GROK_CALLS_PER_DAY = int(os.environ.get("MAX_AI_CALLS_PER_DAY", "40"))
REVIEW_EVERY_H = 24

DATA = "https://data-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
GAMMA = "https://gamma-api.polymarket.com"


def get(url, params=None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "paper-copy-bot/1.0"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            # 4xx (except 429) will not succeed on retry
            if attempt == 2 or (isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500
                                and e.code != 429):
                raise
            time.sleep(2 * (attempt + 1))


def now_ts():
    return int(time.time())


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


# ---------- state ----------
def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {
        "started": now_ts(), "last_ts": now_ts(), "cash": START_BANKROLL,
        "positions": {}, "trades": [], "skipped": [], "closed": [],
        "equity_history": [], "seen": [], "errors": [],
    }


def save_state(s):
    s["seen"] = s["seen"][-2000:]
    s["errors"] = s["errors"][-50:]
    with open(STATE_FILE, "w") as f:
        json.dump(s, f, indent=1)
    os.makedirs(os.path.dirname(DASH_FILE) or ".", exist_ok=True)
    with open(DASH_FILE, "w") as f:
        json.dump(s, f)


# ---------- market data ----------
# Data API v1 was retired 2026-11-02. v2 wraps results in {"data": ...}, uses snake_case
# fields and cursor pagination. v2 rows are mapped back to the v1 field names used below.
V2_TO_V1 = {"token_id": "asset", "condition_id": "conditionId", "usdc_size": "usdcSize",
            "transaction_hash": "transactionHash", "event_slug": "eventSlug"}


def v1_row(t):
    return {V2_TO_V1.get(k, k): v for k, v in t.items()}


def his_trades_since(ts):
    out, cursor = [], None
    params = {"user": TARGET, "type": "TRADE", "limit": 1000, "start": ts + 1,
              "sort_by": "TIMESTAMP", "sort_direction": "ASC"}
    for _ in range(5):   # max 5,000 trades per run; the rest are picked up next run
        page = get(f"{DATA}/v2/activity", {**params, "cursor": cursor} if cursor else params)
        out += [v1_row(t) for t in page.get("data") or []]
        cursor = (page.get("pagination") or {}).get("next_cursor")
        if not cursor:
            break
    return [t for t in out if int(t.get("timestamp", 0)) > ts]


def his_portfolio_value():
    v = get(f"{DATA}/v2/value", {"user": TARGET}).get("data") or {}
    return float(v.get("value") or 0)


def his_position_size(asset, condition_id):
    pos = get(f"{DATA}/v2/positions", {"user": TARGET, "condition": condition_id,
                                       "filter_amount": 0, "limit": 1000}).get("data") or []
    for p in pos:
        if str(p.get("token_id")) == str(asset):
            return float(p.get("current_size", 0))
    return 0.0


def book(asset):
    try:
        return get(f"{CLOB}/book", {"token_id": asset})
    except urllib.error.HTTPError as e:
        if e.code == 404:   # no orderbook (market closed/paused) = no liquidity
            return {"bids": [], "asks": []}
        raise


def fill_buy(asset, usd):
    """Walk asks, spend up to `usd`. Returns (shares, avg_price) or (0, None)."""
    asks = sorted(book(asset).get("asks", []), key=lambda a: float(a["price"]))
    spent = shares = 0.0
    for a in asks:
        p, sz = float(a["price"]), float(a["size"])
        take = min(sz, (usd - spent) / p)
        if take <= 0:
            break
        spent += take * p
        shares += take
        if spent >= usd - 1e-9:
            break
    return (shares, spent / shares) if shares > 0 else (0.0, None)


def fill_sell(asset, shares_to_sell):
    bids = sorted(book(asset).get("bids", []), key=lambda b: -float(b["price"]))
    sold = got = 0.0
    for b in bids:
        p, sz = float(b["price"]), float(b["size"])
        take = min(sz, shares_to_sell - sold)
        if take <= 0:
            break
        sold += take
        got += take * p
    return (sold, got / sold) if sold > 0 else (0.0, None)


def midpoint(asset):
    try:
        return float(get(f"{CLOB}/midpoint", {"token_id": asset}).get("mid"))
    except Exception:
        return None


def resolution(asset):
    """Returns payout per share (1.0/0.0) if market resolved, else None."""
    m = get(f"{GAMMA}/markets", {"clob_token_ids": asset})
    if not m:
        return None
    m = m[0]
    if not m.get("closed"):
        return None
    tokens = json.loads(m.get("clobTokenIds", "[]"))
    prices = json.loads(m.get("outcomePrices", "[]"))
    if str(asset) in tokens and prices:
        p = float(prices[tokens.index(str(asset))])
        if p >= 0.99 or p <= 0.01:
            return round(p)
    return None


# ---------- grok ----------
def grok_budget_ok(s):
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    g = s.setdefault("grok_calls", {})
    return g.get(day, 0) < MAX_GROK_CALLS_PER_DAY


def ask_grok(s, payload):
    """Ask Claude (Claude Code CLI, web search only) for one decision. Returns dict."""
    import subprocess, shutil
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    calls = s.setdefault("grok_calls", {})
    calls[day] = calls.get(day, 0) + 1
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("claude CLI not installed")
    prompt_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_prompt.md")
    cmd = [exe, "-p", "--output-format", "json", "--system-prompt-file", prompt_file,
           "--tools", "WebSearch,WebFetch", "--allowedTools", "WebSearch,WebFetch"]
    if AI_MODEL:
        cmd += ["--model", AI_MODEL]
    r = subprocess.run(cmd, input=json.dumps(payload), capture_output=True, text=True,
                       encoding="utf-8", timeout=AI_TIMEOUT_S)
    try:
        out = json.loads(r.stdout)
    except ValueError:
        raise RuntimeError(f"claude exit {r.returncode}: {(r.stderr or r.stdout)[-300:]}")
    if out.get("is_error"):
        raise RuntimeError(f"claude error: {str(out.get('result'))[-300:]}")
    text = str(out.get("result") or "").strip()
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start:end + 1])


def best_prices(asset):
    b = book(asset)
    asks = [float(a["price"]) for a in b.get("asks", [])]
    bids = [float(x["price"]) for x in b.get("bids", [])]
    return (min(asks) if asks else None), (max(bids) if bids else None)


def grok_signal(s, t, pct, eq):
    ask, bid = best_prices(str(t["asset"]))
    payload = {"type": "BUY", "now_utc": iso(now_ts()),
               "market": t.get("title"), "market_slug": t.get("slug"),
               "market_url": f"https://polymarket.com/event/{t.get('eventSlug') or t.get('slug')}",
               "his_side": t.get("outcome"), "his_price": float(t.get("price", 0)),
               "his_usd": round(float(t.get("usdcSize", 0)), 2), "his_time": iso(int(t["timestamp"])),
               "his_pct_of_portfolio": round(pct * 100, 2),
               "our_best_ask_now": ask, "best_bid_now": bid,
               "our_equity": round(eq, 2), "our_cash": round(s["cash"], 2),
               "our_open_positions": [{"market": p["title"], "side": p["outcome"], "value": p.get("value")}
                                      for p in s["positions"].values()]}
    d = ask_grok(s, payload)
    d["payload_ask"] = ask
    return d


def grok_review(s, marks):
    if now_ts() - s.get("last_review", 0) < REVIEW_EVERY_H * 3600:
        return
    s["last_review"] = now_ts()
    for a in list(s["positions"]):
        if not grok_budget_ok(s):
            break
        p = s["positions"][a]
        try:
            ask, bid = best_prices(a)
            d = ask_grok(s, {"type": "REVIEW", "now_utc": iso(now_ts()), "market": p["title"],
                             "market_slug": p.get("slug"), "our_side": p["outcome"],
                             "our_avg_price": round(p["avg_price"], 4), "best_bid_now": bid,
                             "best_ask_now": ask, "shares": round(p["shares"], 2),
                             "opened": p["opened"]})
            p["grok_review"] = {"time": iso(now_ts()), **d}
            if d.get("action") == "SELL":
                sold, avg = fill_sell(a, p["shares"])
                if sold:
                    proceeds, cost_part = sold * avg, p["avg_price"] * sold
                    s["cash"] += proceeds
                    p["shares"] -= sold
                    p["cost"] -= cost_part
                    s["trades"].append({"time": iso(now_ts()), "side": "SELL (Claude)", "title": p["title"],
                                        "outcome": p["outcome"], "our_price": round(avg, 4),
                                        "our_usd": round(proceeds, 2), "pnl": round(proceeds - cost_part, 2),
                                        "shares": round(sold, 2), "grok_reason": d.get("reason")})
                    if p["shares"] < 0.01:
                        close(s, a, "Claude exit: " + str(d.get("reason")))
        except Exception as e:
            s["errors"].append(f"{iso(now_ts())} claude review {p['title']}: {e}")


# ---------- logic ----------
def equity(s, marks):
    return s["cash"] + sum(p["shares"] * marks.get(a, p["avg_price"]) for a, p in s["positions"].items())


def market_exposure(s, condition_id, marks):
    return sum(p["shares"] * marks.get(a, p["avg_price"])
               for a, p in s["positions"].items() if p["condition_id"] == condition_id)


def skip(s, t, reason):
    s["skipped"].append({"time": iso(int(t["timestamp"])), "side": t.get("side"),
                         "title": t.get("title"), "outcome": t.get("outcome"),
                         "his_usd": round(float(t.get("usdcSize", 0)), 2), "reason": reason})
    s["skipped"] = s["skipped"][-300:]


def handle_buy(s, t, his_value, marks):
    his_usd = float(t.get("usdcSize", 0))
    if his_usd < MIN_HIS_TRADE_USD:
        return  # noise - not logged to keep the list readable
    asset, cond = str(t["asset"]), t.get("conditionId")
    eq = equity(s, marks)
    pct = his_usd / his_value if his_value > 0 else 0.02
    pct = min(pct, MAX_MARKET_PCT)
    room = MAX_MARKET_PCT * eq - market_exposure(s, cond, marks)
    grok = None
    if MODE == "grok":
        if not AI_KEY:
            return skip(s, t, "Claude: no CLAUDE_CODE_OAUTH_TOKEN set")
        if not grok_budget_ok(s):
            return skip(s, t, "Claude: daily call budget used")
        try:
            grok = grok_signal(s, t, pct, eq)
        except Exception as e:
            s["errors"].append(f"{iso(now_ts())} claude {t.get('title')}: {e}")
            return skip(s, t, "Claude: API error")
        if grok.get("action") != "COPY":
            return skip(s, t, f"Claude SKIP ({grok.get('confidence')}): {grok.get('reason')}")
        mult = max(0.25, min(2.0, float(grok.get("size_multiplier", 1))))
        pct = min(pct * mult, MAX_MARKET_PCT)
    usd = min(pct * eq, room, s["cash"])
    if usd < MIN_ORDER_USD:
        return skip(s, t, "15% market cap reached" if room < MIN_ORDER_USD else "too small / no cash")
    shares, avg = fill_buy(asset, usd)
    if not shares:
        return skip(s, t, "no liquidity in orderbook")
    cost = shares * avg
    s["cash"] -= cost
    p = s["positions"].setdefault(asset, {"title": t.get("title"), "outcome": t.get("outcome"),
                                          "slug": t.get("slug"), "condition_id": cond,
                                          "shares": 0.0, "cost": 0.0, "avg_price": 0.0,
                                          "opened": iso(now_ts())})
    p["shares"] += shares
    p["cost"] += cost
    p["avg_price"] = p["cost"] / p["shares"]
    s["trades"].append({"time": iso(now_ts()), "his_time": iso(int(t["timestamp"])),
                        "delay_min": round((now_ts() - int(t["timestamp"])) / 60, 1),
                        "side": "BUY", "title": t.get("title"), "outcome": t.get("outcome"),
                        "his_price": float(t.get("price", 0)), "our_price": round(avg, 4),
                        "slippage_c": round((avg - float(t.get("price", 0))) * 100, 2),
                        "his_usd": round(his_usd, 2), "pct_of_his_book": round(pct * 100, 2),
                        "our_usd": round(cost, 2), "shares": round(shares, 2)})
    if grok:
        s["trades"][-1].update({"grok_reason": grok.get("reason"), "grok_conf": grok.get("confidence"),
                                "grok_prob": grok.get("probability"),
                                "grok_mult": grok.get("size_multiplier")})


def handle_sell(s, t):
    asset = str(t["asset"])
    if asset not in s["positions"]:
        return
    p = s["positions"][asset]
    sold_his = float(t.get("size", 0))
    remaining_his = his_position_size(asset, t.get("conditionId") or p["condition_id"])
    frac = min(1.0, sold_his / (sold_his + remaining_his)) if (sold_his + remaining_his) > 0 else 1.0
    qty = p["shares"] * frac
    sold, avg = fill_sell(asset, qty)
    if not sold:
        return skip(s, t, "his sell: no bids to sell into")
    proceeds = sold * avg
    cost_part = p["avg_price"] * sold
    s["cash"] += proceeds
    p["shares"] -= sold
    p["cost"] -= cost_part
    s["trades"].append({"time": iso(now_ts()), "his_time": iso(int(t["timestamp"])),
                        "delay_min": round((now_ts() - int(t["timestamp"])) / 60, 1),
                        "side": "SELL", "title": p["title"], "outcome": p["outcome"],
                        "his_price": float(t.get("price", 0)), "our_price": round(avg, 4),
                        "slippage_c": round((float(t.get("price", 0)) - avg) * 100, 2),
                        "fraction": round(frac, 3), "our_usd": round(proceeds, 2),
                        "pnl": round(proceeds - cost_part, 2), "shares": round(sold, 2)})
    if p["shares"] < 0.01:
        close(s, asset, "mirrored his exit")


def close(s, asset, reason, payout=None):
    p = s["positions"].pop(asset)
    if payout is not None and p["shares"] > 0:
        proceeds = p["shares"] * payout
        s["cash"] += proceeds
        s["trades"].append({"time": iso(now_ts()), "side": "RESOLVED", "title": p["title"],
                            "outcome": p["outcome"], "our_price": payout,
                            "our_usd": round(proceeds, 2), "pnl": round(proceeds - p["cost"], 2),
                            "shares": round(p["shares"], 2)})
    s["closed"].append({"title": p["title"], "outcome": p["outcome"], "opened": p["opened"],
                        "closed": iso(now_ts()), "reason": reason})


def run():
    s = load_state()
    try:
        trades = his_trades_since(s["last_ts"])
        his_value = his_portfolio_value() if trades else 0
        marks = {a: (midpoint(a) or p["avg_price"]) for a, p in s["positions"].items()}
        for t in sorted(trades, key=lambda x: int(x["timestamp"])):
            key = t.get("transactionHash", "") + str(t.get("asset")) + str(t.get("size"))
            if key in s["seen"]:
                continue
            s["seen"].append(key)
            try:
                if t.get("side") == "BUY":
                    handle_buy(s, t, his_value, marks)
                elif t.get("side") == "SELL":
                    handle_sell(s, t)
            except Exception as e:
                s["errors"].append(f"{iso(now_ts())} trade {t.get('title')}: {e}")
            s["last_ts"] = max(s["last_ts"], int(t["timestamp"]))
        # resolutions
        for a in list(s["positions"]):
            try:
                pay = resolution(a)
                if pay is not None:
                    close(s, a, "market resolved", pay)
            except Exception as e:
                s["errors"].append(f"{iso(now_ts())} resolution {a[:10]}: {e}")
        marks = {a: (midpoint(a) or p["avg_price"]) for a, p in s["positions"].items()}
        if MODE == "grok" and AI_KEY:
            grok_review(s, marks)
            marks = {a: (midpoint(a) or p["avg_price"]) for a, p in s["positions"].items()}
        for a, p in s["positions"].items():
            p["mark"] = marks[a]
            p["value"] = round(p["shares"] * marks[a], 2)
            p["upnl"] = round(p["value"] - p["cost"], 2)
        eq = equity(s, marks)
        hist = s["equity_history"]
        if not hist or now_ts() - hist[-1]["ts"] >= 3600 or abs(hist[-1]["equity"] - eq) > 0.5:
            hist.append({"ts": now_ts(), "time": iso(now_ts()), "equity": round(eq, 2),
                         "cash": round(s["cash"], 2)})
        s["equity"] = round(eq, 2)
        s["return_pct"] = round((eq / START_BANKROLL - 1) * 100, 2)
        s["updated"] = iso(now_ts())
        s["config"] = {"mode": MODE, "ai_model": AI_MODEL if MODE == "grok" else None, "target": TARGET, "start_bankroll": START_BANKROLL,
                       "min_his_trade_usd": MIN_HIS_TRADE_USD, "max_market_pct": MAX_MARKET_PCT}
    except Exception as e:
        s["errors"].append(f"{iso(now_ts())} run failed: {e}")
        print("ERROR", e, file=sys.stderr)
    save_state(s)
    print(f"[{MODE}] equity={s.get('equity')} cash={s['cash']:.2f} open={len(s['positions'])}")


if __name__ == "__main__":
    run()
