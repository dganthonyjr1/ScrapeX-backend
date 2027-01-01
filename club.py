"""
Club Signup for ScrapeX
The free door Rosa's loyalty club form posts to. It replaces the
premium inbound webhook workflow (banned by Don's standing rule:
no premium triggers or workflows, ever) with our own pipe: the
site posts its clean JSON here, and the signup is upserted into
Rosa's HighLevel location through the API, riding the same client
and the same patterns as step 4's push layer.

Contacts and tags only, like push. This module never sends a
message, never enrolls anyone in a workflow or campaign, and never
touches an opportunity.

The token for Rosa's location comes from the GHL_BASILIO_TOKEN
environment variable on the service (a Private Integration in her
location, contacts view and edit scopes). The Partner location's
GHL_API_TOKEN never touches her location, and no token value ever
lives in code. With no token set, the door answers "not connected"
and nothing is attempted.

The member code (BASILIO plus the member's phone digits) is the
site's own code: HighLevel holds no custom field for it, so it is
never stored there. It is echoed back in the door's answer so the
site can show the member their code and their QR.
"""

import logging
import os
import re
from typing import Dict, Optional

try:
    import phonenumbers
except ImportError:  # the layer degrades to digit rules, like push.py
    phonenumbers = None

from push import HighLevelClient, PushError, normalize_phone

logger = logging.getLogger(__name__)

TOKEN_ENV = "GHL_BASILIO_TOKEN"
# Barbería Basilio's own location. Her signups land here and nowhere else.
BASILIO_LOCATION_ID = "7Ti49Seuxi5bxPdfEQn6"
CLUB_TAG = "club-de-lealtad"


class ClubNotConnected(Exception):
    """No Basilio API token is set on the service, so the club door
    has nothing to write with."""


def basilio_configured() -> bool:
    """True when Rosa's location token is set on the service."""
    return bool(os.getenv(TOKEN_ENV))


def basilio_client_from_env() -> HighLevelClient:
    """Build the client for Rosa's location from the service's
    environment, or say plainly that the club door is not connected."""
    token = os.getenv(TOKEN_ENV)
    if not token:
        raise ClubNotConnected(
            f"{TOKEN_ENV} is not set on this service, so ScrapeX is not "
            "connected to Barbería Basilio's location yet"
        )
    return HighLevelClient(token=token, location_id=BASILIO_LOCATION_ID)


# ---------------------------------------------------------------------------
# The form's payload: name, lastname, phone, email, memberCode, lang.
# The site sends every key; any of them can arrive blank. Blank reads
# as absent everywhere below.
# ---------------------------------------------------------------------------

def _clean(value) -> str:
    return str(value).strip() if value is not None else ""


def normalize_club_phone(raw) -> Optional[str]:
    """
    One club phone number in the E.164 form HighLevel saves, or None
    when the value cannot be read as a number at all.

    Rosa's members are in Mexico and type Mexican numbers: ten
    digits, sometimes with the 52 country code, sometimes already in
    + form. Those are read as Mexican numbers first. Anything else
    falls back to push.py's normalizer, so a number typed in full
    international form still lands correctly.
    """
    if not raw:
        return None
    text = str(raw).strip()
    if phonenumbers is not None:
        try:
            if text.startswith("+"):
                parsed = phonenumbers.parse(text, None)
            else:
                digits = re.sub(r"\D", "", text)
                if len(digits) == 12 and digits.startswith("52"):
                    parsed = phonenumbers.parse("+" + digits, None)
                elif len(digits) == 10:
                    parsed = phonenumbers.parse(text, "MX")
                else:
                    parsed = phonenumbers.parse(text, None)
            if phonenumbers.is_possible_number(parsed):
                return phonenumbers.format_number(
                    parsed, phonenumbers.PhoneNumberFormat.E164
                )
        except Exception:
            pass
    return normalize_phone(text)


def clean_signup(payload: Dict) -> Dict:
    """
    The form's payload, cleaned: strings stripped, blanks read as
    absent, the email kept only when it is shaped like one (the
    phone is the member's identity; a mistyped email never blocks
    a join), and the member code echoed as sent, or rebuilt the
    site's own way (BASILIO plus the phone digits) when it is absent.
    """
    phone_raw = _clean(payload.get("phone"))
    email = _clean(payload.get("email"))
    if email and "@" not in email:
        email = ""
    member_code = _clean(payload.get("memberCode"))
    if not member_code and phone_raw:
        member_code = "BASILIO-" + re.sub(r"\D", "", phone_raw)
    return {
        "first_name": _clean(payload.get("name")),
        "last_name": _clean(payload.get("lastname")),
        "phone_raw": phone_raw,
        "email": email,
        "member_code": member_code,
        "lang": _clean(payload.get("lang")),
    }


# ---------------------------------------------------------------------------
# The join itself
# ---------------------------------------------------------------------------

def join_club(payload: Dict, client: HighLevelClient) -> Dict:
    """
    Upsert one club signup into Rosa's location. The search runs
    before any create, by phone first and then by email, so a member
    who joins twice is updated, never duplicated. The contact
    carries the club-de-lealtad tag, applied through the tags door
    like step 4, because create and update cannot carry tags.

    Answers {"contact_id", "member_code", "created"}. Raises
    ValueError with a plain reason when the signup cannot be a
    member at all (no name, no phone, or a phone that cannot be
    read), and PushError when HighLevel itself refuses.
    """
    signup = clean_signup(payload)
    if not signup["first_name"]:
        raise ValueError("A name is required to join the club")
    if not signup["phone_raw"]:
        raise ValueError("A phone number is required to join the club")
    phone = normalize_club_phone(signup["phone_raw"])
    if not phone:
        raise ValueError("That phone number could not be read")

    fields: Dict = {"firstName": signup["first_name"], "phone": phone}
    if signup["last_name"]:
        fields["lastName"] = signup["last_name"]
    if signup["email"]:
        fields["email"] = signup["email"]

    existing = client.find_duplicate(number=phone)
    if existing is None and signup["email"]:
        existing = client.find_duplicate(email=signup["email"])

    if existing is not None:
        contact_id = existing["id"]
        client.update_contact(contact_id, fields)
        created = False
    else:
        contact_id = client.create_contact(fields)["id"]
        created = True
    client.add_tags(contact_id, [CLUB_TAG])
    return {
        "contact_id": contact_id,
        "member_code": signup["member_code"],
        "created": created,
    }
