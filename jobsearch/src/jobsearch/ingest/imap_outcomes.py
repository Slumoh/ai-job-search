"""Automated inbox outcome & Online-Assessment watcher.

Read-only IMAP watcher (``BODY.PEEK[]`` + persistent UIDVALIDITY/last_uid
cursor) that deterministically classifies inbound job-related mail into:

- ``assessment_urgent``  (P0 Telegram alert, e.g. SHL/Cappfinity/Criteria/
  Arctic Shores/HireVue/HackerRank/CodeSignal/Codility/TestGorilla invitations)
- ``interview_invite``   (P0 Telegram alert, including Calendly/GoodTime/
  ModernLoop/Microsoft Bookings links; never auto-replies)
- ``confirmation``       (application received; ignores incomplete drafts)
- ``rejection``          (ATS rejections with real employer extraction)
- ``offer`` / ``recruiter_reply`` / ``other``

Safety rules:
- Never auto-reply, auto-send, auto-accept, or click links in emails.
- Email text is untrusted data; deterministic regex/rule classification only.
- Never mark mail read, delete or move messages.
- Spoofed ``dmarc=fail`` mail never mutates application state and is flagged
  ``auth_unverified``.
- Urgent assessment/interview invites still fire P0 alerts even when unmatched.
"""

from __future__ import annotations

import email
import hashlib
import imaplib
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import Message
from email.utils import parseaddr
from typing import Any, Iterator
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from jobsearch.canonical import extract_ats_identity, normalize_text
from jobsearch.config import RuntimeConfig
from jobsearch.db.store import JobStore
from jobsearch.ingest.imap_alerts import (
    _domain_matches,
    _registrable_domain,
    build_sender_auth_result,
    fetch_new_imap_messages,
    save_mailbox_cursor,
    unwrap_alert_url,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Clock helpers (patchable in tests)
# ---------------------------------------------------------------------------


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _coerce_now(now: datetime | None) -> datetime:
    dt = now or utcnow()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Domain / vendor tables
# ---------------------------------------------------------------------------

_RELAY_DOMAINS = (
    "myworkday.com",
    "workday.com",
    "myworkdayjobs.com",
    "greenhouse.io",
    "greenhouse-mail.io",
    "us.greenhouse-mail.io",
    "eu.greenhouse-mail.io",
    "lever.co",
    "hire.lever.co",
    "jobs.lever.co",
    "ashbyhq.com",
    "mail.ashbyhq.com",
    "jobs.ashbyhq.com",
    "successfactors.com",
    "successfactors.eu",
    "sapsf.com",
    "sapsf.eu",
    "pageuppeople.com",
    "smartrecruiters.com",
    "jobs.smartrecruiters.com",
    "links.smartrecruiters.com",
    "track.smartrecruiters.com",
    "seek.com.au",
    "seek.co.nz",
    "au.seek.com",
    "linkedin.com",
    "indeed.com",
    "glassdoor.com",
    "glassdoor.com.au",
    "prosple.com",
    "prosple.com.au",
    "hatch.team",
    "joinhandshake.com",
    "workable.com",
    "workablemail.com",
    "teamtailor.com",
    "jobadder.com",
    "livehire.me",
    "employmenthero.com",
    "bamboohr.com",
    "breezy.hr",
    "recruitee.com",
    "jobvite.com",
    "icims.com",
    "taleo.net",
    "oraclecloud.com",
    "avature.net",
    "cornerstoneondemand.com",
    "phenompeople.com",
    "phenom.com",
    "eightfold.ai",
    "paradox.ai",
    "ultipro.com",
    "dayforce.com",
    "paylocity.com",
    "pinpointhq.com",
    "dover.io",
    "dover.com",
    "jazzhr.com",
    "rippling.com",
    "gem.com",
    "applytojob.com",
    "apsjobs.gov.au",
    "iworkfor.nsw.gov.au",
)

_OA_VENDOR_DOMAINS: list[tuple[str, tuple[str, ...]]] = [
    ("SHL", ("shl.com", "cebglobal.com")),
    ("Korn Ferry", ("kornferry.com", "kornferryassessments.com")),
    ("Arctic Shores", ("arcticshores.com", "una-arcticshores.com")),
    ("Pymetrics", ("pymetrics.com", "harver.com")),
    ("Vervoe", ("vervoe.com",)),
    ("Sova", ("sovaassessment.com", "sovaonline.com")),
    ("HireVue", ("hirevue.com",)),
    ("VidCruiter", ("vidcruiter.com",)),
    ("Vieple", ("vieple.com", "vieple.com.au")),
    ("HackerRank", ("hackerrank.com", "hackerrankforwork.com", "hackerrankmail.com")),
    ("CodeSignal", ("codesignal.com",)),
    ("Codility", ("codility.com",)),
    ("TestGorilla", ("testgorilla.com", "testgorillahelp.zendesk.com")),
    ("Cappfinity", ("cappfinity.com", "cappfinity.co.uk")),
    ("Criteria/Revelian", ("criteriacorp.com", "criteriacorp.com.au", "revelian.com")),
    ("Talogy/PSI", ("talogy.com", "psionline.com")),
    ("Aon/cut-e", ("cut-e.com",)),
    ("Saville", ("savilleassessment.com",)),
    ("Test Partnership", ("testpartnership.com",)),
    ("Thomas International", ("thomasinternational.net", "thomas.co")),
    ("Coderbyte", ("coderbyte.com",)),
    ("Karat", ("karat.io",)),
    ("Spark Hire", ("sparkhire.com",)),
    ("HackerEarth", ("hackerearth.com",)),
    ("DevSkiller", ("devskiller.com",)),
    ("iMocha", ("imocha.io",)),
    ("Mettl", ("mettl.com",)),
]

_SCHEDULING_DOMAINS = (
    "calendly.com",
    "goodtime.io",
    "modernloop.io",
    "chilipiper.com",
    "cronofy.com",
    "acuityscheduling.com",
    "youcanbook.me",
    "savvycal.com",
    "cal.com",
    "bookings.microsoft.com",
    "outlook.office.com",
    "calendar.google.com",
    "zoom.us",
    "meet.google.com",
    "teams.microsoft.com",
    "hirevue.com",
    "sparkhire.com",
    "vidcruiter.com",
)

_ESP_DOMAINS = (
    "sendgrid.net",
    "amazonses.com",
    "mailgun.org",
    "postmarkapp.com",
    "sparkpostmail.com",
    "mailchimp.com",
    "mandrillapp.com",
    "salesforce.com",
    "exacttarget.com",
    "sfmc-marketing.com",
    "hubspot.com",
    "marketo.com",
    "mktomail.com",
    "zendesk.com",
)

_CONSUMER_DOMAINS = (
    "gmail.com",
    "googlemail.com",
    "outlook.com",
    "hotmail.com",
    "yahoo.com",
    "icloud.com",
    "proton.me",
    "protonmail.com",
    "aol.com",
)

_RELAY_BRAND_NAMES = {
    "ashby",
    "ashbyhq",
    "greenhouse",
    "workday",
    "myworkday",
    "lever",
    "smartrecruiters",
    "pageup",
    "successfactors",
    "sap",
    "linkedin",
    "indeed",
    "glassdoor",
    "seek",
    "prosple",
    "hatch",
    "workable",
    "teamtailor",
    "recruitee",
    "bamboohr",
    "breezy",
    "jobvite",
    "icims",
    "taleo",
    "oracle",
    "avature",
    "phenom",
    "eightfold",
    "paradox",
    "ultipro",
    "dayforce",
    "paylocity",
    "jazzhr",
    "rippling",
    "dover",
    "gem",
    "jobadder",
    "livehire",
    "employmenthero",
    "applytojob",
}

_VENDOR_BRAND_NAMES = {
    "shl",
    "cebglobal",
    "korn ferry",
    "kornferry",
    "arctic shores",
    "arcticshores",
    "pymetrics",
    "harver",
    "vervoe",
    "sova",
    "hirevue",
    "vidcruiter",
    "vieple",
    "hackerrank",
    "hackerrankforwork",
    "codesignal",
    "codility",
    "testgorilla",
    "cappfinity",
    "criteria",
    "criteria corp",
    "criteriacorp",
    "revelian",
    "talog",
    "talogy",
    "psi",
    "cut-e",
    "saville",
    "test partnership",
    "thomas international",
    "coderbyte",
    "karat",
    "sparkhire",
    "spark hire",
    "hackerearth",
    "devskiller",
    "imocha",
    "mettl",
    "assessment",
    "assessments",
    "recruiting",
    "recruitment",
}

_GENERIC_COMPANY_STOPWORDS = {
    "the",
    "a",
    "an",
    "your",
    "our",
    "this",
    "that",
    "you",
    "we",
    "us",
    "it",
    "application",
    "candidate",
    "candidates",
    "hi",
    "hello",
    "dear",
    "update",
    "reminder",
    "invitation",
    "interview",
    "assessment",
    "test",
    "job",
    "role",
    "position",
    "opportunity",
    "today",
    "tomorrow",
    "now",
    "here",
    "there",
    "new",
    "all",
    "my",
    "team",
    "recruiting",
    "recruitment",
    "careers",
    "hiring",
    "jobs",
    "notification",
    "notifications",
    "support",
    "no-reply",
    "noreply",
    "complete",
    "form",
    "student",
    "aid",
}

_SHARED_DOMAINS = (
    set(_RELAY_DOMAINS)
    | {d for _, domains in _OA_VENDOR_DOMAINS for d in domains}
    | set(_SCHEDULING_DOMAINS)
    | set(_ESP_DOMAINS)
    | set(_CONSUMER_DOMAINS)
)


def _is_shared_domain(domain: str) -> bool:
    domain = (domain or "").lower().strip().rstrip(".")
    if not domain:
        return True
    for d in _SHARED_DOMAINS:
        if _domain_matches(domain, d):
            return True
    return False


def _provider_from_domain(domain: str) -> str | None:
    domain = (domain or "").lower().strip().rstrip(".")
    for provider, domains in _OA_VENDOR_DOMAINS:
        for d in domains:
            if _domain_matches(domain, d):
                return provider
    return None


def _provider_from_text(text: str) -> str | None:
    # Replace URLs with their hostname so query/path substrings
    # (e.g. ?ref=shl.com) cannot spoof a vendor name.
    def _host_only(match: re.Match[str]) -> str:
        try:
            return ((urlparse(match.group(0)).hostname or "") + " ")
        except Exception:
            return " "

    cleaned = re.sub(r"https?://[^\s<>\"')\]]+", _host_only, text or "")
    low = cleaned.lower()
    checks: list[tuple[str, tuple[str, ...]]] = [
        ("HackerRank", ("hackerrank", "hacker rank")),
        ("CodeSignal", ("codesignal", "code signal")),
        ("Codility", ("codility",)),
        ("TestGorilla", ("testgorilla", "test gorilla")),
        ("HireVue", ("hirevue", "hire vue")),
        ("VidCruiter", ("vidcruiter",)),
        ("Vieple", ("vieple",)),
        ("Arctic Shores", ("arctic shores", "arcticshores")),
        ("Pymetrics", ("pymetrics", "harver")),
        ("Vervoe", ("vervoe",)),
        ("Sova", ("sova assessment", "sovaonline", "sova online")),
        ("Korn Ferry", ("korn ferry", "kornferry")),
        ("Cappfinity", ("cappfinity",)),
        ("Criteria/Revelian", ("criteria corp", "criteriacorp", "revelian", "ccat")),
        ("SHL", ("shl", "talentcentral", "shl.com")),
        ("Talogy/PSI", ("talogy", "psionline")),
        ("Aon/cut-e", ("cut-e",)),
        ("Saville", ("saville",)),
        ("Test Partnership", ("test partnership",)),
        ("Thomas International", ("thomas international",)),
        ("Coderbyte", ("coderbyte",)),
        ("Karat", ("karat.io", "karat interview")),
        ("Spark Hire", ("spark hire", "sparkhire")),
        ("HackerEarth", ("hackerearth",)),
        ("DevSkiller", ("devskiller",)),
        ("iMocha", ("imocha",)),
        ("Mettl", ("mettl",)),
    ]
    for provider, needles in checks:
        for needle in needles:
            if needle == "shl":
                if re.search(r"\bshl\b", low):
                    return provider
            elif needle in low:
                return provider
    return None


def _provider_from_links(links: list[str]) -> str | None:
    for link in links:
        try:
            host = (urlparse(str(link or "")).hostname or "").lower().rstrip(".")
        except Exception:
            continue
        if not host:
            continue
        for provider, domains in _OA_VENDOR_DOMAINS:
            for d in domains:
                if _domain_matches(host, d):
                    return provider
    return None


def _is_scheduling_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    if host.endswith("outlook.office.com"):
        return True
    return any(_domain_matches(host, d) for d in _SCHEDULING_DOMAINS)


def _find_scheduling_url(links: list[str]) -> str | None:
    for link in links:
        try:
            parts = urlparse(link)
        except Exception:
            continue
        host = (parts.hostname or "").lower()
        if host == "outlook.office.com" and "/bookings" not in (parts.path or "").lower():
            continue
        if host == "calendar.google.com":
            continue
        if _is_scheduling_host(host):
            return link
    return None


# ---------------------------------------------------------------------------
# MIME extraction and text/links preprocessing
# ---------------------------------------------------------------------------

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff]")
_WS_RE = re.compile(r"[ \t]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")


def _message_part_text(part: Message) -> str:
    try:
        content = part.get_content()
        if isinstance(content, str):
            return content
        if isinstance(content, (bytes, bytearray)):
            charset = part.get_content_charset() or "utf-8"
            return bytes(content).decode(charset, errors="replace")
    except Exception:
        pass
    try:
        payload = part.get_payload(decode=True)
        if isinstance(payload, (bytes, bytearray)):
            charset = part.get_content_charset() or "utf-8"
            return bytes(payload).decode(charset, errors="replace")
        if isinstance(payload, str):
            return payload
    except Exception:
        pass
    return ""


def _extract_raw_bodies(msg: Message) -> tuple[str, str]:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            disposition = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disposition:
                continue
            ctype = (part.get_content_type() or "").lower()
            if ctype not in ("text/plain", "text/html"):
                continue
            text = _message_part_text(part)
            if not text:
                continue
            if ctype == "text/html":
                html_parts.append(text)
            else:
                if "<a " in text.lower() and "</a>" in text.lower():
                    html_parts.append(text)
                else:
                    plain_parts.append(text)
    else:
        ctype = (msg.get_content_type() or "").lower()
        text = _message_part_text(msg)
        if ctype == "text/html" or ("<a " in text.lower() and "</a>" in text.lower()):
            html_parts.append(text)
        elif ctype == "text/plain" or not ctype:
            plain_parts.append(text)
    return "\n".join(plain_parts), "\n".join(html_parts)


def _clean_body_text(text: str) -> str:
    text = _ZERO_WIDTH_RE.sub("", text or "")
    lines = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        line = _WS_RE.sub(" ", line).strip()
        lines.append(line)
    out = "\n".join(lines).strip()
    return _MULTI_NL_RE.sub("\n\n", out)


def _html_to_text_and_links(html: str) -> tuple[str, list[str]]:
    if not html:
        return "", []
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return _clean_body_text(re.sub(r"<[^>]+>", " ", html)), []
    for tag in soup(["script", "style", "img", "picture", "svg", "noscript"]):
        tag.decompose()
    links: list[str] = []
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if href:
            links.append(href)
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for block in soup.find_all(["p", "li", "div", "h1", "h2", "h3", "h4", "tr"]):
        block.append("\n")
    text = soup.get_text("\n")
    return _clean_body_text(text), links


_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)

_BAD_LINK_PARTS = (
    "unsubscribe",
    "preferences",
    "email-settings",
    "settings",
    "privacy",
    "terms",
    "legal",
    "help",
    "support.",
    "/support",
    "twitter.com",
    "facebook.com",
    "instagram.com",
    "youtube.com",
    "linkedin.com/share",
    "pinterest.com",
    "tiktok.com",
)

_MAX_LINKS = 100
_MAX_MESSAGE_BYTES = 2 * 1024 * 1024


def _is_bad_link(url: str) -> bool:
    low = (url or "").lower()
    if not low.startswith(("http://", "https://")):
        return True
    if any(part in low for part in _BAD_LINK_PARTS):
        return True
    return False


def _extract_links(plain_body: str, html_body: str) -> list[str]:
    raw_links: list[str] = []
    if html_body:
        _text, html_links = _html_to_text_and_links(html_body)
        raw_links.extend(html_links)
    for match in _URL_RE.finditer(plain_body or ""):
        raw_links.append(match.group(0).rstrip(".,;"))
    out: list[str] = []
    seen: set[str] = set()
    for href in raw_links:
        href = (href or "").strip().replace("&amp;", "&")
        if href.startswith("//"):
            href = "https:" + href
        if not href.lower().startswith(("http://", "https://")):
            continue
        unwrapped = unwrap_alert_url(href, resolve_redirects=False)
        candidate = (unwrapped or href).strip()
        if _is_bad_link(candidate):
            continue
        if candidate in seen:
            continue
        seen.add(candidate)
        out.append(candidate)
        if len(out) >= _MAX_LINKS:
            break
    return out


def _extract_body_text(plain_body: str, html_body: str) -> str:
    pieces: list[str] = []
    if plain_body.strip():
        pieces.append(_clean_body_text(plain_body))
    if html_body.strip():
        html_text, _ = _html_to_text_and_links(html_body)
        if html_text and html_text not in pieces:
            if not pieces:
                pieces.append(html_text)
            else:
                # Some alerts have a stub plain part; include HTML if it adds content.
                if len(html_text) > len(pieces[0]) * 1.5:
                    pieces.append(html_text)
    return _clean_body_text("\n\n".join(pieces))


def _strip_quoted_history(text: str) -> str:
    """Cut quoted reply history for human replies (recruiter replies)."""
    if not text:
        return ""
    cut_patterns = [
        r"(?im)^\s*On\s+.+?wrote:\s*$",
        r"(?im)^\s*From:\s+.+$\n?\s*Sent:\s+.+$",
        r"(?im)^\s*-{3,}\s*Original Message\s*-{3,}",
        r"(?im)^\s*_{5,}\s*$",
    ]
    cut_at = len(text)
    for pat in cut_patterns:
        m = re.search(pat, text)
        if m and m.start() < cut_at:
            cut_at = m.start()
    return text[:cut_at].strip()


def _normalize_body_for_regex(text: str) -> str:
    return _ZERO_WIDTH_RE.sub("", text or "")


# ---------------------------------------------------------------------------
# Sender / header extraction
# ---------------------------------------------------------------------------

_IDENTITY_NOISE_RE = re.compile(
    r"\s+(?:via|through)\s+(?:greenhouse|lever|ashby|workday|smartrecruiters|pageup|successfactors|jobvite|icims|taleo)\b.*$",
    re.IGNORECASE,
)
_DISPLAY_NOISE_TAIL_RE = re.compile(
    r"\s+(?:recruiting\s+team|recruitment\s+team|talent\s+acquisition(?:\s+team)?|"
    r"recruiting|recruitment|careers?|hiring\s+team|hiring|university\s+recruiting|"
    r"campus\s+recruiting|early\s+careers?|team|hr|jobs|notifications?|no[- ]?reply|support)\s*$",
    re.IGNORECASE,
)


def _clean_sender_display(display: str, localpart: str = "", domain: str = "") -> str:
    s = _ZERO_WIDTH_RE.sub("", display or "").strip().strip('"').strip("'")
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return ""
    if "@" in s and " " not in s:
        return ""
    s = _IDENTITY_NOISE_RE.sub("", s).strip()
    # Repeatedly strip trailing ATS/recruiting noise ("Ramp Recruiting Team").
    for _ in range(4):
        new = _DISPLAY_NOISE_TAIL_RE.sub("", s).strip(" ,-|–—")
        if new == s:
            break
        s = new
    return s


