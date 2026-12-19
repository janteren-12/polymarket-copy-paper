"""
The bots. Each strategy is one function(bot, markets) called every cycle, listed in BOTS at the bottom.
To add a bot: write a function and add one line to BOTS. Everything else is handled by engine.py.
"""
import json, math, os, random, re, shutil, statistics, subprocess, time
from datetime import datetime, timedelta, timezone
from engine import (HERE, ask_of, bid_of, books, fee, hours_left, http, now, walk, write_json)

BET = 0.02            # 2% of equity per bet, the same for every betting bot so results compare
MAX_OPEN = 40
PER_CYCLE = 2         # spread entries out instead of buying 40 bets in one minute
PER_DAY = 30
CACHE = os.path.join(HERE, ".cache")
FAST = {"Sports", "Esports"}     # live games move faster than our cycle


# ---------- shared pieces ----------
def cached(key, ttl, fn):
    path = os.path.join(CACHE, re.sub(r"\W+", "_", key) + ".json")
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < ttl:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    v = fn()
    write_json(path, v)
    return v


def liquid(m, vol=2000, spread=0.04):
    return 0 < m["bid"] < m["ask"] < 1 and m["ask"] - m["bid"] <= spread + 1e-9 and m["vol24"] >= vol


def is_tag(m, tags):
    return bool(set(m["tags"]) & set(tags))


def quota(bot):
    """How many new bets this bot may open now."""
    day = bot.s["memo"].setdefault("day", {})
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if day.get("d") != today:
        day.clear(); day.update(d=today, n=0)
    return max(0, min(PER_CYCLE, PER_DAY - day["n"], MAX_OPEN - len(bot.pos)))


def enter(bot, picks, per_event=1, allow=None):
    """picks = [(market, side, why)], best first. allow(market, side) can veto a pick."""
    n = quota(bot)
    for m, side, why in picks[:60]:
        if n <= 0:
            return
        if bot.has(m["id"]) or bot.in_event(m["event"]) >= per_event or (allow and not allow(m, side)):
            continue
        if bot.buy(m, side, BET * bot.equity(), why):
            bot.s["memo"]["day"]["n"] += 1
            n -= 1


def price_band(markets, lo, hi, h_lo, h_hi, vol=2000):
    """(market, side) pairs whose ask is in [lo, hi] and that end within the given hours; biggest volume first."""
    out = []
    for m in markets:
        h = hours_left(m)
        if h is None or not h_lo <= h <= h_hi or not liquid(m, vol):
            continue
        out += [(m, s) for s in (0, 1) if lo <= ask_of(m, s) <= hi]
    return sorted(out, key=lambda x: -x[0]["vol24"])


def timed_exit(bot, hours, gain, loss):
    for t, p in list(bot.pos.items()):
        move = p["mark"] - p["cost"] / p["shares"]
        why = ("took profit" if move >= gain else "stop loss" if move <= -loss else
               f"{hours}h passed" if now() - p["opened"] > hours * 3600 else None)
        if why:
            bot.sell(t, why)


# ---------- betting bots ----------
def random_bets(bot, markets):
    """Yardstick: coin-flip bets. A strategy must beat this to mean anything."""
    picks = price_band(markets, .05, .95, 0, 72)
    random.shuffle(picks)
    enter(bot, [(m, s, "random pick") for m, s in picks])


def favorites(bot, markets):
    enter(bot, [(m, s, f"favorite at {ask_of(m, s):.2f}") for m, s in price_band(markets, .88, .96, 0, 72)])


def longshots(bot, markets):
    enter(bot, [(m, s, f"long shot at {ask_of(m, s):.2f}") for m, s in price_band(markets, .03, .10, 0, 72)])


def last_penny(bot, markets):
    enter(bot, [(m, s, f"almost decided at {ask_of(m, s):.3f}") for m, s in price_band(markets, .965, .993, -72, 6)])


def last_penny_calm(bot, markets):
    """Same, without live games: a late goal cannot turn these around."""
    enter(bot, [(m, s, f"almost decided at {ask_of(m, s):.3f}") for m, s in price_band(markets, .965, .993, -72, 6)
                if not is_tag(m, FAST)])


