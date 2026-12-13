"""
Polymarket paper copy-trader - follows ONE wallet (@xtxpleasecallme) with fake money.

Rules (agreed with Jannik, Dec 2026):
- Blind copy: copy EVERY buy he makes after the bot started (no old positions).
  Claude portfolio: only his buys >= $500 go to Claude (MIN_HIS_TRADE_USD).
- Size = same % of bankroll as he uses (his trade $ / his portfolio $) x our equity.
  Copies under $1 are simulated but flagged below_real_min (Polymarket's real minimum).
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
MAX_MARKET_PCT = 0.15
# "copy" = blind copy, "grok" = the AI-decided portfolio. It now runs on Claude, not Grok.
# The mode name and the *_grok.json file names stay so the external 2-day report keeps working.
MODE = os.environ.get("MODE", "copy")
# "maker" = limit orders at his price, filled only when real trades reach that price.
MIN_HIS_TRADE_USD = float(os.environ.get("MIN_HIS_TRADE_USD") or ("500" if MODE == "grok" else "0"))
MIN_ORDER_USD = float(os.environ.get("MIN_ORDER_USD") or "0.01")
REAL_MIN_ORDER_USD = 1.0
HERE = os.path.dirname(os.path.abspath(__file__))
SUFFIX = {"copy": "", "grok": "_grok", "maker": "_maker"}[MODE]
# book = full internal ledger (changes only on trades); state = compact summary for the
# dashboard and the 2-day report; logs = complete trade history, one JSON line per trade.
BOOK_FILE = os.environ.get("BOOK_FILE", os.path.join(HERE, f"book{SUFFIX}.json"))
STATE_FILE = os.environ.get("STATE_FILE", os.path.join(HERE, f"state{SUFFIX}.json"))
DASH_FILE = os.environ.get("DASH_FILE", os.path.join(HERE, "docs", f"data{SUFFIX}.json"))
LOG_DIR = os.environ.get("LOG_DIR", os.path.join(HERE, "logs"))
KEEP_RECENT = 300                 # trades / skips / closes kept in book + summary
TOP_POSITIONS = 100               # positions shown in the summary
RESOLUTION_CHECK_S = 1800         # how often open positions are checked for resolution
EQUITY_POINT_S = 600              # at most one equity-history point per 10 minutes
ORDER_TTL_S = 6 * 3600            # maker mode: unfilled limit orders expire after 6 hours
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
VOLATILE_POS_FIELDS = ("mark", "value", "upnl")


def new_stats():
    return {"buys": 0, "sells": 0, "resolved": 0, "bought_usd": 0.0, "sold_usd": 0.0,
            "realized_pnl": 0.0, "slippage_sum_c": 0.0, "delay_sum_min": 0.0, "below_real_min": 0}


def load_state():
    src = BOOK_FILE if os.path.exists(BOOK_FILE) else STATE_FILE   # STATE_FILE = pre-book format
    if os.path.exists(src):
        with open(src, encoding="utf-8-sig") as f:
            s = json.load(f)
        if "stats" not in s:            # migrate: rebuild totals from the old trade list
            old, s["trades"], s["stats"], s["daily"] = s.get("trades", []), [], new_stats(), {}
            for tr in old:
                record_trade(s, tr, log=False)
        return s
    return {"started": now_ts(), "last_ts": now_ts(), "cash": START_BANKROLL,
            "positions": {}, "trades": [], "skipped": [], "closed": [],
            "equity_history": [], "seen": [], "errors": [], "stats": new_stats(), "daily": {}}


def record_trade(s, tr, log=True):
    """Append a trade, update running totals and daily figures, and log it permanently."""
    s["trades"].append(tr)
    st = s.setdefault("stats", new_stats())
    day = s.setdefault("daily", {}).setdefault(tr["time"][:10], {"buys": 0, "sells": 0,
                                               "bought_usd": 0.0, "realized_pnl": 0.0})
    side, usd = tr.get("side", ""), float(tr.get("our_usd") or 0)
    if side == "BUY":
        st["buys"] += 1; day["buys"] += 1
        st["bought_usd"] += usd; day["bought_usd"] = round(day["bought_usd"] + usd, 4)
        st["slippage_sum_c"] += tr.get("slippage_c") or 0
        st["delay_sum_min"] += tr.get("delay_min") or 0
        st["below_real_min"] += 1 if tr.get("below_real_min") else 0
    elif side.startswith("SELL"):
        st["sells"] += 1; day["sells"] += 1; st["sold_usd"] += usd
    elif side == "RESOLVED":
        st["resolved"] += 1
    elif side == "MERGE":
        st["merges"] = st.get("merges", 0) + 1
        st["merged_usd"] = st.get("merged_usd", 0.0) + usd
    pnl = float(tr.get("pnl") or 0)
    st["realized_pnl"] += pnl
    day["realized_pnl"] = round(day["realized_pnl"] + pnl, 4)
    if log:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, f"trades{SUFFIX}_{tr['time'][:7]}.jsonl"), "a",
                  encoding="utf-8") as f:
            f.write(json.dumps(tr, ensure_ascii=False) + "\n")


def summary(s):
    """Compact, report-friendly view: totals, daily figures, top positions, recent activity."""
    pos = sorted(s["positions"].items(), key=lambda kv: -(kv[1].get("value") or 0))
    st = s["stats"]
    return {k: s.get(k) for k in ("started", "updated", "equity", "return_pct", "cash", "config",
                                  "equity_history", "errors", "grok_calls")} | {
        "cash": round(s["cash"], 2),
        "open_positions": len(pos),
        "open_orders": len(s.get("orders", [])),
        "reserved_in_orders": round(reserved(s), 4),
        "positions_value": round(sum(p.get("value") or 0 for _, p in pos), 2),
        "positions": dict(pos[:TOP_POSITIONS]),
        "stats": {**{k: round(v, 4) if isinstance(v, float) else v for k, v in st.items()},
                  "avg_slippage_c": round(st["slippage_sum_c"] / st["buys"], 3) if st["buys"] else None,
                  "avg_delay_min": round(st["delay_sum_min"] / st["buys"], 2) if st["buys"] else None},
        "daily": s.get("daily", {}),
        "trades": s["trades"], "skipped": s["skipped"], "closed": s["closed"][-KEEP_RECENT:],
    }


def write_json(path, obj, **kw):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, **kw)
    os.replace(tmp, path)


def save_state(s):
    s["seen"] = s["seen"][-KEEP_RECENT:]
    s["errors"] = s["errors"][-50:]
    s["trades"] = s["trades"][-KEEP_RECENT:]
    s["closed"] = s["closed"][-KEEP_RECENT:]
    s["equity_history"] = s["equity_history"][-5000:]
    summ = summary(s)
    book = {**s, "positions": {a: {k: v for k, v in p.items() if k not in VOLATILE_POS_FIELDS}
                               for a, p in s["positions"].items()}}
    write_json(BOOK_FILE, book, separators=(",", ":"))
    write_json(STATE_FILE, summ, indent=1)
    write_json(DASH_FILE, summ, separators=(",", ":"))


# ---------- market data ----------
# Data API v1 was retired 2026-11-02. v2 wraps results in {"data": ...}, uses snake_case
# fields and cursor pagination. v2 rows are mapped back to the v1 field names used below.
V2_TO_V1 = {"token_id": "asset", "condition_id": "conditionId", "usdc_size": "usdcSize",
            "transaction_hash": "transactionHash", "event_slug": "eventSlug"}


def v1_row(t):
    return {V2_TO_V1.get(k, k): v for k, v in t.items()}


def his_trades_since(ts):
    out, cursor = [], None
    # MERGE = he turns YES+NO pairs back into $1; mirrored so our cash is freed the same way
    params = {"user": TARGET, "type": "TRADE,MERGE", "limit": 1000, "start": ts,
              "sort_by": "TIMESTAMP", "sort_direction": "ASC"}
    for _ in range(5):   # max 5,000 trades per run; the rest are picked up next run
        page = get(f"{DATA}/v2/activity", {**params, "cursor": cursor} if cursor else params)
        out += [v1_row(t) for t in page.get("data") or []]
        cursor = (page.get("pagination") or {}).get("next_cursor")
        if not cursor:
            break
    return [t for t in out if int(t.get("timestamp", 0)) >= ts]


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


def post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"User-Agent": "paper-copy-bot/1.0",
                                          "Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))


def midpoints(assets, chunk=100):
    """Batch mid prices: {asset: price}. Assets the CLOB can't price are left out."""
    assets, out = list(assets), {}
    for i in range(0, len(assets), chunk):
        try:
            r = post(f"{CLOB}/midpoints", [{"token_id": a} for a in assets[i:i + chunk]])
            out.update({str(k): float(v) for k, v in (r or {}).items() if v not in (None, "")})
        except Exception:
            pass
    return out


