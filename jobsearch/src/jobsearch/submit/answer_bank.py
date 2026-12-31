"""Deterministic mapping of standard application form fields from the profile.

Never guesses legal, clearance, EEO, or unknown open-ended answers: those are
returned in ``unknown_questions`` so the pipeline can pause for human review.
"""

from __future__ import annotations

import re
from typing import Any

from jobsearch.models import CandidateProfile

# Fields that are handled by attachment upload rather than text answers.
_SKIPPED_FIELD_TYPES = {"file", "hidden", "submit", "button", "reset", "image"}

# Sensitive legal / clearance / EEO topics that must always be human-confirmed.
_RESTRICTED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("eeo_gender", re.compile(r"\b(gender|sex|pronouns?)\b")),
    ("eeo_race", re.compile(r"\b(race|racial|ethnicity|ethnic|hispanic|latino)\b")),
    ("eeo_veteran", re.compile(r"\b(veteran|military service)\b")),
    ("eeo_disability", re.compile(r"\b(disabilit(y|ies)|disabled)\b")),
    ("eeo_orientation", re.compile(r"\b(sexual orientation|lgbtq?)\b")),
    ("eeo_demographics", re.compile(r"\b(equal opportunity|eeo|demographic|self[- ]?identification)\b")),
    ("eeo_age", re.compile(r"\b(date of birth|dob|over 18|18 years|under 18|your age)\b")),
    ("eeo_other", re.compile(r"\b(religion|national origin|marital status|pregnan(t|cy)|genetic)\b")),
    ("legal_criminal", re.compile(r"\b(criminal|felony|conviction|arrest|arrested)\b")),
    ("legal_background", re.compile(r"\b(background check|drug test|drug screen|credit check)\b")),
    ("legal_clearance", re.compile(r"\b(security clearance|clearance)\b")),
    ("legal_contract", re.compile(r"\b(non[- ]?compete|lawsuit|litigation|non[- ]?disclosure|nda)\b")),
)

_CANONICAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("first_name", re.compile(r"\b(first|given)[\s_]*name\b|\bfirstname\b|\bfname\b")),
    ("last_name", re.compile(r"\b(last|family|sur)[\s_]*name\b|\blastname\b|\bsurname\b")),
    ("linkedin", re.compile(r"\blinkedin\b")),
    ("github", re.compile(r"\bgithub\b")),
    ("portfolio", re.compile(r"\b(portfolio|personal website|website url|website)\b")),
    ("email", re.compile(r"\be[\s-]?mail\b|\bemail\b")),
    ("phone", re.compile(r"\b(phone|telephone|mobile|contact number|cell)\b")),
    ("sponsorship", re.compile(r"\b(sponsor(ship)?|visa sponsor)\b")),
    (
        "work_authorization",
        re.compile(
            r"\b(work authori[sz]ation|authori[sz]ed to work|right to work|work rights|"
            r"working rights|eligible to work|legally eligible|work permit|employment eligibility)\b"
        ),
    ),
    (
        "notice_period",
        re.compile(
            r"\b(notice period|when can you start|start date|earliest start|"
            r"available to start|availability to start|how soon can you start)\b"
        ),
    ),
    (
        "availability",
        re.compile(
            r"\b(availability|available hours|hours per week|weekly hours|"
            r"hours available|how many hours|full[- ]?time availability)\b"
        ),
    ),
    (
        "salary_expectation",
        re.compile(
            r"\b(salary|salary expectation|expected salary|desired salary|expected pay|"
            r"hourly rate|expected hourly|expected annual|compensation expectation|"
            r"remuneration|day rate|pay expectation|expected rate)\b"
        ),
    ),
    ("willing_to_relocate", re.compile(r"\brelocat(e|ion|ing)\b")),
    ("city", re.compile(r"\bcity\b|\btown\b")),
    (
        "location",
        re.compile(
            r"\b(location|current location|city[/\- ]state|where are you based|based in|"
            r"residence|current city)\b"
        ),
    ),
    ("full_name", re.compile(r"\bfull[\s_]*name\b|\byour name\b|\bapplicant name\b|\bcandidate name\b")),
)


def _normalize(text: Any) -> str:
    value = str(text or "").lower()
    value = re.sub(r"[_\-/\\]+", " ", value)
    value = re.sub(r"[*:?()\[\]{}]+", " ", value)
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def _field_strings(field: dict[str, Any]) -> list[str]:
    strings: list[str] = []
    for key in (
        "name",
        "id",
        "key",
        "label",
        "question",
        "placeholder",
        "aria_label",
        "autocomplete",
    ):
        val = field.get(key)
        if val:
            strings.append(str(val))
    return strings


