"""
Share market direction model: predicts whether the close HORIZON trading days ahead
will be higher than today's close.

Usage:
    python predict.py                              # NIFTY 50, next day
    python predict.py --horizon 5                  # one week ahead
    python predict.py --horizon 20 --ticker RELIANCE.NS
    python predict.py --market                     # add India VIX, USD/INR and S&P 500 signals

What it does:
  1. Downloads daily price history from Yahoo Finance.
  2. Builds technical signals from the stock's own prices and, with --market,
     market-wide signals: India VIX, the dollar-rupee rate and the S&P 500.
     Every signal uses only information available at that day's Indian close:
     US and currency moves come from the previous session, never the same night.
  3. Runs a walk-forward test: the model is retrained every quarter on past data only,
     with a gap of HORIZON days so no training label overlaps the test period.
  4. Compares accuracy with "always guess up", shows how accuracy changes when the model
     acts only on confident calls, and simulates trading against buy and hold.
  5. Retrains on all data and prints the current prediction.

This is a learning/research tool, not financial advice.
"""

import argparse
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import yfinance as yf
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")
TRADING_DAYS = 252
MARKET = {"vix": "^INDIAVIX", "usdinr": "USDINR=X", "spx": "^GSPC"}


# --------------------------------------------------------------------------- data
def load_prices(ticker: str, start: str) -> pd.DataFrame:
    df = yf.download(ticker, start=start, auto_adjust=True, progress=False)
    if df.empty:
        raise SystemExit(f"No data returned for {ticker}. Check the ticker symbol.")
    if isinstance(df.columns, pd.MultiIndex):  # newer yfinance returns (field, ticker)
        df.columns = df.columns.get_level_values(0)
    df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
    df = df[df["Close"] > 0]
    df.index = pd.DatetimeIndex(df.index).tz_localize(None).normalize()
    return df


def load_closes(tickers: dict, start: str) -> dict:
    out = {}
    for key, t in tickers.items():
        df = yf.download(t, start=start, auto_adjust=True, progress=False)
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        s = df["Close"].dropna()
        s.index = pd.DatetimeIndex(s.index).tz_localize(None).normalize()
        out[key] = s[s > 0]
    return out


# ----------------------------------------------------------------------- features
def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    return 100 - 100 / (1 + rs)


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    """Signals from the stock's own price history."""
    c = df["Close"]
    ret = c.pct_change()
    f = pd.DataFrame(index=df.index)

    for n in (1, 2, 5, 10, 20, 60):
        f[f"ret_{n}d"] = c.pct_change(n)
    for n in (5, 10, 20, 50, 200):
        f[f"close_vs_sma{n}"] = c / c.rolling(n).mean() - 1
    for n in (5, 20, 60):
        f[f"vol_{n}d"] = ret.rolling(n).std()
    f["vol_ratio_5_60"] = f["vol_5d"] / f["vol_60d"]

    f["rsi_14"] = rsi(c, 14) / 100
    ema12, ema26 = c.ewm(span=12, adjust=False).mean(), c.ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26
    f["macd_hist"] = (macd - macd.ewm(span=9, adjust=False).mean()) / c

    f["range_pct"] = (df["High"] - df["Low"]) / c
    f["close_in_range"] = (c - df["Low"]) / (df["High"] - df["Low"]).replace(0, np.nan)
    f["gap"] = df["Open"] / c.shift(1) - 1
    f["dist_52w_high"] = c / c.rolling(TRADING_DAYS).max() - 1
    f["dist_52w_low"] = c / c.rolling(TRADING_DAYS).min() - 1
    f["up_days_10"] = (ret > 0).rolling(10).mean()

    # Index volume on Yahoo is often missing/zero in early years; only use it if reliable.
    vol = df["Volume"].replace(0, np.nan)
    if vol.notna().mean() > 0.9:
        f["volume_vs_20d"] = np.log(vol / vol.rolling(20).mean())

    f["dow"] = df.index.day_of_week
    return f


def prior_session(series: pd.Series, dates: pd.DatetimeIndex) -> pd.Series:
    """Value from the latest session strictly before each date (known at India's close)."""
    left = pd.DataFrame({"date": dates})
    right = series.rename("v").rename_axis("date").reset_index().sort_values("date")
    merged = pd.merge_asof(left, right, on="date", allow_exact_matches=False)
    return pd.Series(merged["v"].to_numpy(), index=dates)