def nothing_happens(bot, markets):
    picks = [(m, s) for m, s in price_band(markets, .65, .95, 12, 14 * 24)
             if s == 1 and m["outcomes"][1] == "No" and not is_tag(m, FAST | {"Weather", "Crypto"})]
    enter(bot, [(m, s, f"No at {ask_of(m, s):.2f}") for m, s in picks])


def movers(markets):
    """Markets that moved at least 5 cents in an hour: (market, side that went up, size of move)."""
    out = []
    for m in markets:
        c, h = m["chg1h"], hours_left(m)
        if c is None or abs(c) < .05 or h is None or h < 12 or is_tag(m, FAST) or not liquid(m, 3000, .03):
            continue
        if .12 <= (m["bid"] + m["ask"]) / 2 <= .88:
            out.append((m, 0 if c > 0 else 1, abs(c)))
    return sorted(out, key=lambda x: -x[2])


def momentum(bot, markets):
    timed_exit(bot, 12, .10, .07)
    enter(bot, [(m, s, f"moved {c * 100:.0f}c, following") for m, s, c in movers(markets)])


def reversal(bot, markets):
    timed_exit(bot, 12, .07, .10)
    enter(bot, [(m, 1 - s, f"moved {c * 100:.0f}c, betting on a bounce") for m, s, c in movers(markets)])


# ---------- market maker: earn the spread instead of paying it ----------
MM_MARKETS, MM_USD, MM_MAX_USD = 8, 20, 60


def market_maker(bot, markets):
    by_id = {m["id"]: m for m in markets}
    for t, p in list(bot.pos.items()):
        if now() - p["opened"] > 24 * 3600:
            bot.sell(t, "unmatched for 24h")
    ok = lambda m: liquid(m, 3000, .06) and m["ask"] - m["bid"] >= .02 - 1e-9 and .15 <= m["bid"] <= .85 \
        and (hours_left(m) or 0) > 72 and not is_tag(m, FAST)
    active = [i for i in dict.fromkeys([o["m"]["id"] for o in bot.s["orders"]] + [p["market"] for p in bot.pos.values()])
              if i in by_id and ok(by_id[i])]
    for m in sorted(filter(ok, markets), key=lambda m: -m["vol24"]):
        if len(active) >= MM_MARKETS:
            break
        if m["id"] not in active:
            active.append(m["id"])
    want = {}
    for i in active[:MM_MARKETS]:
        m = by_id[i]
        step = m["tick"] if m["ask"] - m["bid"] > 2 * m["tick"] + 1e-9 else 0    # one tick better if there is room
        for side in (0, 1):
            held = sum(p["cost"] for p in bot.pos.values() if p["market"] == i and p["side"] == side)
            if held < MM_MAX_USD:
                want[(i, side)] = round(bid_of(m, side) + step, 4)
    for o in list(bot.s["orders"]):
        k = (o["m"]["id"], o["side"])
        m = by_id.get(k[0])
        # keep a quote that is still the best one, or within a tick of where we want it
        if k in want and m and abs(o["price"] - want[k]) <= m["tick"] + 1e-9:
            want.pop(k)
        else:
            bot.cancel(o)
    for (i, side), price in want.items():
        bot.place(by_id[i], side, price, max(by_id[i]["min"], round(MM_USD / price)))


# ---------- arbitrage: in an event where only one outcome can win, buy No on several ----------
def basket(legs, budget):
    """legs = [(no_asks, rate, exp)]. k different No's pay at least k-1 dollars. -> (shares, cost, fees) or None."""
    lo, best = 5.0, None
    for shares in (5, 10, 25, 50, 100):
        cost = fees = 0.0
        for asks, rate, exp in legs:
            fills = walk(asks, 1.0, True, shares=shares)
            if sum(q for _, q in fills) < shares - 1e-6:
                return best
            cost += sum(p * q for p, q in fills); fees += sum(fee(p, q, rate, exp) for p, q in fills)
        if cost + fees > budget:
            return best
        profit = (len(legs) - 1) * shares - cost - fees
        if profit > 0.01 and (best is None or profit > best[3]):
            best = (shares, cost, fees, profit)
    return best


