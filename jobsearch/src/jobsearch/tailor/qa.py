"""Mechanical QA gate for tailored CV + cover letter documents.

Checks are deterministic and never fabricate judgement: PDF page counts/text
layers via pdfinfo/pdftotext with pypdf fallback, literal contact details,
reading order, banned AI clichés, em dashes, unresolved placeholders, and
honest keyword coverage backed by the candidate profile (missing skills are
reported, never treated as a QA failure).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from jobsearch.models import CandidateProfile, QACheckItem, QAReport
from jobsearch.tailor.compose import extract_jd_keywords

_SECTION_LABELS = (
    "SUMMARY",
    "SKILLS",
    "EXPERIENCE",
    "PROJECTS",
    "EDUCATION",
    "CERTIFICATIONS",
    "LANGUAGES",
)


def _banned_cliches(rubric: dict[str, Any]) -> list[str]:
    tier0 = rubric.get("tier0_filters") if isinstance(rubric, dict) else None
    raw: Any = None
    if isinstance(tier0, dict):
        raw = tier0.get("banned_cliches")
    if raw is None and isinstance(rubric, dict):
        raw = rubric.get("banned_cliches")
    if not isinstance(raw, list):
        return []
    return [str(p).strip().lower() for p in raw if str(p).strip()]


def _visible_html_text(raw_html: str) -> str:
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup(["style", "script"]):
        tag.decompose()
    return soup.get_text("\n", strip=True)


def _normalize_for_order(text: str) -> str:
    return re.sub(r"[ \t]+", " ", text or "")


def _check_cv_reading_order(text: str, name: str) -> tuple[bool, str]:
    name_clean = re.sub(r"\s+", " ", name or "").strip()
    if not name_clean:
        return False, "Candidate name is empty in profile"
    norm = _normalize_for_order(text)
    low = norm.lower()
    name_low = name_clean.lower()
    if name_low not in low:
        return False, f"Candidate name '{name_clean}' not found in extracted text"
    name_idx = low.find(name_low)
    earliest_idx: int | None = None
    earliest_label: str | None = None
    for label in _SECTION_LABELS:
        for match in re.finditer(rf"(?i)(?<![a-z]){label}(?![a-z])", norm):
            idx = match.start()
            if earliest_idx is None or idx < earliest_idx:
                earliest_idx = idx
                earliest_label = label
            break
    if earliest_idx is not None and name_idx > earliest_idx:
        return (
            False,
            (
                f"Candidate name appears after section heading '{earliest_label}' "
                f"(name at {name_idx}, heading at {earliest_idx})"
            ),
        )
    return True, f"Name precedes section headings (name at {name_idx})"


def _check_cover_reading_order(text: str, name: str) -> tuple[bool, str]:
    name_clean = re.sub(r"\s+", " ", name or "").strip()
    if not name_clean:
        return False, "Candidate name is empty in profile"
    norm = _normalize_for_order(text)
    low = norm.lower()
    name_low = name_clean.lower()
    if name_low not in low:
        return False, f"Candidate name '{name_clean}' not found in extracted text"
    name_idx = low.find(name_low)
    salutation_idx = low.find("dear ")
    if salutation_idx != -1 and name_idx > salutation_idx:
        return (
            False,
            f"Candidate name appears after salutation (name at {name_idx}, salutation at {salutation_idx})",
        )
    return True, f"Name precedes salutation/body (name at {name_idx})"


# ---------------------------------------------------------------------------
# PDF helpers (pdfinfo/pdftotext first, pypdf fallback)
# ---------------------------------------------------------------------------
def _pdf_page_count(path: Path) -> int | None:
    pdfinfo = shutil.which("pdfinfo")
    if pdfinfo:
        try:
            proc = subprocess.run(
                [pdfinfo, str(path)], capture_output=True, text=True, timeout=30
            )
            if proc.returncode == 0:
                m = re.search(r"(?m)^Pages:\s+(\d+)", proc.stdout)
                if m:
                    return int(m.group(1))
        except Exception:
            pass
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]

        return len(PdfReader(str(path)).pages)
    except Exception:
        return None


def _pdf_text(path: Path) -> tuple[str | None, str]:
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        try:
            proc = subprocess.run(
                [pdftotext, "-layout", str(path), "-"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if proc.returncode == 0:
                return proc.stdout, "pdftotext"
        except Exception:
            pass
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]

        reader = PdfReader(str(path))
        pages = [(page.extract_text() or "") for page in reader.pages]
        return "\n".join(pages), "pypdf"
    except Exception:
        return None, "unavailable"


# ---------------------------------------------------------------------------
# Honest keyword coverage backed by candidate profile
# ---------------------------------------------------------------------------
def _as_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [v.strip() for v in re.split(r"[,;\n]", value) if v.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [str(value).strip()]


def _profile_corpus(profile: CandidateProfile) -> str:
    parts: list[str] = [profile.headline]
    parts.extend(str(v) for v in (profile.summary_variants or {}).values())
    for exp in profile.experience:
        parts.extend([exp.role, exp.company, exp.context])
        for bullet in exp.bullets:
            parts.extend([bullet.text, " ".join(bullet.tags), " ".join(bullet.metrics)])
    for proj in profile.projects:
        parts.extend([proj.name, proj.summary, " ".join(proj.tech), " ".join(proj.tags)])
        for bullet in proj.bullets:
            parts.extend([bullet.text, " ".join(bullet.tags), " ".join(bullet.metrics)])
    for edu in profile.education:
        parts.extend(
            [
                edu.degree,
                edu.institution,
                " ".join(edu.relevant_coursework),
                " ".join(edu.honors),
                edu.wam_or_gpa,
            ]
        )
    for category, items in (profile.skills or {}).items():
        parts.append(category)
        parts.extend(items)
    for cert in profile.certifications:
        parts.extend(str(v) for v in cert.values())
    for award in profile.awards:
        parts.extend(str(v) for v in award.values())
    parts.extend(profile.languages or [])
    return " \n ".join(p for p in parts if str(p).strip()).lower()


def _keyword_supported(keyword: str, corpus_low: str) -> bool:
    kw = keyword.strip().lower()
    if not kw:
        return False
    pattern = rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])"
    return re.search(pattern, corpus_low) is not None


def _job_keywords(job: dict[str, Any]) -> list[str]:
    job = job or {}
    text = "\n".join(
        part
        for part in [
            str(job.get("title") or ""),
            str(job.get("description_md") or job.get("description_text") or ""),
        ]
        if part
    )
    keywords = extract_jd_keywords(text)
    existing = {k.lower() for k in keywords}
    for skill in _as_string_list(job.get("skills")):
        if skill.lower() not in existing:
            keywords.append(skill)
            existing.add(skill.lower())
    return keywords


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def run_document_qa(
    cv_pdf: Path | None,
    cv_html: Path,
    cover_pdf: Path | None,
    cover_html: Path,
    profile: CandidateProfile,
    job: dict[str, Any],
    rubric: dict[str, Any],
) -> QAReport:
    """Run all mechanical QA checks and return a :class:`QAReport`."""

    checks: list[QACheckItem] = []
    warnings: list[str] = []

    def add_check(name: str, passed: bool, detail: str = "") -> None:
        checks.append(QACheckItem(name=name, passed=bool(passed), detail=detail))

    def add_warning(msg: str) -> None:
        if msg not in warnings:
            warnings.append(msg)

    cliches = _banned_cliches(rubric)

    docs: list[tuple[str, Path]] = [("cv", Path(cv_html)), ("cover", Path(cover_html))]
    html_text_map: dict[str, str] = {}
    for kind, path in docs:
        raw_html = ""
        if path.exists():
            raw_html = path.read_text(encoding="utf-8", errors="ignore")
        else:
            add_check(f"{kind}_html_readable", False, f"HTML file not found: {path}")
        visible = _visible_html_text(raw_html) if raw_html else ""
        html_text_map[kind] = visible

        # Unresolved placeholders (raw + rendered text)
        placeholders: list[str] = []
        for source in (raw_html, visible):
            if "[YOUR_" in source:
                placeholders.append("[YOUR_")
            if "{{" in source:
                placeholders.append("{{")
        placeholders = sorted(set(placeholders))
        add_check(
            f"{kind}_placeholder_free",
            not placeholders,
            "No unresolved placeholders" if not placeholders else f"Found placeholder tokens: {', '.join(placeholders)}",
        )

        # Em dashes
        has_em_dash = "\u2014" in visible or "\u2014" in raw_html
        add_check(
            f"{kind}_no_em_dash",
            not has_em_dash,
            "No em dashes" if not has_em_dash else "Em dash (—) found in document",
        )

        # Banned AI clichés
        visible_low = visible.lower()
        found_cliches = [phrase for phrase in cliches if phrase in visible_low]
        add_check(
            f"{kind}_no_banned_cliches",
            not found_cliches,
            "No banned clichés" if not found_cliches else f"Banned cliché(s): {', '.join(found_cliches)}",
        )

        # Literal contact details in HTML visible text
        missing_contact: list[str] = []
        if not (profile.email or "").strip() or profile.email not in visible:
            missing_contact.append("email")
        if not (profile.phone or "").strip() or profile.phone not in visible:
            missing_contact.append("phone")
        add_check(
            f"{kind}_html_literal_contact",
            not missing_contact,
            "Literal email + phone present"
            if not missing_contact
            else f"Missing literal {', '.join(missing_contact)} in HTML visible text",
        )

        # Linear reading order in HTML
        if kind == "cv":
            order_ok, order_detail = _check_cv_reading_order(visible, profile.name)
        else:
            order_ok, order_detail = _check_cover_reading_order(visible, profile.name)
        add_check(f"{kind}_html_reading_order", order_ok, order_detail)

    # ------------------------------------------------------------------
    # PDF checks (when PDFs are available)
    # ------------------------------------------------------------------
    cv_pages: int | None = None
    cover_pages: int | None = None

    def run_pdf_checks(kind: str, pdf_path: Path | None) -> int | None:
        if pdf_path is None:
            add_warning(f"{kind}_pdf_not_provided: PDF QA skipped (Chromium/PDF renderer unavailable)")
            return None
        path = Path(pdf_path)
        if not path.exists():
            add_warning(f"{kind}_pdf_missing: {path}; PDF QA skipped")
            return None
        pages = _pdf_page_count(path)
        text, extractor = _pdf_text(path)
        readable = pages is not None and text is not None
        add_check(
            f"{kind}_pdf_readable",
            readable,
            f"Read via {extractor}; pages={pages}"
            if readable
            else f"Could not read PDF (extractor={extractor}, pages={pages})",
        )
        if pages is not None:
            if kind == "cv":
                add_check(
                    "cv_pdf_page_limit",
                    pages <= profile.max_cv_pages,
                    f"CV has {pages} page(s); max allowed {profile.max_cv_pages}",
                )
            else:
                add_check(
                    "cover_pdf_single_page",
                    pages == 1,
                    f"Cover letter has {pages} page(s); must be exactly 1",
                )
        if text is not None:
            cid_markers = re.findall(r"\(cid:\d+\)", text)
            has_replacement = "\ufffd" in text
            clean = not cid_markers and not has_replacement
            detail = "Clean text layer"
            if cid_markers or has_replacement:
                bits: list[str] = []
                if cid_markers:
                    bits.append(f"{len(cid_markers)} (cid:*) marker(s)")
                if has_replacement:
                    bits.append("U+FFFD replacement character(s)")
                detail = "Text layer garbage: " + ", ".join(bits)
            add_check(f"{kind}_pdf_text_layer_clean", clean, detail)

            missing_contact: list[str] = []
            if not (profile.email or "").strip() or profile.email not in text:
                missing_contact.append("email")
            if not (profile.phone or "").strip() or profile.phone not in text:
                missing_contact.append("phone")
            add_check(
                f"{kind}_pdf_literal_contact",
                not missing_contact,
                "Literal email + phone present in PDF text layer"
                if not missing_contact
                else f"Missing literal {', '.join(missing_contact)} in PDF text layer",
            )

            if kind == "cv":
                order_ok, order_detail = _check_cv_reading_order(text, profile.name)
            else:
                order_ok, order_detail = _check_cover_reading_order(text, profile.name)
            add_check(f"{kind}_pdf_reading_order", order_ok, order_detail)
        return pages

    cv_pages = run_pdf_checks("cv", cv_pdf)
    cover_pages = run_pdf_checks("cover", cover_pdf)

    # ------------------------------------------------------------------
    # Honest keyword coverage (never a failure for missing skills)
    # ------------------------------------------------------------------
    keywords = _job_keywords(job)
    corpus_low = _profile_corpus(profile)
    matched: list[str] = []
    honest_missing: list[str] = []
    for keyword in keywords:
        if _keyword_supported(keyword, corpus_low):
            matched.append(keyword)
        else:
            honest_missing.append(keyword)
    total = len(matched) + len(honest_missing)
    coverage_pct = round(100.0 * len(matched) / total, 1) if total else 0.0
    detail = (
        f"{coverage_pct}% ({len(matched)}/{total} JD keywords supported by profile)"
        if total
        else "No JD keywords extracted"
    )
    if honest_missing:
        detail += f"; honest gaps: {', '.join(honest_missing)}"
    # Always passes: missing skills are reported honestly, never fabricated.
    add_check("keyword_coverage", True, detail)
    if honest_missing:
        add_warning(
            "Honest keyword gaps (not on profile; never fabricated): "
            + ", ".join(honest_missing)
        )

    errors: list[str] = []
    for check in checks:
        if not check.passed:
            message = f"{check.name}: {check.detail}" if check.detail else check.name
            if message not in errors:
                errors.append(message)

    passed = all(check.passed for check in checks)
    return QAReport(
        passed=passed,
        cv_pages=cv_pages,
        cover_pages=cover_pages,
        keyword_coverage_pct=coverage_pct,
        matched_keywords=matched,
        honest_missing_keywords=honest_missing,
        checks=checks,
        errors=errors,
        warnings=warnings,
    )
