"""
Pipeline Push for ScrapeX
Lands finished business records in the SIA pipeline in HighLevel as
contacts, tagged with where they came from and how they graded, so a
list built by the finder or the scraper can be worked instead of
dying in a job result.

Contacts and tags only. This module never sends a message, never
enrolls anyone in a workflow or campaign, and never touches an
opportunity.

The HighLevel API token comes from the GHL_API_TOKEN environment
variable on the service, and the target location from
GHL_LOCATION_ID (default: the SIA Partner location, the prospecting
home). No token value ever lives in code. With no token set, the
push door answers "not connected" and nothing is attempted.
"""

import logging
import os
import re
from typing import Dict, List, Optional

import requests

try:
    import phonenumbers
except ImportError:  # the layer degrades to digit rules, like verify.py
    phonenumbers = None

logger = logging.getLogger(__name__)

API_BASE = "https://services.leadconnectorhq.com"
API_VERSION = "2021-07-28"
TOKEN_ENV = "GHL_API_TOKEN"
LOCATION_ENV = "GHL_LOCATION_ID"
# SIA Partner location, the prospecting home. Overridable by env var.
DEFAULT_LOCATION_ID = "BIJ2D74wM6aEMxqewkvJ"
REQUEST_TIMEOUT = 30


class PushNotConnected(Exception):
    """No API token is set on the service, so there is nothing to push with."""


class PushError(Exception):
    """One HighLevel call failed; the record it belonged to is marked failed."""


def pipeline_configured() -> bool:
    """True when an API token is set on the service."""
    return bool(os.getenv(TOKEN_ENV))


# ---------------------------------------------------------------------------
# Record reading (the shapes the scrape, find, and directory doors return)
# ---------------------------------------------------------------------------

def _as_list(value) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value).strip()
    return [text] if text else []


def _record_emails(record: Dict) -> List[str]:
    found = _as_list(record.get("email")) + _as_list(record.get("emails"))
    contact = record.get("contact_info")
    if isinstance(contact, dict):
        found += _as_list(contact.get("emails")) + _as_list(contact.get("email"))
    seen, out = set(), []
    for item in found:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _record_phones(record: Dict) -> List[str]:
    found = _as_list(record.get("phone")) + _as_list(record.get("phones"))
    contact = record.get("contact_info")
    if isinstance(contact, dict):
        found += _as_list(contact.get("phone_numbers")) + _as_list(contact.get("phone"))
    seen, out = set(), []
    for item in found:
        key = re.sub(r"\D", "", item)
        if key and key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _record_name(record: Dict) -> Optional[str]:
    for key in ("business_name", "name", "scraped_name"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _record_addresses(record: Dict) -> List[str]:
    found = _as_list(record.get("address")) + _as_list(record.get("addresses"))
    contact = record.get("contact_info")
    if isinstance(contact, dict):
        found += _as_list(contact.get("address")) + _as_list(contact.get("addresses"))
    return found


def _verification_summary(record: Dict) -> Dict:
    block = record.get("verification")
    if isinstance(block, dict):
        summary = block.get("summary")
        if isinstance(summary, dict):
            return summary
    return {}


def _e164_from_block(record: Dict, raw_number: str) -> Optional[str]:
    """The graded international form of one number, when step 3 graded it."""
    block = record.get("verification")
    if not isinstance(block, dict):
        return None
    raw_digits = re.sub(r"\D", "", raw_number)
    for entry in block.get("phones") or []:
        if not isinstance(entry, dict):
            continue
        entry_digits = re.sub(r"\D", "", str(entry.get("number") or ""))
        if entry_digits and entry_digits == raw_digits and entry.get("e164"):
            return entry["e164"]
    return None


def normalize_phone(raw: str, record: Optional[Dict] = None) -> Optional[str]:
    """
    One phone number in the E.164 form HighLevel saves (+1...), or
    None when the value cannot be read as a number at all. Prefers
    the graded form from the record's verification block, then the
    numbering plan library, then plain digit rules (US default).
    """
    if not raw:
        return None
    if record is not None:
        graded = _e164_from_block(record, raw)
        if graded:
            return graded
    if phonenumbers is not None:
        try:
            parsed = phonenumbers.parse(raw, "US")
            if phonenumbers.is_possible_number(parsed):
                return phonenumbers.format_number(
                    parsed, phonenumbers.PhoneNumberFormat.E164
                )
        except Exception:
            pass
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    if raw.strip().startswith("+") and 8 <= len(digits) <= 15:
        return "+" + digits
    return None


def choose_email(record: Dict) -> Optional[str]:
    """The best email on the record: the graded best when there is one."""
    emails = _record_emails(record)
    if not emails:
        return None
    best = _verification_summary(record).get("best_email")
    if best and best.lower() in {e.lower() for e in emails}:
        return best
    return emails[0]


def choose_phone(record: Dict) -> Optional[str]:
    """The best phone on the record, in E.164, or None."""
    phones = _record_phones(record)
    if not phones:
        return None
    best = _verification_summary(record).get("best_phone")
    ordered = phones
    if best:
        ordered = sorted(phones, key=lambda p: 0 if p == best else 1)
    for candidate in ordered:
        normalized = normalize_phone(candidate, record)
        if normalized:
            return normalized
    return None


# ---------------------------------------------------------------------------
# Address parsing: the records carry one line ("100 Medical Center Way,
# Somers Point, NJ 08244"); HighLevel wants the parts separately.
# ---------------------------------------------------------------------------

_STATE_ABBR = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT",
    "delaware": "DE", "florida": "FL", "georgia": "GA", "hawaii": "HI",
    "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME",
    "maryland": "MD", "massachusetts": "MA", "michigan": "MI",
    "minnesota": "MN", "mississippi": "MS", "missouri": "MO",
    "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
    "new york": "NY", "north carolina": "NC", "north dakota": "ND",
    "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA",
    "rhode island": "RI", "south carolina": "SC", "south dakota": "SD",
    "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV",
    "wisconsin": "WI", "wyoming": "WY", "district of columbia": "DC",
}

