"""
ScrapeX verification layer (step 3): free, local checks on the
contact details of a business record.

What it checks, and what it honestly does not:

- Email: the address shape is valid; the domain is not a known
  throwaway mail domain; whether the box looks like a role box
  (info@, sales@) or a named person; and whether the domain takes
  mail, meaning it publishes mail servers (MX records). It does NOT
  check that the exact mailbox exists. That takes a live probe
  against the mail server or a paid service, and this layer does
  neither.
- Phone: the number parses under the real numbering plans (the
  phonenumbers library), what kind of line the pattern says it is
  (landline, mobile, toll free, and friends), and whether it carries
  a pattern that cannot be a real business number (a 555 exchange,
  every digit the same, far too short). It does NOT ring the number
  or ask a carrier whether the line is connected.

Mail server lookups use the machine's own DNS first (dnspython) and
fall back to DNS over HTTPS (the public resolvers at Google and
Cloudflare) when the local resolver cannot answer, for example
behind a proxy that only passes web traffic. Both paths are free
and need no account or key. Results are cached per domain for the
life of the process, so a bulk job does not ask twice about the
same domain.

Every status is a plain sentence a salesperson can read out loud.
"""

import re
import logging
from datetime import datetime
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

try:
    import phonenumbers
    from phonenumbers import NumberParseException, PhoneNumberType
    PHONENUMBERS_AVAILABLE = True
except ImportError:  # pragma: no cover - requirements.txt carries it
    PHONENUMBERS_AVAILABLE = False
    logger.warning("phonenumbers not available; phone checks fall back to basic rules")

try:
    import dns.resolver
    import dns.exception
    DNSPYTHON_AVAILABLE = True
except ImportError:  # pragma: no cover - requirements.txt carries it
    DNSPYTHON_AVAILABLE = False
    logger.warning("dnspython not available; mail checks use DNS over HTTPS only")

import requests


# ---------------------------------------------------------------------------
# Reference lists
# ---------------------------------------------------------------------------

