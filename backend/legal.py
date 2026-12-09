"""
Legal and help pages: privacy policy, terms of use, refund policy, investment disclaimer and contact.

Business details come from the environment (.env), so the pages never need editing for them:
  BUSINESS_NAME, CONTACT_EMAIL, CONTACT_PHONE, BUSINESS_ADDRESS, GRIEVANCE_OFFICER, JURISDICTION_CITY
A missing detail is shown highlighted on the page, so it can't go unnoticed before launch.
"""

import os

from flask import Blueprint, abort
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape

from accounts import TOPICS

FRONTEND = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend")
bp = Blueprint("legal", __name__)
jinja = Environment(loader=FileSystemLoader(FRONTEND), autoescape=select_autoescape(["html"]))

EFFECTIVE = "10 December 2026"
PAGES = {
    "privacy": "Privacy Policy",
    "terms": "Terms of Use",
    "refunds": "Refund and Cancellation Policy",
    "disclaimer": "Investment Disclaimer",
    "contact": "Contact Us",
}
DETAILS = {  # setting -> what to put there
    "BUSINESS_NAME": "your business or legal name",
    "CONTACT_EMAIL": "a support email address",
    "CONTACT_PHONE": "a support phone number",
    "BUSINESS_ADDRESS": "your registered address",
    "GRIEVANCE_OFFICER": "the grievance officer's name",
    "JURISDICTION_CITY": "the city whose courts handle disputes",
}


def detail(key):
    value = os.environ.get(key, "").strip()
    if value:
        return escape(value)
    return Markup(f'<mark title="Set {key} in the .env file">[{escape(DETAILS[key])}]</mark>')


def render(page):
    info = {k.lower(): detail(k) for k in DETAILS}
    missing = [k for k in DETAILS if not os.environ.get(k, "").strip()]
    return jinja.get_template("legal.html").render(page=page, title=PAGES[page], pages=PAGES, effective=EFFECTIVE,
                                                   topics=TOPICS, missing=missing, **info)


@bp.get("/<any(privacy, terms, refunds, disclaimer, contact):page>")
def legal_page(page):
    if page not in PAGES:
        abort(404)
    return render(page)