_ZIP_RE = re.compile(r"\b(\d{5}(?:-\d{4})?)\s*$")
_STATE_RE = re.compile(r"\b([A-Z]{2})\s*$")


def parse_address(text: Optional[str]) -> Dict[str, str]:
    """
    Best effort split of one address line into HighLevel's parts.
    Whatever cannot be split with confidence stays in address1, so
    nothing a record carried is ever lost on the way in.
    """
    parts: Dict[str, str] = {}
    if not text or not str(text).strip():
        return parts
    rest = str(text).strip().rstrip(",")

    zip_match = _ZIP_RE.search(rest)
    if zip_match:
        parts["postalCode"] = zip_match.group(1)
        rest = rest[: zip_match.start()].rstrip(" ,")

    state_match = _STATE_RE.search(rest)
    if state_match:
        parts["state"] = state_match.group(1)
        rest = rest[: state_match.start()].rstrip(" ,")
    else:
        lowered = rest.lower()
        for full_name, abbr in _STATE_ABBR.items():
            if lowered.endswith(full_name):
                parts["state"] = abbr
                rest = rest[: len(rest) - len(full_name)].rstrip(" ,")
                break

    segments = [s.strip() for s in rest.split(",") if s.strip()]
    if len(segments) >= 2:
        parts["city"] = segments[-1]
        parts["address1"] = ", ".join(segments[:-1])
    elif segments:
        parts["address1"] = segments[0]
    return parts


# ---------------------------------------------------------------------------
# Field mapping and tags
# ---------------------------------------------------------------------------

def contact_fields(record: Dict) -> Dict:
    """The HighLevel contact fields one record maps to (non-empty only)."""
    fields: Dict = {}
    name = _record_name(record)
    if name:
        fields["name"] = name
        fields["companyName"] = name
    email = choose_email(record)
    if email:
        fields["email"] = email
    phone = choose_phone(record)
    if phone:
        fields["phone"] = phone
    addresses = _record_addresses(record)
    if addresses:
        fields.update(parse_address(addresses[0]))
    website = record.get("website") or record.get("url")
    if isinstance(website, str) and website.strip():
        fields["website"] = website.strip()
    return fields


_JOB_TYPE_SOURCES = {
    "find": "find",
    "scrape": "scrape",
    "bulk_scrape": "scrape",
    "directory_scrape": "directory",
}


def derive_source(record: Dict, job_type: Optional[str] = None) -> str:
    """Where a record came from: find, scrape, or directory."""
    if job_type and job_type in _JOB_TYPE_SOURCES:
        return _JOB_TYPE_SOURCES[job_type]
    if record.get("source") == "openstreetmap" or record.get("osm_id"):
        return "find"
    if record.get("data_source") == "directory_listing" or record.get("profile_url"):
        return "directory"
    return "scrape"