# Known throwaway / disposable mail domains. A small built in list of
# the names everyone in this trade already knows; it is not sold as
# complete, and the status wording never claims it is.
DISPOSABLE_DOMAINS = {
    "10minutemail.com", "10minutemail.net", "20minutemail.com",
    "33mail.com", "anonbox.net", "anonymmail.net", "armyspy.com",
    "bobmail.info", "brefmail.com", "burnermail.io", "dayrep.com",
    "deadaddress.com", "devnullmail.com", "dispostable.com",
    "dropmail.me", "emailondeck.com", "emltmp.com", "fakeinbox.com",
    "fakemail.net", "fakemailgenerator.com", "getairmail.com",
    "getnada.com", "gishpuppy.com", "grr.la", "guerrillamail.com",
    "guerrillamail.net", "guerrillamail.org", "guerrillamailblock.com",
    "harakirimail.com", "incognitomail.org", "jetable.org",
    "letthemeatspam.com", "mail-temporaire.fr", "mailcatch.com",
    "maildrop.cc", "mailexpire.com", "mailforspam.com",
    "mailinator.com", "mailinator.net", "mailinator.org",
    "mailinator2.com", "mailnesia.com", "mailnull.com", "mailsac.com",
    "mailzilla.com", "mintemail.com", "mohmal.com", "mt2009.com",
    "mt2014.com", "mycleaninbox.net", "mytempemail.com",
    "mytrashmail.com", "nincsmail.com", "nomail2me.com",
    "notmailinator.com", "oneoffemail.com", "oneoffmail.com",
    "otherinbox.com", "pokemail.net", "pookmail.com", "prtnx.com",
    "putthisinyourspamdatabase.com", "rcpt.at", "reallymymail.com",
    "recode.me", "rejectmail.com", "rppkn.com", "rtrtr.com",
    "safe-mail.net", "selfdestructingmail.com", "sendspamhere.com",
    "sharklasers.com", "shiftmail.com", "shitmail.de", "shitmail.me",
    "shitmail.org", "shortmail.net", "snakemail.com", "sneakemail.com",
    "sneakmail.de", "sofimail.com", "sofort-mail.de", "sogetthis.com",
    "spam.la", "spam4.me", "spambob.com", "spambob.net", "spambob.org",
    "spambog.com", "spambog.de", "spambog.net", "spambog.ru",
    "spambox.info", "spambox.me", "spambox.org", "spambox.us",
    "spamcero.com", "spamcowboy.com", "spamcowboy.net",
    "spamcowboy.org", "spamday.com", "spamdecoy.net", "spameater.com",
    "spameater.org", "spamex.com", "spamfree24.com", "spamfree24.de",
    "spamfree24.eu", "spamfree24.info", "spamfree24.net",
    "spamfree24.org", "spamgourmet.com", "spamgourmet.net",
    "spamgourmet.org", "spamherelots.com", "spamhereplease.com",
    "spamhole.com", "spamhole.net", "spamify.com", "spaml.com",
    "spaml.de", "spammotel.com", "spamobox.com", "spamoff.de",
    "spamthis.co.uk", "spamthisplease.com", "spamtrail.com",
    "spamtrash.de", "spoofmail.de", "squizzy.de", "squizzy.eu",
    "squizzy.net", "tafmail.com", "talkinator.com", "temp-mail.com",
    "temp-mail.de", "temp-mail.org", "temp-mail.ru", "tempail.com",
    "tempalias.com", "tempemail.biz", "tempemail.com",
    "tempemail.net", "tempinbox.co.uk", "tempinbox.com",
    "tempmail.co", "tempmail.com", "tempmail.de", "tempmail.eu",
    "tempmail.it", "tempmail.net", "tempmail.org", "tempmail.pro",
    "tempmail.space", "tempmail.top", "tempmail.us", "tempmail2.com",
    "tempmailer.com", "tempmailer.de", "tempmails.eu",
    "temporam.com", "temporam.net", "temporaryemail.com",
    "temporaryemail.net", "temporaryemail.org", "temporaryinbox.com",
    "temporarymailaddress.com", "tempr.email", "tempthe.net",
    "tempymail.com", "tenminutemail.com", "tenminutemail.net",
    "tenminutemail.org", "thankyou2010.com", "thefakemachine.com",
    "throwawaymail.com", "trashmail.com", "trashmail.net",
    "trashmail.org", "trash-mail.com", "trash-mail.de", "trashmail.at",
    "trashmail.de", "trashmail.me", "trashmailer.com", "wegwerfmail.de",
    "wegwerfmail.net", "wegwerfmail.org", "yopmail.com", "yopmail.fr",
    "yopmail.net", "yuurok.com", "zehnminutenmail.de", "zippymail.info",
    "zoemail.net", "zoemail.org", "zomail.org",
}

# Local parts that mean a shared box, not a person.
ROLE_LOCAL_PARTS = {
    "abuse", "accounting", "accounts", "admin", "administrator",
    "admissions", "advertising", "all", "answers", "ap", "ar",
    "appointments", "billing", "booking", "bookings", "careers",
    "comments", "commercial", "company", "contact", "contactus",
    "contact-us", "crew", "customer", "customers", "customerservice",
    "customer-service", "customer.service", "customersuccess",
    "customersupport", "deals", "department", "desk", "director",
    "dispatch", "donations", "editor", "emergency", "enquiries",
    "enquiry", "estimates", "events", "everyone", "feedback",
    "finance", "frontdesk", "front-desk", "general", "group",
    "hello", "help", "helpdesk", "home", "hostmaster", "hr",
    "humanresources", "info", "information", "inquiries", "inquiry",
    "intake", "investor", "investors", "jobs", "legal", "mail",
    "main", "management", "manager", "marketing", "media", "members",
    "membership", "newbusiness", "newpatients", "news", "newsletter",
    "no-reply", "noreply", "notifications", "office", "offices",
    "online", "operations", "ops", "orders", "owners", "patients",
    "payments", "payroll", "photos", "postmaster", "pr", "press",
    "privacy", "products", "projects", "promo", "promotions",
    "proposals", "purchasing", "questions", "quotes", "reception",
    "recruiting", "referrals", "register", "registrations", "rentals",
    "repairs", "reservations", "resumes", "retail", "reviews",
    "sales", "scheduling", "security", "service", "services",
    "shipping", "shop", "social", "staff", "store", "success",
    "support", "team", "tech", "techsupport", "tickets", "tourism",
    "travel", "urgent", "users", "visitors", "web", "webadmin",
    "webmaster", "website", "welcome", "wholesale",
}