def market_features(index: pd.DatetimeIndex, start: str) -> pd.DataFrame:
    """Market-wide signals aligned to the stock's trading days."""
    m = load_closes(MARKET, start)
    f = pd.DataFrame(index=index)

    # India VIX closes with the Indian market, so the same day's value is known.
    vix = m["vix"].reindex(index).ffill(limit=3)
    f["vix"] = vix
    f["vix_chg_5d"] = np.log(vix / vix.shift(5))
    f["vix_vs_60d"] = vix / vix.rolling(60).mean() - 1

    # S&P 500 and USD/INR close after India does: use the previous session only.
    spx, fx = m["spx"], m["usdinr"]
    for name, s, windows in (("spx", spx, (1, 5, 20)), ("usdinr", fx, (1, 5, 20))):
        for n in windows:
            f[f"{name}_ret_{n}d"] = prior_session(s.pct_change(n), index)
    f["spx_vs_sma50"] = prior_session(spx / spx.rolling(50).mean() - 1, index)
    f["spx_vol_20d"] = prior_session(spx.pct_change().rolling(20).std(), index)
    return f


# -------------------------------------------------------------------- walk-forward
def make_models():
    return {
        "Logistic regression": make_pipeline(
            StandardScaler(), LogisticRegression(C=0.1, max_iter=2000)
        ),
        "Gradient boosting": HistGradientBoostingClassifier(
            max_depth=3, learning_rate=0.03, max_iter=200,
            min_samples_leaf=100, l2_regularization=1.0, random_state=0,
        ),
    }


def walk_forward(X, y, horizon=1, min_train=TRADING_DAYS * 4, step=63):
    """Expanding-window walk-forward with a gap of `horizon` days between train and test,
    so no training label looks into the test period. Returns out-of-sample probabilities."""
    probs = {name: pd.Series(np.nan, index=X.index) for name in make_models()}
    for start in range(min_train, len(X), step):
        end = min(start + step, len(X))
        cut = start - horizon
        X_tr, y_tr = X.iloc[:cut], y.iloc[:cut]
        X_te = X.iloc[start:end]
        for name, model in make_models().items():
            model.fit(X_tr, y_tr)
            probs[name].iloc[start:end] = model.predict_proba(X_te)[:, 1]
    return {k: v.dropna() for k, v in probs.items()}


# ---------------------------------------------------------------------- evaluation
def strategy_stats(daily_ret: pd.Series) -> dict:
    equity = (1 + daily_ret).cumprod()
    years = len(daily_ret) / TRADING_DAYS
    cagr = equity.iloc[-1] ** (1 / years) - 1
    sharpe = np.sqrt(TRADING_DAYS) * daily_ret.mean() / daily_ret.std()
    max_dd = (equity / equity.cummax() - 1).min()
    return {"CAGR": cagr, "Sharpe": sharpe, "Max drawdown": max_dd, "equity": equity}


def prepare(ticker, start, horizon, use_market):
    """Features, target and returns, aligned and cleaned. Also returns the latest feature row."""
    prices = load_prices(ticker, start)
    feats = build_features(prices)
    if use_market:
        feats = feats.join(market_features(prices.index, start))
    close = prices["Close"]
    fwd = close.shift(-horizon) / close - 1          # what we predict
    next_ret = close.pct_change().shift(-1)          # what a daily trader earns
    feats = feats.replace([np.inf, -np.inf], np.nan)
    latest = feats.dropna().iloc[[-1]]
    data = feats.join(fwd.rename("fwd")).join(next_ret.rename("next_ret")).dropna()
    data["target"] = (data["fwd"] > 0).astype(int)
    return data, list(feats.columns), latest


