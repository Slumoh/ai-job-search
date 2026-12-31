"""Automated stage-specific OA & Interview Prep Pack generator.

Precedence rule: **invite email evidence > employer playbook > generic role-family
playbook**.  Every employer stage carries an explicit confidence label
(``Confirmed`` / ``Described`` / ``Reported``) and a ``vendor_override`` supplied
from an invite email always overrides the built-in playbook.

All candidate stories, quotes and gap bridges are locked to the real evidence
ledger in :class:`CandidateProfile` — the generator never fabricates skills,
metrics or company facts.
"""

from __future__ import annotations

import copy
import hashlib
import re
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from jobsearch.config import RuntimeConfig, resolve_templates_dir
from jobsearch.db.store import JobStore
from jobsearch.models import CandidateProfile
from jobsearch.tailor.compose import _normalize_evaluation, clean_text, extract_jd_keywords

CHECKED_AT = "2026-12-31"

_HTML_TAG_STRIP_RE = re.compile(r"</?[A-Za-z!][^>]*>", re.DOTALL)
_HTML_OPEN_ANGLE_RE = re.compile(r"<(?=[A-Za-z/!])")
_UNSAFE_SCHEME_RE = re.compile(r"(?i)\b(?:javascript|vbscript)\s*:")
_DATA_HTML_RE = re.compile(r"(?i)\bdata\s*:\s*text/html")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _sanitize_md_text(value: Any) -> str:
    """Strip newlines/HTML and neutralize Markdown/link injection in text."""
    if value is None:
        return ""
    text = str(value)
    text = (
        text.replace("\r\n", " ")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("\t", " ")
    )
    text = _CONTROL_CHARS_RE.sub(" ", text)
    text = _HTML_TAG_STRIP_RE.sub("", text)
    text = _HTML_OPEN_ANGLE_RE.sub("&lt;", text)
    text = _UNSAFE_SCHEME_RE.sub("", text)
    text = _DATA_HTML_RE.sub("", text)
    # Prevent embedded horizontal-rule/front-matter delimiter sequences.
    text = re.sub(r"-{3,}", "-", text)
    # Escape brackets so untrusted text cannot create Markdown links/images.
    text = re.sub(r"(?<!\\)\[", r"\\[", text)
    text = re.sub(r"(?<!\\)\]", r"\\]", text)
    return clean_text(text)


def _sanitize_md_url(value: Any) -> str:
    """Allow only absolute http(s) URLs in rendered Markdown links."""
    if value is None:
        return ""
    raw = str(value).strip()
    if not raw:
        return ""
    raw = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", "", raw)
    low = raw.lower()
    if not (low.startswith("http://") or low.startswith("https://")):
        return ""
    raw = (
        raw.replace(" ", "%20")
        .replace("<", "")
        .replace(">", "")
        .replace('"', "%22")
        .replace("'", "%27")
        .replace("(", "%28")
        .replace(")", "%29")
    )
    return raw


def _sanitize_prep_context(value: Any, key: str = "") -> Any:
    if isinstance(value, dict):
        return {
            k: _sanitize_prep_context(v, str(k).lower()) for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_prep_context(v, key) for v in value]
    if isinstance(value, str):
        key_low = key.lower()
        if (
            key_low in {"url", "href", "uri", "link"}
            or key_low.endswith("_url")
            or key_low in {"linkedin_url", "portfolio_url", "github_url"}
        ):
            return _sanitize_md_url(value)
        return _sanitize_md_text(value)
    return value

CONFIDENCE_CONFIRMED = "Confirmed"
CONFIDENCE_DESCRIBED = "Described"
CONFIDENCE_REPORTED = "Reported"

INTEGRITY_NOTE = (
    "This pack is for practice only. Do not use live AI assistance, leaked questions, "
    "or another person during an assessment. Employers may use proctoring, identity "
    "checks and AI-answer detection."
)


def _src(label: str, url: str, used_for: str = "") -> dict[str, str]:
    return {"label": label, "url": url, "used_for": used_for, "checked_at": CHECKED_AT}


# ---------------------------------------------------------------------------
# Platform / vendor profiles (practice links + recognised alias -> display name)
# ---------------------------------------------------------------------------
VENDOR_ALIASES: list[tuple[str, str, list[str]]] = [
    (
        "cappfinity",
        "Cappfinity",
        ["cappfinity", "cappfinity.com", "candidate zone", "emerging talent assessment"],
    ),
    (
        "criteria",
        "Criteria Corp",
        ["criteria corp", "criteria", "criteriacorp", "cognify", "emotify", "revelian"],
    ),
    ("hirevue", "HireVue", ["hirevue", "hirevue.com"]),
    ("shl", "SHL", ["shl", "shldirect", "verify interactive", "verify g+", "opq"]),
    (
        "korn ferry",
        "Korn Ferry",
        ["korn ferry", "kornferry", "talent q", "talentq"],
    ),
    ("arctic shores", "Arctic Shores", ["arctic shores", "arcticshores"]),
    ("sova", "Sova", ["sova", "sovaassessment"]),
    ("hackerrank", "HackerRank", ["hackerrank", "hacker rank"]),
    ("vervoe", "Vervoe", ["vervoe"]),
    ("vidcruiter", "VidCruiter", ["vidcruiter"]),
    ("vieple", "Vieple", ["vieple"]),
    ("harver", "Harver/pymetrics", ["pymetrics", "harver", "harver/pymetrics"]),
    ("cut-e", "cut-e/Aon", ["cut-e", "cut e", "aon"]),
]

PLATFORMS: dict[str, dict[str, Any]] = {
    "cappfinity": {
        "name": "Cappfinity",
        "aliases": ["Cappfinity", "Cappfinity Candidate Zone"],
        "format": (
            "Strengths + simulation assessment; task-based scenarios, asynchronous video, "
            "practice zone and personalised strengths report. Scoring may be AI-assisted or human."
        ),
        "practice_url": "https://cappfinity.com/solutions/for-talent-leaders/assessments/emerging-talent-assessment/",
        "scoring_focus": ["strengths", "judgement", "simulation", "pacing"],
        "prep_actions": [
            "Open the employer/Cappfinity practice zone and complete it once.",
            "Do not over-polish responses; some questions are time-factored and score pace.",
            "Explain your reasoning plainly and stay consistent with your real examples.",
        ],
    },
    "criteria": {
        "name": "Criteria Corp",
        "aliases": ["Criteria Corp", "Criteria", "Revelian", "Cognify", "CCAT", "Emotify"],
        "format": (
            "Game-based cognitive (Cognify: problem solving, numerical reasoning, verbal "
            "knowledge, ~10 min + tutorials), CCAT (50 Qs / 15 min, no calculator) and "
            "workplace behaviours / Emotify."
        ),
        "practice_url": "https://www.criteriacorp.com/candidates/practice-tests",
        "scoring_focus": ["problem solving", "numerical reasoning", "verbal knowledge", "workplace behaviours"],
        "prep_actions": [
            "Complete the Criteria practice tests once to learn the game mechanics.",
            "Do timed mental arithmetic and reading-speed drills; CCAT has no wrong-answer penalty.",
            "Answer workplace-behaviour items consistently, not as an ideal candidate.",
        ],
    },
    "shl": {
        "name": "SHL",
        "aliases": ["SHL", "SHL Direct", "Verify Interactive", "Verify G+", "OPQ"],
        "format": (
            "Verify Interactive numerical, deductive and inductive reasoning; Verify G+; "
            "OPQ personality (~20 min); verbal, checking, calculation, SJT and motivation."
        ),
        "practice_url": "https://www.shl.com/shldirect/en/practice-tests/",
        "scoring_focus": ["numerical reasoning", "deductive reasoning", "inductive reasoning", "OPQ"],
        "prep_actions": [
            "Complete SHL Direct practice tests under timed conditions.",
            "Practice table/percentage/CAGR/ratio questions and constraint-based logic puzzles.",
            "Read OPQ-style statements carefully and answer consistently.",
        ],
    },
    "hirevue": {
        "name": "HireVue",
        "aliases": ["HireVue", "HireVue video interview"],
        "format": (
            "On-demand video interview + assessments (games, coding, language, simulations). "
            "Most video interviews: 5-8 questions, 20-30 min (set aside 45 min); practice "
            "question; answers usually 1-3 min. AI-assisted transcripts/summaries/competency "
            "insights; HireVue says it does not use facial recognition to score candidates."
        ),
        "practice_url": "https://www.hirevue.com/candidates/interview-tips",
        "scoring_focus": ["structured STAR answers", "communication", "competency signals", "timing"],
        "prep_actions": [
            "Rehearse 3 core questions with STAR timing: 60-90s for motivation, 90-120s for examples.",
            "Use the think time to outline context -> actions -> result; answer first, detail second.",
            "Test camera, lighting, microphone and internet; look at the camera and speak 140-160 wpm.",
        ],
    },
    "arctic shores": {
        "name": "Arctic Shores",
        "aliases": ["Arctic Shores"],
        "format": (
            "Task-based behavioural/cognitive assessment: up to 9 short games/tasks, no "
            "right/wrong questions; ~45 min total; practice task first; measures natural behaviours."
        ),
        "practice_url": "https://www.arcticshores.com/candidate-guidance",
        "scoring_focus": ["natural behaviours", "decision-making", "resilience", "patterns"],
        "prep_actions": [
            "Read the candidate guidance and complete the practice task.",
            "Follow instructions carefully and complete in one sitting without distractions.",
            "Respond naturally and consistently rather than trying to game the tasks.",
        ],
    },
    "sova": {
        "name": "Sova",
        "aliases": ["Sova", "Sova Assessment"],
        "format": (
            "Blended assessment: cognitive (logical/verbal/numerical), personality, "
            "motivation, competency, SJT, checking/accuracy, learnability, skills, one-way "
            "video and virtual assessment centre."
        ),
        "practice_url": "https://www.sovaassessment.com/candidate-preparation-hub",
        "scoring_focus": ["logical reasoning", "verbal reasoning", "numerical reasoning", "SJT", "video"],
        "prep_actions": [
            "Use the Sova preparation hub practice test (SJT, video question, three ability types).",
            "Practise checking accuracy by scanning rows/columns with a repeatable system.",
            "Check the employer's re-record setting before starting.",
        ],
    },
    "korn ferry": {
        "name": "Korn Ferry",
        "aliases": ["Korn Ferry", "Talent Q"],
        "format": (
            "Ability tests: numerical, verbal, logical, checking; plus personality/behavioural "
            "assessments. Numerical = data sets + decisions; logical = symbol patterns."
        ),
        "practice_url": "https://www.kornferry.com/careers/candidates/candidate-guide-assessments",
        "scoring_focus": ["numerical reasoning", "verbal reasoning", "logical reasoning", "checking"],
        "prep_actions": [
            "Read the Korn Ferry candidate guide and complete sample questions.",
            "Practise comparing two tables quickly for checking accuracy.",
            "Work through symbol/logic patterns with a constraint checklist.",
        ],
    },
    "hackerrank": {
        "name": "HackerRank",
        "aliases": ["HackerRank"],
        "format": "Timed technical screen (coding/SQL/Python) on HackerRank.",
        "practice_url": "https://www.hackerrank.com/domains/sql",
        "scoring_focus": ["SQL/Python accuracy", "edge cases", "time management"],
        "prep_actions": [
            "Do one timed HackerRank practice set and read constraints before coding.",
            "Test edge cases (NULLs, duplicates, empty inputs) before submitting.",
        ],
    },
    "vervoe": {
        "name": "Vervoe",
        "aliases": ["Vervoe"],
        "format": (
            "Real job-task assessments: spreadsheets, presentations, code, video, text, MCQs; "
            "identity verification and AI-written/copied answer detection."
        ),
        "practice_url": "https://vervoe.com/",
        "scoring_focus": ["job-task skill", "work sample quality", "written communication"],
        "prep_actions": [
            "Practise a timed spreadsheet/SQL/writing work sample.",
            "Use your own words and show your working; identity verification may apply.",
        ],
    },
    "vidcruiter": {
        "name": "VidCruiter",
        "aliases": ["VidCruiter"],
        "format": (
            "Structured pre-recorded or live video interviews; AI notes, summaries, transcripts; "
            "automated scoring against role rubrics."
        ),
        "practice_url": "https://vidcruiter.com/",
        "scoring_focus": ["structured STAR answers", "role rubric", "timing"],
        "prep_actions": [
            "Prepare 3 STAR stories and practise timed responses to camera.",
            "Check camera framing, lighting and microphone before starting.",
        ],
    },
    "vieple": {
        "name": "Vieple",
        "aliases": ["Vieple"],
        "format": (
            "Australian pre-recorded/live video platform; think time before answering; "
            "recruiter rating, keyword/knockout screening, multi-reviewer scoring."
        ),
        "practice_url": "https://vieple.com/candidates",
        "scoring_focus": ["structured answers", "keyword coverage", "communication"],
        "prep_actions": [
            "Practise 60-120s STAR answers with a clear opening sentence.",
            "Use think time to outline key points before recording.",
        ],
    },
}

VENDOR_PLAYBOOKS = PLATFORMS


def normalize_vendor(vendor: str | None) -> str | None:
    """Map raw vendor names/domains to canonical display names."""

    raw = clean_text(vendor)
    if not raw:
        return None
    low = raw.lower()
    for _key, display, aliases in VENDOR_ALIASES:
        if low == display.lower() or any(alias in low for alias in aliases):
            return display
    return raw


def _platform_for_vendor(vendor: str | None) -> dict[str, Any] | None:
    low = (vendor or "").lower()
    if not low:
        return None
    for key, profile in PLATFORMS.items():
        aliases = [key, profile.get("name", ""), *profile.get("aliases", [])]
        if any(alias and alias.lower() in low for alias in aliases):
            return profile
    return None


def infer_vendor_from_text(text: str) -> str | None:
    """Detect an assessment vendor from invite/email text or a URL/domain."""

    low = (text or "").lower()
    if not low:
        return None
    best: tuple[int, str] | None = None
    for _key, display, aliases in VENDOR_ALIASES:
        for alias in aliases:
            pos = low.find(alias)
            if pos >= 0:
                if best is None or pos < best[0]:
                    best = (pos, display)
    return best[1] if best else None