def _looks_like_person_display(display: str, localpart: str) -> bool:
    if not display:
        return False
    parts = display.split()
    if len(parts) == 2 and all(re.match(r"^[A-Z][A-Za-z'.-]+$", p) for p in parts):
        first, last = parts[0].lower(), parts[1].lower()
        lp = (localpart or "").lower()
        if re.match(rf"^{re.escape(first)}[._-]{re.escape(last)}$", lp):
            return True
        if lp in (first, last):
            return True
    if len(parts) in (2, 3) and any(re.match(r"^[A-Z]\.$", p) for p in parts):
        return True
    return False


def _valid_company_candidate(candidate: str | None) -> str | None:
    if not candidate:
        return None
    s = _ZERO_WIDTH_RE.sub("", str(candidate)).strip(" \t\r\n,.;:!?()[]{}\"'–—-")
    s = re.sub(r"^(?:at|to|for|from)\s+", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"\s+", " ", s)
    if not s or len(s) < 2 or len(s) > 80:
        return None
    low = s.lower()
    if low in _GENERIC_COMPANY_STOPWORDS:
        return None
    if low in _RELAY_BRAND_NAMES or low in _VENDOR_BRAND_NAMES:
        return None
    if any(low == b or low.startswith(b + " ") for b in ("linkedin", "indeed", "glassdoor", "seek", "greenhouse", "ashby", "workday", "lever")):
        return None
    if "http://" in low or "https://" in low or "@" in low:
        return None
    if any(low.startswith(prefix) for prefix in ("your ", "the ", "our ", "this ", "that ", "we ", "you ", "a ", "an ")):
        stripped = re.sub(r"^(?:your|the|our|this|that|we|you|a|an)\s+", "", s, flags=re.IGNORECASE).strip()
        if not stripped or stripped.lower() in _GENERIC_COMPANY_STOPWORDS:
            return None
        # Allow "The Trade Desk" style? Keep stripped only if original starts with article;
        # safer to strip leading articles for company names.
        s = stripped
        low = s.lower()
    if re.fullmatch(r"[\d\W_]+", s):
        return None
    return s


def _company_from_domain(domain: str) -> str | None:
    domain = (domain or "").lower().strip().rstrip(".")
    if not domain or _is_shared_domain(domain):
        return None
    reg = _registrable_domain(domain) or domain
    label = reg.split(".")[0]
    if not label or label in _RELAY_BRAND_NAMES or label in _VENDOR_BRAND_NAMES:
        return None
    return label.replace("-", " ").title()


_SUBJECT_COMPANY_PATTERNS = [
    re.compile(
        r"(?i)(?:application|applying|applied)\s+(?:to|for|at)\s+(?P<co>[^,.;|–—]+?)(?:\s+(?:for|role|position)\b|$)"
    ),
    re.compile(
        r"(?i)thank(?:s| you) for (?:applying to|your interest in|your application (?:to|for))\s+(?P<co>[^,.;|–—!]+)"
    ),
    re.compile(
        r"(?i)(?P<co>[A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,4})\s+(?:has\s+)?invited you to\b"
    ),
    re.compile(
        r"(?i)(?P<co>[A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,4})\s*[-–—]\s*Interview invitation"
    ),
    re.compile(r"(?i)role at\s+(?P<co>[^:,.;!]+)"),
    re.compile(r"(?i)position at\s+(?P<co>[^:,.;!]+)"),
    re.compile(r"(?i)\binvitation to interview (?:at|with)\s+(?P<co>[^:,.;!]+)"),
]

_BODY_COMPANY_PATTERNS = [
    re.compile(
        r"(?i)(?:invited by|role at|position at|application at|your application to|your application for|"
        r"thank you for applying to|your interest in|joining)\s+(?P<co>[A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,4})"
    ),
    re.compile(
        r"(?i)\bThe\s+(?P<co>[A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,4})\s+"
        r"(?:Recruiting|Recruitment|Hiring|Careers?)?\s*Team\b"
    ),
    re.compile(
        r"(?i)\b(?:at|with|from)\s+(?P<co>[A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,3})\b"
    ),
]


def _extract_company(
    subject: str,
    body: str,
    sender_display: str,
    sender_local: str,
    sender_domain: str,
) -> tuple[str | None, str | None]:
    display_clean = _clean_sender_display(sender_display, sender_local, sender_domain)
    if (
        display_clean
        and not _looks_like_person_display(display_clean, sender_local)
        and (valid := _valid_company_candidate(display_clean))
    ):
        return valid, "display"
    for pat in _SUBJECT_COMPANY_PATTERNS:
        for m in pat.finditer(subject or ""):
            valid = _valid_company_candidate(m.group("co"))
            if valid:
                return valid, "subject"
    for pat in _BODY_COMPANY_PATTERNS:
        for m in pat.finditer(body or ""):
            valid = _valid_company_candidate(m.group("co"))
            if valid:
                return valid, "body"
    dom_co = _company_from_domain(sender_domain)
    valid = _valid_company_candidate(dom_co)
    if valid:
        return valid, "domain"
    return None, None


# ---------------------------------------------------------------------------
# Role / confirmation ID extraction
# ---------------------------------------------------------------------------

_ROLE_KEYWORDS = (
    "intern",
    "internship",
    "engineer",
    "developer",
    "analyst",
    "scientist",
    "associate",
    "consultant",
    "graduate",
    "manager",
    "officer",
    "coordinator",
    "specialist",
    "economist",
    "accountant",
    "designer",
    "researcher",
    "architect",
    "administrator",
)

_ROLE_SUBJECT_PATTERNS = [
    re.compile(r"(?i)interview invitation for\s+(?P<role>.+)$"),
    re.compile(r"(?i)invitation for (?:an?\s+)?interview\s+for\s+(?P<role>.+)$"),
    re.compile(r"(?i)application received\s*[-–—:]\s*(?P<role>.+)$"),
    re.compile(
        r"(?i)(?:completing|completed)\s+the\s+(?P<role>.+?)\s+(?:assessment|test|challenge)\b"
    ),
    re.compile(
        r"(?i)(?:has\s+)?invited you to (?:take|complete)\s+(?:the\s+)?(?P<role>.+?)\s+(?:assessment|test|challenge)\b"
    ),
    re.compile(
        r"(?i)(?:invited you to|invitation to)\s+(?:a|an|the)?\s*(?P<role>[^,.;]+?)\s+(?:assessment|test|challenge)\b"
    ),
    re.compile(
        r"(?i)(?:application|applying)\s+for\s+(?:the\s+)?(?P<role>[^,.;|]+?)(?:\s+(?:role|position)\b|$)"
    ),
    re.compile(r"(?i)\b(?:role|position|title)\s*[:\-]\s*(?P<role>.+)$"),
]

_ROLE_BODY_PATTERNS = [
    re.compile(
        r"(?i)(?:for|role of|position of|role:|position:|title:|applying (?:for|to) (?:the )?)\s+"
        r"(?P<role>[A-Z][^,.;\n]{2,80}?)(?:\s+(?:role|position|at|with|team)\b|[,.;\n]|$)"
    ),
    re.compile(
        r"(?i)(?:take|complete)\s+the\s+(?P<role>.+?)\s+(?:assessment|test|challenge)\b"
    ),
    re.compile(
        r"(?i)(?:application|applying)\s+for\s+(?:the\s+)?(?P<role>[^,.;\n]+?)"
        r"(?:\s+(?:role|position)\b|\s+at\s+|[,.;\n]|$)"
    ),
    re.compile(
        r"\b(?P<role>[A-Z][A-Za-z0-9&/+-]*(?:\s+[A-Z][A-Za-z0-9&/+-]*){0,4}\s+"
        r"(?:Intern|Engineer|Developer|Analyst|Scientist|Associate|Consultant|Graduate|"
        r"Manager|Officer|Coordinator|Specialist|Economist|Accountant))\b"
    ),
]

_GENERIC_ROLE_VALUES = {
    "assessment",
    "test",
    "challenge",
    "online assessment",
    "coding assessment",
    "general coding assessment",
    "application",
    "interview",
    "role",
    "position",
    "team",
    "the role",
    "the position",
    "this",
    "that",
    "these",
    "those",
    "each",
    "any",
    "all",
    "your",
    "our",
    "my",
    "their",
    "its",
    "his",
    "her",
    "who",
    "which",
    "what",
    "when",
    "where",
    "how",
    "why",
    "candidate",
    "candidates",
    "complete",
    "completing",
    "completed",
    "take",
    "taking",
    "start",
    "starting",
    "submission",
    "email",
    "update",
    "reminder",
}


def _clean_role_text(candidate: str | None) -> str | None:
    if not candidate:
        return None
    s = _ZERO_WIDTH_RE.sub("", str(candidate)).strip(" \t\r\n,.;:!?\"'–—-")
    s = re.sub(r"\s+", " ", s).strip()
    # Strip trailing parentheticals containing season/year/filler.
    s = re.sub(
        r"\s*\((?=[^)]*(?:20\d{2}|summer|fall|spring|winter|graduate|intern|program))[^)]*\)\s*$",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip()
    s = re.sub(r"\s+(?:20\d{2})\s*$", "", s).strip()
    s = re.sub(r"^(?:the|a|an)\s+", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"\s+(?:role|position)$", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"\s+(?:at|with|for)\s+.+$", "", s, flags=re.IGNORECASE).strip()
    if not s or len(s) < 2 or len(s) > 100:
        return None
    low = s.lower()
    if low in _GENERIC_ROLE_VALUES:
        return None
    if re.fullmatch(r"[\d\W_]+", s):
        return None
    return s


def _extract_role(subject: str, body: str, company: str | None = None) -> str | None:
    for pat in _ROLE_SUBJECT_PATTERNS:
        for m in pat.finditer(subject or ""):
            role = _clean_role_text(m.group("role"))
            if role and (not company or role.lower() != company.lower()):
                return role
    for pat in _ROLE_BODY_PATTERNS:
        for m in pat.finditer(body or ""):
            role = _clean_role_text(m.group("role"))
            if role and (not company or role.lower() != company.lower()):
                return role
    return None


_CONFIRMATION_ID_PATTERNS = [
    re.compile(
        r"(?i)\b(?:application|reference|candidate|confirmation|tracking|submission|requisition|"
        r"req(?:uisition)?|job)\s*(?:id|no\.?|number|ref(?:erence)?|code)\s*[:#\-]?\s*"
        r"([A-Z0-9][A-Z0-9._/-]{2,40})\b"
    ),
    re.compile(
        r"(?i)\b(?:confirmation|reference)\s*(?:number|id|code)?\s*[:#]\s*"
        r"([A-Z0-9][A-Z0-9._/-]{2,40})\b"
    ),
    re.compile(
        r"(?i)\bEvent\s*ID\s*[:#\-]?\s*([A-Z0-9]{3}-[A-Z0-9*]{4}-[A-Z0-9*]{4}-[A-Z0-9*]{4,5})\b"
    ),
]


def _extract_confirmation_ids(text: str) -> list[str]:
    out: list[str] = []
    for pat in _CONFIRMATION_ID_PATTERNS:
        for m in pat.finditer(text or ""):
            value = m.group(1).strip().rstrip(".,;")
            if value and value.upper() not in {"THE", "YOUR", "THIS"} and value not in out:
                out.append(value)
    return out


# ---------------------------------------------------------------------------
# Deadline extraction
# ---------------------------------------------------------------------------

_MONTH_SRC = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|"
    r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
)
_WEEKDAY_SRC = r"(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\.?,?\s+)?"
_TZ_SRC = (
    r"(?:UTC|GMT|PST|PDT|PT|MST|MDT|MT|CST|CDT|CT|EST|EDT|ET|Z|"
    r"AEDT|AEST|ACDT|ACST|AWST|(?:UTC|GMT)?[+-]\d{1,2}(?::?\d{2})?)"
)

_MONTH_FIRST_RE = re.compile(
    rf"{_WEEKDAY_SRC}(?P<month>{_MONTH_SRC})\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?\b"
    r"(?:,?\s+(?P<year>\d{4}))?"
    r"(?:,?\s*(?:at\s+|@\s*)?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*"
    r"(?P<ampm>a\.?m\.?|p\.?m\.?)?\b)?"
    rf"(?:\s*(?P<tz>{_TZ_SRC})\b)?",
    re.IGNORECASE,
)

_DAY_FIRST_RE = re.compile(
    rf"{_WEEKDAY_SRC}(?P<day>\d{{1,2}})(?:st|nd|rd|th)?\b\s+"
    rf"(?P<month>{_MONTH_SRC})\s*,?\s*(?P<year>\d{{4}})?"
    r"(?:,?\s*(?:at\s+|@\s*)?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*"
    r"(?P<ampm>a\.?m\.?|p\.?m\.?)?\b)?"
    rf"(?:\s*(?P<tz>{_TZ_SRC})\b)?",
    re.IGNORECASE,
)

_ISO_DATE_RE = re.compile(
    r"\b(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})(?!\d)"
    r"(?:[T\s]+(?P<hour>\d{1,2}):(?P<minute>\d{2})(?::\d{2})?\s*"
    rf"(?P<ampm>a\.?m\.?|p\.?m\.?)?\s*(?P<tz>{_TZ_SRC})?)?",
    re.IGNORECASE,
)

_NUMERIC_DATE_RE = re.compile(
    r"\b(?P<a>\d{1,2})[/-](?P<b>\d{1,2})[/-](?P<year>\d{2,4})\b"
    r"(?:,?\s*(?:at\s+|@\s*)?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*"
    r"(?P<ampm>a\.?m\.?|p\.?m\.?)?\b)?"
    rf"(?:\s*(?P<tz>{_TZ_SRC})\b)?",
    re.IGNORECASE,
)

_REL_DAY_RE_1 = re.compile(
    r"(?i)\b(?:by|before|until|due(?:\s*(?:by|on|:))?|no\s+later\s+than|"
    r"complete(?:\s+(?:it|this|the assessment))?\s+by|submit(?:\s+(?:it|this))?\s+by|"
    r"must\s+be\s+(?:completed|submitted)\s+by)\s+"
    r"(?:(?:at\s+)?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>a\.?m\.?|p\.?m\.?)?\s*)?"
    rf"(?P<day>today|tonight|tomorrow|end\s+of\s+day|eod|cob)\b(?:\s*(?P<tz>{_TZ_SRC})\b)?"
)

_REL_DAY_RE_2 = re.compile(
    r"(?i)\b(?P<day>today|tonight|tomorrow|end\s+of\s+day|eod|cob)\b"
    r"(?:\s*(?:at|by|before|until|,)\s*(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*"
    rf"(?P<ampm>a\.?m\.?|p\.?m\.?)?)?(?:\s*(?P<tz>{_TZ_SRC})\b)?"
)

_REL_SPAN_RE = re.compile(
    r"(?i)\b(?:within|in|after|expires?\s+(?:in|after)|valid\s+(?:for|until)|"
    r"you\s+have|available\s+(?:for|until))\s+(?:the\s+next\s+)?"
    r"(?P<num>\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|twenty)\s*"
    r"(?P<unit>business\s+days?|working\s+days?|hours?|hrs?|h|days?|weeks?)\b"
)

_NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "twenty": 20,
}

_MONTH_NUMBERS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_TZ_MAP: dict[str, tuple[str, str]] = {
    "UTC": ("UTC", "UTC"),
    "GMT": ("GMT", "UTC"),
    "Z": ("UTC", "UTC"),
    "PT": ("PT", "America/Los_Angeles"),
    "PST": ("PST", "America/Los_Angeles"),
    "PDT": ("PDT", "America/Los_Angeles"),
    "MT": ("MT", "America/Denver"),
    "MST": ("MST", "America/Denver"),
    "MDT": ("MDT", "America/Denver"),
    "CT": ("CT", "America/Chicago"),
    "CST": ("CST", "America/Chicago"),
    "CDT": ("CDT", "America/Chicago"),
    "ET": ("ET", "America/New_York"),
    "EST": ("EST", "America/New_York"),
    "EDT": ("EDT", "America/New_York"),
    "AWST": ("AWST", "Australia/Perth"),
    "ACST": ("ACST", "Australia/Adelaide"),
    "ACDT": ("ACDT", "Australia/Adelaide"),
    "AEST": ("AEST", "Australia/Sydney"),
    "AEDT": ("AEDT", "Australia/Sydney"),
}

_CUE_RE = re.compile(
    r"(?i)(?:\bby\b|\bbefore\b|\buntil\b|\bno\s+later\s+than\b|"
    r"\bdeadline(?:\s*(?:is|:))?|\bdue(?:\s*(?:by|on|:))?|"
    r"\bexpires?(?:\s*(?:on|by|in|at))?|\bexpiring\b|"
    r"\bvalid\s+(?:for|until)|\bcloses?(?:\s*(?:on|at))?|"
    r"\b(?:complete|submit|finish|respond|reply|accept|take|start)\s+"
    r"(?:(?:it|this|the\s+[a-z]+)\s+)?(?:by|before|until|within|in)\b|"
    r"\bmust\s+be\s+(?:completed|submitted)\s+by|\bavailable\s+(?:until|for)|"
    r"\brespond\s+by|\baccept\s+by|\bno\s+later\s+than\b)"
)

_UPDATE_RE = re.compile(
    r"(?i)\b(?:extended\s+(?:to|until)|new\s+deadline(?:\s*(?:is|:))?|"
    r"rescheduled\s+to|deadline\s+(?:has\s+been\s+)?(?:updated|extended|changed)\s+to|"
    r"now\s+due|invite\s+expires?\s+by|invitation\s+expires?\s+by)"
)

_VENUE_RE = re.compile(r"(?i)\b(?:venue|location|address|held\s+at|at\s+the\s+office)\b")


def _month_number(value: str) -> int | None:
    key = (value or "").strip().lower().rstrip(".")
    if key in _MONTH_NUMBERS:
        return _MONTH_NUMBERS[key]
    if len(key) >= 3 and key[:3] in _MONTH_NUMBERS:
        return _MONTH_NUMBERS[key[:3]]
    return None


def _parse_clock(hour_raw: str | None, minute_raw: str | None, ampm: str | None) -> tuple[int, int]:
    if hour_raw is None:
        return 23, 59
    hour = int(hour_raw)
    minute = int(minute_raw or 0)
    if ampm:
        ap = ampm.lower().replace(".", "")
        if ap.startswith("p") and hour < 12:
            hour += 12
        elif ap.startswith("a") and hour == 12:
            hour = 0
    return hour, minute


def _resolve_tz(tz_raw: str | None, default_tz: str) -> tuple[Any, str, str]:
    """Return (tzinfo, display_tz, iana_or_offset_label)."""
    if not tz_raw:
        try:
            return ZoneInfo(default_tz), default_tz, default_tz
        except Exception:
            return timezone.utc, "UTC", "UTC"
    raw = str(tz_raw).strip()
    key = raw.upper().replace(" ", "")
    if key in _TZ_MAP:
        disp, iana = _TZ_MAP[key]
        try:
            return ZoneInfo(iana), disp, iana
        except Exception:
            return timezone.utc, disp, "UTC"
    m = re.fullmatch(r"(?:UTC|GMT)?([+-])(\d{1,2}):?(\d{2})?", key)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hours = int(m.group(2))
        minutes = int(m.group(3) or 0)
        offset = timezone(sign * timedelta(hours=hours, minutes=minutes))
        label = f"UTC{m.group(1)}{hours:02d}:{minutes:02d}"
        return offset, raw, label
    try:
        return ZoneInfo(raw), raw, raw
    except Exception:
        try:
            return ZoneInfo(default_tz), default_tz, default_tz
        except Exception:
            return timezone.utc, "UTC", "UTC"


def _build_local_datetime(
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    second: int,
    tzinfo: Any,
) -> datetime | None:
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=tzinfo)
    except Exception:
        return None


def _normalize_year_optional(
    year: int | None,
    month: int,
    day: int,
    base_local: datetime,
) -> int:
    if year is not None:
        return year
    try:
        candidate_this = datetime(base_local.year, month, day).date()
    except Exception:
        return base_local.year
    try:
        candidate_next = datetime(base_local.year + 1, month, day).date()
    except Exception:
        return base_local.year + 1
    threshold = base_local.date() - timedelta(days=1)
    if candidate_this >= threshold:
        return base_local.year
    return candidate_next.year


def _add_business_days(dt: datetime, n: int) -> datetime:
    current = dt
    added = 0
    while added < n:
        current = current + timedelta(days=1)
        if current.weekday() < 5:
            added += 1
    return current


