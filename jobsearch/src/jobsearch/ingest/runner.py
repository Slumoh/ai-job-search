"""Zero-token scan orchestrator: fetch sources, canonicalize, dedupe, Tier 0."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx

from jobsearch.canonical import (
    build_canonical_key,
    extract_ats_identity,
    normalize_text,
)
from jobsearch.dedupe import content_hash, is_fuzzy_duplicate
from jobsearch.ingest.ats_ashby import AshbySource
from jobsearch.ingest.ats_extra import (
    BambooHRSource,
    BreezySource,
    RecruiteeSource,
    TeamtailorSource,
    WorkableSource,
)
from jobsearch.ingest.ats_greenhouse import GreenhouseSource
from jobsearch.ingest.ats_lever import LeverSource
from jobsearch.ingest.ats_workday import WorkdaySource
from jobsearch.ingest.au_research_gov import (
    AuResearchGovSource,
    EaOpportunitiesSource,
    EightyKHoursSource,
    FriCareersSource,
    IWorkForSaSource,
    Micro1Source,
    PredocSource,
)
from jobsearch.ingest.base import (
    BaseSource,
    _env_allow_local,
    circuit_breaker_state,
    strip_html,
)
from jobsearch.ingest.freehire import FreehireSource
from jobsearch.ingest.getro_vc import GetroVcSource
from jobsearch.ingest.imap_alerts import ImapAlertsSource
from jobsearch.ingest.jobspy_source import JobSpySource
from jobsearch.ingest.remote_feeds import (
    ArbeitnowSource,
    HimalayasSource,
    NoDeskSource,
    RemoteOkSource,
    WeWorkRemotelySource,
    WorkingNomadsSource,
)
from jobsearch.models import (
    PipelineState,
    RawJob,
    RemoteMode,
    Tier0Result,
)

logger = logging.getLogger(__name__)

ADAPTERS: dict[str, type[BaseSource]] = {
    "greenhouse": GreenhouseSource,
    "ashby": AshbySource,
    "lever": LeverSource,
    "workday": WorkdaySource,
    "teamtailor": TeamtailorSource,
    "recruitee_xml": RecruiteeSource,
    "recruitee": RecruiteeSource,
    "bamboohr": BambooHRSource,
    "breezy": BreezySource,
    "workable": WorkableSource,
    "getro_vc": GetroVcSource,
    "au_research_gov": AuResearchGovSource,
    "iworkforsa": IWorkForSaSource,
    "ea_opportunities": EaOpportunitiesSource,
    "eightyk_hours": EightyKHoursSource,
    "80000hours": EightyKHoursSource,
    "predoc": PredocSource,
    "fri_careers": FriCareersSource,
    "micro1": Micro1Source,
    "freehire": FreehireSource,
    "himalayas": HimalayasSource,
    "weworkremotely": WeWorkRemotelySource,
    "remoteok": RemoteOkSource,
    "arbeitnow": ArbeitnowSource,
    "working_nomads": WorkingNomadsSource,
    "nosdesk": NoDeskSource,
    "nodesk": NoDeskSource,
    "imap_alerts": ImapAlertsSource,
    "jobspy": JobSpySource,
}

_BOARD_KINDS = (
    "greenhouse",
    "ashby",
    "lever",
    "workday",
    "teamtailor",
    "recruitee_xml",
    "bamboohr",
    "breezy",
    "workable",
    "getro_vc",
)

_REMOTE_FEED_ALIASES = {
    "himalayas": "himalayas",
    "weworkremotely": "weworkremotely",
    "remoteok": "remoteok",
    "remote_ok": "remoteok",
    "arbeitnow": "arbeitnow",
    "working_nomads": "working_nomads",
    "workingnomads": "working_nomads",
    "nodesk": "nodesk",
    "no_desk": "nodesk",
}

_AU_RESEARCH_GOV_ALIASES = {
    "iworkforsa": "iworkforsa",
    "iwork_for_sa": "iworkforsa",
    "ea_opportunities": "ea_opportunities",
    "ea": "ea_opportunities",
    "eightyk_hours": "eightyk_hours",
    "80000_hours": "eightyk_hours",
    "80000hours": "eightyk_hours",
    "80_000_hours": "eightyk_hours",
    "predoc": "predoc",
    "fri_careers": "fri_careers",
    "fri": "fri_careers",
}


@dataclass
class SourceSpec:
    source_id: str
    kind: str
    tier: str
    config: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    rate_limit_rpm: float = 0.0


def _board_identifier(kind: str, board: dict[str, Any]) -> str:
    for key in ("slug", "tenant", "company", "name", "id"):
        val = board.get(key)
        if val is not None and str(val).strip():
            return str(val).strip().lower().replace(" ", "-")
    return "default"


def build_source_specs(sources_cfg: dict[str, Any] | None) -> list[SourceSpec]:
    """Flatten sources.yaml configuration into per-source/board specs."""
    cfg = sources_cfg or {}
    specs: list[SourceSpec] = []
    seen_ids: set[str] = set()

    def add_spec(spec: SourceSpec) -> None:
        if spec.source_id in seen_ids:
            return
        seen_ids.add(spec.source_id)
        specs.append(spec)

    for kind in _BOARD_KINDS:
        section = cfg.get(kind)
        if not isinstance(section, dict):
            continue
        section_enabled = bool(section.get("enabled", True))
        base_config = {
            k: v
            for k, v in section.items()
            if k not in ("boards", "enabled", "tier")
        }
        tier = str(section.get("tier") or ("slow" if kind in ("workday", "teamtailor", "recruitee_xml", "bamboohr", "breezy", "workable", "getro_vc") else "fast"))
        rpm = float(section.get("rate_limit_rpm") or base_config.get("rate_limit_rpm") or 0)
        boards = section.get("boards")
        if isinstance(boards, list) and boards:
            for board in boards:
                if isinstance(board, str):
                    board = {"slug": board}
                if not isinstance(board, dict):
                    continue
                identifier = _board_identifier(kind, board)
                board_cfg = dict(base_config)
                board_cfg.update(board)
                enabled = bool(board.get("enabled", section_enabled))
                add_spec(
                    SourceSpec(
                        source_id=f"{kind}:{identifier}",
                        kind=kind,
                        tier=str(board.get("tier") or tier),
                        config=board_cfg,
                        enabled=enabled,
                        rate_limit_rpm=float(board.get("rate_limit_rpm") or rpm),
                    )
                )
        else:
            has_single = any(
                section.get(k)
                for k in (
                    "slug",
                    "url",
                    "feed_url",
                    "tenant",
                    "company",
                    "boards",
                )
            )
            if has_single or kind in ("greenhouse", "ashby", "lever"):
                add_spec(
                    SourceSpec(
                        source_id=kind,
                        kind=kind,
                        tier=tier,
                        config=base_config,
                        enabled=section_enabled,
                        rate_limit_rpm=rpm,
                    )
                )

    au_research_cfg = cfg.get("au_research_gov")
    if isinstance(au_research_cfg, dict):
        section_enabled = bool(au_research_cfg.get("enabled", True))
        section_tier = str(au_research_cfg.get("tier") or "fast")
        section_rpm = float(au_research_cfg.get("rate_limit_rpm") or 0)
        nested = au_research_cfg.get("sources")
        entries: list[tuple[str, dict[str, Any]]] = []
        if isinstance(nested, dict):
            entries.extend(
                (str(k), v) for k, v in nested.items() if isinstance(v, dict)
            )
        for key, val in au_research_cfg.items():
            if key in (
                "enabled",
                "tier",
                "rate_limit_rpm",
                "sources",
                "rate_limit",
            ):
                continue
            if isinstance(val, dict):
                entries.append((str(key), val))
        shared = {
            k: v
            for k, v in au_research_cfg.items()
            if k not in ("enabled", "tier", "sources")
            and not isinstance(v, dict)
        }
        added_sub = False
        for raw_name, subcfg in entries:
            kind = _AU_RESEARCH_GOV_ALIASES.get(raw_name.strip().lower())
            if not kind:
                continue
            sub_config = dict(shared)
            sub_config.update(subcfg)
            if section_rpm and not sub_config.get("rate_limit_rpm"):
                sub_config["rate_limit_rpm"] = section_rpm
            add_spec(
                SourceSpec(
                    source_id=f"au_research_gov:{kind}",
                    kind=kind,
                    tier=str(subcfg.get("tier") or section_tier),
                    config={
                        k: v
                        for k, v in sub_config.items()
                        if k not in ("enabled", "tier")
                    },
                    enabled=section_enabled and bool(subcfg.get("enabled", True)),
                    rate_limit_rpm=float(
                        subcfg.get("rate_limit_rpm") or section_rpm
                    ),
                )
            )
            added_sub = True
        if not added_sub:
            add_spec(
                SourceSpec(
                    source_id="au_research_gov",
                    kind="au_research_gov",
                    tier=section_tier,
                    config={
                        k: v
                        for k, v in au_research_cfg.items()
                        if k not in ("enabled", "tier", "sources")
                    },
                    enabled=section_enabled,
                    rate_limit_rpm=section_rpm,
                )
            )

    freehire = cfg.get("freehire")
    if isinstance(freehire, dict):
        add_spec(
            SourceSpec(
                source_id="freehire",
                kind="freehire",
                tier=str(freehire.get("tier") or "fast"),
                config={
                    k: v
                    for k, v in freehire.items()
                    if k not in ("enabled", "tier")
                },
                enabled=bool(freehire.get("enabled", True)),
                rate_limit_rpm=float(freehire.get("rate_limit_rpm") or 0),
            )
        )

    remote_feeds = cfg.get("remote_feeds")
    if isinstance(remote_feeds, dict):
        for raw_key, subcfg in remote_feeds.items():
            if not isinstance(subcfg, dict):
                continue
            kind = _REMOTE_FEED_ALIASES.get(str(raw_key).lower())
            if not kind:
                continue
            add_spec(
                SourceSpec(
                    source_id=kind,
                    kind=kind,
                    tier=str(subcfg.get("tier") or "slow"),
                    config={
                        k: v
                        for k, v in subcfg.items()
                        if k not in ("enabled", "tier")
                    },
                    enabled=bool(subcfg.get("enabled", True)),
                    rate_limit_rpm=float(subcfg.get("rate_limit_rpm") or 0),
                )
            )

    # Also accept top-level feed sections for convenience/custom configs.
    for raw_key in _REMOTE_FEED_ALIASES:
        section = cfg.get(raw_key)
        if not isinstance(section, dict):
            continue
        kind = _REMOTE_FEED_ALIASES[raw_key]
        if any(s.source_id == kind for s in specs):
            continue
        add_spec(
            SourceSpec(
                source_id=kind,
                kind=kind,
                tier=str(section.get("tier") or "slow"),
                config={
                    k: v
                    for k, v in section.items()
                    if k not in ("enabled", "tier")
                },
                enabled=bool(section.get("enabled", True)),
                rate_limit_rpm=float(section.get("rate_limit_rpm") or 0),
            )
        )

    imap_cfg = cfg.get("imap_alerts")
    if isinstance(imap_cfg, dict):
        add_spec(
            SourceSpec(
                source_id="imap_alerts",
                kind="imap_alerts",
                tier=str(imap_cfg.get("tier") or "email"),
                config={
                    k: v
                    for k, v in imap_cfg.items()
                    if k not in ("enabled", "tier")
                },
                enabled=bool(imap_cfg.get("enabled", False)),
                rate_limit_rpm=0,
            )
        )

    jobspy_cfg = cfg.get("jobspy")
    if isinstance(jobspy_cfg, dict):
        add_spec(
            SourceSpec(
                source_id="jobspy",
                kind="jobspy",
                tier=str(jobspy_cfg.get("tier") or "slow"),
                config={
                    k: v
                    for k, v in jobspy_cfg.items()
                    if k not in ("enabled", "tier")
                },
                enabled=bool(jobspy_cfg.get("enabled", False)),
                rate_limit_rpm=float(jobspy_cfg.get("rate_limit_rpm") or 0),
            )
        )

    micro1_cfg = cfg.get("micro1")
    if isinstance(micro1_cfg, dict):
        add_spec(
            SourceSpec(
                source_id="micro1",
                kind="micro1",
                tier=str(micro1_cfg.get("tier") or "slow"),
                config={
                    k: v
                    for k, v in micro1_cfg.items()
                    if k not in ("enabled", "tier")
                },
                enabled=bool(micro1_cfg.get("enabled", False)),
                rate_limit_rpm=float(micro1_cfg.get("rate_limit_rpm") or 0),
            )
        )

    return specs


def _enum_value(value: Any) -> str:
    if hasattr(value, "value"):
        return str(value.value)
    return str(value)


def _dt_to_iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    from jobsearch.ingest.base import to_iso

    return to_iso(value)


class _JobRecordView(dict):
    """Dict job record that also supports attribute access for evaluators."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _resolve_t0_evaluator(t0_evaluator: Any) -> Any:
    if t0_evaluator is not None:
        return t0_evaluator
    try:
        from jobsearch.policy.t0 import evaluate_tier0  # type: ignore

        return evaluate_tier0
    except Exception as exc:
        logger.error(
            "failed to import Tier 0 evaluator: %s: %s", type(exc).__name__, exc
        )
        return None