# ---------------------------------------------------------------------------
# Built-in AU employer assessment playbook (checked 2026-12-31)
# ---------------------------------------------------------------------------
AU_EMPLOYER_PLAYBOOKS: dict[str, dict[str, Any]] = {
    "deloitte": {
        "name": "Deloitte",
        "aliases": ["deloitte", "deloitte australia", "deloitte access economics"],
        "domains": ["deloitte.com", "deloitte.com.au"],
        "vendor": "Cappfinity",
        "confidence": CONFIDENCE_CONFIRMED,
        "funnel": [
            "Apply",
            "Online Immersive Assessment (Cappfinity)",
            "Digital Interview or Job Simulation",
            "Assessment Day",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": "Cappfinity",
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Cappfinity-run Immersive Online Assessment (new version launched start of 2026; "
                    "2025 results must be retaken). Mostly untimed; some questions are time-factored "
                    "(response time counts toward score); one timed element that is not a countdown. "
                    "Practice zone + personalised strengths report."
                ),
                "duration_hint": "Mostly untimed; time-factored items score pace",
                "deadline_hours": None,
                "scoring_focus": [
                    "strengths",
                    "behavioural judgement",
                    "time-factored pacing",
                    "commercial judgement",
                ],
                "prep_actions": [
                    "Complete the Cappfinity practice zone once.",
                    "Do not over-polish Deloitte answers; pace matters on time-factored items.",
                    "Complete once: results are shared across roles.",
                ],
            },
            "video": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": (
                    "Digital Interview: 3 questions; read time before recording; one re-record "
                    "allowed; practice questions. Some roles use a Job Simulator instead "
                    "(scenario + video, practice round)."
                ),
                "duration_hint": "3 questions; 1 re-record allowed",
                "deadline_hours": None,
                "scoring_focus": ["motivation", "competency examples", "communication", "reflection"],
                "prep_actions": [
                    "Practise concise 3-question video answers to camera with STAR timing.",
                    "Use the read time to outline key points; keep answers natural.",
                ],
            },
            "assessment_centre": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": (
                    "Assessment Day: group case study + 1:1 leader interview; some roles add "
                    "presentation/final interview."
                ),
                "duration_hint": "Half-day to full-day assessment day",
                "deadline_hours": None,
                "scoring_focus": ["collaboration", "commercial judgement", "communication", "leadership potential"],
                "prep_actions": [
                    "Rehearse a group-case role: structure options, quantify and include others.",
                    "Prepare two STAR leadership/teamwork stories and one case recommendation.",
                ],
            },
        },
        "sources": [
            _src("Deloitte — How we hire", "https://www.deloitte.com/au/en/careers/students/how-we-hire.html"),
            _src(
                "Cappfinity — Emerging Talent Assessment",
                "https://cappfinity.com/solutions/for-talent-leaders/assessments/emerging-talent-assessment/",
            ),
        ],
    },
    "ey": {
        "name": "EY",
        "aliases": ["ey", "ernst & young", "ernst and young", "ey australia", "ey oceania"],
        "domains": ["ey.com", "ey.com.au"],
        "vendor": "Cappfinity",
        "confidence": CONFIDENCE_CONFIRMED,
        "funnel": [
            "Apply",
            "Motivation survey",
            "Online assessment or Job Simulation (Cappfinity)",
            "Recruitment Day",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": "Cappfinity",
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Cappfinity Job Simulation ('Learning on the job'): real-world scenarios, "
                    "behavioural insight, practice round and feedback. Process can include a "
                    "motivation survey, online assessment/job simulation, then Recruitment Day "
                    "in-person or virtual (~4-6 weeks)."
                ),
                "duration_hint": "Scenario simulation + practice round",
                "deadline_hours": None,
                "scoring_focus": ["motivation", "behavioural insight", "judgement", "values fit"],
                "prep_actions": [
                    "Read the scenario, prioritise actions and explain your reasoning.",
                    "Use video responses naturally; practise a concise motivation answer.",
                ],
            },
            "assessment_centre": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": (
                    "Recruitment Day: motivational + behavioural interview with EY leaders and a "
                    "group activity/case study; in-person or virtual."
                ),
                "duration_hint": "Half-day recruitment day",
                "deadline_hours": None,
                "scoring_focus": ["motivation", "teamwork", "case judgement", "values"],
                "prep_actions": [
                    "Prepare one group-case story and one 'why EY' answer anchored in EY values.",
                    "Rehearse a concise case recommendation with risks and next steps.",
                ],
            },
        },
        "sources": [
            _src("EY — Student and entry level programs", "https://www.ey.com/en_au/careers/student-entry-level-programs"),
            _src("EY — FAQs", "https://www.ey.com/en_au/careers/faqs"),
            _src(
                "Cappfinity — EY Oceania job simulation",
                "https://cappfinity.com/resources/insight-articles/graduates-given-insight-into-working-for-ey-with-job-simulation-assessment/",
            ),
        ],
    },
    "kpmg": {
        "name": "KPMG",
        "aliases": ["kpmg", "kpmg australia"],
        "domains": ["kpmg.com.au", "kpmg.com"],
        "vendor": "Criteria Corp",
        "confidence": CONFIDENCE_CONFIRMED,
        "funnel": [
            "Apply",
            "Criteria Corp assessments",
            "In-person Assessment Centre",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": "Criteria Corp",
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "CriteriaCorp: two assessments, each ~15 min, within 48h of invitation. "
                    "First: timed game-based cognitive assessment measuring problem-solving, "
                    "numerical reasoning and verbal knowledge. Second: untimed workplace "
                    "behaviours. Results valid 12 months."
                ),
                "duration_hint": "~15 min cognitive + ~15 min workplace behaviours; 48h window",
                "deadline_hours": 48,
                "retake_valid_months": 12,
                "components": [
                    {
                        "name": "cognitive_game",
                        "timed": True,
                        "minutes": 15,
                        "measures": ["problem_solving", "numerical_reasoning", "verbal_knowledge"],
                    },
                    {"name": "workplace_behaviours", "timed": False, "minutes": 15},
                ],
                "scoring_focus": ["problem solving", "numerical reasoning", "verbal knowledge", "workplace behaviours"],
                "prep_actions": [
                    "Complete 10 minutes of Criteria practice games and a short mental arithmetic set.",
                    "Rehearse 3 evidence stories for the behavioural items; answer consistently.",
                    "Note the 48h deadline and complete both assessments in one sitting if practical.",
                ],
            },
            "assessment_centre": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": "Assessment Centre is in-person with interview and activities.",
                "duration_hint": "In-person assessment centre",
                "deadline_hours": None,
                "scoring_focus": ["collaboration", "commercial judgement", "communication", "behavioural fit"],
                "prep_actions": [
                    "Prepare STAR examples for teamwork, ambiguity and client focus.",
                    "Practise a group case structure and a 2-minute recommendation.",
                ],
            },
        },
        "sources": [
            _src("KPMG — Graduate and student program FAQs", "https://kpmg.com/au/en/careers/graduates/faq.html"),
            _src("Criteria Corp — Practice tests", "https://www.criteriacorp.com/candidates/practice-tests"),
        ],
    },
    "pwc": {
        "name": "PwC",
        "aliases": ["pwc", "pricewaterhousecoopers"],
        "domains": ["pwc.com.au", "pwc.com", "jobs-au.pwc.com"],
        "vendor": None,
        "confidence": CONFIDENCE_DESCRIBED,
        "funnel": [
            "Apply",
            "4 online assessments",
            "Digital Interview + team preference",
            "Assessment Centre",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": (
                    "Four online assessments (~50 min total) covering behaviours, skills and "
                    "emotional intelligence; 48h to complete. Digital interview: 2 questions + "
                    "team preference (~10 min), 48h."
                ),
                "duration_hint": "~50 min across 4 assessments; 48h window",
                "deadline_hours": 48,
                "components": [
                    {"name": "behaviours", "timed": None},
                    {"name": "skills_cognitive", "timed": None},
                    {"name": "emotional_intelligence", "timed": None},
                    {"name": "digital_interview_team_preference", "timed": True, "minutes": 10},
                ],
                "scoring_focus": ["behavioural judgement", "skills/cognitive", "emotional intelligence", "team preference"],
                "prep_actions": [
                    "Prep four mini-blocks: behavioural judgement, skills/cognitive, EI, then video.",
                    "Build one strong 'why this team' answer because team preference follows immediately.",
                    "Check the 48h window and complete each assessment in one sitting.",
                ],
            },
            "video": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": "Digital interview: 2 questions + team preference (~10 min), within 48h.",
                "duration_hint": "~10 min; 48h window",
                "deadline_hours": 48,
                "scoring_focus": ["motivation", "team preference", "communication", "values"],
                "prep_actions": [
                    "Rehearse 2 concise video answers plus a specific team-preference rationale.",
                    "Know which PwC team/stream fits your evidence and why.",
                ],
            },
            "assessment_centre": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": (
                    "Assessment Centre: group case study in the morning, individual interview with "
                    "a senior + junior team member in the afternoon."
                ),
                "duration_hint": "Full-day assessment centre",
                "deadline_hours": None,
                "scoring_focus": ["collaboration", "commercial judgement", "communication", "values"],
                "prep_actions": [
                    "Practise a group case with a clear structure, listening and inclusion.",
                    "Prepare STAR stories for the panel interview and one team-fit answer.",
                ],
            },
        },
        "sources": [
            _src("PwC — Graduate program application journey", "https://jobs-au.pwc.com/au/en/graduate-program"),
        ],
    },
    "commbank": {
        "name": "CommBank",
        "aliases": ["commbank", "commonwealth bank", "cba", "commonwealth bank of australia"],
        "domains": ["commbank.com.au"],
        "vendor": None,
        "confidence": CONFIDENCE_DESCRIBED,
        "funnel": [
            "Apply (~10 min)",
            "Online Assessment",
            "Digital Interview",
            "Assessment Centre",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": (
                    "Online assessment gives capability insights; digital interview is "
                    "pre-recorded short questions to camera, 48h deadline; then virtual or "
                    "face-to-face assessment centre with activities and interviews. Vendor not "
                    "publicly named — verify in invite."
                ),
                "duration_hint": "48h deadline for digital interview",
                "deadline_hours": 48,
                "scoring_focus": ["capability insights", "behavioural", "video delivery", "collaboration"],
                "prep_actions": [
                    "Prep webcam delivery and 48h turnaround.",
                    "Practise 3 short pre-recorded answers (motivation, teamwork, data/problem).",
                ],
            },
            "video": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": "Pre-recorded short questions to camera, 48h deadline.",
                "duration_hint": "Short questions; 48h window",
                "deadline_hours": 48,
                "scoring_focus": ["communication", "motivation", "competency examples"],
                "prep_actions": ["Rehearse concise STAR answers and test camera/microphone."],
            },
            "assessment_centre": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": "Virtual or face-to-face assessment centre with activities and interviews.",
                "duration_hint": "Assessment centre",
                "deadline_hours": None,
                "scoring_focus": ["collaboration", "commercial judgement", "communication"],
                "prep_actions": ["Prepare group-case and behavioural interview examples."],
            },
        },
        "sources": [
            _src(
                "CommBank — Graduate and Intern Programs",
                "https://www.commbank.com.au/about-us/careers/graduate-intern-programs.html",
            ),
        ],
    },
    "nab": {
        "name": "NAB",
        "aliases": ["nab", "national australia bank"],
        "domains": ["nab.com.au"],
        "vendor": None,
        "confidence": CONFIDENCE_REPORTED,
        "funnel": [
            "Online application",
            "Likely online assessment (verify invite)",
            "Video interview",
            "Assessment centre / final interview",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": (
                    "NAB process was not verified from a primary source in the 2026 research "
                    "snapshot; do not hard-code a vendor. Use the default bank playbook: "
                    "cognitive/behavioural online assessment -> video interview -> assessment "
                    "centre/final interview. Invite email overrides."
                ),
                "duration_hint": "Verify in invite",
                "deadline_hours": None,
                "scoring_focus": ["cognitive reasoning", "behavioural", "video communication"],
                "prep_actions": [
                    "Prep a default bank stack: cognitive/behavioural OA, asynchronous video and case.",
                    "Watch for the invite email and override vendor/deadline as soon as it arrives.",
                ],
            },
            "assessment_centre": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": "Default bank assessment centre / final interview format; verify in invite.",
                "duration_hint": "Verify in invite",
                "deadline_hours": None,
                "scoring_focus": ["collaboration", "commercial judgement", "values"],
                "prep_actions": ["Prepare STAR stories and a group-case contribution."],
            },
        },
        "sources": [],
    },
    "anz": {
        "name": "ANZ",
        "aliases": ["anz", "anz bank", "australia and new zealand banking group"],
        "domains": ["anz.com", "anz.com.au"],
        "vendor": None,
        "confidence": CONFIDENCE_DESCRIBED,
        "funnel": [
            "Quick online application",
            "Digital interview + game-based assessment",
            "Personality questionnaire",
            "Face-to-face interview",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": (
                    "Digital interview plus game-based assessment ('a bunch of games') and a "
                    "personality questionnaire. Game-based provider is not named by ANZ "
                    "(likely Arctic Shores-style; verify invite). Face-to-face interview follows; "
                    "do not assume an assessment centre."
                ),
                "duration_hint": "Game-based tasks + personality questionnaire",
                "deadline_hours": None,
                "scoring_focus": ["game-based problem solving", "memory/patterns", "risk style", "personality consistency"],
                "prep_actions": [
                    "Practise game-based tasks (instructions, memory, patterns, risk/decision style).",
                    "Answer personality items consistently; prepare a short digital interview answer.",
                ],
            },
            "video": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": "Digital interview alongside game-based assessment.",
                "duration_hint": "Verify in invite",
                "deadline_hours": None,
                "scoring_focus": ["motivation", "communication", "behavioural"],
                "prep_actions": ["Rehearse concise STAR answers to camera."],
            },
            "interview": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": "Face-to-face interview (ANZ does not assume an assessment centre).",
                "duration_hint": "Interview",
                "deadline_hours": None,
                "scoring_focus": ["behavioural", "commercial awareness", "values"],
                "prep_actions": ["Prepare STAR stories and a clear 'why ANZ' answer."],
            },
        },
        "sources": [
            _src("ANZ — Graduate Program", "https://www.anz.com.au/careers/career-programs/graduate-program/"),
        ],
    },
    "westpac": {
        "name": "Westpac",
        "aliases": ["westpac", "westpac group", "westpac banking corporation"],
        "domains": ["westpac.com.au"],
        "vendor": None,
        "confidence": CONFIDENCE_DESCRIBED,
        "funnel": [
            "Apply (~10 min)",
            "Online psychometric assessment",
            "Video Interview",
            "Assessment Centre",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": (
                    "Online psychometric assessment within 48h (cognitive + behavioural), then "
                    "video interview on motivations and 'Uncommon Mind', then assessment centre. "
                    "Vendor not publicly named — verify invite."
                ),
                "duration_hint": "48h window",
                "deadline_hours": 48,
                "scoring_focus": ["cognitive reasoning", "behavioural", "values/motivation"],
                "prep_actions": [
                    "Prep cognitive + behavioural psychometric practice under time pressure.",
                    "Build a 'why Westpac / Uncommon Mind' answer with two verified hooks.",
                ],
            },
            "video": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": "Video interview on motivations and Westpac's 'Uncommon Mind'.",
                "duration_hint": "48h window",
                "deadline_hours": 48,
                "scoring_focus": ["motivation", "values fit", "communication"],
                "prep_actions": ["Rehearse a concise 'why Westpac / Uncommon Mind' answer."],
            },
            "assessment_centre": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": "Assessment centre with activities and interviews.",
                "duration_hint": "Assessment centre",
                "deadline_hours": None,
                "scoring_focus": ["collaboration", "commercial judgement", "values"],
                "prep_actions": ["Prepare group-case and STAR behavioural examples."],
            },
        },
        "sources": [
            _src(
                "Westpac — Graduate & Summer Intern Program",
                "https://www.westpac.com.au/about-westpac/careers/graduate-program/",
            ),
        ],
    },
    "macquarie": {
        "name": "Macquarie",
        "aliases": ["macquarie", "macquarie group", "macquarie capital"],
        "domains": ["macquarie.com", "macquarie.com.au"],
        "vendor": None,
        "confidence": CONFIDENCE_DESCRIBED,
        "funnel": [
            "Apply",
            "Psychometric assessment",
            "Video or phone interview",
            "Final in-person interview / assessment",
            "Offer + checks",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": (
                    "Psychometric assessment measuring cognitive ability and behavioural style; "
                    "no pass/fail; recruiter sends the only authentic practice link. Then video "
                    "or phone interview, then in-person interviews/assessments. Cover letter only "
                    "required for Macquarie Capital / Asset Management. Vendor unnamed."
                ),
                "duration_hint": "Use the recruiter-supplied practice link",
                "deadline_hours": None,
                "scoring_focus": ["cognitive ability", "behavioural style", "commercial awareness"],
                "prep_actions": [
                    "Use the recruiter practice link when it arrives; do not trust third-party links.",
                    "Prep behavioural and technical/case thinking plus market/commercial awareness.",
                ],
            },
            "interview": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": (
                    "Video or phone interview then final in-person interview/assessment; expect "
                    "market/commercial awareness and technical/case thinking. No pass/fail "
                    "psychometric."
                ),
                "duration_hint": "Multi-stage interview",
                "deadline_hours": None,
                "scoring_focus": ["commercial awareness", "technical/case thinking", "behavioural"],
                "prep_actions": [
                    "Prepare a market/commercial awareness view tied to the team.",
                    "Rehearse STAR stories and a short case recommendation.",
                ],
            },
        },
        "sources": [
            _src(
                "Macquarie — Graduate recruitment process",
                "https://www.macquarie.com/au/en/careers/graduates-and-interns/recruitment-process.html",
            ),
        ],
    },
    "quantium": {
        "name": "Quantium",
        "aliases": ["quantium", "quantium group", "quantium graduate academy"],
        "domains": ["quantium.com"],
        "vendor": None,
        "confidence": CONFIDENCE_REPORTED,
        "funnel": [
            "Apply (Analytics or Engineering stream; Feb/Mar for following year)",
            "Assessment stages not published (expect SQL/Python take-home or live exercise)",
            "Commercial case + behavioural",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": (
                    "Quantium does not publish assessment stages/vendor. Official page confirms "
                    "Analytics or Engineering streams, final-year or within-18-months eligibility "
                    "(485/PR accepted in AU) and Feb/Mar timing. Treat as analytics-heavy: "
                    "SQL/Python/data-cleaning take-home or live exercise + commercial case + "
                    "behavioural. Do not claim a specific platform."
                ),
                "duration_hint": "Verify in invite; expect take-home or live analytics exercise",
                "deadline_hours": None,
                "scoring_focus": ["SQL", "Python", "data cleaning", "commercial case", "behavioural"],
                "prep_actions": [
                    "Complete one timed SQL window/CTE/JOIN drill and one pandas cleaning task.",
                    "Prepare a 5-minute walkthrough of your strongest data project.",
                    "Be ready to translate analysis into a commercial recommendation.",
                ],
            },
            "interview": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": (
                    "Analytics-heavy interview/case likely (process not published); present "
                    "project findings and commercial reasoning. Verify invite."
                ),
                "duration_hint": "Verify in invite",
                "deadline_hours": None,
                "scoring_focus": ["technical depth", "commercial reasoning", "communication"],
                "prep_actions": [
                    "Rehearse a 5-minute project walkthrough (problem -> method -> insight -> action).",
                    "Prepare one pricing/elasticity or unit-economics mini-case.",
                ],
            },
        },
        "sources": [
            _src("Quantium — Graduate Academy", "https://quantium.com/graduate-academy/"),
        ],
    },
    "canva": {
        "name": "Canva",
        "aliases": ["canva", "canva australia"],
        "domains": ["canva.com", "lifeatcanva.com"],
        "vendor": None,
        "confidence": CONFIDENCE_CONFIRMED,
        "funnel": [
            "Apply",
            "Recruiter catch-up (possible task before, e.g. coding/video reel)",
            "First interview with team",
            "Take-home challenge + present",
            "Final interview",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Role-specific take-home brief confirmed; present findings in the final "
                    "interview; behavioural questions aligned to Canva's 12 skills framework. "
                    "No psychometric confirmed."
                ),
                "duration_hint": "Take-home brief",
                "deadline_hours": None,
                "scoring_focus": ["take-home analysis", "presentation", "12 skills framework", "behavioural"],
                "prep_actions": [
                    "Prep a take-home workflow: clarify -> analyse -> visualise -> recommend.",
                    "Rehearse a 5-7 minute presentation and 'what would you do differently'.",
                ],
            },
            "interview": {
                "vendor": None,
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Take-home challenge presentation plus behavioural questions aligned to "
                    "Canva's 12 skills framework; final interview with team."
                ),
                "duration_hint": "5-7 min presentation + behavioural",
                "deadline_hours": None,
                "scoring_focus": ["presentation", "12 skills framework", "collaboration", "ownership"],
                "prep_actions": [
                    "Rehearse the 5-7 minute findings presentation to time.",
                    "Prepare one reflection on what you would do differently.",
                ],
            },
        },
        "sources": [
            _src("Canva — Early careers", "https://www.lifeatcanva.com/en/early-careers/"),
        ],
    },
    "atlassian": {
        "name": "Atlassian",
        "aliases": ["atlassian"],
        "domains": ["atlassian.com"],
        "vendor": None,
        "confidence": CONFIDENCE_CONFIRMED,
        "funnel": [
            "Apply",
            "Role-specific initial assessment",
            "3-4 virtual interviews",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Role-specific initial assessment is mandatory: e.g. coding test for SWE, "
                    "take-home case study for PM. Then 3-4 virtual interviews: craft/technical, "
                    "leadership and values, behavioural + situational questions."
                ),
                "duration_hint": "Role-specific take-home or test",
                "deadline_hours": None,
                "scoring_focus": ["role-specific technical/case", "craft", "values", "situational judgement"],
                "prep_actions": [
                    "For analytics roles prep SQL/case take-home + craft interview.",
                    "Prepare leadership/values examples and STAR stories.",
                ],
            },
            "interview": {
                "vendor": None,
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Virtual-first loop (3-4 interviews): craft/technical, leadership and values, "
                    "behavioural + situational questions."
                ),
                "duration_hint": "3-4 virtual interviews",
                "deadline_hours": None,
                "scoring_focus": ["craft/technical", "leadership", "values", "situational judgement"],
                "prep_actions": [
                    "Prepare one technical/craft walkthrough and 3 STAR values stories.",
                    "Rehearse a situational judgement answer using values and evidence.",
                ],
            },
        },
        "sources": [
            _src(
                "Atlassian — Early Careers Interview Guide",
                "https://www.atlassian.com/company/careers/resources/applying/early-careers-interview-guide",
            ),
        ],
    },
    "xero": {
        "name": "Xero",
        "aliases": ["xero", "xero australia"],
        "domains": ["xero.com", "careers.xero.com"],
        "vendor": "HackerRank",
        "confidence": CONFIDENCE_CONFIRMED,
        "funnel": [
            "Eligibility",
            "Logical reasoning + technical test (HackerRank)",
            "Pre-recorded video",
            "Virtual grad day",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": "HackerRank",
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Confirmed: logical reasoning ~15 min; technical HackerRank ~60 min for "
                    "technical program; pre-recorded video interview 15-20 min; virtual grad day "
                    "1.5h = behavioural interview 30 min + technical assessment 30 min + intro/break."
                ),
                "duration_hint": "~15 min logical reasoning + ~60 min HackerRank + 15-20 min video",
                "deadline_hours": None,
                "scoring_focus": ["logical reasoning", "technical HackerRank", "recorded video", "behavioural"],
                "prep_actions": [
                    "Do one timed HackerRank practice set and a logical reasoning timed set.",
                    "Practise a 15-20 min pre-recorded video set and 30-min behavioural rehearsal.",
                ],
            },
            "video": {
                "vendor": None,
                "confidence": CONFIDENCE_CONFIRMED,
                "format": "Pre-recorded video interview 15-20 min; virtual grad day 1.5h.",
                "duration_hint": "15-20 min",
                "deadline_hours": None,
                "scoring_focus": ["communication", "motivation", "behavioural"],
                "prep_actions": ["Rehearse concise STAR answers to camera and test setup."],
            },
            "assessment_centre": {
                "vendor": None,
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Virtual grad day 1.5h = behavioural interview 30 min + technical assessment "
                    "30 min + intro/break."
                ),
                "duration_hint": "1.5h virtual grad day",
                "deadline_hours": None,
                "scoring_focus": ["behavioural", "technical assessment", "collaboration"],
                "prep_actions": ["Rehearse 30-min behavioural answers and a 30-min technical exercise."],
            },
        },
        "sources": [
            _src("Xero — Early careers", "https://careers.xero.com/early-careers/"),
            _src("Xero — HackerRank practice", "https://www.hackerrank.com/domains/sql"),
        ],
    },
    "woolworths": {
        "name": "Woolworths Group",
        "aliases": ["woolworths", "woolworths group", "woolworths australia", "woolies"],
        "domains": ["woolworthsgroup.com.au", "woolworths.com.au"],
        "vendor": None,
        "confidence": CONFIDENCE_REPORTED,
        "funnel": [
            "Application",
            "Psychometric/cognitive and/or video (stream-dependent)",
            "Functional/technical/interview/assessment centre",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": (
                    "Reported via Prosple: assessments may include psychometric, cognitive, video, "
                    "functional/technical knowledge, interviews and assessment centres, plus "
                    "transcript. Official careers site describes chat/video for volume roles and "
                    "phone + two interviews for corporate roles. Stream-dependent — infer stage "
                    "from the invite email."
                ),
                "duration_hint": "Stream-dependent; verify in invite",
                "deadline_hours": None,
                "scoring_focus": ["cognitive", "behavioural", "functional/technical", "video"],
                "prep_actions": [
                    "Complete one cognitive/psychometric practice set and rehearse video answers.",
                    "Check the invite email for stream-specific technical or assessment-centre steps.",
                ],
            },
            "interview": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": (
                    "Stream-dependent interview/assessment centre; corporate roles may use phone "
                    "screen plus two interviews. Verify invite."
                ),
                "duration_hint": "Verify in invite",
                "deadline_hours": None,
                "scoring_focus": ["behavioural", "commercial judgement", "functional knowledge"],
                "prep_actions": ["Prepare STAR stories and one commercial/retail case example."],
            },
        },
        "sources": [
            _src(
                "Woolworths Group — Prosple graduate process",
                "https://au.prosple.com/graduate-employers/woolworths-group",
            ),
        ],
    },
    "coles": {
        "name": "Coles Group",
        "aliases": ["coles", "coles group", "coles careers"],
        "domains": ["coles.com.au", "colescareers.com.au"],
        "vendor": None,
        "confidence": CONFIDENCE_DESCRIBED,
        "funnel": [
            "Online application",
            "Online assessment + video interview",
            "Discovery Center",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": (
                    "Four-step graduate process: online application, online assessment + video "
                    "interview, Discovery Center, offer. Commercial/Finance/Technology streams; "
                    "vendor unnamed. For Data/Analytics add SQL/Excel/case drills."
                ),
                "duration_hint": "Online assessment + video interview",
                "deadline_hours": None,
                "scoring_focus": ["cognitive/behavioural", "video communication", "commercial judgement"],
                "prep_actions": [
                    "Prep webcam video answers and one Excel/SQL/case drill for analytics streams.",
                    "Practise group/assessment-centre collaboration for Discovery Center.",
                ],
            },
            "video": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": "Video interview as part of online assessment stage.",
                "duration_hint": "Verify in invite",
                "deadline_hours": None,
                "scoring_focus": ["motivation", "communication", "behavioural"],
                "prep_actions": ["Rehearse concise STAR answers to camera."],
            },
            "assessment_centre": {
                "vendor": None,
                "confidence": CONFIDENCE_DESCRIBED,
                "format": "Discovery Center (assessment-centre style day).",
                "duration_hint": "Discovery Center day",
                "deadline_hours": None,
                "scoring_focus": ["collaboration", "commercial judgement", "communication"],
                "prep_actions": ["Prepare group-case and behavioural interview examples."],
            },
        },
        "sources": [
            _src(
                "Coles — Graduate Program",
                "https://colescareers.com.au/au/en/studentandgraduates",
            ),
        ],
    },
    "telstra": {
        "name": "Telstra",
        "aliases": ["telstra", "telstra group", "telstra graduate program"],
        "domains": ["telstra.com.au"],
        "vendor": "HireVue",
        "confidence": CONFIDENCE_CONFIRMED,
        "funnel": [
            "Apply",
            "HireVue video interview + online assessment",
            "Final virtual interview (3-5 min case-study pitch)",
            "Checks",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": "HireVue",
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Confirmed HireVue: video interview + online assessment via HireVue. Final "
                    "virtual stage: graduate ambassador Q&A, 3-5 minute case-study pitch on a "
                    "topical issue given beforehand, behavioural/motivational interview."
                ),
                "duration_hint": "HireVue video + online assessment; set aside ~45 min",
                "deadline_hours": None,
                "scoring_focus": ["HireVue video answers", "online assessment", "case-study pitch", "behavioural"],
                "prep_actions": [
                    "Practise HireVue format: 3 core STAR questions timed at 60-120s each.",
                    "Prepare a 3-5 minute case-study pitch structure (issue -> analysis -> recommendation -> risks).",
                    "Rehearse behavioural/motivational stories to camera.",
                ],
            },
            "video": {
                "vendor": "HireVue",
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Confirmed HireVue video interview + online assessment; final virtual stage "
                    "includes 3-5 minute case-study pitch on a topical issue given beforehand."
                ),
                "duration_hint": "Set aside 45 min; answers 1-3 min",
                "deadline_hours": None,
                "scoring_focus": ["structured STAR answers", "communication", "case-study pitch"],
                "prep_actions": [
                    "Rehearse HireVue 3-question STAR timing to camera.",
                    "Rehearse a 3-5 minute topical case-study pitch.",
                ],
            },
            "interview": {
                "vendor": None,
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Final virtual stage: graduate ambassador Q&A, 3-5 minute case-study pitch on "
                    "a topical issue given beforehand, behavioural/motivational interview."
                ),
                "duration_hint": "3-5 min pitch + interview",
                "deadline_hours": None,
                "scoring_focus": ["case-study pitch", "behavioural", "motivation"],
                "prep_actions": [
                    "Time a 3-5 minute pitch with issue -> analysis -> recommendation -> risks.",
                    "Prepare STAR behavioural and 'why Telstra' answers.",
                ],
            },
        },
        "sources": [
            _src(
                "Telstra — Graduate Program",
                "https://www.telstra.com.au/careers/students-and-graduates/telstra-graduate-program",
            ),
            _src("HireVue — Candidate FAQ", "https://www.hirevue.com/candidates/faq"),
            _src("HireVue — Interview tips", "https://www.hirevue.com/candidates/interview-tips"),
        ],
    },
    "rba": {
        "name": "RBA",
        "aliases": ["rba", "reserve bank", "reserve bank of australia"],
        "domains": ["rba.gov.au"],
        "vendor": None,
        "confidence": CONFIDENCE_CONFIRMED,
        "funnel": [
            "Apply (resume, transcript, cover letter)",
            "Online assessment (video interview + questionnaire)",
            "Stream-specific assessment (Economics & Policy: writing + topical case)",
            "Formal interview (90 minutes for Economics & Policy)",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Confirmed: online assessment = video interview + questionnaire. Economics & "
                    "Policy stream: online writing assessment + topical case study on current "
                    "economic/policy affairs + 90-minute formal virtual interview. IT stream: "
                    "assessment centre + formal interview."
                ),
                "duration_hint": "Video + questionnaire; Econ & Policy adds writing + topical case",
                "deadline_hours": None,
                "scoring_focus": ["video interview", "economic writing", "topical policy case", "panel stamina"],
                "prep_actions": [
                    "Write one timed policy/economic brief and review current RBA/ABS macro debates.",
                    "Practise a 90-minute panel stamina plan: concise answer, evidence, trade-offs.",
                ],
            },
            "interview": {
                "vendor": None,
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Economics & Policy: 90-minute formal virtual interview after writing "
                    "assessment + topical case study on current economic/policy affairs."
                ),
                "duration_hint": "90-minute formal virtual interview",
                "deadline_hours": None,
                "scoring_focus": ["economic policy depth", "current macro debates", "structured argument"],
                "prep_actions": [
                    "Read the latest RBA Statement on Monetary Policy and ABS CPI/labour data.",
                    "Prepare 2 policy trade-off examples with data and counterarguments.",
                ],
            },
        },
        "sources": [
            _src(
                "RBA — Graduate Program FAQs",
                "https://www.rba.gov.au/careers/careers-at-the-rba/students-and-graduates/graduate-program-faqs.html",
            ),
            _src("RBA", "https://www.rba.gov.au/"),
            _src("ABS", "https://www.abs.gov.au/"),
        ],
    },
    "treasury": {
        "name": "Treasury",
        "aliases": ["treasury", "the treasury", "australian treasury", "department of the treasury"],
        "domains": ["treasury.gov.au", "graduates.treasury.gov.au"],
        "vendor": None,
        "confidence": CONFIDENCE_REPORTED,
        "funnel": [
            "Apply via Graduate Development Program and/or AGGP Economist stream",
            "Assessment stages not published (expect AGGP written/psychometric/case)",
            "Panel interview",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": (
                    "Confirmed: Treasury leads the AGGP Economist Stream (one application "
                    "considered across multiple APS agencies); 2028 applications open Feb 2027. "
                    "Official pages do not publish the assessment battery — use the AGGP "
                    "playbook: written response, psychometric/aptitude, case/written economic "
                    "analysis, panel interview."
                ),
                "duration_hint": "AGGP timeline; verify invite",
                "deadline_hours": None,
                "scoring_focus": ["written economic analysis", "psychometric/aptitude", "policy judgement", "panel interview"],
                "prep_actions": [
                    "Practise a timed written economic response against APS selection criteria.",
                    "Do psychometric practice and prepare a policy cost-benefit mini-case.",
                ],
            },
            "interview": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": (
                    "AGGP/Treasury panel interview likely with economic analysis and behavioural "
                    "questions; official assessment battery not published — verify invite."
                ),
                "duration_hint": "Verify invite",
                "deadline_hours": None,
                "scoring_focus": ["economic reasoning", "policy judgement", "evidence-led examples"],
                "prep_actions": ["Prepare STAR examples and one current fiscal/macro policy view."],
            },
        },
        "sources": [
            _src("Treasury — AGGP Economist stream", "https://graduates.treasury.gov.au/economist.html"),
            _src("Treasury — Graduate Development Program", "https://graduates.treasury.gov.au/program.html"),
            _src("Treasury", "https://treasury.gov.au/"),
        ],
    },
    "aps": {
        "name": "APS / AGGP",
        "aliases": [
            "aps",
            "aps jobs",
            "apsjobs",
            "aggp",
            "australian government graduate program",
            "australian public service",
            "australian public service commission",
            "apsc",
        ],
        "domains": ["apsjobs.gov.au", "apsc.gov.au"],
        "vendor": None,
        "confidence": CONFIDENCE_CONFIRMED,
        "funnel": [
            "Application (written response + MCQs possible)",
            "Online assessment / shortlisting (video/MCQ/psychometric)",
            "Assessment centre / work sample / presentation / panel interview",
            "Merit list (valid 18 months)",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Confirmed APSC: application can include a written response + MCQs (up to "
                    "~1.5h to complete); shortlisting may use video interviews, MCQs, "
                    "psychometric testing; assessment centre/work sample/presentation possible; "
                    "merit lists valid 18 months. Agency-specific."
                ),
                "duration_hint": "Up to ~1.5h for written/MCQ stage; agency-specific",
                "deadline_hours": None,
                "scoring_focus": ["written selection criteria", "work-sample writing", "psychometric aptitude", "panel evidence"],
                "prep_actions": [
                    "Write one STAR/ILP-style selection criterion response with evidence IDs.",
                    "Practise timed MCQs and a short work-sample writing task.",
                ],
            },
            "interview": {
                "vendor": None,
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Panel interview / assessment centre with evidence-led structured "
                    "questions; work sample/presentation possible. Merit list valid 18 months."
                ),
                "duration_hint": "Panel interview",
                "deadline_hours": None,
                "scoring_focus": ["evidence-led examples", "APS values", "structured communication"],
                "prep_actions": [
                    "Prepare 4 STAR examples mapped to selection criteria.",
                    "Rehearse concise answers with clear context, actions and measurable result.",
                ],
            },
        },
        "sources": [
            _src(
                "APSC — Tips on applying for AGGP",
                "https://www.apsc.gov.au/aps-news/tips-applying-australian-government-graduate-program",
            ),
            _src(
                "APSC — Cracking the code: interview and other assessment",
                "https://www.apsc.gov.au/working-aps/joining-aps/cracking-code/7-interview-and-other-assessment-cracking-code",
            ),
            _src("APSJobs FAQ", "https://www.apsjobs.gov.au/s/faq"),
        ],
    },
    "frontier_economics": {
        "name": "Frontier Economics",
        "aliases": ["frontier economics", "frontier"],
        "domains": ["frontier-economics.com.au"],
        "vendor": None,
        "confidence": CONFIDENCE_REPORTED,
        "funnel": [
            "Paid 3-4 week summer/winter internship application",
            "CV/cover + transcript screening",
            "Written/case exercise",
            "Interviews",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": (
                    "Paid 3-4 week summer/winter internship; apply via open roles. Official page "
                    "does not publish assessment stages. Expect economics CV/cover + transcript "
                    "screening, written/case exercise and interviews in practice."
                ),
                "duration_hint": "Verify in invite",
                "deadline_hours": None,
                "scoring_focus": ["applied micro/econometrics", "written economic argument", "data work evidence"],
                "prep_actions": [
                    "Prepare one applied micro/econometrics case and one written economic argument.",
                    "Polish CV evidence of data work with verified metrics.",
                ],
            },
            "interview": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": "Economics case/written exercise and interviews likely; verify invite.",
                "duration_hint": "Verify invite",
                "deadline_hours": None,
                "scoring_focus": ["economic reasoning", "case analysis", "communication"],
                "prep_actions": ["Rehearse a structured economics case with assumptions and sanity checks."],
            },
        },
        "sources": [
            _src(
                "Frontier Economics — Information for students",
                "https://www.frontier-economics.com.au/careers/students/",
            ),
        ],
    },
    "taylor_fry": {
        "name": "Taylor Fry",
        "aliases": ["taylor fry", "taylorfry"],
        "domains": ["taylorfry.com.au"],
        "vendor": None,
        "confidence": CONFIDENCE_CONFIRMED,
        "funnel": [
            "Email application (cover, CV, transcript)",
            "Video interview",
            "Aptitude test",
            "Panel interview",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_CONFIRMED,
                "format": (
                    "Confirmed: email application (cover letter, CV, transcript) -> selection "
                    "phase with video interview + aptitude test + panel interview. Emphasise "
                    "numeracy and explaining technical ideas clearly."
                ),
                "duration_hint": "Aptitude test + recorded video + panel",
                "deadline_hours": None,
                "scoring_focus": ["numerical aptitude", "recorded video", "panel communication"],
                "prep_actions": [
                    "Do a timed numerical/aptitude practice set.",
                    "Rehearse a concise video answer and one technical idea explained simply.",
                ],
            },
            "video": {
                "vendor": None,
                "confidence": CONFIDENCE_CONFIRMED,
                "format": "Video interview as part of the selection phase.",
                "duration_hint": "Verify in invite",
                "deadline_hours": None,
                "scoring_focus": ["communication", "motivation", "numeracy"],
                "prep_actions": ["Rehearse 2-3 concise STAR answers to camera."],
            },
            "interview": {
                "vendor": None,
                "confidence": CONFIDENCE_CONFIRMED,
                "format": "Panel interview; emphasise numeracy and explaining technical ideas.",
                "duration_hint": "Panel interview",
                "deadline_hours": None,
                "scoring_focus": ["numerical reasoning", "communication", "actuarial/consulting fit"],
                "prep_actions": ["Prepare to explain one technical analysis to a non-technical panellist."],
            },
        },
        "sources": [
            _src("Taylor Fry — Graduate program", "https://www.taylorfry.com.au/graduate-program/"),
        ],
    },
    "nous": {
        "name": "Nous Group",
        "aliases": ["nous", "nous group", "nous consulting"],
        "domains": ["nousgroup.com"],
        "vendor": None,
        "confidence": CONFIDENCE_REPORTED,
        "funnel": [
            "Online application (CV/cover)",
            "CV/cover screening",
            "Behavioural interview + case/written economic analysis",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": (
                    "No public 2026 entry-level battery verified. Treat as consulting-style: "
                    "CV/cover, behavioural interview, case/written economic analysis. Verify "
                    "process from invite."
                ),
                "duration_hint": "Verify invite",
                "deadline_hours": None,
                "scoring_focus": ["consulting case", "structured communication", "commercial/policy judgement"],
                "prep_actions": [
                    "Practise a consulting case structure and a written economic analysis drill.",
                    "Prepare 3 STAR stories aligned to consulting competencies.",
                ],
            },
            "interview": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": "Consulting-style behavioural interview + case/written exercise likely; verify invite.",
                "duration_hint": "Verify invite",
                "deadline_hours": None,
                "scoring_focus": ["case structure", "collaboration", "structured communication"],
                "prep_actions": ["Rehearse a structured case and a group/problem-solving story."],
            },
        },
        "sources": [
            _src("Nous Group — Careers", "https://nousgroup.com/careers"),
            _src("ACIL Allen — Early career", "https://acilallen.com.au/early-career-consultants-and-professionals"),
        ],
    },
}