def arbitrage(bot, markets):
    events = {}
    for m in markets:
        if m["neg_risk"] and m["bid"] > 0:
            events.setdefault(m["event"], []).append(m)
    net = lambda m: m["bid"] - fee(m["bid"], 1, m["rate"], m["exp"])
    good = []
    for ms in events.values():
        ms = [m for m in sorted(ms, key=net, reverse=True) if net(m) > 0][:60]
        if len(ms) >= 2 and sum(map(net, ms)) > 1.0:
            good.append((sum(map(net, ms)) - 1, ms))
    bot.s["memo"]["seen"] = bot.s["memo"].get("seen", 0) + len(good)
    for _, ms in sorted(good, key=lambda x: -x[0])[:5]:
        bk = books([m["tokens"][1] for m in ms])
        legs = [(bk.get(m["tokens"][1], {"asks": []})["asks"], m["rate"], m["exp"]) for m in ms]
        b = basket(legs, bot.cash * .95)
        if not b:
            continue
        shares, cost, fees, profit = b
        # Polymarket converts k No shares into k-1 dollars at once (leftover Yes shares are ignored here)
        bot.s["cash"] += profit; bot.s["stats"]["fees"] += fees; bot.s["stats"]["buys"] += 1
        bot.log("BASKET", ms[0]["event_title"], f"No on {len(ms)} outcomes", cost / shares, shares, profit,
                f"pays ${(len(ms) - 1) * shares:.0f}, cost ${cost + fees:.2f}")


# ---------- model bots: compute the chance ourselves, bet when the price disagrees ----------
Phi = statistics.NormalDist().cdf


def edge_picks(scored, min_edge):
    """scored = [(market, chance of outcome 0)] -> picks where our chance beats price + fee."""
    out = []
    for m, p in scored:
        for side, q in ((0, p), (1, 1 - p)):
            a = ask_of(m, side)
            e = q - a - fee(a, 1, m["rate"], m["exp"])
            if e >= min_edge and .04 <= a <= .93:
                out.append((e, m, side, f"model {q * 100:.0f}%, price {a * 100:.0f}%"))
    return [(m, s, w) for _, m, s, w in sorted(out, key=lambda x: -x[0])]


COINS = {"Bitcoin": "BTC-USD", "Ethereum": "ETH-USD", "Solana": "SOL-USD", "XRP": "XRP-USD"}


def above(spot, strike, sd):
    """Chance that the price ends above the strike."""
    return Phi((math.log(spot / strike) - sd * sd / 2) / sd)


def touch(spot, strike, sd):
    """Chance that the price touches the strike at any time before the end."""
    return min(1.0, 2 * Phi(-abs(math.log(strike / spot)) / sd))


def hourly_vol(closes):
    """Geometric mean of the last 2 days' and the last 2 weeks' volatility, so one wild or quiet spell does not decide."""
    r = [math.log(a / b) for a, b in zip(closes, closes[1:])]
    return math.sqrt(statistics.stdev(r[:48]) * statistics.stdev(r))


def crypto_scores(markets):
    """[(market, our chance of Yes)] for crypto price markets."""
    scored = []
    for m in markets:
        hit = re.match(r"(\w+) above ___ on |What price will (\w+) hit (on )?\w+ \d", m["event_title"])
        coin = hit and (hit[1] or hit[2])
        num = re.search(r"[\d,.]+", m["group"])
        h = hours_left(m)
        if coin not in COINS or not num or h is None or not .5 <= h <= 7 * 24 or not liquid(m, 500):
            continue
        strike = float(num[0].replace(",", "").rstrip("."))
        c = cached(f"candles {coin}", 60, lambda: http(
            f"https://api.exchange.coinbase.com/products/{COINS[coin]}/candles", {"granularity": 3600}))
        spot = c[0][4]                                   # rows: time, low, high, open, close, volume; newest first
        sd = hourly_vol([x[4] for x in c]) * math.sqrt(h)
        if hit[1]:
            scored.append((m, above(spot, strike, sd)))
            continue
        window = 24 if hit[3] else 7 * 24
        if h > window or len(c) < window:
            continue                                     # the period has not started yet
        past = [x for x in c if x[0] >= m["end"] - window * 3600]
        if any(x[1] <= strike <= x[2] for x in past):
            continue                                     # already touched: only waiting for settlement
        scored.append((m, touch(spot, strike, sd)))
    return scored


def crypto_model(bot, markets):
    enter(bot, edge_picks(crypto_scores(markets), .05), per_event=2)


