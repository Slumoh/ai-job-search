"""Shared Pydantic v2 domain models, enums, and contracts for the jobsearch pipeline."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PipelineState(StrEnum):
    NEW = "new"
    T0_REJECTED = "t0_rejected"
    T1_PENDING = "t1_pending"
    T1_SCORING = "t1_scoring"
    T1_REJECTED = "t1_rejected"
    T2_PENDING = "t2_pending"
    T2_SCORING = "t2_scoring"
    T2_SKIPPED = "t2_skipped"
    VERIFY_FIRST = "verify_first"
    TAILOR_PENDING = "tailor_pending"
    TAILORING = "tailoring"
    RENDER_PENDING = "render_pending"
    QA_FAILED = "qa_failed"
    DRAFT_READY = "draft_ready"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    OUTCOME_UNKNOWN = "outcome_unknown"
    NEEDS_USER = "needs_user"
    SKIPPED = "skipped"
    EXPIRED = "expired"
    ERROR = "error"


class AutonomyMode(StrEnum):
    DRAFT_ONLY = "draft_only"
    APPROVAL_REQUIRED = "approval_required"
    AUTO_APPLY_SAFE_TIER = "auto_apply_safe_tier"


class SubmissionTier(StrEnum):
    TIER1_EMAIL = "tier1_email"
    TIER2_ATS_PREFILL = "tier2_ats_prefill"
    TIER3_HUMAN_PACK = "tier3_human_pack"


class LegitimacyTier(StrEnum):
    VERIFIED = "verified"
    LIKELY_LEGIT = "likely_legit"
    CAUTION = "caution"
    SUSPICIOUS = "suspicious"
    SCAM_BLOCKED = "scam_blocked"


class RoleLane(StrEnum):
    GATEWAY_DATA_COMMERCIAL = "gateway_data_commercial"
    REMOTE_DATA_OPS_BI = "remote_data_ops_bi"
    AI_EVAL_GIG = "ai_eval_gig"
    REMOTE_DATA_ENTRY = "remote_data_entry"
    STUDENT_INTERN_GRAD = "student_intern_grad"
    UNCLASSIFIED = "unclassified"


class RemoteMode(StrEnum):
    REMOTE = "remote"
    HYBRID = "hybrid"
    ONSITE = "onsite"
    UNKNOWN = "unknown"


class SourceTier(StrEnum):
    FAST = "fast"
    SLOW = "slow"
    EMAIL = "email"
    RSS = "rss"


class ApplicationStatus(StrEnum):
    DRAFT = "draft"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    QUEUED = "queued"
    PREFILLED = "prefilled"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    OUTCOME_UNKNOWN = "outcome_unknown"
    NEEDS_USER = "needs_user"
    SKIPPED = "skipped"
    FAILED = "failed"
    INTERVIEW = "interview"
    OFFER = "offer"
    REJECTED = "rejected"
    NO_RESPONSE = "no_response"
    WITHDRAWN = "withdrawn"


class RawJob(BaseModel):
    """Normalized record emitted by any ingestion adapter before canonical clustering."""

    model_config = ConfigDict(extra="ignore")

    source_id: str
    source_kind: str
    external_id: str
    url: str
    apply_url: str | None = None
    title: str
    company: str
    location: str = ""
    remote_mode: RemoteMode = RemoteMode.UNKNOWN
    employment_type: str | None = None
    seniority: str | None = None
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str | None = None
    salary_period: str | None = None  # hourly | daily | monthly | yearly
    posted_at: datetime | None = None
    deadline_at: datetime | None = None
    description_html: str | None = None
    description_text: str = ""
    skills: list[str] = Field(default_factory=list)
    language: str = "en"
    ats_vendor: str | None = None
    ats_slug: str | None = None
    ats_job_id: str | None = None
    is_direct_employer: bool = True
    applicant_count: int | None = None
    raw_payload: dict[str, Any] = Field(default_factory=dict)


class IntegrityScanResult(BaseModel):
    """Deterministic prompt-injection & hidden-content scan on untrusted job descriptions."""

    flagged: bool = False
    severity: str = "none"  # none | low | medium | high | critical
    flags: list[str] = Field(default_factory=list)
    sanitized_text: str = ""


class Tier0Result(BaseModel):
    """Zero-token deterministic policy, scam, ghost, and role-lane classification result."""

    passed: bool
    reject_reasons: list[str] = Field(default_factory=list)
    warning_flags: list[str] = Field(default_factory=list)
    scam_risk: int = Field(default=0, ge=0, le=100)
    ghost_risk: int = Field(default=0, ge=0, le=100)
    freshness_score: int = Field(default=50, ge=0, le=100)
    priority_band: str = "P2"  # P0 (<6h) | P1 (<24h) | P2 (<72h) | P3 (older)
    role_lane: RoleLane = RoleLane.UNCLASSIFIED
    submission_tier: SubmissionTier = SubmissionTier.TIER3_HUMAN_PACK
    integrity: IntegrityScanResult = Field(default_factory=IntegrityScanResult)
    legitimacy_tier: LegitimacyTier = LegitimacyTier.LIKELY_LEGIT


class Tier1EvalSubmission(BaseModel):
    """Structured output submitted by the isolated Tier 1 evaluation agent (no total score)."""

    job_id: int
    technical_fit: int = Field(ge=0, le=100)
    experience_fit: int = Field(ge=0, le=100)
    behavioral_fit: int = Field(ge=0, le=100)
    career_gateway_value: int = Field(ge=0, le=100)
    remote_flex_value: int = Field(ge=0, le=100)
    pay_effort_value: int = Field(ge=0, le=100)
    scam_risk_llm: int = Field(ge=0, le=100)
    ghost_risk_llm: int = Field(ge=0, le=100)
    confidence: float = Field(ge=0.0, le=1.0)
    role_lane: RoleLane
    location_pass: bool = True
    work_rights_pass: bool = True
    summary_one_liner: str = Field(max_length=240)
    strengths: list[str] = Field(default_factory=list, max_length=6)
    gaps: list[str] = Field(default_factory=list, max_length=6)
    evidence_quotes: list[str] = Field(default_factory=list, max_length=6)
    scam_or_ghost_signals: list[str] = Field(default_factory=list, max_length=8)


class Tier2EvalSubmission(Tier1EvalSubmission):
    """Deep evaluation output adding career-ops Block G legitimacy & tailoring plan hints."""

    description_specificity: int = Field(ge=0, le=100)
    company_hiring_health: int = Field(ge=0, le=100)
    required_keywords: list[str] = Field(default_factory=list, max_length=20)
    preferred_keywords: list[str] = Field(default_factory=list, max_length=20)
    supported_keywords: list[str] = Field(default_factory=list, max_length=25)
    honest_gaps: list[str] = Field(default_factory=list, max_length=10)
    recommended_projects: list[str] = Field(default_factory=list, max_length=4)
    company_specific_hook: str = Field(default="", max_length=400)
    hiring_manager_outreach_angle: str = Field(default="", max_length=400)
    block_g_notes: list[str] = Field(default_factory=list, max_length=10)


class ComputedScoreResult(BaseModel):
    """Deterministic Python-computed score & routing decision (never LLM-computed)."""

    fit_score: float = Field(ge=0.0, le=100.0)
    worth_it_score: float = Field(ge=0.0, le=100.0)
    scam_risk: int = Field(ge=0, le=100)
    ghost_risk: int = Field(ge=0, le=100)
    freshness_score: int = Field(ge=0, le=100)
    legitimacy_tier: LegitimacyTier
    verdict: str  # apply_now | shortlist | verify_first | skip | scam_blocked
    next_state: PipelineState
    reasons: list[str] = Field(default_factory=list)


class EvidenceItem(BaseModel):
    """Atomic, verifiable fact in the candidate's master evidence ledger."""

    id: str
    category: str  # experience | project | education | skill | award | cert | coursework
    text: str
    tags: list[str] = Field(default_factory=list)
    metrics: list[str] = Field(default_factory=list)
    source: str = ""