# Ensure every playbook carries its canonical key as an id.
for _playbook_key, _playbook_entry in AU_EMPLOYER_PLAYBOOKS.items():
    _playbook_entry["id"] = _playbook_key

# Convenient aliases for callers/tests.
EMPLOYER_PLAYBOOKS = AU_EMPLOYER_PLAYBOOKS
PLAYBOOKS = AU_EMPLOYER_PLAYBOOKS
AU_EMPLOYER_ASSESSMENT_PLAYBOOK = AU_EMPLOYER_PLAYBOOKS
EMPLOYER_ASSESSMENT_PLAYBOOKS = AU_EMPLOYER_PLAYBOOKS


def lookup_employer_playbook(company: str) -> dict[str, Any] | None:
    """Resolve an employer playbook by company name/alias (deterministic)."""

    target = clean_text(company).lower()
    if not target:
        return None
    best_key: str | None = None
    best_len = 0
    for key, playbook in AU_EMPLOYER_PLAYBOOKS.items():
        candidates = [playbook.get("name", ""), key, *playbook.get("aliases", [])]
        for alias in candidates:
            slug = clean_text(alias).lower()
            if not slug:
                continue
            if target == slug or re.search(
                rf"(?<![a-z0-9]){re.escape(slug)}(?![a-z0-9])", target
            ):
                if len(slug) > best_len:
                    best_key = key
                    best_len = len(slug)
    return copy.deepcopy(AU_EMPLOYER_PLAYBOOKS[best_key]) if best_key else None


