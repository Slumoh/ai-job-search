"""Candidate profile validation and fast plain-text/PDF CV import.

The profile is the single source of truth for every tailored claim.  These
helpers make onboarding fast (paste a CV, get an evidence ledger) while
refusing to run live submissions on placeholder data.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from jobsearch.models import (
    CandidateEducation,
    CandidateExperience,
    CandidateProfile,
    CandidateProject,
    EvidenceItem,
)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# International (+61 400 000 000) or Australian local (0400 123 456 / (02) 1234 5678)
PHONE_RE = re.compile(
    r"(?:(?:\+|00)\d{1,3}[\s.\-()]*\d(?:[\s.\-()]*\d){6,13}"
    r"|\(?0\d{1,4}\)?[\s.\-]*\d{3,4}[\s.\-]*\d{3,4})"
)
LINKEDIN_RE = re.compile(
    r"(?:https?://)?(?:[a-z]{2,3}\.)?linkedin\.com/in/([A-Za-z0-9_\-%]+)/?",
    re.IGNORECASE,
)
GITHUB_RE = re.compile(
    r"(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9_.\-]+)/?",
    re.IGNORECASE,
)
PLACEHOLDER_RE = re.compile(r"\[YOUR_[A-Z0-9_]+\]")

MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
DATE_TOKEN = rf"(?:{MONTH}\s+)?\d{{4}}"
DATE_RANGE_RE = re.compile(
    rf"({DATE_TOKEN}|\d{{1,2}}/\d{{4}})\s*(?:-|–|—|to|until)\s*"
    rf"({DATE_TOKEN}|present|current|now|\d{{1,2}}/\d{{4}})",
    re.IGNORECASE,
)

BULLET_RE = re.compile(r"^\s*(?:[-*•▪◦‣·]|–|—)\s+(.*\S)\s*$")
HEADING_RE = re.compile(r"^\s*(?:\d+[.)]\s*)?([A-Za-z][A-Za-z &/+]{2,48})\s*:?\s*$")

AU_CITIES = {
    "sydney": ("Sydney", "NSW"),
    "melbourne": ("Melbourne", "VIC"),
    "brisbane": ("Brisbane", "QLD"),
    "perth": ("Perth", "WA"),
    "adelaide": ("Adelaide", "SA"),
    "canberra": ("Canberra", "ACT"),
    "hobart": ("Hobart", "TAS"),
    "darwin": ("Darwin", "NT"),
}

# Canonical skill catalogue used for detection/tagging on imported bullets.
SKILL_ALIASES: list[tuple[str, list[str]]] = [
    ("SQL", ["sql", "postgresql", "postgres", "mysql", "sqlite"]),
    ("Python", ["python", "pandas", "numpy", "statsmodels"]),
    ("R", ["r"]),
    ("Excel", ["excel", "xlookup", "pivottables", "pivot tables", "power query"]),
    ("Power BI", ["power bi", "powerbi"]),
    ("Tableau", ["tableau"]),
    ("Looker", ["looker"]),
    ("Google Analytics", ["google analytics"]),
    ("Git", ["git", "github"]),
    ("dbt", ["dbt"]),
    ("Snowflake", ["snowflake"]),
    ("Salesforce", ["salesforce"]),
    ("HubSpot", ["hubspot"]),
    ("CRM", ["crm"]),
    ("Economics", ["economics", "econometrics"]),
    ("Econometrics", ["econometrics"]),
    ("Statistics", ["statistics", "regression"]),
    ("Data Analysis", ["data analysis", "data analytics"]),
    ("Data Quality", ["data quality", "data cleaning", "data validation"]),
    ("Data Visualisation", ["data visualisation", "data visualization"]),
    ("Dashboards", ["dashboard", "dashboards"]),
    ("Reporting", ["reporting", "reports"]),
    ("Pricing", ["pricing"]),
    ("Forecasting", ["forecasting", "forecast"]),
    ("Demand Planning", ["demand planning", "demand"]),
    ("Financial Modelling", ["financial modelling", "financial modeling"]),
    ("Market Research", ["market research"]),
    ("Stakeholder Management", ["stakeholder"]),
]

SECTION_HEADINGS: dict[str, set[str]] = {
    "summary": {"summary", "profile", "professional summary", "career objective", "objective"},
    "skills": {
        "skills",
        "technical skills",
        "core skills",
        "tools",
        "technologies",
        "competencies",
        "technical proficiencies",
    },
    "experience": {
        "experience",
        "work experience",
        "professional experience",
        "employment",
        "employment history",
        "work history",
        "relevant experience",
    },
    "projects": {"projects", "personal projects", "academic projects", "selected projects"},
    "education": {"education", "academic background", "qualifications", "academics"},
    "certifications": {"certifications", "certificates", "licenses"},
    "awards": {"awards", "honors", "honours", "achievements"},
    "languages": {"languages"},
}

TAG_KEYWORDS = [
    "sql",
    "python",
    "excel",
    "power bi",
    "tableau",
    "r",
    "pandas",
    "numpy",
    "statistics",
    "econometrics",
    "economics",
    "pricing",
    "forecasting",
    "dashboard",
    "reporting",
    "data quality",
    "data cleaning",
    "data analysis",
    "data ops",
    "crm",
    "revops",
    "automation",
    "commercial",
    "demand planning",
    "market research",
    "financial modelling",
    "stakeholder",
]

METRIC_RE = re.compile(
    r"(?:\$\s?\d[\d,]*(?:\.\d+)?\s?[kKmM]?|\d[\d,]*(?:\.\d+)?\s?(?:%|k\b|K\b|M\b)|"
    r"\d[\d,]*(?:\.\d+)?\+?)"
)


# ---------------------------------------------------------------------------
# Profile validation
# ---------------------------------------------------------------------------
def validate_profile(profile: CandidateProfile) -> tuple[bool, list[str], list[str]]:
    """Validate candidate profile truthfulness/readiness.

    Returns ``(ok, errors, warnings)``.  Errors block live tailoring/submission;
    warnings are advisory (e.g. optional sections missing).
    """

    errors: list[str] = []
    warnings: list[str] = []

    if not (profile.name or "").strip():
        errors.append("Missing candidate name")
    if not (profile.email or "").strip():
        errors.append("Missing candidate email")
    elif profile.email.strip().lower() == "example@example.com":
        errors.append("Placeholder email example@example.com detected")
    elif not EMAIL_RE.fullmatch(profile.email.strip()):
        errors.append(f"Invalid candidate email format: {profile.email}")
    if not (profile.phone or "").strip():
        errors.append("Missing candidate phone")
    else:
        digits = re.sub(r"\D", "", profile.phone)
        if len(digits) < 7:
            errors.append(f"Invalid candidate phone number: {profile.phone}")

    dumped = profile.model_dump_json()
    placeholders = sorted(set(PLACEHOLDER_RE.findall(dumped)))
    if placeholders:
        errors.append(f"Profile contains unresolved placeholder(s): {', '.join(placeholders)}")
    elif "[YOUR_" in dumped:
        errors.append("Profile contains unresolved [YOUR_*] placeholder(s)")
    if "example@example.com" in dumped and "example@example.com" not in " ".join(errors):
        errors.append("Profile contains placeholder email example@example.com")

    # Duplicate IDs across the entire evidence ledger (bullets, education,
    # experience and project identifiers).
    seen: dict[str, int] = {}
    all_ids: list[str] = []
    for exp in profile.experience:
        all_ids.append(exp.id)
        for bullet in exp.bullets:
            all_ids.append(bullet.id)
    for proj in profile.projects:
        all_ids.append(proj.id)
        for bullet in proj.bullets:
            all_ids.append(bullet.id)
    for edu in profile.education:
        all_ids.append(edu.id)
    for item_id in all_ids:
        if not (item_id or "").strip():
            errors.append("Empty evidence/entry ID found")
            continue
        seen[item_id] = seen.get(item_id, 0) + 1
    dupes = sorted(k for k, v in seen.items() if v > 1)
    if dupes:
        errors.append(f"Duplicate evidence ID(s): {', '.join(dupes)}")

    # Advisory warnings for missing optional-but-useful sections.
    if not (profile.city or "").strip():
        warnings.append("Missing candidate city")
    if not profile.education:
        warnings.append("No education entries in profile")
    if not profile.experience:
        warnings.append("No experience entries in profile")
    if not profile.projects:
        warnings.append("No project entries in profile")
    if not profile.skills:
        warnings.append("No skills listed in profile")
    if not profile.summary_variants:
        warnings.append("No summary_variants defined in profile; a deterministic summary will be synthesized")
    if "your-handle" in dumped:
        warnings.append("Social URL still contains 'your-handle' placeholder text")

    return (len(errors) == 0, errors, warnings)


# ---------------------------------------------------------------------------
# CV text import
# ---------------------------------------------------------------------------
def _find_phone(text: str) -> str:
    for match in PHONE_RE.finditer(text):
        raw = match.group(0).strip()
        digits = re.sub(r"\D", "", raw)
        if 8 <= len(digits) <= 15:
            # Avoid matching year ranges like 2024-2027 (already digit-only len 8,
            # but only if the raw contains no phone-ish separators/spaces).
            if re.fullmatch(r"(?:19|20)\d{2}\s*[-–—]\s*(?:19|20)\d{2}", raw):
                continue
            return re.sub(r"\s+", " ", raw).strip()
    return ""


def _find_name(lines: list[str]) -> str:
    for idx, raw in enumerate(lines[:10]):
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if any(tok in low for tok in ("@", "http", "linkedin", "github", "resume", "curriculum vitae")):
            continue
        if re.search(r"\d", line):
            continue
        if 1 <= len(line) <= 60:
            words = line.split()
            if 1 <= len(words) <= 5 and re.fullmatch(r"[A-Za-z][A-Za-z.'\- ]+", line):
                # Avoid section headings or generic headline-like lines.
                if low.strip(" :") in {h for hs in SECTION_HEADINGS.values() for h in hs}:
                    continue
                if "|" in line:
                    continue
                # Prefer title-cased names.
                if all(w[:1].isupper() for w in words if w):
                    return line
    return ""


def _find_location(text: str) -> tuple[str, str]:
    low = text.lower()
    for key, (city, state) in AU_CITIES.items():
        if re.search(rf"\b{re.escape(key)}\b", low):
            return city, state
    return "", ""


def _heading_kind(line: str) -> str | None:
    stripped = line.strip().strip(":").strip()
    if not stripped or len(stripped) > 50:
        return None
    # Headings are usually ALL CAPS or Title Case with no sentence punctuation.
    if stripped.endswith((".", ",", ";")):
        return None
    m = HEADING_RE.match(line)
    if not m:
        return None
    label = re.sub(r"\s+", " ", m.group(1)).strip().lower()
    for kind, labels in SECTION_HEADINGS.items():
        if label in labels:
            return kind
    return None


def _split_sections(text: str) -> dict[str, list[str]]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    sections: dict[str, list[str]] = {"header": []}
    current = "header"
    for line in lines:
        kind = _heading_kind(line)
        if kind:
            current = kind
            sections.setdefault(kind, [])
            continue
        sections.setdefault(current, []).append(line)
    return sections


def _detect_tags(text: str) -> list[str]:
    low = text.lower()
    tags: list[str] = []
    for kw in TAG_KEYWORDS:
        if len(kw) <= 2:
            found = re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", low) is not None
        else:
            found = re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", low) is not None
        if found and kw not in tags:
            tags.append(kw)
    return tags


def _extract_metrics(text: str) -> list[str]:
    metrics: list[str] = []
    for m in METRIC_RE.finditer(text):
        token = m.group(0).strip()
        if token and token not in metrics:
            metrics.append(token)
    return metrics


def _clean_bullet(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip(" ·•-–—")


def _split_blocks(lines: list[str]) -> list[list[str]]:
    """Split a section body into entry blocks on blank lines or bullet->header transitions."""
    blocks: list[list[str]] = []
    current: list[str] = []
    seen_bullet = False
    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            if current:
                blocks.append(current)
                current = []
                seen_bullet = False
            continue
        is_bullet = bool(BULLET_RE.match(line))
        if is_bullet:
            seen_bullet = True
            current.append(line)
        else:
            # A non-bullet line after bullets starts a new entry.
            if seen_bullet and current:
                blocks.append(current)
                current = []
                seen_bullet = False
            current.append(line)
    if current:
        blocks.append(current)
    return blocks


def _strip_date_range(text: str) -> tuple[str, str, str]:
    m = DATE_RANGE_RE.search(text)
    if not m:
        return text.strip(), "", "Present"
    start = m.group(1).strip()
    end_raw = m.group(2).strip()
    end = "Present" if end_raw.lower() in {"present", "current", "now"} else end_raw
    cleaned = (text[: m.start()] + " " + text[m.end() :]).strip(" |,-–—·")
    return re.sub(r"\s+", " ", cleaned).strip(), start, end


def _parse_experience(lines: list[str]) -> list[CandidateExperience]:
    entries: list[CandidateExperience] = []
    for block in _split_blocks(lines):
        bullet_lines = [m.group(1) for line in block if (m := BULLET_RE.match(line))]
        header_lines = [line.strip() for line in block if not BULLET_RE.match(line) and line.strip()]
        if not bullet_lines and not header_lines:
            continue

        header_text = " | ".join(header_lines)
        cleaned_header, start_date, end_date = _strip_date_range(header_text)
        parts = [p.strip() for p in re.split(r"\s+[|·•]\s+|\s+at\s+", cleaned_header, flags=re.I) if p.strip()]
        role = ""
        company = ""
        location = ""
        if len(parts) >= 2:
            role = parts[0]
            company = parts[1]
            if len(parts) >= 3:
                location = parts[2]
        elif len(parts) == 1:
            # Try "Role, Company" split on comma.
            comma_parts = [p.strip() for p in parts[0].split(",") if p.strip()]
            if len(comma_parts) >= 2:
                role = comma_parts[0]
                company = comma_parts[1]
            else:
                role = parts[0]
                company = ""

        if not header_lines and not bullet_lines:
            continue
        if not role and header_lines:
            role = header_lines[0]

        bullets: list[EvidenceItem] = []
        for idx, raw_bullet in enumerate(bullet_lines, start=1):
            text = _clean_bullet(raw_bullet)
            if len(text) < 5:
                continue
            bullets.append(
                EvidenceItem(
                    id=f"exp_{len(entries) + 1:02d}_b{idx}",
                    category="experience",
                    text=text,
                    tags=_detect_tags(text),
                    metrics=_extract_metrics(text),
                    source="imported_cv",
                )
            )
        if not bullets and not role:
            continue
        entries.append(
            CandidateExperience(
                id=f"exp_{len(entries) + 1:02d}",
                company=company or role,
                role=role or company,
                location=location,
                start_date=start_date,
                end_date=end_date,
                bullets=bullets,
            )
        )
    return entries


def _parse_projects(lines: list[str]) -> list[CandidateProject]:
    projects: list[CandidateProject] = []
    for block in _split_blocks(lines):
        bullet_lines = [m.group(1) for line in block if (m := BULLET_RE.match(line))]
        header_lines = [line.strip() for line in block if not BULLET_RE.match(line) and line.strip()]
        if not header_lines and not bullet_lines:
            continue
        name = header_lines[0] if header_lines else "Project"
        extra = " ".join(header_lines[1:])
        url = ""
        gh = GITHUB_RE.search(" ".join(header_lines))
        if gh:
            url = f"https://github.com/{gh.group(1)}"
        block_text = " ".join(block)

        summary = extra or (bullet_lines[0] if bullet_lines else name)
        bullets: list[EvidenceItem] = []
        source_bullets = bullet_lines or ([extra] if extra else [])
        for idx, raw_bullet in enumerate(source_bullets, start=1):
            text = _clean_bullet(raw_bullet)
            if len(text) < 8:
                continue
            bullets.append(
                EvidenceItem(
                    id=f"proj_{len(projects) + 1:02d}_b{idx}",
                    category="project",
                    text=text,
                    tags=_detect_tags(text),
                    metrics=_extract_metrics(text),
                    source="imported_cv",
                )
            )
        tech: list[str] = []
        for canonical, aliases in SKILL_ALIASES:
            for alias in aliases:
                if len(alias) <= 2:
                    ok = re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", block_text.lower())
                else:
                    ok = re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", block_text.lower())
                if ok and canonical not in tech:
                    tech.append(canonical)
                    break
        projects.append(
            CandidateProject(
                id=f"proj_{len(projects) + 1:02d}",
                name=name.strip(" -–—|"),
                url=url,
                tech=tech[:8],
                tags=_detect_tags(block_text),
                summary=re.sub(r"\s+", " ", summary).strip(),
                bullets=bullets,
            )
        )
    return projects


def _parse_education(lines: list[str]) -> list[CandidateEducation]:
    entries: list[CandidateEducation] = []
    degree_terms = (
        "bachelor",
        "master",
        "bsc",
        "ba ",
        "bs ",
        "diploma",
        "certificate",
        "phd",
        "doctor",
        "commerce",
        "science",
        "economics",
        "analytics",
        "high school",
        "degree",
    )
    institution_terms = ("university", "college", "institute", "school", "tafe", "polytechnic")
    for block in _split_blocks(lines):
        clean_lines = [line.strip() for line in block if line.strip() and not BULLET_RE.match(line)]
        if not clean_lines:
            continue
        block_text = " ".join(clean_lines)
        cleaned, start_date, end_date = _strip_date_range(block_text)
        degree = ""
        institution = ""
        location = ""
        for line in clean_lines:
            low = line.lower()
            if not degree and any(
                re.search(rf"(?<![a-z]){re.escape(term.strip())}(?![a-z])", low) for term in degree_terms
            ):
                degree = _strip_date_range(line)[0].strip(" |,-–—")
            elif any(term in low for term in institution_terms) and not institution:
                institution = _strip_date_range(line)[0].strip(" |,-–—")
            elif not location:
                city, state = _find_location(line)
                if city:
                    location = f"{city}, {state}"
        if not degree and clean_lines:
            degree = clean_lines[0].strip(" |,-–—")
        if not institution:
            for line in clean_lines:
                if line.strip() != degree:
                    institution = line.strip(" |,-–—")
                    break
        if not institution:
            institution = ""
        coursework: list[str] = []
        for line in clean_lines:
            m = re.match(r"(?i)^(?:relevant\s+)?coursework\s*[:\-]\s*(.+)$", line.strip())
            if m:
                coursework = [c.strip(" .") for c in re.split(r"[,;|]", m.group(1)) if c.strip()]
        entries.append(
            CandidateEducation(
                id=f"edu_{len(entries) + 1:02d}",
                degree=degree,
                institution=institution,
                location=location,
                start_date=start_date,
                expected_graduation="" if end_date == "Present" else end_date,
                relevant_coursework=coursework,
            )
        )
    return entries


def _parse_skills(lines: list[str], full_text: str) -> dict[str, list[str]]:
    skills: dict[str, list[str]] = {}
    current_cat = "Technical"
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if BULLET_RE.match(line):
            line = BULLET_RE.match(line).group(1).strip()  # type: ignore[union-attr]
        # Category-prefixed line: "Data & Analytics: SQL, Python, Excel"
        m = re.match(r"^([A-Za-z][A-Za-z &/+-]{1,40}):\s*(.+)$", line)
        if m:
            cat = m.group(1).strip()
            if cat.lower() in {"skills", "technical skills", "core skills", "tools"}:
                cat = "Technical"
            current_cat = cat
            items = [i.strip(" .") for i in re.split(r"[,;|]", m.group(2)) if i.strip(" .")]
        else:
            items = [i.strip(" .") for i in re.split(r"[,;|•]", line) if i.strip(" .")]
        if items:
            bucket = skills.setdefault(current_cat, [])
            for item in items:
                if len(item) <= 60 and item.lower() not in {b.lower() for b in bucket}:
                    bucket.append(item)

    # Always add canonical skills detected anywhere in the CV text.
    detected: list[str] = []
    low = full_text.lower()
    existing = " ".join(v for items in skills.values() for v in items).lower()
    for canonical, aliases in SKILL_ALIASES:
        for alias in aliases:
            if len(alias) <= 2:
                ok = re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", low)
            else:
                ok = re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", low)
            if ok:
                if canonical.lower() not in existing and canonical not in detected:
                    detected.append(canonical)
                break
    if detected:
        bucket = skills.setdefault("Technical", [])
        for item in detected:
            if item.lower() not in {b.lower() for b in bucket}:
                bucket.append(item)
    return {k: v[:15] for k, v in skills.items() if v}


def import_cv_text_to_profile(
    raw_text: str, out_path: Path | None = None
) -> CandidateProfile:
    """Parse plain CV text into a starter :class:`CandidateProfile`.

    Extracts contact details, links, skills and bullet-level evidence IDs so a
    candidate can go from pasted CV to a reviewable profile in seconds.  Every
    extracted bullet becomes an addressable evidence item (``exp_01_b1`` ...).
    """

    text = raw_text or ""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    sections = _split_sections(text)

    email_match = EMAIL_RE.search(text)
    email = email_match.group(0).strip() if email_match else ""
    phone = _find_phone(text)
    linkedin_match = LINKEDIN_RE.search(text)
    linkedin = f"https://linkedin.com/in/{linkedin_match.group(1)}" if linkedin_match else ""
    github_match = GITHUB_RE.search(text)
    github = f"https://github.com/{github_match.group(1)}" if github_match else ""

    name = _find_name(lines)
    city, state = _find_location(text)

    skills = _parse_skills(sections.get("skills", []), text)
    experience = _parse_experience(sections.get("experience", []))
    projects = _parse_projects(sections.get("projects", []))
    education = _parse_education(sections.get("education", []))

    # Fallback: if no explicit education heading, look for a degree line in header.
    if not education:
        for line in lines[:20]:
            low = line.lower()
            if any(k in low for k in ("bachelor", "master", "diploma", "bsc", "commerce")):
                edu = _parse_education([line])
                education.extend(edu)
                break

    # Extract a headline from header lines (e.g. "Data Analyst | SQL | Python").
    headline = ""
    for line in sections.get("header", [])[:10]:
        stripped = line.strip()
        if not stripped or stripped == name or "@" in stripped:
            continue
        if "|" in stripped or any(
            k in stripped.lower()
            for k in ("student", "analyst", "developer", "engineer", "intern", "assistant", "coordinator")
        ):
            headline = stripped
            break

    summary_variants: dict[str, str] = {}
    summary_lines = [line.strip() for line in sections.get("summary", []) if line.strip()]
    if summary_lines:
        summary_text = re.sub(r"\s+", " ", " ".join(summary_lines)).strip()
        if len(summary_text) >= 40:
            summary_variants["general"] = summary_text[:450]

    # Certifications / awards are kept as simple dicts when present.
    certifications: list[dict[str, str]] = []
    for line in sections.get("certifications", []):
        m = BULLET_RE.match(line) or re.match(r"^\s*(.+?)\s*$", line)
        if m:
            item = m.group(1).strip()
            if len(item) >= 3:
                certifications.append({"name": item[:120]})
    awards: list[dict[str, str]] = []
    for line in sections.get("awards", []):
        m = BULLET_RE.match(line) or re.match(r"^\s*(.+?)\s*$", line)
        if m:
            item = m.group(1).strip()
            if len(item) >= 3:
                awards.append({"name": item[:120]})

    profile = CandidateProfile(
        name=name,
        email=email,
        phone=phone,
        city=city,
        state=state,
        country="Australia",
        linkedin_url=linkedin,
        github_url=github,
        headline=headline,
        summary_variants=summary_variants,
        education=education,
        experience=experience,
        projects=projects,
        skills=skills,
        certifications=certifications,
        awards=awards,
    )

    if out_path is not None:
        path = Path(out_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = profile.model_dump(mode="json")
        path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return profile


def _extract_pdf_text(path: Path) -> str:
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - pypdf is a dev/pdf extra
        raise RuntimeError("pypdf is required to import PDF CVs") from exc
    reader = PdfReader(str(path))
    pages = [(page.extract_text() or "") for page in reader.pages]
    return "\n".join(pages)


def _extract_docx_text(path: Path) -> str:
    from docx import Document  # type: ignore[import-not-found]

    doc = Document(str(path))
    return "\n".join(p.text for p in doc.paragraphs)


def import_cv_file_to_profile(
    path: Path, out_path: Path | None = None
) -> CandidateProfile:
    """Import a CV from a text/markdown, PDF (via pypdf), or DOCX file."""

    src = Path(path)
    if not src.exists():
        raise FileNotFoundError(f"CV file not found: {src}")
    suffix = src.suffix.lower()
    if suffix == ".pdf":
        raw_text = _extract_pdf_text(src)
        if not raw_text.strip():
            raise ValueError("PDF contains no extractable text layer (scanned image PDFs need OCR)")
    elif suffix == ".docx":
        raw_text = _extract_docx_text(src)
    else:
        raw_text = src.read_text(encoding="utf-8", errors="ignore")
    return import_cv_text_to_profile(raw_text, out_path=out_path)