_EMAIL_SHAPE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+"
    r"@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)


# ---------------------------------------------------------------------------
# Mail server (MX) lookup, cached per domain
# ---------------------------------------------------------------------------

_mx_cache: Dict[str, tuple] = {}


def _mx_native(domain: str) -> Optional[tuple]:
    """Ask the machine's own DNS. Returns (state, exchanges) or None
    when the local resolver cannot give an answer worth trusting."""
    if not DNSPYTHON_AVAILABLE:
        return None
    resolver = dns.resolver.Resolver()
    resolver.lifetime = 6.0
    try:
        answers = resolver.resolve(domain, "MX")
        exchanges = [str(r.exchange).strip() for r in answers]
        if all(e in ("", ".") for e in exchanges):
            return ("null_mx", [])
        return ("mx", [e.rstrip(".") for e in exchanges])
    except dns.resolver.NXDOMAIN:
        return ("nxdomain", [])
    except dns.resolver.NoAnswer:
        return ("no_mx", [])
    except Exception as e:
        logger.info(f"Native MX lookup for {domain} unavailable ({type(e).__name__}); trying DNS over HTTPS")
        return None


def _mx_over_https(domain: str) -> Optional[tuple]:
    """Ask a public resolver over HTTPS (DNS over HTTPS). Free, no
    key. Returns (state, exchanges) or None when neither answers."""
    attempts = [
        ("https://dns.google/resolve", {}),
        ("https://cloudflare-dns.com/dns-query", {"accept": "application/dns-json"}),
    ]
    for url, headers in attempts:
        try:
            resp = requests.get(
                url,
                params={"name": domain, "type": "MX"},
                headers=headers,
                timeout=8,
            )
            data = resp.json()
        except Exception:
            continue
        status = data.get("Status")
        if status == 3:
            return ("nxdomain", [])
        if status != 0:
            continue
        exchanges = []
        for answer in data.get("Answer", []):
            if answer.get("type") == 15:  # MX
                parts = str(answer.get("data", "")).split()
                if parts:
                    exchanges.append(parts[-1])
        if not exchanges:
            return ("no_mx", [])
        if all(e in ("", ".") for e in exchanges):
            return ("null_mx", [])
        return ("mx", [e.rstrip(".") for e in exchanges])
    return None


def lookup_mail_servers(domain: str) -> tuple:
    """
    Returns (state, exchanges) where state is one of:
    "mx" (mail servers found), "null_mx" (domain declares it takes
    no mail), "no_mx" (domain exists, publishes no mail servers),
    "nxdomain" (domain does not exist), "unknown" (could not check).
    """
    domain = (domain or "").lower().strip()
    if not domain:
        return ("unknown", [])
    if domain in _mx_cache:
        return _mx_cache[domain]
    result = _mx_native(domain)
    if result is None:
        result = _mx_over_https(domain)
    if result is None:
        result = ("unknown", [])
    _mx_cache[domain] = result
    return result


# ---------------------------------------------------------------------------
# Email checks
# ---------------------------------------------------------------------------

def _email_shape_problem(address: str) -> Optional[str]:
    """None when the shape is fine, else a plain reason."""
    if not address or not isinstance(address, str):
        return "the address is empty"
    address = address.strip()
    if len(address) > 254:
        return "the address is longer than any real address can be"
    if address.count("@") != 1:
        return "the address does not have exactly one @ in it"
    local, domain = address.rsplit("@", 1)
    if not local:
        return "there is nothing before the @"
    if len(local) > 64:
        return "the part before the @ is too long"
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return "the part before the @ has dots where no real address puts them"
    if not domain or "." not in domain:
        return "the domain has no dot in it, so it is not a full mail domain"
    tld = domain.rsplit(".", 1)[-1]
    if len(tld) < 2 or not tld.isalpha():
        return "the domain ending does not look like a real one"
    if not _EMAIL_SHAPE.match(address):
        return "the address has letters or marks a mail address cannot use"
    return None