# ---------------------------------------------------------------------------
# Role family + generic fallback playbook
# ---------------------------------------------------------------------------
def detect_role_family(job_text: str) -> str:
    """Deterministic role-family classifier per the gap-audit rules."""

    text = (job_text or "").lower()
    data_hits = sum(
        bool(re.search(pattern, text))
        for pattern in (
            r"\bsql\b",
            r"\bpython\b",
            r"\bpandas\b",
            r"\bpower\s?bi\b",
            r"\btableau\b",
            r"\bdashboards?\b",
        )
    )
    econ_hits = sum(
        bool(re.search(pattern, text))
        for pattern in (
            r"\beconomics?\b",
            r"\bpolicy\b",
            r"\beconometrics?\b",
            r"\bcost-benefit\b",
            r"\bforecast(?:ing)?\b",
            r"\bregulatory\b",
        )
    )
    consulting_hits = sum(
        bool(re.search(pattern, text))
        for pattern in (
            r"\bcase\b",
            r"\bstrategy\b",
            r"\bcommercial\b",
            r"\bstakeholder\b",
            r"\bclient\b",
        )
    )
    tech_hits = sum(
        bool(re.search(pattern, text))
        for pattern in (
            r"\bsoftware\b",
            r"\bdata engineer(?:ing)?\b",
            r"\bcoding\b",
            r"\btechnical assessment\b",
            r"\bhackerrank\b",
        )
    )
    if data_hits >= 2:
        return "data_analytics"
    if econ_hits >= 2:
        return "economics_policy"
    if consulting_hits >= 2:
        return "consulting"
    if tech_hits >= 2:
        return "tech_data"
    return "commerce_general"