def direction(question, side):
    """+1 if the bet wins when the price goes up, -1 if it wins when it goes down, 0 if unclear."""
    q = question.lower()
    d = 1 if (" above " in q or " reach " in q) else -1 if " dip " in q else 0
    return d if side == 0 else -d


def coin_of(question):
    return next((c for c in COINS if c.lower() in question.lower()), None)


def crypto_hedged(bot, markets):
    """Same model, but its bets on a coin rising and falling must stay within one bet of each other,
    so the result shows the model's skill rather than one lucky guess about the direction."""
    def allow(m, side):
        d, coin, size = direction(m["q"], side), coin_of(m["q"]), BET * bot.equity()
        if not d or not coin:
            return False
        net = sum(p["cost"] * direction(p["title"], p["side"]) for p in bot.pos.values() if coin_of(p["title"]) == coin)
        return net * d <= 0 or abs(net + d * size) <= size * 1.01
    enter(bot, edge_picks(crypto_scores(markets), .05), per_event=2, allow=allow)


def bucket(label):
    """'74-75°F' -> (73.5, 75.5, 'F'); '73°F or below'; '9°C'; '90°F or higher'."""
    x = re.match(r"(-?\d+)(?:\s*-\s*(-?\d+))?\s*°\s*([CF])(.*)", label)
    if not x:
        return None
    lo, hi = float(x[1]) - .5, float(x[2] or x[1]) + .5
    if "below" in x[4]:
        lo = -999.0
    if "higher" in x[4] or "above" in x[4]:
        hi = 999.0
    return lo, hi, x[3]


def station_info(station):
    return cached(f"station {station}", 90 * 86400, lambda: http(
        "https://aviationweather.gov/api/data/stationinfo", {"ids": station, "format": "json"}))[0]


def station_error(station):
    """(average error, typical error) in °C of day-ahead forecasts at this station over the last 10 days."""
    def measure():
        st = station_info(station)
        f = http("https://previous-runs-api.open-meteo.com/v1/forecast", {
            "latitude": st["lat"], "longitude": st["lon"], "hourly": "temperature_2m_previous_day1",
            "models": "gfs_seamless,ecmwf_ifs025", "past_days": 10, "forecast_days": 1, "timezone": "auto"})
        seen, said = {}, {}
        for o in http("https://aviationweather.gov/api/data/metar", {"ids": station, "format": "json", "hours": 240}):
            if o.get("temp") is not None and o.get("metarType") != "SPECI":
                d = datetime.fromtimestamp(o["obsTime"] + f["utc_offset_seconds"], timezone.utc).strftime("%Y-%m-%d")
                seen.setdefault(d, []).append(o["temp"])
        for k, vals in f["hourly"].items():
            if k != "time":
                for h, v in zip(f["hourly"]["time"], vals):
                    if v is not None:
                        said.setdefault(h[:10], {}).setdefault(k, []).append(v)
        return [max(seen[d]) - statistics.mean(max(v) for v in ms.values()) for d, ms in said.items()
                if len(seen.get(d, [])) >= 20 and ms and all(len(v) == 24 for v in ms.values())]
    e = cached(f"errors {station}", 24 * 3600, measure)
    if len(e) < 5:
        return None                                      # too little history to trust this station
    n = len(e)
    # few days of data: pull the average toward 0 and the spread toward the 1.2 °C seen across all stations
    return sum(e) / (n + 2), math.sqrt((n * statistics.pvariance(e) + 5 * 1.2 ** 2) / (n + 5))


def forecast(station):
    st = station_info(station)
    return cached(f"forecast {station}", 3 * 3600, lambda: http(
        "https://ensemble-api.open-meteo.com/v1/ensemble",
        {"latitude": st["lat"], "longitude": st["lon"], "daily": "temperature_2m_max",
         "models": "gfs025,ecmwf_ifs025", "forecast_days": 4, "timezone": "auto"}))


