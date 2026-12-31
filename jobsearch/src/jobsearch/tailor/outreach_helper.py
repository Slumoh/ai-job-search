"""Spam Act 2003-compliant contact discovery and outreach drafting helpers.

Design guardrails (gap-audit rules):
- Parse only job-ad text the caller supplies; never scrape web/LinkedIn for emails.
- LinkedIn is manual-only: generate one-click Google X-ray search URLs with
  :func:`urllib.parse.quote_plus` and a plain ``https://www.linkedin.com/`` link.
- Email send gate: ONLY ``published_role`` or ``published_work`` addresses with
  a source quote/URL are sendable. ``verified_pattern`` / ``guessed`` are always
  blocked. ``apply_online_only`` / ``do_not_contact`` / ``no_agencies`` ads block
  outreach.
- Every draft identifies the real sender with working contact details
  (Spam Act s 17) and includes a clear polite opt-out (Spam Act s 18).
- Hard cap: 2 touches. Touch 2 is a same-thread follow-up only after 5 business
  days (window 5-7 business days); ``is_outreach_allowed`` enforces the gate,
  suppression/opt-out and max-touch cap.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote_plus

from jobsearch.config import RuntimeConfig
from jobsearch.db.store import JobStore
from jobsearch.models import CandidateProfile
from jobsearch.tailor.compose import clean_text

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
EMAIL_RE = re.compile(
    r"(?<![\w.+-])([A-Z0-9._%+-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)+)(?![\w-]|\.[A-Za-z0-9])",
    re.I,
)
PHONE_RE = re.compile(
    r"(?:(?:\+|00)\d{1,3}[\s.\-()]*\d(?:[\s.\-()]*\d){6,13}"
    r"|\(?0\d{1,4}\)?[\s.\-]*\d{3,4}[\s.\-]*\d{3,4})"
)
NAME = r"(?P<name>[A-Z][a-z]+(?:[ '-][A-Z][a-z]+){1,3})"
HONORIFIC = r"(?:Dr|Prof|Mr|Ms|Mrs|Mx)\.?\s*"
HONORIFIC_OPT = r"(?:(?:Dr|Prof|Mr|Ms|Mrs|Mx)\.?\s*)?"

CONTACT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "contact_officer",
        re.compile(
            rf"(?i:\b(?:agency\s+)?contact\s+officer\b)[^.\n]{{0,90}}?{HONORIFIC_OPT}{NAME}"
        ),
    ),
    (
        "further_info",
        re.compile(
            rf"(?i:\b(?:for\s+(?:further|more)\s+information|enquiries|inquiries|questions)\b)"
            rf"[^.\n]{{0,120}}?(?i:\b(?:contact|email|call)\s+){HONORIFIC_OPT}{NAME}"
        ),
    ),
    (
        "please_contact",
        re.compile(rf"(?i:\b(?:please\s+)?contact\s+){HONORIFIC_OPT}{NAME}"),
    ),
    (
        "contact_colon",
        re.compile(rf"(?i:\bcontact\s*[:\-]\s*){HONORIFIC_OPT}{NAME}"),
    ),
    (
        "enquiries_colon",
        re.compile(
            rf"(?i:\b(?:enquiries|inquiries|contact\s+officer|agency\s+contact\s+officer)\s*[:\-]\s*)"
            rf"{HONORIFIC_OPT}{NAME}"
        ),
    ),
    (
        "send_to",
        re.compile(
            rf"(?i:\b(?:send|submit|email|forward)\b)[^.\n]{{0,90}}?"
            rf"(?i:\b(?:application|applications|resume|résumé|cv|cover\s+letter)\b)"
            rf"[^.\n]{{0,70}}?(?i:\bto\s+){HONORIFIC_OPT}{NAME}"
        ),
    ),
    (
        "named_role",
        re.compile(
            rf"(?i:\b(?:hiring\s+manager|team\s+lead|analytics\s+lead|data\s+manager|"
            rf"talent\s+acquisition(?:\s+partner)?|recruiter|manager|supervisor|"
            rf"research\s+fellow|senior\s+lecturer|associate\s+professor)\s*[:\-]\s*)"
            rf"{HONORIFIC_OPT}{NAME}"
        ),
    ),
]

GENERIC_NAME_WORDS = {
    "team",
    "us",
    "hr",
    "human",
    "resources",
    "recruitment",
    "recruiting",
    "officer",
    "contact",
    "agency",
    "the",
    "our",
    "hiring",
    "manager",
    "lead",
    "careers",
    "people",
    "talent",
    "acquisition",
    "enquiries",
    "inquiries",
    "information",
    "please",
    "email",
    "applications",
    "application",
    "resumes",
    "resume",
    "candidates",
    "candidate",
    "all",
    "any",
    "questions",
    "further",
    "more",
    "university",
    "department",
}

# Only explicit recruiting/careers/jobs/talent/HR/hiring mailboxes are role
# addresses. Generic company inboxes (info@, privacy@, support@, etc.) must
# never be treated as sendable outreach contacts.
ROLE_MAILBOX_PREFIXES = (
    "jobs",
    "job",
    "careers",
    "career",
    "recruit",
    "recruiter",
    "recruiting",
    "recruitment",
    "talent",
    "hiring",
    "hr",
    "humanresources",
    "apply",
    "applications",
    "vacancies",
    "vacancy",
)
NOREPLY_PREFIXES = (
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "do_not_reply",
    "no_reply",
)
# Generic/non-recruiting local parts that must default to unknown/blocked even
# when they happen to contain a dot or hyphen.
NON_RECRUITING_PREFIXES = (
    "privacy",
    "newsletter",
    "news",
    "marketing",
    "legal",
    "support",
    "help",
    "helpdesk",
    "billing",
    "accounts",
    "finance",
    "payroll",
    "sales",
    "hello",
    "info",
    "information",
    "admin",
    "office",
    "team",
    "contact",
    "enquiries",
    "enquiry",
    "inquiries",
    "inquiry",
    "media",
    "press",
    "security",
    "abuse",
    "webmaster",
    "postmaster",
    "unsubscribe",
    "events",
    "community",
    "partnerships",
)

OPT_OUT_LINE = (
    "If you'd prefer not to receive follow-up messages from me, just reply "
    "'no thanks' and I won't write again. You can also reply 'unsubscribe' and I'll remove you."
)
OPT_OUT_LINE_TOUCH2 = (
    "Just reply 'no thanks' or 'unsubscribe' and I won't follow up again."
)

BLOCKING_POLICIES = {"apply_online_only", "do_not_contact", "no_agencies"}
SENDABLE_STATUSES = {"published_role", "published_work"}
MAX_TOUCHES = 2
FOLLOWUP_MIN_BUSINESS_DAYS = 5
FOLLOWUP_MAX_BUSINESS_DAYS = 7

POLICY_PATTERNS: dict[str, re.Pattern[str]] = {
    "do_not_contact": re.compile(
        r"(?i)\b(?:do\s+not\s+contact|don'?t\s+contact|no\s+contact|do\s+not\s+email|"
        r"don'?t\s+email|no\s+unsolicited\s+(?:applications?|contact|emails?|messages?)|"
        r"not\s+to\s+be\s+contacted)\b"
    ),
    "apply_online_only": re.compile(
        r"(?i)\b(?:apply\s+online(?:\s+only)?|online\s+applications?\s+only|"
        r"applications?\s+(?:must|should)\s+be\s+(?:submitted|made)\s+online|"
        r"no\s+email\s+applications?|no\s+emailed\s+applications?|"
        r"do\s+not\s+(?:send|submit|email)\s+(?:your\s+)?applications?\s+"
        r"(?:by|via|through)\s+email|"
        r"applications?\s+(?:cannot|can\s*not|will\s+not|won'?t|must\s+not)\s+"
        r"be\s+(?:sent|submitted|emailed)\s+(?:by|via|through)?\s*email|"
        r"no\s+applications?\s+(?:by|via|through)\s+email|"
        r"apply\s+via\s+(?:the\s+|our\s+)?(?:portal|website|site|link)(?:\s+only)?|"
        r"(?:apply|submit|applications?)\s+(?:via|through)\s+(?:the\s+|our\s+)?"
        r"(?:careers?\s+)?(?:portal|website)|"
        r"\bvia\s+(?:the\s+|our\s+)?(?:careers?\s+)?portal|"
        r"applications?\s+only\s+through\s+(?:the\s+)?(?:portal|website))\b"
    ),
    "no_agencies": re.compile(
        r"(?i)\b(?:strictly\s+no\s+agencies|no\s+agencies|no\s+agency|"
        r"agency\s+(?:applications?|submissions?|cvs?)\s+(?:will\s+)?not\s+be\s+accepted|"
        r"agencies\s+please\s+do\s+not)\b"
    ),
    "send_application_to_contact": re.compile(
        r"(?i)\b(?:send|submit|email|forward)\s+(?:your\s+)?"
        r"(?:application|applications|resume|résumé|cv|cover\s+letter)\b[^.\n]{0,70}\bto\b"
    ),
    "contact_for_questions": re.compile(
        r"(?i)\b(?:contact\s+officer|for\s+(?:further|more)\s+information|"
        r"enquiries|inquiries|questions|contact\s+(?:us|me|[A-Z][a-z]+))\b"
    ),
}

TITLE_RE = re.compile(
    r"(?i)\b(agency\s+contact\s+officer|contact\s+officer|hiring\s+manager|"
    r"team\s+lead|analytics\s+lead|data\s+manager|head\s+of\s+data|"
    r"talent\s+acquisition(?:\s+partner)?|graduate\s+recruiter|recruiter|"
    r"early\s+careers(?:\s+manager)?|research\s+fellow|senior\s+lecturer|"
    r"associate\s+professor|assistant\s+professor|professor|lecturer|"
    r"people\s+(?:and|&)\s+culture\s+advisor|hr\s+advisor|business\s+manager)\b"
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _slice_quote(text: str, start: int, end: int, *, max_len: int = 500) -> str:
    """Return an exact snippet around a match (max ~max_len chars)."""

    if not text:
        return ""
    left = max(0, start - 120)
    right = min(len(text), max(end + 160, start + 320))
    quote = text[left:right].strip()
    # Prefer snapping to line boundaries where practical.
    if "\n" in quote:
        lines = [line.strip() for line in quote.splitlines() if line.strip()]
        quote = " ".join(lines)
    quote = re.sub(r"\s+", " ", quote).strip()
    if len(quote) > max_len:
        quote = quote[:max_len].rsplit(" ", 1)[0].rstrip(" ,;") + "..."
    return quote


def _clean_name(raw: str) -> str | None:
    value = clean_text(raw)
    if not value:
        return None
    value = re.sub(rf"(?i)^{HONORIFIC}", "", value).strip(" ,.;:-")
    value = re.sub(r"\s+", " ", value)
    words = value.split()
    if len(words) < 2 or len(words) > 5:
        return None
    lowered = [w.lower().strip(".,") for w in words]
    if any(w in GENERIC_NAME_WORDS for w in lowered):
        return None
    if not all(w[:1].isupper() for w in words if w):
        return None
    return value


def _first_name(full_name: str | None) -> str | None:
    if not full_name:
        return None
    cleaned = re.sub(rf"(?i)^{HONORIFIC}", "", clean_text(full_name)).strip()
    parts = cleaned.split()
    return parts[0] if parts else None


def _local_part(address: str) -> str:
    addr = (address or "").strip().lower()
    return addr.split("@", 1)[0] if "@" in addr else addr


def _local_prefix_match(local: str, prefix: str) -> bool:
    if not local or not prefix:
        return False
    if local == prefix:
        return True
    if local.startswith(prefix) and len(local) > len(prefix):
        nxt = local[len(prefix)]
        if nxt in "._+-" or nxt.isdigit():
            return True
    return False


def _is_non_recruiting_local(local: str) -> bool:
    return any(
        _local_prefix_match(local, prefix)
        for prefix in (*NOREPLY_PREFIXES, *NON_RECRUITING_PREFIXES)
    )


def _is_role_mailbox(address: str) -> bool:
    local = _local_part(address)
    if not local or _is_non_recruiting_local(local):
        return False
    return any(_local_prefix_match(local, prefix) for prefix in ROLE_MAILBOX_PREFIXES)


def _local_matches_contact(local: str, contact_name: str | None) -> bool:
    if not local or not contact_name:
        return False
    local_tokens = {t for t in re.findall(r"[a-z]+", local.lower()) if len(t) >= 2}
    name_tokens = [
        t for t in re.findall(r"[a-z]+", contact_name.lower()) if len(t) >= 2
    ]
    if not local_tokens or not name_tokens:
        return False
    if any(token in local_tokens for token in name_tokens):
        return True
    compact_local = re.sub(r"[^a-z]", "", local.lower())
    if len(name_tokens) >= 2 and compact_local == name_tokens[0][0] + name_tokens[-1]:
        return True
    return False


def _quote_supports_address(
    address: str,
    quote: str,
    *,
    named_contact: str | None = None,
) -> bool:
    """True when *quote* is an address-specific source for a work email."""
    addr = (address or "").strip().lower()
    q = clean_text(quote)
    if not addr or "@" not in addr or not q:
        return False
    if addr not in q.lower():
        return False
    local = _local_part(addr)
    if _is_non_recruiting_local(local):
        return False
    if _is_role_mailbox(addr):
        return True
    if named_contact and _local_matches_contact(local, named_contact):
        return True
    local_tokens = [
        t
        for t in re.findall(r"[a-z]+", local)
        if len(t) >= 2 and t not in GENERIC_NAME_WORDS
    ]
    if not local_tokens:
        return False
    for token in local_tokens:
        if re.search(
            rf"(?<![A-Za-z]){re.escape(token.capitalize())}(?![A-Za-z])", q
        ) or re.search(rf"(?<![A-Za-z]){re.escape(token.upper())}(?![A-Za-z])", q):
            return True
    return False


def _classify_ad_email(address: str, *, named_contact: str | None = None) -> str:
    local = _local_part(address)
    if not local:
        return "unknown"
    if _is_non_recruiting_local(local):
        return "unknown"
    if any(_local_prefix_match(local, prefix) for prefix in ROLE_MAILBOX_PREFIXES):
        return "published_role"
    if named_contact and _local_matches_contact(local, named_contact):
        return "published_work"
    # Unmatched/generic local parts (and bare names without recruiting role
    # context) default to unknown, never published_work.
    return "unknown"


def _find_phone(text: str) -> str | None:
    for match in PHONE_RE.finditer(text or ""):
        raw = match.group(0).strip()
        digits = re.sub(r"\D", "", raw)
        if 8 <= len(digits) <= 15:
            if re.fullmatch(r"(?:19|20)\d{2}\s*[-–—]\s*(?:19|20)\d{2}", raw):
                continue
            # Avoid matching plain year ranges and long numeric IDs from emails.
            if re.fullmatch(r"\d{4}\s*[-–—]\s*\d{4}", raw):
                continue
            return re.sub(r"\s+", " ", raw).strip()
    return None


def _detect_policy_flags(text: str) -> dict[str, bool]:
    return {
        "do_not_contact": bool(POLICY_PATTERNS["do_not_contact"].search(text)),
        "apply_online_only": bool(POLICY_PATTERNS["apply_online_only"].search(text)),
        "no_agencies": bool(POLICY_PATTERNS["no_agencies"].search(text)),
        "send_application_to_contact": bool(
            POLICY_PATTERNS["send_application_to_contact"].search(text)
        ),
        "contact_for_questions": bool(
            POLICY_PATTERNS["contact_for_questions"].search(text)
        ),
    }


def _policy_from_flags(flags: dict[str, bool]) -> str:
    if flags.get("do_not_contact"):
        return "do_not_contact"
    if flags.get("apply_online_only"):
        return "apply_online_only"
    if flags.get("no_agencies"):
        return "no_agencies"
    if flags.get("send_application_to_contact"):
        return "send_application_to_contact"
    if flags.get("contact_for_questions"):
        return "contact_for_questions"
    return "unknown"


# ---------------------------------------------------------------------------
# 1. Job-ad contact extractor (strictly local text only)
# ---------------------------------------------------------------------------
def extract_ad_contacts(description_text: str) -> dict[str, Any]:
    """Extract named contact, published email(s), phone and ad policy from ad text."""

    text = (description_text or "").replace("\r\n", "\n").replace("\r", "\n")
    flags = _detect_policy_flags(text)
    policy = _policy_from_flags(flags)

    # Find named contact from deterministic patterns (earliest / specific wins).
    contact_name: str | None = None
    contact_span: tuple[int, int] | None = None
    contact_pattern_name: str | None = None
    for name, pattern in CONTACT_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        cleaned = _clean_name(match.group("name"))
        if not cleaned:
            continue
        contact_name = cleaned
        contact_span = (match.start(), match.end())
        contact_pattern_name = name
        break

    email_records: list[tuple[re.Match[str], str]] = []
    seen_emails: set[str] = set()
    for match in EMAIL_RE.finditer(text):
        addr = match.group(1).strip(".,;:")
        key = addr.lower()
        if key in seen_emails:
            continue
        seen_emails.add(key)
        email_records.append((match, addr))

    emails: list[dict[str, Any]] = []
    email_spans: dict[str, tuple[int, int]] = {}
    for match, addr in email_records:
        distance = None
        if contact_span:
            distance = min(
                abs(match.start() - contact_span[1]),
                abs(contact_span[0] - match.end()),
            )
        near_contact = bool(
            contact_name and contact_span and distance is not None and distance <= 220
        )
        status = _classify_ad_email(
            addr, named_contact=contact_name if near_contact else None
        )
        quote = _slice_quote(text, match.start(), match.end())
        sendable = bool(
            quote
            and policy not in BLOCKING_POLICIES
            and (
                (status == "published_role" and _is_role_mailbox(addr))
                or (
                    status == "published_work"
                    and _quote_supports_address(
                        addr, quote, named_contact=contact_name if near_contact else None
                    )
                )
            )
        )
        emails.append(
            {
                "email": addr,
                "status": status,
                "source_type": "job_ad",
                "source_quote": quote,
                "sendable": sendable,
            }
        )
        email_spans[addr.lower()] = (match.start(), match.end())

    # Pair named contact with the closest email in the same paragraph (~220 chars).
    contact_email: str | None = None
    contact_email_status: str | None = None
    if contact_name and contact_span:
        candidates: list[tuple[int, int, dict[str, Any]]] = []
        for entry in emails:
            span = email_spans.get(entry["email"].lower())
            if not span or entry["status"] not in SENDABLE_STATUSES:
                continue
            distance = min(
                abs(span[0] - contact_span[1]), abs(contact_span[0] - span[1])
            )
            if distance <= 220:
                # Prefer the named-contact work mailbox over a generic role inbox.
                status_rank = 0 if entry["status"] == "published_work" else 1
                candidates.append((status_rank, distance, entry))
        if candidates:
            candidates.sort(key=lambda row: (row[0], row[1]))
            contact_email = candidates[0][2]["email"]
            contact_email_status = candidates[0][2]["status"]

    if contact_email is None:
        usable = [e for e in emails if e["status"] in SENDABLE_STATUSES]
        if usable:
            contact_email = usable[0]["email"]
            contact_email_status = usable[0]["status"]

    contact_phone = _find_phone(text)
    contact_title: str | None = None
    if contact_name:
        if contact_span:
            snippet = text[max(0, contact_span[0] - 120) : min(len(text), contact_span[1] + 120)]
        else:
            snippet = text
        title_match = TITLE_RE.search(snippet)
        if title_match:
            contact_title = clean_text(title_match.group(1))
            # Normalize common role titles to title case for display.
            contact_title = " ".join(
                word.upper() if word.lower() in {"hr", "aps"} else word.capitalize()
                for word in contact_title.split()
            )

    # Source quote: prefer the contact span, else email quote.
    source_quote = ""
    if contact_span:
        source_quote = _slice_quote(text, contact_span[0], contact_span[1])
    elif contact_email:
        entry = next((e for e in emails if e["email"].lower() == contact_email.lower()), None)
        source_quote = entry["source_quote"] if entry else ""
    elif emails:
        source_quote = emails[0]["source_quote"]

    if contact_name:
        low_title = (contact_title or "").lower()
        if any(word in low_title for word in ("recruiter", "talent acquisition", "early careers")):
            contact_role_type = "recruiter"
        elif any(word in low_title for word in ("hiring manager", "data manager", "manager")):
            contact_role_type = "hiring_manager"
        elif "lead" in low_title:
            contact_role_type = "team_lead"
        else:
            contact_role_type = "named_in_ad"
    elif contact_email:
        contact_role_type = "generic"
    else:
        contact_role_type = "unknown"

    if contact_name and contact_email and source_quote:
        confidence = 0.92
    elif contact_name and contact_email:
        confidence = 0.85
    elif contact_name:
        confidence = 0.65
    elif contact_email and contact_phone:
        confidence = 0.72
    elif contact_email:
        confidence = 0.6
    elif contact_phone:
        confidence = 0.3
    else:
        confidence = 0.0

    outreach_blocked = policy in BLOCKING_POLICIES
    block_reason = None
    if policy == "do_not_contact":
        block_reason = "Ad states do not contact / no unsolicited applications."
    elif policy == "apply_online_only":
        block_reason = "Ad states apply online only / no email applications."
    elif policy == "no_agencies":
        block_reason = "Ad states no agencies; do not send unsolicited/agency outreach."

    if outreach_blocked:
        for entry in emails:
            entry["sendable"] = False

    return {
        "contact_name": contact_name,
        "contact_first_name": _first_name(contact_name),
        "contact_title": contact_title,
        "contact_email": contact_email,
        "contact_email_status": contact_email_status,
        "contact_phone": contact_phone,
        "contact_role_type": contact_role_type,
        "ad_contact_policy": policy,
        "policy_flags": flags,
        "no_agencies": flags.get("no_agencies", False),
        "do_not_contact": flags.get("do_not_contact", False),
        "outreach_blocked": outreach_blocked,
        "outreach_block_reason": block_reason,
        "contact_source_quote": source_quote,
        "contact_source_type": "job_ad" if (contact_name or contact_email) else None,
        "contact_confidence": confidence,
        "contact_pattern": contact_pattern_name,
        "emails": emails,
    }


# ---------------------------------------------------------------------------
# 2. Contact discovery pack (Google X-ray links + strict sendability gate)
# ---------------------------------------------------------------------------
def _google_xray(query: str) -> str:
    return "https://www.google.com/search?q=" + quote_plus(query)


def _domain_from_url(url: str) -> str:
    value = clean_text(url).lower()
    match = re.search(r"https?://([^/]+)", value)
    if not match:
        return ""
    host = match.group(1).split(":", 1)[0]
    if host.startswith("www."):
        host = host[4:]
    return host


def _email_sendable(
    status: str | None,
    *,
    source_quote: str | None,
    source_url: str | None,
    policy: str | None,
    email: str | None = None,
) -> tuple[bool, str]:
    if status not in SENDABLE_STATUSES:
        if status in {"verified_pattern", "guessed"}:
            return False, f"blocked_status_{status}: pattern verification is not consent"
        return False, "not_published_role_or_work"
    if policy in BLOCKING_POLICIES:
        return False, f"blocked_ad_policy_{policy}"
    quote = clean_text(source_quote)
    url = clean_text(source_url)
    if status == "published_role":
        if email and not _is_role_mailbox(email):
            return False, "not_recruiting_role_mailbox"
        if quote and email and email.strip().lower() not in quote.lower():
            return False, "source_quote_not_address_specific"
        if not (quote or url):
            return False, "missing_source_quote_or_url"
        return True, "ok"
    # published_work: requires an address-specific quote naming the contact.
    if not quote and not url:
        return False, "missing_source_quote_or_url"
    if not quote:
        return False, "missing_address_specific_source_quote"
    if email and not _quote_supports_address(email, quote):
        return False, "source_quote_not_address_specific"
    return True, "ok"


def build_contact_discovery_pack(
    job: dict[str, Any], profile: CandidateProfile
) -> dict[str, Any]:
    """Build manual LinkedIn Google X-ray links + strict email sendability gate.

    ZERO network calls and ZERO LinkedIn scraping/fetching: this function only
    performs deterministic string and URL construction.
    """

    job = job or {}
    company = clean_text(job.get("company") or "")
    role_title = clean_text(job.get("title") or "")
    description = (
        job.get("description_md")
        or job.get("description_text")
        or job.get("description")
        or ""
    )
    extracted = extract_ad_contacts(str(description))

    job_url = clean_text(
        job.get("canonical_url")
        or job.get("job_url")
        or job.get("url")
        or job.get("apply_url")
        or ""
    )
    policy = clean_text(job.get("ad_contact_policy") or "") or extracted.get("ad_contact_policy") or "unknown"
    if policy not in {
        "apply_online_only",
        "do_not_contact",
        "no_agencies",
        "send_application_to_contact",
        "contact_for_questions",
        "unknown",
    }:
        policy = extracted.get("ad_contact_policy") or "unknown"
    if extracted.get("outreach_blocked") and policy not in BLOCKING_POLICIES:
        policy = extracted.get("ad_contact_policy") or "do_not_contact"
    if job.get("do_not_contact") or job.get("outreach_blocked"):
        policy = "do_not_contact"
    elif job.get("no_agencies") and policy not in BLOCKING_POLICIES:
        policy = "no_agencies"

    university = ""
    if profile.education:
        university = clean_text(profile.education[0].institution)
    school_for_query = university or "alumni"

    # Exact required Google X-ray queries, URL-encoded via quote_plus.
    alumni_query = f'site:linkedin.com/in "{company}" "{school_for_query}"'
    hiring_manager_query = (
        f'site:linkedin.com/in "{company}" '
        '("Hiring Manager" OR "Analytics Lead" OR "Data Manager" OR "Team Lead")'
    )
    recruiter_query = (
        f'site:linkedin.com/in "{company}" '
        '("Talent Acquisition" OR "Graduate Recruiter" OR "Recruiter")'
    )
    xray_alumni = _google_xray(alumni_query)
    xray_hiring_manager = _google_xray(hiring_manager_query)
    xray_recruiter = _google_xray(recruiter_query)

    linkedin_manual_query = f"{company} {university or 'hiring manager'}".strip()
    open_linkedin = "https://www.linkedin.com/"

    links: dict[str, Any] = {
        "xray_alumni": xray_alumni,
        "xray_hiring_manager": xray_hiring_manager,
        "xray_recruiter": xray_recruiter,
        "xray_alumni_url": xray_alumni,
        "xray_hiring_manager_url": xray_hiring_manager,
        "xray_recruiter_url": xray_recruiter,
        "linkedin_manual_query": linkedin_manual_query,
        "linkedin_url": open_linkedin,
        "open_linkedin": open_linkedin,
        "linkedin_search_url": open_linkedin,
    }

    # Optional domain discovery links (still no fetching).
    domain = ""
    if extracted.get("contact_email") and "@" in str(extracted["contact_email"]):
        domain = str(extracted["contact_email"]).split("@", 1)[1].lower()
    if not domain and job_url:
        candidate_domain = _domain_from_url(job_url)
        if candidate_domain and not any(
            candidate_domain.endswith(sfx)
            for sfx in ("greenhouse.io", "lever.co", "workday.com", "seek.com.au", "linkedin.com")
        ):
            domain = candidate_domain
    if domain:
        links["xray_team"] = _google_xray(
            f'site:{domain} ("team" OR "leadership" OR "about us" OR "our people")'
        )
        links["xray_email"] = _google_xray(
            f'site:{domain} ("@{domain}" OR "email us" OR "contact")'
        )
        links["hunter_url"] = f"https://hunter.io/search/{domain}"
        links["mx_url"] = f"https://dns.google/resolve?name={domain}&type=MX"
        links["company_domain"] = domain

    # Build strict contact entries from ad extraction + any explicit job fields.
    contacts: list[dict[str, Any]] = []
    blocked_reasons: list[str] = []

    for entry in extracted.get("emails", []):
        quote = clean_text(entry.get("source_quote") or "")
        status = str(entry.get("status") or "unknown")
        sendable, reason = _email_sendable(
            status,
            source_quote=quote,
            source_url="",
            policy=policy,
            email=str(entry.get("email") or ""),
        )
        contacts.append(
            {
                "email": entry.get("email"),
                "status": status,
                "email_status": status,
                "sendable": sendable,
                "sendable_reason": reason,
                "source_type": "job_ad",
                "source_quote": quote,
                "source_url": job_url,
                "consent_basis": (
                    "published_role_address"
                    if status == "published_role"
                    else "published_work_address"
                    if status == "published_work"
                    else "unknown"
                ),
            }
        )
        if not sendable:
            blocked_reasons.append(f"{entry.get('email')}: {reason}")

    # Explicit contact fields on the job (e.g. injected by another workflow).
    # Never inherit the generic job URL or another contact's quote as evidence:
    # explicit addresses need their own address-specific source evidence.
    contact_obj = job.get("contact") if isinstance(job.get("contact"), dict) else {}
    explicit_email = clean_text(
        job.get("contact_email")
        or job.get("recipient_contact")
        or contact_obj.get("email")
        or ""
    )
    explicit_status = clean_text(
        job.get("contact_email_status")
        or job.get("email_status")
        or contact_obj.get("email_status")
        or ""
    )
    explicit_quote = clean_text(
        job.get("contact_source_quote")
        or job.get("source_quote")
        or contact_obj.get("source_quote")
        or ""
    )
    explicit_source_url = clean_text(
        job.get("contact_email_source_url")
        or job.get("contact_source_url")
        or contact_obj.get("source_url")
        or ""
    )
    explicit_policy = clean_text(job.get("ad_contact_policy") or "") or policy
    if explicit_email and not any(
        str(c.get("email") or "").lower() == explicit_email.lower() for c in contacts
    ):
        if explicit_status in {"guessed", "verified_pattern"}:
            status = explicit_status
        else:
            status = _classify_ad_email(explicit_email)
            local = _local_part(explicit_email)
            if (
                status == "unknown"
                and not _is_non_recruiting_local(local)
                and explicit_status == "published_work"
            ):
                # Caller may assert published_work, but sendability still
                # requires an address-specific quote naming the contact.
                status = "published_work"
        sendable, reason = _email_sendable(
            status,
            source_quote=explicit_quote,
            source_url=explicit_source_url,
            policy=explicit_policy,
            email=explicit_email,
        )
        contacts.append(
            {
                "email": explicit_email,
                "status": status,
                "email_status": status,
                "sendable": sendable,
                "sendable_reason": reason,
                "source_type": job.get("contact_email_source_type") or "job_ad",
                "source_quote": explicit_quote,
                "source_url": explicit_source_url,
                "consent_basis": (
                    "published_role_address"
                    if status == "published_role"
                    else "published_work_address"
                    if status == "published_work"
                    else "unknown"
                ),
            }
        )
        if not sendable:
            blocked_reasons.append(f"{explicit_email}: {reason}")
    elif explicit_email and explicit_status:
        # Existing contact entry may have come from ad parsing; keep strict gate
        # deterministic if caller explicitly supplied guessed/verified_pattern.
        for entry in contacts:
            if str(entry.get("email") or "").lower() == explicit_email.lower():
                if explicit_status not in SENDABLE_STATUSES:
                    entry["status"] = explicit_status
                    entry["email_status"] = explicit_status
                    entry["sendable"] = False
                    entry["sendable_reason"] = (
                        f"blocked_status_{explicit_status}: pattern verification is not consent"
                    )
                    blocked_reasons.append(f"{explicit_email}: blocked_status_{explicit_status}")

    # If ad policy blocks outreach, force all entries non-sendable.
    if policy in BLOCKING_POLICIES or extracted.get("outreach_blocked"):
        for entry in contacts:
            if entry.get("sendable"):
                entry["sendable"] = False
                entry["sendable_reason"] = f"blocked_ad_policy_{policy}"
                blocked_reasons.append(f"{entry.get('email')}: blocked_ad_policy_{policy}")

    sendable_emails = [c for c in contacts if c.get("sendable")]

    contact_summary = {
        "name": extracted.get("contact_name"),
        "first_name": extracted.get("contact_first_name"),
        "title": extracted.get("contact_title"),
        "email": extracted.get("contact_email"),
        "email_status": extracted.get("contact_email_status"),
        "phone": extracted.get("contact_phone"),
        "role_type": extracted.get("contact_role_type"),
        "ad_contact_policy": policy,
        "source_quote": extracted.get("contact_source_quote") or "",
        "confidence": extracted.get("contact_confidence", 0.0),
    }

    pack: dict[str, Any] = {
        "job_id": job.get("id") or job.get("job_id"),
        "company": company,
        "role_title": role_title,
        "contact": contact_summary,
        "extracted": extracted,
        "contacts": contacts,
        "sendable": bool(sendable_emails),
        "sendable_emails": sendable_emails,
        "sendable_contact": sendable_emails[0] if sendable_emails else None,
        "ad_contact_policy": policy,
        "outreach_blocked": bool(
            policy in BLOCKING_POLICIES or extracted.get("outreach_blocked")
        ),
        "blocked_reasons": blocked_reasons,
        "links": links,
        "xray_alumni": xray_alumni,
        "xray_hiring_manager": xray_hiring_manager,
        "xray_recruiter": xray_recruiter,
        "linkedin_manual_query": linkedin_manual_query,
        "linkedin_url": open_linkedin,
        "open_linkedin": open_linkedin,
        "linkedin_policy": (
            "LinkedIn is manual-only: no scraping, no automation, no bulk DMs. "
            "Open LinkedIn manually and paste the query; use Google X-ray links as clickable searches."
        ),
    }
    return pack


# ---------------------------------------------------------------------------
# 3. Spam Act 2003-compliant outreach drafts (touch 1 + touch 2)
# ---------------------------------------------------------------------------
def _word_count(text: str) -> int:
    return len(re.findall(r"\S+", text))


def _ensure_sentence(text: str) -> str:
    value = clean_text(text)
    if not value:
        return ""
    if value[-1] not in ".!?":
        value += "."
    return value


def _lower_first(text: str) -> str:
    value = clean_text(text)
    if not value:
        return value
    first = value.split()[0]
    if len(first) > 1 and first.isupper():
        return value
    if value[0].isupper():
        return value[0].lower() + value[1:]
    return value


def _shorten_words(text: str, max_words: int) -> str:
    words = clean_text(text).rstrip(".,;:").split()
    if len(words) > max_words:
        words = words[:max_words]
    return " ".join(words).rstrip(",;:")


def _build_signature(profile: CandidateProfile) -> tuple[str, dict[str, Any]]:
    name = clean_text(profile.name) or "Candidate"
    email = clean_text(profile.email)
    phone = clean_text(profile.phone)
    location = ", ".join(
        part for part in (clean_text(profile.city), clean_text(profile.state)) if part
    )
    links = [
        clean_text(url)
        for url in (profile.linkedin_url, profile.portfolio_url, profile.github_url)
        if clean_text(url)
    ]
    lines = [name]
    if location:
        lines.append(location)
    contact_bits = [bit for bit in (email, phone) if bit]
    if contact_bits:
        lines.append(" | ".join(contact_bits))
    if links:
        lines.append(" | ".join(links[:2]))
    signature = "\n".join(lines)
    identification = {
        "name": name,
        "email": email,
        "phone": phone,
        "location": location,
        "linkedin_url": clean_text(profile.linkedin_url),
        "portfolio_url": clean_text(profile.portfolio_url),
        "github_url": clean_text(profile.github_url),
    }
    return signature, identification


def _proof_of_work(
    profile: CandidateProfile,
    proof_project_summary: str,
    *,
    max_words: int = 32,
) -> tuple[str, str | None, str]:
    """Return (proof_sentence, link, short_proof_label) from real profile facts."""

    project = None
    for candidate in profile.projects:
        if candidate.url or candidate.bullets or candidate.summary:
            project = candidate
            break
    link: str | None = None
    detail = clean_text(proof_project_summary)

    if project is not None:
        link = (
            clean_text(project.url)
            or clean_text(profile.portfolio_url or profile.github_url or profile.linkedin_url)
            or None
        )
        if not detail:
            bullet = clean_text(project.bullets[0].text) if project.bullets else ""
            detail = bullet or clean_text(project.summary)
        name = clean_text(project.name) or "a data project"
        base = f"I built {name}"
        if link:
            base += f" ({link})"
        if detail:
            shortened = _shorten_words(detail, max_words=max(6, max_words - 8))
            base += f": {shortened}"
        sentence = _ensure_sentence(base)
        short_label = name
        return sentence, link, short_label

    if detail:
        sentence = _ensure_sentence(detail)
        url_match = re.search(r"https?://\S+", sentence)
        link = url_match.group(0).rstrip(".,);") if url_match else None
        short_label = _shorten_words(detail, 7)
        return sentence, link, short_label

    # Fall back to a real experience bullet.
    for exp in profile.experience:
        if exp.bullets:
            bullet = clean_text(exp.bullets[0].text)
            company = clean_text(exp.company)
            role = clean_text(exp.role)
            context = f"in my {role} role at {company}" if role and company else (
                f"at {company}" if company else "in my recent work"
            )
            base = f"{context}, I {_lower_first(bullet)}"
            link = clean_text(profile.portfolio_url or profile.github_url or profile.linkedin_url) or None
            if link:
                base += f" ({link})"
            return _ensure_sentence(_shorten_words(base, max_words=max_words)), link, _shorten_words(bullet, 7)

    # Fall back to real education/skills facts.
    bits: list[str] = []
    if profile.education:
        edu = profile.education[0]
        bits.append(
            f"I am completing a {clean_text(edu.degree)} at {clean_text(edu.institution)}"
        )
    flat_skills: list[str] = []
    for items in (profile.skills or {}).values():
        for item in items:
            short = re.sub(r"\s*\([^)]*\)", "", clean_text(item)).strip()
            if short and short.lower() not in {s.lower() for s in flat_skills}:
                flat_skills.append(short)
    if flat_skills:
        bits.append(f"using {', '.join(flat_skills[:3])}")
    if not bits:
        bits.append("I am an early-career candidate focused on accurate analysis")
    sentence = _ensure_sentence(_shorten_words(" ".join(bits), max_words=max_words))
    link = clean_text(profile.portfolio_url or profile.github_url or profile.linkedin_url) or None
    if link and link not in sentence:
        sentence = _ensure_sentence(f"{sentence.rstrip('.')} ({link})")
    return sentence, link, _shorten_words(bits[0], 6)


def _consent_basis(job: dict[str, Any], extracted: dict[str, Any]) -> str:
    explicit = clean_text(job.get("consent_basis") or "")
    if explicit:
        return explicit
    policy = extracted.get("ad_contact_policy") or job.get("ad_contact_policy")
    if policy in {"send_application_to_contact", "contact_for_questions"}:
        return "invited_by_job_ad"
    status = extracted.get("contact_email_status")
    if status == "published_role":
        return "published_role_address"
    if status == "published_work":
        return "published_work_address"
    return "existing_application_relationship"


def _signature_word_count(signature: str) -> int:
    return _word_count(signature)


def _sender_identified_in_body(profile: CandidateProfile, body: str) -> bool:
    """Spam Act s 17 check derived from the actual rendered body text."""
    rendered = body or ""
    name = clean_text(profile.name)
    email = clean_text(profile.email)
    phone = clean_text(profile.phone)
    name_low = name.lower()
    if (
        not name
        or not re.search(r"[A-Za-z]", name)
        or "[your_" in name_low
        or "your name" in name_low
        or "your_name" in name_low
        or name_low in {"candidate", "name", "unknown", "n/a"}
    ):
        return False
    email_low = email.lower()
    email_local = email_low.split("@", 1)[0] if "@" in email_low else email_low
    if (
        not email
        or not EMAIL_RE.fullmatch(email)
        or "example.com" in email_low
        or "example.org" in email_low
        or "[your_" in email_low
        or "your_" in email_low
        or email_local in {"your", "yourname", "name", "candidate", "email"}
    ):
        return False
    phone_digits = re.sub(r"\D", "", phone)
    if (
        not phone
        or len(phone_digits) < 8
        or len(set(phone_digits)) <= 1
        or phone_digits.count("0") > len(phone_digits) // 2
    ):
        return False
    return bool(name in rendered and email in rendered and phone in rendered)


def _apply_draft_compliance(
    draft: dict[str, Any],
    *,
    body: str,
    profile: CandidateProfile,
    opt_out_line: str,
    blocked: bool,
    policy: str,
) -> dict[str, Any]:
    s17 = _sender_identified_in_body(profile, body)
    s18 = bool(opt_out_line and opt_out_line in (body or ""))
    sendable = bool(s17 and s18 and not blocked)
    if blocked:
        reason = f"blocked_ad_policy_{policy}"
    elif not s17:
        reason = "s17_sender_not_identified_in_body"
    elif not s18:
        reason = "s18_opt_out_not_in_body"
    else:
        reason = "ok"
    compliance = draft.get("compliance")
    if not isinstance(compliance, dict):
        compliance = {}
    compliance.update(
        {
            "s17_sender_identified": s17,
            "s18_opt_out_included": s18,
            "compliant": bool(s17 and s18),
            "sendable": sendable,
            "sendable_reason": reason,
        }
    )
    draft["compliance"] = compliance
    draft["sendable"] = sendable
    draft["outreach_sendable"] = sendable
    draft["sendable_reason"] = reason
    return draft


def build_compliant_outreach_draft(
    job: dict[str, Any],
    profile: CandidateProfile,
    *,
    proof_project_summary: str = "",
    recipient_name: str | None = None,
    touch: int = 1,
) -> dict[str, Any]:
    """Build a Spam Act s 17/s 18 compliant outreach draft (touch 1 or 2).

    Touch 1: 75-110 words (excluding signature), references the application and
    a concrete proof-of-work project/link, includes real full name + contact
    details and a clear polite opt-out.  Touch 2: 30-60 words, same-thread
    polite follow-up.  ``touch > 2`` raises ValueError (hard cap).
    """

    if touch not in (1, 2):
        raise ValueError(
            f"touch must be 1 or 2 (hard max 2 touches per contact); got {touch!r}"
        )
    job = job or {}
    company = clean_text(job.get("company") or "the company")
    role = clean_text(job.get("title") or "the role")
    job_id = job.get("id") or job.get("job_id") or job.get("source_job_id")
    description = (
        job.get("description_md")
        or job.get("description_text")
        or job.get("description")
        or ""
    )
    extracted = extract_ad_contacts(str(description))
    policy = (
        clean_text(job.get("ad_contact_policy") or "")
        or extracted.get("ad_contact_policy")
        or "unknown"
    )
    if extracted.get("outreach_blocked") and policy not in BLOCKING_POLICIES:
        policy = extracted.get("ad_contact_policy") or "do_not_contact"
    blocked = (
        policy in BLOCKING_POLICIES
        or bool(job.get("do_not_contact"))
        or bool(job.get("outreach_blocked"))
        or bool(job.get("no_agencies"))
        or bool(extracted.get("outreach_blocked"))
    )

    if not recipient_name:
        recipient_name = (
            extracted.get("contact_name")
            or job.get("recipient_name")
            or job.get("contact_name")
            or ""
        )
    first_name = _first_name(recipient_name) if recipient_name else None
    greeting = f"Hi {first_name}," if first_name else "Hi Hiring Team,"

    signature, sender_id = _build_signature(profile)
    consent_basis = _consent_basis(job, extracted)

    proof_sentence, proof_link, proof_label = _proof_of_work(
        profile, proof_project_summary, max_words=34
    )

    # Truthful optional filler lines from the real profile.
    extras: list[str] = []
    if profile.education:
        edu = profile.education[0]
        if edu.degree and edu.institution:
            degree_line = f"I am completing a {clean_text(edu.degree)} at {clean_text(edu.institution)}."
            if degree_line.lower() not in proof_sentence.lower():
                extras.append(degree_line)
    flat_skills: list[str] = []
    for items in (profile.skills or {}).values():
        for item in items[:4]:
            short = re.sub(r"\s*\([^)]*\)", "", clean_text(item)).strip()
            if short and short.lower() not in {s.lower() for s in flat_skills}:
                flat_skills.append(short)
    if flat_skills:
        extras.append(f"My background covers {', '.join(flat_skills[:4])}.")
    extras.append("Happy to share more detail or answer any questions about my application.")

    subject = f"Application: {role} at {company} - {clean_text(profile.name)}"
    if job_id not in (None, ""):
        subject = f"Application: {role} (Job ID {job_id}) at {company} - {clean_text(profile.name)}"

    if touch == 1:
        opt_out_line = OPT_OUT_LINE
        sig_words = _signature_word_count(signature)
        max_body_words = 110 - sig_words if 110 - sig_words >= 75 else 110
        # Ensure body-without-signature itself is 75-110 words and full message <=110 when possible.
        max_body_words = max(75, min(110, max_body_words))

        application_line = (
            f"I applied for the {role} role (Job ID {job_id}) at {company} today and wanted to share one relevant example."
            if job_id not in (None, "")
            else f"I recently applied for the {role} role at {company} and wanted to share one relevant example."
        )
        fit_line = (
            "The role's focus matches that work closely. Would you be open to a brief "
            "15-minute conversation about the team's priorities next week?"
        )

        def assemble(proof_words: int, extra_count: int) -> str:
            proof, _link, _label = _proof_of_work(
                profile, proof_project_summary, max_words=proof_words
            )
            parts = [greeting, f"{application_line} {proof}", fit_line]
            parts.extend(extras[:extra_count])
            parts.append(opt_out_line)
            return " ".join(part for part in parts if part).strip()

        chosen: str | None = None
        for proof_words in range(34, 5, -2):
            for extra_count in (2, 1, 0):
                candidate = assemble(proof_words, extra_count)
                count = _word_count(candidate)
                if 75 <= count <= max_body_words:
                    chosen = candidate
                    break
            if chosen:
                break
        if chosen is None:
            # Build and pad/trim around fixed sentences while preserving opt-out.
            for proof_words in range(34, 3, -1):
                for extra_count in range(len(extras), -1, -1):
                    candidate = assemble(proof_words, extra_count)
                    count = _word_count(candidate)
                    if count <= 110:
                        # Pad with extras or a neutral truthful sentence until 75.
                        if count < 75:
                            for pad in extras + [
                                "I would welcome the chance to discuss how I can contribute."
                            ]:
                                trial = f"{candidate} {pad}"
                                if _word_count(trial) <= 110:
                                    candidate = trial
                                if _word_count(candidate) >= 75:
                                    break
                        if 75 <= _word_count(candidate) <= 110:
                            chosen = candidate
                            break
                if chosen:
                    break
        if chosen is None:
            chosen = assemble(12, 0)
        body_without_signature = chosen
        body = f"{body_without_signature}\n\n{signature}"
        word_count = _word_count(body_without_signature)
        draft = {
            "touch": 1,
            "max_touches": MAX_TOUCHES,
            "subject": subject,
            "body": body,
            "full_message": body,
            "body_without_signature": body_without_signature,
            "signature": signature,
            "word_count": word_count,
            "body_word_count": word_count,
            "total_word_count": _word_count(body),
            "recipient_name": clean_text(recipient_name) or "Hiring Team",
            "recipient_first_name": first_name,
            "recipient_email": extracted.get("contact_email") or job.get("contact_email"),
            "opt_out_line": opt_out_line,
            "sender_identification": sender_id,
            "proof_project_summary": proof_sentence,
            "proof_link": proof_link,
            "ad_contact_policy": policy,
            "outreach_blocked": blocked,
            "blocked_reason": (
                extracted.get("outreach_block_reason")
                or ("Ad policy blocks unsolicited/email outreach." if blocked else None)
            ),
            "consent_basis": consent_basis,
            "compliance": {
                "spam_act_2003_applies": True,
                "max_touches": MAX_TOUCHES,
                "requires_human_send": True,
                "no_attachments_first_contact": True,
                "no_link_shorteners_or_tracking": True,
                "consent_basis": consent_basis,
            },
            "due_after_business_days": FOLLOWUP_MIN_BUSINESS_DAYS,
            "window_business_days": [
                FOLLOWUP_MIN_BUSINESS_DAYS,
                FOLLOWUP_MAX_BUSINESS_DAYS,
            ],
        }
        return _apply_draft_compliance(
            draft,
            body=body,
            profile=profile,
            opt_out_line=opt_out_line,
            blocked=blocked,
            policy=policy,
        )

    # Touch 2: same-thread polite follow-up, 30-60 words excluding signature.
    opt_out_line = OPT_OUT_LINE_TOUCH2
    sig_words = _signature_word_count(signature)
    max_body_words = 60 - sig_words if 60 - sig_words >= 30 else 60
    max_body_words = max(30, min(60, max_body_words))
    short_label = _shorten_words(proof_label or "my project", 6) or "my project"

    def assemble_touch2(*, include_busy: bool, include_reminder: bool, include_detail: bool) -> str:
        parts = [greeting]
        lead = "Quick follow-up on my note below."
        if include_busy:
            lead += " I know this time of year is busy."
        parts.append(lead)
        # Keep role/company phrasing compact and grammatical.
        middle = f"I remain interested in the {role} role at {company}."
        if include_detail:
            middle += f" Happy to share more about {short_label} if useful."
        if include_reminder:
            middle += " If now isn't the right time, no problem at all;"
        parts.append(middle)
        if include_reminder:
            parts.append(opt_out_line)
        else:
            parts.append("No pressure at all.")
            parts.append(opt_out_line)
        return " ".join(part for part in parts if part).strip()

    chosen2: str | None = None
    for flags in (
        (True, True, True),
        (False, True, True),
        (False, False, True),
        (False, False, False),
        (True, False, False),
        (False, True, False),
    ):
        candidate = assemble_touch2(
            include_busy=flags[0], include_reminder=flags[1], include_detail=flags[2]
        )
        count = _word_count(candidate)
        if 30 <= count <= max_body_words:
            chosen2 = candidate
            break
    if chosen2 is None:
        base = f"{greeting} Quick follow-up on my note below. I remain interested in the {role} role at {company}. {opt_out_line}"
        if _word_count(base) < 30:
            base = f"{base} Happy to share more about {short_label} if useful."
        chosen2 = base
        # Trim if excessively long while keeping opt-out.
        while _word_count(chosen2) > 60 and len(chosen2.split(".")) > 2:
            # Drop the detail sentence if present.
            if "Happy to share more" in chosen2:
                chosen2 = chosen2.replace(
                    f" Happy to share more about {short_label} if useful.", ""
                )
            else:
                break
    body_without_signature = chosen2
    body = f"{body_without_signature}\n\n{signature}"
    draft = {
        "touch": 2,
        "max_touches": MAX_TOUCHES,
        "same_thread": True,
        "in_reply_to_touch": 1,
        "subject": subject,
        "body": body,
        "full_message": body,
        "body_without_signature": body_without_signature,
        "signature": signature,
        "word_count": _word_count(body_without_signature),
        "body_word_count": _word_count(body_without_signature),
        "total_word_count": _word_count(body),
        "recipient_name": clean_text(recipient_name) or "Hiring Team",
        "recipient_first_name": first_name,
        "recipient_email": extracted.get("contact_email") or job.get("contact_email"),
        "opt_out_line": opt_out_line,
        "sender_identification": sender_id,
        "proof_project_summary": proof_sentence,
        "proof_link": proof_link,
        "ad_contact_policy": policy,
        "outreach_blocked": blocked,
        "blocked_reason": (
            extracted.get("outreach_block_reason")
            or ("Ad policy blocks unsolicited/email outreach." if blocked else None)
        ),
        "consent_basis": consent_basis,
        "compliance": {
            "spam_act_2003_applies": True,
            "max_touches": MAX_TOUCHES,
            "requires_human_send": True,
            "no_attachments_followup": True,
            "same_thread": True,
            "consent_basis": consent_basis,
        },
        "due_after_business_days": FOLLOWUP_MIN_BUSINESS_DAYS,
        "window_business_days": [
            FOLLOWUP_MIN_BUSINESS_DAYS,
            FOLLOWUP_MAX_BUSINESS_DAYS,
        ],
    }
    return _apply_draft_compliance(
        draft,
        body=body,
        profile=profile,
        opt_out_line=opt_out_line,
        blocked=blocked,
        policy=policy,
    )


# ---------------------------------------------------------------------------
# 4. Send/follow-up gate: max 2 touches, suppression/opt-out, 5 business days
# ---------------------------------------------------------------------------
def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _add_business_days(start: datetime, days: int) -> datetime:
    current = start
    added = 0
    while added < days:
        current += timedelta(days=1)
        if current.weekday() < 5:
            added += 1
    return current


def _business_days_between(start: datetime, end: datetime) -> int:
    if end <= start:
        return 0
    current = start
    count = 0
    while True:
        nxt = _add_business_days(current, 1)
        if nxt > end:
            return count
        current = nxt
        count += 1


def _email_scope_matches(item: Any, emails: set[str]) -> bool:
    if isinstance(item, str):
        return item.strip().lower() in emails
    if isinstance(item, (list, tuple, set)):
        return any(_email_scope_matches(x, emails) for x in item)
    if isinstance(item, dict):
        # {"jane@x": "reason"} maps email keys to suppression metadata.
        if any(str(k).strip().lower() in emails for k in item.keys()):
            return True
        return any(_email_scope_matches(v, emails) for v in item.values())
    return False


def _domain_scope_matches(item: Any, domains: set[str]) -> bool:
    if isinstance(item, str):
        low = item.strip().lower().lstrip("@")
        if not low:
            return False
        return any(d == low or d.endswith("." + low) for d in domains)
    if isinstance(item, (list, tuple, set)):
        return any(_domain_scope_matches(x, domains) for x in item)
    if isinstance(item, dict):
        if any(
            (lambda k: any(d == k or d.endswith("." + k) for d in domains))(
                str(k).strip().lower().lstrip("@")
            )
            for k in item.keys()
        ):
            return True
        return any(_domain_scope_matches(v, domains) for v in item.values())
    return False


def _value_matches_suppression(
    value: Any,
    *,
    job_id: int,
    emails: set[str],
    domains: set[str],
) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) == int(job_id)
    if isinstance(value, str):
        low = value.strip().lower()
        if not low:
            return False
        if low in emails or low in domains:
            return True
        if low == str(job_id):
            return True
        # Never treat arbitrary reason strings ("opted out", "suppressed", etc.)
        # as global suppression without an explicit job/email/domain scope.
        return False
    if isinstance(value, (list, tuple, set)):
        return any(
            _value_matches_suppression(
                item, job_id=job_id, emails=emails, domains=domains
            )
            for item in value
        )
    if isinstance(value, dict):
        scope_keys_seen = False
        for key, item in value.items():
            key_low = str(key).strip().lower()
            if key_low in {"job_id", "job_ids", "job", "jobs"}:
                scope_keys_seen = True
                if isinstance(item, (list, tuple, set)):
                    if any(str(x).strip() == str(job_id) for x in item):
                        return True
                elif isinstance(item, dict):
                    if str(job_id) in {str(k).strip() for k in item.keys()}:
                        return True
                elif item is not None and str(item).strip() == str(job_id):
                    return True
                continue
            if key_low in {"email", "emails", "address", "addresses"}:
                scope_keys_seen = True
                if _email_scope_matches(item, emails):
                    return True
                continue
            if key_low in {"domain", "domains"}:
                scope_keys_seen = True
                if _domain_scope_matches(item, domains):
                    return True
                continue
            if key_low in emails or key_low in domains or key_low == str(job_id):
                if item not in (None, False, "", [], {}):
                    return True
                continue
            if key_low in {
                "suppressed",
                "suppression",
                "records",
                "entries",
                "items",
                "data",
            }:
                if _value_matches_suppression(
                    item, job_id=job_id, emails=emails, domains=domains
                ):
                    return True
                continue
            # Nested scoped record keyed by arbitrary label.
            if isinstance(item, dict) and any(
                k in item
                for k in (
                    "job_id",
                    "job_ids",
                    "email",
                    "emails",
                    "address",
                    "addresses",
                    "domain",
                    "domains",
                )
            ):
                if _value_matches_suppression(
                    item, job_id=job_id, emails=emails, domains=domains
                ):
                    return True
        if not scope_keys_seen:
            # Unscoped legacy marker flags may represent a deliberate global
            # suppression only when no scoped identifiers exist at all.
            if any(
                bool(value.get(k))
                for k in ("suppressed", "do_not_contact", "opted_out", "unsubscribed_at")
            ):
                return True
        return False
    return False


def is_outreach_allowed(
    job_id: int,
    store: JobStore,
    *,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Return ``(allowed, reason)`` enforcing Spam Act/reputation guardrails.

    Checks, in order:
    0. Job-ad contact policy (do_not_contact / apply_online_only / no_agencies)
       and contact sendability; non-sendable ads block outreach entirely.
    1. Suppression / opt-out / bounce / reply / do-not-contact state (outreach
       rows, suppression-style kv_state keys and audit events).
    2. Max 2 touches hard cap across outreach rows for the job.
    3. Follow-up timing: touch 2 only after >= 5 business days, within the
       7-business-day follow-up window.
    """

    with store.read_conn() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM outreach WHERE job_id = ? ORDER BY COALESCE(sent_at, created_at), id",
                (job_id,),
            ).fetchall()
        ]
        events = [
            str(r["event_type"] or "").lower()
            for r in conn.execute(
                "SELECT event_type FROM events WHERE job_id = ?", (job_id,)
            ).fetchall()
        ]
        kv_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT key, value_json FROM kv_state WHERE LOWER(key) LIKE "
                "'%suppress%' OR LOWER(key) LIKE '%opt_out%' OR LOWER(key) LIKE '%optout%' "
                "OR LOWER(key) LIKE '%opted%' OR LOWER(key) LIKE '%do_not_contact%' "
                "OR LOWER(key) LIKE '%unsubscribe%'"
            ).fetchall()
        ]

    emails: set[str] = set()
    domains: set[str] = set()
    for row in rows:
        contact = clean_text(row.get("recipient_contact") or "").lower()
        if contact:
            if "@" in contact:
                emails.add(contact)
                domains.add(contact.split("@", 1)[1])
            else:
                emails.add(contact)
        for field in ("subject", "body"):
            text = str(row.get(field) or "")
            for match in EMAIL_RE.finditer(text):
                addr = match.group(1).lower()
                # Only consider the recipient contact fields for suppression match;
                # body may contain candidate's own email. Do not auto-suppress on
                # sender address unless it matches recipient_contact above.
                _ = addr
    ad_block_reason: str | None = None
    try:
        job = store.get_job(job_id)
        if job:
            description = str(
                job.get("description_md")
                or job.get("description_text")
                or job.get("description")
                or ""
            )
            ad_contact = extract_ad_contacts(description)
            effective_policy = (
                clean_text(job.get("ad_contact_policy") or "")
                or ad_contact.get("ad_contact_policy")
                or "unknown"
            )
            if effective_policy not in {
                "apply_online_only",
                "do_not_contact",
                "no_agencies",
                "send_application_to_contact",
                "contact_for_questions",
                "unknown",
            }:
                effective_policy = ad_contact.get("ad_contact_policy") or "unknown"
            if (
                ad_contact.get("outreach_blocked")
                and effective_policy not in BLOCKING_POLICIES
            ):
                effective_policy = (
                    ad_contact.get("ad_contact_policy") or "do_not_contact"
                )
            if job.get("do_not_contact") or job.get("outreach_blocked"):
                effective_policy = "do_not_contact"
            elif job.get("no_agencies") and effective_policy not in BLOCKING_POLICIES:
                effective_policy = "no_agencies"

            contact_obj = (
                job.get("contact") if isinstance(job.get("contact"), dict) else {}
            )
            explicit_email = clean_text(
                job.get("contact_email")
                or job.get("recipient_contact")
                or contact_obj.get("email")
                or ""
            )
            explicit_status = clean_text(
                job.get("contact_email_status")
                or job.get("email_status")
                or contact_obj.get("email_status")
                or ""
            )
            explicit_quote = clean_text(
                job.get("contact_source_quote")
                or job.get("source_quote")
                or contact_obj.get("source_quote")
                or ""
            )
            explicit_source_url = clean_text(
                job.get("contact_email_source_url")
                or job.get("contact_source_url")
                or contact_obj.get("source_url")
                or ""
            )

            if effective_policy in BLOCKING_POLICIES or ad_contact.get(
                "outreach_blocked"
            ):
                ad_block_reason = f"blocked_ad_policy: {effective_policy}"

            sendable_flags: list[bool] = []
            last_sendable_reason = "not_sendable"
            has_contacts = False
            for entry in ad_contact.get("emails", []):
                addr = clean_text(entry.get("email") or "").lower()
                if "@" in addr:
                    emails.add(addr)
                    domains.add(addr.split("@", 1)[1])
                has_contacts = True
                sendable_flags.append(bool(entry.get("sendable")))
                if not entry.get("sendable"):
                    last_sendable_reason = "non_sendable_ad_email"
            if explicit_email:
                has_contacts = True
                if "@" in explicit_email:
                    emails.add(explicit_email.lower())
                    domains.add(explicit_email.lower().split("@", 1)[1])
                if explicit_status in {"guessed", "verified_pattern"}:
                    status = explicit_status
                else:
                    status = _classify_ad_email(explicit_email)
                    local = _local_part(explicit_email)
                    if (
                        status == "unknown"
                        and not _is_non_recruiting_local(local)
                        and explicit_status == "published_work"
                    ):
                        status = "published_work"
                ok, reason = _email_sendable(
                    status,
                    source_quote=explicit_quote,
                    source_url=explicit_source_url,
                    policy=effective_policy,
                    email=explicit_email,
                )
                sendable_flags.append(ok)
                if not ok:
                    last_sendable_reason = reason
            company_contact = clean_text(
                job.get("contact_email")
                or job.get("recipient_contact")
                or contact_obj.get("email")
                or ""
            ).lower()
            if company_contact and "@" in company_contact:
                emails.add(company_contact)
                domains.add(company_contact.split("@", 1)[1])
            if (
                ad_block_reason is None
                and has_contacts
                and not any(sendable_flags)
            ):
                ad_block_reason = (
                    "blocked_ad_policy: non_sendable_contact: "
                    f"{last_sendable_reason}"
                )
    except Exception:
        pass

    if ad_block_reason:
        return False, ad_block_reason

    # 1. Explicit row statuses signalling stop/opt-out/reply/bounce.
    for row in rows:
        status = str(row.get("status") or "").strip().lower()
        if status in {"replied", "reply", "responded"}:
            return False, "stop_reply_received: contact replied; human handles the thread."
        if status in {
            "opted_out",
            "opt_out",
            "unsubscribed",
            "do_not_contact",
            "suppressed",
            "skipped",
            "closed",
            "closed_no_response",
        }:
            return (
                False,
                f"suppressed: outreach status is '{status}' (opt-out/do-not-contact/closed).",
            )
        if status in {"bounced", "bounce"}:
            return False, "suppressed_bounce: email bounced; do not retry."

    # Audit events signalling opt-out/suppression/bounce.
    for event_type in events:
        if any(
            token in event_type
            for token in (
                "opt_out",
                "opted_out",
                "opt-out",
                "opted-out",
                "optout",
                "opt out",
                "opted out",
                "unsubscribe",
                "suppress",
                "do_not_contact",
                "bounce",
            )
        ):
            return (
                False,
                f"suppressed_event: {event_type} recorded for this job; do not contact again.",
            )

    # kv_state suppression keys (global or job-specific).
    for kv in kv_rows:
        key = str(kv.get("key") or "").lower()
        if re.search(
            rf"(?<!\d){re.escape(str(job_id))}(?!\d)", key
        ) and any(tok in key for tok in ("suppress", "opt", "do_not_contact", "unsubscribe")):
            try:
                parsed = json.loads(kv.get("value_json") or "null")
            except Exception:
                parsed = kv.get("value_json")
            if parsed not in (None, False, "", [], {}):
                return False, f"suppressed: kv_state '{key}' blocks this job."
        try:
            parsed = json.loads(kv.get("value_json") or "null")
        except Exception:
            parsed = kv.get("value_json")
        if _value_matches_suppression(
            parsed, job_id=job_id, emails=emails, domains=domains
        ):
            return False, f"suppressed: kv_state '{key}' suppresses this contact/job."

    # 2. Hard cap of 2 touches.
    touch_dates: list[datetime] = []
    touch_count = 0
    for row in rows:
        status = str(row.get("status") or "").strip().lower()
        first_sent = _parse_dt(row.get("sent_at"))
        followup_sent = _parse_dt(row.get("followup_sent_at"))
        if first_sent is None and (
            status in {"sent", "followup_sent", "follow_up_sent", "replied", "responded"}
            or row.get("sent_at")
        ):
            first_sent = _parse_dt(row.get("updated_at") or row.get("created_at"))
        if followup_sent is None and status in {"followup_sent", "follow_up_sent"}:
            followup_sent = _parse_dt(row.get("updated_at") or row.get("created_at"))
        if followup_sent is not None and first_sent is None:
            # A recorded follow-up implies the first touch was already sent.
            first_sent = followup_sent
        if first_sent is not None:
            touch_count += 1
            touch_dates.append(first_sent)
        if followup_sent is not None:
            touch_count += 1
            touch_dates.append(followup_sent)

    if touch_count >= MAX_TOUCHES:
        return (
            False,
            f"max_touches_reached: {touch_count} of {MAX_TOUCHES} touches already sent; do not contact again.",
        )

    if touch_count == 0:
        return True, "first_touch_allowed: no outreach sent yet."

    # 3. Exactly one touch sent -> follow-up gate at 5 business days, window ends day 7.
    last_sent = max(touch_dates) if touch_dates else _parse_dt(rows[-1].get("sent_at"))
    if last_sent is None:
        # Fall back to row updated/created timestamp if sent status lacked sent_at.
        last_sent = _parse_dt(rows[-1].get("updated_at") or rows[-1].get("created_at"))
    if last_sent is None:
        return False, "follow_up_blocked: missing first-touch sent timestamp."

    now_dt = (
        _parse_dt(now) if now is not None else datetime.now(timezone.utc)
    ) or datetime.now(timezone.utc)
    due_at = _add_business_days(last_sent, FOLLOWUP_MIN_BUSINESS_DAYS)
    end_at = _add_business_days(last_sent, FOLLOWUP_MAX_BUSINESS_DAYS)
    if now_dt < due_at:
        elapsed = _business_days_between(last_sent, now_dt)
        return (
            False,
            (f"follow_up_too_early: only {elapsed} business day(s) elapsed; "
            f"wait 5 business days (due {due_at.replace(microsecond=0).isoformat()})."),
        )
    if now_dt > end_at:
        return (
            False,
            ("follow_up_window_expired: follow-up window closed after 7 business days "
            f"({end_at.replace(microsecond=0).isoformat()}); close as no response."),
        )
    elapsed = _business_days_between(last_sent, now_dt)
    return (
        True,
        (f"follow_up_allowed: day {elapsed} of the 5-7 business day window "
        f"(window ends {end_at.replace(microsecond=0).isoformat()})."),
    )