def marks_for(s):
    mids = midpoints(s["positions"])
    return {a: mids.get(a, p["avg_price"]) for a, p in s["positions"].items()}


def resolutions(assets, chunk=40):
    """Batch check: {asset: payout per share (1 or 0)} for markets that have resolved."""
    assets, out = [str(a) for a in assets], {}
    for i in range(0, len(assets), chunk):
        part = assets[i:i + chunk]
        # Gamma leaves closed markets out unless closed=true is asked for explicitly.
        # A failing batch is skipped; its positions are checked again next time.
        try:
            markets = get(f"{GAMMA}/markets", [("clob_token_ids", a) for a in part] +
                          [("closed", "true"), ("limit", 500)])
        except Exception:
            continue
        for m in markets or []:
            if not m.get("closed"):
                continue
            tokens = json.loads(m.get("clobTokenIds") or "[]")
            prices = json.loads(m.get("outcomePrices") or "[]")
            for a in part:
                if a in tokens and len(prices) == len(tokens):
                    p = float(prices[tokens.index(a)])
                    if p >= 0.99 or p <= 0.01:
                        out[a] = round(p)
    return out


# ---------- grok ----------
AI_LIMIT_PAUSE_S = 3600


def grok_budget_ok(s):
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    g = s.setdefault("grok_calls", {})
    return g.get(day, 0) < MAX_GROK_CALLS_PER_DAY and now_ts() >= s.get("ai_paused_until", 0)


