"""python -m unittest -v   (no network)"""
import os, tempfile, unittest
tmp = tempfile.mkdtemp()
os.environ.update(BOT_DIR=tmp + "/bots", LOG_DIR=tmp + "/logs")
import engine as E
import strategies as S

M = {"id": "c1", "q": "Q?", "event": "e", "event_title": "E", "tokens": ["y", "n"], "outcomes": ["Yes", "No"], "bid": .40,
     "ask": .42, "end": E.now() + 9e5, "rate": .05, "exp": 1.0, "min": 5, "tick": .01, "tags": [], "vol24": 9e9}


def bot(name):
    if os.path.exists(f"{tmp}/bots/{name}.json"):
        os.remove(f"{tmp}/bots/{name}.json")
    return E.Bot(name)


def trade(token, side, price, size, ts=10):
    return {"condition_id": "c1", "token_id": token, "side": side, "price": price, "size": size, "timestamp": E.now() + ts}


class Tests(unittest.TestCase):
    def setUp(self):
        self.book = {"y": {"bids": [(.40, 100)], "asks": [(.42, 10), (.43, 100), (.60, 999)]},
                     "n": {"bids": [(.58, 100)], "asks": [(.60, 100)]}}
        E.books = lambda tokens: {t: self.book[t] for t in tokens if t in self.book}

    def test_buy_walks_book_pays_fee_and_respects_limit(self):
        b = bot("a")
        self.assertTrue(b.buy(M, 0, 20))
        sh = 10 + (20 - 4.2) / .43
        f = .05 * (10 * .42 * .58 + (sh - 10) * .43 * .57)
        self.assertAlmostEqual(b.pos["y"]["shares"], sh, 6)
        self.assertAlmostEqual(b.cash, 1000 - 20 - f, 6)
        b.buy(M, 0, 900)                                   # only 110 shares exist within the limit
        self.assertLessEqual(b.pos["y"]["shares"], sh + 110 + 1e-6)

    def test_minimum_size_is_rejected(self):
        self.book["y"]["asks"] = [(.42, 4)]
        b = bot("a")
        self.assertFalse(b.buy(M, 0, 20)); self.assertEqual(b.cash, 1000)

    def test_round_trip_and_settlement(self):
        b = bot("a"); b.buy(M, 0, 20); b.settle({"y": 1})
        self.assertFalse(b.pos); self.assertAlmostEqual(b.cash - 1000, b.s["stats"]["realized"], 6); self.assertGreater(b.cash, 1000)
        b = bot("a"); b.buy(M, 0, 20); b.sell("y")
        self.assertFalse(b.pos); self.assertAlmostEqual(b.cash - 1000, b.s["stats"]["realized"], 6); self.assertLess(b.cash, 1000)

    def test_both_sides_merge_to_one_dollar(self):
        b = bot("a"); b.buy(M, 0, 20); b.buy(M, 1, 20)
        self.assertEqual(len(b.pos), 1)
        self.assertEqual(b.s["trades"][-1]["kind"], "MERGE"); self.assertLess(b.s["trades"][-1]["pnl"], 0)

    def test_resting_order_waits_for_its_queue(self):
        b = bot("a"); self.assertTrue(b.place(M, 0, .40, 50)); self.assertAlmostEqual(b.equity(), 1000)
        b.match([trade("y", "SELL", .40, 100)]); self.assertFalse(b.pos)             # the 100 ahead of us
        b.match([trade("y", "BUY", .40, 500, 20), trade("y", "SELL", .41, 500, 21)]); self.assertFalse(b.pos)
        b.match([trade("y", "SELL", .40, 20, 30)]); self.assertAlmostEqual(b.pos["y"]["shares"], 20)
        b.match([trade("n", "BUY", .61, 500, 40)]); self.assertAlmostEqual(b.pos["y"]["shares"], 50)  # through our price
        self.assertFalse(b.s["orders"]); self.assertAlmostEqual(b.cash, 1000 - 20)

    def test_crossing_order_is_refused_and_cancel_refunds(self):
        b = bot("a"); self.assertFalse(b.place(M, 0, .42, 10))
        b.place(M, 0, .39, 10); b.cancel(b.s["orders"][0]); self.assertAlmostEqual(b.cash, 1000)

    def test_basket_needs_real_profit(self):
        leg = lambda p: ([(p, 100)], .0, 1)
        self.assertIsNone(S.basket([leg(.5), leg(.5)], 900))                          # pays 1, costs 1
        n, cost, fees, profit = S.basket([leg(.5), leg(.45)], 900)
        self.assertAlmostEqual(profit, .05 * n); self.assertEqual(n, 100)
        self.assertIsNone(S.basket([([(.5, 3)], 0, 1), leg(.4)], 900))                # not enough shares

    def test_models(self):
        self.assertAlmostEqual(S.above(100, 100, .0001), .5, 3)
        self.assertGreater(S.above(100, 90, .05), .95)
        self.assertAlmostEqual(S.touch(100, 100, .05), 1.0)
        self.assertGreater(S.touch(100, 105, .05), S.above(100, 105, .05))
        self.assertEqual(S.bucket("74-75°F"), (73.5, 75.5, "F"))
        self.assertEqual(S.bucket("-10°C or below"), (-999.0, -9.5, "C"))
        self.assertEqual(S.bucket("-3°C"), (-3.5, -2.5, "C"))
        self.assertEqual(S.bucket("90°F or higher"), (89.5, 999.0, "F"))
        self.assertIsNone(S.bucket("Yes"))

    def test_direction(self):
        self.assertEqual(S.direction("Will Bitcoin reach $50,000 on December 18?", 0), 1)
        self.assertEqual(S.direction("Will Bitcoin dip to $40,000 on December 18?", 0), -1)
        self.assertEqual(S.direction("Will the price of Ethereum be above $1,500 on December 18?", 1), -1)
        self.assertEqual(S.coin_of("Will the price of Ethereum be above $1,500?"), "Ethereum")

    def test_edge_includes_fee(self):
        self.assertTrue(S.edge_picks([(M, .50)], .05))
        self.assertFalse(S.edge_picks([(M, .48)], .05))       # 6c before the fee, under 5c after it


    def test_oracle3_model_matches_their_package(self):
        import oracle3_ml   # reference value from oracle3 commit aab8fd7, serve.load_bundle().predict
        T = 1_800_000_000
        hist = [{"timestamp": T - 86400 * 10 + 10800 * (i - 1), "resolution_seconds": 10800, "price": .3 + .002 * i}
                for i in range(80)]
        row = oracle3_ml.features(hist, T - 86400 * 12, T + 86400 * 5, T, ["Politics"], "q", .46, .48, None)
        self.assertAlmostEqual(oracle3_ml.predict(row), 0.2661702332754967, 9)

if __name__ == "__main__":
    unittest.main()