def _invoke_t0_evaluator(
    evaluator: Any,
    *,
    raw: RawJob,
    job_record: dict[str, Any],
    cfg: Any,
    store: Any,
) -> Tier0Result | None:
    if evaluator is None:
        return None
    profile_loaded: list[Any] = []

    def _profile() -> Any:
        if not profile_loaded:
            try:
                profile_loaded.append(cfg.load_profile())
            except Exception:
                profile_loaded.append(None)
        return profile_loaded[0]

    try:
        sig = inspect.signature(evaluator)
    except (TypeError, ValueError):
        sig = None

    if sig is None:
        result = evaluator(job_record)
    else:
        params = [
            p
            for p in sig.parameters.values()
            if p.kind
            not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        ]
        var_pos = any(
            p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()
        )
        var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if not params and not var_pos and not var_kw:
            result = evaluator()
        else:
            pos_args: list[Any] = []
            kwargs: dict[str, Any] = {}
            for p in params:
                name = p.name.lower()
                ann = p.annotation
                ann_name = (
                    ann.__name__
                    if hasattr(ann, "__name__")
                    else str(ann).rsplit(".", 1)[-1]
                )
                if name in ("raw", "raw_job", "rawjob") or ann_name == "RawJob":
                    val: Any = raw
                elif name in ("job", "job_record", "record", "item") or ann_name in (
                    "dict",
                    "JobRecord",
                ):
                    val = job_record
                elif name in (
                    "profile",
                    "candidate",
                    "candidate_profile",
                ) or ann_name == "CandidateProfile":
                    val = _profile()
                elif name in ("cfg", "config", "runtime_config") or ann_name == "RuntimeConfig":
                    val = cfg
                elif name in ("store", "job_store") or ann_name == "JobStore":
                    val = store
                elif name in ("description", "description_text", "text"):
                    val = job_record.get("description_md") or raw.description_text
                elif p.default is not inspect.Parameter.empty:
                    continue
                elif not pos_args:
                    val = job_record
                else:
                    continue
                if p.kind == inspect.Parameter.KEYWORD_ONLY:
                    kwargs[p.name] = val
                else:
                    pos_args.append(val)
            if var_pos and not pos_args and not kwargs:
                pos_args = [job_record]
            result = evaluator(*pos_args, **kwargs)

    if result is None:
        return None
    if isinstance(result, Tier0Result):
        return result
    if isinstance(result, dict):
        return Tier0Result.model_validate(result)
    if hasattr(result, "model_dump"):
        return Tier0Result.model_validate(result.model_dump())
    if hasattr(result, "passed"):
        return Tier0Result.model_validate(
            {k: getattr(result, k) for k in Tier0Result.model_fields if hasattr(result, k)}
        )
    return None