def note_ai_error(s, e):
    """Plan usage limit hit -> stop calling Claude for an hour instead of failing every signal."""
    if "limit" in str(e).lower():
        s["ai_paused_until"] = now_ts() + AI_LIMIT_PAUSE_S
        return True
    return False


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
                    record_trade(s, {"time": iso(now_ts()), "side": "SELL (Claude)", "title": p["title"],
                                        "outcome": p["outcome"], "our_price": round(avg, 4),
                                        "our_usd": round(proceeds, 2), "pnl": round(proceeds - cost_part, 2),
                                        "shares": round(sold, 2), "grok_reason": d.get("reason")})
                    if p["shares"] < 0.01:
                        close(s, a, "Claude exit: " + str(d.get("reason")))
        except Exception as e:
            s["errors"].append(f"{iso(now_ts())} claude review {p['title']}: {e}")
            if note_ai_error(s, e):
                break


# ---------- logic ----------
def reserved(s, condition_id=None):
    return sum(o["usd_left"] for o in s.get("orders", [])
               if condition_id is None or o["condition_id"] == condition_id)


def equity(s, marks):
    return (s["cash"] + reserved(s) +
            sum(p["shares"] * marks.get(a, p["avg_price"]) for a, p in s["positions"].items()))


def market_exposure(s, condition_id, marks):
    return reserved(s, condition_id) + sum(p["shares"] * marks.get(a, p["avg_price"])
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
            return skip(s, t, "Claude: paused after plan usage limit"
                        if now_ts() < s.get("ai_paused_until", 0) else "Claude: daily call budget used")
        try:
            grok = grok_signal(s, t, pct, eq)
        except Exception as e:
            s["errors"].append(f"{iso(now_ts())} claude {t.get('title')}: {e}")
            if note_ai_error(s, e):
                return skip(s, t, "Claude: plan usage limit reached (paused 1h)")
            return skip(s, t, "Claude: API error")
        if grok.get("action") != "COPY":
            return skip(s, t, f"Claude SKIP ({grok.get('confidence')}): {grok.get('reason')}")
        mult = max(0.25, min(2.0, float(grok.get("size_multiplier", 1))))
        pct = min(pct * mult, MAX_MARKET_PCT)
    usd = min(pct * eq, room, s["cash"])
    if usd < MIN_ORDER_USD:
        reason = ("no cash left" if s["cash"] < MIN_ORDER_USD else
                  "15% market cap reached" if room < MIN_ORDER_USD else
                  f"copy would be under ${MIN_ORDER_USD} (his trade too small)")
        return skip(s, t, reason)
    if MODE == "maker":
        return place_order(s, t, usd, pct, his_usd)
    shares, avg = fill_buy(asset, usd)
    if not shares:
        return skip(s, t, "no liquidity in orderbook")
    cost = shares * avg
    s["cash"] -= cost
    add_position(s, asset, t.get("title"), t.get("outcome"), t.get("slug"), cond, shares, cost)
    tr = {"time": iso(now_ts()), "his_time": iso(int(t["timestamp"])),
          "delay_min": round((now_ts() - int(t["timestamp"])) / 60, 1),
          "side": "BUY", "title": t.get("title"), "outcome": t.get("outcome"),
          "his_price": float(t.get("price", 0)), "our_price": round(avg, 4),
          "slippage_c": round((avg - float(t.get("price", 0))) * 100, 2),
          "his_usd": round(his_usd, 2), "pct_of_his_book": round(pct * 100, 4),
          "our_usd": round(cost, 4), "shares": round(shares, 4),
          "below_real_min": cost < REAL_MIN_ORDER_USD}
    if grok:
        tr.update({"grok_reason": grok.get("reason"), "grok_conf": grok.get("confidence"),
                   "grok_prob": grok.get("probability"), "grok_mult": grok.get("size_multiplier")})
    record_trade(s, tr)


def add_position(s, asset, title, outcome, slug, cond, shares, cost):
    p = s["positions"].setdefault(asset, {"title": title, "outcome": outcome, "slug": slug,
                                          "condition_id": cond, "shares": 0.0, "cost": 0.0,
                                          "avg_price": 0.0, "opened": iso(now_ts())})
    p["shares"] += shares
    p["cost"] += cost
    p["avg_price"] = p["cost"] / p["shares"]


def maker_fill(s, o, shares, price, how):
    """Fill part of a resting order: shares at `price`, paid from the order's reserved cash."""
    shares = min(shares, o["usd_left"] / price)
    if shares <= 0:
        return
    cost = shares * price
    o["usd_left"] -= cost
    add_position(s, o["asset"], o["title"], o["outcome"], o["slug"], o["condition_id"], shares, cost)
    record_trade(s, {"time": iso(now_ts()), "his_time": iso(o["his_ts"]),
                     "delay_min": round((now_ts() - o["his_ts"]) / 60, 1),
                     "side": "BUY", "title": o["title"], "outcome": o["outcome"],
                     "his_price": o["limit"], "our_price": round(price, 4),
                     "slippage_c": round((price - o["limit"]) * 100, 2),
                     "his_usd": o["his_usd"], "pct_of_his_book": o["pct"],
                     "our_usd": round(cost, 4), "shares": round(shares, 4), "fill": how,
                     "below_real_min": cost < REAL_MIN_ORDER_USD})


def place_order(s, t, usd, pct, his_usd):
    """Limit buy at his price. Fills now against asks at or below it; the rest rests."""
    o = {"asset": str(t["asset"]), "condition_id": t.get("conditionId"), "title": t.get("title"),
         "outcome": t.get("outcome"), "slug": t.get("slug"), "limit": float(t.get("price", 0)),
         "usd_left": usd, "placed": now_ts(), "checked": now_ts(), "his_ts": int(t["timestamp"]),
         "his_usd": round(his_usd, 2), "pct": round(pct * 100, 4)}
    if o["limit"] <= 0:
        return skip(s, t, "no price")
    s["cash"] -= usd
    asks = sorted(book(o["asset"]).get("asks", []), key=lambda a: float(a["price"]))
    for a in asks:
        price = float(a["price"])
        if price > o["limit"] + 1e-9 or o["usd_left"] < 1e-6:
            break
        maker_fill(s, o, float(a["size"]), price, "taker (ask at or below his price)")
    if o["usd_left"] >= 1e-6:
        s.setdefault("orders", []).append(o)


def process_orders(s):
    """Fill resting orders from real trades since they were placed; expire old ones."""
    orders = s.get("orders", [])
    if not orders:
        return
    by_cond = {}
    for o in orders:
        by_cond.setdefault(o["condition_id"], []).append(o)
    conds = list(by_cond)
    for i in range(0, len(conds), 20):
        part = conds[i:i + 20]
        since = min(o["checked"] for c in part for o in by_cond[c])
        trades, cursor = [], None
        try:
            for _ in range(5):
                params = {"condition": ",".join(part), "start": since, "limit": 1000}
                if cursor:
                    params["cursor"] = cursor
                r = get(f"{DATA}/v2/trades", params)
                page = r.get("data") or []
                trades += page
                cursor = (r.get("pagination") or {}).get("next_cursor")
                # newest first; stop once we reach trades older than the last check
                if not cursor or not page or min(x["timestamp"] for x in page) < since:
                    break
        except Exception as e:
            s["errors"].append(f"{iso(now_ts())} order fills: {e}")
            continue
        for tr in sorted(trades, key=lambda x: x["timestamp"]):
            for o in sorted(by_cond.get(tr["condition_id"], []), key=lambda x: x["placed"]):
                if o["usd_left"] < 1e-6 or tr["timestamp"] <= o["checked"] or tr["proxy_wallet"] == TARGET:
                    continue
                price, size = float(tr["price"]), float(tr["size"])
                same = str(tr["token_id"]) == o["asset"]
                # seller hits bids at <= our price, or a buyer of the other side pays >= 1 - our price
                if (same and tr["side"] == "SELL" and price <= o["limit"] + 1e-9) or \
                   (not same and tr["side"] == "BUY" and price >= 1 - o["limit"] - 1e-9):
                    before = o["usd_left"]
                    maker_fill(s, o, size, o["limit"], "maker (traded at his price)")
                    size -= (before - o["usd_left"]) / o["limit"]
                    if size <= 1e-9:
                        break
        for c in part:
            for o in by_cond[c]:
                o["checked"] = max(o["checked"], now_ts() - 5)
    keep = []
    for o in orders:
        if o["usd_left"] < 1e-6:
            continue
        if now_ts() - o["placed"] >= ORDER_TTL_S:
            s["cash"] += o["usd_left"]
            st = s["stats"]
            st["expired_orders"] = st.get("expired_orders", 0) + 1
            continue
        keep.append(o)
    s["orders"] = keep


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
    record_trade(s, {"time": iso(now_ts()), "his_time": iso(int(t["timestamp"])),
                        "delay_min": round((now_ts() - int(t["timestamp"])) / 60, 1),
                        "side": "SELL", "title": p["title"], "outcome": p["outcome"],
                        "his_price": float(t.get("price", 0)), "our_price": round(avg, 4),
                        "slippage_c": round((float(t.get("price", 0)) - avg) * 100, 2),
                        "fraction": round(frac, 3), "our_usd": round(proceeds, 4),
                        "pnl": round(proceeds - cost_part, 4), "shares": round(sold, 4)})
    if p["shares"] < 0.01:
        close(s, asset, "mirrored his exit")


def handle_merge(s, t):
    """He merged YES+NO pairs of a market into $1 each: merge all complete pairs we hold there."""
    cond = t.get("conditionId")
    held = [(a, p) for a, p in s["positions"].items() if p.get("condition_id") == cond]
    if len({a for a, _ in held}) < 2:
        return                       # we hold only one side: nothing to merge
    n = min(p["shares"] for _, p in held)
    if n <= 0:
        return
    cost_part = 0.0
    for a, p in held:
        c = p["avg_price"] * n
        cost_part += c
        p["shares"] -= n
        p["cost"] -= c
    s["cash"] += n
    record_trade(s, {"time": iso(now_ts()), "his_time": iso(int(t["timestamp"])), "side": "MERGE",
                     "title": t.get("title"), "outcome": "YES+NO", "our_price": 1.0,
                     "our_usd": round(n, 4), "pnl": round(n - cost_part, 4), "shares": round(n, 4)})
    for a, p in held:
        if p["shares"] < 1e-6:
            close(s, a, "merged into $1 (mirrored his merge)")


def close(s, asset, reason, payout=None):
    p = s["positions"].pop(asset)
    if payout is not None and p["shares"] > 0:
        proceeds = p["shares"] * payout
        s["cash"] += proceeds
        record_trade(s, {"time": iso(now_ts()), "side": "RESOLVED", "title": p["title"],
                            "outcome": p["outcome"], "our_price": payout,
                            "our_usd": round(proceeds, 4), "pnl": round(proceeds - p["cost"], 4),
                            "shares": round(p["shares"], 4)})
    s["closed"].append({"title": p["title"], "outcome": p["outcome"], "opened": p["opened"],
                        "closed": iso(now_ts()), "reason": reason})


def run():
    s = load_state()
    try:
        trades = his_trades_since(s["last_ts"])
        his_value = his_portfolio_value() if trades else 0
        marks = marks_for(s) if trades else {}
        for t in sorted(trades, key=lambda x: int(x["timestamp"])):
            key = t.get("transactionHash", "") + str(t.get("asset")) + str(t.get("size"))
            if key in s["seen"]:
                continue
            s["seen"].append(key)
            try:
                if t.get("type") == "MERGE":
                    handle_merge(s, t)
                elif t.get("side") == "BUY":
                    handle_buy(s, t, his_value, marks)
                elif t.get("side") == "SELL":
                    handle_sell(s, t)
            except Exception as e:
                s["errors"].append(f"{iso(now_ts())} trade {t.get('title')}: {e}")
            s["last_ts"] = max(s["last_ts"], int(t["timestamp"]))
        if MODE == "maker":
            process_orders(s)
        # resolutions (batched, every RESOLUTION_CHECK_S)
        if s["positions"] and now_ts() - s.get("last_resolution_check", 0) >= RESOLUTION_CHECK_S:
            try:
                for a, pay in resolutions(list(s["positions"])).items():
                    close(s, a, "market resolved", pay)
                s["last_resolution_check"] = now_ts()
            except Exception as e:
                s["errors"].append(f"{iso(now_ts())} resolution check: {e}")
        marks = marks_for(s)
        if MODE == "grok" and AI_KEY:
            grok_review(s, marks)
            marks = marks_for(s)
        for a, p in s["positions"].items():
            p["mark"] = marks[a]
            p["value"] = round(p["shares"] * marks[a], 4)
            p["upnl"] = round(p["value"] - p["cost"], 4)
        eq = equity(s, marks)
        hist = s["equity_history"]
        if not hist or now_ts() - hist[-1]["ts"] >= EQUITY_POINT_S:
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
