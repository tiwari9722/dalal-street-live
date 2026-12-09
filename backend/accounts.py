"""
Customer accounts for the live site.

  * sign-up and log-in: 6-digit PIN, then a one-time code sent by SMS to the mobile (2-step)
  * wallet: money added through Razorpay (UPI, net banking, cards), verified with Razorpay before
    it is credited; withdrawals recorded as pending payout requests
  * statement: every debit and credit with a running balance, as JSON and as Excel
  * admin: customers list and an all-customers Excel file, for emails listed in ADMIN_EMAILS

Data lives in data/app.db (SQLite; never committed). Amounts are whole paise.
"""

import hashlib
import hmac
import io
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Blueprint, abort, jsonify, request, send_file, session
from werkzeug.security import check_password_hash, generate_password_hash

import db
import security
from security import audit
from providers import ProviderError, Razorpay, new_code, otp_provider, webhook_signature_ok

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IST = timezone(timedelta(hours=5, minutes=30))
bp = Blueprint("accounts", __name__)

OTP_TTL, OTP_TRIES, RESEND_WAIT, MAX_SENDS = 300, 3, 30, 4
PIN_TRIES, LOCK_SECONDS = 5, 15 * 60
MIN_ADD, MAX_ADD = 10_00, 2_00_000_00  # ₹10 to ₹2,00,000, in paise
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z .'\-]{1,59}$")
EMAIL_RE = re.compile(r"^[^\s@]{1,64}@[^\s@]+\.[^\s@]{2,}$")
PHONE_RE = re.compile(r"^[6-9]\d{9}$")
# Banks in India that hold savings accounts, grouped as the RBI classifies them. Banks not listed
# (regional rural "Gramin" banks, smaller co-operative banks) use "Other bank" and type the name.
# Paytm Payments Bank is left out: since March 2024 the RBI bars it from taking new credits, so
# withdrawals to it would fail.
BANK_GROUPS = {
    "Public sector banks": [
        "State Bank of India", "Bank of Baroda", "Bank of India", "Bank of Maharashtra", "Canara Bank",
        "Central Bank of India", "Indian Bank", "Indian Overseas Bank", "Punjab & Sind Bank",
        "Punjab National Bank", "UCO Bank", "Union Bank of India"],
    "Private sector banks": [
        "Axis Bank", "Bandhan Bank", "City Union Bank", "CSB Bank", "DCB Bank", "Dhanlaxmi Bank", "Federal Bank",
        "HDFC Bank", "ICICI Bank", "IDBI Bank", "IDFC FIRST Bank", "IndusInd Bank", "Jammu & Kashmir Bank",
        "Karnataka Bank", "Karur Vysya Bank", "Kotak Mahindra Bank", "Nainital Bank", "RBL Bank",
        "South Indian Bank", "Tamilnad Mercantile Bank", "Yes Bank"],
    "Small finance banks": [
        "AU Small Finance Bank", "Capital Small Finance Bank", "Equitas Small Finance Bank", "ESAF Small Finance Bank",
        "Jana Small Finance Bank", "North East Small Finance Bank (slice)", "Shivalik Small Finance Bank",
        "Suryoday Small Finance Bank", "Ujjivan Small Finance Bank", "Unity Small Finance Bank",
        "Utkarsh Small Finance Bank"],
    "Payments banks": [
        "Airtel Payments Bank", "Fino Payments Bank", "India Post Payments Bank", "Jio Payments Bank",
        "NSDL Payments Bank"],
    "Foreign banks in India": [
        "Barclays Bank", "DBS Bank India", "Deutsche Bank", "HSBC", "Standard Chartered Bank"],
    "Co-operative banks": [
        "Abhyudaya Co-operative Bank", "Bharat Co-operative Bank (Mumbai)", "Cosmos Co-operative Bank",
        "Janata Sahakari Bank (Pune)", "Kalupur Commercial Co-operative Bank", "NKGSB Co-operative Bank",
        "Saraswat Co-operative Bank", "SVC Co-operative Bank", "TJSB Sahakari Bank"],
    "Not listed": ["Other bank"],
}
BANKS = [b for group in BANK_GROUPS.values() for b in group]
OTHER_BANK_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 .&'()\-]{2,59}$")

_money = threading.Lock()  # one balance change at a time