def weather_scores(bot, markets):
    """About 80 forecast runs per city, corrected for each station's recent error; days not yet started."""
    scored, failed = [], 0
    for m in markets:
        day = re.match(r"Highest temperature in .+ on (\w+ \d+)\?", m["event_title"])
        st = re.search(r"\(([A-Z]{4})\) on \d", m["text"])
        b = bucket(m["group"])
        if not (day and st and b) or not liquid(m, 200, .05):
            continue
        try:
            f, err = forecast(st[1]), station_error(st[1])
        except Exception:
            failed += 1
            continue
        local = datetime.now(timezone.utc) + timedelta(seconds=f["utc_offset_seconds"])
        d = datetime.strptime(f"{day[1]} {local.year}", "%B %d %Y")
        if d.month < local.month:
            d = d.replace(year=d.year + 1)
        key = d.strftime("%Y-%m-%d")
        if key <= local.strftime("%Y-%m-%d") or key not in f["daily"]["time"]:
            continue
        i = f["daily"]["time"].index(key)
        runs = [v[i] for k, v in f["daily"].items() if k != "time" and v[i] is not None]
        if len(runs) < 30 or not err:
            continue
        runs = [r + err[0] for r in runs]                # correct this station's usual error
        sd = math.sqrt(max(.5 ** 2, err[1] ** 2 - statistics.pvariance(runs)))
        if b[2] == "F":
            runs, sd = [r * 1.8 + 32 for r in runs], sd * 1.8
        scored.append((m, sum(Phi((b[1] - r) / sd) - Phi((b[0] - r) / sd) for r in runs) / len(runs)))
    bot.s["memo"]["markets_scored"], bot.s["memo"]["forecast_failures"] = len(scored), failed
    return scored


def weather_model(bot, markets):
    enter(bot, edge_picks(weather_scores(bot, markets), .08), per_event=2)


def weather_strong(bot, markets):
    enter(bot, edge_picks(weather_scores(bot, markets), .15), per_event=2)


# ---------- Oracle3's machine-learning model (github.com/YichengYang-Ethan/oracle3-prediction-market-agent) ----------
ML_FETCH_S, ML_POOL = 35, 1500


def ml_scores(bot, markets):
    """Oracle3's LightGBM model: chance of Yes from price, its history, timing and category. Trained on
    markets that live a day or more, so shorter ones and the auto-made "Up or Down" series are left out."""
    import oracle3_ml
    t0, scored, fetched, failed = time.time(), [], 0, 0
    pool = [m for m in markets if m.get("start") and m["end"] and m["end"] - m["start"] >= 86400
            and hours_left(m) >= 1 and "up or down" not in m["q"].lower() and liquid(m, 500, .06)]
    for m in sorted(pool, key=lambda m: -m["vol24"])[:ML_POOL]:
        path = os.path.join(CACHE, "ml_" + m["tokens"][0][-40:] + ".json")
        fresh = os.path.exists(path) and time.time() - os.path.getmtime(path) < 10800
        if not fresh and time.time() - t0 > ML_FETCH_S:
            continue
        try:
            hist = cached("ml_" + m["tokens"][0][-40:], 10800, lambda: http(
                "https://data-api.polymarket.com/v2/prices-history",
                {"token_id": m["tokens"][0], "interval": "max", "bucket_seconds": 10800, "limit": 10000}).get("data") or [])
            fetched += not fresh
            row = oracle3_ml.features(hist, m["start"], m["end"], now(), m["tags"], m["q"], m["bid"], m["ask"], m["last"])
            if row:
                scored.append((m, oracle3_ml.predict(row)))
        except Exception:
            failed += 1
    bot.s["memo"].update(markets_scored=len(scored), histories_fetched=fetched, failures=failed, pool=len(pool))
    return scored


def ml_model(bot, markets):
    enter(bot, edge_picks(ml_scores(bot, markets), .08))


# ---------- Safe bet: the market says very likely AND an independent check agrees ----------
SAFE_LO, SAFE_HI, SAFE_HOURS = .90, .985, 72


def crypto_touched(markets):
    """[(market, chance of Yes)] for "will X reach/dip to $Y" markets whose price already passed the strike
    by 0.5% inside the window on Coinbase: decided, only waiting to settle."""
    out = []
    for m in markets:
        hit = re.match(r"What price will (\w+) hit (on )?\w+ \d", m["event_title"])
        num = re.search(r"[\d,.]+", m["group"])
        if not hit or hit[1] not in COINS or not num or not m["end"]:
            continue
        strike, up = float(num[0].replace(",", "").rstrip(".")), direction(m["q"], 0)
        c = cached(f"candles {hit[1]}", 60, lambda: http(
            f"https://api.exchange.coinbase.com/products/{COINS[hit[1]]}/candles", {"granularity": 3600}))
        past = [x for x in c if x[0] >= m["end"] - (24 if hit[2] else 7 * 24) * 3600]
        if up == 1 and any(x[2] >= strike * 1.005 for x in past) or up == -1 and any(x[1] <= strike * .995 for x in past):
            out.append((m, .999))
    return out