def _mark_t0_error(store: Any, job_id: int, error: str) -> None:
    """Fail closed: record a Tier 0 evaluation failure without letting the job through."""
    flags = {"passed": False, "error": error}
    try:
        store.update_job_fields(
            job_id,
            pipeline_state=PipelineState.ERROR.value,
            t0_flags_json=json.dumps(flags, ensure_ascii=False, sort_keys=True),
        )
    except Exception as exc:
        logger.error("failed to mark job %s as Tier 0 error: %s", job_id, exc)


def _apply_t0_fields(store: Any, job_id: int, result: Tier0Result) -> bool:
    flags = {
        "passed": bool(result.passed),
        "reject_reasons": list(result.reject_reasons),
        "warning_flags": list(result.warning_flags),
        "legitimacy_tier": _enum_value(result.legitimacy_tier),
        "integrity_flags": list(result.integrity.flags),
        "integrity_severity": result.integrity.severity,
    }
    fields = {
        "pipeline_state": (
            PipelineState.T1_PENDING.value
            if result.passed
            else PipelineState.T0_REJECTED.value
        ),
        "role_lane": _enum_value(result.role_lane),
        "submission_tier": _enum_value(result.submission_tier),
        "priority_band": str(result.priority_band),
        "t0_flags_json": json.dumps(flags, ensure_ascii=False, sort_keys=True),
        "scam_risk": int(result.scam_risk),
        "ghost_risk": int(result.ghost_risk),
        "freshness_score": int(result.freshness_score),
        "legitimacy_tier": _enum_value(result.legitimacy_tier),
        "integrity_flagged": 1 if result.integrity.flagged else 0,
    }
    store.update_job_fields(job_id, **fields)
    return bool(result.passed)