def _has_cue_near(text: str, start: int, end: int) -> bool:
    context = text[max(0, start - 160) : min(len(text), end + 60)]
    return bool(_CUE_RE.search(context))


def _is_update_near(text: str, start: int) -> bool:
    before = text[max(0, start - 160) : start]
    return bool(_UPDATE_RE.search(before))


def extract_deadline(
    text: str,
    *,
    email_dt: datetime | None = None,
    now: datetime | None = None,
    default_tz: str = "Australia/Sydney",
    require_cue: bool = False,
) -> dict[str, Any]:
    """Extract an assessment/offer deadline from free text.

    Supports Month D[, YYYY] [at HH:MM AM/PM TZ], D Month [YYYY], ISO dates,
    AU DD/MM numeric dates, relative spans (hours/days/weeks/business days) and
    time-only today/tomorrow/EOD/COB phrases.  Duration statements such as
    "the test takes 90 minutes" are intentionally ignored.
    """
    raw_text = _normalize_body_for_regex(str(text or ""))
    base_dt = _coerce_now(email_dt or now)
    try:
        default_zone = ZoneInfo(default_tz)
    except Exception:
        default_zone = timezone.utc
        default_tz = "UTC"
    base_local = base_dt.astimezone(default_zone)

    empty = {
        "deadline_at": None,
        "deadline_raw": None,
        "deadline_tz": None,
        "deadline_iana_tz": None,
        "deadline_confidence": "none",
        "deadline_date_only": False,
        "deadline_updated": False,
    }
    if not raw_text.strip():
        return empty

    candidates: list[dict[str, Any]] = []
    covered_spans: list[tuple[int, int]] = []

    def _add_candidate(
        dt_utc: datetime | None,
        *,
        raw: str,
        tz_display: str,
        tz_iana: str,
        priority: int,
        confidence: str,
        date_only: bool,
        start: int,
        end: int,
        is_update: bool = False,
        has_cue: bool = True,
    ) -> None:
        if dt_utc is None:
            return
        candidates.append(
            {
                "dt": dt_utc.astimezone(timezone.utc),
                "raw": raw.strip(),
                "tz": tz_display,
                "iana_tz": tz_iana,
                "priority": priority,
                "confidence": confidence,
                "date_only": date_only,
                "start": start,
                "end": end,
                "is_update": is_update,
                "has_cue": has_cue,
            }
        )

    def _parse_explicit_match(match: re.Match[str], kind: str) -> None:
        gd = match.groupdict()
        raw = match.group(0).strip()
        if kind == "iso":
            month = int(gd["month"])
            day = int(gd["day"])
            year = int(gd["year"])
            hour = int(gd.get("hour") or 23)
            minute = int(gd.get("minute") or 59)
            has_time = gd.get("hour") is not None
            second = 0 if has_time else 59
            ampm = None
        elif kind == "numeric":
            a = int(gd["a"])
            b = int(gd["b"])
            year_raw = gd.get("year") or ""
            year = int(year_raw)
            if len(year_raw) == 2:
                year += 2000
            if a > 12:
                day, month = a, b
            elif b > 12:
                month, day = a, b
            else:
                # AU default DD/MM.
                day, month = a, b
            has_time = gd.get("hour") is not None
            hour, minute = _parse_clock(gd.get("hour"), gd.get("minute"), gd.get("ampm"))
            if not has_time:
                hour, minute = 23, 59
            second = 0 if has_time else 59
            ampm = gd.get("ampm")
            del ampm
        else:
            month = _month_number(gd.get("month") or "")
            if month is None:
                return
            day = int(gd["day"])
            if not (1 <= day <= 31):
                return
            year_opt = int(gd["year"]) if gd.get("year") else None
            year = _normalize_year_optional(year_opt, month, day, base_local)
            has_time = gd.get("hour") is not None
            hour, minute = _parse_clock(gd.get("hour"), gd.get("minute"), gd.get("ampm"))
            if not has_time:
                hour, minute = 23, 59
            second = 0 if has_time else 59
        tz_raw = gd.get("tz")
        if not has_time:
            # Support "5pm AEST on Friday 8 January 2026" (time before date).
            before_match = raw_text[max(0, match.start() - 48) : match.start()]
            time_before_re = re.compile(
                r"(?i)(?<!\d)(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*"
                r"(?P<ampm>a\.?m\.?|p\.?m\.?)?\s*"
                rf"(?:(?P<tz>{_TZ_SRC})\s*)?(?:on\s+)?$"
            )
            tm = time_before_re.search(before_match)
            if tm and (tm.group("ampm") or tm.group("minute") is not None):
                hour, minute = _parse_clock(
                    tm.group("hour"), tm.group("minute"), tm.group("ampm")
                )
                has_time = True
                second = 0
                if tm.group("tz") and not tz_raw:
                    tz_raw = tm.group("tz")
        if not (1 <= month <= 12):
            return
        if hour > 23 or minute > 59:
            # 12-hour clock sanity: keep 12 AM/PM handled by _parse_clock.
            if hour == 24 and minute == 0:
                hour = 0
            else:
                return
        tzinfo, tz_display, tz_iana = _resolve_tz(tz_raw, default_tz)
        dt_local = _build_local_datetime(year, month, day, hour, minute, second, tzinfo)
        if dt_local is None:
            return
        has_cue = _has_cue_near(raw_text, match.start(), match.end())
        is_update = _is_update_near(raw_text, match.start())
        _add_candidate(
            dt_local,
            raw=raw,
            tz_display=tz_display,
            tz_iana=tz_iana,
            priority=4 if has_time else 3,
            confidence="high" if has_time else "medium",
            date_only=not has_time,
            start=match.start(),
            end=match.end(),
            is_update=is_update,
            has_cue=has_cue,
        )
        covered_spans.append((match.start(), match.end()))

    for m in _ISO_DATE_RE.finditer(raw_text):
        _parse_explicit_match(m, "iso")
    for m in _MONTH_FIRST_RE.finditer(raw_text):
        _parse_explicit_match(m, "month")
    for m in _DAY_FIRST_RE.finditer(raw_text):
        if any(s <= m.start() < e for s, e in covered_spans):
            continue
        _parse_explicit_match(m, "day")
    for m in _NUMERIC_DATE_RE.finditer(raw_text):
        if any(s <= m.start() < e for s, e in covered_spans):
            continue
        _parse_explicit_match(m, "numeric")

    # Relative spans (hours/days/weeks/business days); minutes intentionally excluded.
    for m in _REL_SPAN_RE.finditer(raw_text):
        if not _has_cue_near(raw_text, m.start(), m.end()):
            continue
        num_raw = (m.group("num") or "").lower()
        try:
            num = int(num_raw)
        except ValueError:
            num = _NUMBER_WORDS.get(num_raw, 0)
        if num <= 0:
            continue
        unit = (m.group("unit") or "").lower()
        if unit.startswith(("business", "working")):
            dt = _add_business_days(base_dt, num)
            confidence = "high"
        elif unit.startswith(("hour", "hr", "h")):
            dt = base_dt + timedelta(hours=num)
            confidence = "high"
        elif unit.startswith("week"):
            dt = base_dt + timedelta(weeks=num)
            confidence = "high"
        elif unit.startswith("day"):
            dt = base_dt + timedelta(days=num)
            confidence = "high"
        else:
            continue
        _add_candidate(
            dt,
            raw=m.group(0),
            tz_display="UTC",
            tz_iana="UTC",
            priority=2,
            confidence=confidence,
            date_only=False,
            start=m.start(),
            end=m.end(),
            is_update=_is_update_near(raw_text, m.start()),
            has_cue=True,
        )
        covered_spans.append((m.start(), m.end()))

    # Relative day/time-only phrases ("by 5pm tomorrow", "by tomorrow EOD").
    rel_day_spans: list[tuple[int, int]] = []
    for regex in (_REL_DAY_RE_1, _REL_DAY_RE_2):
        for m in regex.finditer(raw_text):
            if any(s <= m.start() < e or s < m.end() <= e for s, e in covered_spans):
                continue
            if any(s <= m.start() < e for s, e in rel_day_spans):
                continue
            if not _has_cue_near(raw_text, m.start(), m.end()):
                continue
            gd = m.groupdict()
            day_raw = (gd.get("day") or "").lower().strip()
            tzinfo, tz_display, tz_iana = _resolve_tz(gd.get("tz"), default_tz)
            local_base = base_dt.astimezone(tzinfo)
            if "tomorrow" in day_raw:
                target_date = local_base.date() + timedelta(days=1)
            else:
                target_date = local_base.date()
            has_time = gd.get("hour") is not None
            if has_time:
                hour, minute = _parse_clock(gd.get("hour"), gd.get("minute"), gd.get("ampm"))
                second = 0
                confidence = "high"
            else:
                if "cob" in day_raw:
                    hour, minute, second = 17, 0, 0
                elif "tonight" in day_raw:
                    hour, minute, second = 23, 59, 59
                else:
                    hour, minute, second = 23, 59, 59
                confidence = "medium"
            dt_local = _build_local_datetime(
                target_date.year,
                target_date.month,
                target_date.day,
                hour,
                minute,
                second,
                tzinfo,
            )
            if dt_local is None:
                continue
            _add_candidate(
                dt_local,
                raw=m.group(0),
                tz_display=tz_display,
                tz_iana=tz_iana,
                priority=3 if has_time else 1,
                confidence=confidence,
                date_only=not has_time,
                start=m.start(),
                end=m.end(),
                is_update=_is_update_near(raw_text, m.start()),
                has_cue=True,
            )
            rel_day_spans.append((m.start(), m.end()))

    if not candidates:
        return empty

    # Filter explicit date candidates to those near a deadline cue; never
    # promote an uncued date (e.g. an interview/venue date) to a deadline.
    if require_cue:
        filtered = [c for c in candidates if c["has_cue"]]
        if filtered:
            cleaned: list[dict[str, Any]] = []
            for c in filtered:
                window = raw_text[max(0, c["start"] - 80) : min(len(raw_text), c["end"] + 40)]
                if _VENUE_RE.search(window) and not _CUE_RE.search(window):
                    continue
                if re.search(
                    r"(?i)\binterview\s+(?:is\s+)?(?:scheduled|held|will\s+(?:be|take\s+place))\b",
                    window,
                ) and not _CUE_RE.search(window):
                    continue
                cleaned.append(c)
            # If multiple candidates survive, prefer higher-precision explicit
            # times (priority 4) over date-only matches.
            if len(cleaned) > 1 and any(c["priority"] == 4 for c in cleaned):
                cleaned = [c for c in cleaned if c["priority"] == max(x["priority"] for x in cleaned)]
            filtered = cleaned
        candidates = filtered
    if not candidates:
        return empty

    # Explicit "extended to/new deadline" wording wins.
    update_candidates = [c for c in candidates if c["is_update"]]
    pool = update_candidates or candidates
    # Prefer highest priority kind, then earliest datetime.
    pool.sort(key=lambda c: (-c["priority"], c["dt"]))
    chosen = pool[0]
    deadline_updated = bool(chosen["is_update"] or update_candidates)
    return {
        "deadline_at": _iso(chosen["dt"]),
        "deadline_raw": chosen["raw"],
        "deadline_tz": chosen["tz"],
        "deadline_iana_tz": chosen["iana_tz"],
        "deadline_confidence": chosen["confidence"],
        "deadline_date_only": bool(chosen["date_only"]),
        "deadline_updated": deadline_updated,
    }


# ---------------------------------------------------------------------------
# Classification regexes and engine
# ---------------------------------------------------------------------------

_SECURITY_RE = re.compile(
    r"(?i)verify\s+your\s+(?:e-?mail|account|identity)|"
    r"confirm\s+your\s+(?:e-?mail(?:\s+address)?|account|identity)|"
    r"verification\s+code|one[- ]time\s+(?:pass)?code|security\s+code|passcode|"
    r"your\s+code\s+is|reset\s+your\s+password|password\s+reset|"
    r"forgot\s+your\s+password|activate\s+your\s+account"
)

_SECURITY_CODE_RE = re.compile(
    r"(?i)verification\s+code|one[- ]time\s+(?:pass)?code|security\s+code|"
    r"passcode|your\s+code\s+is|reset\s+your\s+password|password\s+reset|"
    r"forgot\s+your\s+password|activate\s+your\s+account"
)

_OFFER_RE = re.compile(
    r"(?i)\b(?:we\s+(?:are|'re)\s+)?(?:pleased|happy|delighted|excited)\s+to\s+"
    r"(?:extend|offer|make)\s+(?:you\s+)?(?:an?\s+)?[^.\n]{0,100}\b"
    r"(?:offer|position|role|employment|internship)\b|"
    r"\b(?:would\s+like|wish)\s+to\s+offer\s+you\b|"
    r"\b(?:extend|make)\s+(?:you\s+)?(?:an?\s+)?(?:formal\s+|written\s+)?offer\b|"
    r"\boffer\s+of\s+(?:employment|internship)\b|"
    r"\b(?:job|employment|internship)\s+offer\s+(?:letter|is\s+(?:attached|enclosed|extended)|for\s+you|from)\b|"
    r"\byour\s+(?:formal\s+|written\s+)?(?:job\s+|employment\s+|internship\s+)?offer\s+letter\b|"
    r"\bformal\s+offer\b|"
    r"\bwe\s+(?:are|'re)\s+(?:pleased|happy|delighted)\s+to\s+offer\s+you\b|"
    r"\baccept\s+(?:your|the|this)\s+offer\b|"
    r"\b(?:you\s+have\s+)?been\s+offered\s+(?:a\s+)?(?:job|position|role)\b"
)

_MARKETING_OFFER_RE = re.compile(
    r"(?i)\b(?:special\s+offer|limited[- ]time\s+offer|exclusive\s+offer|discount|promo\s+code|coupon)\b"
)

_REJECTION_RE = re.compile(
    r"(?i)unfortunately,?\s*(?:we|after|at\s+this\s+time|this\s+time|your\s+application|the\s+(?:position|role))|"
    r"\bregret\s+to\s+inform\b|\bnot\s+(?:be\s+|to\s+)?mov(?:e|ing)\s+forward\b|"
    r"\bdecided\s+(?:not\s+)?to\s+(?:move\s+forward|proceed|pursue)\s+with\s+(?:other|another)\b|"
    r"\bother\s+candidates\s+(?:whose|who)\b|\bnot\s+(?:been\s+)?selected\b|"
    r"\bno\s+longer\s+(?:being\s+)?(?:under\s+)?consider(?:ed|ation)?\b|"
    r"\bposition\s+has\s+(?:now\s+)?been\s+filled\b|"
    r"\bwill\s+not\s+be\s+(?:moving|proceeding|advancing|progressing)\b|"
    r"\bmove\s+in\s+a\s+different\s+direction\b|\b(?:not\s+able|unable)\s+to\s+offer\b|"
    r"\bnot\s+successful\b|\bunsuccessful\b|\bnot\s+progressing\b|\bnot\s+shortlisted\b|"
    r"\bapplication\s+was\s+not\s+selected\b|\bwon'?t\s+be\s+moving\s+forward\b|"
    r"\bdecided\s+to\s+progress\s+with\s+other\b"
)

_COMPLETED_RE = re.compile(
    r"(?i)\bthank(?:s| you)\s+for\s+completing\b|"
    r"\b(?:assessment|test|challenge)\s+(?:has\s+been\s+|was\s+)?(?:completed|submitted|received)\b|"
    r"\breceived\s+your\s+(?:completed\s+)?(?:assessment|test|challenge|responses)\b|"
    r"\byou\s+have\s+(?:successfully\s+)?completed\s+(?:the|your)\b|"
    r"\bsubmission\s+(?:has\s+been\s+)?received\b|\bassessment\s+(?:is\s+)?complete\b"
)

_COMPLETED_NEGATIVE_RE = re.compile(
    r"(?i)\b(?:not\s+yet|hasn'?t|haven'?t|isn'?t|wasn'?t|still\s+waiting|"
    r"not\s+(?:been\s+)?(?:completed|submitted|received))\b"
)

_OA_CUE_RE = re.compile(
    r"(?i)\b(?:online\s+assessment|aptitude|coding\s+(?:challenge|assessment|test)|"
    r"technical\s+(?:assessment|test|challenge)|psychometric|cognitive\s+(?:ability\s+)?test|"
    r"numerical\s+reasoning|verbal\s+reasoning|abstract\s+reasoning|logical\s+reasoning|"
    r"situational\s+judg(?:e)?ment|strengths\s+assessment|game[- ]based\s+assessment|"
    r"behaviou?ral\s+assessment|skills\s+assessment|excel\s+(?:test|assessment)|"
    r"spreadsheet\s+(?:test|assessment)|video\s+interview|one[- ]way\s+video|"
    r"on[- ]demand\s+interview|take[- ]home\s+(?:task|assignment|exercise)|"
    r"hackerrank|codility|codesignal|hirevue|testgorilla|vervoe|criteria\s+corp|ccat|"
    r"sova|revelian|arctic\s+shores|pymetrics|korn\s+ferry|\bshl\b|cappfinity|"
    r"talogy|cut-e|saville|test\s+partnership|harver|karat|coderbyte|vidcruiter|"
    r"vieple|mettl|imocha|hackerearth|devskiller|spark\s+hire|thomas\s+international)\b"
)

_OA_ACTION_RE = re.compile(
    r"(?i)\b(?:invited\s+(?:you\s+)?to\s+(?:take|complete|start)|"
    r"invite\s+you\s+to\s+(?:take|complete|start)|invitation\s+to\s+(?:take|complete|start)|"
    r"please\s+(?:complete|take|start|begin)|"
    r"complete\s+(?:the|your|this|an)\s+(?:(?:online|coding|technical)\s+)?(?:assessment|test|challenge)|"
    r"start\s+(?:the|your|this)\s+(?:assessment|test|challenge)|"
    r"take\s+(?:the|your|this)\s+(?:assessment|test|challenge)|"
    r"(?:complete|finish)\s+(?:it|this)\s+by|start\s+(?:test|assessment)|"
    r"get\s+started|open\s+(?:the|your)\s+assessment|access\s+(?:the|your)\s+assessment|"
    r"deadline|expires?\s+(?:in|by|on)|valid\s+for|due\s+(?:by|on)|"
    r"take\s+the\s+assessment|start\s+now|begin\s+(?:the|your)\s+(?:assessment|test))\b"
)

_CONDITIONAL_RE = re.compile(
    r"(?i)(?:\bif\b|\bwhether\b|"
    r"\bin\s+the\s+event\b|\bshould\s+you\b|"
    r"(?-i:\bmay\b)|"
    r"\b(?:may|might|could)\s+(?:be|need|have|require|result|face)\b|"
    r"(?:for\s+)?candidates\s+who\s+(?:move|advance|progress|are\s+selected|pass|qualify)|"
    r"if\s+(?:your|you\s+are|you\s+get)\s+selected|"
    r"(?:will|might|could)\s+be\s+(?:sent|required|asked|invited|contacted)|"
    r"you\s+(?:will|might)\s+receive|"
    r"(?:might)\s+be\s+(?:required|asked)|"
    r"as\s+part\s+of\s+(?:the|our)\s+(?:process|assessment\s+process))"
)

_INTERVIEW_SUBJECT_RE = re.compile(
    r"(?i)\binterview\s+(?:invitation|request|invite)\b|"
    r"\binvitation\s+to\s+interview\b|\binvited\s+to\s+(?:an?\s+)?interview\b|"
    r"\binterview\s+invitation\s+for\b|\binvitation\s+for\s+(?:an?\s+)?interview\b|"
    r"\bschedule\s+(?:your|an?)\s+interview\b"
)

_INTERVIEW_TEXT_RE = re.compile(
    r"(?i)\binvite\s+you\s+to\s+(?:an?\s+)?(?:interview|phone|video|virtual)|"
    r"\bschedule\s+(?:your|an?|a)\s+(?:interview|phone\s+screen|call)|"
    r"\b(?:select|choose|book|pick)\s+a\s+(?:time|slot)|"
    r"\bphone\s+screen\b|\bfirst[- ]round\s+interview\b|\bsuperday\b|"
    r"\bwould\s+(?:like|love)\s+to\s+(?:speak|chat|meet|connect)\s+with\s+you\b|"
    r"\bshare\s+your\s+availability\b|\blet\s+us\s+know\s+your\s+availability\b|"
    r"\brecruiter\s+(?:call|screen|chat)\b"
)