def confidence_table(p, y):
    rows = []
    for thr in (0.50, 0.55, 0.60, 0.65):
        mask = (p - 0.5).abs() >= thr - 0.5 if thr > 0.5 else pd.Series(True, index=p.index)
        if mask.sum() < 30:
            rows.append((thr, mask.mean(), np.nan, int(mask.sum())))
            continue
        acc = ((p[mask] > 0.5).astype(int) == y[mask]).mean()
        rows.append((thr, mask.mean(), acc, int(mask.sum())))
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ticker", default="^NSEI", help="Yahoo ticker, e.g. ^NSEI, RELIANCE.NS, TCS.NS")
    ap.add_argument("--start", default="2007-01-01")
    ap.add_argument("--horizon", type=int, default=1, help="trading days ahead to predict (default 1)")
    ap.add_argument("--market", action="store_true",
                    help="add India VIX, USD/INR and S&P 500 signals (tested: no gain for NIFTY)")
    ap.add_argument("--confidence", type=float, default=0.55,
                    help="probability needed to act in the 'confident only' strategy (default 0.55)")
    ap.add_argument("--cost", type=float, default=0.0005,
                    help="cost per position change as a fraction (default 0.05%%)")
    args = ap.parse_args()
    os.makedirs(OUT_DIR, exist_ok=True)
    h = args.horizon

    print(f"Downloading {args.ticker}{' and market data' if args.market else ''} from {args.start} ...")
    data, cols, latest = prepare(args.ticker, args.start, h, args.market)
    X, y = data[cols], data["target"]
    print(f"{len(X)} usable trading days, {len(cols)} signals, "
          f"{X.index[0].date()} to {X.index[-1].date()}; predicting {h} day(s) ahead")

    probs = walk_forward(X, y, horizon=h)
    test_idx = next(iter(probs.values())).index
    y_test, r_test = y.loc[test_idx], data.loc[test_idx, "next_ret"]
    base_rate = y_test.mean()

    print(f"\nOut-of-sample test: {test_idx[0].date()} to {test_idx[-1].date()} ({len(test_idx)} days)")
    print(f"Higher after {h} day(s) in test period: {base_rate:.1%}  <- 'always guess up' scores this\n")
    print(f"{'Model':<22}{'Accuracy':>10}{'Edge':>8}{'ROC AUC':>10}")
    print(f"{'Always up (baseline)':<22}{base_rate:>10.3f}{0:>+8.3f}{0.5:>10.3f}")
    for name, p in probs.items():
        acc = accuracy_score(y_test, p > 0.5)
        print(f"{name:<22}{acc:>10.3f}{acc - base_rate:>+8.3f}{roc_auc_score(y_test, p):>10.3f}")

    print("\nAccuracy when acting only on confident calls (gradient boosting):")
    print(f"{'Needs P >=':>12}{'Days acted':>12}{'Accuracy':>10}")
    for thr, cov, acc, n in confidence_table(probs["Gradient boosting"], y_test):
        acc_s = f"{acc:>10.3f}" if not np.isnan(acc) else f"{'too few':>10}"
        print(f"{thr:>12.2f}{cov:>11.0%} {acc_s}   ({n} days)")

    # Trading simulation: invested tomorrow only when the model favours a rise.
    results = {"Buy and hold": strategy_stats(r_test)}

    def run(position):
        trades = position.diff().abs().fillna(position.iloc[0])
        return strategy_stats(position * r_test - trades * args.cost)

    for name, p in probs.items():
        results[name] = run((p > 0.5).astype(float))
    gb = probs["Gradient boosting"]
    # Confident-only: stay invested by default, step aside only on a confident "down" call.
    results[f"GB, exit if P(up)<{1 - args.confidence:.2f}"] = run((gb >= 1 - args.confidence).astype(float))

    print(f"\n{'Strategy':<26}{'CAGR':>9}{'Sharpe':>9}{'Max DD':>9}")
    for name, s in results.items():
        print(f"{name:<26}{s['CAGR']:>9.1%}{s['Sharpe']:>9.2f}{s['Max drawdown']:>9.1%}")

    fig, ax = plt.subplots(figsize=(11, 5.5))
    for name, s in results.items():
        ax.plot(s["equity"], label=name, linewidth=2 if name == "Buy and hold" else 1.4)
    ax.set_yscale("log")
    ax.set_title(f"{args.ticker}, {h}-day model: out-of-sample growth of 1 "
                 f"(log scale, after {args.cost:.2%} costs)")
    ax.grid(alpha=0.3)
    ax.legend()
    safe = args.ticker.replace("^", "").replace(".", "_")
    chart = os.path.join(OUT_DIR, f"{safe}_h{h}_backtest.png")
    fig.tight_layout()
    fig.savefig(chart, dpi=120)

    print(f"\nPrediction: will the close {h} trading day(s) after {latest.index[0].date()} be higher?")
    for name, model in make_models().items():
        model.fit(X, y)
        p_up = model.predict_proba(latest[cols])[0, 1]
        print(f"  {name:<22} P(up) = {p_up:.1%}  -> {'UP' if p_up > 0.5 else 'DOWN'}")

    print(f"\nChart saved: {chart}")
    print("Reminder: a model that does not clearly beat the baselines above has no real edge.")


if __name__ == "__main__":
    main()
