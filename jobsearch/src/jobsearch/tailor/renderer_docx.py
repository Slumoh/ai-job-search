"""ATS-safe python-docx companion renderers for CV and cover letter.

Uses real paragraphs and a clean bullet list style only: zero tables, zero
text boxes, zero SVG/icons, and literal contact details for ATS parsers.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt

from jobsearch.models import CandidateProfile, TailoringPlan
from jobsearch.tailor.compose import clean_text, _display_url, _dict_summary_line

_FONT_NAME = "Arial"


def _setup_document(profile: CandidateProfile) -> Document:
    doc = Document()
    section = doc.sections[0]
    if (profile.page_format or "A4").lower() == "letter":
        section.page_width = Mm(215.9)
        section.page_height = Mm(279.4)
    else:
        section.page_width = Mm(210)
        section.page_height = Mm(297)
    section.top_margin = Mm(12)
    section.bottom_margin = Mm(12)
    section.left_margin = Mm(14)
    section.right_margin = Mm(14)

    normal = doc.styles["Normal"]
    normal.font.name = _FONT_NAME
    normal.font.size = Pt(9.8)
    rpr = normal.element.get_or_add_rPr()
    rfonts = rpr.get_or_add_rFonts()
    rfonts.set(qn("w:ascii"), _FONT_NAME)
    rfonts.set(qn("w:hAnsi"), _FONT_NAME)
    rfonts.set(qn("w:eastAsia"), _FONT_NAME)
    rfonts.set(qn("w:cs"), _FONT_NAME)
    normal.paragraph_format.space_before = Pt(0)
    normal.paragraph_format.space_after = Pt(1)
    normal.paragraph_format.line_spacing = 1.08
    return doc


def _add_run(paragraph: Any, text: str, *, bold: bool = False, italic: bool = False, size: float | None = None) -> Any:
    run = paragraph.add_run(text)
    run.bold = bold
    run.italic = italic
    run.font.name = _FONT_NAME
    if size is not None:
        run.font.size = Pt(size)
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.get_or_add_rFonts()
    rfonts.set(qn("w:ascii"), _FONT_NAME)
    rfonts.set(qn("w:hAnsi"), _FONT_NAME)
    return run


def _add_paragraph(
    doc: Document,
    text: str,
    *,
    bold: bool = False,
    italic: bool = False,
    size: float | None = None,
    space_before: float = 0,
    space_after: float = 1,
) -> Any:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(space_before)
    p.paragraph_format.space_after = Pt(space_after)
    p.paragraph_format.line_spacing = 1.08
    _add_run(p, clean_text(text), bold=bold, italic=italic, size=size)
    return p


def _add_section_heading(doc: Document, text: str) -> Any:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(7)
    p.paragraph_format.space_after = Pt(2)
    p.paragraph_format.keep_with_next = True
    _add_run(p, clean_text(text).upper(), bold=True, size=10.0)
    ppr = p._p.get_or_add_pPr()
    pbdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), "333333")
    pbdr.append(bottom)
    ppr.append(pbdr)
    return p


def _add_bullet(doc: Document, text: str) -> Any:
    try:
        p = doc.add_paragraph(style="List Bullet")
    except KeyError:
        p = doc.add_paragraph()
        text = "• " + clean_text(text)
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(1)
    p.paragraph_format.line_spacing = 1.08
    _add_run(p, clean_text(text))
    return p


def _contact_line(profile: CandidateProfile) -> str:
    bits: list[str] = []
    for value in (
        profile.email,
        profile.phone,
        ", ".join(p for p in [clean_text(profile.city), clean_text(profile.state)] if p),
        clean_text(profile.country),
        _display_url(profile.linkedin_url),
        _display_url(profile.github_url),
        _display_url(profile.portfolio_url),
    ):
        cleaned = clean_text(value)
        if cleaned and cleaned not in bits:
            bits.append(cleaned)
    return " | ".join(bits)


def _add_header(doc: Document, profile: CandidateProfile, *, name_size: float = 18.0) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(1)
    _add_run(p, clean_text(profile.name), bold=True, size=name_size)
    _add_paragraph(doc, _contact_line(profile), size=8.8, space_after=3)


def render_cv_docx(
    plan: TailoringPlan,
    profile: CandidateProfile,
    out_path: Path,
) -> Path:
    """Render the tailored CV as a clean single-column ATS-safe .docx."""

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    doc = _setup_document(profile)
    _add_header(doc, profile)

    _add_section_heading(doc, "Summary")
    _add_paragraph(doc, plan.summary_text, space_after=2)

    if plan.selected_skills:
        _add_section_heading(doc, "Skills")
        for category, items in plan.selected_skills.items():
            clean_items = [clean_text(i) for i in items if clean_text(i)]
            if not clean_items:
                continue
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(1)
            p.paragraph_format.line_spacing = 1.08
            _add_run(p, f"{clean_text(category)}: ", bold=True)
            _add_run(p, ", ".join(clean_items))

    exp_by_id = {exp.id: exp for exp in profile.experience}
    if plan.experience:
        _add_section_heading(doc, "Experience")
        for entry in plan.experience:
            exp = exp_by_id.get(entry.experience_id)
            if exp is None:
                continue
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(2)
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.keep_with_next = True
            head = clean_text(exp.role)
            if clean_text(exp.company):
                head = f"{head}, {clean_text(exp.company)}" if head else clean_text(exp.company)
            _add_run(p, head, bold=True)

            meta_parts = [clean_text(exp.start_date)]
            if clean_text(exp.end_date):
                meta_parts.append(clean_text(exp.end_date))
            meta = " - ".join([m for m in meta_parts if m])
            if clean_text(exp.location):
                meta = f"{meta} | {clean_text(exp.location)}" if meta else clean_text(exp.location)
            if meta:
                pm = doc.add_paragraph()
                pm.paragraph_format.space_before = Pt(0)
                pm.paragraph_format.space_after = Pt(1)
                pm.paragraph_format.keep_with_next = True
                _add_run(pm, meta, italic=True, size=8.8)
            for bullet in entry.bullets:
                _add_bullet(doc, bullet.text)

    proj_by_id = {proj.id: proj for proj in profile.projects}
    if plan.projects:
        _add_section_heading(doc, "Projects")
        for entry in plan.projects:
            proj = proj_by_id.get(entry.project_id)
            if proj is None:
                continue
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(2)
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.keep_with_next = True
            head = clean_text(proj.name)
            tech = ", ".join(clean_text(t) for t in proj.tech if clean_text(t))
            if tech:
                head = f"{head} | {tech}"
            _add_run(p, head, bold=True)
            url = _display_url(proj.url)
            if url:
                pu = doc.add_paragraph()
                pu.paragraph_format.space_before = Pt(0)
                pu.paragraph_format.space_after = Pt(1)
                pu.paragraph_format.keep_with_next = True
                _add_run(pu, url, italic=True, size=8.8)
            for bullet in entry.bullets:
                _add_bullet(doc, bullet.text)

    if profile.education:
        _add_section_heading(doc, "Education")
        for edu in profile.education:
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(2)
            p.paragraph_format.space_after = Pt(0)
            head = clean_text(edu.degree)
            if clean_text(edu.institution):
                head = f"{head}, {clean_text(edu.institution)}" if head else clean_text(edu.institution)
            _add_run(p, head, bold=True)
            dates = "-".join(
                d for d in [clean_text(edu.start_date), clean_text(edu.expected_graduation)] if d
            )
            meta_parts = [dates] if dates else []
            if clean_text(edu.location):
                meta_parts.append(clean_text(edu.location))
            if clean_text(edu.wam_or_gpa):
                meta_parts.append(clean_text(edu.wam_or_gpa))
            if meta_parts:
                _add_paragraph(doc, " | ".join(meta_parts), italic=True, size=8.8)
            if edu.relevant_coursework:
                coursework = ", ".join(clean_text(c) for c in edu.relevant_coursework if clean_text(c))
                if coursework:
                    pc = doc.add_paragraph()
                    pc.paragraph_format.space_before = Pt(0)
                    pc.paragraph_format.space_after = Pt(1)
                    _add_run(pc, "Relevant coursework: ", bold=True)
                    _add_run(pc, coursework)
            if edu.honors:
                honors = ", ".join(clean_text(h) for h in edu.honors if clean_text(h))
                if honors:
                    ph = doc.add_paragraph()
                    ph.paragraph_format.space_before = Pt(0)
                    ph.paragraph_format.space_after = Pt(1)
                    _add_run(ph, "Honors: ", bold=True)
                    _add_run(ph, honors)

    cert_lines = [_dict_summary_line(c) for c in profile.certifications]
    award_lines = [_dict_summary_line(a) for a in profile.awards]
    cert_lines = [c for c in cert_lines if c]
    award_lines = [a for a in award_lines if a]
    if cert_lines or award_lines:
        _add_section_heading(doc, "Certifications & Awards")
        for line in cert_lines + award_lines:
            _add_bullet(doc, line)

    languages = [clean_text(lang) for lang in profile.languages if clean_text(lang)]
    if languages:
        _add_section_heading(doc, "Languages")
        _add_paragraph(doc, ", ".join(languages), space_after=2)

    doc.save(str(out))
    return out


def render_cover_docx(
    plan: TailoringPlan,
    profile: CandidateProfile,
    job: dict[str, Any],
    out_path: Path,
) -> Path:
    """Render the tailored cover letter as a clean single-column .docx."""

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    doc = _setup_document(profile)
    _add_header(doc, profile, name_size=17.0)

    job = job or {}
    company = clean_text(job.get("company") or "Company")
    location = clean_text(job.get("location") or "")
    meta = datetime.now(timezone.utc).strftime("%d %B %Y")
    p_meta = doc.add_paragraph()
    p_meta.paragraph_format.space_before = Pt(4)
    p_meta.paragraph_format.space_after = Pt(9)
    p_meta.paragraph_format.line_spacing = 1.15
    _add_run(p_meta, meta)
    p_meta.add_run().add_break()
    _add_run(p_meta, company)
    if location:
        p_meta.add_run(" | ")
        _add_run(p_meta, location)

    _add_paragraph(doc, plan.cover_letter_salutation, space_after=8)
    for idx, para in enumerate(plan.cover_letter_paragraphs):
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(8 if idx == len(plan.cover_letter_paragraphs) - 1 else 6)
        p.paragraph_format.line_spacing = 1.18
        _add_run(p, clean_text(para.text))

    p_close = doc.add_paragraph()
    p_close.paragraph_format.space_before = Pt(8)
    p_close.paragraph_format.space_after = Pt(0)
    _add_run(p_close, "Sincerely,")
    p_close.add_run().add_break()
    _add_run(p_close, clean_text(profile.name), bold=True)

    doc.save(str(out))
    return out