def build_tags(record: Dict, source: str) -> List[str]:
    """
    The small, fixed tag set every pushed contact carries:
    - scrapex, plus one source tag: scrapex-find, scrapex-scrape,
      or scrapex-directory
    - one score band tag when the record carries a completeness
      score: scrapex-score-high (70+), scrapex-score-mid (40-69),
      scrapex-score-low (under 40)
    - verification tags when the record carries a step 3 block:
      scrapex-phone-verified when a phone graded "looks real",
      scrapex-phone-flagged when phones were checked and none did;
      scrapex-email-verified when emails were checked and none were
      flagged, scrapex-email-flagged when any email was flagged
    """
    tags = ["scrapex", f"scrapex-{source}"]
    score = record.get("data_completeness_score")
    if isinstance(score, (int, float)):
        if score >= 70:
            tags.append("scrapex-score-high")
        elif score >= 40:
            tags.append("scrapex-score-mid")
        else:
            tags.append("scrapex-score-low")
    summary = _verification_summary(record)
    if summary:
        phones_checked = summary.get("phones_checked") or 0
        phones_real = summary.get("phones_look_real") or 0
        if phones_checked > 0:
            tags.append(
                "scrapex-phone-verified" if phones_real > 0 else "scrapex-phone-flagged"
            )
        emails_checked = summary.get("emails_checked") or 0
        emails_flagged = summary.get("emails_flagged") or 0
        if emails_checked > 0:
            tags.append(
                "scrapex-email-flagged" if emails_flagged > 0 else "scrapex-email-verified"
            )
    return tags


# ---------------------------------------------------------------------------
# The HighLevel client (v2 API, the same service the ghl connector fronts)
# ---------------------------------------------------------------------------

class HighLevelClient:
    """A thin client over the HighLevel contacts API. Contacts and tags only."""

    def __init__(
        self,
        token: str,
        location_id: str = DEFAULT_LOCATION_ID,
        session: Optional[requests.Session] = None,
        base_url: str = API_BASE,
    ):
        self.token = token
        self.location_id = location_id
        self.session = session or requests.Session()
        self.base_url = base_url.rstrip("/")

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Version": API_VERSION,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _request(self, method: str, path: str, **kwargs) -> Dict:
        try:
            response = self.session.request(
                method,
                f"{self.base_url}{path}",
                headers=self._headers(),
                timeout=REQUEST_TIMEOUT,
                **kwargs,
            )
        except requests.RequestException as e:
            raise PushError(f"HighLevel could not be reached: {str(e)}")
        if response.status_code >= 400:
            detail = ""
            try:
                body = response.json()
                detail = str(body.get("message") or body.get("error") or body)[:200]
            except Exception:
                detail = (response.text or "")[:200]
            raise PushError(
                f"HighLevel answered {response.status_code} on {method} {path}: {detail}"
            )
        try:
            return response.json() or {}
        except Exception:
            return {}

    def find_duplicate(self, email: Optional[str] = None, number: Optional[str] = None) -> Optional[Dict]:
        """
        The API's own duplicate check: the existing contact matching
        an email or a phone number in this location, or None. Any
        non-answer (including a 404) reads as "no match found here",
        so the caller falls through to the next dedupe step.
        """
        params: Dict[str, str] = {"locationId": self.location_id}
        if email:
            params["email"] = email
        elif number:
            params["number"] = number
        else:
            return None
        try:
            data = self._request("GET", "/contacts/search/duplicate", params=params)
        except PushError:
            return None
        contact = data.get("contact") if isinstance(data, dict) else None
        if isinstance(contact, dict) and contact.get("id"):
            return contact
        return None

    def search_contacts(self, query: str, limit: int = 20) -> List[Dict]:
        """Contacts in this location whose name, email, or phone matches a query."""
        data = self._request(
            "GET",
            "/contacts/",
            params={"locationId": self.location_id, "query": query, "limit": limit},
        )
        contacts = data.get("contacts") if isinstance(data, dict) else None
        return contacts if isinstance(contacts, list) else []

    def create_contact(self, fields: Dict) -> Dict:
        body = dict(fields)
        body["locationId"] = self.location_id
        data = self._request("POST", "/contacts/", json=body)
        contact = data.get("contact") if isinstance(data, dict) else None
        if not isinstance(contact, dict) or not contact.get("id"):
            raise PushError("HighLevel created no contact it would name")
        return contact

    def update_contact(self, contact_id: str, fields: Dict) -> Dict:
        data = self._request("PUT", f"/contacts/{contact_id}", json=dict(fields))
        contact = data.get("contact") if isinstance(data, dict) else None
        return contact if isinstance(contact, dict) else {"id": contact_id}

    def add_tags(self, contact_id: str, tags: List[str]) -> None:
        # Create and update cannot carry tags; the tags door is separate.
        self._request("POST", f"/contacts/{contact_id}/tags", json={"tags": list(tags)})


