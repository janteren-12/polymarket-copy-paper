"""
Shared engine for all paper-trading bots. Strategies only decide WHAT to trade; this file
does market data, fills, fees, settlement and bookkeeping the same way for every bot.

Fill rules (fake money, real market):
- Market orders walk the live orderbook and pay Polymarket's taker fee for that market.
- Resting orders fill only from real trades that happen after they were placed, and only
  after the shares already queued at that price have traded.
- Equity is what we would get by selling now (best bid), not the mid price.
"""
import gzip, json, os, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone

START = 1000.0
DATA = "https://data-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
GAMMA = "https://gamma-api.polymarket.com"
HERE = os.path.dirname(os.path.abspath(__file__))
BOT_DIR = os.environ.get("BOT_DIR", os.path.join(HERE, "bots"))
LOG_DIR = os.environ.get("LOG_DIR", os.path.join(HERE, "logs"))
KEEP_TRADES, KEEP_EQUITY, EQUITY_POINT_S = 100, 3000, 600
MIN_USD = 1.0


# ---------- helpers ----------
def now():
    return int(time.time())


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def parse_ts(s):
    try:
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def http(url, params=None, body=None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), headers={
        "User-Agent": "paper-bot/2.0", "Accept-Encoding": "gzip", "Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return json.loads(gzip.decompress(raw) if r.headers.get("Content-Encoding") == "gzip" else raw)
        except Exception as e:
            if attempt == 2 or (isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500 and e.code != 429):
                raise
            time.sleep(2 * (attempt + 1))


def write_json(path, obj, **kw):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, **kw)
    os.replace(path + ".tmp", path)


# ---------- market snapshot (fetched once per cycle, shared by all bots) ----------
def norm(e, m):
    tokens = json.loads(m.get("clobTokenIds") or "[]")
    if len(tokens) != 2 or m.get("closed") or not m.get("acceptingOrders"):
        return None
    fs = m.get("feeSchedule") or {}
    bid, ask = float(m.get("bestBid") or 0), float(m.get("bestAsk") or 0)
    return {"id": m["conditionId"], "q": m.get("question") or "", "group": m.get("groupItemTitle") or "",
            "event": e["slug"], "event_title": e.get("title") or "", "tags": [t.get("label") for t in e.get("tags") or []],
            "tokens": tokens, "outcomes": json.loads(m.get("outcomes") or '["Yes","No"]'),
            "bid": bid, "ask": ask if ask > 0 else 1.0, "end": parse_ts(m.get("endDate") or e.get("endDate")),
            "start": parse_ts(m.get("startDate") or m.get("createdAt") or e.get("startDate")),
            "last": float(m["lastTradePrice"]) if m.get("lastTradePrice") not in (None, "") else None,
            "vol24": float(m.get("volume24hr") or 0), "chg1h": m.get("oneHourPriceChange"),
            "rate": float(fs.get("rate") or 0) if m.get("feesEnabled") else 0.0, "exp": float(fs.get("exponent") or 1),
            "min": float(m.get("orderMinSize") or 5), "tick": float(m.get("orderPriceMinTickSize") or .01),
            "neg_risk": bool(e.get("negRisk")),
            "text": (m.get("description") or "") + " " + (m.get("resolutionSource") or "")}


def snapshot():
    """Top events by 24h volume, plus weather and crypto."""
    events = {}
    for extra, pages in (({}, 5), ({"tag_slug": "weather"}, 2), ({"tag_slug": "crypto"}, 2)):
        cursor = None
        for _ in range(pages):
            p = {"limit": 100, "closed": "false", "order": "volume24hr", "ascending": "false", **extra}
            if cursor:
                p["after_cursor"] = cursor
            j = http(f"{GAMMA}/events/keyset", p)
            events.update({e["id"]: e for e in j.get("events") or []})
            cursor = j.get("next_cursor")
            if not cursor:
                break
    return [x for e in events.values() for x in (norm(e, m) for m in e.get("markets") or []) if x]


def ask_of(m, side):
    return m["ask"] if side == 0 else round(1 - m["bid"], 4)


def bid_of(m, side):
    return m["bid"] if side == 0 else round(1 - m["ask"], 4)


def hours_left(m):
    return None if m["end"] is None else (m["end"] - now()) / 3600


def books(tokens):
    """{token: {"bids": [(price, size)] best first, "asks": [...]}}; tokens without a book are left out."""
    out, tokens = {}, list(dict.fromkeys(tokens))
    for i in range(0, len(tokens), 100):
        for b in http(f"{CLOB}/books", body=[{"token_id": t} for t in tokens[i:i + 100]]) or []:
            lv = lambda k: [(float(x["price"]), float(x["size"])) for x in b.get(k) or []]
            out[str(b["asset_id"])] = {"bids": sorted(lv("bids"), reverse=True), "asks": sorted(lv("asks"))}
    return out