def _combined_text(field: dict[str, Any]) -> str:
    return " | ".join(_normalize(s) for s in _field_strings(field) if str(s).strip())


def _field_key(field: dict[str, Any]) -> str:
    for key in ("name", "id", "key"):
        val = field.get(key)
        if val is not None and str(val).strip():
            return str(val)
    label = field.get("label") or field.get("placeholder") or field.get("aria_label")
    if label is not None and str(label).strip():
        return str(label)
    return "unnamed_field"


def _field_label(field: dict[str, Any]) -> str:
    for key in ("label", "question", "placeholder", "aria_label"):
        val = field.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return _field_key(field)


def _restricted_reason(combined: str) -> str | None:
    for name, pattern in _RESTRICTED_PATTERNS:
        if pattern.search(combined):
            return name
    return None


def _is_file_like(field: dict[str, Any]) -> bool:
    ftype = str(field.get("type") or "").strip().lower()
    tag = str(field.get("tag") or "").strip().lower()
    name = str(field.get("name") or field.get("id") or "").lower()
    if ftype in _SKIPPED_FIELD_TYPES or tag in {"submit", "button", "input"} and ftype in _SKIPPED_FIELD_TYPES:
        return True
    if ftype == "file" or tag == "file":
        return True
    if "resume" in name and ftype not in {"text", "textarea", "email", "tel", ""}:
        return True
    return False


def _canonical_field(field: dict[str, Any], combined: str) -> str | None:
    """Match a field deterministically to a canonical answer-bank key."""
    normalized_name = _normalize(field.get("name") or field.get("id") or field.get("key") or "")
    ftype = str(field.get("type") or field.get("tag") or "").lower()

    # Exact field-name matches first (avoid accidental substring hits).
    exact_map = {
        "first_name": "first_name",
        "firstname": "first_name",
        "fname": "first_name",
        "last_name": "last_name",
        "lastname": "last_name",
        "lname": "last_name",
        "surname": "last_name",
        "full_name": "full_name",
        "fullname": "full_name",
        "name": "full_name",
        "email": "email",
        "email_address": "email",
        "phone": "phone",
        "phone_number": "phone",
        "mobile": "phone",
        "city": "city",
        "location": "location",
        "linkedin": "linkedin",
        "linkedin_url": "linkedin",
        "github": "github",
        "github_url": "github",
        "portfolio": "portfolio",
        "portfolio_url": "portfolio",
        "website": "portfolio",
        "work_authorization": "work_authorization",
        "work_authorisation": "work_authorization",
        "sponsorship": "sponsorship",
        "notice_period": "notice_period",
        "availability": "availability",
        "salary_expectation": "salary_expectation",
        "salary": "salary_expectation",
        "willing_to_relocate": "willing_to_relocate",
        "relocate": "willing_to_relocate",
    }
    if normalized_name.replace(" ", "_") in exact_map:
        # "name" is only a full name if it truly is a plain name field.
        if normalized_name == "name" and ftype in {"checkbox", "radio", "hidden", "file"}:
            return None
        return exact_map[normalized_name.replace(" ", "_")]

    if ftype == "email":
        return "email"
    if ftype == "tel":
        return "phone"

    # Guard against "company name", "reference name", etc. matching full_name.
    if normalized_name == "name" or "name" in normalized_name:
        if any(b in combined for b in ("company", "employer", "reference", "school", "university")):
            if not re.search(r"\b(full|your|applicant|candidate|first|last|given|family)\b", combined):
                return None

    for canonical, pattern in _CANONICAL_PATTERNS:
        if pattern.search(combined):
            # Avoid hijacking questions about relocating / sponsorship etc.
            if canonical == "location" and re.search(r"\brelocat", combined):
                continue
            if canonical == "city" and "citizenship" in combined:
                continue
            return canonical
    return None


def _split_name(profile: CandidateProfile) -> tuple[str, str]:
    parts = [p for p in str(profile.name or "").strip().split() if p]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])