def _fallback_playbook(company: str) -> dict[str, Any]:
    display = clean_text(company) or "Unknown employer"
    return {
        "id": "unknown_sme",
        "name": display,
        "aliases": [],
        "domains": [],
        "vendor": None,
        "confidence": CONFIDENCE_REPORTED,
        "funnel": [
            "Apply",
            "Online assessment / recruiter screen",
            "Interview / work sample",
            "Offer",
        ],
        "stages": {
            "oa": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": (
                    "No published employer assessment stack found for this employer. Treat as "
                    "a generic graduate/analytics online assessment (cognitive/behavioural "
                    "screen) until the invite email arrives — the invite email overrides this "
                    "playbook."
                ),
                "duration_hint": "Verify in invite",
                "deadline_hours": None,
                "scoring_focus": ["cognitive reasoning", "behavioural", "role-specific technical/case"],
                "prep_actions": [
                    "Check the invite email for the exact vendor, deadline and format.",
                    "Complete one cognitive/behavioural practice set and one role-relevant drill.",
                ],
            },
            "video": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": (
                    "Pre-recorded video interview likely: short questions, think time before "
                    "recording, 1-3 minute answers. Verify format in invite."
                ),
                "duration_hint": "Verify in invite",
                "deadline_hours": None,
                "scoring_focus": ["motivation", "STAR examples", "communication"],
                "prep_actions": ["Rehearse 3 core questions with STAR timing to camera."],
            },
            "interview": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": (
                    "Structured behavioural/motivational interview, likely with a technical or "
                    "case component; verify exact format in invite."
                ),
                "duration_hint": "Verify in invite",
                "deadline_hours": None,
                "scoring_focus": ["behavioural STAR", "commercial/technical judgement", "motivation"],
                "prep_actions": ["Prepare 3 evidence-led STAR stories and one role-specific case."],
            },
            "assessment_centre": {
                "vendor": None,
                "confidence": CONFIDENCE_REPORTED,
                "format": (
                    "Generic assessment centre format: group case study, behavioural interview "
                    "and possible presentation; verify exact format in invite."
                ),
                "duration_hint": "Verify in invite",
                "deadline_hours": None,
                "scoring_focus": ["collaboration", "commercial judgement", "communication"],
                "prep_actions": ["Practise a group case and a 2-minute recommendation."],
            },
        },
        "sources": [],
        "fallback": True,
    }


# ---------------------------------------------------------------------------
# Stage normalisation + generic stage fallback
# ---------------------------------------------------------------------------
def _canonical_stage(stage: str) -> str:
    raw = re.sub(r"[^a-z0-9]+", "_", (stage or "oa").lower()).strip("_")
    if raw in {"oa", "online_assessment", "cognitive", "oa_cognitive", "oa_behavioural", "oa_technical"}:
        return "oa"
    if raw.startswith("oa_"):
        return "oa"
    if raw in {"video", "video_interview", "digital_interview", "hirevue", "oa_video"}:
        return "video"
    if raw.startswith("assessment") or raw in {"ac", "grad_day"}:
        return "assessment_centre"
    if raw in {"interview", "final", "final_interview", "panel", "panel_interview"}:
        return "interview"
    return raw or "oa"


def _generic_stage(stage_key: str, company: str) -> dict[str, Any]:
    if stage_key == "video":
        return {
            "vendor": None,
            "confidence": CONFIDENCE_REPORTED,
            "format": (
                "Pre-recorded video interview: short questions, think time before recording, "
                "1-3 minute answers; verify vendor/format in invite."
            ),
            "duration_hint": "Verify in invite",
            "deadline_hours": None,
            "scoring_focus": ["motivation", "STAR examples", "communication"],
            "prep_actions": ["Rehearse 3 core video questions with STAR timing."],
        }
    if stage_key == "assessment_centre":
        return {
            "vendor": None,
            "confidence": CONFIDENCE_REPORTED,
            "format": (
                "Assessment centre/panel format typical for graduate programs: group case "
                "study, behavioural interview and possible presentation; verify invite."
            ),
            "duration_hint": "Verify in invite",
            "deadline_hours": None,
            "scoring_focus": ["collaboration", "commercial judgement", "communication"],
            "prep_actions": ["Practise a group case and a 2-minute recommendation."],
        }
    if stage_key == "interview":
        return {
            "vendor": None,
            "confidence": CONFIDENCE_REPORTED,
            "format": (
                f"Structured behavioural/motivational interview for {clean_text(company) or 'the employer'}, "
                "likely with a technical or case component; verify exact format in invite."
            ),
            "duration_hint": "Verify in invite",
            "deadline_hours": None,
            "scoring_focus": ["behavioural STAR", "commercial/technical judgement", "motivation"],
            "prep_actions": ["Prepare 3 evidence-led STAR stories and one role-specific case."],
        }
    return {
        "vendor": None,
        "confidence": CONFIDENCE_REPORTED,
        "format": "Stage format not published; verify exact details in the invite email/portal.",
        "duration_hint": "Verify in invite",
        "deadline_hours": None,
        "scoring_focus": ["role-relevant reasoning", "behavioural", "communication"],
        "prep_actions": ["Check the invite email and complete one role-relevant practice drill."],
    }


# ---------------------------------------------------------------------------
# Drill builders
# ---------------------------------------------------------------------------
def _drill(
    title: str,
    time_min: int,
    prompt: str,
    expected_steps: list[str],
    model_answer: str,
    resource_url: str | None = None,
) -> dict[str, Any]:
    return {
        "title": title,
        "time_min": time_min,
        "prompt": prompt,
        "expected_steps": expected_steps,
        "model_answer": model_answer,
        "resource_url": resource_url,
    }


def _video_drill(
    vendor: str | None,
    company: str,
    role_title: str,
    stage_data: dict[str, Any],
) -> dict[str, Any]:
    is_hirevue = bool(vendor and "hirevue" in vendor.lower())
    fmt = (stage_data.get("format") or "").lower()
    if "2 question" in fmt:
        prompt = (
            f"Record a mock pre-recorded video interview timed to ~10 minutes: 2 questions plus "
            f"a short team-preference answer for {company} ({role_title}). Use think time before "
            "recording. Question 1: Tell me about yourself (60-90s). Question 2: Tell me about a "
            "time you used data/SQL/Excel/Python to solve a problem (90-120s STAR)."
        )
    else:
        prompt = (
            f"Record a mock 3-question video interview for {company} ({role_title}) using STAR "
            "timing: (1) Tell me about yourself (60-90s); (2) Why this company and this role? "
            "(60-90s); (3) Tell me about a time you used data/SQL/Excel/Python to solve a problem "
            "(90-120s STAR). Keep each answer to 1-3 minutes, ~140-160 wpm, answer first then detail."
        )
    title = (
        "HireVue 3-question STAR timing drill"
        if is_hirevue
        else "Pre-recorded video 3-question STAR timing drill"
    )
    return _drill(
        title,
        15,
        prompt,
        [
            "Test camera, lighting, microphone and internet before recording.",
            "Use think time to outline context (1-2 sentences) -> task -> 3-4 actions -> result.",
            "Open with the answer first; speak at ~140-160 wpm and look at the camera.",
            "Use the 1 re-record allowance only if a response is cut off or unclear.",
        ],
        (
            "STAR shape: context in 1-2 sentences -> your specific task -> 3-4 actions -> "
            "quantified result -> 1-sentence reflection. For HireVue, most sets are 5-8 questions "
            "in 20-30 min (set aside 45 min); 3-question sets like Deloitte allow read time and "
            "one re-record. Practise the exact 60-120s timing."
        ),
        "https://www.hirevue.com/candidates/interview-tips",
    )


def _vendor_drills(
    stage_key: str,
    vendor: str | None,
    playbook: dict[str, Any],
    stage_data: dict[str, Any],
    company: str,
    role_title: str,
) -> list[dict[str, Any]]:
    drills: list[dict[str, Any]] = []
    vendor_norm = normalize_vendor(vendor) if vendor else None
    vendor_low = (vendor_norm or "").lower()

    if stage_key == "video" or vendor_norm == "HireVue":
        drills.append(_video_drill(vendor_norm, company, role_title, stage_data))

    if stage_key == "oa":
        if "cappfinity" in vendor_low:
            platform = PLATFORMS["cappfinity"]
            drills.append(
                _drill(
                    "Cappfinity strengths & simulation drill (time-factored pacing)",
                    20,
                    (
                        f"Complete the Cappfinity practice zone once and work through one "
                        f"scenario-based simulation for {company}. Practise prioritising the most "
                        "material action and explaining your reasoning concisely; keep pace on "
                        "time-factored items without over-polishing."
                    ),
                    [
                        "Open the employer/Cappfinity practice zone and complete the practice round.",
                        "Read the scenario, prioritise the most material action and note why.",
                        "Answer naturally and consistently with your real evidence stories.",
                        "Watch pacing on time-factored questions; do not over-polish answers.",
                    ],
                    (
                        "Cappfinity Emerging Talent style: motivation, skills, cognitive and "
                        "technical alignment via task-based simulation. Deloitte 2026 Immersive "
                        "Assessment is mostly untimed with some time-factored items; EY Oceania "
                        "Job Simulation uses real-world scenarios with a practice round."
                    ),
                    platform["practice_url"],
                )
            )
        elif "criteria" in vendor_low:
            platform = PLATFORMS["criteria"]
            drills.append(
                _drill(
                    "Criteria Corp game-based cognitive drill (Cognify/CCAT)",
                    15,
                    (
                        "Complete 10 minutes of Criteria practice games (problem solving, "
                        "numerical reasoning, verbal knowledge) plus one timed CCAT set (50 Qs in "
                        "15 min, no calculator). Then review 5 workplace-behaviour items for consistency."
                    ),
                    [
                        "Complete the Criteria practice tests to learn the game mechanics.",
                        "Do timed numerical % change / ratio drills and reading-speed sets.",
                        "CCAT: answer every question (no penalty for wrong answers); average ~24 correct.",
                        "Answer workplace-behaviour items consistently, not as an ideal candidate.",
                    ],
                    (
                        "Cognify: 3 games (problem solving, numerical, verbal) ~10 min + tutorials. "
                        "CCAT: 50 Qs / 15 min, no calculator, average ~24 correct, no penalty for "
                        "wrong answers. KPMG uses CriteriaCorp: ~15 min timed game-based cognitive "
                        "+ ~15 min untimed workplace behaviours within 48h; results valid 12 months."
                    ),
                    platform["practice_url"],
                )
            )
        elif "shl" in vendor_low:
            platform = PLATFORMS["shl"]
            drills.append(
                _drill(
                    "SHL Verify Interactive cognitive drill",
                    20,
                    (
                        "Complete one SHL Direct numerical practice set and one deductive/inductive "
                        "logic set under timed conditions. Focus on table percentages, CAGR, "
                        "ratios and 'which must be true' elimination."
                    ),
                    [
                        "Do SHL Direct practice tests under timed conditions.",
                        "For numerical tables: check denominator/units before calculating.",
                        "For deductive logic: write constraints and eliminate options.",
                        "Answer OPQ-style items consistently and honestly.",
                    ],
                    (
                        "SHL Verify Interactive is interactive, remotely proctored and partially "
                        "scored; time-pressured. Numerical = data tables + decisions; deductive/"
                        "inductive = constraint/pattern logic; OPQ ~20 min personality."
                    ),
                    platform["practice_url"],
                )
            )
        elif "arctic shores" in vendor_low:
            platform = PLATFORMS["arctic shores"]
            drills.append(
                _drill(
                    "Arctic Shores game-based assessment drill",
                    20,
                    "Complete the Arctic Shores practice task and one full sample game set; aim to finish in one sitting and respond naturally.",
                    [
                        "Read the candidate guidance and complete the practice task.",
                        "Read each game instruction carefully before starting.",
                        "Respond naturally; there are no right/wrong questions.",
                        "Complete in one sitting with no distractions.",
                    ],
                    "Task-based behavioural/cognitive: up to 9 short games/tasks, ~45 min total; measures natural behaviours such as decision-making and resilience.",
                    platform["practice_url"],
                )
            )
        elif "sova" in vendor_low:
            platform = PLATFORMS["sova"]
            drills.append(
                _drill(
                    "Sova blended assessment drill",
                    20,
                    "Complete the Sova preparation hub practice test: SJT, video question and three ability question types.",
                    [
                        "Do the Sova practice test in one timed sitting.",
                        "Use a systematic row/column scan for checking/accuracy items.",
                        "Choose consistent, client-aware SJT responses.",
                    ],
                    "Sova blends cognitive, personality, motivation, competency, SJT, checking, one-way video and virtual assessment centre; scoring may be AI-assisted or human.",
                    platform["practice_url"],
                )
            )
        elif "korn ferry" in vendor_low:
            platform = PLATFORMS["korn ferry"]
            drills.append(
                _drill(
                    "Korn Ferry ability test drill",
                    20,
                    "Complete one Korn Ferry-style numerical, verbal, logical and checking sample set. Practise comparing two tables quickly.",
                    [
                        "Read the Korn Ferry candidate guide.",
                        "Do one numerical data-set set and one logical pattern set.",
                        "Practise checking accuracy by scanning rows/columns systematically.",
                    ],
                    "Numerical = data sets + decisions; logical = symbol patterns; checking = compare two tables quickly; plus personality/behavioural.",
                    platform["practice_url"],
                )
            )
        elif "hackerrank" in vendor_low:
            platform = PLATFORMS["hackerrank"]
            drills.append(
                _drill(
                    "Timed HackerRank technical screen drill",
                    45,
                    "Complete one timed HackerRank SQL/Python practice problem: read constraints, write the solution, test edge cases (NULLs, duplicates, empty inputs).",
                    [
                        "Read constraints and sample I/O before coding.",
                        "Write the simplest correct query/function first.",
                        "Test edge cases: NULLs, duplicates, empty inputs.",
                        "Review time/space complexity before submitting.",
                    ],
                    "Read the prompt twice; validate join grain and duplicates; handle NULLs with COALESCE; test 2-3 edge cases before submitting.",
                    platform["practice_url"],
                )
            )
        elif not vendor_norm:
            drills.append(
                _drill(
                    "Generic cognitive + behavioural baseline drill",
                    15,
                    "Complete one timed numerical/verbal practice set (20 questions) and note 3 STAR examples matched to the role. Confirm the actual vendor from the invite email.",
                    [
                        "Check the invite email for vendor, deadline and format.",
                        "Do one timed numerical/verbal practice set.",
                        "Draft 3 STAR bullets from your evidence ledger.",
                    ],
                    "Most Australian graduate screens blend cognitive/behavioural assessment with a video or simulation; let the invite email override any assumption.",
                    "https://www.shl.com/shldirect/en/practice-tests/",
                )
            )

    if stage_key in {"interview", "assessment_centre"}:
        if stage_key == "assessment_centre":
            drills.append(
                _drill(
                    "Assessment centre group case & panel rehearsal",
                    25,
                    (
                        f"Run a 20-minute mock group case for {company}: read the brief alone, "
                        "assign roles/time, structure 2-3 options, quantify what you can, and "
                        "present a recommendation with risks. Then rehearse a 2-minute STAR "
                        "leadership example."
                    ),
                    [
                        "Read the brief alone and clarify the objective and constraints.",
                        "Agree roles and timeboxing; make space for others to contribute.",
                        "Structure options with a simple issue tree and quantify assumptions.",
                        "Present a clear recommendation, risks and next steps.",
                    ],
                    "Assessors watch collaboration, listening, inclusion and commercial judgement — not who talks loudest. Use a clear structure and bring others in.",
                    "https://www.theforage.com/",
                )
            )
        else:
            drills.append(
                _drill(
                    "Panel interview STAR story rehearsal",
                    20,
                    (
                        f"Rehearse 3 answers for a {company} panel interview: (1) data/SQL/Excel/Python "
                        "project; (2) competing priorities or ambiguity; (3) feedback/mistake and "
                        "what you changed. Time each to 90-120s using only evidence-ledger facts."
                    ),
                    [
                        "Pick 3 stories from your evidence ledger; state the real metric only.",
                        "Use context (1-2 sentences) -> task -> 3-4 actions -> result -> reflection.",
                        "Prepare for one follow-up probe per story (e.g. 'what would you do differently?').",
                    ],
                    "STAR/CAR: Context -> Task -> Actions -> quantified Result -> 1-sentence reflection. Never invent numbers or skills not in the ledger.",
                    "https://www.theforage.com/",
                )
            )
    return drills


