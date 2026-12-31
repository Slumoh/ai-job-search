"""Deterministic, evidence-locked tailoring plan generation and HTML rendering."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from jobsearch.config import resolve_templates_dir
from jobsearch.models import (
    CandidateProfile,
    EvidenceItem,
    TailoredBullet,
    TailoredExperienceEntry,
    TailoredParagraph,
    TailoredProjectEntry,
    TailoringPlan,
)

TEMPLATES_DIR = resolve_templates_dir()

# ---------------------------------------------------------------------------
# Deterministic data / economics / commerce skill keyword catalogue
# Canonical label -> regex patterns (case-insensitive unless marked otherwise).
# ---------------------------------------------------------------------------
KEYWORD_PATTERNS: list[tuple[str, list[str]]] = [
    ("SQL", [r"\bsql\b"]),
    ("PostgreSQL", [r"\bpostgres(?:ql)?\b"]),
    ("MySQL", [r"\bmysql\b"]),
    ("SQLite", [r"\bsqlite\b"]),
    ("Python", [r"\bpython\b"]),
    ("pandas", [r"\bpandas\b"]),
    ("NumPy", [r"\bnumpy\b"]),
    ("statsmodels", [r"\bstatsmodels\b"]),
    ("R", [r"(?<![A-Za-z])R(?![A-Za-z])"]),  # case-sensitive language token
    ("Excel", [r"\bexcel\b", r"\bmicrosoft excel\b"]),
    ("Power Query", [r"\bpower query\b"]),
    ("VBA", [r"\bvba\b", r"\bmacros?\b"]),
    ("Power BI", [r"\bpower\s?bi\b"]),
    ("Tableau", [r"\btableau\b"]),
    ("Looker", [r"\blooker\b"]),
    ("Google Analytics", [r"\bgoogle analytics\b"]),
    ("Git", [r"\bgit\b", r"\bgithub\b"]),
    ("dbt", [r"\bdbt\b"]),
    ("Snowflake", [r"\bsnowflake\b"]),
    ("AWS", [r"\baws\b", r"\bamazon web services\b"]),
    ("Azure", [r"\bazure\b"]),
    ("GCP", [r"\bgcp\b", r"\bgoogle cloud\b"]),
    ("Jira", [r"\bjira\b"]),
    ("Salesforce", [r"\bsalesforce\b"]),
    ("HubSpot", [r"\bhubspot\b"]),
    ("CRM", [r"\bcrm\b", r"\bcrms\b"]),
    ("ERP", [r"\berp\b"]),
    ("SAP", [r"\bsap\b"]),
    ("Xero", [r"\bxero\b"]),
    ("QuickBooks", [r"\bquickbooks\b"]),
    ("Economics", [r"\beconomics\b", r"\beconomic\b"]),
    ("Econometrics", [r"\beconometrics?\b", r"\bcausal inference\b"]),
    ("Data Analytics", [r"\bdata analytics?\b"]),
    ("Statistics", [r"\bstatistics\b", r"\bstatistical analysis\b"]),
    ("Regression Analysis", [r"\bregression(?:\s+analysis|\s+modell?ing)?\b"]),
    ("Forecasting", [r"\bforecast(?:ing)?\b"]),
    ("Pricing", [r"\bpricing\b", r"\bprice elasticity\b"]),
    ("Demand Planning", [r"\bdemand planning\b", r"\bdemand forecast(?:ing)?\b"]),
    ("Inventory", [r"\binventory\b"]),
    ("Supply Chain", [r"\bsupply chain\b"]),
    ("Procurement", [r"\bprocurement\b"]),
    ("Financial Modelling", [r"\bfinancial modell?ing\b", r"\bfinancial analysis\b"]),
    ("Budgeting", [r"\bbudget(?:ing)?\b"]),
    ("FP&A", [r"\bfp&a\b", r"\bfinancial planning\b"]),
    ("Accounting", [r"\baccounting\b"]),
    ("Bookkeeping", [r"\bbookkeeping\b", r"\bbookkeeper\b"]),
    ("Risk Analysis", [r"\brisk (?:analysis|analyst|management)\b", r"\bcredit risk\b"]),
    ("Market Research", [r"\bmarket research\b"]),
    ("Data Quality", [r"\bdata quality\b", r"\bdata hygiene\b"]),
    ("Data Cleaning", [r"\bdata cleaning\b", r"\bdata cleansing\b"]),
    ("Data Validation", [r"\bdata validation\b"]),
    ("Data Governance", [r"\bdata governance\b"]),
    ("Master Data", [r"\bmaster data\b"]),
    ("Data Entry", [r"\bdata entry\b", r"\border entry\b"]),
    ("Data Processing", [r"\bdata processing\b"]),
    ("ETL", [r"\betl\b", r"\bdata pipelines?\b"]),
    ("Data Visualisation", [r"\bdata visuali[sz]ation\b", r"\bvisuali[sz]ation\b"]),
    ("Dashboards", [r"\bdashboards?\b"]),
    ("Reporting", [r"\breporting\b", r"\breports?\b"]),
    ("KPI Reporting", [r"\bkpis?\b", r"\bkpi reporting\b"]),
    ("Business Intelligence", [r"\bbusiness intelligence\b", r"\bbi analyst\b"]),
    ("Stakeholder Management", [r"\bstakeholder(?:s| management)?\b"]),
    ("Presentation", [r"\bpresentation(?:s)?\b"]),
    ("Compliance", [r"\bcompliance\b"]),
    ("Revenue Operations", [r"\brevenue operations\b", r"\brevops\b"]),
    ("Sales Operations", [r"\bsales operations\b"]),
    ("Commercial Analysis", [r"\bcommercial (?:analysis|analyst)\b"]),
    ("Customer Segmentation", [r"\bcustomer segmentation\b"]),
    ("A/B Testing", [r"\ba/?b testing\b", r"\bexperimentation\b"]),
    ("Machine Learning", [r"\bmachine learning\b", r"\bml\b"]),
]

# Lane hints used to choose the best matching summary variant when no explicit
# role_lane is attached to the job.
LANE_HINTS: dict[str, list[str]] = {
    "gateway_data_commercial": [
        "data analyst",
        "junior data analyst",
        "commercial analyst",
        "reporting coordinator",
        "data coordinator",
        "data operations",
        "data ops",
        "data quality",
        "data steward",
        "data governance",
        "revenue operations",
        "revops",
        "sales operations",
        "pricing analyst",
        "pricing",
        "commercial",
        "supply chain analyst",
        "demand planner",
        "demand analyst",
        "inventory analyst",
        "procurement analyst",
        "insights analyst",
        "insights officer",
        "risk analyst",
        "credit risk",
        "fraud operations",
        "marketing analyst",
        "growth analyst",
        "economics",
        "economist",
        "fp&a",
        "business analyst",
    ],
    "remote_data_ops_bi": [
        "crm",
        "hubspot",
        "salesforce",
        "master data",
        "catalog",
        "e-commerce",
        "ecommerce",
        "reporting analyst",
        "business intelligence",
        "bi analyst",
        "power bi",
        "tableau",
        "looker",
        "sql",
        "bookkeeping",
        "accounts assistant",
        "financial operations",
        "research assistant",
        "market research",
        "data operations",
        "data ops",
    ],
    "remote_data_entry": [
        "data entry",
        "data processing",
        "data clerk",
        "order entry",
        "records clerk",
        "data capture",
    ],
    "ai_eval_gig": [
        "ai trainer",
        "ai evaluator",
        "rlhf",
        "data annotation",
        "model evaluation",
        "model evaluator",
        "annotation",
    ],
    "student_intern_grad": [
        "intern",
        "internship",
        "vacationer",
        "cadet",
        "graduate program",
        "graduate",
        "undergraduate",
        "student",
        "co-op",
        "penultimate",
        "trainee",
    ],
}

_BANNED_FALLBACK_WORDS = ("passionate about", "leverage my skills", "hit the ground running")


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------
def clean_text(value: Any) -> str:
    """Normalize whitespace and remove em/en dashes + template braces safely."""

    if value is None:
        return ""
    text = str(value).replace("\u2014", "-").replace("\u2013", "-")
    text = text.replace("{{", "{").replace("}}", "}")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _ensure_period(text: str) -> str:
    text = clean_text(text)
    if not text:
        return ""
    if text[-1] in ".!?":
        return text
    return text + "."


def _lower_first(text: str) -> str:
    text = clean_text(text)
    if not text:
        return text
    first = text.split()[0]
    if len(first) > 1 and first.isupper():
        return text
    if text[0].isupper():
        return text[0].lower() + text[1:]
    return text


def _i_clause(text: str) -> str:
    text = clean_text(text)
    if not text:
        return ""
    low = text.lower()
    if low.startswith(("i ", "my ", "we ")):
        return _ensure_period(text)
    return _ensure_period("I " + _lower_first(text))


def _shorten_words(text: str, max_words: int) -> str:
    words = clean_text(text).rstrip(".,;:").split()
    if len(words) > max_words:
        words = words[:max_words]
    return " ".join(words).rstrip(",;:")


def _clamp_text(text: str, min_len: int, max_len: int) -> str:
    text = clean_text(text)
    if len(text) > max_len:
        cut = text[:max_len]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        text = cut.rstrip(" ,;:-")
        if text and text[-1] not in ".!?":
            text += "."
    if len(text) < min_len:
        filler = " Focused on accurate analysis and clear reporting."
        while len(text) < min_len:
            room = max_len - len(text)
            if room <= 0:
                break
            text += filler[:room]
    return text


def _display_url(url: str) -> str:
    url = clean_text(url)
    if not url:
        return ""
    url = re.sub(r"^https?://", "", url, flags=re.IGNORECASE)
    return url.rstrip("/")


def _kw_in_text(text_low: str, keyword_low: str) -> bool:
    if not keyword_low:
        return False
    return re.search(
        rf"(?<![a-z0-9]){re.escape(keyword_low)}(?![a-z0-9])", text_low
    ) is not None


# ---------------------------------------------------------------------------
# Keyword extraction
# ---------------------------------------------------------------------------
def extract_jd_keywords(jd_text: str) -> list[str]:
    """Deterministically extract data/economics/commerce skills & tools from a JD.

    Returns canonical labels ordered by first appearance in the posting text.
    """

    text = jd_text or ""
    found: list[tuple[int, str]] = []
    for canonical, patterns in KEYWORD_PATTERNS:
        earliest: int | None = None
        for pattern in patterns:
            flags = 0 if canonical == "R" else re.IGNORECASE
            m = re.search(pattern, text, flags)
            if m is not None:
                if earliest is None or m.start() < earliest:
                    earliest = m.start()
        if earliest is not None:
            found.append((earliest, canonical))
    # Stable sort by first occurrence, canonical tie-break.
    found.sort(key=lambda pair: (pair[0], pair[1]))
    seen: set[str] = set()
    result: list[str] = []
    for _, canonical in found:
        key = canonical.lower()
        if key not in seen:
            seen.add(key)
            result.append(canonical)
    return result


# ---------------------------------------------------------------------------
# Evaluation normalization & scoring
# ---------------------------------------------------------------------------
def _normalize_evaluation(evaluation: Any) -> dict[str, Any]:
    if not evaluation:
        return {}
    if not isinstance(evaluation, dict):
        if hasattr(evaluation, "model_dump"):
            evaluation = evaluation.model_dump(mode="json")
        else:
            return {}
    data = dict(evaluation)
    scores = data.pop("scores_json", None)
    if isinstance(scores, str):
        try:
            parsed = json.loads(scores)
        except Exception:
            parsed = {}
    elif isinstance(scores, dict):
        parsed = dict(scores)
    else:
        parsed = {}
    if isinstance(parsed, dict) and parsed:
        data = {**parsed, **data}

    # Evaluation scores are persisted as {"submission": {...}, "computed": {...}}.
    # Flatten nested payloads so tailoring hints (required_keywords,
    # recommended_projects, company_specific_hook, ...) are consumed.
    for nested_key in ("computed", "submission"):
        nested = data.get(nested_key)
        if isinstance(nested, dict):
            for key, value in nested.items():
                data.setdefault(key, value)
    return data


def _as_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in re.split(r"[,;\n]", value) if part.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [str(value).strip()]


def _build_keyword_weights(
    jd_text: str, evaluation: dict[str, Any], job: dict[str, Any]
) -> dict[str, float]:
    weights: dict[str, float] = {}

    def add(kw: str, weight: float) -> None:
        key = clean_text(kw).lower()
        if not key:
            return
        weights[key] = max(weights.get(key, 0.0), weight)

    jd_keywords = extract_jd_keywords(jd_text)
    for kw in jd_keywords:
        add(kw, 1.0)
    for kw in _as_string_list(evaluation.get("required_keywords")):
        add(kw, 3.5)
    for kw in _as_string_list(evaluation.get("preferred_keywords")):
        add(kw, 2.5)
    for kw in _as_string_list(evaluation.get("supported_keywords")):
        add(kw, 1.5)
    for kw in _as_string_list(job.get("skills")):
        add(kw, 1.5)
    return weights


def _score_text(text: str, tags: list[str] | None, weights: dict[str, float]) -> float:
    if not weights:
        return 0.0
    text_low = clean_text(text).lower()
    tag_low = " ".join(clean_text(t) for t in (tags or [])).lower()
    score = 0.0
    for kw, weight in weights.items():
        if _kw_in_text(text_low, kw):
            score += weight
        elif tag_low and _kw_in_text(tag_low, kw):
            score += weight * 0.6
    return score


def _select_bullets(
    bullets: list[EvidenceItem],
    weights: dict[str, float],
    *,
    max_count: int,
    min_count: int,
) -> list[tuple[float, EvidenceItem]]:
    scored: list[tuple[float, int, EvidenceItem]] = []
    for idx, bullet in enumerate(bullets):
        score = _score_text(bullet.text, bullet.tags, weights)
        score += 0.5 * _score_text(" ".join(bullet.metrics), [], weights)
        scored.append((score, idx, bullet))
    scored.sort(key=lambda item: (-item[0], item[1]))

    positive = [item for item in scored if item[0] > 0][:max_count]
    picked = list(positive)
    if len(picked) < min_count:
        for item in scored:
            if item not in picked:
                picked.append(item)
            if len(picked) >= min_count:
                break
    picked = picked[:max_count]
    return [(score, bullet) for score, _, bullet in picked]


def _choose_summary(
    profile: CandidateProfile, job: dict[str, Any], jd_text: str
) -> str:
    variants = profile.summary_variants or {}
    if variants:
        jd_low = jd_text.lower()
        role_lane = str(job.get("role_lane") or "").strip().lower()
        best_key: str | None = None
        best_score = -1.0
        for key in variants:
            key_low = key.strip().lower()
            score = 0.0
            if role_lane and key_low == role_lane:
                score += 100.0
            for hint in LANE_HINTS.get(key_low, []):
                if _kw_in_text(jd_low, hint):
                    score += 3.0
            tokens = [
                token
                for token in re.split(r"[_\-/]+", key_low)
                if token and token not in {"remote", "ops", "bi", "and", "general"}
            ]
            for token in tokens:
                if _kw_in_text(jd_low, token):
                    score += 1.0
            if score > best_score:
                best_score = score
                best_key = key
        if best_key is not None:
            return _clamp_text(variants[best_key], 40, 450)

    # Deterministic fallback synthesized only from profile facts.
    pieces: list[str] = []
    edu = profile.education[0] if profile.education else None
    if profile.headline.strip():
        pieces.append(_ensure_period(profile.headline))
    elif edu is not None:
        pieces.append(_ensure_period(f"{edu.degree} at {edu.institution}"))
    else:
        pieces.append("Early-career candidate.")

    if edu is not None and edu.degree.lower() not in " ".join(pieces).lower():
        pieces.append(_ensure_period(f"Currently completing {edu.degree} at {edu.institution}"))

    flat_skills: list[str] = []
    for items in (profile.skills or {}).values():
        for item in items:
            short = re.sub(r"\s*\([^)]*\)", "", item).strip()
            if short and short.lower() not in {s.lower() for s in flat_skills}:
                flat_skills.append(short)
    if flat_skills:
        pieces.append(_ensure_period(f"Hands-on experience with {', '.join(flat_skills[:4])}"))
    text = " ".join(pieces)
    if len(text) < 40:
        text = _clamp_text(text + " Focused on accurate analysis and clear reporting.", 40, 450)
    return _clamp_text(text, 40, 450)


def _select_skills(
    profile: CandidateProfile, weights: dict[str, float]
) -> dict[str, list[str]]:
    skills = profile.skills or {}
    if not skills:
        return {}
    ranked: list[tuple[float, int, str, list[str], list[str]]] = []
    for idx, (category, items) in enumerate(skills.items()):
        matched: list[str] = []
        total_score = 0.0
        for item in items:
            item_score = _score_text(item, [], weights)
            total_score += item_score
            if item_score > 0:
                matched.append(item)
        ranked.append((total_score, idx, category, list(items), matched))
    ranked.sort(key=lambda row: (-row[0], row[1]))

    selected: dict[str, list[str]] = {}
    total_selected = 0
    for score, _, category, items, matched in ranked[:2]:
        chosen = matched[:5] if matched else items[:4]
        if not chosen:
            continue
        selected[category] = chosen
        total_selected += len(chosen)
    if total_selected < 3:
        # Ensure a useful skills block using only real profile skills.
        for score, idx, category, items, matched in ranked:
            if category in selected:
                continue
            if len(selected) >= 2:
                break
            chosen = (matched or items)[:4]
            if chosen:
                selected[category] = chosen
    return selected


# ---------------------------------------------------------------------------
# Outreach note
# ---------------------------------------------------------------------------
def _word_count(text: str) -> int:
    return len(re.findall(r"\S+", text))


def _compose_outreach_note(
    *,
    company: str,
    title: str,
    candidate_name: str,
    proof: str,
    degree_line: str,
    project_line: str,
    skills_phrase: str,
    availability: str,
) -> str:
    """Build a crisp hiring-manager outreach note tuned to 75-110 words."""

    company = clean_text(company) or "your company"
    title = clean_text(title) or "role"
    candidate_name = clean_text(candidate_name) or "Candidate"
    head = f"Hi {company} team, I recently applied for the {title} role."
    skills_sent = (
        f"I am keen to contribute to your team's work in {clean_text(skills_phrase)}."
        if skills_phrase
        else "I am keen to contribute to your team's work."
    )
    tail = "Happy to share more detail or answer any questions."
    sign = f"Thanks for your time, {candidate_name}."

    optional: list[str] = []
    if degree_line:
        optional.append(_ensure_period(degree_line))
    if project_line:
        optional.append(_ensure_period(project_line))

    fillers = [
        "My CV is attached with further detail on my background.",
        "I would welcome a brief conversation about the role and your team's priorities.",
        "Thank you for considering my application.",
    ]
    if availability:
        fillers.insert(0, _ensure_period(f"I am available {availability}"))
    extras = [
        "I would be glad to provide references or work samples on request.",
        "I am happy to provide any additional information you need.",
    ]

    proof_clean = clean_text(proof).rstrip(".,;:")

    def assemble(proof_words: int, opt_count: int, filler_count: int) -> str:
        parts = [head]
        if proof_clean:
            parts.append(
                "One relevant example: "
                + _lower_first(_shorten_words(proof_clean, proof_words))
                + "."
            )
        parts.extend(optional[:opt_count])
        parts.append(skills_sent)
        parts.append(tail)
        parts.extend(fillers[:filler_count])
        parts.append(sign)
        return " ".join(parts)

    # Start with everything; shrink proof / optional sentences to respect <=110.
    for proof_words in range(22, 5, -2):
        for opt_count in (2, 1, 0):
            note = assemble(proof_words, opt_count, 0)
            if _word_count(note) <= 110:
                # Pad up to at least 75 words if possible.
                filler_count = 0
                while _word_count(note) < 75 and filler_count < len(fillers):
                    candidate = assemble(proof_words, opt_count, filler_count + 1)
                    if _word_count(candidate) > 110:
                        break
                    note = candidate
                    filler_count += 1
                for extra in extras:
                    if _word_count(note) >= 75:
                        break
                    candidate = note + " " + extra
                    if _word_count(candidate) <= 110:
                        note = candidate
                return note

    # Last resort for very sparse profiles: build from fixed sentences.
    note = " ".join(part for part in [head, skills_sent, tail, fillers[1], fillers[2], sign] if part)
    for extra in fillers + extras:
        if _word_count(note) >= 75:
            break
        candidate = note + " " + extra
        if _word_count(candidate) <= 110:
            note = candidate
    return note[:900]


def build_hiring_manager_outreach_note(
    plan: TailoringPlan, profile: CandidateProfile, job: dict[str, Any]
) -> str:
    """Return the plan's outreach note, or deterministically build one."""

    if plan.outreach_note.strip():
        return clean_text(plan.outreach_note)
    company = clean_text(job.get("company") or "your company")
    title = clean_text(job.get("title") or plan.target_title)
    proof = ""
    if plan.experience and plan.experience[0].bullets:
        proof = plan.experience[0].bullets[0].text
    elif plan.projects and plan.projects[0].bullets:
        proof = plan.projects[0].bullets[0].text
    elif plan.summary_text:
        proof = plan.summary_text
    degree_line = ""
    if profile.education:
        edu = profile.education[0]
        if edu.degree and edu.institution:
            degree_line = f"I am completing a {edu.degree} at {edu.institution}"
    project_line = ""
    if plan.projects:
        proj = next((p for p in profile.projects if p.id == plan.projects[0].project_id), None)
        if proj is not None and proj.name:
            tech = ", ".join(proj.tech[:2])
            project_line = (
                f"I have also built the {proj.name} project using {tech}"
                if tech
                else f"I have also built the {proj.name} project"
            )
    skills_phrase = ""
    for items in list(plan.selected_skills.values())[:1]:
        shorts = [re.sub(r"\s*\([^)]*\)", "", item).strip() for item in items[:3]]
        skills_phrase = ", ".join(s for s in shorts if s)
    availability = clean_text(profile.answer_bank.availability_hours_per_week)
    return _compose_outreach_note(
        company=company,
        title=title,
        candidate_name=profile.name,
        proof=proof,
        degree_line=degree_line,
        project_line=project_line,
        skills_phrase=skills_phrase,
        availability=availability,
    )