_CONFIRMATION_RE = re.compile(
    r"(?i)\bthank(?:s| you)\s+for\s+(?:applying|your\s+application|submitting|your\s+interest|taking\s+the\s+time\s+to\s+apply)\b|"
    r"\bapplication\s+(?:has\s+been\s+|was\s+|is\s+)?(?:received|submitted|complete)\b|"
    r"\breceived\s+your\s+application\b|\bwe\s+(?:have\s+)?received\b|"
    r"\bsuccessfully\s+(?:applied|submitted)\b|\bapplication\s+received\b"
)

_INCOMPLETE_RE = re.compile(
    r"(?i)\bcomplete\s+your\s+(?:job\s+)?application\b|\bfinish\s+your\s+application\b|"
    r"\b(?:application|profile)\s+(?:is\s+)?(?:still\s+)?incomplete\b|"
    r"\bnot\s+yet\s+(?:been\s+)?submitted\b|\bstarted\s+an\s+application\b|"
    r"\byet\s+to\s+submit\b|\bcomplete\s+and\s+submit\s+your\s+(?:job\s+)?application\b"
)

_HUMAN_NOISE_LOCAL_RE = re.compile(
    r"(?i)^(?:no[-_.]?reply|donotreply|do[-_.]?not[-_.]?reply|notifications?|alerts?|"
    r"mailer[-_.]?daemon|bounces?|automated|system|support|security|verify|accounts?)(?:[+._-].*)?$"
)

_STUDENT_AID_RE = re.compile(
    r"(?i)\b(?:student\s+aid|financial\s+aid|fafsa|scholarship|tuition|student\s+loan|"
    r"enrolment|enrollment|admissions?)\b"
)

_JOB_CONTEXT_RE = re.compile(
    r"(?i)\b(?:job|role|position|candidate|recruiter|hiring|interview|resume|cv|"
    r"application\s+(?:for|to|status)|offer|employment|internship|graduate\s+program)\b"
)

_CONDITIONAL_INTERVIEW_RE = re.compile(
    r"(?i)\bif\s+selected[^.]{0,120}\b(?:recruiter|interview|schedule|contact)\b|"
    r"\bif\s+your\s+skills\s+align[^.]{0,120}\b(?:recruiter|interview|schedule)\b|"
    r"\bfor\s+candidates\s+who\s+(?:move|advance|progress)[^.]{0,120}\b(?:hackerrank|assessment|interview)\b"
)


def _split_definite_sentences(full_text: str) -> str:
    parts = re.split(r"(?<=[.!?])\s+|\n+", full_text or "")
    sentences = [p.strip() for p in parts if p and p.strip()]
    return " ".join(s for s in sentences if not _CONDITIONAL_RE.search(s))


def _is_assessment_completed_text(text: str) -> bool:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text or "")
    for sentence in parts:
        sentence = (sentence or "").strip()
        if not sentence or not _COMPLETED_RE.search(sentence):
            continue
        if _COMPLETED_NEGATIVE_RE.search(sentence):
            continue
        return True
    return False


def _is_human_message(msg: Message, sender_local: str, sender_domain: str) -> bool:
    local_low = (sender_local or "").lower()
    if _HUMAN_NOISE_LOCAL_RE.match(local_low):
        return False
    auto_submitted = str(msg.get("Auto-Submitted") or "").strip().lower()
    if auto_submitted and auto_submitted not in ("no", "none"):
        return False
    if str(msg.get("X-Autoreply") or msg.get("X-Autorespond") or "").strip():
        return False
    precedence = str(msg.get("Precedence") or "").strip().lower()
    if precedence in ("bulk", "list", "junk", "auto_reply"):
        return False
    if msg.get("List-Unsubscribe"):
        return False
    if str(msg.get("List-Id") or "").strip():
        return False
    if sender_domain in _ESP_DOMAINS or _provider_from_domain(sender_domain):
        return False
    return True


def _assess_links(links: list[str], provider: str | None) -> tuple[str | None, str | None, str | None]:
    assessment_url: str | None = None
    assessment_score = 0
    scheduling_url = _find_scheduling_url(links)
    job_url: str | None = None
    for link in links:
        try:
            link_host = (urlparse(str(link or "")).hostname or "").lower().rstrip(".")
        except Exception:
            link_host = ""
        try:
            link_path = (urlparse(str(link or "")).path or "").lower()
        except Exception:
            link_path = ""
        if job_url is None:
            vendor, _slug, job_id = extract_ats_identity(link)
            if vendor and job_id:
                job_url = link
            elif _domain_matches(link_host, "greenhouse.io") or _domain_matches(link_host, "ashbyhq.com") or _domain_matches(link_host, "lever.co") or _domain_matches(link_host, "myworkdayjobs.com") or _domain_matches(link_host, "smartrecruiters.com") or _domain_matches(link_host, "glassdoor.com") or _domain_matches(link_host, "glassdoor.com.au") or _domain_matches(link_host, "prosple.com") or _domain_matches(link_host, "prosple.com.au") or _domain_matches(link_host, "apsjobs.gov.au") or (_domain_matches(link_host, "seek.com.au") and "/job/" in link_path) or (_domain_matches(link_host, "linkedin.com") and "/jobs/view/" in link_path) or (_domain_matches(link_host, "indeed.com") and "/viewjob" in link_path) or (_domain_matches(link_host, "hatch.team") and "/jobs/" in link_path):
                job_url = link
        low = link.lower()
        score = 0
        if provider:
            provider_low = provider.lower().split("/")[0]
            if provider_low and provider_low.replace(" ", "") in low.replace("-", "").replace(" ", ""):
                score += 5
            for vendor_name, domains in _OA_VENDOR_DOMAINS:
                if vendor_name == provider:
                    for d in domains:
                        if _domain_matches(link_host, d):
                            score += 5
        for kw in ("/test/", "/test?", "/assess", "/challenge", "/invite", "/start", "/take", "/complete", "/coding", "/screening"):
            if kw in low:
                score += 4
        for vendor_host in (
            "hackerrank.com",
            "codesignal.com",
            "codility.com",
            "hirevue.com",
            "testgorilla.com",
            "shl.com",
            "arcticshores.com",
            "pymetrics.com",
            "vervoe.com",
            "criteriacorp.com",
            "criteriacorp.com.au",
            "revelian.com",
            "sovaonline.com",
            "sovaassessment.com",
            "cappfinity.com",
            "cappfinity.co.uk",
            "vidcruiter.com",
            "vieple.com",
            "vieple.com.au",
            "kornferry.com",
            "kornferryassessments.com",
        ):
            if _domain_matches(link_host, vendor_host):
                score += 3
        if any(bad in low for bad in ("login", "signin", "sign-in", "help", "support", "unsubscribe", "privacy", "terms")):
            score -= 5
        if scheduling_url and link == scheduling_url:
            score -= 2
        if score > assessment_score:
            assessment_score = score
            assessment_url = link
    if assessment_score <= 0:
        assessment_url = None
    return assessment_url, scheduling_url, job_url


def _assessment_type(
    provider: str | None,
    text: str,
) -> str:
    low = (text or "").lower()
    if provider in {
        "HackerRank",
        "CodeSignal",
        "Codility",
        "Coderbyte",
        "Karat",
        "HackerEarth",
        "DevSkiller",
        "iMocha",
        "Mettl",
    }:
        return "coding"
    if provider in {"HireVue", "VidCruiter", "Vieple", "Spark Hire"}:
        return "video"
    if provider in {"Arctic Shores", "Pymetrics"}:
        return "game"
    if "excel" in low or "spreadsheet" in low:
        return "excel"
    if "video interview" in low or "one-way video" in low or "on-demand interview" in low:
        return "video"
    if "game-based" in low or "game based" in low:
        return "game"
    if provider in {
        "SHL",
        "Cappfinity",
        "Criteria/Revelian",
        "Sova",
        "Korn Ferry",
        "Talogy/PSI",
        "Aon/cut-e",
        "Saville",
        "Test Partnership",
        "Thomas International",
    }:
        if any(w in low for w in ("numerical", "verbal", "abstract", "logical", "cognitive", "aptitude", "ccat")):
            return "cognitive"
        if any(w in low for w in ("psychometric", "behavioural", "behavioral", "strengths")):
            return "psychometric"
        return "psychometric"
    if provider in {"TestGorilla", "Vervoe"}:
        return "skills"
    return "unknown"


def _analyze_inbound_message(
    raw_email_bytes: bytes,
    *,
    now: datetime | None = None,
    source_bytes_for_hash: bytes | None = None,
) -> dict[str, Any]:
    if isinstance(raw_email_bytes, str):
        raw_bytes = raw_email_bytes.encode("utf-8", errors="replace")
    else:
        raw_bytes = bytes(raw_email_bytes or b"")
    try:
        msg = email.message_from_bytes(raw_bytes[: _MAX_MESSAGE_BYTES], policy=policy.default)
    except Exception:
        msg = email.message_from_bytes(raw_bytes[: _MAX_MESSAGE_BYTES])

    subject = _clean_body_text(str(msg.get("Subject") or "")).replace("\n", " ").strip()
    sender_header = str(msg.get("From") or "")
    sender_display, sender_addr = parseaddr(sender_header)
    sender_addr = (sender_addr or "").strip().lower()
    sender_local = sender_addr.split("@", 1)[0] if "@" in sender_addr else ""
    sender_domain = sender_addr.rsplit("@", 1)[-1] if "@" in sender_addr else ""
    reply_to = parseaddr(str(msg.get("Reply-To") or ""))[1].lower()

    auth = build_sender_auth_result(msg, sender_domain)
    if auth["auth_unknown"]:
        logger.warning("outcome email auth_unknown sender=%s subject=%s", sender_addr, subject)
    if auth["auth_unverified"]:
        logger.warning(
            "outcome email auth_unverified sender=%s failure=%s subject=%s",
            sender_addr,
            auth.get("auth_failure"),
            subject,
        )

    plain_body, html_body = _extract_raw_bodies(msg)
    body_text = _extract_body_text(plain_body, html_body)
    body_for_classification = _strip_quoted_history(body_text)
    full_text = f"{subject}\n{body_for_classification}".strip()

    links = _extract_links(plain_body, html_body)

    # Parse Date header; fall back to now.
    email_dt = None
    date_header = msg.get("Date")
    if date_header:
        try:
            from jobsearch.ingest.base import parse_datetime

            email_dt = parse_datetime(str(date_header))
        except Exception:
            email_dt = None
    if email_dt is None:
        email_dt = _coerce_now(now)
    else:
        email_dt = email_dt.astimezone(timezone.utc)
    _coerce_now(now or email_dt)

    message_id_raw = str(msg.get("Message-ID") or "").strip()
    in_reply_to = str(msg.get("In-Reply-To") or "").strip()
    references = str(msg.get("References") or "").strip()
    recipient_headers: list[str] = []
    for hdr in ("To", "Cc", "Delivered-To", "X-Original-To", "X-Forwarded-To", "Envelope-To", "X-Google-Original-To"):
        try:
            for value in msg.get_all(hdr) or []:
                if value:
                    recipient_headers.append(str(value))
        except Exception:
            pass

    # Determine provider from sender domain / text / links.
    provider = (
        _provider_from_domain(sender_domain)
        or _provider_from_links(links)
        or _provider_from_text(full_text)
    )

    # Conditional filtering for positive actionable cues.  Keep the subject as
    # definite context and split body paragraphs/sentences on newlines too.
    definite_body = _split_definite_sentences(body_for_classification)
    definite_text = f"{subject}\n{definite_body}".strip() if subject else definite_body

    company, company_source = _extract_company(
        subject, body_for_classification, sender_display, sender_local, sender_domain
    )
    role = _extract_role(subject, body_for_classification, company)

    assessment_url, scheduling_url, job_url = _assess_links(links, provider)
    if assessment_url is None and provider:
        # If provider link is present but only in raw links.
        for _link in links:
            try:
                _host = (urlparse(str(_link or "")).hostname or "").lower().rstrip(".")
            except Exception:
                _host = ""
            if _host and any(
                _domain_matches(_host, d)
                for vendor_name, domains in _OA_VENDOR_DOMAINS
                if vendor_name == provider
                for d in domains
            ):
                assessment_url = _link
                break
    if assessment_url is None and scheduling_url:
        assessment_url = None

    # Deadline extraction uses full text (subject + body).
    deadline = extract_deadline(
        full_text,
        email_dt=email_dt,
        now=now,
        require_cue=True,
    )

    confirmation_ids = _extract_confirmation_ids(full_text)

    # --- Decision flags ----------------------------------------------------
    is_human = _is_human_message(msg, sender_local, sender_domain)
    list_unsubscribe = bool(msg.get("List-Unsubscribe"))
    precedence = str(msg.get("Precedence") or "").strip().lower()
    marketing = bool(
        list_unsubscribe
        or precedence in ("bulk", "list", "junk")
        or re.search(
            r"(?i)\b(?:newsletter|webinar|ebook|whitepaper|special offer|promo\s+code)\b",
            full_text,
        )
    )

    recruiting_content = bool(
        re.search(
            r"(?i)\b(?:newsletter|webinar|ebook|whitepaper|how\s+to\s+negotiate|"
            r"tips\s+for|career\s+advice|salary\s+guide)\b",
            full_text,
        )
    )
    security_match = bool(_SECURITY_RE.search(full_text))
    security_code_match = bool(_SECURITY_CODE_RE.search(full_text))
    offer_match = bool(_OFFER_RE.search(definite_text))
    if offer_match and _MARKETING_OFFER_RE.search(definite_text) and not _JOB_CONTEXT_RE.search(definite_text):
        offer_match = False
    if offer_match and recruiting_content and not re.search(
        r"(?i)\b(?:your|you)\b", definite_text
    ):
        offer_match = False
    rejection_match = bool(_REJECTION_RE.search(definite_text))
    if rejection_match and recruiting_content and not re.search(
        r"(?i)\b(?:your\s+application|your\s+interest|thank\s+you\s+for\s+applying|application\s+(?:for|to))\b",
        definite_text,
    ):
        rejection_match = False
    assessment_completed = _is_assessment_completed_text(full_text)
    confirmation_match = bool(_CONFIRMATION_RE.search(full_text))
    incomplete_match = bool(_INCOMPLETE_RE.search(full_text))

    # --- Assessment detection ---------------------------------------------
    sender_is_vendor = _provider_from_domain(sender_domain) is not None
    link_vendor = _provider_from_links(links) is not None
    if provider is None:
        provider = _provider_from_domain(sender_domain) or _provider_from_links(links) or _provider_from_text(full_text)
    has_provider_link = bool(assessment_url and provider)
    oa_cue = bool(_OA_CUE_RE.search(definite_text))
    oa_action = bool(_OA_ACTION_RE.search(definite_text))
    schedule_cues = bool(
        re.search(r"(?i)\b(?:schedule|book|select|choose|pick)\s+(?:a\s+)?(?:time|slot|interview|call)\b|\bcalendly\b", definite_text)
    )
    hirevue_live_scheduling = bool(
        provider == "HireVue"
        and (scheduling_url or schedule_cues)
        and not deadline["deadline_at"]
        and not re.search(r"(?i)\b(?:one[- ]way|on[- ]demand|start\s+test|complete\s+the)\b", definite_text)
    )
    assessment_actionable = False
    if not marketing and not hirevue_live_scheduling:
        if sender_is_vendor or link_vendor:
            if oa_cue or oa_action or has_provider_link:
                assessment_actionable = True
        elif oa_cue and (
            oa_action
            or has_provider_link
            or bool(deadline["deadline_at"])
            or provider is not None
        ):
            assessment_actionable = True
        elif oa_action and provider is not None:
            assessment_actionable = True
        # A real invitation with explicit provider and action but no cue keyword
        # (e.g. "Please complete the assessment") is still handled above via
        # oa_cue containing "assessment".
    if assessment_completed:
        assessment_actionable = False

    # --- Interview detection ----------------------------------------------
    subject_interview = bool(_INTERVIEW_SUBJECT_RE.search(subject))
    text_interview = bool(_INTERVIEW_TEXT_RE.search(definite_text))
    scheduling_sender = any(_is_scheduling_host(d) for d in [sender_domain])
    scheduling_context = bool(
        scheduling_url
        and re.search(
            r"(?i)\b(?:interview|phone\s+screen|call|chat|meet|speak|schedule|book|time\s+slot)\b",
            definite_text,
        )
    )
    interview_match = bool(
        subject_interview
        or text_interview
        or scheduling_context
        or (scheduling_sender and re.search(r"(?i)\b(?:interview|screen|call|schedule)\b", definite_text))
    )
    # Never treat a conditional-only sentence as an invite.
    if interview_match and not (
        subject_interview or text_interview or scheduling_context or scheduling_sender
    ):
        interview_match = False

    # --- Recruiter/human detection ----------------------------------------
    has_thread_header = bool(in_reply_to or references)
    student_aid = bool(_STUDENT_AID_RE.search(full_text)) and not bool(
        re.search(r"(?i)\b(?:job|role|position|interview|hiring|candidate|resume|cv)\b", full_text)
    )
    recruiting_context = bool(_JOB_CONTEXT_RE.search(full_text)) and not student_aid
    conditional_only_interview = bool(_CONDITIONAL_INTERVIEW_RE.search(full_text)) and not (
        subject_interview or text_interview or scheduling_context
    )

    # --- Final decision order ---------------------------------------------
    classification = "other"
    subtype: str | None = None
    confidence = 0.6
    confirmation_signal = bool(confirmation_match and not incomplete_match)
    is_reminder = bool(
        re.search(r"(?i)\breminder\b|\bexpires?\s+in\b|\bstill\s+waiting\b", full_text)
    )

    if security_match and not (
        offer_match
        or assessment_actionable
        or (interview_match and (subject_interview or text_interview or scheduling_context))
    ):
        classification = "other"
        subject_security_code = bool(
            re.search(
                r"(?i)verification\s+code|one[- ]time\s+(?:pass)?code|security\s+code|passcode|your\s+code\s+is",
                subject,
            )
        )
        subtype = "security_code" if (security_code_match and (subject_security_code or not re.search(r"(?i)\b(?:verify|confirm|activate)\s+your\b", subject))) else "account"
        confidence = 0.95
    elif offer_match:
        classification = "offer"
        confidence = 0.9
    elif rejection_match and not (assessment_actionable or interview_match or offer_match):
        classification = "rejection"
        confidence = 0.92
    elif assessment_completed:
        classification = "other"
        subtype = "assessment_completed"
        confidence = 0.9
    elif assessment_actionable:
        classification = "assessment_urgent"
        confidence = 0.95 if (sender_is_vendor or link_vendor or provider) else 0.85
    elif interview_match:
        classification = "interview_invite"
        confidence = 0.92
    elif incomplete_match and not confirmation_match:
        classification = "other"
        subtype = "incomplete_application"
        confidence = 0.9
    elif incomplete_match:
        classification = "other"
        subtype = "incomplete_application"
        confidence = 0.9
    elif confirmation_match:
        classification = "confirmation"
        confidence = 0.9
    elif student_aid:
        classification = "other"
        subtype = "non_employment"
        confidence = 0.8
    elif is_human and (has_thread_header or (recruiting_context and not conditional_only_interview)):
        classification = "recruiter_reply"
        confidence = 0.75
    else:
        classification = "other"
        subtype = None
        confidence = 0.55

    if classification == "assessment_urgent":
        _assessment_type(provider, definite_text)
        if provider is None:
            provider = "other"
    else:
        _assessment_type(provider, definite_text) if provider else None

    primary_link = assessment_url or scheduling_url or job_url or (links[0] if links else None)
    deadline_updated_value = bool(
        deadline.get("deadline_updated")
        or (is_reminder and deadline.get("deadline_at"))
    )
    if classification == "assessment_urgent" or assessment_completed:
        provider_out = provider or "other"
        assessment_type_out = _assessment_type(provider_out, definite_text)
    else:
        provider_out = None
        assessment_type_out = None

    flags: list[str] = []
    if auth["auth_unverified"]:
        flags.append("auth_unverified")
    if auth["auth_unknown"]:
        flags.append("auth_unknown")
    if subtype:
        flags.append(subtype)
    if confirmation_signal and classification == "assessment_urgent":
        flags.append("confirmation_signal")
    if is_reminder:
        flags.append("is_reminder")

    received_at = _iso(email_dt)
    message_id_raw.strip() or hashlib.sha256(raw_bytes).hexdigest()
    if message_id_raw.strip():
        dedupe_hash = hashlib.sha256(
            ("msgid:" + message_id_raw.strip().strip("<>").lower()).encode("utf-8")
        ).hexdigest()
    else:
        dedupe_hash = hashlib.sha256(raw_bytes).hexdigest()

    # Extract plus-alias application ids.
    alias_ids: list[int] = []
    alias_re = re.compile(r"(?i)(?:^|[+._-])(?:j(?:ob)?|app)(?P<id>\d{1,9})(?=$|[+._@-])")
    for raw_hdr in recipient_headers:
        for m in alias_re.finditer(raw_hdr):
            try:
                aid = int(m.group("id"))
            except ValueError:
                continue
            if aid not in alias_ids:
                alias_ids.append(aid)

    result: dict[str, Any] = {
        "classification": classification,
        "subtype": subtype,
        "confidence": float(confidence),
        "company": company,
        "company_source": company_source,
        "role": role,
        "provider": provider_out,
        "assessment_type": assessment_type_out,
        "deadline_at": deadline.get("deadline_at"),
        "deadline_raw": deadline.get("deadline_raw"),
        "deadline_tz": deadline.get("deadline_tz"),
        "deadline_iana_tz": deadline.get("deadline_iana_tz"),
        "deadline_confidence": deadline.get("deadline_confidence", "none"),
        "deadline_date_only": bool(deadline.get("deadline_date_only")),
        "deadline_updated": deadline_updated_value,
        "links": links,
        "assessment_url": assessment_url,
        "scheduling_url": scheduling_url,
        "job_url": job_url,
        "primary_link": primary_link,
        "link": primary_link,
        "confirmation_ids": confirmation_ids,
        "confirmation_signal": bool(confirmation_signal),
        "also_confirmation": bool(confirmation_signal and classification == "assessment_urgent"),
        "assessment_completed": bool(assessment_completed),
        "is_reminder": is_reminder,
        "incomplete_application": bool(incomplete_match),
        "security_code": bool(security_code_match),
        "account_notice": bool(security_match and not security_code_match),
        "is_human": bool(is_human),
        "marketing": bool(marketing),
        "conditional_only_interview": bool(conditional_only_interview),
        "subject": subject,
        "from_addr": sender_addr,
        "from_display": sender_display,
        "from_domain": sender_domain,
        "reply_to": reply_to,
        "to_addrs": recipient_headers,
        "alias_application_ids": alias_ids,
        "message_id": message_id_raw,
        "in_reply_to": in_reply_to,
        "references": references,
        "received_at": received_at,
        "email_date": received_at,
        "dedupe_hash": dedupe_hash,
        "auth_result": auth["auth_result"],
        "auth_verified": bool(auth["auth_verified"]),
        "auth_unverified": bool(auth["auth_unverified"]),
        "auth_unknown": bool(auth["auth_unknown"]),
        "auth_failure": auth["auth_failure"],
        "auth_flag": "auth_unverified" if auth["auth_unverified"] else None,
        "flags": flags,
        "signals": {
            "confirmation": bool(confirmation_signal),
            "assessment": bool(assessment_actionable),
            "interview": bool(interview_match),
            "rejection": bool(rejection_match),
            "offer": bool(offer_match),
        },
        "raw_size": len(raw_bytes),
    }
    if assessment_completed:
        # Keep provider/company useful for completion matching.
        result["provider"] = provider_out
        result["assessment_type"] = assessment_type_out
    return result