def _value_for_canonical(key: str, profile: CandidateProfile, combined: str) -> str:
    bank = profile.answer_bank
    if key == "first_name":
        return _split_name(profile)[0]
    if key == "last_name":
        return _split_name(profile)[1]
    if key == "full_name":
        return str(profile.name or "")
    if key == "email":
        return str(profile.email or "")
    if key == "phone":
        return str(profile.phone or "")
    if key == "city":
        return str(profile.city or "")
    if key == "location":
        parts = [str(profile.city or "").strip(), str(profile.state or "").strip()]
        parts = [p for p in parts if p]
        return ", ".join(parts) if parts else str(profile.city or "")
    if key == "linkedin":
        return str(profile.linkedin_url or "")
    if key == "github":
        return str(profile.github_url or "")
    if key == "portfolio":
        return str(profile.portfolio_url or "")
    if key == "work_authorization":
        return str(bank.work_authorization_au)
    if key == "sponsorship":
        return "Yes" if bank.requires_sponsorship else "No"
    if key == "notice_period":
        return str(bank.notice_period)
    if key == "availability":
        return str(bank.availability_hours_per_week)
    if key == "willing_to_relocate":
        return "Yes" if bank.willing_to_relocate else "No"
    if key == "salary_expectation":
        hourly = any(token in combined for token in ("hour", "hourly", "per hour", " hr"))
        usd = any(token in combined for token in ("usd", "us$", "dollar"))
        if hourly:
            if usd:
                return f"{bank.expected_hourly_usd_remote} USD/hour"
            return f"{bank.expected_hourly_aud} AUD/hour"
        if usd:
            return f"{bank.expected_salary_aud_fte} USD/year"
        return f"{bank.expected_salary_aud_fte} AUD/year"
    return ""


def _build_custom_lookup(answers: dict[str, Any] | None) -> dict[str, str]:
    lookup: dict[str, str] = {}
    if not answers:
        return lookup
    for raw_key, raw_val in answers.items():
        if raw_val is None:
            continue
        val = str(raw_val)
        if not val.strip():
            continue
        keys = {str(raw_key).strip(), _normalize(raw_key)}
        for k in keys:
            if k:
                lookup[k] = val
    return lookup


def _lookup_custom(field: dict[str, Any], lookup: dict[str, str]) -> str | None:
    if not lookup:
        return None
    candidates: list[str] = []
    for key in ("name", "id", "key"):
        val = field.get(key)
        if val:
            candidates.append(str(val).strip())
            candidates.append(_normalize(val))
    for key in ("label", "placeholder", "aria_label"):
        val = field.get(key)
        if val:
            candidates.append(str(val).strip())
            candidates.append(_normalize(val))
    for cand in candidates:
        if not cand:
            continue
        if cand in lookup:
            return lookup[cand]
        normalized = _normalize(cand)
        if normalized in lookup:
            return lookup[normalized]
    return None


def resolve_form_fields(
    fields: list[dict[str, Any]],
    profile: CandidateProfile,
    tailoring_answers: dict[str, str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Resolve form fields deterministically from the profile.

    Returns ``(answers, unknown_questions)`` where ``answers`` maps each field's
    name/id to the resolved value, and ``unknown_questions`` contains labels of
    fields that must be answered by the human (never guessed).
    """
    answers: dict[str, Any] = {}
    unknown: list[str] = []
    seen_unknown: set[str] = set()

    tailoring_lookup = _build_custom_lookup(tailoring_answers)
    custom_lookup = _build_custom_lookup(profile.answer_bank.custom_answers)

    def add_unknown(field: dict[str, Any]) -> None:
        label = _field_label(field)
        if label and label not in seen_unknown:
            seen_unknown.add(label)
            unknown.append(label)

    for field in fields:
        if not isinstance(field, dict):
            continue
        ftype = str(field.get("type") or field.get("tag") or "").strip().lower()
        tag = str(field.get("tag") or "").strip().lower()
        if ftype in _SKIPPED_FIELD_TYPES or tag in {"submit", "button"}:
            continue
        if _is_file_like(field):
            continue

        combined = _combined_text(field)
        if not combined.strip():
            add_unknown(field)
            continue

        # Never auto-answer legal / clearance / EEO questions.
        if _restricted_reason(combined):
            add_unknown(field)
            continue

        # Explicit human-maintained custom answers / per-job tailoring answers.
        tailored = _lookup_custom(field, tailoring_lookup)
        if tailored is None:
            tailored = _lookup_custom(field, custom_lookup)
        if tailored is not None:
            answers[_field_key(field)] = tailored
            continue

        canonical = _canonical_field(field, combined)
        if canonical:
            value = _value_for_canonical(canonical, profile, combined)
            if value != "":
                answers[_field_key(field)] = value
                continue

        add_unknown(field)

    return answers, unknown


__all__ = ["resolve_form_fields"]
