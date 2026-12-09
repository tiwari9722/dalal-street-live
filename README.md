# Dalal Street Live

Live Indian share market website (NIFTY 50, SENSEX, sector indices, large NSE stocks) with
interactive charts and a next-day up/down model.

Source: https://github.com/tiwari9722/dalal-street-live

## Folders

```
stock-prediction/
├── backend/                 everything that runs on the server
│   ├── app.py               web server: /api/quotes, /api/history, /api/predict, serves the page
│   ├── predict.py           the prediction model (also runs on its own as a backtest)
│   ├── requirements.txt     Python libraries
│   └── output/              backtest charts (not uploaded to GitHub)
├── frontend/
│   └── index.html           the web page
├── render.yaml              hosting setup for Render
└── README.md
```

## Run on your PC

```powershell
$py = "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
& $py -m pip install -r backend\requirements.txt
& $py backend\app.py                       # then open http://127.0.0.1:5000
```

Backtest the model from the command line:

```powershell
& $py backend\predict.py                        # NIFTY 50
& $py backend\predict.py --ticker RELIANCE.NS   # any NSE stock: add .NS (BSE: .BO)
```

## API

| Route | Returns |
|---|---|
| `/api/quotes` | Latest prices for the indices and the watchlist; cached 30 s |
| `/api/history?ticker=TCS&range=1D` | Chart points; ranges 1D, 5D, 1M, 6M, 1Y, 5Y |
| `/api/predict?ticker=^NSEI` | Chance of a higher next close, with walk-forward test accuracy; cached 6 h |

## Notes

- Prices come from Yahoo Finance and can be delayed by up to 15 minutes.
- The model is tested walk-forward (retrained on past data only). Daily direction is close to
  random, so it barely beats always guessing "up". This is a learning project, not financial advice.