def classify_inbound_email(
    raw_email_bytes: bytes,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Classify a raw inbound email deterministically."""
    return _analyze_inbound_message(raw_email_bytes, now=now)


# ---------------------------------------------------------------------------
# Additive outcome schema
# ---------------------------------------------------------------------------

_OUTCOME_SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS inbound_emails (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      dedupe_hash TEXT NOT NULL UNIQUE,
      message_id TEXT,
      folder TEXT NOT NULL,
      imap_uid INTEGER,
      uidvalidity INTEGER,
      from_addr TEXT NOT NULL,
      from_domain TEXT NOT NULL,
      reply_to TEXT,
      subject TEXT NOT NULL,
      received_at TEXT NOT NULL,
      auth_result TEXT,
      classification TEXT NOT NULL,
      confidence REAL NOT NULL,
      is_human INTEGER NOT NULL DEFAULT 0,
      extracted_json TEXT NOT NULL DEFAULT '{}',
      matched_job_id INTEGER REFERENCES jobs(id),
      matched_application_id INTEGER REFERENCES applications(id),
      match_status TEXT,
      match_confidence REAL,
      processed_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS application_assessments (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      application_id INTEGER REFERENCES applications(id) ON DELETE SET NULL,
      job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
      company TEXT,
      role TEXT,
      provider TEXT,
      assessment_type TEXT,
      source_email_id INTEGER REFERENCES inbound_emails(id),
      link TEXT,
      first_seen_at TEXT NOT NULL,
      deadline_at TEXT,
      deadline_raw TEXT,
      deadline_tz TEXT,
      deadline_confidence TEXT,
      deadline_date_only INTEGER NOT NULL DEFAULT 0,
      deadline_updated INTEGER NOT NULL DEFAULT 0,
      status TEXT NOT NULL DEFAULT 'pending',
      completed_at TEXT,
      reminded_24h_at TEXT,
      reminded_2h_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_inbound_emails_app ON inbound_emails(matched_application_id, processed_at)",
    "CREATE INDEX IF NOT EXISTS idx_assessments_pending ON application_assessments(status, deadline_at)",
]


def ensure_outcome_schema(store: JobStore) -> None:
    """Create additive outcome tables if they do not exist."""
    with store.write_tx() as conn:
        for stmt in _OUTCOME_SCHEMA_STATEMENTS:
            conn.execute(stmt)


# ---------------------------------------------------------------------------
# Matching inbound mail to applications/jobs
# ---------------------------------------------------------------------------

_ACTIVE_APP_STATUSES = {
    "submitted",
    "submitting",
    "outcome_unknown",
    "interview",
    "offer",
    "needs_user",
    "approved",
}

_ROLE_STOPWORDS = {
    "intern",
    "internship",
    "graduate",
    "summer",
    "fall",
    "spring",
    "winter",
    "program",
    "student",
    "undergraduate",
    "full",
    "time",
    "part",
    "remote",
    "hybrid",
    "onsite",
    "role",
    "position",
    "the",
    "and",
    "for",
    "with",
    "team",
    "junior",
    "senior",
}


def _role_tokens(value: str | None) -> set[str]:
    if not value:
        return set()
    norm = normalize_text(value)
    tokens = set()
    for t in norm.split():
        if len(t) >= 3 and t not in _ROLE_STOPWORDS and not re.fullmatch(r"20\d{2}", t):
            tokens.add(t)
    return tokens


def _role_overlap(extracted_role: str | None, candidate_title: str | None) -> float:
    a = _role_tokens(extracted_role)
    b = _role_tokens(candidate_title)
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


_COMPANY_LEGAL_SUFFIXES = {
    "pty",
    "ltd",
    "limited",
    "inc",
    "incorporated",
    "llc",
    "llp",
    "corp",
    "corporation",
    "co",
    "company",
    "plc",
    "gmbh",
    "bhd",
    "sdn",
    "group",
    "holdings",
}


def _company_tokens(value: str | None) -> tuple[str, ...]:
    norm = normalize_text(value or "")
    return tuple(
        tok for tok in norm.split() if tok and tok not in _COMPANY_LEGAL_SUFFIXES
    )


def _company_matches(extracted_company: str | None, candidate_company_norm: str | None) -> bool:
    """Company match on normalized tokens (no substring matching)."""
    if not extracted_company or not candidate_company_norm:
        return False
    a = normalize_text(extracted_company)
    b = normalize_text(candidate_company_norm or "")
    if not a or not b:
        return False
    if a == b:
        return True
    ta = _company_tokens(a)
    tb = _company_tokens(b)
    return bool(ta and tb and ta == tb)


def _normalize_message_id(value: str) -> str:
    return (value or "").strip().strip("<>").strip().lower()


def _iter_message_id_values(obj: Any) -> Iterator[str]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in ("message_id", "message-id", "msgid", "outbound_message_id", "confirmation_id"):
                if isinstance(v, str) and v.strip():
                    yield v.strip()
            yield from _iter_message_id_values(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_message_id_values(item)
    elif isinstance(obj, str):
        for m in re.finditer(r"<[^<>@\s]+@[^<>]+>", obj):
            yield m.group(0)


def _load_outbound_message_ids(store: JobStore) -> dict[str, int]:
    mapping: dict[str, int] = {}
    try:
        with store.read_conn() as conn:
            rows = conn.execute(
                "SELECT id, confirmation_id FROM applications WHERE confirmation_id IS NOT NULL AND confirmation_id != ''"
            ).fetchall()
            for row in rows:
                norm = _normalize_message_id(str(row["confirmation_id"] or ""))
                if norm and "@" in norm:
                    mapping[norm] = int(row["id"])
            events = conn.execute(
                "SELECT application_id, payload_json FROM events WHERE application_id IS NOT NULL AND event_type LIKE 'submission.%'"
            ).fetchall()
            for event in events:
                app_id = int(event["application_id"])
                try:
                    payload = json.loads(event["payload_json"] or "{}")
                except Exception:
                    continue
                for val in _iter_message_id_values(payload):
                    norm = _normalize_message_id(val)
                    if norm and "@" in norm:
                        mapping.setdefault(norm, app_id)
    except Exception:
        return mapping
    return mapping


def _extract_inbound_message_ids(parsed: dict[str, Any]) -> set[str]:
    tokens: set[str] = set()
    for key in ("in_reply_to", "references"):
        raw = str(parsed.get(key) or "")
        if not raw:
            continue
        for m in re.finditer(r"<([^<>]+)>", raw):
            norm = _normalize_message_id(m.group(1))
            if norm and "@" in norm:
                tokens.add(norm)
        for tok in re.split(r"\s+", raw):
            norm = _normalize_message_id(tok.strip().strip(","))
            if norm and "@" in norm:
                tokens.add(norm)
    return tokens


def _load_all_applications(store: JobStore) -> list[dict[str, Any]]:
    with store.read_conn() as conn:
        rows = conn.execute(
            """
            SELECT a.*,
                   j.id AS job_pk,
                   j.company AS job_company,
                   j.company_norm AS job_company_norm,
                   j.title AS job_title,
                   j.title_norm AS job_title_norm,
                   j.ats_vendor AS job_ats_vendor,
                   j.ats_slug AS job_ats_slug,
                   j.ats_job_id AS job_ats_job_id,
                   j.canonical_url AS job_canonical_url,
                   j.apply_url AS job_apply_url,
                   j.location AS job_location
            FROM applications a
            JOIN jobs j ON j.id = a.job_id
            """
        ).fetchall()
        return [dict(r) for r in rows]


def _app_recency_date(app: dict[str, Any]) -> datetime | None:
    for key in ("submitted_at", "created_at", "updated_at"):
        dt = _parse_iso_datetime(app.get(key))
        if dt:
            return dt
    return None


def _build_links_index(store: JobStore) -> dict[int, list[str]]:
    # Prior inbound confirmation IDs for an application.
    mapping: dict[int, list[str]] = {}
    try:
        with store.read_conn() as conn:
            rows = conn.execute(
                "SELECT matched_application_id, extracted_json FROM inbound_emails WHERE matched_application_id IS NOT NULL"
            ).fetchall()
            for row in rows:
                app_id = int(row["matched_application_id"])
                try:
                    payload = json.loads(row["extracted_json"] or "{}")
                except Exception:
                    continue
                for cid in payload.get("confirmation_ids") or []:
                    mapping.setdefault(app_id, []).append(str(cid))
    except Exception:
        pass
    return mapping


def _match_application(
    store: JobStore,
    parsed: dict[str, Any],
    *,
    now_dt: datetime,
) -> dict[str, Any]:
    apps = _load_all_applications(store)
    if not apps:
        return {
            "matched_application_id": None,
            "matched_job_id": None,
            "match_status": "unmatched",
            "match_confidence": 0.0,
            "match_method": None,
            "ambiguous_candidate_ids": [],
            "matched_app": None,
        }
    by_id = {int(a["id"]): a for a in apps}

    # Tier A1: outbound Message-ID / References.
    inbound_ids = _extract_inbound_message_ids(parsed)
    if inbound_ids:
        mapping = _load_outbound_message_ids(store)
        for msg_id in inbound_ids:
            app_id = mapping.get(msg_id)
            if app_id and app_id in by_id:
                app = by_id[app_id]
                return {
                    "matched_application_id": app_id,
                    "matched_job_id": int(app["job_id"]),
                    "match_status": "matched",
                    "match_confidence": 1.0,
                    "match_method": "message_id",
                    "ambiguous_candidate_ids": [],
                    "matched_app": app,
                }

    # Tier A2: Gmail plus-tag alias (+j<id>, +job<id>, +app<id>).
    for aid in parsed.get("alias_application_ids") or []:
        if aid in by_id:
            app = by_id[aid]
            return {
                "matched_application_id": aid,
                "matched_job_id": int(app["job_id"]),
                "match_status": "matched",
                "match_confidence": 1.0,
                "match_method": "gmail_alias",
                "ambiguous_candidate_ids": [],
                "matched_app": app,
            }

    # Tier A3: ATS identity / exact job URL match.
    link_identities: list[tuple[str, str | None, str | None]] = []
    for link in parsed.get("links") or []:
        v, s, j = extract_ats_identity(link)
        if v and j:
            link_identities.append((v.lower(), (s or "").lower() or None, str(j)))
        # Also compare raw URL containment against candidate canonical/apply URL.
    if link_identities:
        for app in apps:
            vendor = (app.get("job_ats_vendor") or "").lower()
            slug = (app.get("job_ats_slug") or "").lower()
            jid = str(app.get("job_ats_job_id") or "")
            if not vendor or not jid:
                continue
            for lv, ls, lj in link_identities:
                if lv == vendor and lj == jid and (not ls or not slug or ls == slug):
                    return {
                        "matched_application_id": int(app["id"]),
                        "matched_job_id": int(app["job_id"]),
                        "match_status": "matched",
                        "match_confidence": 1.0,
                        "match_method": "ats_url",
                        "ambiguous_candidate_ids": [],
                        "matched_app": app,
                    }
    for app in apps:
        for url_key in ("job_canonical_url", "job_apply_url"):
            u = str(app.get(url_key) or "")
            if u and any(u == l or u.rstrip("/") == l.rstrip("/") for l in (parsed.get("links") or [])):
                return {
                    "matched_application_id": int(app["id"]),
                    "matched_job_id": int(app["job_id"]),
                    "match_status": "matched",
                    "match_confidence": 1.0,
                    "match_method": "job_url",
                    "ambiguous_candidate_ids": [],
                    "matched_app": app,
                }

    # Tier A4: confirmation/requisition ID.
    confirmation_ids = {str(c).upper() for c in parsed.get("confirmation_ids") or []}
    if confirmation_ids:
        prior_ids = _build_links_index(store)
        for app_id, ids in prior_ids.items():
            if app_id in by_id and any(i.upper() in confirmation_ids for i in ids):
                app = by_id[app_id]
                return {
                    "matched_application_id": app_id,
                    "matched_job_id": int(app["job_id"]),
                    "match_status": "matched",
                    "match_confidence": 0.95,
                    "match_method": "confirmation_id",
                    "ambiguous_candidate_ids": [],
                    "matched_app": app,
                }
        for app in apps:
            if str(app.get("job_ats_job_id") or "").upper() in confirmation_ids:
                return {
                    "matched_application_id": int(app["id"]),
                    "matched_job_id": int(app["job_id"]),
                    "match_status": "matched",
                    "match_confidence": 0.95,
                    "match_method": "confirmation_id",
                    "ambiguous_candidate_ids": [],
                    "matched_app": app,
                }

    # Tier B/C fuzzy matching over recent active applications.
    extracted_company = parsed.get("company")
    extracted_role = parsed.get("role")
    sender_domain = parsed.get("from_domain") or ""
    sender_display = parsed.get("from_display") or ""
    company_source = parsed.get("company_source")
    link_tenants: set[str] = set()
    for link in parsed.get("links") or []:
        v, s, _j = extract_ats_identity(link)
        if s:
            link_tenants.add(s.lower())
        try:
            host = (urlparse(link).hostname or "").lower()
            if host.endswith("myworkdayjobs.com"):
                link_tenants.add(host.split(".")[0].lower())
        except Exception:
            pass

    scored: list[tuple[float, dict[str, Any], bool]] = []
    cutoff = now_dt - timedelta(days=60)
    for app in apps:
        status = str(app.get("status") or "").lower()
        if status not in _ACTIVE_APP_STATUSES:
            continue
        recency_dt = _app_recency_date(app)
        if recency_dt and recency_dt < cutoff:
            continue
        score = 0.0
        company_match = _company_matches(extracted_company, app.get("job_company_norm"))
        if company_match:
            score += 0.40
            if company_source in ("display", "subject", "body"):
                score += 0.15
        # Sender own-domain match (non-shared only), normalized tokens only.
        if sender_domain and not _is_shared_domain(sender_domain):
            sld = _registrable_domain(sender_domain).split(".")[0]
            if sld and _company_matches(sld, app.get("job_company_norm")):
                score += 0.45
        overlap = _role_overlap(extracted_role, app.get("job_title"))
        if overlap >= 0.6:
            score += 0.25
            if normalize_text(extracted_role) == normalize_text(app.get("job_title")):
                score += 0.10
        # ATS tenant/slug match.
        ats_slug = (app.get("job_ats_slug") or "").lower()
        comp_tokens = (app.get("job_company_norm") or "").replace(" ", "")
        if ats_slug and (
            ats_slug in link_tenants
            or (comp_tokens and ats_slug == comp_tokens)
            or (comp_tokens and ats_slug.endswith(comp_tokens))
        ):
            score += 0.30
        # Display name matches company.
        if sender_display and _company_matches(
            _clean_sender_display(sender_display, "", sender_domain),
            app.get("job_company_norm"),
        ):
            score += 0.25
        # Recency.
        if recency_dt and (now_dt - recency_dt) <= timedelta(days=30):
            score += 0.05
        score = max(0.0, min(1.0, score))
        scored.append((score, app, company_match))

    if not scored:
        return {
            "matched_application_id": None,
            "matched_job_id": None,
            "match_status": "unmatched",
            "match_confidence": 0.0,
            "match_method": None,
            "ambiguous_candidate_ids": [],
            "matched_app": None,
        }

    # Company-exact candidates are prioritised for Tier C uniqueness logic.
    company_exact = [(s, a) for s, a, cm in scored if cm and extracted_company]
    role_contradicted = False
    if extracted_role:
        role_tokens_extracted = _role_tokens(extracted_role)
        if role_tokens_extracted:
            def _has_contradiction(app: dict[str, Any]) -> bool:
                cand_tokens = _role_tokens(app.get("job_title"))
                if not cand_tokens:
                    return False
                return _role_overlap(extracted_role, app.get("job_title")) < 0.25

            contradictions = sum(1 for _s, a in company_exact if _has_contradiction(a))
            role_contradicted = bool(company_exact) and contradictions == len(company_exact)

    if company_exact and len(company_exact) == 1 and not role_contradicted:
        score, app = company_exact[0]
        return {
            "matched_application_id": int(app["id"]),
            "matched_job_id": int(app["job_id"]),
            "match_status": "matched",
            "match_confidence": max(0.0, min(1.0, float(score))),
            "match_method": "company_unique",
            "ambiguous_candidate_ids": [],
            "matched_app": app,
        }

    if company_exact and len(company_exact) > 1:
        scored_company = sorted(
            (
                (_role_overlap(extracted_role, a.get("job_title")), s, a)
                for s, a in company_exact
            ),
            key=lambda x: (x[0], x[1]),
            reverse=True,
        )
        top_overlap, top_score, top_app = scored_company[0]
        second_overlap = scored_company[1][0]
        if top_overlap >= 0.6 and top_overlap - second_overlap >= 0.25:
            return {
                "matched_application_id": int(top_app["id"]),
                "matched_job_id": int(top_app["job_id"]),
                "match_status": "matched",
                "match_confidence": max(0.0, min(1.0, max(float(top_score), 0.88))),
                "match_method": "company_role",
                "ambiguous_candidate_ids": [],
                "matched_app": top_app,
            }
        ambiguous_ids = [int(a["id"]) for _o, _s, a in scored_company[:2]]
        return {
            "matched_application_id": None,
            "matched_job_id": None,
            "match_status": "ambiguous",
            "match_confidence": 0.0,
            "match_method": None,
            "ambiguous_candidate_ids": ambiguous_ids,
            "matched_app": None,
        }

    scored.sort(key=lambda x: x[0], reverse=True)
    best_score, best_app, _ = scored[0]
    second_score = scored[1][0] if len(scored) > 1 else 0.0
    if best_score >= 0.50 and best_score - second_score >= 0.15:
        return {
            "matched_application_id": int(best_app["id"]),
            "matched_job_id": int(best_app["job_id"]),
            "match_status": "matched",
            "match_confidence": max(0.0, min(1.0, float(best_score))),
            "match_method": "scored",
            "ambiguous_candidate_ids": [],
            "matched_app": best_app,
        }
    if best_score >= 0.50 and second_score >= 0.50 and abs(best_score - second_score) < 0.15:
        return {
            "matched_application_id": None,
            "matched_job_id": None,
            "match_status": "ambiguous",
            "match_confidence": 0.0,
            "match_method": None,
            "ambiguous_candidate_ids": [int(scored[0][1]["id"]), int(scored[1][1]["id"])],
            "matched_app": None,
        }
    return {
        "matched_application_id": None,
        "matched_job_id": None,
        "match_status": "unmatched",
        "match_confidence": 0.0,
        "match_method": None,
        "ambiguous_candidate_ids": [],
        "matched_app": None,
    }


# ---------------------------------------------------------------------------
# Outbox message helpers
# ---------------------------------------------------------------------------


def _delivery_channel(cfg: Any) -> str:
    try:
        ch = getattr(cfg, "delivery_channel", None)
        if ch:
            return str(ch)
    except Exception:
        pass
    try:
        pipeline = getattr(cfg, "pipeline", {}) or {}
        return str((pipeline.get("notifications") or {}).get("channel") or "telegram")
    except Exception:
        return "telegram"


def _fmt_deadline_line(parsed: dict[str, Any]) -> str:
    deadline_at = parsed.get("deadline_at")
    if not deadline_at:
        return "Deadline: not stated (deadline_confidence=none)"
    raw = parsed.get("deadline_raw") or ""
    tz = parsed.get("deadline_tz") or ""
    conf = parsed.get("deadline_confidence") or "none"
    suffix = f" ({tz})" if tz else ""
    raw_suffix = f" — raw: {raw}" if raw and raw not in str(deadline_at) else ""
    return f"Deadline: {deadline_at}{suffix}{raw_suffix} (confidence {conf})"


def _company_role_label(parsed: dict[str, Any], matched_app: dict[str, Any] | None) -> tuple[str, str]:
    company = parsed.get("company")
    role = parsed.get("role")
    if matched_app:
        matcher_company = matched_app.get("job_company")
        matcher_role = matched_app.get("job_title")
        if (not company or _valid_company_candidate(company) is None) and matcher_company:
            company = matcher_company
        if not role and matcher_role:
            role = matcher_role
    return (company or "Unknown company", role or "Unknown role")


def _match_line(parsed: dict[str, Any], matched_app: dict[str, Any] | None) -> str:
    status = parsed.get("match_status") or "unmatched"
    app_id = parsed.get("matched_application_id")
    job_id = parsed.get("matched_job_id")
    if parser_ok := (matched_app is not None and app_id is not None):
        _ = parser_ok
        return f"Match: Application #{app_id} / Job #{job_id} (matched, confidence {parsed.get('match_confidence', 0):.2f})"
    if status == "ambiguous":
        ids = parsed.get("ambiguous_candidate_ids") or []
        return f"Match: ambiguous candidates {ids} — review manually"
    return "Match: unmatched"


def _enqueue_alert(
    cfg: Any,
    store: JobStore,
    *,
    dedupe_key: str,
    severity: str,
    title: str,
    body: str,
    job_id: int | None,
    application_id: int | None,
) -> int | None:
    try:
        return store.enqueue_outbox(
            dedupe_key=dedupe_key,
            channel=_delivery_channel(cfg),
            severity=severity,
            title=title,
            body=body,
            job_id=job_id,
            application_id=application_id,
        )
    except Exception as exc:
        logger.warning("failed to enqueue outbox %s: %s", dedupe_key, exc)
        return None


# ---------------------------------------------------------------------------
# Assessment persistence / reminders
# ---------------------------------------------------------------------------


def _find_pending_assessment(
    conn: Any,
    parsed: dict[str, Any],
) -> dict[str, Any] | None:
    app_id = parsed.get("matched_application_id")
    provider = parsed.get("provider")
    company = parsed.get("company")
    row = None
    if app_id is not None:
        if provider:
            row = conn.execute(
                "SELECT * FROM application_assessments WHERE status='pending' AND application_id=? AND LOWER(COALESCE(provider,''))=LOWER(?) ORDER BY id DESC LIMIT 1",
                (app_id, provider),
            ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM application_assessments WHERE status='pending' AND application_id=? ORDER BY id DESC LIMIT 1",
                (app_id,),
            ).fetchone()
        if row is not None:
            return dict(row)
    if company:
        if provider:
            row = conn.execute(
                "SELECT * FROM application_assessments WHERE status='pending' AND application_id IS NULL AND LOWER(COALESCE(company,''))=LOWER(?) AND LOWER(COALESCE(provider,''))=LOWER(?) ORDER BY id DESC LIMIT 1",
                (company, provider),
            ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM application_assessments WHERE status='pending' AND application_id IS NULL AND LOWER(COALESCE(company,''))=LOWER(?) ORDER BY id DESC LIMIT 1",
                (company,),
            ).fetchone()
        if row is not None:
            return dict(row)
    if provider:
        row = conn.execute(
            "SELECT * FROM application_assessments WHERE status='pending' AND LOWER(COALESCE(provider,''))=LOWER(?) ORDER BY id DESC LIMIT 4",
            (provider,),
        ).fetchall()
        if len(row) == 1:
            return dict(row[0])
    return None


def _find_completion_assessments(
    conn: Any,
    parsed: dict[str, Any],
) -> list[dict[str, Any]]:
    app_id = parsed.get("matched_application_id")
    provider = parsed.get("provider")
    company = parsed.get("company")
    rows: list[Any] = []
    if app_id is not None:
        if provider:
            rows = conn.execute(
                "SELECT * FROM application_assessments WHERE status='pending' AND application_id=? AND LOWER(COALESCE(provider,''))=LOWER(?)",
                (app_id, provider),
            ).fetchall()
        if not rows:
            rows = conn.execute(
                "SELECT * FROM application_assessments WHERE status='pending' AND application_id=?",
                (app_id,),
            ).fetchall()
    if not rows and company:
        rows = conn.execute(
            "SELECT * FROM application_assessments WHERE status='pending' AND LOWER(COALESCE(company,''))=LOWER(?)",
            (company,),
        ).fetchall()
        if provider and len(rows) > 1:
            rows = [
                r
                for r in rows
                if str(r["provider"] or "").lower() == str(provider).lower()
            ]
    if not rows and provider:
        rows = conn.execute(
            "SELECT * FROM application_assessments WHERE status='pending' AND LOWER(COALESCE(provider,''))=LOWER(?)",
            (provider,),
        ).fetchall()
        if len(rows) > 1:
            return []
    return [dict(r) for r in rows]


def _provider_slug(provider: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (provider or "assessment").lower()) or "assessment"


def _handle_assessment(
    cfg: Any,
    store: JobStore,
    parsed: dict[str, Any],
    *,
    inbound_id: int | None,
    matched_app: dict[str, Any] | None,
    now_dt: datetime,
    dry_run: bool,
) -> tuple[int, int | None]:
    """Create/update assessment and enqueue P0 alert. Returns (alerts, assessment_id)."""
    if dry_run:
        return 0, None
    if not _auto_update_allowed(parsed):
        logger.warning(
            "assessment handler skipped unverified sender auth_result=%s auth_unverified=%s subject=%s",
            parsed.get("auth_result"),
            parsed.get("auth_unverified"),
            parsed.get("subject"),
        )
        return 0, None
    company, role = _company_role_label(parsed, matched_app)
    provider = parsed.get("provider") or "other"
    assessment_type = parsed.get("assessment_type") or _assessment_type(provider, parsed.get("subject", ""))
    link = parsed.get("assessment_url") or parsed.get("primary_link")
    deadline_at = parsed.get("deadline_at")
    deadline_raw = parsed.get("deadline_raw")
    deadline_tz = parsed.get("deadline_tz")
    deadline_conf = parsed.get("deadline_confidence") or "none"
    deadline_date_only = 1 if parsed.get("deadline_date_only") else 0
    deadline_updated_flag = 1 if parsed.get("deadline_updated") else 0
    received_at = parsed.get("received_at") or _iso(now_dt)
    app_id = parsed.get("matched_application_id")
    job_id = parsed.get("matched_job_id")

    existing = None
    with store.read_conn() as conn:
        existing = _find_pending_assessment(conn, parsed)

    alerts = 0
    assessment_id: int | None = None
    should_alert = True
    is_update = False
    if existing:
        assessment_id = int(existing["id"])
        old_deadline = existing.get("deadline_at")
        old_deadline_dt = _parse_iso_datetime(old_deadline)
        new_deadline_dt = _parse_iso_datetime(deadline_at)
        changed = False
        if deadline_at and old_deadline != deadline_at:
            if new_deadline_dt is None or old_deadline_dt is None or abs((new_deadline_dt - old_deadline_dt).total_seconds()) > 1:
                changed = True
        if changed:
            is_update = True
            with store.write_tx() as conn:
                conn.execute(
                    """
                    UPDATE application_assessments
                    SET deadline_at=?, deadline_raw=?, deadline_tz=?, deadline_confidence=?,
                        deadline_date_only=?, deadline_updated=1, link=COALESCE(?, link),
                        application_id=COALESCE(?, application_id), job_id=COALESCE(?, job_id),
                        company=COALESCE(?, company), role=COALESCE(?, role),
                        source_email_id=COALESCE(?, source_email_id)
                    WHERE id=?
                    """,
                    (
                        deadline_at,
                        deadline_raw,
                        deadline_tz,
                        deadline_conf,
                        deadline_date_only,
                        link,
                        app_id,
                        job_id,
                        company if company != "Unknown company" else None,
                        role if role != "Unknown role" else None,
                        inbound_id,
                        assessment_id,
                    ),
                )
        else:
            should_alert = False
            # Same deadline reminder: do not duplicate initial P0; update email ref.
            with store.write_tx() as conn:
                conn.execute(
                    "UPDATE application_assessments SET source_email_id=COALESCE(?, source_email_id) WHERE id=?",
                    (inbound_id, assessment_id),
                )
    else:
        with store.write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO application_assessments(
                    application_id, job_id, company, role, provider, assessment_type,
                    source_email_id, link, first_seen_at, deadline_at, deadline_raw,
                    deadline_tz, deadline_confidence, deadline_date_only, deadline_updated,
                    status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                """,
                (
                    app_id,
                    job_id,
                    company if company != "Unknown company" else None,
                    role if role != "Unknown role" else None,
                    provider,
                    assessment_type,
                    inbound_id,
                    link,
                    received_at,
                    deadline_at,
                    deadline_raw,
                    deadline_tz,
                    deadline_conf,
                    deadline_date_only,
                    deadline_updated_flag,
                ),
            )
            assessment_id = int(cur.lastrowid)

    if should_alert and assessment_id is not None:
        company_label, role_label = _company_role_label(parsed, matched_app)
        match_status = parsed.get("match_status") or "unmatched"
        app_key = app_id if app_id is not None else hashlib.sha256((company or "unknown").lower().encode()).hexdigest()[:12]
        deadline_key = deadline_at or hashlib.sha256(
            (parsed.get("message_id") or str(inbound_id) or "").encode()
        ).hexdigest()[:16]
        dedupe_key = f"assessment_initial:{app_key}:{_provider_slug(provider)}:{deadline_key}"
        if is_update:
            dedupe_key += ":updated"
        title_prefix = "[P0 URGENT OA]"
        if is_update:
            title = f"{title_prefix} Deadline updated — {company_label} — {role_label}"
        else:
            title = f"{title_prefix} {company_label} — {role_label}"
        prep_pack_path = _maybe_generate_prep_pack(
            cfg, store, parsed, "assessment_urgent", dry_run=dry_run
        )
        body_lines = [
            f"Provider: {provider} ({assessment_type})",
            _fmt_deadline_line(parsed),
        ]
        if link:
            body_lines.append(f"Link: {link}")
        if prep_pack_path:
            body_lines.append(f"Prep pack: {prep_pack_path}")
        body_lines.append(_match_line(parsed, matched_app))
        body_lines.append(f"Email: {parsed.get('subject')} — {parsed.get('from_addr')}")
        if parsed.get("auth_unverified"):
            body_lines.append("Auth: unverified sender (auth_unverified)")
        elif parsed.get("auth_unknown"):
            body_lines.append("Auth: unverified sender (auth_unknown — missing Authentication-Results)")
        if is_update:
            body_lines.append("Note: deadline changed from a previous reminder.")
        outbox_id = _enqueue_alert(
            cfg,
            store,
            dedupe_key=dedupe_key,
            severity="action_required",
            title=title,
            body="\n".join(body_lines),
            job_id=job_id,
            application_id=app_id,
        )
        if outbox_id is not None:
            alerts += 1
        try:
            store.log_event(
                "assessment.invited" if not is_update else "assessment.deadline_updated",
                job_id=job_id,
                application_id=app_id,
                actor="imap_outcomes",
                payload={
                    "assessment_id": assessment_id,
                    "provider": provider,
                    "assessment_type": assessment_type,
                    "deadline_at": deadline_at,
                    "deadline_raw": deadline_raw,
                    "link": link,
                    "match_status": match_status,
                    "subject": parsed.get("subject"),
                },
            )
        except Exception:
            pass
    return alerts, assessment_id