def walk(levels, limit, buy, shares=None, usd=None):
    """Take liquidity up to a share or dollar amount, never worse than limit -> [(price, shares)]."""
    out, left_s, left_u = [], shares or 1e18, usd or 1e18
    for p, sz in levels:
        if (p > limit + 1e-9) if buy else (p < limit - 1e-9):
            break
        q = min(sz, left_s, left_u / p)
        if q <= 1e-9:
            break
        out.append((p, q)); left_s -= q; left_u -= q * p
    return out


def fee(price, shares, rate, exp=1.0):
    return shares * rate * (price * (1 - price)) ** exp


# ---------- one bot's portfolio ----------
class Bot:
    def __init__(self, name):
        self.name, self.path = name, os.path.join(BOT_DIR, f"{name}.json")
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.s = json.load(f)
        else:
            self.s = {"name": name, "started": now(), "cash": START, "positions": {}, "orders": [], "trades": [],
                      "equity_history": [], "errors": [], "memo": {}, "best": [],
                      "stats": {"buys": 0, "closed": 0, "won": 0, "realized": 0.0, "fees": 0.0, "volume": 0.0}}

    # --- views used by strategies ---
    @property
    def cash(self):
        return self.s["cash"]

    @property
    def pos(self):
        return self.s["positions"]

    def in_event(self, event):
        return len({p["market"] for p in self.pos.values() if p["event"] == event})

    def has(self, market_id):
        return any(p["market"] == market_id for p in self.pos.values())

    def equity(self):
        return (self.cash + sum(o["price"] * o["left"] for o in self.s["orders"]) +
                sum(p["shares"] * p["mark"] for p in self.pos.values()))

    # --- bookkeeping ---
    def log(self, kind, title, outcome, price, shares, pnl=None, why=""):
        tr = {"time": iso(now()), "kind": kind, "title": title, "outcome": outcome, "price": round(price, 4),
              "shares": round(shares, 2), "usd": round(price * shares, 2), "why": why}
        st = self.s["stats"]
        if pnl is None:
            st["buys"] += 1
        else:
            tr["pnl"] = round(pnl, 4)
            st["closed"] += 1; st["won"] += pnl > 0; st["realized"] += pnl
            self.s["best"] = sorted(self.s["best"] + [round(pnl, 4)], reverse=True)[:3]
        st["volume"] += price * shares
        self.s["trades"] = (self.s["trades"] + [tr])[-KEEP_TRADES:]
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, f"{self.name}_{tr['time'][:7]}.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(tr, ensure_ascii=False) + "\n")

    def add(self, m, side, shares, cost, why):
        """cost includes fees."""
        t = m["tokens"][side]
        p = self.pos.setdefault(t, {"market": m["id"], "event": m["event"], "title": m["q"], "side": side,
                                    "outcome": m["outcomes"][side], "end": m["end"], "rate": m["rate"], "exp": m["exp"],
                                    "shares": 0.0, "cost": 0.0, "opened": now(), "mark": bid_of(m, side), "why": why})
        p["shares"] += shares; p["cost"] += cost

    def reduce(self, token, shares):
        """Remove shares, return their cost."""
        p = self.pos[token]
        part = p["cost"] * min(1.0, shares / p["shares"])
        p["shares"] -= shares; p["cost"] -= part
        if p["shares"] < 1e-6:
            del self.pos[token]
        return part

    # --- trading ---
    def buy(self, m, side, usd, why="", slip=0.01):
        """Market buy at no more than the quoted ask + slip. All-or-nothing on the exchange minimum size."""
        token, usd = m["tokens"][side], min(usd, self.cash * 0.95)
        fills = walk(books([token]).get(token, {"asks": []})["asks"], ask_of(m, side) + slip, True, usd=usd)
        sh, gross = sum(q for _, q in fills), sum(p * q for p, q in fills)
        if sh < m["min"] or gross < MIN_USD:
            return False
        f = sum(fee(p, q, m["rate"], m["exp"]) for p, q in fills)
        self.s["cash"] -= gross + f; self.s["stats"]["fees"] += f
        self.add(m, side, sh, gross + f, why)
        self.log("BUY", m["q"], m["outcomes"][side], gross / sh, sh, why=why)
        self.merge(m["id"])
        return True

    def sell(self, token, why=""):
        p = self.pos[token]
        fills = walk(books([token]).get(token, {"bids": []})["bids"], 0.0, False, shares=p["shares"])
        sh, gross = sum(q for _, q in fills), sum(x * q for x, q in fills)
        if sh <= 0:
            return False
        f = sum(fee(x, q, p["rate"], p["exp"]) for x, q in fills)
        title, outcome = p["title"], p["outcome"]
        self.s["cash"] += gross - f; self.s["stats"]["fees"] += f
        self.log("SELL", title, outcome, gross / sh, sh, gross - f - self.reduce(token, sh), why)
        return True

    def merge(self, market_id):
        """One share of each side is worth exactly $1, so turn pairs back into cash."""
        held = [t for t, p in self.pos.items() if p["market"] == market_id]
        if len(held) == 2:
            n, title = min(self.pos[t]["shares"] for t in held), self.pos[held[0]]["title"]
            cost = sum(self.reduce(t, n) for t in held)
            self.s["cash"] += n
            self.log("MERGE", title, "both sides", 1.0, n, n - cost, "pair turned into $1")

    def settle(self, payouts):
        for t in [t for t in self.pos if t in payouts]:
            p, pay = self.pos[t], payouts[t]
            sh, title, outcome, why = p["shares"], p["title"], p["outcome"], p["why"]
            self.s["cash"] += sh * pay
            self.log("SETTLED", title, outcome, pay, sh, sh * pay - self.reduce(t, sh), why)

    # --- resting orders ---
    def place(self, m, side, price, shares):
        token = m["tokens"][side]
        cost = price * shares
        if shares < m["min"] or cost > self.cash or not 0 < price < 1:
            return False
        bk = books([token]).get(token)
        if not bk or (bk["asks"] and bk["asks"][0][0] <= price + 1e-9):
            return False                           # would trade immediately: not a resting order
        ahead = sum(sz for p, sz in bk["bids"] if abs(p - price) < 1e-9)
        self.s["cash"] -= cost
        self.s["orders"].append({"m": {k: m[k] for k in ("id", "q", "event", "tokens", "outcomes", "end", "rate", "exp",
                                                         "bid", "ask")},
                                 "side": side, "price": price, "left": shares, "ahead": ahead, "checked": now()})
        return True

    def cancel(self, o):
        self.s["cash"] += o["price"] * o["left"]
        self.s["orders"].remove(o)

    def match(self, trades):
        """Fill resting orders from real trades (taker side: SELL of our token, or BUY of the other one)."""
        filled = set()
        for tr in sorted(trades, key=lambda x: x["timestamp"]):
            for o in list(self.s["orders"]):
                if tr["condition_id"] != o["m"]["id"] or tr["timestamp"] <= o["checked"]:
                    continue
                same = str(tr["token_id"]) == o["m"]["tokens"][o["side"]]
                if same != (tr["side"] == "SELL"):
                    continue
                px, size = float(tr["price"]), float(tr["size"])
                px = px if same else 1 - px
                if px > o["price"] + 1e-9:
                    continue
                if px > o["price"] - 1e-9:         # traded at our price: people ahead of us go first
                    used = min(o["ahead"], size); o["ahead"] -= used; size -= used
                q = min(size, o["left"])
                if q <= 1e-9:
                    continue
                o["left"] -= q
                self.add(o["m"], o["side"], q, q * o["price"], "quote filled")
                self.log("BUY", o["m"]["q"], o["m"]["outcomes"][o["side"]], o["price"], q, why="quote filled")
                filled.add(o["m"]["id"])
        for o in self.s["orders"]:
            o["checked"] = max([o["checked"]] + [t["timestamp"] for t in trades if t["condition_id"] == o["m"]["id"]])
        self.s["orders"] = [o for o in self.s["orders"] if o["left"] > 1e-6]
        for mid in filled:
            self.merge(mid)

    def save(self):
        eq, h = round(self.equity(), 2), self.s["equity_history"]
        if not h or now() - h[-1][0] >= EQUITY_POINT_S:
            self.s["equity_history"] = (h + [[now(), eq]])[-KEEP_EQUITY:]
        self.s["errors"] = self.s["errors"][-20:]
        self.s["updated"], self.s["equity"] = iso(now()), eq
        write_json(self.path, self.s, separators=(",", ":"))


