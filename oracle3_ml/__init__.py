"""Oracle3's calibrated-probability model (LightGBM + isotonic), served for Polymarket markets.

Mirrors oracle3/ml/serve.py: same feature code, same displayed-price rule, same 3-hour price
history, bundle files checked against the hashes in manifest.json before loading.
"""
import hashlib
import json
import os

import numpy as np

from .features import FEATURES, Bars, displayed_prices, snapshot_features
from .taxonomy import polymarket_category

BUNDLE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bundle")
POLY_BUCKET_S = 10800
_model = None


def load():
    global _model
    if _model is None:
        import lightgbm as lgb
        man = json.load(open(os.path.join(BUNDLE, "manifest.json")))
        for name, digest in man["files"].items():
            with open(os.path.join(BUNDLE, name), "rb") as f:
                if hashlib.sha256(f.read()).hexdigest() != digest:
                    raise ValueError(f"{name} does not match its manifest hash")
        iso = json.load(open(os.path.join(BUNDLE, "isotonic.json")))
        _model = (lgb.Booster(model_file=os.path.join(BUNDLE, "model.txt")),
                  np.asarray(iso["x"], float), np.asarray(iso["y"], float))
    return _model


def display_price(bid, ask, last):
    f = lambda v: np.nan if v is None else float(v)
    out = displayed_prices(np.array([f(bid)]), np.array([f(ask)]), np.array([f(last)]))[0]
    return float(out) if np.isfinite(out) else None


def features(history, open_ts, end_ts, now, tags, question, bid, ask, last):
    """history = Data API v2 prices-history points for the YES token."""
    pts = [p for p in history if int(p.get("resolution_seconds") or 0) > 0
           and int(p["timestamp"]) + int(p["resolution_seconds"]) <= now]
    bars = Bars.from_prices([int(p["timestamp"]) + int(p["resolution_seconds"]) for p in pts],
                            [float(p["price"]) for p in pts])
    price = display_price(bid, ask, last)
    if price is None:
        return None
    return snapshot_features(bars, open_ts, end_ts, now, "polymarket",
                             polymarket_category(tags, question), current_price=price)


def predict(row):
    """Calibrated chance that YES wins."""
    booster, ix, iy = load()
    x = np.array([[row.get(f, np.nan) for f in FEATURES]], dtype=float)
    raw = float(booster.predict(x)[0])
    return min(max(float(np.interp(raw, ix, iy)), 1e-4), 1 - 1e-4)