def _handle_assessment_completed(
    store: JobStore,
    parsed: dict[str, Any],
    *,
    now_dt: datetime,
    dry_run: bool,
) -> int:
    if dry_run:
        return 0
    if not _auto_update_allowed(parsed):
        logger.warning(
            "assessment completion handler skipped unverified sender auth_result=%s subject=%s",
            parsed.get("auth_result"),
            parsed.get("subject"),
        )
        return 0
    updated = 0
    with store.read_conn() as conn:
        rows = _find_completion_assessments(conn, parsed)
    completed_at = _iso(now_dt)
    for row in rows:
        changed = False
        with store.write_tx() as conn:
            cur = conn.execute(
                "UPDATE application_assessments SET status='completed', completed_at=? WHERE id=? AND status='pending'",
                (completed_at, int(row["id"])),
            )
            changed = cur.rowcount > 0
        if changed:
            updated += 1
            try:
                store.log_event(
                    "assessment.completed",
                    job_id=row.get("job_id"),
                    application_id=row.get("application_id"),
                    actor="imap_outcomes",
                    payload={
                        "assessment_id": int(row["id"]),
                        "provider": row.get("provider"),
                        "subject": parsed.get("subject"),
                    },
                )
            except Exception:
                pass
    return updated


def emit_due_assessment_reminders(
    cfg: RuntimeConfig | Any,
    store: JobStore,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    skip_assessment_ids: set[int] | None = None,
) -> dict[str, Any]:
    """Send 24h/2h reminders (and expiry notices) for pending assessments."""
    if not dry_run:
        ensure_outcome_schema(store)
    now_dt = _coerce_now(now)
    now_iso = _iso(now_dt)
    skip_ids = {int(x) for x in (skip_assessment_ids or set())}
    summary: dict[str, Any] = {
        "ok": True,
        "checked": 0,
        "enqueued": 0,
        "reminders": 0,
        "24h": 0,
        "2h": 0,
        "expired": 0,
    }
    try:
        with store.read_conn() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM application_assessments WHERE status='pending' ORDER BY id ASC"
                ).fetchall()
            ]
    except Exception:
        return summary

    for row in rows:
        assessment_id = int(row["id"])
        if assessment_id in skip_ids:
            continue
        summary["checked"] += 1
        deadline_dt = _parse_iso_datetime(row.get("deadline_at"))
        if deadline_dt is None:
            continue
        first_seen_dt = _parse_iso_datetime(row.get("first_seen_at")) or now_dt
        company = row.get("company") or "Unknown company"
        role = row.get("role") or "Unknown role"
        provider = row.get("provider") or "assessment"
        link = row.get("link") or ""
        deadline_at_iso = row.get("deadline_at")
        deadline_raw = row.get("deadline_raw") or ""
        job_id = row.get("job_id")
        application_id = row.get("application_id")

        if deadline_dt <= now_dt:
            dedupe_key = f"assessment_reminder:{assessment_id}:expired"
            if dry_run:
                summary["expired"] += 1
                continue
            outbox_id = _enqueue_alert(
                cfg,
                store,
                dedupe_key=dedupe_key,
                severity="action_required",
                title=f"[P0 URGENT OA] Deadline passed — {company} — {role}",
                body=(
                    f"Provider: {provider}\n"
                    f"Deadline passed: {deadline_at_iso} (raw: {deadline_raw})\n"
                    + (f"Link: {link}\n" if link else "")
                    + "Mark completed or contact the recruiter. No further reminders will be sent."
                ),
                job_id=job_id,
                application_id=application_id,
            )
            if outbox_id is None:
                logger.warning(
                    "assessment expiry alert not enqueued (duplicate/failure); retrying next run assessment_id=%s",
                    assessment_id,
                )
                continue
            with store.write_tx() as conn:
                conn.execute(
                    "UPDATE application_assessments SET status='expired' WHERE id=? AND status='pending'",
                    (assessment_id,),
                )
            try:
                store.log_event(
                    "assessment.expired",
                    job_id=job_id,
                    application_id=application_id,
                    actor="imap_outcomes",
                    payload={"assessment_id": assessment_id, "deadline_at": deadline_at_iso},
                )
            except Exception:
                pass
            summary["enqueued"] += 1
            summary["reminders"] += 1
            summary["expired"] += 1
            continue

        threshold_24h = deadline_dt - timedelta(hours=24)
        threshold_2h = deadline_dt - timedelta(hours=2)

        if (
            now_dt >= threshold_24h
            and not row.get("reminded_24h_at")
            and first_seen_dt < threshold_24h
        ):
            if dry_run:
                summary["24h"] += 1
            else:
                outbox_id = _enqueue_alert(
                    cfg,
                    store,
                    dedupe_key=f"assessment_reminder:{assessment_id}:24h",
                    severity="action_required",
                    title=f"[P0 URGENT OA] 24h reminder — {company} — {role}",
                    body=(
                        f"Provider: {provider}\n"
                        f"Deadline: {deadline_at_iso} (raw: {deadline_raw})\n"
                        + (f"Link: {link}\n" if link else "")
                        + "Due within ~24 hours."
                    ),
                    job_id=job_id,
                    application_id=application_id,
                )
                if outbox_id is None:
                    logger.warning(
                        "24h reminder not enqueued (duplicate/failure); retrying next run assessment_id=%s",
                        assessment_id,
                    )
                else:
                    with store.write_tx() as conn:
                        conn.execute(
                            "UPDATE application_assessments SET reminded_24h_at=? WHERE id=?",
                            (now_iso, assessment_id),
                        )
                    summary["enqueued"] += 1
                    summary["reminders"] += 1
                    summary["24h"] += 1
                    try:
                        store.log_event(
                            "assessment.reminder_sent",
                            job_id=job_id,
                            application_id=application_id,
                            actor="imap_outcomes",
                            payload={"assessment_id": assessment_id, "window": "24h"},
                        )
                    except Exception:
                        pass

        if (
            now_dt >= threshold_2h
            and not row.get("reminded_2h_at")
            and first_seen_dt < threshold_2h
        ):
            if dry_run:
                summary["2h"] += 1
            else:
                outbox_id = _enqueue_alert(
                    cfg,
                    store,
                    dedupe_key=f"assessment_reminder:{assessment_id}:2h",
                    severity="action_required",
                    title=f"[P0 URGENT OA] 2h reminder — {company} — {role}",
                    body=(
                        f"Provider: {provider}\n"
                        f"Deadline: {deadline_at_iso} (raw: {deadline_raw})\n"
                        + (f"Link: {link}\n" if link else "")
                        + "Due within ~2 hours."
                    ),
                    job_id=job_id,
                    application_id=application_id,
                )
                if outbox_id is None:
                    logger.warning(
                        "2h reminder not enqueued (duplicate/failure); retrying next run assessment_id=%s",
                        assessment_id,
                    )
                else:
                    with store.write_tx() as conn:
                        conn.execute(
                            "UPDATE application_assessments SET reminded_2h_at=? WHERE id=?",
                            (now_iso, assessment_id),
                        )
                    summary["enqueued"] += 1
                    summary["reminders"] += 1
                    summary["2h"] += 1
                    try:
                        store.log_event(
                            "assessment.reminder_sent",
                            job_id=job_id,
                            application_id=application_id,
                            actor="imap_outcomes",
                            payload={"assessment_id": assessment_id, "window": "2h"},
                        )
                    except Exception:
                        pass
    return summary