class CandidateExperience(BaseModel):
    id: str
    company: str
    role: str
    location: str = ""
    start_date: str
    end_date: str = "Present"
    context: str = ""
    bullets: list[EvidenceItem] = Field(default_factory=list)


class CandidateProject(BaseModel):
    id: str
    name: str
    url: str = ""
    tech: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    summary: str
    bullets: list[EvidenceItem] = Field(default_factory=list)


class CandidateEducation(BaseModel):
    id: str
    degree: str
    institution: str
    location: str = ""
    start_date: str = ""
    expected_graduation: str = ""
    wam_or_gpa: str = ""
    relevant_coursework: list[str] = Field(default_factory=list)
    honors: list[str] = Field(default_factory=list)


class ScreeningAnswerBank(BaseModel):
    work_authorization_au: str = "Australian Citizen / Permanent Resident (full work rights)"
    requires_sponsorship: bool = False
    availability_hours_per_week: str = "15-24 hours/week during semester; full-time during breaks"
    notice_period: str = "Immediate / 1-2 weeks"
    expected_hourly_aud: int = 32
    expected_salary_aud_fte: int = 68000
    expected_hourly_usd_remote: int = 25
    willing_to_relocate: bool = False
    commute_cities: list[str] = Field(default_factory=lambda: ["Sydney", "Remote"])
    custom_answers: dict[str, str] = Field(default_factory=dict)