def client_from_env() -> HighLevelClient:
    """Build the client from the service's environment, or say plainly
    that the pipeline is not connected."""
    token = os.getenv(TOKEN_ENV)
    if not token:
        raise PushNotConnected(
            f"{TOKEN_ENV} is not set on this service, so ScrapeX is not "
            "connected to the pipeline yet"
        )
    return HighLevelClient(
        token=token,
        location_id=os.getenv(LOCATION_ENV) or DEFAULT_LOCATION_ID,
    )


# ---------------------------------------------------------------------------
# The push itself
# ---------------------------------------------------------------------------

def _norm_text(value) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _same_business(contact: Dict, fields: Dict) -> bool:
    """
    Name and address match for the third dedupe step: the contact's
    name reads the same as the record's, and a hard address fact
    agrees (postal code, or the street line). A name alone is never
    enough; two different shops share names too often.
    """
    contact_name = (
        contact.get("name")
        or contact.get("companyName")
        or " ".join(
            p for p in (contact.get("firstName"), contact.get("lastName")) if p
        )
    )
    if not _norm_text(contact_name) or _norm_text(contact_name) != _norm_text(fields.get("name")):
        return False
    contact_zip = str(contact.get("postalCode") or "").strip()
    record_zip = str(fields.get("postalCode") or "").strip()
    if contact_zip and record_zip:
        return contact_zip[:5] == record_zip[:5]
    contact_street = _norm_text(contact.get("address1"))
    record_street = _norm_text(fields.get("address1"))
    if contact_street and record_street:
        return contact_street == record_street
    return False


def push_record(record: Dict, client: HighLevelClient, source: Optional[str] = None) -> Dict:
    """
    Push one record. Always answers with a plain outcome for that
    record: pushed, updated, skipped (with the reason), or failed
    (with the reason). One bad record never sinks the batch.
    """
    name = _record_name(record)
    outcome: Dict = {"business_name": name, "status": None, "contact_id": None}
    email = choose_email(record)
    phone = choose_phone(record)
    if not email and not phone:
        outcome["status"] = "skipped"
        outcome["reason"] = "no way to reach them"
        return outcome

    fields = contact_fields(record)
    record_source = source or derive_source(record)
    tags = build_tags(record, record_source)
    outcome["tags"] = tags
    try:
        existing = None
        matched_by = None
        if email:
            existing = client.find_duplicate(email=email)
            if existing:
                matched_by = "email"
        if existing is None and phone:
            existing = client.find_duplicate(number=phone)
            if existing:
                matched_by = "phone"
        if existing is None and name:
            for candidate in client.search_contacts(name):
                if isinstance(candidate, dict) and candidate.get("id") and _same_business(candidate, fields):
                    existing = candidate
                    matched_by = "name and address"
                    break
        if existing is not None:
            contact_id = existing["id"]
            client.update_contact(contact_id, fields)
            outcome["status"] = "updated"
        else:
            created = client.create_contact(fields)
            contact_id = created["id"]
            outcome["status"] = "pushed"
            matched_by = "new"
        if tags:
            client.add_tags(contact_id, tags)
        outcome["contact_id"] = contact_id
        outcome["matched_by"] = matched_by
    except PushError as e:
        outcome["status"] = "failed"
        outcome["reason"] = str(e)
    except Exception as e:  # a surprise on one record still reports plainly
        outcome["status"] = "failed"
        outcome["reason"] = f"unexpected error: {str(e)}"
    return outcome


def push_records(
    records: List[Dict],
    client: HighLevelClient,
    source: Optional[str] = None,
    job_type: Optional[str] = None,
) -> Dict:
    """Push a list of records and report the whole batch plainly."""
    results = []
    for record in records:
        if not isinstance(record, dict):
            results.append(
                {"business_name": None, "status": "skipped",
                 "contact_id": None, "reason": "not a business record"}
            )
            continue
        record_source = source or derive_source(record, job_type)
        results.append(push_record(record, client, source=record_source))
    counts = {"pushed": 0, "updated": 0, "skipped": 0, "failed": 0}
    for result in results:
        counts[result["status"]] = counts.get(result["status"], 0) + 1
    return {
        "location_id": client.location_id,
        "total": len(results),
        "counts": counts,
        "results": results,
    }
