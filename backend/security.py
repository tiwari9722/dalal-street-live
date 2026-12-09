"""
Security headers, request logging and error handling for every response.

  * Content-Security-Policy: only this site, Google Fonts and Razorpay may supply code, styles or
    frames. Inline scripts are allowed by their exact SHA-256 hash, so injected scripts can't run.
  * Other headers: no framing (click-jacking), no MIME sniffing, strict referrers, HTTPS-only (HSTS)
    in production, no caching of personal /api data.
  * Client IP: taken from the proxy header only when TRUSTED_PROXIES says how many proxies sit in
    front (Render: 1). Otherwise the header is ignored, so visitors can't fake their address to
    dodge rate limits.
  * Logs: one line per request (id, method, path, status, time, user id; never PINs, codes or keys),
    full tracebacks for crashes with a reference number shown to the visitor, and an "audit" log of
    log-ins, PIN resets, payments, withdrawals and admin exports.
    Written to the console and, unless LOG_TO_FILE=0, to data/logs/app.log (rotated, 10 x 2 MB).
"""

import base64
import hashlib
import logging
import os
import re
import secrets
import sys
import time
from logging.handlers import RotatingFileHandler

from flask import g, jsonify, request, session
from markupsafe import escape
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
log = logging.getLogger("dsl")
audit_log = logging.getLogger("dsl.audit")
INLINE_SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S | re.I)
_csp_cache = {}


def audit(event, **fields):
    """Record a security or money event. Pass ids and amounts only, never PINs, codes or keys."""
    uid = fields.pop("uid", None)
    if uid is None:
        try:
            uid = session.get("uid")
        except RuntimeError:  # outside a request
            uid = None
    extra = " ".join(f"{k}={v}" for k, v in fields.items())
    audit_log.info("%s user=%s ip=%s req=%s %s", event, uid or "-", client_ip(), getattr(g, "rid", "-"), extra)


def client_ip():
    try:
        return request.remote_addr or "-"  # already the real client when ProxyFix is on
    except RuntimeError:
        return "-"


# ------------------------------------------------------------------ logging
def setup_logging():
    root = logging.getLogger("dsl")
    if root.handlers:
        return
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)
    if os.environ.get("LOG_TO_FILE", "1") != "0":
        folder = os.path.join(ROOT, "data", "logs")
        os.makedirs(folder, exist_ok=True)
        file = RotatingFileHandler(os.path.join(folder, "app.log"), maxBytes=2_000_000, backupCount=10, encoding="utf-8")
        file.setFormatter(fmt)
        root.addHandler(file)
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
    root.propagate = False


# ------------------------------------------------------------------ headers
def csp_for(html):
    key = hashlib.sha256(html.encode()).hexdigest()
    if key not in _csp_cache:
        hashes = sorted({"'sha256-" + base64.b64encode(hashlib.sha256(s.encode()).digest()).decode() + "'"
                         for s in INLINE_SCRIPT.findall(html)})
        _csp_cache.clear() if len(_csp_cache) > 50 else None
        _csp_cache[key] = "; ".join([
            "default-src 'self'",
            "script-src 'self' " + " ".join(hashes) + " https://checkout.razorpay.com https://*.razorpay.com",
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
            "font-src 'self' https://fonts.gstatic.com",
            "img-src 'self' data: https://*.razorpay.com",
            "connect-src 'self' https://*.razorpay.com",
            "frame-src https://api.razorpay.com https://checkout.razorpay.com https://*.razorpay.com",
            "form-action 'self'",
            "base-uri 'none'",
            "object-src 'none'",
            "frame-ancestors 'none'",
        ])
    return _csp_cache[key]


def add_headers(resp):
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), usb=(), interest-cohort=()")
    h.setdefault("Cross-Origin-Opener-Policy", "same-origin-allow-popups")  # Razorpay may open bank pages
    if os.environ.get("APP_ENV") == "production":
        h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if request.path.startswith("/api/"):
        h["Cache-Control"] = "no-store"
    if resp.mimetype == "text/html":
        resp.direct_passthrough = False
        h["Content-Security-Policy"] = csp_for(resp.get_data(as_text=True))
    h["X-Request-ID"] = getattr(g, "rid", "")
    return resp


# ------------------------------------------------------------------- errors
def error_page(code, title, message, ref=None):
    ref_html = f"<p style='color:#9ba7d9'>Reference: {escape(ref)}</p>" if ref else ""
    return (f"<!DOCTYPE html><html lang='en-IN'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'>"
            f"<title>{escape(title)} · Dalal Street Live</title></head>"
            f"<body style='margin:0;min-height:100vh;display:grid;place-items:center;background:#0b1433;color:#eef1ff;font:17px/1.6 system-ui,sans-serif;text-align:center;padding:24px'>"
            f"<main><p style='font-size:64px;font-weight:800;margin:0;color:#f7e463'>{code}</p><h1 style='margin:0 0 8px'>{escape(title)}</h1>"
            f"<p style='margin:0 0 20px'>{escape(message)}</p>{ref_html}<a href='/' style='color:#0b1433;background:#f7e463;padding:12px 20px;border-radius:10px;text-decoration:none;font-weight:700'>Go to the home page</a></main></body></html>",
            code, {"Content-Type": "text/html; charset=utf-8"})


def handle_http(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": e.description}), e.code
    if e.code == 404:
        return error_page(404, "Page not found", "The page you asked for doesn't exist or has moved.")
    return error_page(e.code, e.name, e.description or "")


def handle_crash(e):
    ref = getattr(g, "rid", secrets.token_hex(4))
    log.exception("crash req=%s %s %s", ref, request.method, request.path)
    if request.path.startswith("/api/"):
        return jsonify({"error": f"Something went wrong on our side. Please try again. Reference: {ref}"}), 500
    return error_page(500, "Something went wrong", "Please try again in a moment. If it keeps happening, contact us with the reference below.", ref)


# ------------------------------------------------------------------- set-up
def init_app(app):
    setup_logging()
    proxies = int(os.environ.get("TRUSTED_PROXIES", "0") or 0)
    if proxies:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=proxies, x_proto=proxies, x_host=proxies)
    app.config["MAX_CONTENT_LENGTH"] = 1_000_000  # 1 MB is plenty for any form or webhook

    @app.before_request
    def start():
        g.rid, g.t0 = secrets.token_hex(4), time.perf_counter()

    @app.after_request
    def finish(resp):
        resp = add_headers(resp)
        if not request.path.startswith("/static/"):
            ms = (time.perf_counter() - g.get("t0", time.perf_counter())) * 1000
            log.info("req=%s %s %s %s %.0fms user=%s ip=%s", g.get("rid", "-"), request.method, request.path,
                     resp.status_code, ms, session.get("uid", "-"), client_ip())
        return resp

    app.register_error_handler(HTTPException, handle_http)
    app.register_error_handler(Exception, handle_crash)