# ---------------------------------------------------------------------------
# Deterministic tailoring plan
# ---------------------------------------------------------------------------
def build_deterministic_tailoring_plan(
    job: dict[str, Any],
    profile: CandidateProfile,
    evaluation: dict[str, Any] | None = None,
) -> TailoringPlan:
    """Build a fully evidence-locked tailoring plan without any LLM tokens."""

    job = job or {}
    eval_data = _normalize_evaluation(evaluation)
    title = clean_text(job.get("title") or "Target Role")
    company = clean_text(job.get("company") or "Company")
    jd_text = "\n".join(
        part
        for part in [
            title,
            clean_text(
                job.get("description_md")
                or job.get("description_text")
                or job.get("description")
                or ""
            ),
            " ".join(_as_string_list(job.get("skills"))),
        ]
        if part
    )
    weights = _build_keyword_weights(jd_text, eval_data, job)

    evidence_map = profile.all_evidence_map()
    if not evidence_map:
        raise ValueError("Candidate profile has no evidence items to tailor from")

    # --- Experience + bullets ------------------------------------------------
    exp_ranked: list[tuple[float, int, Any, list[tuple[float, EvidenceItem]]]] = []
    for idx, exp in enumerate(profile.experience):
        if not exp.bullets:
            continue
        context_score = _score_text(
            f"{exp.role} {exp.company} {exp.context}", [], weights
        )
        picked = _select_bullets(
            exp.bullets,
            weights,
            max_count=3,
            min_count=2 if len(exp.bullets) >= 2 else 1,
        )
        entry_score = (picked[0][0] if picked else 0.0) + 0.25 * context_score
        exp_ranked.append((entry_score, idx, exp, picked))
    exp_ranked.sort(key=lambda row: (-row[0], row[1]))

    selected_experiences: list[TailoredExperienceEntry] = []
    top_exp_bullet: tuple[Any, EvidenceItem] | None = None
    for _, _, exp, picked in exp_ranked[:2]:
        if not picked:
            continue
        bullets = [
            TailoredBullet(
                evidence_id=bullet.id,
                text=_clamp_text(clean_text(bullet.text), 10, 260),
            )
            for _, bullet in picked
        ]
        selected_experiences.append(
            TailoredExperienceEntry(experience_id=exp.id, bullets=bullets)
        )
        if top_exp_bullet is None:
            top_exp_bullet = (exp, picked[0][1])

    # --- Projects + bullets (relevance weighted, top 2) ---------------------
    recommended = [item.lower() for item in _as_string_list(eval_data.get("recommended_projects"))]
    proj_ranked: list[tuple[float, int, Any, list[tuple[float, EvidenceItem]]]] = []
    for idx, proj in enumerate(profile.projects):
        if not proj.bullets:
            continue
        project_text = " ".join(
            [proj.name, proj.summary, " ".join(proj.tech), " ".join(proj.tags)]
        )
        context_score = _score_text(project_text, proj.tags, weights)
        picked = _select_bullets(proj.bullets, weights, max_count=2, min_count=1)
        entry_score = (picked[0][0] if picked else 0.0) + 0.5 * context_score
        proj_id_low = proj.id.lower()
        proj_name_low = proj.name.lower()
        if any(rec and (rec == proj_id_low or rec in proj_name_low) for rec in recommended):
            entry_score += 5.0
        proj_ranked.append((entry_score, idx, proj, picked))
    proj_ranked.sort(key=lambda row: (-row[0], row[1]))

    selected_projects: list[TailoredProjectEntry] = []
    top_proj_bullet: tuple[Any, EvidenceItem] | None = None
    for _, _, proj, picked in proj_ranked[:2]:
        if not picked:
            continue
        bullets = [
            TailoredBullet(
                evidence_id=bullet.id,
                text=_clamp_text(clean_text(bullet.text), 10, 260),
            )
            for _, bullet in picked
        ]
        selected_projects.append(
            TailoredProjectEntry(project_id=proj.id, bullets=bullets)
        )
        if top_proj_bullet is None:
            top_proj_bullet = (proj, picked[0][1])

    # --- Summary + cited evidence -------------------------------------------
    summary_text = _choose_summary(profile, job, jd_text)
    summary_ids: list[str] = []
    for exp_entry in selected_experiences:
        for bullet in exp_entry.bullets:
            if bullet.evidence_id not in summary_ids:
                summary_ids.append(bullet.evidence_id)
            if len(summary_ids) >= 2:
                break
        if len(summary_ids) >= 2:
            break
    for proj_entry in selected_projects:
        if len(summary_ids) >= 2:
            break
        for bullet in proj_entry.bullets:
            if bullet.evidence_id not in summary_ids:
                summary_ids.append(bullet.evidence_id)
            break
    if not summary_ids and selected_experiences:
        summary_ids.append(selected_experiences[0].bullets[0].evidence_id)
    if not summary_ids and selected_projects:
        summary_ids.append(selected_projects[0].bullets[0].evidence_id)
    edu = profile.education[0] if profile.education else None
    if edu is not None:
        if not summary_ids:
            summary_ids.append(edu.id)
        elif len(summary_ids) < 3:
            summary_ids.append(edu.id)
    if not summary_ids:
        summary_ids = [next(iter(evidence_map))]
    # Keep only real evidence IDs.
    summary_ids = [eid for eid in summary_ids if eid in evidence_map]
    if not summary_ids:
        summary_ids = [next(iter(evidence_map))]

    # --- Selected skills -----------------------------------------------------
    selected_skills = _select_skills(profile, weights)

    # --- Cover letter paragraphs --------------------------------------------
    paragraphs: list[TailoredParagraph] = []

    # Paragraph 1: role + education + optional numeric-free hook.
    opening = f"I am applying for the {title} role at {company}."
    if edu is not None:
        if edu.institution:
            clause = f"I am completing a {edu.degree} at {edu.institution}"
        else:
            clause = f"I am completing a {edu.degree}"
        if edu.expected_graduation:
            clause += f", with graduation expected in {edu.expected_graduation}"
        opening += " " + _ensure_period(clause)
    elif profile.headline:
        opening += " " + _ensure_period(profile.headline)
    hook = clean_text(eval_data.get("company_specific_hook") or "")
    if hook and not re.search(r"\d", hook):
        opening += " " + _ensure_period(hook)
    p1_ids = [edu.id] if edu is not None and edu.id in evidence_map else summary_ids[:1]
    paragraphs.append(
        TailoredParagraph(
            text=_clamp_text(opening, 20, 700),
            evidence_ids=p1_ids,
        )
    )

    # Paragraph 2: concrete evidence examples.
    evidence_sentences: list[str] = []
    p2_ids: list[str] = []
    if top_exp_bullet is not None:
        exp_obj, bullet_obj = top_exp_bullet
        evidence_sentences.append(
            f"At {clean_text(exp_obj.company) or 'work'}, {_i_clause(bullet_obj.text)}"
        )
        p2_ids.append(bullet_obj.id)
    if top_proj_bullet is not None:
        proj_obj, bullet_obj = top_proj_bullet
        evidence_sentences.append(
            f"In the {clean_text(proj_obj.name)} project, {_i_clause(bullet_obj.text)}"
        )
        if bullet_obj.id not in p2_ids:
            p2_ids.append(bullet_obj.id)
    if not evidence_sentences:
        if edu is not None and edu.relevant_coursework:
            evidence_sentences.append(
                "Relevant coursework includes "
                + ", ".join(clean_text(c) for c in edu.relevant_coursework[:5])
                + "."
            )
            p2_ids.append(edu.id)
        else:
            evidence_sentences.append(
                "My background includes " + _ensure_period(summary_text)
            )
            p2_ids.append(summary_ids[0])
    p2_text = _clamp_text(" ".join(evidence_sentences), 20, 700)
    paragraphs.append(
        TailoredParagraph(text=p2_text, evidence_ids=p2_ids or summary_ids[:1])
    )

    # Paragraph 3: availability / close.
    closing = f"I would welcome the chance to discuss how I can contribute to {company}."
    work_rights = clean_text(profile.answer_bank.work_authorization_au)
    availability = clean_text(profile.answer_bank.availability_hours_per_week)
    if work_rights:
        closing += f" Work authorization: {work_rights}."
    if availability:
        closing += f" Availability: {availability}."
    closing += " Thank you for your time and consideration."
    p3_ids = [edu.id] if edu is not None and edu.id in evidence_map else summary_ids[:1]
    paragraphs.append(
        TailoredParagraph(
            text=_clamp_text(closing, 20, 700),
            evidence_ids=p3_ids,
        )
    )

    # --- Screening answers ---------------------------------------------------
    bank = profile.answer_bank
    answers: dict[str, str] = {
        "work_authorization_au": bank.work_authorization_au,
        "requires_sponsorship": str(bank.requires_sponsorship).lower(),
        "availability_hours_per_week": bank.availability_hours_per_week,
        "notice_period": bank.notice_period,
        "expected_hourly_aud": str(bank.expected_hourly_aud),
        "expected_salary_aud_fte": str(bank.expected_salary_aud_fte),
        "expected_hourly_usd_remote": str(bank.expected_hourly_usd_remote),
        "willing_to_relocate": str(bank.willing_to_relocate).lower(),
        "commute_cities": ", ".join(bank.commute_cities),
    }
    answers.update({str(k): str(v) for k, v in (bank.custom_answers or {}).items()})

    # --- Outreach note (crisp ~90-word hiring-manager note) ------------------
    proof = ""
    if top_exp_bullet is not None:
        proof = top_exp_bullet[1].text
    elif top_proj_bullet is not None:
        proof = top_proj_bullet[1].text
    degree_line = ""
    if edu is not None and edu.degree and edu.institution:
        degree_line = f"I am completing a {edu.degree} at {edu.institution}"
    project_line = ""
    if top_proj_bullet is not None:
        proj_obj = top_proj_bullet[0]
        tech = ", ".join(proj_obj.tech[:2])
        project_line = (
            f"I have also built the {proj_obj.name} project using {tech}"
            if tech
            else f"I have also built the {proj_obj.name} project"
        )
    skills_phrase = ""
    for items in list(selected_skills.values())[:1]:
        shorts = [re.sub(r"\s*\([^)]*\)", "", item).strip() for item in items[:3]]
        skills_phrase = ", ".join(s for s in shorts if s)
    outreach_note = _compose_outreach_note(
        company=company,
        title=title,
        candidate_name=profile.name,
        proof=proof,
        degree_line=degree_line,
        project_line=project_line,
        skills_phrase=skills_phrase,
        availability=availability,
    )

    job_id = int(job.get("id") or 0)
    return TailoringPlan(
        job_id=job_id,
        target_title=title,
        summary_text=summary_text,
        summary_evidence_ids=summary_ids,
        selected_skills=selected_skills,
        experience=selected_experiences,
        projects=selected_projects,
        cover_letter_salutation="Dear Hiring Team,",
        cover_letter_paragraphs=paragraphs,
        screening_answers=answers,
        needs_user_questions=[],
        outreach_note=outreach_note,
        template_name="student_ats_1p",
    )