def _sql_drill() -> dict[str, Any]:
    return _drill(
        "SQL window functions, CTEs and JOINs drill",
        12,
        (
            "Write a query returning the top 2 products by revenue in each category from a "
            "sales table, then a second query for month-on-month revenue growth by region using "
            "LAG. Use a CTE, JOIN and ROW_NUMBER()."
        ),
        [
            "Check grain and join keys before aggregating; validate row counts after joins.",
            "Use a CTE for staged aggregation.",
            "Use ROW_NUMBER() OVER (PARTITION BY category ORDER BY revenue DESC) for top-N per group.",
            "Use LAG(revenue) OVER (PARTITION BY region ORDER BY month) for period-over-period.",
            "Handle NULLs with COALESCE and check COUNT(column) vs COUNT(*).",
        ],
        (
            "WITH ranked AS (SELECT category, product_id, SUM(revenue) AS revenue, "
            "ROW_NUMBER() OVER (PARTITION BY category ORDER BY SUM(revenue) DESC) AS rn "
            "FROM sales GROUP BY category, product_id) "
            "SELECT category, product_id, revenue FROM ranked WHERE rn <= 2; "
            "For growth: revenue - LAG(revenue) OVER (PARTITION BY region ORDER BY month)."
        ),
        "https://datalemur.com/sql-interview-questions",
    )


def _python_drill() -> dict[str, Any]:
    return _drill(
        "Python/pandas cleaning, merge and aggregation drill",
        15,
        (
            "Load a CSV with duplicate IDs, mixed date formats and missing values. Parse dates, "
            "drop_duplicates, clean strings with regex/TRIM equivalents, merge with "
            "validate='one_to_many' and indicator=True, then groupby.agg and pivot_table."
        ),
        [
            "Inspect dtypes and missingness before transforming.",
            "Parse dates and normalise strings; drop duplicates on the real key.",
            "Use merge(validate=..., indicator=True) and inspect unmatched rows.",
            "Aggregate with groupby.agg and pivot_table; export a clean summary.",
        ],
        (
            "Use pd.to_datetime(errors='coerce'), str.strip/replace, drop_duplicates(subset=...), "
            "merge(..., how='left', validate='one_to_many', indicator=True), "
            "groupby('segment').agg(revenue=('revenue', 'sum')), pivot_table(index=..., columns=..., values=..., aggfunc='sum')."
        ),
        "https://www.kaggle.com/learn/pandas",
    )


def _excel_drill() -> dict[str, Any]:
    return _drill(
        "Excel XLOOKUP, PivotTable and driver-based modelling drill",
        15,
        (
            "Build a 3-sheet mini model: raw transactions -> cleaned table (remove duplicates, "
            "TRIM/SUBSTITUTE) -> XLOOKUP with if_not_found, SUMIFS with date criteria, "
            "PivotTable showing % of total, and a driver-based revenue scenario/sensitivity "
            "table with a check row."
        ),
        [
            "Clean text/dates (TRIM, SUBSTITUTE, text-to-columns) and remove duplicates.",
            "Use XLOOKUP(..., if_not_found) or INDEX/MATCH; wrap with IFERROR where useful.",
            "Use SUMIFS/COUNTIFS with date criteria and a PivotTable with % of total.",
            "Build a driver-based revenue model with scenario/sensitivity table and a check row.",
            "Format charts cleanly and document assumptions.",
        ],
        (
            "XLOOKUP(lookup_value, lookup_array, return_array, 'Not found'); "
            "SUMIFS(sum_range, date_range, \">=\"&start, date_range, \"<=\"&end); "
            "PivotTable with Show Values As = % of Grand Total; check row = model total - source total (should be 0)."
        ),
        "https://exceljet.net/",
    )


def _power_bi_drill(company: str) -> dict[str, Any]:
    return _drill(
        "Power BI dashboard & commercial interpretation drill",
        15,
        (
            f"Given revenue up 8% but margin down for {company}, define the metric/grain/filter, "
            "sketch or build one Power BI page with a DAX measure, then explain: what happened "
            "-> why -> what next. Recommend the next cut of data."
        ),
        [
            "State the metric definition, grain and filters before reading the chart.",
            "Check for misleading y-axis, small denominators or missing segments.",
            "Segment variance by product/region/channel: price vs volume vs mix.",
            "Write one DAX measure (e.g. Margin % = DIVIDE([Gross Profit], [Revenue])).",
            "Recommend one next data cut and one action.",
        ],
        (
            "What happened (revenue +8%, margin down) -> why (mix shift, discounting or cost "
            "inflation; quantify with price/volume/mix) -> what next (validate data quality, "
            "prioritise highest-margin-at-risk segment, set a measurable follow-up)."
        ),
        "https://learn.microsoft.com/en-us/power-bi/",
    )


def _pricing_case_drill(company: str) -> dict[str, Any]:
    return _drill(
        "Commercial pricing & economics mini-case",
        12,
        (
            "Price rises 10%; price elasticity is -0.6. What happens to volume and revenue? "
            "Then calculate unit economics for ARPU $30/mo, gross margin 70%, CAC $180: "
            "monthly gross profit, payback months, 24-month LTV and LTV:CAC. Finish with a "
            f"one-sentence recommendation for {company}."
        ),
        [
            "%ΔQ = elasticity x %ΔP = -0.6 x 10% = -6% volume.",
            "Revenue factor = 1.10 x 0.94 = 1.034 -> +3.4% revenue; then check margin impact.",
            "Unit economics: gross profit = $30 x 70% = $21/mo; payback = $180 / $21 = 8.6 months.",
            "24-month LTV = $21 x 24 = $504; LTV:CAC = $504 / $180 = 2.8x.",
            "State assumptions and sanity-check the recommendation.",
        ],
        (
            "Volume -6%; revenue +3.4% (1.10 x 0.94 = 1.034). Gross profit $21/mo; CAC payback "
            "8.6 months; 24-month LTV $504; LTV:CAC 2.8x. Recommend only if margin/retention "
            "assumptions hold and test with a small price change first."
        ),
        "https://www.core-econ.org/",
    )


def _takehome_drill(company: str) -> dict[str, Any]:
    return _drill(
        "Take-home challenge workflow & 5-minute presentation drill",
        25,
        (
            f"Pick a small public or synthetic dataset relevant to {company}. Spend 20 minutes: "
            "clarify the question -> clean/validate -> analyse -> visualise one insight -> "
            "recommend an action. Rehearse a 5-7 minute presentation and one 'what would you "
            "do differently' reflection."
        ),
        [
            "Write down the question, assumptions and success criteria first.",
            "Validate data quality and note limitations honestly.",
            "Produce one chart/table that supports the recommendation.",
            "Present issue -> analysis -> recommendation -> risks in 5-7 minutes.",
            "Prepare a truthful reflection on what you would change.",
        ],
        "Clarify -> analyse -> visualise -> recommend. Timebox to 5-7 minutes; state assumptions and what you would do differently.",
        "https://www.theforage.com/",
    )


# ---------------------------------------------------------------------------
# Evidence-ledger stories, projects, gaps and questions
# ---------------------------------------------------------------------------
def _kw_hit(keyword: str, text: str) -> bool:
    kw = clean_text(keyword).lower()
    if not kw:
        return False
    if kw == "r":
        return bool(re.search(r"(?<![A-Za-z])R(?![A-Za-z])", text))
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", text.lower()))


def _collect_jd_keywords(job: dict[str, Any]) -> list[str]:
    jd_text = "\n".join(
        str(part or "")
        for part in (
            job.get("title"),
            job.get("description_md") or job.get("description_text") or job.get("description"),
            " ".join(str(s) for s in (job.get("skills") or [])),
        )
    )
    keywords = extract_jd_keywords(jd_text)
    seen = {k.lower() for k in keywords}
    for raw in job.get("skills") or []:
        label = clean_text(raw)
        if label and label.lower() not in seen:
            keywords.append(label)
            seen.add(label.lower())
    return keywords


def _select_stories(
    profile: CandidateProfile,
    jd_keywords: list[str],
    max_stories: int = 5,
) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []

    for idx, exp in enumerate(profile.experience):
        if not exp.bullets:
            continue
        items = exp.bullets
        title = f"{clean_text(exp.role)} at {clean_text(exp.company)}" if exp.role or exp.company else f"Experience {idx + 1}"
        groups.append(
            {
                "order": len(groups),
                "kind": "experience",
                "title": title,
                "evidence_items": items,
                "url": "",
                "tech": [],
                "context_text": f"{exp.role} {exp.company} {exp.context}",
            }
        )

    for idx, proj in enumerate(profile.projects):
        if not proj.bullets:
            continue
        groups.append(
            {
                "order": len(groups),
                "kind": "project",
                "title": clean_text(proj.name) or f"Project {idx + 1}",
                "evidence_items": proj.bullets,
                "url": proj.url,
                "tech": list(proj.tech),
                "context_text": f"{proj.name} {proj.summary} {' '.join(proj.tech)} {' '.join(proj.tags)}",
            }
        )

    if profile.education:
        edu = profile.education[0]
        edu_item = profile.all_evidence_map().get(edu.id)
        if edu_item is not None:
            groups.append(
                {
                    "order": len(groups),
                    "kind": "education",
                    "title": f"{clean_text(edu.degree)} - {clean_text(edu.institution)}",
                    "evidence_items": [edu_item],
                    "url": "",
                    "tech": [],
                    "context_text": f"{edu.degree} {edu.institution} {' '.join(edu.relevant_coursework)}",
                }
            )

    scored: list[tuple[float, int, dict[str, Any]]] = []
    for group in groups:
        matched: list[str] = []
        score = 0.0
        for kw in jd_keywords:
            if _kw_hit(kw, group["context_text"]):
                score += 0.5
                if kw not in matched:
                    matched.append(kw)
        for item in group["evidence_items"]:
            item_text = " ".join(
                [item.text, " ".join(item.tags), " ".join(item.metrics)]
            )
            for kw in jd_keywords:
                if _kw_hit(kw, item_text):
                    score += 1.0
                    if kw not in matched:
                        matched.append(kw)
        group["matched_keywords"] = matched
        group["score"] = score
        scored.append((score, group["order"], group))

    scored.sort(key=lambda row: (-row[0], row[1]))
    picked = [row[2] for row in scored if row[0] > 0][:max_stories]
    if len(picked) < min(3, len(scored)):
        for _score, _order, group in scored:
            if group not in picked:
                picked.append(group)
            if len(picked) >= min(3, len(scored)):
                break

    stories: list[dict[str, Any]] = []
    for i, group in enumerate(picked, start=1):
        items = group["evidence_items"][:2]
        quotes = [clean_text(item.text) for item in items if clean_text(item.text)]
        evidence_ids = [item.id for item in items]
        metrics: list[str] = []
        for item in items:
            for m in item.metrics:
                if m and m not in metrics:
                    metrics.append(m)
        matched = list(group.get("matched_keywords") or [])
        kw_phrase = ", ".join(matched[:3]) if matched else "your evidenced work"
        use_for = [
            f"Tell me about a time you used {kw_phrase} to solve a problem.",
            "Explain a complex analysis or project to a non-technical audience.",
        ]
        if matched and any(k.lower() in {"stakeholder", "reporting", "commercial", "pricing"} for k in matched):
            use_for.append("Tell me about a time you managed competing priorities or stakeholders.")
        if group["kind"] == "project":
            use_for.append("Walk me through a project end-to-end (problem -> method -> insight -> action).")
        first_quote = quotes[0][:190] + ("..." if len(quotes[0]) > 190 else "") if quotes else ""
        outline = [
            f"S/T (from ledger): {first_quote}",
            "A: State your specific actions using only the cited evidence IDs; confirm any detail not written in the ledger.",
            (
                f"R (verified metrics): {', '.join(metrics)}"
                if metrics
                else "R: State the verified outcome from the ledger; do not invent metrics."
            ),
            "Reflection: What you learned or would repeat/change, in your own truthful words.",
        ]
        stories.append(
            {
                "id": f"story_{i}",
                "title": group["title"],
                "source_type": group["kind"],
                "evidence_ids": evidence_ids,
                "quotes": quotes,
                "matched_keywords": matched,
                "url": group.get("url") or "",
                "tech": group.get("tech") or [],
                "use_for": use_for,
                "outline": outline,
                "confirm_before_interview": (
                    "Confirm your exact personal role and any detail not written in the ledger; "
                    "never add unverified numbers or skills."
                ),
            }
        )
    return stories


def _select_projects(profile: CandidateProfile, jd_keywords: list[str]) -> list[dict[str, Any]]:
    projects: list[tuple[float, int, dict[str, Any]]] = []
    for idx, proj in enumerate(profile.projects):
        blob = " ".join(
            [proj.name, proj.summary, " ".join(proj.tech), " ".join(proj.tags)]
            + [b.text for b in proj.bullets]
        )
        matched = [kw for kw in jd_keywords if _kw_hit(kw, blob)]
        score = float(len(matched)) + (0.5 if proj.url else 0.0)
        projects.append(
            (
                score,
                idx,
                {
                    "id": proj.id,
                    "name": clean_text(proj.name),
                    "url": proj.url,
                    "tech": list(proj.tech),
                    "summary": clean_text(proj.summary),
                    "matched_keywords": matched,
                    "evidence_ids": [b.id for b in proj.bullets],
                    "bullets": [clean_text(b.text) for b in proj.bullets],
                },
            )
        )
    projects.sort(key=lambda row: (-row[0], row[1]))
    return [row[2] for row in projects[:3]]


def _profile_support(profile: CandidateProfile, keyword: str) -> tuple[bool, bool]:
    """Return (evidenced_in_ledger, listed_in_skills) for a JD keyword."""

    evidence_map = profile.all_evidence_map()
    for item in evidence_map.values():
        blob = " ".join([item.text, " ".join(item.tags), " ".join(item.metrics)])
        if _kw_hit(keyword, blob):
            return True, True
    for proj in profile.projects:
        blob = " ".join([proj.name, proj.summary, " ".join(proj.tech), " ".join(proj.tags)])
        if _kw_hit(keyword, blob):
            return True, True
    for exp in profile.experience:
        blob = f"{exp.role} {exp.company} {exp.context}"
        if _kw_hit(keyword, blob):
            return True, True
    for items in (profile.skills or {}).values():
        for item in items:
            if _kw_hit(keyword, item):
                return False, True
    for edu in profile.education:
        blob = " ".join([edu.degree, " ".join(edu.relevant_coursework)])
        if _kw_hit(keyword, blob):
            return True, True
    return False, False