class CandidateProfile(BaseModel):
    """Single source of truth for candidate facts, evidence IDs, constraints, and answer bank."""

    model_config = ConfigDict(extra="allow")

    name: str
    email: str
    phone: str
    city: str
    state: str = ""
    country: str = "Australia"
    timezone: str = "Australia/Sydney"
    linkedin_url: str = ""
    github_url: str = ""
    portfolio_url: str = ""
    headline: str = ""
    work_rights: str = "au_citizen_pr"  # au_citizen_pr | student_visa | temp_visa | other
    degree_stage: str = "undergrad"  # undergrad | penultimate | final_year | graduate
    max_cv_pages: int = Field(default=1, ge=1, le=2)
    page_format: str = "A4"  # A4 | Letter
    summary_variants: dict[str, str] = Field(default_factory=dict)
    education: list[CandidateEducation] = Field(default_factory=list)
    experience: list[CandidateExperience] = Field(default_factory=list)
    projects: list[CandidateProject] = Field(default_factory=list)
    skills: dict[str, list[str]] = Field(default_factory=dict)
    certifications: list[dict[str, str]] = Field(default_factory=list)
    awards: list[dict[str, str]] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=lambda: ["English"])
    answer_bank: ScreeningAnswerBank = Field(default_factory=ScreeningAnswerBank)
    deal_breakers: list[str] = Field(default_factory=list)
    excluded_companies: list[str] = Field(default_factory=list)

    def all_evidence_map(self) -> dict[str, EvidenceItem]:
        items: dict[str, EvidenceItem] = {}
        for exp in self.experience:
            for b in exp.bullets:
                items[b.id] = b
        for proj in self.projects:
            for b in proj.bullets:
                items[b.id] = b
        for edu in self.education:
            items[edu.id] = EvidenceItem(
                id=edu.id,
                category="education",
                text=f"{edu.degree} at {edu.institution}",
                tags=edu.relevant_coursework,
            )
        return items

    def has_placeholders(self) -> bool:
        blob = self.model_dump_json()
        return "[YOUR_" in blob or "example@example.com" in blob


class TailoredBullet(BaseModel):
    evidence_id: str
    text: str = Field(min_length=10, max_length=260)


class TailoredExperienceEntry(BaseModel):
    experience_id: str
    bullets: list[TailoredBullet] = Field(min_length=1, max_length=5)


class TailoredProjectEntry(BaseModel):
    project_id: str
    bullets: list[TailoredBullet] = Field(min_length=1, max_length=3)


class TailoredParagraph(BaseModel):
    text: str = Field(min_length=20, max_length=700)
    evidence_ids: list[str] = Field(default_factory=list)


class TailoringPlan(BaseModel):
    """Structured tailoring output submitted by the isolated Tailor agent."""

    job_id: int
    target_title: str
    summary_text: str = Field(min_length=40, max_length=450)
    summary_evidence_ids: list[str] = Field(min_length=1)
    selected_skills: dict[str, list[str]]
    experience: list[TailoredExperienceEntry] = Field(default_factory=list)
    projects: list[TailoredProjectEntry] = Field(default_factory=list)
    cover_letter_salutation: str = "Dear Hiring Team,"
    cover_letter_paragraphs: list[TailoredParagraph] = Field(min_length=2, max_length=4)
    screening_answers: dict[str, str] = Field(default_factory=dict)
    needs_user_questions: list[str] = Field(default_factory=list)
    outreach_note: str = Field(default="", max_length=900)
    template_name: str = "student_ats_1p"

    @field_validator("summary_text")
    @classmethod
    def no_placeholders(cls, v: str) -> str:
        if "[YOUR_" in v or "{{" in v:
            raise ValueError("Unresolved placeholder detected in summary_text")
        return v


class QACheckItem(BaseModel):
    name: str
    passed: bool
    detail: str = ""


class QAReport(BaseModel):
    passed: bool
    cv_pages: int | None = None
    cover_pages: int | None = None
    keyword_coverage_pct: float = 0.0
    matched_keywords: list[str] = Field(default_factory=list)
    honest_missing_keywords: list[str] = Field(default_factory=list)
    checks: list[QACheckItem] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class TuneProposal(BaseModel):
    proposal_id: str | None = None
    target_config: str  # rubric | sources | pipeline
    key_path: str
    current_value: Any = None
    proposed_value: Any = None
    rationale: str
    evidence_summary: str
    sample_size: int = 0