def _as_id_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [item for item in value if item not in (None, "")]
    if value == "":
        return []
    return [value]


def record_outreach_opt_out(
    store: JobStore,
    job_id: int,
    *,
    reason: str = "opted_out",
    email: str | None = None,
) -> None:
    """Record an immediate opt-out/suppression for a job/contact.

    Merges into existing suppression state instead of overwriting it so a new
    opt-out never erases prior opted-out emails/job_ids/domains.
    """

    existing = store.get_kv("outreach_suppression", {})
    merged: dict[str, Any] = {}
    extra_records: list[dict[str, Any]] = []
    if isinstance(existing, dict):
        merged.update(existing)
    elif isinstance(existing, list):
        for item in existing:
            if isinstance(item, dict):
                extra_records.append(item)

    job_ids: list[int] = []
    for source in [merged, *extra_records]:
        raw_ids = source.get("job_ids") if "job_ids" in source else source.get("job_id")
        for raw in _as_id_list(raw_ids):
            try:
                parsed = int(raw)
            except (TypeError, ValueError):
                continue
            if parsed not in job_ids:
                job_ids.append(parsed)
    if int(job_id) not in job_ids:
        job_ids.append(int(job_id))

    emails: list[str] = []
    for source in [merged, *extra_records]:
        raw_emails = source.get("emails") if "emails" in source else source.get("email")
        for raw in _as_id_list(raw_emails):
            addr = str(raw).strip().lower()
            if addr and addr not in emails:
                emails.append(addr)
    if email:
        addr = email.strip().lower()
        if addr and addr not in emails:
            emails.append(addr)

    merged["job_ids"] = job_ids
    if emails:
        merged["emails"] = emails
    # Preserve any existing domains/other scoping fields untouched.
    merged["reason"] = reason
    store.set_kv("outreach_suppression", merged)

    if email:
        addr = email.strip().lower()
        suppressed = store.get_kv("outreach_suppressed_emails", {})
        if not isinstance(suppressed, dict):
            suppressed = {}
        suppressed[addr] = reason
        store.set_kv("outreach_suppressed_emails", suppressed)
    store.log_event(
        "outreach.opted_out",
        job_id=job_id,
        actor="user",
        payload={"reason": reason, "email": email},
    )