def _parse_raw_job(raw: RawJob) -> dict[str, Any]:
    vendor = (raw.ats_vendor or "").strip().lower() or None
    slug = raw.ats_slug
    job_id = raw.ats_job_id
    if not (vendor and slug and job_id):
        for candidate in (raw.apply_url, raw.url):
            if not candidate:
                continue
            v, s, j = extract_ats_identity(candidate)
            if v and not vendor:
                vendor = v
            if s and not slug:
                slug = s
            if j and not job_id:
                job_id = j
            if vendor and slug and job_id:
                break
    raw_for_key = raw.model_copy(
        update={"ats_vendor": vendor, "ats_slug": slug, "ats_job_id": job_id}
    )
    canonical_key, canonical_url = build_canonical_key(raw_for_key)
    description_text = raw.description_text or (
        strip_html(raw.description_html) if raw.description_html else ""
    )
    description_hash = content_hash(raw.title, raw.company, description_text)
    company_norm = normalize_text(raw.company) or str(raw.company or "").strip().lower()
    title_norm = normalize_text(raw.title) or str(raw.title or "").strip().lower()
    external_key = str(raw.external_id or "").strip() or hashlib.sha256(
        (canonical_url or raw.url or raw.title).encode("utf-8")
    ).hexdigest()[:20]
    return {
        "canonical_key": canonical_key,
        "canonical_url": canonical_url or raw.url,
        "apply_url": raw.apply_url or canonical_url or raw.url,
        "company": raw.company,
        "company_norm": company_norm,
        "title": raw.title,
        "title_norm": title_norm,
        "location": raw.location or "",
        "remote_mode": _enum_value(raw.remote_mode or RemoteMode.UNKNOWN),
        "employment_type": raw.employment_type,
        "seniority": raw.seniority,
        "salary_min": raw.salary_min,
        "salary_max": raw.salary_max,
        "salary_currency": raw.salary_currency,
        "salary_period": raw.salary_period,
        "posted_at": _dt_to_iso(raw.posted_at),
        "deadline_at": _dt_to_iso(raw.deadline_at),
        "description_md": description_text,
        "description_hash": description_hash,
        "language": raw.language or "en",
        "ats_vendor": vendor,
        "ats_slug": slug,
        "ats_job_id": str(job_id) if job_id is not None else None,
        "is_direct_employer": bool(raw.is_direct_employer),
        "applicant_count": raw.applicant_count,
        "external_key": external_key,
        "source_job_id": str(raw.external_id or external_key),
        "raw_url": raw.url or canonical_url,
    }


def _locations_compatible(loc_a: str | None, loc_b: str | None) -> bool:
    """Return True if locations match or share meaningful city/region tokens (so Sydney vs Sydney, NSW matches while Sydney vs London does not)."""
    import re

    a_tokens = {t for t in re.findall(r"[a-z0-9]+", (loc_a or "").lower()) if len(t) >= 2}
    b_tokens = {t for t in re.findall(r"[a-z0-9]+", (loc_b or "").lower()) if len(t) >= 2}
    if not a_tokens or not b_tokens:
        return True
    # Ignore pure country-level tokens when comparing two multi-token regional locations
    generic = {"remote", "hybrid", "onsite", "on", "site", "the", "and"}
    a_core = a_tokens - generic
    b_core = b_tokens - generic
    if not a_core or not b_core:
        return True
    return bool(a_core & b_core)