def safe_bet(bot, markets):
    """Buys outcomes priced 90-98.5c that end within 3 days, only when an independent check rates them even
    safer: crypto price maths (or a price level already reached), or Oracle3's model for everything else.
    No live sports or esports, where one late goal flips the result."""
    pool = [m for m in markets if not is_tag(m, FAST) and liquid(m, 500, .03) and hours_left(m) is not None
            and .5 <= hours_left(m) <= SAFE_HOURS
            and any(SAFE_LO <= ask_of(m, s) <= SAFE_HI for s in (0, 1))]
    crypto = crypto_touched(pool) + [x for x in crypto_scores(pool)]
    done = {m["id"] for m, _ in crypto}
    scored = [(m, p, "crypto maths") for m, p in crypto] + \
             [(m, p, "Oracle3 model") for m, p in ml_scores(bot, [m for m in pool if m["id"] not in done])]
    picks = []
    for m, p, src in scored:
        for side, q in ((0, p), (1, 1 - p)):
            a = ask_of(m, side)
            gain = q - a - fee(a, 1, m["rate"], m["exp"])
            if SAFE_LO <= a <= SAFE_HI and q >= .985 and gain >= .01:
                picks.append((gain, m, side, f"{src} {q * 100:.1f}%, price {a * 100:.1f}c"))
    bot.s["memo"]["safe_candidates"] = len(picks)
    enter(bot, [(m, s, w) for _, m, s, w in sorted(picks, key=lambda x: -x[0])])


# ---------- Claude, on the user's plan (no paid API) ----------
CLAUDE_PER_DAY, CLAUDE_GAP_S = 8, 9000


def claude_forecaster(bot, markets):
    """Claude researches a question without seeing the price; we bet if it disagrees by 10 cents or more."""
    memo, exe = bot.s["memo"], shutil.which("claude")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    calls = memo.setdefault("calls", {})
    if not exe or not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or calls.get(today, 0) >= CLAUDE_PER_DAY \
            or not claude_free() \
            or now() - memo.get("last_call", 0) < CLAUDE_GAP_S:
        return
    asked = memo.setdefault("asked", [])
    pool = [m for m, s in price_band(markets, .15, .85, 12, 7 * 24, 5000)
            if s == 0 and m["id"] not in asked and not bot.in_event(m["event"])
            and not is_tag(m, FAST | {"Weather", "Crypto"})]
    if not pool:
        return
    m = pool[0]
    memo["last_call"], memo["asked"], calls[today] = now(), (asked + [m["id"]])[-500:], calls.get(today, 0) + 1
    os.makedirs(CACHE, exist_ok=True); open(CLAUDE_LOCK, "w").close()
    cmd = [exe, "-p", "--output-format", "json", "--system-prompt-file", os.path.join(HERE, "ai_prompt.md"),
           "--tools", "WebSearch,WebFetch", "--allowedTools", "WebSearch,WebFetch"]
    if os.environ.get("CLAUDE_MODEL"):
        cmd += ["--model", os.environ["CLAUDE_MODEL"]]
    q = {"now_utc": datetime.now(timezone.utc).isoformat(timespec="minutes"), "question": m["q"],
         "outcome_to_estimate": m["outcomes"][0], "rules": m["text"][:3000]}
    r = subprocess.run(cmd, input=json.dumps(q), capture_output=True, text=True, encoding="utf-8", timeout=300)
    try:
        out = json.loads(r.stdout)
    except ValueError:
        raise RuntimeError(f"claude exit {r.returncode}: {(r.stderr or r.stdout)[-200:]}")
    text = str(out.get("result") or "")
    if out.get("is_error"):
        raise RuntimeError("claude: " + text[-200:])
    a = json.loads(text[text.find("{"):text.rfind("}") + 1])
    p = float(a["probability"])
    if not 0 <= p <= 1:
        raise ValueError(f"claude gave probability {p}")
    memo["last_answer"] = {"question": m["q"], "claude": p, "price": m["ask"], "reason": str(a.get("reason"))[:400]}
    enter(bot, [(x, s, f"Claude: {w[6:]}. {str(a.get('reason'))[:200]}") for x, s, w in edge_picks([(m, p)], .10)])


