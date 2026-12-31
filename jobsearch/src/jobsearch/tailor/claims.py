"""Evidence-locking verifier for tailored CV/cover-letter plans.

Every tailored claim must be traceable to an evidence ID in the candidate's
profile.  Numeric metrics (% / currency / k / M / years / large counts / dates)
introduced in tailored text must exist in the referenced evidence item (or in
education / experience dates), with matching unit classes, which catches
hallucinated metrics deterministically before any document is rendered or
submitted.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from jobsearch.models import CandidateProfile, EvidenceItem, TailoringPlan

_CURRENCY_PREFIX = (
    r"(?:(?<![A-Za-z])(?:AUD|USD|NZD|CAD|SGD|GBP|EUR)\s?\$?"
    r"|(?<![A-Za-z])(?:AU|US|NZ|CA|A)\$"
    r"|[$€£¥])\s*"
)
_NUMBER_TOKEN_RE = re.compile(
    rf"(?P<prefix>{_CURRENCY_PREFIX})?(?<![\w.])(?P<number>\d[\d,]*(?:\.\d+)?)"
)
_PERCENT_TAIL_RE = re.compile(r"\s?%")
_MAGNITUDE_TAIL_RE = re.compile(r"\s?([kKmM])(?![A-Za-z])")
_PLUS_TAIL_RE = re.compile(r"\s?\+")
_YEARS_TAIL_RE = re.compile(r"\s*\+?\s*-?\s*(?:years?|yrs?)\b", re.IGNORECASE)
_PERIOD_TAIL_RE = re.compile(r"\s*/\s*(?:hr|hour|h|yr|year|annum)\b", re.IGNORECASE)


def _numeric_tokens(text: str) -> list[tuple[str, float, str]]:
    """Extract significant numeric tokens as ``(display, value, unit_class)``.

    Significant = currency, percentages, years, k/M magnitudes, dates, or
    values >= 100.  Unit classes prevent cross-unit validation (for example
    ``35%`` can never validate ``$35`` or ``35 years``).
    """

    if not text:
        return []
    tokens: list[tuple[str, float, str]] = []
    for match in _NUMBER_TOKEN_RE.finditer(text):
        num_str = match.group("number")
        prefix = (match.group("prefix") or "").strip()
        rest = text[match.end():]
        try:
            value = float(num_str.replace(",", ""))
        except ValueError:
            continue

        pct_match = _PERCENT_TAIL_RE.match(rest)
        mag_match = _MAGNITUDE_TAIL_RE.match(rest)
        plus_match = _PLUS_TAIL_RE.match(rest)
        years_match = _YEARS_TAIL_RE.match(rest)
        period_match = _PERIOD_TAIL_RE.match(rest)

        if prefix:
            unit = "currency"
        elif pct_match:
            unit = "percent"
        elif years_match:
            unit = "years"
        elif mag_match:
            unit = "count"
        else:
            digits = num_str.replace(",", "")
            if (
                "," not in num_str
                and "." not in num_str
                and plus_match is None
                and len(digits) == 4
                and digits.isdigit()
                and 1900 <= int(digits) <= 2099
            ):
                unit = "year_date"
            else:
                unit = "count"

        if mag_match and unit in {"currency", "count"}:
            magnitude = mag_match.group(1).lower()
            value *= 1_000 if magnitude == "k" else 1_000_000

        significant = (
            unit in {"currency", "percent", "years"}
            or unit == "year_date"
            or mag_match is not None
            or value >= 100
        )
        if not significant:
            continue

        display = f"{prefix}{num_str}" if prefix else num_str
        if pct_match:
            display += "%"
        elif mag_match and unit in {"currency", "count"}:
            display += mag_match.group(1)
        if plus_match:
            display += "+"
        if years_match:
            display += " years"
        if period_match:
            display += period_match.group(0).strip()
        tokens.append((display.strip(), round(value, 6), unit))
    return tokens


def _token_key(unit: str, value: float) -> tuple[str, float]:
    return (unit, round(value, 6))


def _token_keys(text: str) -> set[tuple[str, float]]:
    return {_token_key(unit, value) for _, value, unit in _numeric_tokens(text)}


def _profile_date_texts(profile: CandidateProfile) -> list[str]:
    dates: list[str] = []
    for edu in profile.education:
        dates.extend([edu.start_date, edu.expected_graduation])
    for exp in profile.experience:
        dates.extend([exp.start_date, exp.end_date])
    return [d for d in dates if d]


def _allowed_values_for_items(
    items: Iterable[EvidenceItem], date_values: set[tuple[str, float]]
) -> set[tuple[str, float]]:
    allowed = set(date_values)
    for item in items:
        allowed |= _token_keys(item.text)
        allowed |= _token_keys(" ".join(item.metrics))
    return allowed


def _banned_cliches(rubric: dict[str, Any]) -> list[str]:
    tier0 = rubric.get("tier0_filters") if isinstance(rubric, dict) else None
    raw: Any = None
    if isinstance(tier0, dict):
        raw = tier0.get("banned_cliches")
    if raw is None and isinstance(rubric, dict):
        raw = rubric.get("banned_cliches")
    if not isinstance(raw, list):
        return []
    return [str(phrase).strip().lower() for phrase in raw if str(phrase).strip()]


def _iter_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_strings(item)
    elif isinstance(value, bool) or value is None:
        return
    elif isinstance(value, (int, float)):
        yield str(value)


def _answer_bank_allowed(profile: CandidateProfile) -> set[tuple[str, float]]:
    bank = profile.answer_bank
    allowed: set[tuple[str, float]] = set()
    for text in _iter_strings(bank.model_dump(mode="json")):
        allowed |= _token_keys(text)
    for field in ("expected_hourly_aud", "expected_salary_aud_fte", "expected_hourly_usd_remote"):
        raw = getattr(bank, field, None)
        try:
            numeric = float(raw)
        except (TypeError, ValueError):
            continue
        if numeric > 0:
            allowed.add(_token_key("currency", numeric))
            if numeric >= 100:
                allowed.add(_token_key("count", numeric))
    return allowed


def _profile_answer_allowed(
    profile: CandidateProfile, date_values: set[tuple[str, float]]
) -> set[tuple[str, float]]:
    allowed = set(date_values)
    for item in profile.all_evidence_map().values():
        allowed |= _token_keys(item.text)
        allowed |= _token_keys(" ".join(item.metrics))

    parts: list[str] = [
        profile.name,
        profile.email,
        profile.phone,
        profile.city,
        profile.state,
        profile.country,
        profile.timezone,
        profile.linkedin_url,
        profile.github_url,
        profile.portfolio_url,
        profile.headline,
        profile.work_rights,
        profile.degree_stage,
    ]
    parts.extend(str(value) for value in (profile.summary_variants or {}).values())
    for edu in profile.education:
        parts.extend(
            [
                edu.degree,
                edu.institution,
                edu.location,
                edu.wam_or_gpa,
                " ".join(edu.relevant_coursework),
                " ".join(edu.honors),
            ]
        )
    for exp in profile.experience:
        parts.extend([exp.role, exp.company, exp.location, exp.context])
        for bullet in exp.bullets:
            parts.extend([bullet.text, " ".join(bullet.metrics), " ".join(bullet.tags)])
    for proj in profile.projects:
        parts.extend([proj.name, proj.summary, " ".join(proj.tech), " ".join(proj.tags)])
        for bullet in proj.bullets:
            parts.extend([bullet.text, " ".join(bullet.metrics), " ".join(bullet.tags)])
    for category, items in (profile.skills or {}).items():
        parts.append(str(category))
        parts.extend(items)
    for cert in profile.certifications:
        parts.extend(str(value) for value in cert.values())
    for award in profile.awards:
        parts.extend(str(value) for value in award.values())
    parts.extend(profile.languages or [])
    for part in parts:
        allowed |= _token_keys(str(part))
    allowed |= _answer_bank_allowed(profile)
    return allowed


def _plan_text_fields(plan: TailoringPlan) -> list[tuple[str, str]]:
    fields: list[tuple[str, str]] = [
        ("target_title", plan.target_title),
        ("summary_text", plan.summary_text),
        ("cover_letter_salutation", plan.cover_letter_salutation),
        ("outreach_note", plan.outreach_note),
    ]
    for category, items in plan.selected_skills.items():
        fields.append((f"selected_skills[{category}]", str(category)))
        for idx, item in enumerate(items, start=1):
            fields.append((f"selected_skills[{category}][{idx}]", str(item)))
    for exp in plan.experience:
        for idx, bullet in enumerate(exp.bullets, start=1):
            fields.append((f"experience bullet {exp.experience_id}#{idx}", bullet.text))
    for proj in plan.projects:
        for idx, bullet in enumerate(proj.bullets, start=1):
            fields.append((f"project bullet {proj.project_id}#{idx}", bullet.text))
    for idx, para in enumerate(plan.cover_letter_paragraphs, start=1):
        fields.append((f"cover_letter_paragraph_{idx}", para.text))
    for key, value in plan.screening_answers.items():
        fields.append((f"screening_answer.{key}", str(value)))
    return fields


def verify_tailoring_plan(
    plan: TailoringPlan,
    profile: CandidateProfile,
    rubric: dict[str, Any],
) -> tuple[bool, list[str], list[str]]:
    """Verify a tailoring plan against the profile evidence ledger.

    Returns ``(passed, errors, warnings)``.
    """

    errors: list[str] = []
    warnings: list[str] = []

    def add_error(msg: str) -> None:
        if msg not in errors:
            errors.append(msg)

    def add_warning(msg: str) -> None:
        if msg not in warnings:
            warnings.append(msg)

    evidence_map = profile.all_evidence_map()
    experience_ids = {exp.id for exp in profile.experience}
    project_ids = {proj.id for proj in profile.projects}
    date_values = _token_keys("\n".join(_profile_date_texts(profile)))
    all_profile_allowed = _allowed_values_for_items(evidence_map.values(), date_values)
    answer_allowed = _profile_answer_allowed(profile, date_values)

    # ------------------------------------------------------------------
    # 1. Evidence ID + parent ID referential integrity
    # ------------------------------------------------------------------
    for eid in plan.summary_evidence_ids:
        if eid not in evidence_map:
            add_error(f"Unknown evidence_id in summary_evidence_ids: {eid}")
    if not plan.summary_evidence_ids:
        add_error("summary_evidence_ids must cite at least one profile evidence ID")

    for exp_entry in plan.experience:
        if exp_entry.experience_id not in experience_ids:
            add_error(f"Unknown experience_id in plan: {exp_entry.experience_id}")
        if not exp_entry.bullets:
            add_error(f"Experience entry {exp_entry.experience_id} has no tailored bullets")
        for bullet in exp_entry.bullets:
            if bullet.evidence_id not in evidence_map:
                add_error(f"Unknown evidence_id in experience bullet: {bullet.evidence_id}")

    for proj_entry in plan.projects:
        if proj_entry.project_id not in project_ids:
            add_error(f"Unknown project_id in plan: {proj_entry.project_id}")
        if not proj_entry.bullets:
            add_error(f"Project entry {proj_entry.project_id} has no tailored bullets")
        for bullet in proj_entry.bullets:
            if bullet.evidence_id not in evidence_map:
                add_error(f"Unknown evidence_id in project bullet: {bullet.evidence_id}")

    for idx, para in enumerate(plan.cover_letter_paragraphs, start=1):
        if not para.evidence_ids:
            add_warning(f"Cover letter paragraph {idx} cites no evidence IDs")
        for eid in para.evidence_ids:
            if eid not in evidence_map:
                add_error(f"Unknown evidence_id in cover letter paragraph {idx}: {eid}")

    if not plan.outreach_note.strip():
        add_warning("Outreach note is empty")

    # ------------------------------------------------------------------
    # 2. Numeric / metric fidelity (catches hallucinated metrics)
    # ------------------------------------------------------------------
    def check_numeric(
        label: str,
        text: str,
        allowed: set[tuple[str, float]],
        cited_ids: list[str],
    ) -> None:
        for display, value, unit in _numeric_tokens(text):
            if _token_key(unit, value) in allowed:
                continue
            source = ", ".join(cited_ids) if cited_ids else "profile dates"
            add_error(
                f"Unverified metric/number '{display}' in {label}: not present in referenced "
                f"evidence ({source}) or profile dates"
            )

    # target_title must not smuggle arbitrary metrics, and is never an allowed
    # numeric evidence source for summary/cover-letter claims.
    check_numeric(
        "target_title",
        plan.target_title,
        all_profile_allowed,
        ["profile evidence"],
    )

    # Summary: numbers must be backed by cited summary evidence or dates.
    summary_items = [evidence_map[eid] for eid in plan.summary_evidence_ids if eid in evidence_map]
    summary_allowed = _allowed_values_for_items(summary_items, date_values)
    check_numeric("summary_text", plan.summary_text, summary_allowed, plan.summary_evidence_ids)

    # Experience bullets: strict per-evidence check.
    for exp_entry in plan.experience:
        for bullet in exp_entry.bullets:
            item = evidence_map.get(bullet.evidence_id)
            if item is None:
                continue
            allowed = _allowed_values_for_items([item], date_values)
            check_numeric(
                f"experience bullet {bullet.evidence_id}",
                bullet.text,
                allowed,
                [bullet.evidence_id],
            )

    # Project bullets: strict per-evidence check.
    for proj_entry in plan.projects:
        for bullet in proj_entry.bullets:
            item = evidence_map.get(bullet.evidence_id)
            if item is None:
                continue
            allowed = _allowed_values_for_items([item], date_values)
            check_numeric(
                f"project bullet {bullet.evidence_id}",
                bullet.text,
                allowed,
                [bullet.evidence_id],
            )

    # Cover-letter paragraphs: numbers must be backed by cited evidence/dates.
    for idx, para in enumerate(plan.cover_letter_paragraphs, start=1):
        cited_items = [evidence_map[eid] for eid in para.evidence_ids if eid in evidence_map]
        if cited_items:
            allowed = _allowed_values_for_items(cited_items, date_values)
        else:
            allowed = _allowed_values_for_items(evidence_map.values(), date_values)
        check_numeric(f"cover letter paragraph {idx}", para.text, allowed, para.evidence_ids)

    # Screening answers: numbers must be backed by profile facts or answer bank.
    for key, value in plan.screening_answers.items():
        check_numeric(
            f"screening_answer.{key}",
            str(value),
            answer_allowed,
            ["profile", "answer_bank"],
        )

    # ------------------------------------------------------------------
    # 3. Banned clichés, em dashes, unresolved placeholders
    # ------------------------------------------------------------------
    cliches = _banned_cliches(rubric)
    for label, text in _plan_text_fields(plan):
        low = text.lower()
        for phrase in cliches:
            if phrase in low:
                add_error(f"Banned AI cliché '{phrase}' found in {label}")
        if "\u2014" in text:
            add_error(f"Em dash (—) found in {label}; use a comma, colon, or hyphen instead")
        if "[YOUR_" in text:
            add_error(f"Unresolved placeholder [YOUR_*] found in {label}")
        if "{{" in text:
            add_error(f"Unresolved template placeholder {{{{ found in {label}")

    return (len(errors) == 0, errors, warnings)