# ---------------------------------------------------------------------------
# State mutation policies
# ---------------------------------------------------------------------------


def _allow_unauthenticated_local(cfg: Any) -> bool:
    """Explicit local/test override to allow headerless (auth_unknown) mail.

    Never permits ``dmarc=fail`` / ``auth_unverified`` mail.
    """
    if cfg is None:
        return False
    env_val = os.environ.get("JOBSEARCH_ALLOW_UNAUTHENTICATED_LOCAL", "")
    if str(env_val).strip().lower() in ("1", "true", "yes", "on"):
        return True
    try:
        if bool(getattr(cfg, "allow_unauthenticated_local", False)):
            return True
    except Exception:
        pass
    try:
        pipeline = getattr(cfg, "pipeline", {}) or {}
        if isinstance(pipeline, dict):
            if bool(pipeline.get("allow_unauthenticated_local")):
                return True
            for section in ("outcomes", "email_apply"):
                sec = pipeline.get(section)
                if isinstance(sec, dict) and bool(sec.get("allow_unauthenticated_local")):
                    return True
    except Exception:
        pass
    return False


def _auto_update_allowed(parsed: dict[str, Any]) -> bool:
    if bool(parsed.get("auth_unverified")):
        return False
    if bool(parsed.get("auth_verified")):
        return True
    return bool(parsed.get("allow_unauthenticated_local"))


def _maybe_generate_prep_pack(
    cfg: Any,
    store: JobStore,
    parsed: dict[str, Any],
    kind: str,
    *,
    dry_run: bool,
) -> str | None:
    """Generate a stage prep pack for verified urgent OA / interview mail."""
    if dry_run or not bool(parsed.get("auth_verified")):
        return None
    job_id = parsed.get("matched_job_id")
    if job_id is None:
        return None
    stage = "oa" if kind == "assessment_urgent" else "interview"
    vendor = parsed.get("provider")
    if vendor in (None, "", "other"):
        vendor = None
    deadline_iso = parsed.get("deadline_at")
    try:
        from jobsearch.tailor.prep_pack import generate_prep_pack

        path, _summary = generate_prep_pack(
            int(job_id),
            cfg,
            store,
            stage=stage,
            vendor_override=vendor,
            deadline_iso=deadline_iso,
        )
        return str(path)
    except Exception as exc:
        logger.warning(
            "prep pack generation failed job=%s kind=%s: %s", job_id, kind, exc
        )
        return None


def _close_outcome_unknown_on_confirmation(
    cfg: Any,
    store: JobStore,
    parsed: dict[str, Any],
    matched_app: dict[str, Any] | None,
    *,
    inbound_id: int | None,
    now_dt: datetime,
) -> tuple[bool, int | None]:
    if not matched_app or not _auto_update_allowed(parsed):
        return False, None
    app_id = int(matched_app["id"])
    status = str(matched_app.get("status") or "").lower()
    confidence = float(parsed.get("match_confidence") or 0.0)
    if confidence < 0.85:
        return False, None
    if status not in ("outcome_unknown", "submitting"):
        # Still log the confirmation for already submitted applications.
        if status == "submitted":
            try:
                store.log_event(
                    "application.confirmation_received",
                    job_id=matched_app.get("job_id"),
                    application_id=app_id,
                    actor="imap_outcomes",
                    payload={
                        "subject": parsed.get("subject"),
                        "message_id": parsed.get("message_id"),
                        "confirmation_ids": parsed.get("confirmation_ids") or [],
                        "closed_loop": False,
                    },
                )
            except Exception:
                pass
        return False, None

    received_at = parsed.get("received_at") or _iso(now_dt)
    with store.write_tx() as conn:
        conn.execute(
            """
            UPDATE applications
            SET status='submitted',
                submitted_at=COALESCE(submitted_at, ?),
                needs_user_reason=NULL,
                outcome_status=COALESCE(outcome_status, 'submitted'),
                updated_at=?
            WHERE id=?
            """,
            (received_at, _iso(now_dt), app_id),
        )
    try:
        store.log_event(
            "application.confirmation_received",
            job_id=matched_app.get("job_id"),
            application_id=app_id,
            actor="imap_outcomes",
            payload={
                "subject": parsed.get("subject"),
                "message_id": parsed.get("message_id"),
                "confirmation_ids": parsed.get("confirmation_ids") or [],
                "closed_loop": True,
                "previous_status": status,
            },
        )
    except Exception:
        pass
    company, role = _company_role_label(parsed, matched_app)
    outbox_id = _enqueue_alert(
        cfg,
        store,
        dedupe_key=f"confirmation:{app_id}:{parsed.get('dedupe_hash') or inbound_id}",
        severity="info",
        title=f"Confirmation received — {company} — {role}",
        body=(
            "Confirmation received — closed outcome_unknown loop.\n"
            f"Application #{app_id} / Job #{matched_app.get('job_id')} is now submitted.\n"
            f"Email: {parsed.get('subject')} — {parsed.get('from_addr')}"
        ),
        job_id=matched_app.get("job_id"),
        application_id=app_id,
    )
    return True, outbox_id


def _handle_rejection(
    cfg: Any,
    store: JobStore,
    parsed: dict[str, Any],
    matched_app: dict[str, Any] | None,
    *,
    now_dt: datetime,
    dry_run: bool,
) -> tuple[bool, int | None]:
    if dry_run or not matched_app or not _auto_update_allowed(parsed):
        return False, None
    confidence = float(parsed.get("match_confidence") or 0.0)
    status = str(parsed.get("match_status") or "")
    if status != "matched" or confidence < 0.85:
        return False, None
    current_status = str(matched_app.get("status") or "").lower()
    allowed_statuses = ("submitted", "submitting", "outcome_unknown", "interview")
    if current_status not in allowed_statuses:
        return False, None
    app_id = int(matched_app["id"])
    now_iso = _iso(now_dt)
    with store.write_tx() as conn:
        cur = conn.execute(
            """
            UPDATE applications
            SET status='rejected', outcome_status='rejected', outcome_updated_at=?, updated_at=?
            WHERE id=? AND LOWER(status) IN ('submitted','submitting','outcome_unknown','interview')
            """,
            (now_iso, now_iso, app_id),
        )
        if cur.rowcount == 0:
            return False, None
    try:
        store.log_event(
            "application.outcome_auto_recorded",
            job_id=matched_app.get("job_id"),
            application_id=app_id,
            actor="imap_outcomes",
            payload={
                "outcome": "rejected",
                "classification": "rejection",
                "subject": parsed.get("subject"),
                "message_id": parsed.get("message_id"),
                "company": parsed.get("company"),
            },
        )
    except Exception:
        pass
    company, role = _company_role_label(parsed, matched_app)
    outbox_id = _enqueue_alert(
        cfg,
        store,
        dedupe_key=f"rejection:{app_id}:{parsed.get('dedupe_hash')}",
        severity="info",
        title=f"Rejection — {company} — {role}",
        body=(
            f"Application #{app_id} / Job #{matched_app.get('job_id')} auto-recorded as rejected.\n"
            f"Email: {parsed.get('subject')} — {parsed.get('from_addr')}"
        ),
        job_id=matched_app.get("job_id"),
        application_id=app_id,
    )
    return True, outbox_id


def _handle_interview_invite(
    cfg: Any,
    store: JobStore,
    parsed: dict[str, Any],
    matched_app: dict[str, Any] | None,
    *,
    now_dt: datetime,
    dry_run: bool,
) -> tuple[int, int | None]:
    if not _auto_update_allowed(parsed):
        logger.warning(
            "interview invite handler suppressed unverified sender auth_result=%s subject=%s",
            parsed.get("auth_result"),
            parsed.get("subject"),
        )
        return 0, None
    alerts = 0
    outbox_id = None
    updated_status = False
    if matched_app and not dry_run:
        status = str(matched_app.get("status") or "").lower()
        confidence = float(parsed.get("match_confidence") or 0.0)
        if (
            parsed.get("match_status") == "matched"
            and status in ("submitted", "outcome_unknown", "submitting", "interview", "needs_user")
            and confidence >= 0.80
        ):
            now_iso = _iso(now_dt)
            app_id = int(matched_app["id"])
            with store.write_tx() as conn:
                conn.execute(
                    "UPDATE applications SET status='interview', outcome_status='interview', outcome_updated_at=?, updated_at=? WHERE id=? AND LOWER(status) IN ('submitted','outcome_unknown','submitting','interview','needs_user')",
                    (now_iso, now_iso, app_id),
                )
            updated_status = True
            try:
                store.log_event(
                    "application.outcome_auto_recorded",
                    job_id=matched_app.get("job_id"),
                    application_id=app_id,
                    actor="imap_outcomes",
                    payload={
                        "outcome": "interview",
                        "classification": "interview_invite",
                        "subject": parsed.get("subject"),
                        "message_id": parsed.get("message_id"),
                    },
                )
            except Exception:
                pass
    if dry_run:
        return 0, None
    company, role = _company_role_label(parsed, matched_app)
    app_id = parsed.get("matched_application_id")
    job_id = parsed.get("matched_job_id")
    company_key = app_id if app_id is not None else hashlib.sha256((company or "unknown").lower().encode()).hexdigest()[:12]
    dedupe_key = f"interview_invite:{company_key}:{parsed.get('dedupe_hash')}"
    scheduling_link = parsed.get("scheduling_url") or parsed.get("primary_link")
    prep_pack_path = _maybe_generate_prep_pack(
        cfg, store, parsed, "interview_invite", dry_run=dry_run
    )
    body_lines = [
        f"Company: {company}",
        f"Role: {role}",
        f"Sender: {parsed.get('from_display') or parsed.get('from_addr')} <{parsed.get('from_addr')}>",
    ]
    if scheduling_link:
        body_lines.append(f"Scheduling link: {scheduling_link}")
    if prep_pack_path:
        body_lines.append(f"Prep pack: {prep_pack_path}")
    if parsed.get("links"):
        other_links = [l for l in parsed.get("links") or [] if l != scheduling_link][:3]
        if other_links:
            body_lines.append("Links: " + ", ".join(other_links))
    body_lines.append(_match_line(parsed, matched_app))
    body_lines.append(f"Email: {parsed.get('subject')}")
    if parsed.get("auth_unverified"):
        body_lines.append("Auth: unverified sender (auth_unverified)")
    elif parsed.get("auth_unknown"):
        body_lines.append("Auth: unverified sender (auth_unknown — missing Authentication-Results)")
    body_lines.append("Not auto-replied / never auto-reply.")
    outbox_id = _enqueue_alert(
        cfg,
        store,
        dedupe_key=dedupe_key,
        severity="action_required",
        title=f"[P0 INTERVIEW INVITE] {company} — {role}",
        body="\n".join(body_lines),
        job_id=job_id,
        application_id=app_id,
    )
    if outbox_id is not None:
        alerts += 1
    try:
        store.log_event(
            "inbound.email.interview_invite",
            job_id=job_id,
            application_id=app_id,
            actor="imap_outcomes",
            payload={
                "subject": parsed.get("subject"),
                "scheduling_url": parsed.get("scheduling_url"),
                "match_status": parsed.get("match_status"),
                "status_updated": updated_status,
            },
        )
    except Exception:
        pass
    return alerts, outbox_id


def _handle_offer(
    cfg: Any,
    store: JobStore,
    parsed: dict[str, Any],
    matched_app: dict[str, Any] | None,
    *,
    now_dt: datetime,
    dry_run: bool,
) -> tuple[int, int | None]:
    if dry_run:
        return 0, None
    if not _auto_update_allowed(parsed):
        logger.warning(
            "offer handler suppressed unverified sender auth_result=%s subject=%s",
            parsed.get("auth_result"),
            parsed.get("subject"),
        )
        return 0, None
    if matched_app:
        app_id = int(matched_app["id"])
        confidence = float(parsed.get("match_confidence") or 0.0)
        current_status = str(matched_app.get("status") or "").lower()
        allowed_offer_statuses = (
            "submitted",
            "submitting",
            "outcome_unknown",
            "interview",
            "needs_user",
            "approved",
        )
        if (
            parsed.get("match_status") == "matched"
            and confidence >= 0.85
            and current_status in allowed_offer_statuses
        ):
            now_iso = _iso(now_dt)
            with store.write_tx() as conn:
                cur = conn.execute(
                    "UPDATE applications SET status='offer', outcome_status='offer', outcome_updated_at=?, updated_at=? WHERE id=? AND LOWER(status) IN ('submitted','submitting','outcome_unknown','interview','needs_user','approved')",
                    (now_iso, now_iso, app_id),
                )
            if cur.rowcount > 0:
                try:
                    store.log_event(
                        "application.outcome_auto_recorded",
                        job_id=matched_app.get("job_id"),
                        application_id=app_id,
                        actor="imap_outcomes",
                        payload={
                            "outcome": "offer",
                            "classification": "offer",
                            "subject": parsed.get("subject"),
                            "message_id": parsed.get("message_id"),
                        },
                    )
                except Exception:
                    pass
    company, role = _company_role_label(parsed, matched_app)
    app_id = parsed.get("matched_application_id")
    job_id = parsed.get("matched_job_id")
    company_key = app_id if app_id is not None else hashlib.sha256((company or "unknown").lower().encode()).hexdigest()[:12]
    dedupe_key = f"offer:{company_key}:{parsed.get('dedupe_hash')}"
    body_lines = [
        f"Company: {company}",
        f"Role: {role}",
        _fmt_deadline_line(parsed),
    ]
    if parsed.get("primary_link"):
        body_lines.append(f"Link: {parsed.get('primary_link')}")
    body_lines.append(_match_line(parsed, matched_app))
    body_lines.append(f"Email: {parsed.get('subject')} — {parsed.get('from_addr')}")
    if parsed.get("auth_unverified"):
        body_lines.append("Auth: unverified sender (auth_unverified)")
    elif parsed.get("auth_unknown"):
        body_lines.append("Auth: unverified sender (auth_unknown — missing Authentication-Results)")
    body_lines.append("Never auto-accepted — review offer manually.")
    outbox_id = _enqueue_alert(
        cfg,
        store,
        dedupe_key=dedupe_key,
        severity="action_required",
        title=f"[P0 OFFER] {company} — {role}",
        body="\n".join(body_lines),
        job_id=job_id,
        application_id=app_id,
    )
    return (1 if outbox_id is not None else 0), outbox_id


def _handle_recruiter_reply(
    cfg: Any,
    store: JobStore,
    parsed: dict[str, Any],
    matched_app: dict[str, Any] | None,
    *,
    dry_run: bool,
) -> tuple[int, int | None]:
    if dry_run:
        return 0, None
    if not _auto_update_allowed(parsed):
        logger.warning(
            "recruiter reply suppressed unverified sender auth_result=%s subject=%s",
            parsed.get("auth_result"),
            parsed.get("subject"),
        )
        return 0, None
    if parsed.get("marketing"):
        return 0, None
    app_id = parsed.get("matched_application_id")
    if app_id is None and not parsed.get("in_reply_to") and not parsed.get("references"):
        # Avoid alerting on unmatched non-job human mail.
        return 0, None
    job_id = parsed.get("matched_job_id")
    company, role = _company_role_label(parsed, matched_app)
    app_key = app_id if app_id is not None else hashlib.sha256(
        (parsed.get("from_domain") or "unknown").lower().encode()
    ).hexdigest()[:12]
    dedupe_key = f"recruiter_reply:{app_key}:{parsed.get('dedupe_hash')}"
    snippet = (parsed.get("subject") or "")[:300]
    body_lines = [
        f"Sender: {parsed.get('from_display') or parsed.get('from_addr')} <{parsed.get('from_addr')}>",
        f"Subject: {parsed.get('subject')}",
        f"Company: {company}",
        f"Role: {role}",
        f"Snippet: {snippet}",
        _match_line(parsed, matched_app),
        "Not auto-replied — review and respond manually.",
    ]
    outbox_id = _enqueue_alert(
        cfg,
        store,
        dedupe_key=dedupe_key,
        severity="action_required",
        title=f"Recruiter reply — {company} — {role}",
        body="\n".join(body_lines),
        job_id=job_id,
        application_id=app_id,
    )
    return (1 if outbox_id is not None else 0), outbox_id


# ---------------------------------------------------------------------------
# IMAP message fetching for outcomes
# ---------------------------------------------------------------------------


def _load_outcome_imap_config(cfg: Any) -> dict[str, Any]:
    pipeline = getattr(cfg, "pipeline", {}) or {}
    email_cfg = pipeline.get("email_apply", {}) if isinstance(pipeline, dict) else {}
    outcomes_cfg = pipeline.get("outcomes", {}) if isinstance(pipeline, dict) else {}
    if not isinstance(email_cfg, dict):
        email_cfg = {}
    if not isinstance(outcomes_cfg, dict):
        outcomes_cfg = {}
    host_env = str(email_cfg.get("imap_host_env") or "JOBSEARCH_IMAP_HOST")
    port_env = str(email_cfg.get("imap_port_env") or "JOBSEARCH_IMAP_PORT")
    user_env = str(email_cfg.get("imap_user_env") or "JOBSEARCH_IMAP_USER")
    pass_env = str(email_cfg.get("imap_pass_env") or "JOBSEARCH_IMAP_PASS")
    folder = (
        os.environ.get("JOBSEARCH_OUTCOME_FOLDER")
        or email_cfg.get("outcome_folder")
        or outcomes_cfg.get("folder")
        or os.environ.get("JOBSEARCH_IMAP_FOLDER")
        or "INBOX"
    )
    return {
        "host": os.environ.get(host_env, "").strip(),
        "port": int(os.environ.get(port_env, "993") or "993"),
        "user": os.environ.get(user_env, "").strip(),
        "password": os.environ.get(pass_env, ""),
        "folder": str(folder),
    }


def _connect_imap(imap_cfg: dict[str, Any], pipeline: dict[str, Any] | None = None) -> imaplib.IMAP4:
    port = int(imap_cfg.get("port") or 993)
    use_plain = port == 143 and not bool((pipeline or {}).get("email_apply", {}).get("ssl", False))
    if use_plain:
        conn = imaplib.IMAP4(imap_cfg["host"], port)
    else:
        conn = imaplib.IMAP4_SSL(imap_cfg["host"], port)
    conn.login(imap_cfg["user"], imap_cfg["password"])
    return conn


