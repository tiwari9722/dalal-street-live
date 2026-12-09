"""
Share market direction model: predicts whether the next trading day's close
will be higher than today's close.

Usage:
    python predict.py                      # NIFTY 50 (^NSEI)
    python predict.py --ticker RELIANCE.NS
    python predict.py --ticker TCS.NS --start 2012-01-01

What it does:
  1. Downloads daily price history from Yahoo Finance.
  2. Builds technical features using only information available at each day's close.
  3. Runs a walk-forward test: the model is retrained every quarter on all past
     data and only ever predicts days it has not seen. This is the honest way to
     test a market model; a random train/test split leaks the future.
  4. Compares the model against simple baselines and a buy-and-hold strategy.
  5. Retrains on all data and prints the prediction for the next trading day.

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


# --------------------------------------------------------------------------- data
def load_prices(ticker: str, start: str) -> pd.DataFrame:
    df = yf.download(ticker, start=start, auto_adjust=True, progress=False)
    if df.empty:
        raise SystemExit(f"No data returned for {ticker}. Check the ticker symbol.")
    if isinstance(df.columns, pd.MultiIndex):  # newer yfinance returns (field, ticker)
        df.columns = df.columns.get_level_values(0)
    df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
    df = df[df["Close"] > 0]
    return df


# ----------------------------------------------------------------------- features
def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    return 100 - 100 / (1 + rs)


def build_features(df: pd.DataFrame) -> pd.DataFrame:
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


def walk_forward(X, y, min_train=TRADING_DAYS * 4, step=63):
    """Expanding-window walk-forward. Returns out-of-sample probabilities per model."""
    probs = {name: pd.Series(np.nan, index=X.index) for name in make_models()}
    for start in range(min_train, len(X), step):
        end = min(start + step, len(X))
        X_tr, y_tr = X.iloc[:start], y.iloc[:start]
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


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ticker", default="^NSEI", help="Yahoo ticker, e.g. ^NSEI, RELIANCE.NS, TCS.NS")
    ap.add_argument("--start", default="2007-01-01")
    ap.add_argument("--cost", type=float, default=0.0005,
                    help="cost per position change as a fraction (default 0.05%%)")
    args = ap.parse_args()
    os.makedirs(OUT_DIR, exist_ok=True)

    print(f"Downloading {args.ticker} from {args.start} ...")
    prices = load_prices(args.ticker, args.start)
    feats = build_features(prices)

    next_ret = prices["Close"].pct_change().shift(-1)  # return from today's close to tomorrow's
    target = (next_ret > 0).astype(int)

    data = feats.join(next_ret.rename("next_ret")).join(target.rename("target"))
    latest_features = feats.dropna().iloc[[-1]]  # today's row, whose outcome is unknown
    data = data.replace([np.inf, -np.inf], np.nan).dropna()
    X, y = data[feats.columns], data["target"]
    print(f"{len(X)} usable trading days, {X.shape[1]} features, "
          f"{X.index[0].date()} to {X.index[-1].date()}")

    probs = walk_forward(X, y)
    test_idx = next(iter(probs.values())).index
    y_test, r_test = y.loc[test_idx], data.loc[test_idx, "next_ret"]
    base_rate = y.loc[test_idx].mean()

    print(f"\nOut-of-sample test: {test_idx[0].date()} to {test_idx[-1].date()} "
          f"({len(test_idx)} days)")
    print(f"Up days in test period: {base_rate:.1%}  <- 'always predict up' scores this\n")
    print(f"{'Model':<22}{'Accuracy':>10}{'ROC AUC':>10}")
    print(f"{'Always up (baseline)':<22}{base_rate:>10.3f}{0.5:>10.3f}")
    for name, p in probs.items():
        print(f"{name:<22}{accuracy_score(y_test, p > 0.5):>10.3f}{roc_auc_score(y_test, p):>10.3f}")

    # Trading simulation: be invested tomorrow only when the model says up is more likely.
    results = {"Buy and hold": strategy_stats(r_test)}
    for name, p in probs.items():
        position = (p > 0.5).astype(float)
        trades = position.diff().abs().fillna(position.iloc[0])
        results[name] = strategy_stats(position * r_test - trades * args.cost)

    print(f"\n{'Strategy':<22}{'CAGR':>9}{'Sharpe':>9}{'Max DD':>9}")
    for name, s in results.items():
        print(f"{name:<22}{s['CAGR']:>9.1%}{s['Sharpe']:>9.2f}{s['Max drawdown']:>9.1%}")

    fig, ax = plt.subplots(figsize=(11, 5.5))
    for name, s in results.items():
        ax.plot(s["equity"], label=name, linewidth=2 if name == "Buy and hold" else 1.4)
    ax.set_yscale("log")
    ax.set_title(f"{args.ticker}: out-of-sample growth of 1 (log scale, after {args.cost:.2%} costs)")
    ax.grid(alpha=0.3)
    ax.legend()
    safe = args.ticker.replace("^", "").replace(".", "_")
    chart = os.path.join(OUT_DIR, f"{safe}_backtest.png")
    fig.tight_layout()
    fig.savefig(chart, dpi=120)

    # Final model on all history -> prediction for the next trading day.
    print(f"\nPrediction for the trading day after {latest_features.index[0].date()}:")
    for name, model in make_models().items():
        model.fit(X, y)
        p_up = model.predict_proba(latest_features[X.columns])[0, 1]
        print(f"  {name:<22} P(up) = {p_up:.1%}  -> {'UP' if p_up > 0.5 else 'DOWN'}")

    print(f"\nChart saved: {chart}")
    print("Reminder: a model that does not clearly beat the baselines above has no real edge.")


if __name__ == "__main__":
    main()