def _proof_action(keyword: str) -> str:
    low = keyword.lower()
    mapping = {
        "sql": "Complete 5 DataLemur SQL window/CTE/JOIN questions and save your queries.",
        "postgresql": "Complete 5 PostgreSQL exercises covering joins and window functions.",
        "python": "Complete one Kaggle Pandas mini-task and push a notebook with the output.",
        "pandas": "Complete one Kaggle Pandas mini-task and push a notebook with the output.",
        "excel": "Build a 3-sheet XLOOKUP + PivotTable + sensitivity model with a check row.",
        "power query": "Do one Power Query merge/unpivot exercise and document the steps.",
        "power bi": "Build a one-page Power BI dashboard from a public CSV and write 3 insight bullets.",
        "tableau": "Build one Tableau Public chart/dashboard and write 3 insight bullets.",
        "dbt": "Complete one free dbt intro tutorial and note what you learned; do not claim production use.",
        "snowflake": "Complete one free Snowflake intro lab and note what you learned; do not claim production use.",
        "econometrics": "Run one small regression in statsmodels and write a plain-English coefficient interpretation.",
        "statistics": "Complete one hypothesis-testing/A-B significance exercise and interpret the result.",
        "forecasting": "Build one simple trend + seasonality forecast with MAPE on a public dataset.",
        "pricing": "Work through one elasticity pricing mini-case and write the recommendation.",
        "a/b testing": "Work through one A/B test sample-size and significance example.",
    }
    return mapping.get(
        low,
        "Complete one small practice exercise and add a verified bullet only after you have done it.",
    )