# ---------- Claude in charge: Claude designs its own strategy and makes every decision ----------
TRADER_PER_DAY, TRADER_GAP_S, TRADER_MAX_TRADES, TRADER_MAX_BET = 4, 5 * 3600, 6, .05
CLAUDE_LOCK = os.path.join(CACHE, "claude_lock")


def claude_free():
    """Only one Claude call per cycle, so a cycle never runs past its time limit."""
    return not os.path.exists(CLAUDE_LOCK) or time.time() - os.path.getmtime(CLAUDE_LOCK) > 600


def ask_claude(prompt_file, payload, timeout):
    exe = shutil.which("claude")
    os.makedirs(CACHE, exist_ok=True)
    open(CLAUDE_LOCK, "w").close()
    cmd = [exe, "-p", "--output-format", "json", "--system-prompt-file", os.path.join(HERE, prompt_file),
           "--tools", "WebSearch,WebFetch", "--allowedTools", "WebSearch,WebFetch"]
    if os.environ.get("CLAUDE_MODEL"):
        cmd += ["--model", os.environ["CLAUDE_MODEL"]]
    r = subprocess.run(cmd, input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    try:
        out = json.loads(r.stdout)
    except ValueError:
        raise RuntimeError(f"claude exit {r.returncode}: {(r.stderr or r.stdout)[-200:]}")
    text = str(out.get("result") or "")
    if out.get("is_error"):
        raise RuntimeError("claude: " + text[-200:])
    return json.loads(text[text.find("{"):text.rfind("}") + 1])


def trader_menu(bot, markets, n=150):
    """A varied menu: busiest markets, markets ending within 2 days, a random slice, and everything we hold."""
    ok = [m for m in markets if liquid(m, 300, .05) and (hours_left(m) or 0) > 1]
    busy = sorted(ok, key=lambda m: -m["vol24"])[:70]
    soon = [m for m in ok if hours_left(m) <= 48 and m not in busy][:40]
    rest = [m for m in ok if m not in busy and m not in soon]
    menu = busy + soon + random.Random(now() // 3600).sample(rest, min(len(rest), n - len(busy) - len(soon)))
    held = {p["market"] for p in bot.pos.values()}
    menu += [m for m in markets if m["id"] in held and m not in menu]
    return [{"id": m["id"], "question": m["q"], "event": m["event_title"], "hours_left": round(hours_left(m), 1),
             "outcomes": [{"name": m["outcomes"][s], "ask": round(ask_of(m, s), 3), "bid": round(bid_of(m, s), 3)}
                          for s in (0, 1)],
             "volume_24h": round(m["vol24"]), "fee_rate": m["rate"], "tags": m["tags"][:5]} for m in menu]


def spot_prices():
    out = {}
    for coin, prod in COINS.items():
        try:
            out[coin] = cached(f"candles {coin}", 60, lambda: http(
                f"https://api.exchange.coinbase.com/products/{prod}/candles", {"granularity": 3600}))[0][4]
        except Exception:
            pass
    return out


def claude_trader(bot, markets):
    memo = bot.s["memo"]
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    calls = memo.setdefault("calls", {})
    if not shutil.which("claude") or not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or not claude_free() \
            or calls.get(today, 0) >= TRADER_PER_DAY or now() - memo.get("last_call", 0) < TRADER_GAP_S:
        return
    memo["last_call"], calls[today] = now(), calls.get(today, 0) + 1
    by_id = {m["id"]: m for m in markets}
    eq = bot.equity()
    payload = {
        "now_utc": datetime.now(timezone.utc).isoformat(timespec="minutes"),
        "playbook": memo.get("playbook", ""),
        "portfolio": {"cash": round(bot.cash, 2), "total_value": round(eq, 2), "started_with": 1000,
                      "open_positions": [{"id": p["market"], "question": p["title"], "outcome": p["outcome"],
                                          "paid": round(p["cost"], 2), "worth_now": round(p["shares"] * p["mark"], 2),
                                          "your_reason": p.get("why", "")[:150]} for p in bot.pos.values()],
                      "finished_bets": [{k: t.get(k) for k in ("time", "title", "outcome", "price", "pnl", "why")}
                                        for t in bot.s["trades"] if t.get("pnl") is not None][-15:]},
        "spot_prices_usd": spot_prices(),
        "markets": trader_menu(bot, markets),
        "rules": {"max_trades_per_call": TRADER_MAX_TRADES, "max_usd_per_buy": round(TRADER_MAX_BET * eq, 2),
                  "min_usd_per_buy": 2, "max_open_positions": MAX_OPEN, "calls_per_day": TRADER_PER_DAY,
                  "hours_between_calls": TRADER_GAP_S // 3600},
    }
    a = ask_claude("claude_trader_prompt.md", payload, 420)
    memo["playbook"] = str(a.get("playbook") or memo.get("playbook", ""))[:2500]
    memo["last_note"] = str(a.get("note") or "")[:400]
    done = []
    for tr in (a.get("trades") or [])[:TRADER_MAX_TRADES]:
        m, why = by_id.get(str(tr.get("id"))), "Claude: " + str(tr.get("reason") or "")[:200]
        if not m or tr.get("outcome") not in m["outcomes"]:
            done.append("skipped unknown market/outcome"); continue
        side = m["outcomes"].index(tr["outcome"])
        if tr.get("action") == "sell":
            tok = m["tokens"][side]
            done.append(f"sell {bot.sell(tok, why) if tok in bot.pos else 'not held'}")
            continue
        usd = min(float(tr.get("usd") or 0), TRADER_MAX_BET * eq)
        if usd < 2 or len(bot.pos) >= MAX_OPEN or ask_of(m, side) > float(tr.get("max_price") or 1):
            done.append("buy skipped (size, limit or price moved)"); continue
        done.append(f"buy {bot.buy(m, side, usd, why)}")
    memo["last_result"] = done


# Stopped on 2026-12-17 after clear losses: no new bets, open ones run to the end, results stay on the board.
RETIRED = {"momentum", "market_maker", "longshots"}

# name -> (title, one-line idea, function). Claude runs last because it can take minutes.
BOTS = {
    "random": ("Random", "Coin-flip bets. The yardstick: a real strategy must beat it.", random_bets),
    "favorites": ("Favorites", "Buys outcomes at 88-96c that end within 3 days.", favorites),
    "longshots": ("Long shots", "Buys outcomes at 3-10c that end within 3 days.", longshots),
    "last_penny": ("Last penny", "Buys almost decided outcomes at 96.5-99.3c and collects $1.", last_penny),
    "nothing_happens": ("Nothing ever happens", "Bets No on news events priced at 5-35% chance.", nothing_happens),
    "momentum": ("Momentum", "Follows prices that moved 5c or more in an hour.", momentum),
    "reversal": ("Reversal", "Bets against the same moves.", reversal),
    "market_maker": ("Market maker", "Waits with buy orders on both sides and earns the spread.", market_maker),
    "arbitrage": ("Arbitrage", "Buys No on many outcomes when the set costs less than its sure payout.", arbitrage),
    "crypto_model": ("Crypto model", "Compares crypto price markets with live prices and volatility.", crypto_model),
    "weather_model": ("Weather model", "Compares temperature markets with about 80 forecast runs.", weather_model),
    "crypto_hedged": ("Crypto model, hedged", "Crypto model that keeps its bets on prices rising and falling in balance.",
                      crypto_hedged),
    "last_penny_calm": ("Last penny, no live games", "Last penny without sports and esports.", last_penny_calm),
    "weather_strong": ("Weather model, strong only", "Weather model that bets only when it disagrees by 15c or more.",
                       weather_strong),
    "ml_model": ("Oracle3 ML model", "Oracle3's open-source machine-learning model; bets when it beats the price plus fee by 8c.",
                 ml_model),
    "safe_bet": ("Safe bet", "Buys 90-98.5c outcomes ending within 3 days, only when crypto maths or Oracle3's model "
                 "rates them at least 98.5% and worth 1c or more after the fee. No live sports.", safe_bet),
    "claude_trader": ("Claude in charge", "Claude designs its own strategy, picks every trade and rewrites its "
                      "notes from its results. 4 calls a day on the subscription.", claude_trader),
    "claude": ("Claude forecaster", "Claude researches a question without seeing the price, then bets if it disagrees.",
               claude_forecaster),
}