# ------------------------------------------------------------------ settings
def load_env():
    """Read KEY=VALUE lines from the project's .env file into the environment (if present)."""
    path = os.path.join(ROOT, ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def data_dir():
    d = os.path.join(ROOT, "data")
    os.makedirs(d, exist_ok=True)
    return d


def secret_key():
    key = os.environ.get("SECRET_KEY", "").strip()
    if key:
        return key
    if os.environ.get("APP_ENV") == "production":
        raise RuntimeError("Set SECRET_KEY in the environment for production.")
    path = os.path.join(data_dir(), "dev_secret_key")
    if not os.path.exists(path):
        with open(path, "w") as fh:
            fh.write(secrets.token_hex(32))
    return open(path).read().strip()


def admins():
    return {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}


# ------------------------------------------------------------------ database
connect = db.connect  # SQLite on this PC; PostgreSQL when DATABASE_URL is set (see db.py)


def query(sql, args=(), one=False):
    con = connect()
    try:
        rows = con.execute(sql, args).fetchall()
        return (rows[0] if rows else None) if one else rows
    finally:
        con.close()


def post_entry(con, uid, kind, description, amount, ref=None, status="Completed"):
    """Change a balance and write the statement line, inside the caller's transaction.
    amount > 0 is a credit, < 0 a debit (paise). The row lock stops two servers changing one
    balance at the same moment."""
    bal = con.execute("SELECT balance FROM users WHERE id=?" + con.lock_row(), (uid,)).fetchone()["balance"] + amount
    if bal < 0:
        raise Refused("Not enough money in your wallet.")
    con.execute("UPDATE users SET balance=? WHERE id=?", (bal, uid))
    con.execute("INSERT INTO ledger(user_id, at, kind, description, debit, credit, balance, status, ref) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (uid, int(time.time()), kind, description, max(-amount, 0), max(amount, 0), bal, status, ref))
    return bal


# ------------------------------------------------------------------- helpers
class Refused(Exception):
    """A request we turn down with a message the customer can act on."""

    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


def body():
    # Requiring JSON blocks cross-site form posts (CSRF) along with the SameSite cookie.
    if not request.is_json:
        abort(415, "Send JSON.")
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400, "Send a JSON object.")
    return data


def mask(phone):
    return f"+91 {phone[:2]}••••{phone[6:]}"


def rupees_to_paise(value):
    try:
        v = round(float(str(value).replace(",", "")) * 100)
    except ValueError:
        raise Refused("Enter an amount in rupees.")
    return v


def fmt(paise):
    return "₹" + f"{paise / 100:,.2f}".removesuffix(".00")


client_ip = security.client_ip  # trusts proxy headers only when TRUSTED_PROXIES is set


def code_hash(cid, code):
    return hmac.new(secret_key().encode(), f"{cid}:{code}".encode(), hashlib.sha256).hexdigest()


def current_user():
    uid = session.get("uid")
    user = query("SELECT * FROM users WHERE id=?", (uid,), one=True) if uid else None
    # A PIN reset bumps session_epoch, which signs out every device that logged in before it.
    if user and session.get("epoch", 0) != user["session_epoch"]:
        session.clear()
        return None
    return user


def pin_problem(pin):
    if not re.fullmatch(r"\d{6}", pin) or len(set(pin)) == 1 or pin in "0123456789" or pin in "9876543210":
        return "Choose a 6-digit PIN that isn't all the same digit or a simple sequence."
    return None


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        user = current_user()
        if not user:
            return jsonify({"error": "Please log in."}), 401
        return fn(user, *a, **kw)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        user = current_user()
        if not user:
            return jsonify({"error": "Please log in."}), 401
        if user["email"] not in admins():
            return jsonify({"error": "Only staff can see this page."}), 403
        return fn(user, *a, **kw)
    return wrapper


# ------------------------------------------------------------------------ OTP
def send_code(con, challenge_id, phone):
    """Rate-limit, then send (or let the provider send) a code for this challenge."""
    now, ip = int(time.time()), client_ip()
    con.execute("DELETE FROM otp_sends WHERE at<?", (now - 86400,))
    recent_phone = con.execute("SELECT COUNT(*) n FROM otp_sends WHERE phone=? AND at>?", (phone, now - 3600)).fetchone()["n"]
    recent_ip = con.execute("SELECT COUNT(*) n FROM otp_sends WHERE ip=? AND at>?", (ip, now - 3600)).fetchone()["n"]
    if recent_phone >= 6 or recent_ip >= 30:
        raise Refused("Too many codes requested. Try again in an hour.", 429)
    provider = otp_provider()
    code = new_code() if provider.own_codes else None
    provider.send(phone, code)
    con.execute("INSERT INTO otp_sends(phone, ip, at) VALUES(?,?,?)", (phone, ip, now))
    con.execute("UPDATE challenges SET code_hash=?, expires=?, tries=0, resend_after=? WHERE id=?",
                (code_hash(challenge_id, code) if code else None, now + OTP_TTL, now + RESEND_WAIT, challenge_id))
    return code


def test_mode_code(code):
    """In local test mode (no SMS service, not production) the page shows the code, since no SMS is sent.
    Never in production: the console provider refuses to run there, and this checks again."""
    if code and otp_provider().name == "console" and os.environ.get("APP_ENV") != "production":
        return {"test_code": code}
    return {}


def start_challenge(purpose, phone, user_id=None, payload=None):
    cid, now = secrets.token_urlsafe(24), int(time.time())
    con = connect()
    try:
        with con:
            con.execute("DELETE FROM challenges WHERE expires<?", (now - 3600,))
            con.execute("INSERT INTO challenges(id, purpose, phone, user_id, payload, expires, resend_after) "
                        "VALUES(?,?,?,?,?,?,?)", (cid, purpose, phone, user_id, json.dumps(payload) if payload else None,
                                                  now + OTP_TTL, now + RESEND_WAIT))
            code = send_code(con, cid, phone)
    finally:
        con.close()
    return jsonify({"challenge": cid, "sent_to": mask(phone), "expires_in": OTP_TTL, "resend_in": RESEND_WAIT,
                    "dev_codes": otp_provider().name == "console", **test_mode_code(code)})


@bp.post("/api/auth/register")
def register():
    d = body()
    name = " ".join(str(d.get("name", "")).split())
    email = str(d.get("email", "")).strip().lower()
    phone = re.sub(r"\D", "", str(d.get("phone", "")))[-10:]
    pin = str(d.get("pin", ""))
    if not NAME_RE.match(name):
        raise Refused("Enter your full name using letters only.")
    if not EMAIL_RE.match(email) or len(email) > 100:
        raise Refused("Enter a valid email address.")
    if not PHONE_RE.match(phone):
        raise Refused("Enter a 10-digit Indian mobile number starting with 6, 7, 8 or 9.")
    if pin_problem(pin):
        raise Refused(pin_problem(pin))
    if not d.get("consent"):
        raise Refused("Please agree to the terms and privacy notice.")
    if query("SELECT 1 FROM users WHERE email=? OR phone=?", (email, phone), one=True):
        raise Refused("An account with this email or mobile number already exists. Log in instead.")
    payload = {"name": name, "email": email, "pin_hash": generate_password_hash(pin)}
    return start_challenge("register", phone, payload=payload)


@bp.post("/api/auth/login")
def login():
    d = body()
    ident, pin = str(d.get("id", "")).strip().lower(), str(d.get("pin", ""))
    digits = re.sub(r"\D", "", ident)
    user = query("SELECT * FROM users WHERE email=?", (ident,), one=True) if "@" in ident else \
        query("SELECT * FROM users WHERE phone=?", (digits[-10:],), one=True)
    wrong = Refused("That email or mobile number and PIN don't match an account.", 401)
    if not user:
        generate_password_hash(pin)  # spend similar time, so timing doesn't reveal accounts
        raise wrong
    now = int(time.time())
    if user["locked_until"] > now:
        raise Refused(f"Too many wrong PINs. Try again in {-(-(user['locked_until'] - now) // 60)} minutes.", 429)
    if not check_password_hash(user["pin_hash"], pin):
        fails = user["failed_pins"] + 1
        lock = now + LOCK_SECONDS if fails >= PIN_TRIES else 0
        con = connect()
        with con:
            con.execute("UPDATE users SET failed_pins=?, locked_until=? WHERE id=?", (0 if lock else fails, lock, user["id"]))
        audit("login_wrong_pin", uid=user["id"], attempt=fails, locked=bool(lock))
        raise wrong
    return start_challenge("login", user["phone"], user_id=user["id"])


@bp.post("/api/auth/forgot")
def forgot_pin():
    """Set a new PIN after proving the mobile number with an OTP."""
    d = body()
    ident, pin = str(d.get("id", "")).strip().lower(), str(d.get("pin", ""))
    digits = re.sub(r"\D", "", ident)
    user = query("SELECT * FROM users WHERE email=?", (ident,), one=True) if "@" in ident else \
        query("SELECT * FROM users WHERE phone=?", (digits[-10:],), one=True) if len(digits) >= 10 else None
    if not user:
        raise Refused("No account uses that email or mobile number.", 404)
    if pin_problem(pin):
        raise Refused(pin_problem(pin))
    if check_password_hash(user["pin_hash"], pin):
        raise Refused("That is your current PIN. Choose a different one, or log in with it.")
    return start_challenge("reset", user["phone"], user_id=user["id"], payload={"pin_hash": generate_password_hash(pin)})


def load_challenge(cid):
    ch = query("SELECT * FROM challenges WHERE id=?", (str(cid),), one=True)
    if not ch:
        raise Refused("This code request has ended. Start again.", 410)
    return ch


@bp.post("/api/auth/resend")
def resend():
    ch, now = load_challenge(body().get("challenge")), int(time.time())
    if now < ch["resend_after"]:
        raise Refused(f"Wait {ch['resend_after'] - now} seconds before asking for a new code.", 429)
    if ch["sends"] >= MAX_SENDS:
        raise Refused("Too many codes for this attempt. Start again.", 429)
    con = connect()
    try:
        with con:
            con.execute("UPDATE challenges SET sends=sends+1 WHERE id=?", (ch["id"],))
            code = send_code(con, ch["id"], ch["phone"])
    finally:
        con.close()
    return jsonify({"sent_to": mask(ch["phone"]), "expires_in": OTP_TTL, "resend_in": RESEND_WAIT, **test_mode_code(code)})


@bp.post("/api/auth/verify")
def verify():
    d = body()
    ch, code, now = load_challenge(d.get("challenge")), re.sub(r"\D", "", str(d.get("code", ""))), int(time.time())
    if now > ch["expires"]:
        raise Refused("That code has expired. Ask for a new one.", 410)
    if len(code) != 6:
        raise Refused("Enter the 6-digit code.")
    provider = otp_provider()
    ok = hmac.compare_digest(ch["code_hash"] or "", code_hash(ch["id"], code)) if provider.own_codes \
        else provider.check(ch["phone"], code)
    con = connect()
    try:
        if not ok:
            # Count the wrong try and save it before answering (raising inside "with con" would roll it back).
            with con:
                con.execute("UPDATE challenges SET tries=tries+1 WHERE id=?", (ch["id"],))
                tries = con.execute("SELECT tries FROM challenges WHERE id=?", (ch["id"],)).fetchone()
                tries = tries["tries"] if tries else OTP_TRIES
                if tries >= OTP_TRIES:
                    con.execute("DELETE FROM challenges WHERE id=?", (ch["id"],))
            audit("otp_wrong", uid=ch["user_id"], purpose=ch["purpose"], attempt=tries)
            if tries >= OTP_TRIES:
                raise Refused("Too many wrong codes. Start again.", 410)
            left = OTP_TRIES - tries
            raise Refused(f"Wrong code. {left} {'try' if left == 1 else 'tries'} left.")
        with con:
            # Delete first, so the same code can never be used twice.
            if con.execute("DELETE FROM challenges WHERE id=?", (ch["id"],)).rowcount != 1:
                raise Refused("This code was already used. Start again.", 410)
            if ch["purpose"] == "register":
                p = json.loads(ch["payload"])
                try:
                    uid = con.insert("INSERT INTO users(name, email, phone, pin_hash, created, last_login) "
                                     "VALUES(?,?,?,?,?,?)", (p["name"], p["email"], ch["phone"], p["pin_hash"], now, now))
                except db.integrity_errors():
                    raise Refused("An account with this email or mobile number already exists. Log in instead.")
            elif ch["purpose"] == "reset":
                uid = ch["user_id"]
                con.execute("UPDATE users SET pin_hash=?, failed_pins=0, locked_until=0, session_epoch=session_epoch+1, "
                            "last_login=? WHERE id=?", (json.loads(ch["payload"])["pin_hash"], now, uid))
            else:
                uid = ch["user_id"]
                con.execute("UPDATE users SET last_login=?, failed_pins=0 WHERE id=?", (now, uid))
            epoch = con.execute("SELECT session_epoch FROM users WHERE id=?", (uid,)).fetchone()["session_epoch"]
    finally:
        con.close()
    session.clear()
    session.permanent = True
    session["uid"], session["epoch"] = uid, epoch
    audit({"register": "signup", "reset": "pin_reset", "login": "login"}[ch["purpose"]], uid=uid)
    return jsonify({"ok": True, "pin_changed": ch["purpose"] == "reset"})


@bp.post("/api/auth/logout")
def logout():
    if session.get("uid"):
        audit("logout")
    session.clear()
    return jsonify({"ok": True})


# --------------------------------------------------------------- the account
def totals(uid):
    r = query("SELECT CAST(COALESCE(SUM(credit),0) AS BIGINT) cr, CAST(COALESCE(SUM(debit),0) AS BIGINT) dr "
              "FROM ledger WHERE user_id=?", (uid,), one=True)
    return r["cr"], r["dr"]


def payments_config():
    try:
        rp = Razorpay()
        return {"enabled": True, "test_mode": rp.test_mode, "key_id": rp.key_id}
    except ProviderError:
        return {"enabled": False}


@bp.get("/api/me")
def me():
    user = current_user()
    if not user:
        return jsonify({"user": None, "payments": payments_config(), "dev_codes": otp_provider().name == "console"})
    cr, dr = totals(user["id"])
    return jsonify({"user": {
        "name": user["name"], "email": user["email"], "phone": mask(user["phone"]),
        "contact": "+91" + user["phone"], "created": user["created"], "last_login": user["last_login"],
        "balance": user["balance"], "credited": cr, "debited": dr, "is_admin": user["email"] in admins(),
        "bank": {"holder": user["bank_holder"], "bank": user["bank_name"], "last4": user["bank_last4"]} if user["bank_name"] else None,
    }, "payments": payments_config(), "banks": BANKS, "bank_groups": list(BANK_GROUPS.items())})  # a list keeps the order


@bp.post("/api/bank")
@login_required
def set_bank(user):
    d = body()
    holder, bank, last4 = " ".join(str(d.get("holder", "")).split()), str(d.get("bank", "")), str(d.get("last4", "")).strip()
    if not NAME_RE.match(holder):
        raise Refused("Enter the account holder's name using letters only.")
    if bank not in BANKS:
        raise Refused("Choose your bank from the list.")
    if bank == "Other bank":
        bank = " ".join(str(d.get("other_bank", "")).split())
        if not OTHER_BANK_RE.match(bank):
            raise Refused("Type your bank's name (letters, numbers and . & ' ( ) - only).")
        if "paytm payments" in bank.lower():
            raise Refused("Paytm Payments Bank can't receive money since the RBI's 2024 restrictions. Link another bank.")
    if not re.fullmatch(r"\d{4}", last4):
        raise Refused("Enter only the last 4 digits of the account number.")
    con = connect()
    with con:
        con.execute("UPDATE users SET bank_holder=?, bank_name=?, bank_last4=? WHERE id=?", (holder, bank, last4, user["id"]))
    audit("bank_linked", bank=bank.replace(" ", "_"))
    return jsonify({"ok": True})


def statement_rows(uid):
    return query("SELECT at, kind, description, debit, credit, balance, status, ref FROM ledger WHERE user_id=? ORDER BY id", (uid,))


@bp.get("/api/statement")
@login_required
def statement(user):
    rows = [dict(r) for r in statement_rows(user["id"])]
    cr, dr = totals(user["id"])
    return jsonify({"rows": rows[::-1], "credited": cr, "debited": dr, "balance": user["balance"]})


# ------------------------------------------------------- money in and out
@bp.post("/api/wallet/order")
@login_required
def create_order(user):
    amount = rupees_to_paise(body().get("amount"))
    if not MIN_ADD <= amount <= MAX_ADD:
        raise Refused(f"Add between {fmt(MIN_ADD)} and {fmt(MAX_ADD)} at a time.")
    rp = Razorpay()
    order = rp.create_order(amount, receipt=f"u{user['id']}-{int(time.time())}", notes={"user_id": str(user["id"])})
    con = connect()
    with con:
        con.execute("INSERT INTO orders(id, user_id, amount, created) VALUES(?,?,?,?)",
                    (order["id"], user["id"], amount, int(time.time())))
    con.close()
    return jsonify({"order_id": order["id"], "amount": amount, "currency": "INR", "key_id": rp.key_id,
                    "name": user["name"], "email": user["email"], "contact": "+91" + user["phone"]})


METHODS = {"upi": "UPI", "netbanking": "net banking", "card": "card", "wallet": "wallet", "emi": "EMI"}
# The part of a UPI ID after "@" tells which app it belongs to. Only the app name is kept, never the UPI ID.
UPI_APPS = {"paytm": "Paytm", "ptyes": "Paytm", "ptaxis": "Paytm", "pthdfc": "Paytm", "ptsbi": "Paytm",
            "ybl": "PhonePe", "ibl": "PhonePe", "axl": "PhonePe",
            "okaxis": "Google Pay", "okhdfcbank": "Google Pay", "okicici": "Google Pay", "oksbi": "Google Pay",
            "upi": "BHIM", "apl": "Amazon Pay", "yapl": "Amazon Pay", "rapl": "Amazon Pay",
            "axisb": "CRED", "fam": "FamPay", "waaxis": "WhatsApp", "wahdfcbank": "WhatsApp",
            "wasbi": "WhatsApp", "waicici": "WhatsApp"}


def upi_app(vpa):
    return UPI_APPS.get(str(vpa or "").rsplit("@", 1)[-1].lower()) if "@" in str(vpa or "") else None


def credit_payment(order_id, payment_id, user_id=None):
    """Confirm a payment with Razorpay itself and credit the wallet once. Returns 'credited',
    'already' or 'pending'."""
    order = query("SELECT * FROM orders WHERE id=?", (order_id,), one=True)
    if not order or (user_id is not None and order["user_id"] != user_id):
        raise Refused("We don't recognise this payment.", 404)
    rp = Razorpay()
    pay = rp.fetch_payment(payment_id)
    if pay.get("order_id") != order_id or pay.get("amount") != order["amount"] or pay.get("currency") != "INR":
        raise Refused("This payment doesn't match the order. Contact support with the payment reference.", 409)
    if pay.get("status") == "authorized":
        pay = rp._call("POST", f"/payments/{payment_id}/capture", json={"amount": order["amount"], "currency": "INR"})
    if pay.get("status") != "captured":
        return "pending"
    method = METHODS.get(pay.get("method"), pay.get("method") or "payment")
    bank = f" ({pay['bank']})" if pay.get("bank") else ""
    if pay.get("method") == "upi" and upi_app(pay.get("vpa")):
        bank = f" ({upi_app(pay.get('vpa'))})"
    elif pay.get("method") == "wallet" and pay.get("wallet"):
        bank = f" ({str(pay['wallet']).replace('_', ' ').title()})"
    with _money:
        con = connect()
        try:
            with con:
                if con.execute("SELECT 1 FROM ledger WHERE ref=?", (payment_id,)).fetchone():
                    return "already"
                post_entry(con, order["user_id"], "Added money", f"Money added via {method}{bank}",
                           order["amount"], ref=payment_id)
                con.execute("UPDATE orders SET status='paid', payment_id=? WHERE id=?", (payment_id, order_id))
        finally:
            con.close()
    audit("payment_credited", uid=order["user_id"], paise=order["amount"], payment=payment_id, method=pay.get("method"))
    return "credited"


@bp.post("/api/wallet/confirm")
@login_required
def confirm_payment(user):
    d = body()
    order_id, payment_id = str(d.get("razorpay_order_id", "")), str(d.get("razorpay_payment_id", ""))
    if not Razorpay().checkout_signature_ok(order_id, payment_id, str(d.get("razorpay_signature", ""))):
        raise Refused("We couldn't confirm this payment. If money left your bank, it will be refunded or credited shortly.", 400)
    result = credit_payment(order_id, payment_id, user_id=user["id"])
    msg = {"credited": "Money added to your wallet.", "already": "This payment is already in your wallet.",
           "pending": "Payment received and being confirmed. It will appear in your statement shortly."}[result]
    return jsonify({"status": result, "message": msg})


@bp.post("/api/webhooks/razorpay")
def razorpay_webhook():
    raw = request.get_data()
    if not webhook_signature_ok(raw, request.headers.get("X-Razorpay-Signature", "")):
        audit("webhook_bad_signature")
        return jsonify({"error": "bad signature"}), 400
    event = json.loads(raw or b"{}")
    if event.get("event") in ("payment.captured", "order.paid"):
        pay = event.get("payload", {}).get("payment", {}).get("entity", {})
        if pay.get("order_id") and pay.get("id"):
            try:
                credit_payment(pay["order_id"], pay["id"])
            except Refused:
                pass  # not our order; acknowledge so Razorpay stops retrying
    return jsonify({"ok": True})


@bp.post("/api/wallet/withdraw")
@login_required
def withdraw(user):
    amount = rupees_to_paise(body().get("amount"))
    if not user["bank_name"]:
        raise Refused("Link a bank account first.")
    if amount < 100_00:
        raise Refused("Withdraw at least ₹100.")
    with _money:
        con = connect()
        try:
            with con:
                bal = post_entry(con, user["id"], "Withdrawal",
                                 f"Withdrawal to {user['bank_name']} ••••{user['bank_last4']}", -amount, status="Pending payout")
        finally:
            con.close()
    audit("withdrawal_requested", paise=amount)
    return jsonify({"balance": bal, "message": "Withdrawal requested. It is marked Pending until the payout is sent."})


# --------------------------------------------------------------------- Excel
def safe(v):
    # openpyxl stores text starting with "=" as a formula; keep such text as plain text.
    return "'" + v if isinstance(v, str) and v.startswith("=") else v


def workbook(sheets):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    wb.remove(wb.active)
    for title, header, rows, widths in sheets:
        ws = wb.create_sheet(title)
        ws.append(header)
        for c in ws[1]:
            c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1A2A78")
        for r in rows:
            ws.append([safe(v) for v in r])
        for row in ws.iter_rows(min_row=2):
            for c in row:
                if isinstance(c.value, datetime):
                    c.number_format = "dd-mmm-yyyy hh:mm"
                elif isinstance(c.value, float):
                    c.number_format = "#,##0.00"
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def when(ts):
    return datetime.fromtimestamp(ts, IST).replace(tzinfo=None) if ts else None


def rs(paise):
    return round(paise / 100, 2) if paise else None


STMT_HEAD = ["Date and time (IST)", "Description", "Debited (₹)", "Credited (₹)", "Balance (₹)", "Status", "Reference"]
STMT_W = [20, 44, 14, 14, 14, 16, 24]


def stmt_row(r):
    return [when(r["at"]), r["description"], rs(r["debit"]), rs(r["credit"]), round(r["balance"] / 100, 2), r["status"], r["ref"] or ""]


def xlsx(buf, name):
    return send_file(buf, as_attachment=True, download_name=name,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.get("/api/statement.xlsx")
@login_required
def statement_xlsx(user):
    cr, dr = totals(user["id"])
    summary = [["Name", user["name"]], ["Email", user["email"]], ["Mobile", mask(user["phone"])],
               ["Linked bank", f"{user['bank_name']} ending {user['bank_last4']}" if user["bank_name"] else "None"],
               ["Total credited (₹)", round(cr / 100, 2)], ["Total debited (₹)", round(dr / 100, 2)],
               ["Wallet balance (₹)", round(user["balance"] / 100, 2)], ["Created", when(time.time())]]
    buf = workbook([("Summary", ["Item", "Value"], summary, [22, 40]),
                    ("Statement", STMT_HEAD, [stmt_row(r) for r in statement_rows(user["id"])], STMT_W)])
    audit("statement_download")
    return xlsx(buf, f"statement-{datetime.now(IST):%Y-%m-%d}.xlsx")


def customers():
    return query("SELECT u.*, CAST(COALESCE(SUM(l.credit),0) AS BIGINT) cr, CAST(COALESCE(SUM(l.debit),0) AS BIGINT) dr, COUNT(l.id) n "
                 "FROM users u LEFT JOIN ledger l ON l.user_id=u.id GROUP BY u.id ORDER BY u.id")


@bp.get("/api/admin/customers")
@admin_required
def admin_customers(user):
    return jsonify({"customers": [{
        "name": c["name"], "email": c["email"], "phone": "+91 " + c["phone"],
        "bank": f"{c['bank_name']} ••••{c['bank_last4']}" if c["bank_name"] else None,
        "balance": c["balance"], "credited": c["cr"], "debited": c["dr"], "transactions": c["n"],
        "created": c["created"], "last_login": c["last_login"]} for c in customers()]})


@bp.get("/api/admin/customers.xlsx")
@admin_required
def admin_xlsx(user):
    cs = customers()
    people = [[c["name"], c["email"], "+91 " + c["phone"], c["bank_name"] or "", c["bank_last4"] or "",
               round(c["balance"] / 100, 2), round(c["cr"] / 100, 2), round(c["dr"] / 100, 2), c["n"],
               when(c["created"]), when(c["last_login"])] for c in cs]
    tx = query("SELECT u.name, u.email, l.* FROM ledger l JOIN users u ON u.id=l.user_id ORDER BY l.id")
    buf = workbook([
        ("Customers", ["Name", "Email", "Mobile", "Bank", "Account ending", "Wallet (₹)", "Total credited (₹)",
                       "Total debited (₹)", "Transactions", "Joined", "Last log-in"], people,
         [20, 28, 16, 20, 14, 14, 16, 16, 12, 18, 18]),
        ("All transactions", ["Customer", "Email"] + STMT_HEAD, [[t["name"], t["email"]] + stmt_row(t) for t in tx],
         [20, 28] + STMT_W)])
    audit("admin_export_all_customers", customers=len(cs))
    return xlsx(buf, f"all-customers-{datetime.now(IST):%Y-%m-%d}.xlsx")


@bp.get("/api/admin/backup")
@admin_required
def admin_backup(user):
    """Download a fresh, verified backup of all customer data."""
    import backup
    if os.environ.get("APP_ENV") == "production" and not backup.fernet():
        raise Refused("Set BACKUP_KEY first: backups with customer data must be encrypted before download.", 409)
    data = backup.export_data()
    counts = backup.verify(data)
    blob, encrypted = backup.pack(data)
    audit("admin_backup_download", customers=counts["users"], encrypted=encrypted)
    name = f"dalal-street-backup-{datetime.now(IST):%Y%m%d-%H%M%S}.json.gz" + (".enc" if encrypted else "")
    return send_file(io.BytesIO(blob), as_attachment=True, download_name=name, mimetype="application/octet-stream")


@bp.get("/api/admin/backups")
@admin_required
def admin_backups(user):
    import backup
    files = backup.existing()
    return jsonify({"every_hours": float(os.environ.get("BACKUP_EVERY_HOURS", 24) or 0), "keep": int(os.environ.get("BACKUP_KEEP", 14)),
                    "encrypted": bool(os.environ.get("BACKUP_KEY", "").strip()),
                    "latest": [{"name": os.path.basename(f), "at": int(os.path.getmtime(f)), "bytes": os.path.getsize(f)} for f in files[:5]],
                    "count": len(files)})


# ------------------------------------------------------------- contact form
TOPICS = ["Account or log-in", "Payment or refund", "Withdrawal", "My personal data", "Complaint", "Other"]


@bp.post("/api/contact")
def contact():
    d, user, now, ip = body(), current_user(), int(time.time()), client_ip()
    name = " ".join(str(d.get("name", "")).split())[:60]
    email = str(d.get("email", "")).strip().lower()
    phone = re.sub(r"\D", "", str(d.get("phone", "")))[-10:]
    topic, text = str(d.get("topic", "")), str(d.get("message", "")).strip()
    if d.get("website"):  # hidden field only bots fill in
        return jsonify({"ok": True})
    if len(name) < 2:
        raise Refused("Please enter your name.")
    if not EMAIL_RE.match(email):
        raise Refused("Enter a valid email address so we can reply.")
    if phone and not PHONE_RE.match(phone):
        raise Refused("Enter a 10-digit mobile number, or leave it empty.")
    if topic not in TOPICS:
        raise Refused("Choose what your message is about.")
    if not 10 <= len(text) <= 3000:
        raise Refused("Write your message in 10 to 3,000 characters.")
    if query("SELECT COUNT(*) n FROM messages WHERE ip=? AND at>?", (ip, now - 3600), one=True)["n"] >= 5:
        raise Refused("You've sent several messages in the last hour. Please wait before sending another.", 429)
    con = connect()
    with con:
        ticket = con.insert("INSERT INTO messages(at, name, email, phone, topic, body, user_id, ip) VALUES(?,?,?,?,?,?,?,?)",
                            (now, name, email, phone or None, topic, text, user["id"] if user else None, ip))
    con.close()
    return jsonify({"ok": True, "ticket": f"DSL-{ticket:05d}"})


@bp.get("/api/admin/messages")
@admin_required
def admin_messages(user):
    return jsonify({"messages": [dict(m, ticket=f"DSL-{m['id']:05d}") for m in
                                 query("SELECT id, at, name, email, phone, topic, body, handled FROM messages ORDER BY id DESC LIMIT 200")]})


@bp.post("/api/admin/messages/<int:mid>/handled")
@admin_required
def admin_message_handled(user, mid):
    con = connect()
    with con:
        con.execute("UPDATE messages SET handled=1 WHERE id=?", (mid,))
    con.close()
    return jsonify({"ok": True})


# ------------------------------------------------------------------- set-up
def init_app(app):
    load_env()
    db.init()
    production = os.environ.get("APP_ENV") == "production"
    app.config.update(SECRET_KEY=secret_key(), SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=production, PERMANENT_SESSION_LIFETIME=timedelta(hours=12))
    app.register_blueprint(bp)

    @app.errorhandler(Refused)
    def refused(e):
        return jsonify({"error": str(e)}), e.code

    @app.errorhandler(ProviderError)
    def provider_error(e):
        return jsonify({"error": str(e)}), 503

    @app.errorhandler(415)
    def unsupported(e):
        return jsonify({"error": e.description}), 415