def _find_fuzzy_existing(
    store: Any, parsed: dict[str, Any], repost_window_days: int
) -> dict[str, Any] | None:
    """Find a recent fuzzy duplicate when exact-key/repost handling won't merge it."""
    try:
        from datetime import timedelta

        from jobsearch.db.store import utcnow

        cutoff = (
            utcnow() - timedelta(days=repost_window_days)
        ).replace(microsecond=0).isoformat()
        with store.read_conn() as conn:
            exact = conn.execute(
                "SELECT id FROM jobs WHERE canonical_key = ?",
                (parsed["canonical_key"],),
            ).fetchone()
            if exact:
                return None
            loc_norm = " ".join((parsed.get("location") or "").lower().split())
            exact_repost = conn.execute(
                """
                SELECT id FROM jobs
                WHERE company_norm = ? AND title_norm = ?
                  AND LOWER(TRIM(location)) = ? AND first_seen_at >= ?
                LIMIT 1
                """,
                (parsed["company_norm"], parsed["title_norm"], loc_norm, cutoff),
            ).fetchone()
            if exact_repost:
                return None
            rows = conn.execute(
                """
                SELECT id, canonical_key, canonical_url, company, title, location
                FROM jobs
                WHERE first_seen_at >= ?
                ORDER BY first_seen_at DESC
                LIMIT 500
                """,
                (cutoff,),
            ).fetchall()
        for row in rows:
            if not _locations_compatible(row["location"], parsed.get("location")):
                continue
            if is_fuzzy_duplicate(
                row["company"], row["title"], parsed["company"], parsed["title"]
            ):
                return dict(row)
    except Exception:
        return None
    return None


def _dry_run_counts(store: Any, parsed: dict[str, Any], repost_window_days: int) -> tuple[bool, bool]:
    try:
        from datetime import timedelta

        from jobsearch.db.store import utcnow

        with store.read_conn() as conn:
            existing = conn.execute(
                "SELECT id FROM jobs WHERE canonical_key = ?",
                (parsed["canonical_key"],),
            ).fetchone()
            if existing:
                return False, False
            cutoff = (
                utcnow() - timedelta(days=repost_window_days)
            ).replace(microsecond=0).isoformat()
            loc_norm = " ".join((parsed.get("location") or "").lower().split())
            repost = conn.execute(
                """
                SELECT id FROM jobs
                WHERE company_norm = ? AND title_norm = ?
                  AND LOWER(TRIM(location)) = ? AND first_seen_at >= ?
                LIMIT 1
                """,
                (parsed["company_norm"], parsed["title_norm"], loc_norm, cutoff),
            ).fetchone()
            if repost:
                return False, True
        return True, False
    except Exception:
        return True, False


def _matches_sources(spec: SourceSpec, filters: list[str] | None) -> bool:
    if not filters:
        return True
    wanted: set[str] = set()
    for raw in filters:
        for part in str(raw).split(","):
            low = part.strip().lower()
            if low:
                wanted.add(low)
    if not wanted:
        return True
    sid = spec.source_id.lower()
    kind = spec.kind.lower()
    prefix = sid.split(":", 1)[0]
    suffix = sid.split(":", 1)[1] if ":" in sid else ""
    return (
        sid in wanted
        or kind in wanted
        or prefix in wanted
        or (bool(suffix) and suffix in wanted)
    )


def _raw_job_from_job_row(row: dict[str, Any]) -> RawJob:
    """Rebuild a minimal RawJob from a persisted jobs row for T0 recovery."""
    try:
        remote_mode = RemoteMode(str(row.get("remote_mode") or "unknown"))
    except ValueError:
        remote_mode = RemoteMode.UNKNOWN
    first_seen_at = row.get("first_seen_at")
    return RawJob(
        source_id=str(row.get("primary_source_id") or "recovery"),
        source_kind="recovery",
        external_id=str(row.get("id") or row.get("canonical_key") or "recovered"),
        url=str(row.get("canonical_url") or row.get("apply_url") or ""),
        apply_url=row.get("apply_url"),
        title=str(row.get("title") or ""),
        company=str(row.get("company") or ""),
        location=str(row.get("location") or ""),
        remote_mode=remote_mode,
        employment_type=row.get("employment_type"),
        seniority=row.get("seniority"),
        salary_min=row.get("salary_min"),
        salary_max=row.get("salary_max"),
        salary_currency=row.get("salary_currency"),
        salary_period=row.get("salary_period"),
        posted_at=row.get("posted_at"),
        deadline_at=row.get("deadline_at"),
        description_text=str(row.get("description_md") or ""),
        language=str(row.get("language") or "en"),
        ats_vendor=row.get("ats_vendor"),
        ats_slug=row.get("ats_slug"),
        ats_job_id=row.get("ats_job_id"),
        is_direct_employer=bool(row.get("is_direct_employer", True)),
        applicant_count=row.get("applicant_count"),
        raw_payload={"first_seen_at": first_seen_at} if first_seen_at else {},
    )