def emit_due_outreach_followups(
    cfg: RuntimeConfig,
    store: JobStore,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Emit Touch 2 reminders due at 5-7 business days; close stale sequences.

    Scans sent touch-1 outreach rows:
    - 5-7 business days elapsed and ``is_outreach_allowed`` passes -> enqueue
      exactly ONE idempotent outbox reminder containing a compliant 30-60 word
      Touch 2 draft (same thread, s17 sender ID + s18 opt-out).
    - >7 business days elapsed -> update the outreach row status to
      ``closed_no_response`` so the sequence is closed.
    """

    now_dt = (
        _parse_dt(now) if now is not None else datetime.now(timezone.utc)
    ) or datetime.now(timezone.utc)

    result: dict[str, Any] = {
        "checked": 0,
        "scanned": 0,
        "emitted": 0,
        "reminders_emitted": 0,
        "followups_emitted": 0,
        "outbox_ids": [],
        "followups": [],
        "due": [],
        "closed_no_response": 0,
        "closed_ids": [],
        "skipped": 0,
        "skipped_items": [],
    }

    with store.read_conn() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM outreach WHERE LOWER(COALESCE(status, '')) = 'sent' "
                "AND sent_at IS NOT NULL AND sent_at != '' "
                "AND (followup_sent_at IS NULL OR followup_sent_at = '') "
                "ORDER BY COALESCE(sent_at, created_at), id"
            ).fetchall()
        ]

    profile: CandidateProfile | None = None
    for row in rows:
        result["scanned"] += 1
        result["checked"] += 1
        outreach_id = int(row["id"])
        job_id = int(row["job_id"])
        allowed, reason = is_outreach_allowed(job_id, store, now=now_dt)

        if reason.startswith("follow_up_window_expired"):
            closed_at = now_dt.astimezone(timezone.utc).isoformat()
            with store.write_tx() as conn:
                conn.execute(
                    "UPDATE outreach SET status = 'closed_no_response', "
                    "followup_due_at = COALESCE(followup_due_at, ?), updated_at = ? "
                    "WHERE id = ? AND status = 'sent'",
                    (closed_at, closed_at, outreach_id),
                )
            store.log_event(
                "outreach.closed_no_response",
                job_id=job_id,
                application_id=row.get("application_id"),
                actor="system",
                payload={
                    "outreach_id": outreach_id,
                    "reason": reason,
                },
            )
            result["closed_no_response"] += 1
            result["closed_ids"].append(outreach_id)
            continue

        if not allowed:
            result["skipped"] += 1
            result["skipped_items"].append(
                {
                    "outreach_id": outreach_id,
                    "job_id": job_id,
                    "reason": reason,
                }
            )
            continue

        job = store.get_job(job_id)
        if job is None:
            result["skipped"] += 1
            result["skipped_items"].append(
                {
                    "outreach_id": outreach_id,
                    "job_id": job_id,
                    "reason": "job_not_found",
                }
            )
            continue

        try:
            if profile is None:
                profile = cfg.load_profile()
            draft = build_compliant_outreach_draft(
                job,
                profile,
                recipient_name=row.get("recipient_name"),
                touch=2,
            )
        except Exception as exc:
            result["skipped"] += 1
            result["skipped_items"].append(
                {
                    "outreach_id": outreach_id,
                    "job_id": job_id,
                    "reason": f"draft_error: {exc}",
                }
            )
            continue

        body_word_count = int(
            draft.get("body_word_count") or draft.get("word_count") or 0
        )
        if (
            not (30 <= body_word_count <= 60)
            or not draft.get("sendable")
            or not draft.get("compliance", {}).get("s17_sender_identified")
            or not draft.get("compliance", {}).get("s18_opt_out_included")
        ):
            result["skipped"] += 1
            result["skipped_items"].append(
                {
                    "outreach_id": outreach_id,
                    "job_id": job_id,
                    "reason": str(draft.get("sendable_reason") or "draft_not_compliant"),
                }
            )
            continue

        company = clean_text(job.get("company") or "Company")
        role = clean_text(job.get("title") or "the role")
        recipient_name = clean_text(row.get("recipient_name") or draft.get("recipient_name") or "")
        recipient_contact = clean_text(
            row.get("recipient_contact") or draft.get("recipient_email") or ""
        )
        recipient_line = (
            f"{recipient_name} <{recipient_contact}>"
            if recipient_name and recipient_contact
            else recipient_name or recipient_contact or "Hiring Team"
        )
        outbox_body = "\n\n".join(
            part
            for part in [
                (
                    f"Outreach follow-up due (Touch 2, same thread) for {role} at "
                    f"{company}. Recipient: {recipient_line}. "
                    f"Send within the 5-7 business day window; body word count "
                    f"{body_word_count}. Requires human send."
                ),
                f"Subject: {draft.get('subject', '')}",
                str(draft.get("body") or ""),
            ]
            if part
        )
        outbox_id = store.enqueue_outbox(
            dedupe_key=f"outreach:followup:touch2:outreach:{outreach_id}:job:{job_id}",
            channel=cfg.delivery_channel,
            severity="action_required",
            title=f"Outreach follow-up due: {role} at {company}",
            body=outbox_body,
            job_id=job_id,
            application_id=row.get("application_id"),
            attachments=[],
        )
        if outbox_id is None:
            result["skipped"] += 1
            result["skipped_items"].append(
                {
                    "outreach_id": outreach_id,
                    "job_id": job_id,
                    "reason": "reminder_already_enqueued",
                }
            )
            continue
        item = {
            "outreach_id": outreach_id,
            "job_id": job_id,
            "outbox_id": outbox_id,
            "draft": draft,
            "body_word_count": body_word_count,
        }
        result["emitted"] += 1
        result["reminders_emitted"] += 1
        result["followups_emitted"] += 1
        result["outbox_ids"].append(outbox_id)
        result["followups"].append(item)
        result["due"].append(item)
    return result


__all__ = [
    "BLOCKING_POLICIES",
    "MAX_TOUCHES",
    "OPT_OUT_LINE",
    "SENDABLE_STATUSES",
    "build_compliant_outreach_draft",
    "build_contact_discovery_pack",
    "emit_due_outreach_followups",
    "extract_ad_contacts",
    "is_outreach_allowed",
    "record_outreach_opt_out",
]