# ---------- shared per-cycle work ----------
def recent_trades(market_ids, since):
    out, ids = [], sorted(set(market_ids))
    for i in range(0, len(ids), 20):
        cursor = None
        for _ in range(5):
            p = {"condition": ",".join(ids[i:i + 20]), "start": since, "limit": 1000}
            if cursor:
                p["cursor"] = cursor
            j = http(f"{DATA}/v2/trades", p)
            page = j.get("data") or []
            out += page
            cursor = (j.get("pagination") or {}).get("next_cursor")
            if not cursor or not page or min(x["timestamp"] for x in page) < since:
                break
    return out


def payouts_for(tokens):
    """{token: payout per share} for resolved markets, including 50/50 outcomes."""
    out, tokens = {}, sorted(set(tokens))
    for i in range(0, len(tokens), 40):
        part = tokens[i:i + 40]
        try:
            j = http(f"{GAMMA}/markets/keyset", [("clob_token_ids", t) for t in part] + [("closed", "true"), ("limit", 50)])
        except Exception as e:
            print("settlement batch failed, retried next time:", e, flush=True)
            continue
        for m in j.get("markets") or []:
            toks, prices = json.loads(m.get("clobTokenIds") or "[]"), json.loads(m.get("outcomePrices") or "[]")
            done = "resolved" in (m.get("resolutionStatus"), m.get("umaResolutionStatus"))
            if not m.get("closed") or len(toks) != len(prices):
                continue
            for t, p in zip(toks, map(float, prices)):
                if t in part and (done or p <= .01 or p >= .99):
                    out[t] = round(p) if p <= .01 or p >= .99 else p
    return out
