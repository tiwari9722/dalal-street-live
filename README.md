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
& $py backend\predict.py --horizon 5            # predict a week ahead instead of the next day
& $py backend\predict.py --market               # add India VIX, USD/INR and S&P 500 signals
```

### What the tests found (NIFTY 50, 2012–2026, walk-forward)

| Setup | Model accuracy | Always guess "up" |
|---|---|---|
| Next day, price signals | 54.3% | 53.5% |
| Next day, + market data | 53.9% | 53.5% |
| 1 week ahead | 53.3% | 56.9% |
| 1 month ahead | 54.7% | 61.7% |

Longer horizons and market-wide data did not help. On days when the model is confident
(P ≥ 0.60) it is right about 59% of the time, but always guessing "up" on those same days
scores about 57–59%, so the extra edge is only 1–2 points.

## API

| Route | Returns |
|---|---|
| `/api/quotes` | Latest prices for the indices and the watchlist; cached 30 s |
| `/api/history?ticker=TCS&range=1D` | Chart points; ranges 1D, 5D, 1M, 6M, 1Y, 5Y |
| `/api/predict?ticker=^NSEI` | Chance of a higher next close, with walk-forward test accuracy; cached 6 h |

## Customer accounts (`/account`)

Sign-up and log-in use a 6-digit PIN, then a one-time code sent by SMS (2-step). Money is added
through Razorpay (UPI, net banking, cards) and credited only after the server confirms the payment
with Razorpay. Withdrawals are recorded as "Pending payout". Every debit and credit appears in the
customer's statement and Excel file; emails in `ADMIN_EMAILS` also see all customers and can
export them to Excel.

Set-up: copy `.env.example` to `.env` and fill in the keys (`.env` is never uploaded).

| Setting | Where to get it |
|---|---|
| `OTP_PROVIDER=console` | Testing: the code is printed in the server window, no SMS |
| `OTP_PROVIDER=twilio` + `TWILIO_*` | console.twilio.com → Verify → create a service |
| `OTP_PROVIDER=msg91` + `MSG91_*` | msg91.com → OTP; needs a DLT-registered sender ID and template |
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` | dashboard.razorpay.com → Test mode → API keys (`rzp_test_…`) |
| `RAZORPAY_WEBHOOK_SECRET` | Razorpay → Webhooks, URL `https://your-site/api/webhooks/razorpay`, events `payment.captured`, `order.paid` (needs a public URL) |

**Security and logs** (`backend/security.py`). Every page gets a strict Content-Security-Policy
(only this site, Google Fonts and Razorpay; inline scripts allowed by exact hash), no-framing,
no-sniffing and referrer headers, HSTS in production, and `no-store` on `/api`. Each request is
logged with an id, time and status; crashes are logged with a traceback and the visitor sees a
reference number instead of internals. Log-ins, wrong PINs or codes, PIN resets, payments,
withdrawals and exports go to an audit log (`dsl.audit`). PINs, codes, phone numbers and emails are
never logged. Logs: console, plus `data/logs/app.log` unless `LOG_TO_FILE=0`. Behind a proxy (Render)
set `TRUSTED_PROXIES=1` so rate limits use the real visitor address.

**Backups** (`backend/backup.py`). While the site runs it saves a backup of all customer data every
`BACKUP_EVERY_HOURS` (24) into `data/backups`, keeping the newest `BACKUP_KEEP` (14). Each one is read
back and checked (all rows present, every statement adds up to its balance) and, with `BACKUP_KEY`
set, encrypted. Staff can download a fresh backup on the account page. Restore into an empty database:

    python backend/restore_backup.py data/backups/<file>            # --check only verifies
    python backend/restore_backup.py <file> --to "postgresql://..."

Keep `BACKUP_KEY` in a safe place separate from the backups; without it they can't be restored.
Online, backups saved on the server's own disk vanish when it restarts, so also use the hosting
provider's database backups.

**Database.** On your PC customer data is kept in `data/app.db` (SQLite), which is never uploaded
to GitHub. Online, set `DATABASE_URL` to a PostgreSQL address and the same code uses PostgreSQL
(tables are created automatically). To move existing local data there once:

    python backend/migrate_to_postgres.py "postgresql://user:password@host:5432/dbname"

It refuses to run if the target already has customers, and checks every balance after copying.
Balance changes are locked in the database, so they stay correct with several servers running.

| Route | Does |
|---|---|
| `POST /api/auth/register`, `/api/auth/login` | Check details or PIN, send the OTP |
| `POST /api/auth/verify`, `/api/auth/resend`, `/api/auth/logout` | Finish log-in with the code |
| `GET /api/me`, `/api/statement`, `/api/statement.xlsx` | Account, statement, Excel |
| `POST /api/bank`, `/api/wallet/order`, `/api/wallet/confirm`, `/api/wallet/withdraw` | Bank, add money, withdraw |
| `POST /api/webhooks/razorpay` | Razorpay payment notifications |
| `GET /api/admin/customers`, `/api/admin/customers.xlsx` | Staff only |

## Notes

- Prices come from Yahoo Finance and can be delayed by up to 15 minutes.
- The model is tested walk-forward (retrained on past data only). Daily direction is close to
  random, so it barely beats always guessing "up". This is a learning project, not financial advice.