def _email_kind(local: str) -> str:
    local = local.lower()
    if local in ROLE_LOCAL_PARTS:
        return "role box"
    head = re.split(r"[.\-_+]", local)[0]
    if head in ROLE_LOCAL_PARTS and head != local:
        return "role box"
    return "named person"


def verify_email(address: str) -> Dict:
    """Grade one email address with the free checks."""
    original = address
    address = (address or "").strip()
    result = {
        "address": original,
        "valid_shape": False,
        "kind": "unknown",
        "domain": None,
        "throwaway_domain": False,
        "domain_takes_mail": None,
        "mail_servers": [],
        "status": "",
        "reason": "",
    }

    problem = _email_shape_problem(address)
    if problem:
        result["status"] = "not a valid address shape"
        result["reason"] = problem
        return result
    result["valid_shape"] = True

    local, domain = address.rsplit("@", 1)
    domain = domain.lower()
    result["domain"] = domain
    result["kind"] = _email_kind(local)
    result["throwaway_domain"] = domain in DISPOSABLE_DOMAINS

    state, exchanges = lookup_mail_servers(domain)
    result["mail_servers"] = exchanges
    if state == "mx":
        result["domain_takes_mail"] = True
    elif state in ("null_mx", "no_mx", "nxdomain"):
        result["domain_takes_mail"] = False

    if result["throwaway_domain"]:
        result["status"] = "throwaway domain"
        result["reason"] = (
            "the domain is a known throwaway mail service; addresses there "
            "are made to be used once and dropped"
        )
    elif state == "mx":
        result["status"] = "domain takes mail"
        result["reason"] = "the domain publishes mail servers, so mail to it has somewhere to go"
    elif state == "null_mx":
        result["status"] = "domain takes no mail"
        result["reason"] = "the domain declares on purpose that it accepts no mail"
    elif state == "nxdomain":
        result["status"] = "domain takes no mail"
        result["reason"] = "the domain does not exist"
    elif state == "no_mx":
        result["status"] = "no mail servers published"
        result["reason"] = "the domain exists but lists no mail servers, so mail to it has no proper place to land"
    else:
        result["status"] = "could not check the domain"
        result["reason"] = "the mail server lookup did not answer, so this one is unproven either way"
    return result


# ---------------------------------------------------------------------------
# Phone checks
# ---------------------------------------------------------------------------

_PHONE_TYPE_WORDS = {}
if PHONENUMBERS_AVAILABLE:
    _PHONE_TYPE_WORDS = {
        PhoneNumberType.MOBILE: "mobile",
        PhoneNumberType.FIXED_LINE: "landline",
        PhoneNumberType.FIXED_LINE_OR_MOBILE: "landline or mobile",
        PhoneNumberType.TOLL_FREE: "toll free",
        PhoneNumberType.PREMIUM_RATE: "premium rate",
        PhoneNumberType.VOIP: "internet phone (VoIP)",
        PhoneNumberType.PAGER: "pager",
        PhoneNumberType.PERSONAL_NUMBER: "personal number",
        PhoneNumberType.SHARED_COST: "shared cost",
        PhoneNumberType.UAN: "company number (UAN)",
        PhoneNumberType.UNKNOWN: "unknown kind",
    }


def _fake_pattern_problem(digits: str) -> Optional[str]:
    """Patterns no real business line carries. Digits only input."""
    if len(digits) >= 7 and len(set(digits)) == 1:
        return "every digit is the same, which no real number does"
    national = digits[-10:] if len(digits) >= 10 else digits
    if len(national) == 10 and national[3:6] == "555":
        return (
            "the exchange is 555, the range films and ads use for fake "
            "numbers; real businesses are not given 555 numbers"
        )
    if "1234567" in digits or "123456789" in digits:
        return "the digits run in a counting pattern, which no real number does"
    return None