def _recover_stranded_new_jobs(
    cfg: Any,
    store: Any,
    evaluator: Any,
) -> tuple[int, int]:
    """Evaluate ``pipeline_state='new'`` jobs missing T0 flags (stranded by a prior failure)."""
    try:
        with store.read_conn() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE pipeline_state = ?
                      AND (t0_flags_json IS NULL OR TRIM(t0_flags_json) IN ('', '{}'))
                    ORDER BY id ASC
                    """,
                    (PipelineState.NEW.value,),
                ).fetchall()
            ]
    except Exception as exc:
        logger.warning("failed to query stranded new jobs for T0 recovery: %s", exc)
        return 0, 0
    if not rows:
        return 0, 0

    recovered = 0
    job_errors = 0
    batch_ctx = (
        store.batch_connection()
        if hasattr(store, "batch_connection")
        else nullcontext()
    )
    with batch_ctx:
        for row in rows:
            job_id = int(row["id"])
            try:
                raw = _raw_job_from_job_row(row)
                job_record = _JobRecordView(row)
                job_record.setdefault("description", row.get("description_md") or "")
                job_record.setdefault(
                    "description_text", row.get("description_md") or ""
                )
                job_record.setdefault("description_html", "")
                job_record.setdefault("raw_url", row.get("canonical_url") or "")
                job_record.setdefault("url", row.get("canonical_url") or "")
                t0_result: Tier0Result | None = None
                t0_error: str | None = None
                if evaluator is None:
                    t0_error = "t0_evaluator_unavailable"
                else:
                    try:
                        t0_result = _invoke_t0_evaluator(
                            evaluator,
                            raw=raw,
                            job_record=job_record,
                            cfg=cfg,
                            store=store,
                        )
                        if t0_result is None:
                            t0_error = "t0_evaluator_returned_none"
                    except Exception as exc:
                        logger.error(
                            "t0 recovery evaluator failed for job %s: %s",
                            job_id,
                            exc,
                        )
                        t0_error = f"{type(exc).__name__}: {exc}"
                if t0_result is None:
                    job_errors += 1
                    fail_reason = t0_error or "t0_evaluation_failed"
                    logger.error(
                        "Tier 0 recovery failed for job %s (%s); marking error "
                        "(fail closed)",
                        job_id,
                        fail_reason,
                    )
                    _mark_t0_error(store, job_id, fail_reason)
                else:
                    _apply_t0_fields(store, job_id, t0_result)
                    recovered += 1
            except Exception as exc:
                job_errors += 1
                logger.warning(
                    "Tier 0 recovery failed for job %s: %s: %s",
                    job_id,
                    type(exc).__name__,
                    exc,
                )
    return recovered, job_errors


def run_scan(
    cfg: Any,
    store: Any,
    *,
    tier: str | None = None,
    sources: list[str] | None = None,
    dry_run: bool = False,
    t0_evaluator: Any = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Run a zero-token ingestion scan across configured sources.

    Fetches each enabled source respecting circuit breaker state, canonicalizes
    and deduplicates jobs into the store, runs deterministic Tier 0 evaluation
    on new jobs, and records source runs/health. Produces no stdout output.
    """
    started_monotonic = time.monotonic()
    sources_cfg = dict(getattr(cfg, "sources", {}) or {})
    defaults = dict(sources_cfg.get("defaults") or {})
    specs = build_source_specs(sources_cfg)
    repost_window_days = int(defaults.get("repost_window_days") or 90)
    failure_threshold = int(defaults.get("circuit_failure_threshold") or 5)
    cooldown_minutes = int(defaults.get("circuit_cooldown_minutes") or 60)
    allow_local = bool(client is not None or _env_allow_local())

    source_results: dict[str, Any] = {}
    summary: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "tier": tier,
        "paused": False,
        "source_results": source_results,
        "sources": source_results,
        "sources_run": 0,
        "sources_ok": 0,
        "sources_failed": 0,
        "sources_skipped": 0,
        "skipped_circuit_open": 0,
        "fetched": 0,
        "total_fetched": 0,
        "new": 0,
        "new_jobs": 0,
        "total_new": 0,
        "reposts": 0,
        "repost_count": 0,
        "rejected_t0": 0,
        "job_errors": 0,
        "t0_recovered": 0,
        "errors": [],
        "duration_ms": 0,
    }

    try:
        if store.is_paused():
            summary["paused"] = True
            summary["duration_ms"] = int((time.monotonic() - started_monotonic) * 1000)
            return summary
    except Exception:
        pass

    # Register configured sources (including disabled entries) for observability.
    if not dry_run:
        for spec in specs:
            try:
                store.upsert_source(
                    spec.source_id,
                    kind=spec.kind,
                    tier=spec.tier,
                    enabled=bool(spec.enabled),
                    config=spec.config,
                    rate_limit={"rpm": spec.rate_limit_rpm},
                )
            except Exception as exc:
                logger.warning("failed to register source %s: %s", spec.source_id, exc)

    evaluator = _resolve_t0_evaluator(t0_evaluator)
    errors: list[dict[str, str]] = []
    tier_filter = str(tier).strip().lower() if tier is not None else ""
    if tier_filter in ("", "all", "*"):
        tier_filter = ""

    for spec in specs:
        if not spec.enabled:
            continue
        if tier_filter and spec.tier.lower() != tier_filter:
            continue
        if not _matches_sources(spec, sources):
            continue
        if spec.kind not in ADAPTERS:
            logger.warning("unknown source kind %r for %s", spec.kind, spec.source_id)
            continue

        summary["sources_run"] += 1
        started_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        started = time.monotonic()

        if not dry_run:
            is_open, open_reason = circuit_breaker_state(store, spec.source_id)
            if is_open:
                summary["sources_skipped"] += 1
                summary["skipped_circuit_open"] += 1
                summary["source_results"][spec.source_id] = {
                    "status": "skipped_circuit_open",
                    "reason": open_reason,
                    "fetched": 0,
                    "new": 0,
                    "reposts": 0,
                    "rejected_t0": 0,
                }
                logger.info("source %s skipped: %s", spec.source_id, open_reason)
                continue

        adapter: BaseSource | None = None
        source_result: dict[str, Any] = {
            "status": "ok",
            "fetched": 0,
            "new": 0,
            "reposts": 0,
            "rejected_t0": 0,
            "http_429_count": 0,
            "latency_ms": 0,
            "error": None,
        }
        source_fetched = 0
        source_new = 0
        source_reposts = 0
        source_rejected = 0
        source_job_errors = 0
        source_429 = 0
        try:
            adapter_cls = ADAPTERS[spec.kind]
            adapter_cfg = dict(spec.config)
            if spec.rate_limit_rpm and not adapter_cfg.get("rate_limit_rpm"):
                adapter_cfg["rate_limit_rpm"] = spec.rate_limit_rpm
            adapter = adapter_cls(
                source_id=spec.source_id,
                config=adapter_cfg,
                client=client,
                store=store,
                defaults=defaults,
                allow_local=allow_local,
            )
            raw_jobs = adapter.fetch()
            if not isinstance(raw_jobs, list):
                raw_jobs = list(raw_jobs or [])
            source_fetched = len(raw_jobs)
            source_429 = adapter.http_429_count

            batch_ctx = (
                store.batch_connection()
                if hasattr(store, "batch_connection")
                else nullcontext()
            )
            with batch_ctx:
                for raw in raw_jobs:
                    if not isinstance(raw, RawJob):
                        continue
                    try:
                        parsed = _parse_raw_job(raw)
                        if dry_run:
                            is_new, is_repost = _dry_run_counts(
                                store, parsed, repost_window_days
                            )
                            if is_new:
                                source_new += 1
                            elif is_repost:
                                source_reposts += 1
                            continue

                        fuzzy_match = _find_fuzzy_existing(
                            store, parsed, repost_window_days
                        )
                        prior_sighting = False
                        if fuzzy_match:
                            parsed["canonical_key"] = fuzzy_match["canonical_key"]
                            if fuzzy_match.get("canonical_url"):
                                parsed["canonical_url"] = fuzzy_match["canonical_url"]
                            try:
                                with store.read_conn() as conn:
                                    prior_sighting = (
                                        conn.execute(
                                            "SELECT id FROM sightings WHERE source_id = ? AND external_key = ?",
                                            (spec.source_id, parsed["external_key"]),
                                        ).fetchone()
                                        is not None
                                    )
                            except Exception:
                                prior_sighting = False

                        job_id, is_new_job, is_repost = store.upsert_job_and_sighting(
                            canonical_key=parsed["canonical_key"],
                            canonical_url=parsed["canonical_url"],
                            apply_url=parsed["apply_url"],
                            company=parsed["company"],
                            company_norm=parsed["company_norm"],
                            title=parsed["title"],
                            title_norm=parsed["title_norm"],
                            location=parsed["location"],
                            remote_mode=parsed["remote_mode"],
                            employment_type=parsed["employment_type"],
                            seniority=parsed["seniority"],
                            salary_min=parsed["salary_min"],
                            salary_max=parsed["salary_max"],
                            salary_currency=parsed["salary_currency"],
                            salary_period=parsed["salary_period"],
                            posted_at=parsed["posted_at"],
                            deadline_at=parsed["deadline_at"],
                            description_md=parsed["description_md"],
                            description_hash=parsed["description_hash"],
                            language=parsed["language"],
                            ats_vendor=parsed["ats_vendor"],
                            ats_slug=parsed["ats_slug"],
                            ats_job_id=parsed["ats_job_id"],
                            is_direct_employer=parsed["is_direct_employer"],
                            applicant_count=parsed["applicant_count"],
                            source_id=spec.source_id,
                            external_key=parsed["external_key"],
                            source_job_id=parsed["source_job_id"],
                            raw_url=parsed["raw_url"],
                            dedupe_confidence=0.85 if fuzzy_match else 1.0,
                            repost_window_days=repost_window_days,
                        )
                        if (
                            fuzzy_match
                            and not is_new_job
                            and not is_repost
                            and not prior_sighting
                        ):
                            try:
                                with store.write_tx() as conn:
                                    conn.execute(
                                        "UPDATE jobs SET repost_count = repost_count + 1 WHERE id = ?",
                                        (job_id,),
                                    )
                                    conn.execute(
                                        """
                                        UPDATE sightings SET is_repost = 1
                                        WHERE job_id = ? AND source_id = ? AND external_key = ?
                                        """,
                                        (
                                            job_id,
                                            spec.source_id,
                                            parsed["external_key"],
                                        ),
                                    )
                                is_repost = True
                            except Exception:
                                pass
                        if is_new_job:
                            source_new += 1
                            row = store.get_job(job_id) or {}
                            first_seen_at = (
                                row.get("first_seen_at")
                                if isinstance(row, dict)
                                else None
                            ) or datetime.now(timezone.utc).replace(
                                microsecond=0
                            ).isoformat()
                            try:
                                raw_payload = dict(raw.raw_payload or {})
                                raw_payload["first_seen_at"] = first_seen_at
                                raw.raw_payload = raw_payload
                            except Exception:
                                logger.debug(
                                    "failed to inject first_seen_at into raw payload for job %s",
                                    job_id,
                                )
                            job_record = _JobRecordView(row)
                            job_record.setdefault(
                                "description", parsed["description_md"]
                            )
                            job_record.setdefault(
                                "description_text", parsed["description_md"]
                            )
                            job_record.setdefault(
                                "description_html", raw.description_html or ""
                            )
                            job_record.setdefault("raw_url", parsed["raw_url"])
                            job_record.setdefault("url", parsed["canonical_url"])
                            job_record.setdefault("external_id", raw.external_id)
                            job_record.setdefault("runtime_raw", raw)
                            t0_result: Tier0Result | None = None
                            t0_error: str | None = None
                            if evaluator is None:
                                t0_error = "t0_evaluator_unavailable"
                            else:
                                try:
                                    t0_result = _invoke_t0_evaluator(
                                        evaluator,
                                        raw=raw,
                                        job_record=job_record,
                                        cfg=cfg,
                                        store=store,
                                    )
                                    if t0_result is None:
                                        t0_error = "t0_evaluator_returned_none"
                                except Exception as exc:
                                    logger.error(
                                        "t0 evaluator failed for job %s: %s",
                                        job_id,
                                        exc,
                                    )
                                    t0_error = f"{type(exc).__name__}: {exc}"
                            if t0_result is None:
                                source_job_errors += 1
                                fail_reason = t0_error or "t0_evaluation_failed"
                                logger.error(
                                    "Tier 0 evaluation failed for job %s (%s); marking error "
                                    "(fail closed)",
                                    job_id,
                                    fail_reason,
                                )
                                _mark_t0_error(store, job_id, fail_reason)
                            else:
                                passed = _apply_t0_fields(store, job_id, t0_result)
                                if not passed:
                                    source_rejected += 1
                        elif is_repost:
                            source_reposts += 1
                    except Exception as exc:
                        source_job_errors += 1
                        logger.warning(
                            "source %s: failed to process job %s (%s): %s: %s",
                            spec.source_id,
                            getattr(raw, "external_id", None) or "unknown",
                            getattr(raw, "title", None) or "untitled",
                            type(exc).__name__,
                            exc,
                        )

            source_result.update(
                {
                    "fetched": source_fetched,
                    "new": source_new,
                    "reposts": source_reposts,
                    "rejected_t0": source_rejected,
                    "job_errors": source_job_errors,
                    "http_429_count": source_429,
                    "latency_ms": int((time.monotonic() - started) * 1000),
                }
            )
            if not dry_run:
                store.update_source_health(
                    spec.source_id,
                    ok=True,
                    cursor=adapter.next_cursor,
                    etag=adapter.next_etag,
                    last_modified=adapter.next_last_modified,
                    circuit_failure_threshold=failure_threshold,
                    cooldown_minutes=cooldown_minutes,
                )
                store.record_source_run(
                    spec.source_id,
                    started_at=started_at,
                    ok=True,
                    fetched_count=source_fetched,
                    new_count=source_new,
                    repost_count=source_reposts,
                    rejected_t0_count=source_rejected,
                    http_429_count=source_429,
                    latency_ms=source_result["latency_ms"],
                )
            summary["sources_ok"] += 1
        except Exception as exc:
            error_text = f"{type(exc).__name__}: {exc}"
            logger.warning("source %s failed: %s", spec.source_id, error_text)
            if adapter is not None:
                source_429 = adapter.http_429_count
            source_result.update(
                {
                    "status": "failed",
                    "error": error_text,
                    "fetched": source_fetched,
                    "new": source_new,
                    "reposts": source_reposts,
                    "rejected_t0": source_rejected,
                    "job_errors": source_job_errors,
                    "http_429_count": source_429,
                    "latency_ms": int((time.monotonic() - started) * 1000),
                }
            )
            summary["sources_failed"] += 1
            errors.append({"source_id": spec.source_id, "error": error_text})
            if not dry_run:
                try:
                    store.update_source_health(
                        spec.source_id,
                        ok=False,
                        circuit_failure_threshold=failure_threshold,
                        cooldown_minutes=cooldown_minutes,
                    )
                    store.record_source_run(
                        spec.source_id,
                        started_at=started_at,
                        ok=False,
                        fetched_count=source_fetched,
                        new_count=source_new,
                        repost_count=source_reposts,
                        rejected_t0_count=source_rejected,
                        http_429_count=source_429,
                        latency_ms=source_result["latency_ms"],
                        error_text=error_text[:500],
                    )
                except Exception as nested_exc:
                    logger.warning(
                        "failed to record source run for %s: %s",
                        spec.source_id,
                        nested_exc,
                    )
        finally:
            if adapter is not None:
                adapter.close()

        summary["source_results"][spec.source_id] = source_result
        summary["fetched"] += source_fetched
        summary["total_fetched"] += source_fetched
        summary["new"] += source_new
        summary["new_jobs"] += source_new
        summary["total_new"] += source_new
        summary["reposts"] += source_reposts
        summary["repost_count"] += source_reposts
        summary["rejected_t0"] += source_rejected
        summary["job_errors"] += source_job_errors

    if not dry_run:
        try:
            recovered, recovery_errors = _recover_stranded_new_jobs(
                cfg, store, evaluator
            )
            summary["t0_recovered"] = recovered
            summary["job_errors"] += recovery_errors
        except Exception as exc:
            logger.warning("Tier 0 recovery pass failed: %s", exc)

    summary["errors"] = errors
    summary["duration_ms"] = int((time.monotonic() - started_monotonic) * 1000)
    return summary
