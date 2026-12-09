"""
Live Indian share market website.

    python backend/app.py    -> open http://127.0.0.1:5000

The web page lives in ../frontend/index.html; this server serves it and the /api routes.

Data comes from Yahoo Finance via yfinance (NSE/BSE quotes can lag a few minutes).
Responses are cached briefly so the site doesn't hammer Yahoo.
"""

import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import yfinance as yf
from flask import Flask, abort, jsonify, request, send_from_directory
from sklearn.metrics import roc_auc_score

import accounts
import security
from predict import build_features, load_prices, make_models

BASE = os.path.dirname(os.path.abspath(__file__))
FRONTEND = os.path.join(os.path.dirname(BASE), "frontend")
app = Flask(__name__, static_folder=FRONTEND, static_url_path="/static")
accounts.load_env()      # settings from .env, before anything reads them
security.init_app(app)   # security headers, request logs, error pages
accounts.init_app(app)   # log-in with SMS OTP, wallet via Razorpay, statements
import legal  # noqa: E402  (needs settings loaded by accounts.init_app)
app.register_blueprint(legal.bp)  # /privacy /terms /refunds /disclaimer /contact
import backup  # noqa: E402

INDICES = [
    ("^NSEI", "NIFTY 50"), ("^BSESN", "SENSEX"), ("^NSEBANK", "NIFTY Bank"),
    ("^CNXIT", "NIFTY IT"), ("^INDIAVIX", "India VIX"), ("USDINR=X", "USD / INR"),
]
STOCKS = [
    ("RELIANCE.NS", "Reliance Industries"), ("HDFCBANK.NS", "HDFC Bank"),
    ("ICICIBANK.NS", "ICICI Bank"), ("BHARTIARTL.NS", "Bharti Airtel"),
    ("TCS.NS", "Tata Consultancy"), ("INFY.NS", "Infosys"), ("SBIN.NS", "State Bank of India"),
    ("ITC.NS", "ITC"), ("LT.NS", "Larsen & Toubro"), ("HINDUNILVR.NS", "Hindustan Unilever"),
    ("KOTAKBANK.NS", "Kotak Mahindra Bank"), ("AXISBANK.NS", "Axis Bank"),
    ("BAJFINANCE.NS", "Bajaj Finance"), ("MARUTI.NS", "Maruti Suzuki"),
    ("SUNPHARMA.NS", "Sun Pharma"), ("TMPV.NS", "Tata Motors PV"),
]
NAMES = dict(INDICES + STOCKS)
RANGES = {  # range -> (period, interval, cache seconds)
    "1D": ("1d", "5m", 60), "5D": ("5d", "15m", 120), "1M": ("1mo", "1d", 900),
    "6M": ("6mo", "1d", 3600), "1Y": ("1y", "1d", 3600), "5Y": ("5y", "1wk", 3600),
}
TICKER_RE = re.compile(r"^[\^A-Z0-9.\-=&]{1,20}$")
IST = timezone(timedelta(hours=5, minutes=30))

_cache, _lock = {}, threading.Lock()


def cached(key, ttl, fn):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    value = fn()
    with _lock:
        _cache[key] = (time.time(), value)
    return value


def clean_ticker(raw):
    t = (raw or "").strip().upper()
    if t and not any(c in t for c in ".^="):
        t += ".NS"  # bare symbols like "TCS" mean NSE
    if not TICKER_RE.match(t):
        abort(400, "Invalid ticker")
    return t


def num(x, nd=2):
    return None if x is None or pd.isna(x) else round(float(x), nd)


def market_status():
    now = datetime.now(IST)
    open_t, close_t = now.replace(hour=9, minute=15, second=0), now.replace(hour=15, minute=30, second=0)
    is_open = now.weekday() < 5 and open_t <= now <= close_t
    return {"open": is_open, "ist": now.strftime("%d %b %Y, %H:%M IST")}


# --------------------------------------------------------------------- quotes
def fetch_quotes():
    """Latest price from 5-minute bars (Yahoo's daily bars for NSE can lag a day),
    previous close from daily bars, falling back to the prior session's last 5-minute bar."""
    tickers = [t for t, _ in INDICES + STOCKS]
    kw = dict(group_by="ticker", auto_adjust=False, progress=False, threads=True)
    intra = yf.download(tickers, period="5d", interval="5m", **kw)
    daily = yf.download(tickers, period="10d", interval="1d", **kw)
    out = {}
    for t in tickers:
        try:
            m = intra[t].dropna(subset=["Close"])
            d = daily[t]["Close"].dropna()
        except KeyError:
            continue
        if m.empty:
            continue
        day = m.index[-1].date()
        today = m[m.index.date == day]
        before = m[m.index.date < day]
        prior_daily = d[[ix.date() < day for ix in d.index]]
        if len(prior_daily):
            prev = prior_daily.iloc[-1]
        elif len(before):
            prev = before["Close"].iloc[-1]
        else:
            continue
        price, dp = today["Close"].iloc[-1], 4 if t.endswith("=X") else 2
        out[t] = {
            "ticker": t, "name": NAMES.get(t, t),
            "price": num(price, dp), "change": num(price - prev, dp),
            "pct": num((price / prev - 1) * 100), "prev_close": num(prev, dp),
            "open": num(today["Open"].iloc[0]), "high": num(today["High"].max()),
            "low": num(today["Low"].min()), "volume": int(today["Volume"].fillna(0).sum()),
            "date": day.isoformat(),
        }
    return {
        "indices": [out[t] for t, _ in INDICES if t in out],
        "stocks": [out[t] for t, _ in STOCKS if t in out],
        "fetched": datetime.now(IST).strftime("%H:%M:%S IST"),
        "market": market_status(),
    }