def verify_phone(raw: str, default_region: str = "US") -> Dict:
    """Grade one phone number with the free checks."""
    result = {
        "number": raw,
        "valid": False,
        "kind": "unknown kind",
        "country": None,
        "e164": None,
        "status": "",
        "reason": "",
    }
    text = (raw or "").strip()
    digits = re.sub(r"\D", "", text)
    if not digits:
        result["status"] = "cannot be real"
        result["reason"] = "there are no digits in it at all"
        return result

    fake = _fake_pattern_problem(digits)

    if not PHONENUMBERS_AVAILABLE:
        if fake:
            result["status"] = "cannot be real"
            result["reason"] = fake
        elif 7 <= len(digits) <= 15:
            result["status"] = "right shape, not confirmed"
            result["reason"] = "checked with basic rules only; the number library is not installed on this service"
        else:
            result["status"] = "cannot be real"
            result["reason"] = "the digit count fits no real phone number"
        return result

    try:
        if text.startswith("+"):
            number = phonenumbers.parse(text, None)
        else:
            number = phonenumbers.parse(text, default_region)
    except NumberParseException as e:
        result["status"] = "cannot be real"
        result["reason"] = f"it does not read as a phone number ({e})"
        return result

    result["country"] = phonenumbers.region_code_for_number(number)
    result["e164"] = phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
    result["kind"] = _PHONE_TYPE_WORDS.get(phonenumbers.number_type(number), "unknown kind")

    if fake:
        result["status"] = "cannot be real"
        result["reason"] = fake
        return result

    if phonenumbers.is_valid_number(number):
        result["valid"] = True
        result["status"] = "looks real"
        result["reason"] = "the number fits an assigned range for its country"
        return result

    why_not = phonenumbers.is_possible_number_with_reason(number)
    if why_not not in (phonenumbers.ValidationResult.IS_POSSIBLE,
                       phonenumbers.ValidationResult.IS_POSSIBLE_LOCAL_ONLY):
        reasons = {
            phonenumbers.ValidationResult.INVALID_COUNTRY_CODE: "the country code is not a real one",
            phonenumbers.ValidationResult.TOO_SHORT: "it is too short to be a real number",
            phonenumbers.ValidationResult.TOO_LONG: "it is too long to be a real number",
            phonenumbers.ValidationResult.INVALID_LENGTH: "the length fits no real number in its country",
        }
        result["status"] = "cannot be real"
        result["reason"] = reasons.get(why_not, "the length fits no real number in its country")
        return result

    result["status"] = "right shape, not confirmed"
    result["reason"] = (
        "the length and shape fit a real number, but the pattern is not in "
        "an assigned range the free numbering data can confirm"
    )
    return result


# ---------------------------------------------------------------------------
# Whole record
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


def verify_record(record: Dict) -> Dict:
    """
    Build the verification block for one business record. Pure: the
    record itself is not changed; the caller attaches the block.
    """
    emails = [verify_email(e) for e in _record_emails(record)]
    phones = [verify_phone(p) for p in _record_phones(record)]

    good_emails = [e for e in emails if e["domain_takes_mail"] is True and not e["throwaway_domain"]]
    best_email = None
    for candidate in good_emails:
        if candidate["kind"] == "named person":
            best_email = candidate["address"]
            break
    if best_email is None and good_emails:
        best_email = good_emails[0]["address"]

    best_phone = None
    for candidate in phones:
        if candidate["status"] == "looks real":
            best_phone = candidate["number"]
            break

    return {
        "checked_at": datetime.now().isoformat(),
        "method": "free local checks",
        "emails": emails,
        "phones": phones,
        "summary": {
            "emails_checked": len(emails),
            "emails_domain_takes_mail": sum(1 for e in emails if e["domain_takes_mail"] is True),
            "emails_flagged": sum(1 for e in emails if e["status"] != "domain takes mail"),
            "phones_checked": len(phones),
            "phones_look_real": sum(1 for p in phones if p["status"] == "looks real"),
            "phones_flagged": sum(1 for p in phones if p["status"] != "looks real"),
            "best_email": best_email,
            "best_phone": best_phone,
        },
        "note": (
            "Free checks only: address shape, whether the domain takes "
            "mail, and the number pattern against the numbering plans. "
            "We do not check that an exact mailbox exists, and we do "
            "not ring or probe the number."
        ),
    }