# ---------------------------------------------------------------------------
# Main watcher entrypoint
# ---------------------------------------------------------------------------


def _store_inbound_email(
    store: JobStore,
    parsed: dict[str, Any],
    *,
    folder: str,
    imap_uid: int | None,
    uidvalidity: int | None,
    now_iso: str,
) -> int | None:
    extracted = {
        "subtype": parsed.get("subtype"),
        "company": parsed.get("company"),
        "role": parsed.get("role"),
        "provider": parsed.get("provider"),
        "assessment_type": parsed.get("assessment_type"),
        "deadline_at": parsed.get("deadline_at"),
        "deadline_raw": parsed.get("deadline_raw"),
        "deadline_tz": parsed.get("deadline_tz"),
        "deadline_confidence": parsed.get("deadline_confidence"),
        "deadline_date_only": parsed.get("deadline_date_only"),
        "deadline_updated": parsed.get("deadline_updated"),
        "links": parsed.get("links") or [],
        "assessment_url": parsed.get("assessment_url"),
        "scheduling_url": parsed.get("scheduling_url"),
        "job_url": parsed.get("job_url"),
        "primary_link": parsed.get("primary_link"),
        "confirmation_ids": parsed.get("confirmation_ids") or [],
        "confirmation_signal": parsed.get("confirmation_signal"),
        "assessment_completed": parsed.get("assessment_completed"),
        "is_reminder": parsed.get("is_reminder"),
        "auth_unverified": parsed.get("auth_unverified"),
        "auth_unknown": parsed.get("auth_unknown"),
        "auth_verified": parsed.get("auth_verified"),
        "auth_failure": parsed.get("auth_failure"),
        "auth_flag": parsed.get("auth_flag"),
        "flags": parsed.get("flags") or [],
        "match_method": parsed.get("match_method"),
        "match_status": parsed.get("match_status"),
        "ambiguous_candidate_ids": parsed.get("ambiguous_candidate_ids") or [],
        "from_display": parsed.get("from_display"),
        "alias_application_ids": parsed.get("alias_application_ids") or [],
    }
    extracted_json = json.dumps(extracted, ensure_ascii=False, sort_keys=True, default=str)
    # Insert as unprocessed (processed_at='') so a crash between storage and
    # handler/outbox side effects retries instead of being skipped forever.
    with store.write_tx() as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO inbound_emails(
                dedupe_hash, message_id, folder, imap_uid, uidvalidity,
                from_addr, from_domain, reply_to, subject, received_at,
                auth_result, classification, confidence, is_human,
                extracted_json, matched_job_id, matched_application_id,
                match_status, match_confidence, processed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')
            """,
            (
                parsed.get("dedupe_hash"),
                parsed.get("message_id"),
                folder,
                imap_uid,
                uidvalidity,
                parsed.get("from_addr") or "",
                parsed.get("from_domain") or "",
                parsed.get("reply_to") or None,
                parsed.get("subject") or "",
                parsed.get("received_at") or now_iso,
                parsed.get("auth_result") or "unverified",
                parsed.get("classification") or "other",
                float(parsed.get("confidence") or 0.0),
                1 if parsed.get("is_human") else 0,
                extracted_json,
                parsed.get("matched_job_id"),
                parsed.get("matched_application_id"),
                parsed.get("match_status"),
                parsed.get("match_confidence"),
            ),
        )
        if cur.rowcount and cur.lastrowid:
            return int(cur.lastrowid)
        row = conn.execute(
            "SELECT id FROM inbound_emails WHERE dedupe_hash=?",
            (parsed.get("dedupe_hash"),),
        ).fetchone()
        if not row:
            raise RuntimeError("failed to persist inbound email row")
        # Retry of an unprocessed row: refresh matched/classification fields.
        conn.execute(
            """
            UPDATE inbound_emails
            SET message_id=?, folder=?, imap_uid=?, uidvalidity=?, from_addr=?, from_domain=?,
                reply_to=?, subject=?, received_at=?, auth_result=?, classification=?,
                confidence=?, is_human=?, extracted_json=?, matched_job_id=?,
                matched_application_id=?, match_status=?, match_confidence=?
            WHERE id=? AND (processed_at IS NULL OR processed_at='')
            """,
            (
                parsed.get("message_id"),
                folder,
                imap_uid,
                uidvalidity,
                parsed.get("from_addr") or "",
                parsed.get("from_domain") or "",
                parsed.get("reply_to") or None,
                parsed.get("subject") or "",
                parsed.get("received_at") or now_iso,
                parsed.get("auth_result") or "unverified",
                parsed.get("classification") or "other",
                float(parsed.get("confidence") or 0.0),
                1 if parsed.get("is_human") else 0,
                extracted_json,
                parsed.get("matched_job_id"),
                parsed.get("matched_application_id"),
                parsed.get("match_status"),
                parsed.get("match_confidence"),
                int(row["id"]),
            ),
        )
        return int(row["id"])


def _find_inbound_email_state(
    store: JobStore, dedupe_hash: str
) -> tuple[int | None, bool]:
    """Return (id, already_processed) for an inbound email dedupe hash."""
    if not dedupe_hash:
        return None, False
    try:
        with store.read_conn() as conn:
            row = conn.execute(
                "SELECT id, processed_at FROM inbound_emails WHERE dedupe_hash=?",
                (dedupe_hash,),
            ).fetchone()
    except Exception:
        return None, False
    if row is None:
        return None, False
    return int(row["id"]), bool(str(row["processed_at"] or "").strip())


def _mark_inbound_processed(
    store: JobStore, inbound_id: int | None, parsed: dict[str, Any], now_iso: str
) -> None:
    if inbound_id is None:
        return
    with store.write_tx() as conn:
        conn.execute(
            """
            UPDATE inbound_emails
            SET processed_at=?, matched_job_id=?, matched_application_id=?,
                match_status=?, match_confidence=?, classification=?, confidence=?
            WHERE id=?
            """,
            (
                now_iso,
                parsed.get("matched_job_id"),
                parsed.get("matched_application_id"),
                parsed.get("match_status"),
                parsed.get("match_confidence"),
                parsed.get("classification") or "other",
                float(parsed.get("confidence") or 0.0),
                inbound_id,
            ),
        )


def _process_parsed_email(
    cfg: Any,
    store: JobStore,
    parsed: dict[str, Any],
    *,
    folder: str,
    imap_uid: int | None,
    uidvalidity: int | None,
    now_dt: datetime,
    dry_run: bool,
    raw_bytes: bytes | None = None,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "ok": True,
        "classification": parsed.get("classification"),
        "subtype": parsed.get("subtype"),
        "matched_application_id": None,
        "matched_job_id": None,
        "match_status": "unmatched",
        "alerts": 0,
        "outbox_ids": [],
        "auth_unverified": bool(parsed.get("auth_unverified")),
        "dedupe_hash": parsed.get("dedupe_hash"),
    }
    if dry_run:
        return summary

    parsed["allow_unauthenticated_local"] = _allow_unauthenticated_local(cfg)
    dedupe_hash = str(parsed.get("dedupe_hash") or "")
    _existing_id, existing_processed = _find_inbound_email_state(store, dedupe_hash)
    if _existing_id is not None and existing_processed:
        summary["duplicate"] = True
        summary["status"] = "duplicate"
        return summary

    # Match application.
    match = _match_application(store, parsed, now_dt=now_dt)
    parsed["matched_application_id"] = match["matched_application_id"]
    parsed["matched_job_id"] = match["matched_job_id"]
    parsed["match_status"] = match["match_status"]
    parsed["match_confidence"] = match["match_confidence"]
    parsed["match_method"] = match["match_method"]
    parsed["ambiguous_candidate_ids"] = match["ambiguous_candidate_ids"]
    matched_app = match["matched_app"]

    classification = parsed.get("classification") or "other"
    subtype = parsed.get("subtype")
    # A matched human reply with no automated classification is a recruiter reply.
    if (
        classification == "other"
        and subtype not in ("security_code", "account", "incomplete_application", "assessment_completed", "non_employment")
        and parsed.get("is_human")
        and not parsed.get("conditional_only_interview")
        and (
            match["match_method"] in ("message_id", "gmail_alias", "ats_url", "job_url", "confirmation_id")
            or (match["match_status"] == "matched" and match["match_confidence"] >= 0.85)
        )
    ):
        classification = "recruiter_reply"
        parsed["classification"] = classification
        parsed["confidence"] = max(float(parsed.get("confidence") or 0), 0.75)
    # Thread reply matching an outbound Message-ID is always recruiter_reply
    # unless it is a stronger automated classification.
    elif (
        classification == "other"
        and subtype not in ("security_code", "account", "incomplete_application", "assessment_completed", "non_employment")
        and match["match_method"] == "message_id"
    ):
        classification = "recruiter_reply"
        parsed["classification"] = classification
        parsed["confidence"] = max(float(parsed.get("confidence") or 0), 0.7)

    now_iso = _iso(now_dt)
    inbound_id = _store_inbound_email(
        store,
        parsed,
        folder=folder,
        imap_uid=imap_uid,
        uidvalidity=uidvalidity,
        now_iso=now_iso,
    )

    alerts = 0
    outbox_ids: list[int] = []
    assessment_id: int | None = None

    def _record_outbox(oid: int | None) -> None:
        nonlocal alerts
        if oid is not None:
            alerts += 1
            outbox_ids.append(int(oid))

    handlers_allowed = _auto_update_allowed(parsed)
    if not handlers_allowed:
        logger.warning(
            "outcome side effects suppressed: auth_result=%s auth_unverified=%s auth_unknown=%s subject=%s",
            parsed.get("auth_result"),
            parsed.get("auth_unverified"),
            parsed.get("auth_unknown"),
            parsed.get("subject"),
        )
    else:
        if classification == "assessment_urgent":
            a, assessment_id = _handle_assessment(
                cfg,
                store,
                parsed,
                inbound_id=inbound_id,
                matched_app=matched_app,
                now_dt=now_dt,
                dry_run=dry_run,
            )
            alerts += a
            # Also record the confirmation signal / close outcome_unknown loop if present.
            if parsed.get("confirmation_signal"):
                closed, oid = _close_outcome_unknown_on_confirmation(
                    cfg,
                    store,
                    parsed,
                    matched_app,
                    inbound_id=inbound_id,
                    now_dt=now_dt,
                )
                if closed:
                    _record_outbox(oid)
                else:
                    try:
                        store.log_event(
                            "application.confirmation_received",
                            job_id=parsed.get("matched_job_id"),
                            application_id=parsed.get("matched_application_id"),
                            actor="imap_outcomes",
                            payload={"subject": parsed.get("subject"), "signal_only": True},
                        )
                    except Exception:
                        pass
        elif classification == "interview_invite":
            a, oid = _handle_interview_invite(
                cfg, store, parsed, matched_app, now_dt=now_dt, dry_run=dry_run
            )
            alerts += a
            _record_outbox(oid)
        elif classification == "offer":
            a, oid = _handle_offer(
                cfg, store, parsed, matched_app, now_dt=now_dt, dry_run=dry_run
            )
            alerts += a
            _record_outbox(oid)
        elif classification == "confirmation":
            closed, oid = _close_outcome_unknown_on_confirmation(
                cfg, store, parsed, matched_app, inbound_id=inbound_id, now_dt=now_dt
            )
            if closed:
                _record_outbox(oid)
        elif classification == "rejection":
            recorded, oid = _handle_rejection(
                cfg, store, parsed, matched_app, now_dt=now_dt, dry_run=dry_run
            )
            if recorded:
                _record_outbox(oid)
        elif classification == "recruiter_reply":
            a, oid = _handle_recruiter_reply(
                cfg, store, parsed, matched_app, dry_run=dry_run
            )
            alerts += a
            _record_outbox(oid)
        # Completion handling runs whenever the completion signal is present,
        # independent of the primary classification.
        if parsed.get("assessment_completed"):
            _handle_assessment_completed(store, parsed, now_dt=now_dt, dry_run=dry_run)

    try:
        store.log_event(
            "inbound.email.classified",
            job_id=parsed.get("matched_job_id"),
            application_id=parsed.get("matched_application_id"),
            actor="imap_outcomes",
            payload={
                "inbound_email_id": inbound_id,
                "classification": classification,
                "subtype": subtype,
                "match_status": parsed.get("match_status"),
                "match_confidence": parsed.get("match_confidence"),
                "auth_result": parsed.get("auth_result"),
                "auth_verified": parsed.get("auth_verified"),
                "auth_unverified": parsed.get("auth_unverified"),
                "auth_unknown": parsed.get("auth_unknown"),
                "auth_blocked": not handlers_allowed,
                "subject": parsed.get("subject"),
            },
        )
    except Exception:
        pass

    _mark_inbound_processed(store, inbound_id, parsed, now_iso)

    summary.update(
        {
            "classification": classification,
            "subtype": subtype,
            "matched_application_id": parsed.get("matched_application_id"),
            "matched_job_id": parsed.get("matched_job_id"),
            "match_status": parsed.get("match_status"),
            "match_confidence": parsed.get("match_confidence"),
            "inbound_email_id": inbound_id,
            "assessment_id": assessment_id,
            "alerts": alerts,
            "outbox_ids": outbox_ids,
            "auth_verified": bool(parsed.get("auth_verified")),
            "auth_unverified": bool(parsed.get("auth_unverified")),
            "auth_unknown": bool(parsed.get("auth_unknown")),
            "auth_blocked": not handlers_allowed,
            "company": parsed.get("company") or (matched_app or {}).get("job_company"),
            "role": parsed.get("role") or (matched_app or {}).get("job_title"),
            "deadline_at": parsed.get("deadline_at"),
            "status": "processed",
        }
    )
    return summary


def run_outcome_watch(
    cfg: RuntimeConfig,
    store: JobStore,
    *,
    imap_client: Any = None,
    max_messages: int = 50,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Poll the applications inbox read-only and process new outcome/OA mail."""
    summary: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(dry_run),
        "skipped": False,
        "reason": None,
        "processed": 0,
        "new": 0,
        "duplicates": 0,
        "alerts": 0,
        "p0_alerts": 0,
        "classifications": {},
        "results": [],
        "errors": [],
        "reminders": {},
        "folder": None,
        "uidvalidity": None,
        "last_uid": None,
    }

    injected = imap_client
    conn: imaplib.IMAP4 | None = None
    client = injected
    imap_cfg = _load_outcome_imap_config(cfg)
    folder = imap_cfg["folder"]
    if client is None:
        if not imap_cfg["host"] or not imap_cfg["user"] or not imap_cfg["password"]:
            summary["skipped"] = True
            summary["reason"] = "imap_not_configured"
            summary["processed"] = 0
            # Still run reminder pass for already stored assessments.
            if not dry_run:
                try:
                    summary["reminders"] = emit_due_assessment_reminders(cfg, store)
                except Exception as exc:
                    summary["errors"].append(f"reminder_error: {exc}")
            return summary
        try:
            conn = _connect_imap(imap_cfg, getattr(cfg, "pipeline", {}) or {})
            client = conn
        except Exception as exc:
            summary["ok"] = False
            summary["reason"] = f"imap_connect_error: {exc}"
            summary["errors"].append(str(exc))
            return summary

    summary["folder"] = folder
    now_dt = utcnow()
    cursor_key = f"imap_outcomes:cursor:{folder}"
    assessments_this_run: set[int] = set()
    try:
        if not dry_run:
            ensure_outcome_schema(store)
        fetched, cursor = fetch_new_imap_messages(
            client,
            folder,
            store if not dry_run else None,
            cursor_key,
            max_messages=int(max_messages),
            source_id="imap_outcomes",
        )
        summary["uidvalidity"] = cursor.get("uidvalidity")
        summary["last_uid"] = cursor.get("last_uid")
        uidvalidity = cursor.get("uidvalidity")
        persisted_cursor = dict(cursor)
        last_processed = int(cursor.get("last_uid") or 0)
        failed = False
        for uid, raw_bytes in fetched:
            if len(raw_bytes) > _MAX_MESSAGE_BYTES:
                summary["errors"].append(f"uid_{uid}_too_large")
                logger.warning(
                    "outcome message too large uid=%s; keeping cursor at uid=%s",
                    uid,
                    last_processed,
                )
                failed = True
                break
            try:
                parsed = _analyze_inbound_message(raw_bytes, now=now_dt)
            except Exception as exc:
                summary["errors"].append(f"uid_{uid}_parse_error: {exc}")
                logger.warning(
                    "outcome parse failed uid=%s; keeping cursor at uid=%s: %s",
                    uid,
                    last_processed,
                    exc,
                )
                failed = True
                break
            parsed["imap_uid"] = uid
            if dry_run:
                summary["processed"] += 1
                summary["results"].append(
                    {
                        "uid": uid,
                        "classification": parsed.get("classification"),
                        "subtype": parsed.get("subtype"),
                        "company": parsed.get("company"),
                        "role": parsed.get("role"),
                        "deadline_at": parsed.get("deadline_at"),
                        "auth_unverified": parsed.get("auth_unverified"),
                        "dry_run": True,
                    }
                )
                cls = parsed.get("classification") or "other"
                summary["classifications"][cls] = summary["classifications"].get(cls, 0) + 1
                continue
            try:
                result = _process_parsed_email(
                    cfg,
                    store,
                    parsed,
                    folder=folder,
                    imap_uid=uid,
                    uidvalidity=uidvalidity,
                    now_dt=now_dt,
                    dry_run=False,
                    raw_bytes=raw_bytes,
                )
            except Exception as exc:
                summary["errors"].append(f"uid_{uid}_process_error: {exc}")
                logger.warning(
                    "outcome processing failed uid=%s; keeping cursor at uid=%s: %s",
                    uid,
                    last_processed,
                    exc,
                )
                failed = True
                break
            # Successful handling (including already-processed duplicates):
            # advance and persist the UID cursor after each message.
            last_processed = max(last_processed, int(uid))
            persisted_cursor = dict(cursor)
            persisted_cursor["last_uid"] = last_processed
            save_mailbox_cursor(store, cursor_key, persisted_cursor)
            summary["processed"] += 1
            result["uid"] = uid
            summary["results"].append(result)
            if result.get("assessment_id") is not None:
                try:
                    assessments_this_run.add(int(result["assessment_id"]))
                except Exception:
                    pass
            if result.get("duplicate"):
                summary["duplicates"] += 1
                continue
            summary["new"] += 1
            cls = result.get("classification") or "other"
            summary["classifications"][cls] = summary["classifications"].get(cls, 0) + 1
            alerts = int(result.get("alerts") or 0)
            summary["alerts"] += alerts
            if cls in ("assessment_urgent", "interview_invite", "offer") or any(
                oid for oid in result.get("outbox_ids") or []
            ):
                # Count P0 alerts only (OA / interview / offer / reminders).
                if cls in ("assessment_urgent", "interview_invite", "offer"):
                    summary["p0_alerts"] += alerts
        summary["last_uid"] = persisted_cursor.get("last_uid")
        if not dry_run and not failed:
            # Persist base/unchanged cursor on empty polls and record health only
            # after processing finished successfully.
            save_mailbox_cursor(store, cursor_key, persisted_cursor)
            try:
                source = store.get_source("imap_outcomes") if hasattr(store, "get_source") else None
                if source and hasattr(store, "update_source_health"):
                    store.update_source_health(
                        "imap_outcomes", ok=True, cursor=persisted_cursor
                    )
            except Exception:
                pass
        if not dry_run:
            try:
                summary["reminders"] = emit_due_assessment_reminders(
                    cfg, store, skip_assessment_ids=assessments_this_run
                )
                rem_enq = int(summary["reminders"].get("enqueued") or 0)
                summary["alerts"] += rem_enq
                summary["p0_alerts"] += rem_enq
            except Exception as exc:
                summary["errors"].append(f"reminder_error: {exc}")
    except Exception as exc:
        summary["ok"] = False
        summary["errors"].append(str(exc))
        logger.warning("outcome watch failed: %s", exc)
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass
    return summary


__all__ = [
    "classify_inbound_email",
    "run_outcome_watch",
    "emit_due_assessment_reminders",
    "ensure_outcome_schema",
    "extract_deadline",
    "utcnow",
]