# ---------------------------------------------------------------------------
# HTML rendering
# ---------------------------------------------------------------------------
def _dict_summary_line(item: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("name", "title", "issuer", "organisation", "organization", "year", "date"):
        value = item.get(key)
        if value:
            parts.append(clean_text(value))
    if parts:
        return " - ".join(parts)
    return " - ".join(clean_text(v) for v in item.values() if str(v).strip())


def _build_template_context(
    plan: TailoringPlan, profile: CandidateProfile, job: dict[str, Any]
) -> dict[str, Any]:
    exp_by_id = {exp.id: exp for exp in profile.experience}
    proj_by_id = {proj.id: proj for proj in profile.projects}

    experiences: list[dict[str, Any]] = []
    for entry in plan.experience:
        exp = exp_by_id.get(entry.experience_id)
        if exp is None:
            continue
        experiences.append(
            {
                "role": clean_text(exp.role),
                "company": clean_text(exp.company),
                "location": clean_text(exp.location),
                "start_date": clean_text(exp.start_date),
                "end_date": clean_text(exp.end_date),
                "bullets": [clean_text(b.text) for b in entry.bullets],
            }
        )

    projects: list[dict[str, Any]] = []
    for entry in plan.projects:
        proj = proj_by_id.get(entry.project_id)
        if proj is None:
            continue
        projects.append(
            {
                "name": clean_text(proj.name),
                "url": _display_url(proj.url),
                "tech": ", ".join(clean_text(t) for t in proj.tech),
                "summary": clean_text(proj.summary),
                "bullets": [clean_text(b.text) for b in entry.bullets],
            }
        )

    education: list[dict[str, Any]] = []
    for edu in profile.education:
        dates = "-".join(filter(None, [clean_text(edu.start_date), clean_text(edu.expected_graduation)]))
        education.append(
            {
                "degree": clean_text(edu.degree),
                "institution": clean_text(edu.institution),
                "location": clean_text(edu.location),
                "dates": dates,
                "wam_or_gpa": clean_text(edu.wam_or_gpa),
                "coursework": [clean_text(c) for c in edu.relevant_coursework],
                "honors": [clean_text(h) for h in edu.honors],
            }
        )

    skills: list[dict[str, Any]] = []
    for category, items in plan.selected_skills.items():
        clean_items = [clean_text(i) for i in items if clean_text(i)]
        if clean_items:
            skills.append({"category": clean_text(category), "items": clean_items})

    certifications = [_dict_summary_line(c) for c in profile.certifications]
    awards = [_dict_summary_line(a) for a in profile.awards]

    job_view = {
        "id": job.get("id"),
        "title": clean_text(job.get("title") or plan.target_title),
        "company": clean_text(job.get("company") or "Company"),
        "location": clean_text(job.get("location") or ""),
    }
    page_format = profile.page_format if profile.page_format in {"A4", "Letter"} else "A4"

    return {
        "plan": plan,
        "profile": profile,
        "job": job_view,
        "page_format": page_format,
        "experiences": experiences,
        "projects": projects,
        "education": education,
        "skills": skills,
        "certifications": [c for c in certifications if c],
        "awards": [a for a in awards if a],
        "languages": [clean_text(lang) for lang in profile.languages if clean_text(lang)],
        "linkedin_display": _display_url(profile.linkedin_url),
        "github_display": _display_url(profile.github_url),
        "portfolio_display": _display_url(profile.portfolio_url),
        "city_state": ", ".join(
            p for p in [clean_text(profile.city), clean_text(profile.state)] if p
        ),
        "letter_date": datetime.now(timezone.utc).strftime("%d %B %Y"),
    }


def render_html_documents(
    plan: TailoringPlan,
    profile: CandidateProfile,
    job: dict[str, Any],
    out_dir: Path,
) -> tuple[Path, Path]:
    """Render ATS-safe single-column CV + cover letter HTML into ``out_dir``."""

    out_dir_path = Path(out_dir)
    out_dir_path.mkdir(parents=True, exist_ok=True)
    env = Environment(
        loader=FileSystemLoader(str(resolve_templates_dir())),
        autoescape=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    context = _build_template_context(plan, profile, job)
    cv_template = env.get_template("student_ats_1p.html.j2")
    cover_template = env.get_template("cover_letter_1p.html.j2")
    cv_html = cv_template.render(**context)
    cover_html = cover_template.render(**context)
    cv_path = out_dir_path / "cv.html"
    cover_path = out_dir_path / "cover_letter.html"
    cv_path.write_text(cv_html, encoding="utf-8")
    cover_path.write_text(cover_html, encoding="utf-8")
    return cv_path, cover_path