def _build_gap_bridges(
    jd_keywords: list[str],
    profile: CandidateProfile,
    evaluation: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    supported: list[str] = []
    gaps: list[dict[str, Any]] = []
    requirement_list: list[str] = list(jd_keywords)

    for extra in evaluation.get("honest_gaps") or []:
        label = clean_text(extra)
        if label and label.lower() not in {k.lower() for k in requirement_list}:
            requirement_list.append(label)

    for kw in requirement_list:
        evidenced, listed = _profile_support(profile, kw)
        if evidenced:
            supported.append(kw)
            continue
        status = "partial" if listed else "gap"
        adjacent = supported[:4] or [
            clean_text(item)
            for items in (profile.skills or {}).values()
            for item in items[:2]
            if clean_text(item)
        ][:3]
        adjacent_text = ", ".join(adjacent) if adjacent else "the evidenced skills in your ledger"
        if status == "partial":
            truthful_bridge = (
                f"{kw} is listed in your skills but has no bullet-level evidence or metric in "
                f"your ledger. Cite only what you can prove and be explicit about your current "
                f"depth; connect to {adjacent_text} where relevant."
            )
        else:
            truthful_bridge = (
                f"No ledger evidence for {kw}. Say plainly you have not used {kw} yet, then "
                f"bridge to adjacent evidenced work ({adjacent_text}) and describe a concrete "
                f"practice step you are taking. Never imply prior {kw} experience."
            )
        gaps.append(
            {
                "requirement": kw,
                "status": status,
                "evidence_ids": [],
                "truthful_bridge": truthful_bridge,
                "proof_48h": _proof_action(kw),
                "do_not_claim": (
                    f"Do not claim hands-on {kw} experience; it is not supported by your evidence ledger."
                ),
                "resource_url": PLATFORMS.get("criteria", {}).get("practice_url")
                if kw.lower() in {"criteria", "ccat"}
                else None,
            }
        )
    return gaps, supported, requirement_list


def _build_questions(
    company: str,
    role_title: str,
    stories: list[dict[str, Any]],
    profile: CandidateProfile,
) -> list[dict[str, Any]]:
    top_ids = stories[0]["evidence_ids"][:2] if stories else []
    data_ids = next(
        (
            s["evidence_ids"][:2]
            for s in stories
            if any(
                k.lower() in {"sql", "python", "excel", "power bi", "pandas", "data quality", "pricing"}
                for k in s.get("matched_keywords", [])
            )
        ),
        top_ids,
    )
    comm_ids = next(
        (
            s["evidence_ids"][:2]
            for s in stories
            if any(
                k.lower() in {"stakeholder", "reporting", "commercial", "data quality"}
                for k in s.get("matched_keywords", [])
            )
        ),
        top_ids,
    )
    edu_ids = [profile.education[0].id] if profile.education else top_ids

    return [
        {
            "question": "Tell me about yourself.",
            "qtype": "video",
            "likely_stage": "video",
            "competency": "communication",
            "why_asked": "Warm-up to test clarity, motivation and relevance.",
            "answer_frame": "direct",
            "evidence_ids": edu_ids + top_ids,
            "outline": [
                "Present (10s): degree/institution and current role or focus.",
                "2 proof points: one evidenced project/experience metric from the ledger.",
                "Why this role: one sentence tying your evidence to the role.",
            ],
            "avoid": "Life story, cliches, unverified claims.",
        },
        {
            "question": f"Why {company} and why this {role_title} role?",
            "qtype": "motivational",
            "likely_stage": "video",
            "competency": "motivation",
            "why_asked": "Tests research and genuine role fit.",
            "answer_frame": "direct",
            "evidence_ids": top_ids,
            "outline": [
                "2 specific, verified hooks from the playbook/sources (do not invent news or personal connections).",
                "Connect one hook to a real evidence item from your ledger.",
                "State what you want to learn/contribute in this role.",
            ],
            "avoid": "Generic praise, fake personal connections, unverified company facts.",
        },
        {
            "question": "Tell me about a time you used data/SQL/Excel/Python to solve a problem.",
            "qtype": "behavioural",
            "likely_stage": "video",
            "competency": "analytical problem solving",
            "why_asked": "Core competency for data/commercial graduate roles.",
            "answer_frame": "STAR",
            "evidence_ids": data_ids,
            "outline": [
                "S/T: context and problem in 1-2 sentences.",
                "A: 3-4 specific actions from the ledger story.",
                "R: quantified result (only verified metrics).",
            ],
            "avoid": "Vague 'we', invented metrics, claiming tools absent from ledger.",
        },
        {
            "question": "Tell me about a time you managed competing priorities or an ambiguous task.",
            "qtype": "behavioural",
            "likely_stage": "interview",
            "competency": "ownership & prioritisation",
            "why_asked": "Tests how you structure ambiguity and deadlines.",
            "answer_frame": "STAR",
            "evidence_ids": comm_ids,
            "outline": [
                "S/T: competing demands and constraints.",
                "A: how you prioritised, clarified assumptions and communicated.",
                "R: outcome and reflection.",
            ],
            "avoid": "Pretending ambiguity did not exist; fabricated conflict.",
        },
        {
            "question": "Tell me about a conflict with a stakeholder or team member and how you handled it.",
            "qtype": "behavioural",
            "likely_stage": "interview",
            "competency": "collaboration",
            "why_asked": "Tests stakeholder management and emotional intelligence.",
            "answer_frame": "STAR",
            "evidence_ids": comm_ids,
            "outline": [
                "Use a real, truthful example (ledger or confirmed personal experience).",
                "Explain the other perspective and how you listened/communicated.",
                "Result: resolution and what you learned.",
            ],
            "avoid": "Inventing conflict; blaming others.",
        },
        {
            "question": "Describe a mistake or analysis that didn't go to plan. What did you change?",
            "qtype": "behavioural",
            "likely_stage": "interview",
            "competency": "learning & integrity",
            "why_asked": "Tests self-awareness and accountability.",
            "answer_frame": "STAR",
            "evidence_ids": top_ids,
            "outline": [
                "State the real mistake briefly and own it.",
                "Explain how you caught it and corrected the analysis/process.",
                "State the concrete change you made afterwards.",
            ],
            "avoid": "Fake weakness or blaming a teammate.",
        },
        {
            "question": "A client wants a deliverable by Friday, but you find a data quality issue. What do you do?",
            "qtype": "situational",
            "likely_stage": "interview",
            "competency": "data quality & judgement",
            "why_asked": "Tests integrity, prioritisation and client communication.",
            "answer_frame": "situational",
            "evidence_ids": comm_ids,
            "outline": [
                "Quantify the data-quality issue and impact on the deliverable.",
                "Validate the root cause and document the correction.",
                "Communicate early with the client: options, revised timeline and recommendation.",
                "Escalate if needed and add a check to prevent recurrence.",
            ],
            "avoid": "Hiding the issue or silently sending unreliable data.",
        },
        {
            "question": "Explain a complex analysis to a non-technical audience.",
            "qtype": "technical",
            "likely_stage": "interview",
            "competency": "communication",
            "why_asked": "Tests whether you can translate analysis into commercial insight.",
            "answer_frame": "direct",
            "evidence_ids": data_ids,
            "outline": [
                "One-sentence plain-English takeaway.",
                "One simple analogy or example (e.g. price elasticity: a 10% price rise with -0.6 elasticity cuts volume 6%).",
                "So-what: the recommendation and the caveat/assumption.",
            ],
            "avoid": "Jargon dumping and unverified numbers.",
        },
        {
            "question": "Tell me about a time you learned a new tool quickly.",
            "qtype": "behavioural",
            "likely_stage": "interview",
            "competency": "learning agility",
            "why_asked": "Tests gap-bridging and learning speed.",
            "answer_frame": "STAR",
            "evidence_ids": top_ids,
            "outline": [
                "What tool/skill you needed to learn and why.",
                "How you learned it (practice, documentation, small project).",
                "Concrete outcome; if it is a current gap, be explicit about your real depth.",
            ],
            "avoid": "Claiming tools listed in the JD but absent from the ledger.",
        },
        {
            "question": "Why this stream/team?",
            "qtype": "motivational",
            "likely_stage": "video",
            "competency": "role fit",
            "why_asked": "Used in team-preference steps (e.g. PwC) and stream interviews.",
            "answer_frame": "direct",
            "evidence_ids": top_ids,
            "outline": [
                "State your stream/team preference clearly.",
                "Link one verified team focus to your evidence.",
                "Mention one question you want to explore about the team.",
            ],
            "avoid": "Saying 'any team is fine'; inventing team facts.",
        },
    ]


# ---------------------------------------------------------------------------
# Free practice resources
# ---------------------------------------------------------------------------
FREE_RESOURCES: list[dict[str, Any]] = [
    {
        "label": "SHL Direct practice tests",
        "url": "https://www.shl.com/shldirect/en/practice-tests/",
        "why": "SHL Verify Interactive / OPQ style practice",
        "tags": ["shl", "cognitive"],
    },
    {
        "label": "Criteria practice tests",
        "url": "https://www.criteriacorp.com/candidates/practice-tests",
        "why": "CriteriaCog/CCAT/Cognify practice",
        "tags": ["criteria", "cognitive"],
    },
    {
        "label": "Cappfinity Emerging Talent Assessment",
        "url": "https://cappfinity.com/solutions/for-talent-leaders/assessments/emerging-talent-assessment/",
        "why": "Strengths/simulation format overview",
        "tags": ["cappfinity", "cognitive"],
    },
    {
        "label": "HireVue interview tips",
        "url": "https://www.hirevue.com/candidates/interview-tips",
        "why": "On-demand video timing and delivery tips",
        "tags": ["hirevue", "video"],
    },
    {
        "label": "DataLemur SQL interview questions",
        "url": "https://datalemur.com/sql-interview-questions",
        "why": "Window/CTE/JOIN SQL drills",
        "tags": ["sql"],
    },
    {
        "label": "HackerRank SQL practice",
        "url": "https://www.hackerrank.com/domains/sql",
        "why": "Timed SQL practice",
        "tags": ["sql", "hackerrank"],
    },
    {
        "label": "LeetCode SQL 50",
        "url": "https://leetcode.com/studyplan/top-sql-50/",
        "why": "Structured SQL 50-problem study plan",
        "tags": ["sql"],
    },
    {
        "label": "SQLZoo",
        "url": "https://sqlzoo.net/",
        "why": "SQL basics to joins/aggregates",
        "tags": ["sql"],
    },
    {
        "label": "ExcelJet",
        "url": "https://exceljet.net/",
        "why": "XLOOKUP, SUMIFS, PivotTables and modelling formulas",
        "tags": ["excel"],
    },
    {
        "label": "Microsoft Excel training",
        "url": "https://support.microsoft.com/en-us/excel",
        "why": "Official Excel formulas and PivotTable guidance",
        "tags": ["excel"],
    },
    {
        "label": "CFI free courses",
        "url": "https://corporatefinanceinstitute.com/collections/free-courses/",
        "why": "Financial modelling and Excel fundamentals",
        "tags": ["excel", "financial modelling"],
    },
    {
        "label": "Kaggle Pandas",
        "url": "https://www.kaggle.com/learn/pandas",
        "why": "Python/pandas data cleaning and aggregation",
        "tags": ["python", "pandas"],
    },
    {
        "label": "Microsoft Power BI docs",
        "url": "https://learn.microsoft.com/en-us/power-bi/",
        "why": "Power BI visuals and DAX measures",
        "tags": ["power bi", "bi"],
    },
    {
        "label": "Tableau training",
        "url": "https://www.tableau.com/learn/training",
        "why": "Tableau visualisation basics",
        "tags": ["tableau", "bi"],
    },
    {
        "label": "Core Econ",
        "url": "https://www.core-econ.org/",
        "why": "Economics reasoning for pricing/case drills",
        "tags": ["economics", "pricing", "case"],
    },
    {
        "label": "Marginal Revolution University",
        "url": "https://mru.org/",
        "why": "Short economics and pricing videos",
        "tags": ["economics", "pricing", "case"],
    },
    {
        "label": "Udacity A/B Testing",
        "url": "https://www.udacity.com/course/ab-testing--ud257",
        "why": "A/B testing and experiment design",
        "tags": ["a/b testing", "statistics"],
    },
    {
        "label": "Forage free virtual job simulations",
        "url": "https://www.theforage.com/",
        "why": "Free employer-style job simulations and case practice",
        "tags": ["assessment_centre", "video", "case", "consulting"],
    },
]


def _select_resources(
    vendor: str | None,
    stage_key: str,
    role_family: str,
    jd_keywords: list[str],
    playbook: dict[str, Any],
) -> list[dict[str, Any]]:
    tags: set[str] = {stage_key}
    if vendor:
        tags.add(vendor.lower())
    for kw in jd_keywords:
        tags.add(kw.lower())
    if role_family == "data_analytics":
        tags.update({"sql", "python", "power bi", "excel"})
    elif role_family == "economics_policy":
        tags.update({"economics", "pricing", "excel"})
    elif role_family == "consulting":
        tags.update({"case", "economics", "excel"})
    elif role_family == "tech_data":
        tags.update({"sql", "python"})
    else:
        tags.update({"excel", "economics"})

    picked: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    def add(label: str, url: str, why: str) -> None:
        if not url or url in seen_urls:
            return
        seen_urls.add(url)
        picked.append({"label": label, "url": url, "why": why, "free": True})

    platform = None
    vendor_low = (vendor or "").lower()
    for key, profile in PLATFORMS.items():
        if key in vendor_low or (vendor and vendor_low in " ".join(profile.get("aliases", [])).lower()):
            platform = profile
            break
    if platform:
        add(platform["name"] + " practice", platform["practice_url"], platform["format"][:120])

    for res in FREE_RESOURCES:
        res_tags = set(res["tags"])
        if res_tags & tags:
            add(res["label"], res["url"], res["why"])
        if len(picked) >= 8:
            break

    # Always include at least 4 high-leverage resources.
    for res in FREE_RESOURCES:
        if len(picked) >= 4:
            break
        add(res["label"], res["url"], res["why"])
    return picked


# ---------------------------------------------------------------------------
# Context builder + public API
# ---------------------------------------------------------------------------
def _word_count(text: str) -> int:
    return len(re.findall(r"\S+", text))


def _priority_actions(
    drills: list[dict[str, Any]],
    stories: list[dict[str, Any]],
    stage_key: str,
    deadline: str | None,
) -> list[str]:
    actions: list[str] = []
    if drills:
        actions.append(f"{drills[0]['title']} ({drills[0]['time_min']} min).")
    if stories:
        ids = ", ".join(stories[0]["evidence_ids"][:3])
        actions.append(f"Rehearse story 1: {stories[0]['title']} ({ids}).")
    if len(drills) > 1:
        actions.append(f"{drills[1]['title']} ({drills[1]['time_min']} min).")
    actions.append(
        "Confirm vendor, deadline and rules in the official invite email/portal; invite evidence overrides this playbook."
        if deadline
        else "Check invite email/portal for the exact deadline and vendor; invite evidence overrides this playbook."
    )
    actions.append("Review honest gap bridges — never claim a skill absent from your evidence ledger.")
    return actions[:5]


def _build_context(
    job: dict[str, Any],
    profile: CandidateProfile,
    evaluation: dict[str, Any],
    *,
    stage: str,
    vendor_override: str | None,
    deadline_iso: str | None,
) -> dict[str, Any]:
    company = clean_text(job.get("company") or "Company")
    role_title = clean_text(job.get("title") or "Role")
    description = clean_text(
        job.get("description_md") or job.get("description_text") or job.get("description") or ""
    )
    jd_text = " ".join(
        [
            description,
            role_title,
            " ".join(str(s) for s in (job.get("skills") or [])),
            clean_text(job.get("location") or ""),
        ]
    )
    stage_key = _canonical_stage(stage)
    role_family = detect_role_family(jd_text)
    jd_keywords = _collect_jd_keywords(job)

    playbook = lookup_employer_playbook(company)
    if playbook is None:
        playbook = _fallback_playbook(company)
    playbook_id = playbook.get("id") or playbook.get("name", "unknown").lower().replace(" ", "_")

    stages = playbook.get("stages") or {}
    stage_data = stages.get(stage_key)
    if stage_data is None:
        stage_data = _generic_stage(stage_key, company)

    playbook_stage_vendor = stage_data.get("vendor") or (
        playbook.get("vendor") if stage_key == "oa" else None
    )
    override_vendor = normalize_vendor(vendor_override)
    if override_vendor:
        effective_vendor = override_vendor
        vendor_source = "email_override"
        vendor_confidence = CONFIDENCE_CONFIRMED
    else:
        effective_vendor = normalize_vendor(playbook_stage_vendor)
        vendor_source = "employer_playbook" if not playbook.get("fallback") else "role_family_playbook"
        vendor_confidence = stage_data.get("confidence") or playbook.get("confidence") or CONFIDENCE_REPORTED

    # Email-override precedence: replace the playbook stage format/actions with the
    # email-confirmed vendor profile so the rendered pack never contradicts the invite.
    stage_plan = copy.deepcopy(stage_data)
    if override_vendor:
        platform = _platform_for_vendor(override_vendor)
        playbook_default_label = playbook_stage_vendor or "not publicly named"
        override_format = (
            f"Invite email override: {override_vendor} confirmed from the invite email; "
            f"this overrides the employer playbook default ({playbook_default_label})."
        )
        if platform:
            override_format += " " + str(platform.get("format") or "")
            stage_plan["scoring_focus"] = list(platform.get("scoring_focus") or [])
            stage_plan["prep_actions"] = list(platform.get("prep_actions") or []) + [
                "Use the exact deadline, duration and rules stated in the invite email."
            ]
        stage_plan["vendor"] = override_vendor
        stage_plan["confidence"] = CONFIDENCE_CONFIRMED
        stage_plan["format"] = override_format

    deadline = clean_text(deadline_iso or job.get("deadline_at") or "") or None

    stories = _select_stories(profile, jd_keywords)
    projects = _select_projects(profile, jd_keywords)
    gap_bridges, supported_keywords, requirement_keywords = _build_gap_bridges(
        jd_keywords, profile, evaluation
    )
    questions = _build_questions(company, role_title, stories, profile)

    drills: list[dict[str, Any]] = []
    seen_titles: set[str] = set()

    def add_drill(d: dict[str, Any] | None) -> None:
        if not d:
            return
        key = d["title"].strip().lower()
        if key in seen_titles:
            return
        seen_titles.add(key)
        drills.append(d)

    for d in _vendor_drills(
        stage_key,
        effective_vendor,
        playbook,
        stage_plan,
        company,
        role_title,
    ):
        add_drill(d)

    jd_low = jd_text.lower()
    scoring_blob = " ".join(stage_plan.get("scoring_focus") or []).lower()
    has_sql = (
        "sql" in jd_low
        or "sql" in scoring_blob
        or any(k.lower() == "sql" for k in jd_keywords)
    )
    has_python = (
        "python" in jd_low
        or "pandas" in jd_low
        or "python" in scoring_blob
        or "pandas" in scoring_blob
        or any(k.lower() in {"python", "pandas"} for k in jd_keywords)
    )
    has_excel = (
        "excel" in jd_low
        or "excel" in scoring_blob
        or any(k.lower() == "excel" for k in jd_keywords)
    )
    has_bi = any(
        token in jd_low
        or token in scoring_blob
        or any(k.lower() == token for k in jd_keywords)
        for token in ("power bi", "powerbi", "tableau", "dashboard")
    )
    has_econ_case = role_family in {
        "commerce_general",
        "data_analytics",
        "economics_policy",
        "consulting",
    } or any(k.lower() in {"pricing", "economics", "econometrics", "forecasting"} for k in jd_keywords)

    if has_sql or role_family in {"data_analytics", "tech_data"}:
        add_drill(_sql_drill())
    if has_python or role_family in {"data_analytics", "tech_data"}:
        add_drill(_python_drill())
    if has_excel or role_family in {"commerce_general", "data_analytics", "economics_policy"}:
        add_drill(_excel_drill())
    if has_bi or role_family == "data_analytics":
        add_drill(_power_bi_drill(company))
    if has_econ_case:
        add_drill(_pricing_case_drill(company))
    if playbook_id in {"canva", "atlassian"} or "take-home" in (
        stage_plan.get("format") or ""
    ).lower():
        add_drill(_takehome_drill(company))

    drills = drills[:9]
    resources = _select_resources(
        effective_vendor, stage_key, role_family, jd_keywords, playbook
    )

    priority_actions = _priority_actions(drills, stories, stage_key, deadline)
    unknowns: list[str] = []
    if not effective_vendor:
        unknowns.append(
            "Assessment vendor is not publicly confirmed for this employer/stage; verify in the invite email."
        )
    if not deadline:
        unknowns.append(
            "Deadline not supplied; check the invite email/portal and update before completing the assessment."
        )
    if stage_plan.get("confidence") in {CONFIDENCE_DESCRIBED, CONFIDENCE_REPORTED}:
        unknowns.append(
            f"Stage format confidence is '{stage_plan.get('confidence')}': verify duration, vendor and rules in the official invite."
        )
    if playbook.get("fallback"):
        unknowns.append(
            "No curated employer playbook matched this company; using the generic role-family playbook."
        )
    if not playbook.get("sources"):
        unknowns.append("No primary-source employer pages were captured for this playbook.")
    unknowns.append(
        "Company facts are limited to the listed sources/playbook; do not add unverified news or personal connections."
    )

    funnel = list(playbook.get("funnel") or [])
    if override_vendor and playbook_stage_vendor:
        funnel = [
            item.replace(playbook_stage_vendor, f"{override_vendor} (email override)")
            for item in funnel
        ]
    sources = list(playbook.get("sources") or [])
    stage_sources = stage_data.get("sources") or []
    for src in stage_sources:
        if src not in sources:
            sources.append(src)

    return {
        "job": {
            "id": job.get("id"),
            "title": role_title,
            "company": company,
            "location": clean_text(job.get("location") or ""),
            "deadline_at": deadline,
        },
        "profile": {
            "name": clean_text(profile.name),
            "email": clean_text(profile.email),
            "city": clean_text(profile.city),
            "university": clean_text(profile.education[0].institution)
            if profile.education
            else "",
        },
        "playbook": playbook,
        "playbook_id": playbook_id,
        "playbook_name": playbook.get("name") or company,
        "playbook_vendor": normalize_vendor(playbook_stage_vendor),
        "playbook_confidence": playbook.get("confidence") or CONFIDENCE_REPORTED,
        "funnel": funnel,
        "sources": sources,
        "stage": stage,
        "stage_key": stage_key,
        "stage_plan": stage_plan,
        "stage_confidence": stage_plan.get("confidence") or CONFIDENCE_REPORTED,
        "role_family": role_family,
        "vendor": effective_vendor,
        "vendor_override": vendor_override,
        "vendor_source": vendor_source,
        "vendor_confidence": vendor_confidence,
        "precedence_note": (
            "Invite email evidence > employer playbook > generic role-family playbook. "
            + (
                f"Email override applied: {effective_vendor}."
                if vendor_source == "email_override"
                else "No invite email override supplied; using employer playbook until the invite arrives."
            )
        ),
        "deadline_iso": deadline,
        "jd_keywords": jd_keywords,
        "supported_keywords": supported_keywords,
        "requirement_keywords": requirement_keywords,
        "stories": stories,
        "projects": projects,
        "gap_bridges": gap_bridges,
        "questions": questions,
        "drills": drills,
        "resources": resources,
        "priority_actions": priority_actions,
        "unknowns": unknowns,
        "integrity_note": INTEGRITY_NOTE,
        "generated_at": "",
    }


def generate_prep_pack(
    job_id: int,
    cfg: RuntimeConfig,
    store: JobStore,
    *,
    stage: str = "oa",
    vendor_override: str | None = None,
    deadline_iso: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Generate and persist a stage-specific Markdown prep pack for a job.

    Writes ``artifacts/job_<job_id>/prep_pack_<stage>.md`` using
    ``templates/prep_pack.md.j2`` (resolved via :func:`resolve_templates_dir`),
    persists a ``documents`` row with ``kind='prep_pack'``, and returns
    ``(path, summary_dict)``.
    """

    job = store.get_job(job_id)
    if job is None:
        raise ValueError(f"Job {job_id} not found")
    profile = cfg.load_profile()

    evaluation: dict[str, Any] = {}
    eval_row = store.get_latest_evaluation(job_id)
    if eval_row:
        evaluation = _normalize_evaluation(eval_row)

    context = _sanitize_prep_context(
        _build_context(
            job,
            profile,
            evaluation,
            stage=stage,
            vendor_override=vendor_override,
            deadline_iso=deadline_iso,
        )
    )

    stage_slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(stage or "oa")).strip("_") or "oa"
    env = Environment(
        loader=FileSystemLoader(str(resolve_templates_dir())),
        autoescape=False,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["md"] = _sanitize_md_text
    env.filters["safe_url"] = _sanitize_md_url
    context["generated_at"] = ""
    template = env.get_template("prep_pack.md.j2")
    markdown = template.render(**context)
    if not markdown.endswith("\n"):
        markdown += "\n"

    out_dir = Path(cfg.artifacts_dir) / f"job_{job_id}"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"prep_pack_{stage_slug}.md"
    data = markdown.encode("utf-8")
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()

    app = store.get_application_for_job(job_id)
    application_id = int(app["id"]) if app else None
    summary_core: dict[str, Any] = {
        "job_id": job_id,
        "stage": stage,
        "stage_key": context["stage_key"],
        "company": context["job"]["company"],
        "role_title": context["job"]["title"],
        "role_family": context["role_family"],
        "playbook_id": context["playbook_id"],
        "playbook_vendor": context["playbook_vendor"],
        "vendor": context["vendor"],
        "vendor_override": context.get("vendor_override"),
        "vendor_source": context["vendor_source"],
        "vendor_confidence": context["vendor_confidence"],
        "confidence": context["vendor_confidence"],
        "stage_confidence": context["stage_confidence"],
        "deadline_iso": context["deadline_iso"],
        "matched_keywords": context["supported_keywords"],
        "requirement_keywords": context["requirement_keywords"],
        "story_ids": [s["id"] for s in context["stories"]],
        "stories_count": len(context["stories"]),
        "projects_count": len(context["projects"]),
        "drills_count": len(context["drills"]),
        "questions_count": len(context["questions"]),
        "gap_bridges_count": len(context["gap_bridges"]),
        "gap_keywords": [g["requirement"] for g in context["gap_bridges"]],
        "integrity_note": INTEGRITY_NOTE,
        "content_hash": digest,
        "file_path": str(path),
        "path": str(path),
    }
    doc_id = store.insert_document(
        job_id=job_id,
        kind="prep_pack",
        content_hash=digest,
        file_path=str(path),
        template_name="prep_pack",
        application_id=application_id,
        qa_passed=True,
        qa_report={"stage": stage, "summary": summary_core},
    )
    summary = {**summary_core, "document_id": doc_id, "application_id": application_id}
    store.log_event(
        "prep_pack.generated",
        job_id=job_id,
        application_id=application_id,
        actor="system",
        payload={
            "stage": stage,
            "stage_key": context["stage_key"],
            "playbook_id": context["playbook_id"],
            "vendor": context["vendor"],
            "vendor_source": context["vendor_source"],
            "document_id": doc_id,
            "path": str(path),
            "drills_count": len(context["drills"]),
            "gap_bridges_count": len(context["gap_bridges"]),
        },
    )
    return path, summary


__all__ = [
    "AU_EMPLOYER_PLAYBOOKS",
    "AU_EMPLOYER_ASSESSMENT_PLAYBOOK",
    "EMPLOYER_ASSESSMENT_PLAYBOOKS",
    "EMPLOYER_PLAYBOOKS",
    "PLAYBOOKS",
    "PLATFORMS",
    "VENDOR_PLAYBOOKS",
    "CONFIDENCE_CONFIRMED",
    "CONFIDENCE_DESCRIBED",
    "CONFIDENCE_REPORTED",
    "INTEGRITY_NOTE",
    "detect_role_family",
    "generate_prep_pack",
    "infer_vendor_from_text",
    "lookup_employer_playbook",
    "normalize_vendor",
]