@app.get("/api/quotes")
def quotes():
    data = cached("quotes", 30, fetch_quotes)
    data["market"] = market_status()
    return jsonify(data)


# -------------------------------------------------------------------- history
@app.get("/api/history")
def history():
    t = clean_ticker(request.args.get("ticker", "^NSEI"))
    rng = request.args.get("range", "1D")
    if rng not in RANGES:
        abort(400, "Invalid range")
    period, interval, ttl = RANGES[rng]

    def load():
        h = yf.Ticker(t).history(period=period, interval=interval, auto_adjust=False)
        if h.empty:
            return None
        h = h.dropna(subset=["Close"])
        info = {"ticker": t, "name": NAMES.get(t, t), "range": rng, "intraday": interval.endswith("m"),
                "points": [[int(ts.timestamp() * 1000), round(float(c), 4)]
                           for ts, c in zip(h.index, h["Close"])]}
        # Previous close gives the 1D chart its reference line.
        if rng == "1D":
            d = yf.Ticker(t).history(period="5d", interval="1d", auto_adjust=False)["Close"].dropna()
            day = h.index[-1].date()
            prior = d[[ix.date() < day for ix in d.index]]
            info["prev_close"] = num(prior.iloc[-1], 4) if len(prior) else None
        return info

    data = cached(f"hist:{t}:{rng}", ttl, load)
    if data is None:
        abort(404, f"No data for {t}")
    return jsonify(data)


# ----------------------------------------------------------------- prediction
def run_model(t):
    prices = load_prices(t, "2007-01-01")
    feats = build_features(prices)
    nxt = prices["Close"].pct_change().shift(-1)
    data = feats.join(nxt.rename("next_ret")).replace([np.inf, -np.inf], np.nan).dropna()
    data["target"] = (data["next_ret"] > 0).astype(int)
    X, y = data[feats.columns], data["target"]
    latest = feats.replace([np.inf, -np.inf], np.nan).dropna().iloc[[-1]]
    if len(X) < 252 * 5:
        abort(422, "Not enough history to test a model on this ticker (needs about 6 years)")

    # Yearly walk-forward test: every prediction is for days the model never saw.
    probs = pd.Series(np.nan, index=X.index)
    for start in range(252 * 4, len(X), 252):
        m = make_models()["Gradient boosting"].fit(X.iloc[:start], y.iloc[:start])
        probs.iloc[start:start + 252] = m.predict_proba(X.iloc[start:start + 252])[:, 1]
    probs = probs.dropna()
    yt = y.loc[probs.index]

    model = make_models()["Gradient boosting"].fit(X, y)
    p_up = float(model.predict_proba(latest[X.columns])[0, 1])
    return {
        "ticker": t, "name": NAMES.get(t, t), "p_up": round(p_up, 4),
        "as_of": latest.index[0].strftime("%d %b %Y"),
        "test_from": probs.index[0].strftime("%Y"), "test_days": int(len(probs)),
        "accuracy": round(float(((probs > 0.5) == yt).mean()), 4),
        "base_rate": round(float(yt.mean()), 4),
        "auc": round(float(roc_auc_score(yt, probs)), 4),
    }


@app.get("/api/predict")
def predict():
    t = clean_ticker(request.args.get("ticker", "^NSEI"))
    return jsonify(cached(f"pred:{t}", 6 * 3600, lambda: run_model(t)))


# Errors: JSON for /api, a friendly page otherwise (see security.py).


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/account")
def account_page():
    return send_from_directory(app.static_folder, "account.html")


@app.get("/healthz")
def healthz():
    """For the hosting provider: 200 when the site and its database answer."""
    con = accounts.connect()
    try:
        con.execute("SELECT 1").fetchone()
    finally:
        con.close()
    return jsonify({"ok": True})


@app.get("/favicon.ico")
def favicon():
    return send_from_directory(app.static_folder, "favicon.svg", mimetype="image/svg+xml", max_age=86400)


if __name__ == "__main__":
    from waitress import serve
    port = int(os.environ.get("PORT", 5000))
    host = os.environ.get("HOST", "127.0.0.1")
    backup.start_scheduler()  # daily backups while the site runs (only when served, not in tests)
    print(f"Live market site running at http://{host}:{port}  (Ctrl+C to stop)")
    serve(app, host=host, port=port, threads=8)
