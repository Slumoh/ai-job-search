"""Deterministic content hashing and fuzzy cross-portal duplicate detection."""

from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher

from jobsearch.canonical import normalize_text

_GENERIC_TITLE_TOKENS = {
    "remote",
    "hybrid",
    "onsite",
    "on",
    "site",
    "wfh",
    "work",
    "from",
    "home",
    "full",
    "time",
    "fulltime",
    "part",
    "parttime",
    "au",
    "australia",
    "anz",
    "apac",
    "global",
    "worldwide",
    "anywhere",
    "f",
    "m",
    "d",
    "x",
    "all",
    "genders",
}


def _normalize_description(text: str) -> str:
    if not text:
        return ""
    s = str(text).lower()
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def content_hash(title: str, company: str, description_text: str) -> str:
    """Stable SHA-256 content hash of normalized title, company and description."""
    title_norm = normalize_text(title)
    company_norm = normalize_text(company)
    desc_norm = _normalize_description(description_text)
    blob = f"{title_norm}\x1f{company_norm}\x1f{desc_norm}".encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _company_match(a_company: str, a_title: str, b_company: str, b_title: str) -> bool:
    ac = normalize_text(a_company)
    bc = normalize_text(b_company)
    if not ac or not bc:
        return False
    if ac == bc:
        return True
    if ac.replace(" ", "") == bc.replace(" ", ""):
        return True
    return SequenceMatcher(None, ac, bc).ratio() >= 0.92


def _title_match(a_title: str, b_title: str) -> bool:
    at = normalize_text(a_title)
    bt = normalize_text(b_title)
    if not at or not bt:
        return False
    if at == bt:
        return True
    a_tokens = at.split()
    b_tokens = bt.split()
    if set(a_tokens) == set(b_tokens):
        return True

    # Ignore generic location/work-mode suffixes ("(Remote)", "Full-time", etc.)
    a_core = [t for t in a_tokens if t not in _GENERIC_TITLE_TOKENS]
    b_core = [t for t in b_tokens if t not in _GENERIC_TITLE_TOKENS]
    if a_core and b_core and (a_core != a_tokens or b_core != b_tokens):
        if a_core == b_core:
            return True

    a_set, b_set = set(a_tokens), set(b_tokens)
    union = a_set | b_set
    jaccard = len(a_set & b_set) / len(union) if union else 0.0
    if jaccard >= 0.85:
        return True

    return SequenceMatcher(None, at, bt).ratio() >= 0.88


def is_fuzzy_duplicate(
    a_company: str,
    a_title: str,
    b_company: str,
    b_title: str,
) -> bool:
    """Return True when two postings look like the same role at the same company."""
    if not _company_match(a_company, a_title, b_company, b_title):
        return False
    return _title_match(a_title, b_title)
