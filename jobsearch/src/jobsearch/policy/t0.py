"""Tier 0 deterministic policy, scam, ghost, freshness, and eligibility gate."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from jobsearch.config import RuntimeConfig
from jobsearch.models import (
    LegitimacyTier,
    RawJob,
    RemoteMode,
    RoleLane,
    SubmissionTier,
    Tier0Result,
)
from jobsearch.policy.integrity import scan_untrusted_text, score_scam_signals

# ---------------------------------------------------------------------------
# Time / freshness
# ---------------------------------------------------------------------------


def _parse_dt(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            # Try a few common formats produced by boards / SQLite.
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d"):
                try:
                    dt = datetime.strptime(raw, fmt)
                    break
                except ValueError:
                    continue
            else:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SLASH_DATE_ONLY_RE = re.compile(r"^\d{4}/\d{2}/\d{2}$")


def _parse_deadline_dt(
    value: datetime | str | None,
    profile: Any = None,
) -> datetime | None:
    """Parse a deadline; date-only values mean end-of-day in candidate timezone.

    Board feeds commonly emit ``2026-12-31`` with no time component.  Treating
    that as midnight UTC rejects a role on its final day; instead interpret it
    as 23:59:59 in the candidate's configured timezone (default Australia/Sydney).
    """
    if value is None:
        return None
    candidate_date: date | None = None
    if isinstance(value, datetime):
        # Pydantic parses a date-only string into a naive midnight datetime;
        # treat midnight-at-zero-precision as date-only for deadline purposes.
        if (
            value.hour == 0
            and value.minute == 0
            and value.second == 0
            and value.microsecond == 0
        ):
            candidate_date = value.date()
    elif isinstance(value, str):
        raw = value.strip()
        if _DATE_ONLY_RE.match(raw):
            try:
                candidate_date = date.fromisoformat(raw)
            except ValueError:
                candidate_date = None
        elif _SLASH_DATE_ONLY_RE.match(raw):
            try:
                candidate_date = datetime.strptime(raw, "%Y/%m/%d").date()
            except ValueError:
                candidate_date = None
    if candidate_date is not None:
        tz_name = str(getattr(profile, "timezone", "") or "Australia/Sydney").strip()
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc
        end_of_day = datetime(
            candidate_date.year,
            candidate_date.month,
            candidate_date.day,
            23,
            59,
            59,
            tzinfo=tz,
        )
        return end_of_day.astimezone(timezone.utc)
    return _parse_dt(value)


_GRAD_TITLE_RE = re.compile(
    r"\b(?:graduate|intern|internship|vacationer|cadet|cadetship|trainee)\b",
    re.IGNORECASE,
)


def _cfg_float(mapping: dict[str, Any], key: str, default: float) -> float:
    try:
        value = mapping.get(key, default)
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def compute_freshness_score(
    posted_at: datetime | str | None,
    first_seen_at: datetime | str | None,
    *,
    title: str = "",
    role_lane: RoleLane | None = None,
    p3_decay_days: float = 42.0,
    p3_floor: float = 15.0,
    p3_full_stale_days: float = 90.0,
    grad_program_grace_days: float = 60.0,
    grad_program_floor: float = 35.0,
) -> tuple[int, str]:
    """Compute freshness priority from the earliest reliable timestamp.

    P0 <= 6h (95-100), P1 <= 24h (80-94), P2 <= 72h (60-79), P3 > 72h.
    Standard roles decay linearly from 60 to ``p3_floor`` (15) across 3-42
    days and then to 10 by 90 days.  Graduate/internship programs get a
    longer grace window (60 -> 35 across 3-60 days, -> 10 by 120 days) so
    3-6 week open AU graduate programs are not penalised as stale ghosts.
    Missing ``posted_at`` returns a neutral (50, "P2") rather than letting
    an injected ``first_seen_at=now`` masquerade as a fresh P0 listing.
    Taking the earliest timestamp still guarantees a repost never resets
    freshness.
    """
    posted_dt = _parse_dt(posted_at)
    if posted_dt is None:
        return 50, "P2"

    timestamps = [posted_dt]
    first_dt = _parse_dt(first_seen_at)
    if first_dt is not None:
        timestamps.append(first_dt)
    earliest = min(timestamps)
    now = datetime.now(timezone.utc)
    age_hours = max(0.0, (now - earliest).total_seconds() / 3600.0)

    if age_hours <= 6.0:
        score = 100.0 - (age_hours / 6.0) * 5.0  # 100 -> 95
        band = "P0"
        rounded = max(95, min(100, int(round(score))))
    elif age_hours <= 24.0:
        score = 95.0 - ((age_hours - 6.0) / 18.0) * 15.0  # 95 -> 80
        band = "P1"
        rounded = max(80, min(94, int(round(score))))
    elif age_hours <= 72.0:
        score = 80.0 - ((age_hours - 24.0) / 48.0) * 20.0  # 80 -> 60
        band = "P2"
        rounded = max(60, min(79, int(round(score))))
    else:
        is_grad = role_lane == RoleLane.STUDENT_INTERN_GRAD or bool(
            _GRAD_TITLE_RE.search(title or "")
        )
        decay_days = grad_program_grace_days if is_grad else p3_decay_days
        floor = grad_program_floor if is_grad else p3_floor
        stale_days = (
            grad_program_grace_days * 2.0 if is_grad else p3_full_stale_days
        )
        decay_days = max(3.0, decay_days)
        stale_days = max(decay_days + 1.0, stale_days)
        age_days = age_hours / 24.0
        if age_days <= decay_days:
            score = 60.0 - ((age_days - 3.0) / (decay_days - 3.0)) * (60.0 - floor)
        else:
            score = floor - ((age_days - decay_days) / (stale_days - decay_days)) * (
                floor - 10.0
            )
        score = max(10.0, min(60.0, score))
        band = "P3"
        rounded = max(10, min(59, int(round(score))))

    return rounded, band


# ---------------------------------------------------------------------------
# Ghost risk
# ---------------------------------------------------------------------------


def compute_ghost_risk(
    repost_count: int,
    age_days: float,
    is_direct_employer: bool,
    description_text: str,
    applicant_count: int | None = None,
) -> tuple[int, list[str]]:
    """Deterministically estimate ghost-job risk from 0-100 plus flags."""
    score = 0
    flags: list[str] = []

    rc = max(0, int(repost_count or 0))
    if rc > 0:
        if rc == 1:
            score += 18
        elif rc == 2:
            score += 32
        elif rc == 3:
            score += 45
        else:
            score += 55
        flags.append(f"reposted_{rc}_times")

    age = max(0.0, float(age_days or 0.0))
    if age > 90:
        score += 35
        flags.append("stale_listing_over_90d")
    elif age > 60:
        score += 25
        flags.append("stale_listing_over_60d")
    elif age > 30:
        score += 15
        flags.append("stale_listing_over_30d")
    elif age > 14:
        score += 5
        flags.append("stale_listing_over_14d")

    if not is_direct_employer:
        score += 15
        flags.append("not_direct_employer")

    text = (description_text or "").strip()
    lower = text.lower()
    if len(text) == 0:
        score += 20
        flags.append("empty_description")
    elif len(text) < 150:
        score += 15
        flags.append("very_short_description")
    elif len(text) < 350:
        score += 8
        flags.append("short_description")

    if re.search(
        r"\b(?:talent\s+pool|talent\s+community|evergreen|always\s+hiring|ongoing\s+pipeline|"
        r"future\s+opportunities|general\s+application|pipeline\s+role|no\s+specific\s+role|"
        r"expression\s+of\s+interest)\b",
        lower,
    ):
        score += 20
        flags.append("talent_pool_or_evergreen_posting")

    if text and not re.search(
        r"\b(?:responsibil|requirement|qualification|you\s+will|what\s+you(?:'ll)?\s+do|"
        r"skills|duties|about\s+the\s+role)\b",
        lower,
    ):
        score += 8
        flags.append("no_clear_responsibilities_or_requirements")

    if applicant_count is not None:
        try:
            ac = int(applicant_count)
        except (TypeError, ValueError):
            ac = 0
        if ac >= 200:
            score += 15
            flags.append("high_applicant_count")
        elif ac >= 100:
            score += 10
            flags.append("high_applicant_count")
        elif ac >= 50:
            score += 5
            flags.append("elevated_applicant_count")

    return max(0, min(100, score)), flags


# ---------------------------------------------------------------------------
# Role lane classification
# ---------------------------------------------------------------------------


def _keyword_in_norm(kw_norm: str, text_norm: str) -> bool:
    if not kw_norm or not text_norm:
        return False
    pattern = r"(?<![a-z0-9])" + re.escape(kw_norm) + r"(?![a-z0-9])"
    return re.search(pattern, text_norm) is not None


def _keyword_in(keyword: str, text: str) -> bool:
    return _keyword_in_norm(_norm_phrase(keyword), _norm_phrase(text))


def _term_prefix_in(term: str, text_norm: str) -> bool:
    """Boundary match allowing suffixes (e.g. bookkeep -> bookkeeping)."""
    term_norm = _norm_phrase(term)
    if not term_norm or not text_norm:
        return False
    pattern = r"(?<![a-z0-9])" + re.escape(term_norm) + r"[a-z0-9]*"
    return re.search(pattern, text_norm) is not None


_ROLE_NOUN_RE = re.compile(
    r"\b(?:analyst|analytics|specialist|coordinator|associate|assistant|officer|"
    r"consultant|planner|clerk|researcher|economist|bookkeeper|accountant|"
    r"intern|internship|graduate|trainee|vacationer|cadet)\b"
)

_AI_LANE_EXCLUDED_KEYWORDS = {"economics"}

# Genuine AI-contributor task language.  Bare "model evaluation" is deliberately
# not enough: an Economics Analyst evaluating economic models is not an AI gig.
_AI_CONTRIBUTOR_TASK_RE = re.compile(
    r"\b(?:ai|language\s+model|llm|model)\s+"
    r"(?:trainer|evaluator|tutor|instructor|annotator|reviewer|expert|contributor)\b"
    r"|\b(?:rlhf|data\s+annotation|model\s+responses?|prompt\s+evaluation|"
    r"ai\s+training|train\s+ai|evaluate\s+(?:an?\s+)?(?:ai|llm|model)(?:\s+responses?)?|"
    r"finance\s+data\s+annotator|economics\s+trainer|ai\s+models?)\b"
    r"|\b(?:train|training|evaluate|evaluating|annotate|annotating|"
    r"label|labeling|score|scoring|rate|rating|rank|ranking|"
    r"judge|judging|critique|critiquing)\b.{0,60}\b"
    r"(?:ai|llm|language\s+model|model\s+responses?|model\s+outputs?|ai\s+responses?|"
    r"prompts?|datasets?|rubrics?)\b"
    r"|\b(?:ai|llm|language\s+model)\b.{0,40}\b"
    r"(?:trainer|evaluator|tutor|instructor|annotator|reviewer|training|"
    r"evaluation|annotation)\b"
)


def classify_role_lane(
    title: str,
    description: str,
    remote_mode: RemoteMode,
    cfg: RuntimeConfig,
) -> RoleLane:
    """Classify a role into one deterministic rubric lane.

    Weak context keywords (e.g. one mention of sql/crm/ecommerce/salesforce/
    scale ai in a description) never create a lane on their own: a lane needs
    title relevance or at least two distinct core keyword hits.  The
    AI-evaluation lane additionally requires an AI-trainer/evaluator title
    signal or explicit contributor-task language so mentioning "Scale AI" as
    a customer/vendor cannot classify a GTM role as an AI-eval gig.
    """
    title_norm = _norm_phrase(title or "")
    desc_norm = _norm_phrase(description or "")
    tier0_cfg: dict[str, Any] = {}
    try:
        tier0_cfg = cfg.rubric.get("tier0_filters", {}) or {}
    except Exception:
        tier0_cfg = {}
    lane_keywords: dict[str, list[str]] = (
        tier0_cfg.get("lane_keywords", {}) or {}
    )
    lane_weak_keywords: dict[str, list[str]] = (
        tier0_cfg.get("lane_weak_keywords", {}) or {}
    )

    def norm_list(mapping: dict[str, list[str]], lane: RoleLane) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for raw_kw in mapping.get(lane.value, []) or []:
            kw_norm = _norm_phrase(str(raw_kw))
            if kw_norm and kw_norm not in seen:
                seen.add(kw_norm)
                out.append(kw_norm)
        return out

    def keywords_for(lane: RoleLane) -> list[str]:
        kws = norm_list(lane_keywords, lane)
        if lane == RoleLane.AI_EVAL_GIG:
            # "economics" is a legitimate commercial/gateway keyword; it must
            # never be a standalone AI_EVAL_GIG keyword even if present in config.
            kws = [kw for kw in kws if kw not in _AI_LANE_EXCLUDED_KEYWORDS]
        return kws

    def weak_keywords_for(lane: RoleLane) -> list[str]:
        core = set(keywords_for(lane))
        weak = norm_list(lane_weak_keywords, lane)
        if lane == RoleLane.AI_EVAL_GIG:
            weak = [kw for kw in weak if kw not in _AI_LANE_EXCLUDED_KEYWORDS]
        return [kw for kw in weak if kw not in core]

    # Strong title-level signals first (specific lanes take precedence).
    for lane in (
        RoleLane.AI_EVAL_GIG,
        RoleLane.STUDENT_INTERN_GRAD,
        RoleLane.REMOTE_DATA_ENTRY,
    ):
        core = keywords_for(lane)
        if any(_keyword_in_norm(kw, title_norm) for kw in core):
            return lane

    task_language = bool(
        _AI_CONTRIBUTOR_TASK_RE.search(title_norm)
        or _AI_CONTRIBUTOR_TASK_RE.search(desc_norm)
    )
    role_noun_in_title = bool(_ROLE_NOUN_RE.search(title_norm))

    # Weighted keyword scoring (title matches dominate description matches).
    scores: dict[RoleLane, float] = {}
    for lane in (
        RoleLane.GATEWAY_DATA_COMMERCIAL,
        RoleLane.REMOTE_DATA_OPS_BI,
        RoleLane.AI_EVAL_GIG,
        RoleLane.REMOTE_DATA_ENTRY,
        RoleLane.STUDENT_INTERN_GRAD,
    ):
        core = keywords_for(lane)
        weak = weak_keywords_for(lane)
        title_core = sum(1 for kw in core if _keyword_in_norm(kw, title_norm))
        desc_core = sum(1 for kw in core if _keyword_in_norm(kw, desc_norm))
        title_weak = sum(1 for kw in weak if _keyword_in_norm(kw, title_norm))
        desc_weak = sum(1 for kw in weak if _keyword_in_norm(kw, desc_norm))

        qualified = (
            title_core >= 1
            or desc_core >= 2
            or (title_weak >= 1 and (desc_core >= 1 or role_noun_in_title))
            or (desc_core >= 1 and desc_weak >= 1 and role_noun_in_title)
        )

        if lane == RoleLane.AI_EVAL_GIG:
            title_task_signal = bool(_AI_CONTRIBUTOR_TASK_RE.search(title_norm)) or any(
                _keyword_in_norm(kw, title_norm) for kw in core
            )
            qualified = qualified and (
                title_task_signal
                or (
                    task_language
                    and (desc_core >= 1 or desc_weak >= 1 or title_weak >= 1)
                )
            )

        if not qualified:
            continue

        score = (
            5.0 * title_core
            + 2.0 * title_weak
            + 1.0 * desc_core
            + 0.5 * desc_weak
        )
        if lane == RoleLane.AI_EVAL_GIG and task_language:
            # Strong AI contributor task language outweighs incidental
            # commercial keyword overlap on adjacent roles.
            score += 6.0
        if remote_mode in (RemoteMode.REMOTE, RemoteMode.HYBRID):
            if lane == RoleLane.REMOTE_DATA_ENTRY and score > 0:
                score += 1.0
            elif lane == RoleLane.REMOTE_DATA_OPS_BI and score > 0:
                score += 1.0
        scores[lane] = score

    priority = [
        RoleLane.GATEWAY_DATA_COMMERCIAL,
        RoleLane.REMOTE_DATA_OPS_BI,
        RoleLane.AI_EVAL_GIG,
        RoleLane.REMOTE_DATA_ENTRY,
        RoleLane.STUDENT_INTERN_GRAD,
    ]
    best_lane = RoleLane.UNCLASSIFIED
    best_score = 0.0
    for lane in priority:
        if scores.get(lane, 0.0) > best_score:
            best_score = scores[lane]
            best_lane = lane
    return best_lane if best_score > 0 else RoleLane.UNCLASSIFIED


# ---------------------------------------------------------------------------
# Geographic / work-rights / pay helpers
# ---------------------------------------------------------------------------

_AU_TOKENS = [
    "australia",
    "australian",
    "au",
    "aus",
    "sydney",
    "melbourne",
    "brisbane",
    "perth",
    "adelaide",
    "canberra",
    "hobart",
    "darwin",
    "gold coast",
    "newcastle",
    "wollongong",
    "geelong",
    "sunshine coast",
    "toowoomba",
    "cairns",
    "townsville",
    "parramatta",
    "macquarie park",
    "north sydney",
    "chatswood",
    "docklands",
    "southbank",
    "fortitude valley",
    "haymarket",
    "parkville",
    "alexandria",
    "norwest",
    "banksmeadow",
    "kwinana",
    "pyrmont",
    "surry hills",
    "ultimo",
    "new south wales",
    "victoria",
    "queensland",
    "western australia",
    "south australia",
    "tasmania",
    "northern territory",
    "australian capital territory",
]

_AU_STATE_ABBREV = {"nsw", "vic", "qld", "wa", "sa", "tas", "act", "nt"}
# State abbreviations / country names that unambiguously identify Australia
# even when a foreign location is co-listed (e.g. "Remote, Australia; United
# States").  Ambiguous two-letter codes (WA/SA/NT/ACT) only count as AU
# evidence when no foreign location is present.
_AU_UNAMBIGUOUS_STATE_ABBREV = {"nsw", "vic", "qld", "tas"}
_AU_EXPLICIT_TOKENS = [
    "australia",
    "australian",
    "au",
    "aus",
    "new south wales",
    "queensland",
    "western australia",
    "south australia",
    "tasmania",
    "northern territory",
    "australian capital territory",
    *_AU_UNAMBIGUOUS_STATE_ABBREV,
]

_APAC_LOCATION_TOKENS = [
    "new zealand",
    "nz",
    "auckland",
    "wellington",
    "christchurch",
    "hawkes bay",
    "singapore",
    "malaysia",
    "kuala lumpur",
    "indonesia",
    "jakarta",
    "vietnam",
    "hanoi",
    "ho chi minh",
    "thailand",
    "bangkok",
    "philippines",
    "manila",
    "cebu",
    "davao",
    "makati",
    "quezon",
    "japan",
    "tokyo",
    "osaka",
    "south korea",
    "seoul",
    "taiwan",
    "taipei",
    "hong kong",
    "china",
    "shanghai",
    "beijing",
    "shenzhen",
    "india",
    "bangalore",
    "bengaluru",
    "hyderabad",
    "mumbai",
    "delhi",
    "new delhi",
    "pune",
    "chennai",
    "noida",
    "gurgaon",
    "pakistan",
    "bangladesh",
    "sri lanka",
    "nepal",
    "apac",
    "asia pacific",
    "asia-pacific",
    "asia",
]

_GLOBAL_REMOTE_TOKENS = [
    "remote",
    "worldwide",
    "world wide",
    "anywhere",
    "global",
    "globally",
    "international",
    "work from anywhere",
    "fully remote",
    "100% remote",
    "apac",
    "asia pacific",
    "asia-pacific",
    "asia",
    "anz",
    "australia and new zealand",
    "australia/new zealand",
    "work from home",
    "wfh",
    "telecommute",
    "distributed",
    "hybrid",
    "flexible",
]

_FOREIGN_LOCATION_TOKENS = [
    "united states",
    "united states of america",
    "usa",
    "u.s.",
    "u.s.a.",
    "us",
    "america",
    "united kingdom",
    "uk",
    "u.k.",
    "great britain",
    "england",
    "scotland",
    "canada",
    "india",
    "philippines",
    "pakistan",
    "nigeria",
    "kenya",
    "south africa",
    "germany",
    "france",
    "spain",
    "italy",
    "netherlands",
    "poland",
    "brazil",
    "mexico",
    "argentina",
    "china",
    "japan",
    "south korea",
    "singapore",
    "malaysia",
    "indonesia",
    "vietnam",
    "thailand",
    "uae",
    "united arab emirates",
    "saudi arabia",
    "europe",
    "eu",
    "emea",
    "latam",
    "latin america",
    "new zealand",
    "auckland",
    "wellington",
    "british columbia",
    "bc",
    "alberta",
    "ontario",
    "quebec",
    "manitoba",
    "saskatchewan",
    "nova scotia",
    "new brunswick",
    "newfoundland",
    "prince edward island",
    "yukon",
    "nunavut",
    # Major non-AU cities
    "new york",
    "san francisco",
    "los angeles",
    "chicago",
    "boston",
    "seattle",
    "austin",
    "denver",
    "atlanta",
    "dallas",
    "houston",
    "miami",
    "phoenix",
    "san jose",
    "san diego",
    "washington dc",
    "washington, d.c.",
    "philadelphia",
    "portland",
    "detroit",
    "minneapolis",
    "charlotte",
    "nashville",
    "orlando",
    "tampa",
    "pittsburgh",
    "salt lake city",
    "silicon valley",
    "bay area",
    "london",
    "manchester",
    "edinburgh",
    "birmingham",
    "leeds",
    "glasgow",
    "bristol",
    "toronto",
    "vancouver",
    "montreal",
    "ottawa",
    "calgary",
    "bangalore",
    "bengaluru",
    "hyderabad",
    "mumbai",
    "delhi",
    "new delhi",
    "pune",
    "chennai",
    "noida",
    "gurgaon",
    "manila",
    "cebu",
    "davao",
    "makati",
    "quezon",
    "berlin",
    "munich",
    "paris",
    "madrid",
    "barcelona",
    "amsterdam",
    "dublin",
    "warsaw",
    "lisbon",
    "dubai",
    "kuala lumpur",
    "jakarta",
    "bangkok",
    "hanoi",
    "ho chi minh",
    "tokyo",
    "osaka",
    "seoul",
    "shanghai",
    "beijing",
    "shenzhen",
    "hong kong",
    "taipei",
    "mexico city",
    "sao paulo",
    "buenos aires",
    "lagos",
    "nairobi",
    "johannesburg",
    "cape town",
    "tel aviv",
    "istanbul",
    # Shared / missing country codes and cities seen in live audits
    "nz",
    "hawkes bay",
    "christchurch",
    "sweden",
    "stockholm",
    "lithuania",
    "vilnius",
    "abu dhabi",
    "memphis",
    "denmark",
    "copenhagen",
    "norway",
    "oslo",
    "finland",
    "helsinki",
    "latvia",
    "riga",
    "estonia",
    "tallinn",
    "ireland",
    "belgium",
    "brussels",
    "austria",
    "vienna",
    "switzerland",
    "zurich",
    "geneva",
    "portugal",
    "porto",
    "greece",
    "athens",
    "czech republic",
    "czechia",
    "prague",
    "romania",
    "bucharest",
    "hungary",
    "budapest",
    "bulgaria",
    "sofia",
    "croatia",
    "zagreb",
    "serbia",
    "belgrade",
    "slovakia",
    "bratislava",
    "slovenia",
    "ljubljana",
    "iceland",
    "reykjavik",
    "luxembourg",
    "malta",
    "cyprus",
    "qatar",
    "doha",
    "kuwait",
    "bahrain",
    "oman",
    "riyadh",
    "jeddah",
    "jordan",
    "amman",
    "lebanon",
    "beirut",
    "israel",
    "egypt",
    "cairo",
    "morocco",
    "casablanca",
    "tunisia",
    "ghana",
    "accra",
    "ethiopia",
    "addis ababa",
    "uganda",
    "kampala",
    "tanzania",
    "dar es salaam",
    "zimbabwe",
    "harare",
    "zambia",
    "lusaka",
    "botswana",
    "gaborone",
    "namibia",
    "windhoek",
    "mozambique",
    "maputo",
    "angola",
    "luanda",
    "rwanda",
    "kigali",
    "senegal",
    "dakar",
    "colombia",
    "bogota",
    "medellin",
    "chile",
    "santiago",
    "peru",
    "lima",
    "venezuela",
    "caracas",
    "ecuador",
    "quito",
    "uruguay",
    "montevideo",
    "paraguay",
    "asuncion",
    "bolivia",
    "la paz",
    "costa rica",
    "panama",
    "guatemala",
    "honduras",
    "el salvador",
    "nicaragua",
    "dominican republic",
    "jamaica",
    "kingston",
    "puerto rico",
    "trinidad",
    "bahamas",
    "cuba",
    "havana",
    "taiwan",
    "macau",
    "macao",
    "myanmar",
    "yangon",
    "cambodia",
    "phnom penh",
    "laos",
    "vientiane",
    "brunei",
    "mongolia",
    "ulaanbaatar",
    "nepal",
    "kathmandu",
    "sri lanka",
    "colombo",
    "bangladesh",
    "dhaka",
    "maldives",
    "kazakhstan",
    "almaty",
    "uzbekistan",
    "tashkent",
    "armenia",
    "yerevan",
    "azerbaijan",
    "baku",
    "raleigh",
    "columbus",
    "indianapolis",
    "kansas city",
    "st louis",
    "saint louis",
    "new orleans",
    "las vegas",
    "sacramento",
    "oakland",
    "buffalo",
    "cleveland",
    "cincinnati",
    "milwaukee",
    "baltimore",
    "jacksonville",
    "fort worth",
    "el paso",
    "albuquerque",
    "tucson",
    "fresno",
    "omaha",
    "oklahoma city",
    "louisville",
    "tulsa",
    "honolulu",
    "anchorage",
    "boise",
    "des moines",
    "madison",
    "durham",
    "plano",
    "irving",
    "chandler",
    "scottsdale",
    "tempe",
    "mesa",
    "boulder",
    "colorado springs",
    "provo",
    "harrisburg",
    "hoboken",
    "jersey city",
    "newark",
    "stamford",
    "hartford",
    "providence",
    "worcester",
    "arlington",
]

_US_STATE_NAME_RE = re.compile(
    r"\b(?:alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|"
    r"georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|"
    r"massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|"
    r"new hampshire|new jersey|new mexico|new york|north carolina|north dakota|ohio|oklahoma|"
    r"oregon|pennsylvania|rhode island|south carolina|south dakota|tennessee|texas|utah|"
    r"vermont|virginia|washington|west virginia|wisconsin|wyoming)\b",
    re.IGNORECASE,
)

_US_STATE_ABBREV_RE = re.compile(
    r",\s*(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|"
    r"NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WV|WI|WY)\b",
    re.IGNORECASE,
)
# No-comma form is case-sensitive to avoid matching English words like "in"/"or"
# and intentionally excludes WA (Western Australia vs Washington).
_US_STATE_ABBREV_SPACE_RE = re.compile(
    r"(?:^|\s)(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|"
    r"NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WV|WI|WY)(?=\s*$|\s*,)"
)

_COUNTRY_PATTERN = (
    r"(?:the\s+)?(?:u\.s\.a?|u\.s\.|usa|us|united\s+states(?:\s+of\s+america)?|"
    r"uk|u\.k\.|united\s+kingdom|great\s+britain|canada|india|philippines|pakistan|"
    r"nigeria|kenya|south\s+africa|germany|france|spain|italy|netherlands|poland|brazil|"
    r"mexico|argentina|china|japan|south\s+korea|singapore|malaysia|indonesia|vietnam|"
    r"thailand|uae|united\s+arab\s+emirates|saudi\s+arabia|europe|eu|emea|latam|"
    r"latin\s+america|new\s+zealand)"
)

_COUNTRY_RESTRICTION_PATTERNS = [
    re.compile(rf"\b{_COUNTRY_PATTERN}\s*[- ]\s*only\b", re.IGNORECASE),
    re.compile(
        rf"\bonly\s+(?:open\s+to\s+|available\s+to\s+|for\s+)?"
        rf"(?:(?:candidates?|applicants?|residents?|citizens?)\s+)?"
        rf"(?:(?:who\s+are\s+)?(?:based|located|residing|living)\s+)?"
        rf"(?:in\s+|from\s+|of\s+)?{_COUNTRY_PATTERN}"
        rf"(?:\s+(?:residents?|citizens?|based))?(?![a-z])",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:open|available|limited|restricted)\s+(?:only\s+)?to\s+"
        rf"(?:(?:candidates?|applicants?|residents?|citizens?)\s+)?"
        rf"(?:(?:who\s+are\s+)?(?:based|located|residing|living)\s+in\s+|in\s+|from\s+|of\s+)?"
        rf"{_COUNTRY_PATTERN}(?:\s+(?:residents?|citizens?|based))?(?![a-z])",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:open|available)\s+(?:only\s+)?to\s+[^.\n]{{0,80}}?"
        rf"{_COUNTRY_PATTERN}(?![a-z])[^.\n]{{0,30}}?\bonly\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:restricted|limited)\s+to\s+(?:residents?|citizens?)(?:\s+of)?\s+"
        rf"{_COUNTRY_PATTERN}(?![a-z])",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:only\s+)?(?:candidates?|applicants?)\s+(?:who\s+are\s+)?"
        rf"(?:based|located|residing|living)\s+in\s+{_COUNTRY_PATTERN}(?![a-z])",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:must|need(?:s)?\s+to|required\s+to|have\s+to)\s+(?:be\s+)?(?:currently\s+)?"
        rf"(?:reside|live|be\s+based|be\s+located|work)\s+in\s+{_COUNTRY_PATTERN}(?![a-z])",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:must|need(?:s)?\s+to|required\s+to|have\s+to)\s+be\s+(?:a\s+)?"
        rf"(?:resident|citizen)s?\s+of\s+{_COUNTRY_PATTERN}(?![a-z])",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:must\s+be\s+(?:a\s+)?|only\s+)(?:us|u\.s\.?|usa|united\s+states)\s+"
        r"(?:residents?|citizens?|based)\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b{_COUNTRY_PATTERN}\s+(?:residents?|citizens?|based)\s+only\b", re.IGNORECASE
    ),
    re.compile(rf"\b(?:authori[sz]ed|eligible)\s+to\s+work\s+in\s+{_COUNTRY_PATTERN}\b", re.IGNORECASE),
    re.compile(rf"\bwork\s+(?:authori[sz]ation|rights?)\s+(?:in|for)\s+{_COUNTRY_PATTERN}\b", re.IGNORECASE),
    re.compile(
        rf"\b(?:job|role|position)?\s*location\s*[:\-]\s*{_COUNTRY_PATTERN}\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:role|position|job|candidate|applicant)\s+(?:is\s+)?(?:based|located)\s+in\s+"
        rf"{_COUNTRY_PATTERN}\b",
        re.IGNORECASE,
    ),
]

_LOC_REMOTE_COUNTRY_RE = re.compile(
    rf"(?:\(\s*{_COUNTRY_PATTERN}\b\s*\)|\bremote\s*[-–—:,]?\s*{_COUNTRY_PATTERN}\b|"
    rf"\b{_COUNTRY_PATTERN}\s*[- ]?\s*remote\b|\bremote\s*\(?\s*{_COUNTRY_PATTERN}\b\s*\)?)",
    re.IGNORECASE,
)

_WORK_RIGHT_PATTERNS = [
    re.compile(r"\baustralian\s+citizens?(?:hip)?\b", re.IGNORECASE),
    re.compile(r"\bcitizenship\s+(?:is\s+)?(?:required|mandatory)\b", re.IGNORECASE),
    re.compile(r"\bmust\s+be\s+(?:an?\s+)?australian\s+citizen\b", re.IGNORECASE),
    re.compile(r"\bonly\s+australian\s+citizens?\b", re.IGNORECASE),
    re.compile(r"\bnv\s?[12]\b", re.IGNORECASE),
    re.compile(r"\bnegative\s+vetting(?:\s+level\s+[12])?\b", re.IGNORECASE),
    re.compile(r"\bbaseline\s+(?:security\s+)?clearance\b", re.IGNORECASE),
    re.compile(r"\b(?:security|agsva)\s+clearance\b", re.IGNORECASE),
    re.compile(
        r"\b(?:pr|permanent\s+residen(?:t|cy))\s+(?:is\s+)?(?:required|only|mandatory)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bpermanent\s+residents?\s+only\b", re.IGNORECASE),
    re.compile(r"\bmust\s+(?:be|hold)\s+(?:a\s+)?(?:permanent\s+resident|pr)\b", re.IGNORECASE),
    re.compile(
        r"\brequires?\s+(?:australian\s+)?(?:citizenship|permanent\s+residency|pr)\b",
        re.IGNORECASE,
    ),
]

_WORK_RIGHT_NEGATION_PREFIX_RE = re.compile(
    r"(?:\b(?:no|not|never|without|neither|nor)\b|n['’]?t)"
    r"[\s:\-–—]*(?:\w+[\s:\-–—]*){0,4}$",
    re.IGNORECASE,
)
_WORK_RIGHT_NEGATION_SUFFIX_RE = re.compile(
    r"^[^.!?\n]{0,24}\b(?:not|never|no\s+longer)\b[^.!?\n]{0,24}"
    r"\b(?:required|necessary|needed|mandatory|essential|requirement)\b",
    re.IGNORECASE,
)


def _is_negated_requirement(text: str, start: int, end: int) -> bool:
    prefix = text[max(0, start - 48) : start].lower()
    prefix = re.split(r"[.!?\n]", prefix)[-1]
    suffix = text[end : end + 64].lower()
    if _WORK_RIGHT_NEGATION_PREFIX_RE.search(prefix):
        return True
    if _WORK_RIGHT_NEGATION_SUFFIX_RE.search(suffix):
        return True
    return False

_SENIORITY_FALLBACK = {
    "senior",
    "lead",
    "principal",
    "staff",
    "manager",
    "director",
    "associate director",
    "senior associate",
    "head",
    "vp",
    "vice president",
    "chief",
    "architect",
    "partner",
    "distinguished",
    "team lead",
    "engineering manager",
}

_EXPERIENCE_NOUN = r"(?:experience|exp\b)"
_EXPERIENCE_MODIFIERS = (
    r"(?:relevant\s+|professional\s+|hands[\s-]on\s+|industry\s+|work\s+|paid\s+|"
    r"full[\s-]time\s+)?"
)
_EXPERIENCE_PHRASE = (
    r"(?:years?|yrs?)\s*['’]?\s*(?:of\s+)?"
    + _EXPERIENCE_MODIFIERS
    + _EXPERIENCE_NOUN
)
_YEAR_PATTERNS = [
    # "5+ years of experience", "3+ yrs relevant experience"
    re.compile(
        r"(?P<low>\d+)\s*\+\s*"
        + _EXPERIENCE_PHRASE,
        re.IGNORECASE,
    ),
    # "requires 5 years of experience", "minimum of 4 years experience",
    # "requires 3-5 years experience"
    re.compile(
        r"(?:at\s+least|minimum(?:\s+of)?|min\.?|requires?|required|must\s+have|need(?:s)?)\s+"
        r"(?:of\s+)?(?P<low>\d+)\s*(?:\+)?\s*"
        r"(?:(?:-|–|—|to)\s*(?P<high>\d+)\s*)?"
        + _EXPERIENCE_PHRASE,
        re.IGNORECASE,
    ),
    # "2-4 years of experience / relevant experience" (upper bound is required)
    re.compile(
        r"(?P<low>\d+)\s*(?:-|–|—|to)\s*(?P<high>\d+)\s*"
        + _EXPERIENCE_PHRASE,
        re.IGNORECASE,
    ),
    # "4 years of experience", "4 years experience", "4 years relevant experience"
    # (degree durations like "4-year Bachelor degree" never have an experience noun)
    re.compile(
        r"(?P<low>\d+)\s*(?:\+)?\s*"
        r"(?:(?:-|–|—|to)\s*(?P<high>\d+)\s*)?"
        + _EXPERIENCE_PHRASE,
        re.IGNORECASE,
    ),
    # "more than 4 years of experience", "over 4 years experience"
    re.compile(
        r"(?:over|more\s+than)\s+(?P<low>\d+)\s*"
        r"(?:(?:-|–|—|to)\s*(?P<high>\d+)\s*)?"
        + _EXPERIENCE_PHRASE,
        re.IGNORECASE,
    ),
]

_OPTIONAL_MARKER_RE = re.compile(
    r"\b(?:preferred|preferable|desirable|nice\s+to\s+have|a\s+plus|bonus)\b",
    re.IGNORECASE,
)
_OPTIONAL_CLAUSE_START_RE = re.compile(
    r"^(?:is\s+|are\s+|also\s+|highly\s+|strongly\s+)?"
    r"(?:preferred|preferable|desirable|nice\s+to\s+have|a\s+plus|bonus)\b",
    re.IGNORECASE,
)
_YEARS_CLAUSE_SPLIT_RE = re.compile(r"[.!?;,\n]+")


def _span_distance(s1: int, e1: int, s2: int, e2: int) -> int:
    if e1 < s2:
        return s2 - e1
    if e2 < s1:
        return s1 - e2
    return 0


_REQUIREMENT_CUE_RE = re.compile(
    r"\b(?:require(?:s|d|ing)?|requirement|minimum|min\.?|at\s+least|"
    r"must(?:\s+(?:have|possess))?|need(?:s|ed)?|looking\s+for|seeking|ideal(?:ly)?|"
    r"you(?:'ll|\s+will)?\s+(?:have|need|bring|possess)|"
    r"candidates?\s+(?:should|must|will|with|need)|"
    r"(?:role|position)\s+(?:requires?|needs?)|"
    r"demonstrated|proven)\b",
    re.IGNORECASE,
)
_REQUIREMENT_SUFFIX_RE = re.compile(
    r"\b(?:required|mandatory|essential|needed|minimum)\b",
    re.IGNORECASE,
)
_ROLE_CONTEXT_RE = re.compile(
    r"\b(?:analysts?|coordinators?|engineers?|developers?|scientists?|"
    r"specialists?|associates?|assistants?|officers?|consultants?|designers?|"
    r"administrators?|managers?|clerks?|representatives?|leads?|"
    r"role|position|candidates?|applicants?)\b",
    re.IGNORECASE,
)
_SECOND_PERSON_RE = re.compile(r"\b(?:you|your|you'll|you\s+will)\b", re.IGNORECASE)
_COMPANY_HISTORY_RE = re.compile(
    r"\b(?:our\s+(?:team|company|firm|agency|business|organisation|organization|"
    r"practice|consultants?|partners?|staff)|"
    r"we(?:'ve|\s+have|\s+are|\s+were|\s+has)?|"
    r"the\s+(?:company|firm|agency|team|business)|company|firm|agency)\b",
    re.IGNORECASE,
)
_HISTORY_AFTER_EXPERIENCE_RE = re.compile(
    r"\b(?:serving|helping|supporting|delivering|providing|working\s+with|"
    r"advising|partnering|consulting|combined)\b",
    re.IGNORECASE,
)


def _experience_requirement_context(text: str, start: int, end: int) -> bool:
    """True when an experience-duration phrase is an actual candidate requirement.

    Excludes company/team-history phrasing such as "With over 20 years of
    experience serving clients" and requires requirement, second-person, or
    role context.
    """
    left = 0
    for boundary in re.finditer(r"[.!?;\n]+", text[:start]):
        left = boundary.end()
    nxt = re.search(r"[.!?;\n]+", text[end:])
    right = end + nxt.start() if nxt else len(text)
    clause = text[left:right]
    rel_start = start - left
    rel_end = end - left
    prefix = clause[:rel_start]
    match_text = clause[rel_start:rel_end]
    suffix = clause[rel_end:]
    explicit = bool(
        _REQUIREMENT_CUE_RE.search(prefix)
        or _REQUIREMENT_CUE_RE.search(match_text)
        or _REQUIREMENT_SUFFIX_RE.search(suffix)
    )
    history = bool(
        _COMPANY_HISTORY_RE.search(clause)
        or _HISTORY_AFTER_EXPERIENCE_RE.search(suffix)
    )
    if explicit:
        return True
    if history:
        return False
    if _SECOND_PERSON_RE.search(prefix) or _ROLE_CONTEXT_RE.search(prefix):
        return True
    if _ROLE_CONTEXT_RE.search(clause) and not history:
        # "Data Analyst with 5+ years of experience" role context.
        return True
    return False


def _extract_required_years(text: str) -> set[int]:
    text = text or ""
    # Collect unique requirement matches keyed by match span so overlapping
    # regex patterns for the same phrase are treated as one requirement, and
    # use the upper bound of ranges ("3-5 years" requires 5).
    matches: list[tuple[int, int, int]] = []
    seen_spans: set[tuple[int, int]] = set()
    for pattern in _YEAR_PATTERNS:
        for match in pattern.finditer(text):
            span = match.span()
            if span in seen_spans:
                continue
            if not _experience_requirement_context(text, match.start(), match.end()):
                continue
            groups = match.groupdict()
            raw_year = groups.get("high") or groups.get("low")
            try:
                year = int(raw_year)
            except (TypeError, ValueError):
                continue
            seen_spans.add(span)
            matches.append((span[0], span[1], year))
    if not matches:
        return set()

    clauses: list[tuple[int, int]] = []
    cursor = 0
    for sep in _YEARS_CLAUSE_SPLIT_RE.finditer(text):
        clauses.append((cursor, sep.start()))
        cursor = sep.end()
    clauses.append((cursor, len(text)))

    clause_matches: list[list[int]] = []
    optional_indices: set[int] = set()
    for c_start, c_end in clauses:
        idxs = [
            i
            for i, (m_start, _m_end, _year) in enumerate(matches)
            if c_start <= m_start < c_end
        ]
        clause_matches.append(idxs)
        if not idxs:
            continue
        optional_positions = [
            (c_start + m.start(), c_start + m.end())
            for m in _OPTIONAL_MARKER_RE.finditer(text[c_start:c_end])
        ]
        for opt_start, opt_end in optional_positions:
            nearest = min(
                idxs,
                key=lambda i: _span_distance(
                    matches[i][0], matches[i][1], opt_start, opt_end
                ),
            )
            optional_indices.add(nearest)

    # Handle a trailing optional clause such as "5+ years of experience, preferred".
    for idx, (c_start, c_end) in enumerate(clauses):
        if clause_matches[idx]:
            continue
        clause_text = text[c_start:c_end].strip()
        if not clause_text or not _OPTIONAL_CLAUSE_START_RE.match(clause_text):
            continue
        for prev_idx in range(idx - 1, -1, -1):
            if clause_matches[prev_idx]:
                optional_indices.add(clause_matches[prev_idx][-1])
                break
            if text[clauses[prev_idx][0] : clauses[prev_idx][1]].strip():
                break

    return {
        year
        for i, (_start, _end, year) in enumerate(matches)
        if i not in optional_indices
    }


def _contains_token(text: str, token: str) -> bool:
    """Word-boundary token match so e.g. 'uk' never matches 'Ukraine'."""
    if not token or not text:
        return False
    normalized = text.lower()
    pattern = r"(?<![a-z0-9])" + re.escape(token.lower()) + r"(?![a-z0-9])"
    return re.search(pattern, normalized) is not None


def _location_has_au(loc_l: str) -> bool:
    if any(_contains_token(loc_l, token) for token in _AU_TOKENS):
        return True
    if any(_contains_token(loc_l, abbr) for abbr in _AU_STATE_ABBREV):
        return True
    return False


def _location_has_explicit_au(loc_l: str) -> bool:
    if any(_contains_token(loc_l, token) for token in _AU_EXPLICIT_TOKENS):
        return True
    if any(
        _contains_token(loc_l, abbr) for abbr in _AU_UNAMBIGUOUS_STATE_ABBREV
    ):
        return True
    return False


def _is_apac_location(loc_l: str) -> bool:
    return any(_contains_token(loc_l, token) for token in _APAC_LOCATION_TOKENS)


def _location_is_us_explicit(text: str) -> bool:
    original = text or ""
    text_l = original.lower()
    if not text_l:
        return False
    if any(
        _contains_token(text_l, token)
        for token in (
            "us",
            "u.s.",
            "u.s.a.",
            "usa",
            "united states",
            "united states of america",
        )
    ):
        return True
    if _US_STATE_NAME_RE.search(text_l):
        return True
    if _US_STATE_ABBREV_RE.search(text_l):
        return True
    if _US_STATE_ABBREV_SPACE_RE.search(original):
        return True
    return False


def _location_has_foreign(loc_l: str) -> bool:
    original = loc_l or ""
    text_l = original.lower()
    iso_prefix = re.match(r"^\s*([a-z]{2})\s*[-–—:]", text_l)
    if iso_prefix and iso_prefix.group(1).upper() != "AU":
        return True
    if any(_contains_token(text_l, token) for token in _FOREIGN_LOCATION_TOKENS):
        return True
    if _US_STATE_NAME_RE.search(text_l):
        return True
    if _US_STATE_ABBREV_RE.search(text_l):
        return True
    if _US_STATE_ABBREV_SPACE_RE.search(original):
        return True
    return False


_BENEFIT_BOILERPLATE_RE = re.compile(
    r"\b(?:benefits?|medical|health(?:\s*care|\s*insurance|\s*cover)?|dental|vision|"
    r"insurance|401k|401\(k\)|pension|perks?|parental\s+leave|paid\s+leave|"
    r"annual\s+leave|wellness|stipend|allowance|equity|stock\s+options?|discounts?|"
    r"available\s+(?:for|to)|eligib(?:le|ility)\s+for)\b",
    re.IGNORECASE,
)

_RESTRICTION_STRONG_CUE_RE = re.compile(
    r"\b(?:only\s+open\s+to|open\s+(?:only\s+)?to|only\s+available\s+to|"
    r"only\s+(?:candidates?|applicants?|residents?|citizens?)|"
    r"candidates?\s+must|applicants?\s+must|"
    r"candidates?\s+(?:based|located|residing|living)\s+in|"
    r"applicants?\s+(?:based|located|residing|living)\s+in|"
    r"must\s+(?:be\s+|currently\s+)?(?:reside|live|be\s+based|be\s+located|work)|"
    r"must\s+(?:currently\s+)?(?:reside|live|be\s+based|be\s+located)|"
    r"must\s+be\s+(?:a\s+)?(?:resident|citizen)s?\s+of|"
    r"role\s+(?:is\s+)?(?:based|located|open\s+only)|"
    r"position\s+(?:is\s+)?(?:based|located)|job\s+(?:is\s+)?(?:based|located)|"
    r"authori[sz]ed\s+to\s+work|eligible\s+to\s+work|work\s+authori[sz]ation|"
    r"right\s+to\s+work|work\s+rights?|restricted\s+to|limited\s+to|"
    r"only\s+consider(?:ing)?|"
    r"candidates?\s+(?:must|need\s+to|should)\s+(?:reside|live|be\s+based)|"
    r"located\s+in|based\s+in)\b",
    re.IGNORECASE,
)


def _sentence_around(text: str, start: int, end: int) -> str:
    left = 0
    for boundary in re.finditer(r"[.!?](?:\s|$)|\n{2,}", text[:start]):
        left = boundary.end()
    nxt = re.search(r"[.!?](?:\s|$)|\n{2,}", text[end:])
    right = end + nxt.end() if nxt else len(text)
    return text[left:right]


def _description_restriction_applies(clause: str, *, explicit_au: bool = False) -> bool:
    # Description-level explicit country restrictions are conflicts with an
    # Australian location field rather than being suppressed by it.
    _ = explicit_au
    if not clause:
        return False
    strong = bool(_RESTRICTION_STRONG_CUE_RE.search(clause))
    if _BENEFIT_BOILERPLATE_RE.search(clause) and not strong:
        return False
    return True


def _check_geo_eligibility(raw: RawJob, desc: str) -> str | None:
    location = (raw.location or "").strip()
    loc_l = location.lower()
    desc_l = (desc or "").lower()
    explicit_au = _location_has_explicit_au(loc_l)

    # ISO 3166-1 alpha-2 country prefix: only AU is acceptable.
    iso_prefix = re.match(r"^\s*([A-Za-z]{2})\s*[-–—:]", location)
    if iso_prefix and iso_prefix.group(1).upper() != "AU":
        return "geo_location_ineligible: non-AU country prefix"

    # Explicit candidate location restrictions in the location field.
    for pattern in _COUNTRY_RESTRICTION_PATTERNS:
        match = pattern.search(loc_l)
        if match:
            matched_text = match.group(0)
            if re.search(
                r"\b(?:us|u\.s\.?|usa|united\s+states)\b", matched_text, re.IGNORECASE
            ):
                return "geo_location_ineligible: US-only or must-reside-in-US restriction"
            return "geo_location_ineligible: non-AU country restriction"

    if loc_l and not explicit_au:
        remote_country = _LOC_REMOTE_COUNTRY_RE.search(loc_l)
        if remote_country:
            matched = remote_country.group(0).lower()
            if not (
                raw.remote_mode == RemoteMode.REMOTE
                and _is_apac_location(matched)
            ):
                return "geo_location_ineligible: remote role restricted to non-AU country"

    # Candidate location restrictions in the description.  Skip benefits /
    # insurance boilerplate (e.g. "Available for US & UK only"), and when the
    # location already explicitly names Australia only honor strong
    # candidate/role-restriction sentences.
    for pattern in _COUNTRY_RESTRICTION_PATTERNS:
        for match in pattern.finditer(desc_l):
            clause = _sentence_around(desc_l, match.start(), match.end())
            if not _description_restriction_applies(clause, explicit_au=explicit_au):
                continue
            matched_text = match.group(0)
            if re.search(
                r"\b(?:us|u\.s\.?|usa|united\s+states)\b", matched_text, re.IGNORECASE
            ):
                return "geo_location_ineligible: US-only or must-reside-in-US restriction"
            return "geo_location_ineligible: non-AU country restriction"

    if not loc_l:
        return None

    foreign_loc = _location_has_foreign(location)
    au_loc = _location_has_au(loc_l)

    if explicit_au:
        return None
    if au_loc and not foreign_loc:
        return None
    if au_loc and foreign_loc:
        # Allow only when an AU-only co-listed component is separated by ; or |.
        for component in re.split(r"[;|]", location):
            comp = component.strip().lower()
            if not comp:
                continue
            if _location_has_au(comp) and not _location_has_foreign(comp):
                return None
        return "geo_location_ineligible: non-AU onsite/remote location"
    if foreign_loc:
        # APAC/NZ fully-remote roles are occasionally open to Australia-based
        # candidates; there must be no explicit country "only" restriction
        # (already filtered above / in description).
        if raw.remote_mode == RemoteMode.REMOTE and _is_apac_location(loc_l):
            return None
        return "geo_location_ineligible: non-AU onsite/remote location"

    global_remote_loc = any(
        _contains_token(loc_l, token) for token in _GLOBAL_REMOTE_TOKENS
    )
    if global_remote_loc:
        return None

    # Unknown non-empty location: fail closed for onsite roles.  Remote mode is
    # allowed only when the location itself says remote/global/APAC-remote.
    remote_text = bool(
        re.search(
            r"\b(?:fully\s+remote|100%\s+remote|remote\s+(?:position|role|job|work)|"
            r"work\s+from\s+home|wfh|telecommute|worldwide|anywhere)\b",
            loc_l,
        )
    )
    if raw.remote_mode == RemoteMode.REMOTE or remote_text:
        return None
    return "geo_location_ineligible: non-AU onsite location"


_CURRENCY_TOKEN = r"(?:au\$|a\$|us\$|aud(?:\s*\$)?|usd(?:\s*\$)?|\$)"
_MONEY_AMOUNT = r"(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*[kK]?"


def _currency_from_blob(cur_blob: str) -> str | None:
    blob = re.sub(r"\s+", "", (cur_blob or "").lower())
    if not blob:
        return None
    if "aud" in blob or "au$" in blob or "a$" in blob:
        return "AUD"
    if "usd" in blob or "us$" in blob:
        return "USD"
    return None


def _parse_amount(raw_amount: str) -> float:
    text = (raw_amount or "").strip().lower().replace(",", "")
    multiplier = 1.0
    if text.endswith("k"):
        multiplier = 1000.0
        text = text[:-1].strip()
    return float(text) * multiplier


def _default_bare_currency(
    *,
    lane: RoleLane,
    is_remote: bool,
    au_loc: bool,
    profile_is_au: bool = False,
    role_au_eligible: bool = True,
    us_explicit: bool = False,
) -> str:
    if us_explicit:
        return "USD"
    if au_loc:
        return "AUD"
    if profile_is_au and role_au_eligible:
        return "AUD"
    if lane == RoleLane.AI_EVAL_GIG:
        return "USD"
    if is_remote:
        return "USD"
    return "AUD"


def _parse_text_pay_candidates(
    desc: str,
    *,
    lane: RoleLane,
    is_remote: bool,
    au_loc: bool,
    bare_currency: str | None = None,
) -> list[tuple[float, str, str]]:
    """Extract simple pay mentions from description text.

    Returns list of (amount, period, currency).  For ranges the lower bound is
    returned so an inflated upper bound cannot hide a below-floor offer.
    """
    candidates: list[tuple[float, str, str]] = []
    if bare_currency is None:
        bare_currency = _default_bare_currency(
            lane=lane, is_remote=is_remote, au_loc=au_loc
        )

    def resolve_currency(cur_blob: str) -> str:
        return _currency_from_blob(cur_blob) or bare_currency

    hourly_amount = r"\d{1,4}(?:\.\d+)?"
    hourly_re = re.compile(
        rf"(?<![a-z0-9])(?:(?P<cur1>{_CURRENCY_TOKEN})\s*)?"
        rf"(?P<low>{hourly_amount})"
        rf"(?:\s*(?:-|–|—|to)\s*(?:{_CURRENCY_TOKEN}\s*)?"
        rf"(?P<high>{hourly_amount}))?"
        rf"\s*(?P<cur2>usd|aud|dollars?)?\s*(?:/|\bper\b)\s*(?:hour|hr|h)\b",
        re.IGNORECASE,
    )
    for m in hourly_re.finditer(desc or ""):
        cur_blob = " ".join(filter(None, [m.group("cur1"), m.group("cur2")]))
        cur = resolve_currency(cur_blob)
        try:
            amount = _parse_amount(m.group("low"))
        except (TypeError, ValueError):
            continue
        candidates.append((amount, "hourly", cur))

    period_re = re.compile(
        rf"(?<![a-z0-9])(?:(?P<cur1>{_CURRENCY_TOKEN})\s*)?"
        rf"(?P<low>{_MONEY_AMOUNT})"
        rf"(?:\s*(?:-|–|—|to)\s*(?:{_CURRENCY_TOKEN}\s*)?"
        rf"(?P<high>{_MONEY_AMOUNT}))?"
        rf"\s*(?P<cur2>usd|aud|dollars?)?\s*(?:/|\bper\b)\s*"
        rf"(?P<period>week|wk|month|mo)\b",
        re.IGNORECASE,
    )
    for m in period_re.finditer(desc or ""):
        period_token = (m.group("period") or "").lower()
        period = "weekly" if period_token.startswith(("week", "wk")) else "monthly"
        cur_blob = " ".join(filter(None, [m.group("cur1"), m.group("cur2")]))
        cur = resolve_currency(cur_blob)
        try:
            amount = _parse_amount(m.group("low"))
        except (TypeError, ValueError):
            continue
        candidates.append((amount, period, cur))

    annual_re = re.compile(
        rf"(?<![a-z0-9])(?:(?P<cur1>{_CURRENCY_TOKEN})\s*)?"
        rf"(?P<low>{_MONEY_AMOUNT})"
        rf"(?:\s*(?:-|–|—|to)\s*(?:{_CURRENCY_TOKEN}\s*)?"
        rf"(?P<high>{_MONEY_AMOUNT}))?"
        rf"\s*(?P<cur2>usd|aud|dollars?)?\s*(?:/|\bper\b)\s*(?:year|annum|yr)\b",
        re.IGNORECASE,
    )
    for m in annual_re.finditer(desc or ""):
        cur_blob = " ".join(filter(None, [m.group("cur1"), m.group("cur2")]))
        cur = resolve_currency(cur_blob)
        try:
            amount = _parse_amount(m.group("low"))
        except (TypeError, ValueError):
            continue
        candidates.append((amount, "yearly", cur))

    return candidates


def _infer_currency(
    raw: RawJob,
    desc: str,
    *,
    lane: RoleLane,
    is_remote: bool,
    au_loc: bool,
    profile_is_au: bool = False,
    role_au_eligible: bool = True,
    us_explicit: bool | None = None,
) -> str:
    cur = (raw.salary_currency or "").strip().upper().replace(" ", "")
    if cur and cur not in {"$", "DOLLAR", "DOLLARS"}:
        if cur.startswith("AUD") or cur in {"AU$", "A$", "$A"}:
            return "AUD"
        if cur.startswith("USD") or cur in {"US$", "$US"}:
            return "USD"
        return cur
    if us_explicit is None:
        us_explicit = _location_is_us_explicit(raw.location or "")
    return _default_bare_currency(
        lane=lane,
        is_remote=is_remote,
        au_loc=au_loc,
        profile_is_au=profile_is_au,
        role_au_eligible=role_au_eligible,
        us_explicit=us_explicit,
    )


def _check_pay_floor_details(
    raw: RawJob,
    desc: str,
    lane: RoleLane,
    cfg: RuntimeConfig,
) -> tuple[str | None, bool, list[str]]:
    """Return (reject_reason_or_none, pay_was_stated, warning_flags)."""
    floors = cfg.rubric.get("pay_floors", {}) or {}
    au_hourly = float(floors.get("au_hourly_aud_min", 26.0))
    au_annual = float(floors.get("au_annual_aud_min", 55000.0))
    remote_hourly = float(floors.get("remote_hourly_usd_min", 18.0))
    ai_eval_hourly = float(floors.get("ai_eval_hourly_usd_min", 25.0))

    loc_raw = raw.location or ""
    loc_l = loc_raw.lower()
    au_loc = _location_has_au(loc_l)
    is_remote = raw.remote_mode == RemoteMode.REMOTE or bool(
        re.search(r"\b(?:remote|work\s+from\s+home|wfh|anywhere|worldwide)\b", loc_l)
    )
    profile = _load_profile_safe(cfg)
    profile_country = str(getattr(profile, "country", "") or "").strip().lower()
    profile_is_au = profile_country in {"au", "aus", "australia"} or "australia" in profile_country
    us_explicit = _location_is_us_explicit(loc_raw)
    role_au_eligible = _check_geo_eligibility(raw, desc) is None
    bare_currency = _default_bare_currency(
        lane=lane,
        is_remote=is_remote,
        au_loc=au_loc,
        profile_is_au=profile_is_au,
        role_au_eligible=role_au_eligible,
        us_explicit=us_explicit,
    )

    candidates: list[tuple[float, str, str]] = []
    vals = [float(v) for v in (raw.salary_min, raw.salary_max) if v is not None and float(v) > 0]
    period_raw = (raw.salary_period or "").strip().lower()
    if vals:
        if any(token in period_raw for token in ("hour", "hr")) or period_raw == "h":
            period = "hourly"
        elif any(token in period_raw for token in ("day", "daily")):
            period = "daily"
        elif any(token in period_raw for token in ("week", "wk", "weekly")):
            period = "weekly"
        elif any(token in period_raw for token in ("month", "monthly")):
            period = "monthly"
        elif any(token in period_raw for token in ("year", "annual", "annum", "yr")):
            period = "yearly"
        elif re.search(r"\b(?:per\s+hour|hourly|/hr)\b", desc, re.IGNORECASE):
            period = "hourly"
        elif re.search(r"\b(?:per\s+week|weekly|/week|/wk)\b", desc, re.IGNORECASE):
            period = "weekly"
        elif re.search(r"\b(?:per\s+month|monthly|/month)\b", desc, re.IGNORECASE):
            period = "monthly"
        elif re.search(r"\b(?:per\s+annum|annually|yearly|/year|per\s+year)\b", desc, re.IGNORECASE):
            period = "yearly"
        elif max(vals) >= 10000:
            period = "yearly"
        elif max(vals) <= 200:
            period = "hourly"
        else:
            period = "unknown"
        currency = _infer_currency(
            raw,
            desc,
            lane=lane,
            is_remote=is_remote,
            au_loc=au_loc,
            profile_is_au=profile_is_au,
            role_au_eligible=role_au_eligible,
            us_explicit=us_explicit,
        )
        # Always compare the lower bound of a salary range so a lowball range
        # cannot hide behind an inflated upper bound.
        candidates.append((min(vals), period, currency))
    else:
        candidates.extend(
            _parse_text_pay_candidates(
                desc,
                lane=lane,
                is_remote=is_remote,
                au_loc=au_loc,
                bare_currency=bare_currency,
            )
        )

    pay_stated = bool(candidates)

    def to_hourly(amt: float, per: str) -> float:
        if per == "hourly":
            return amt
        if per == "daily":
            return amt / 8.0
        if per == "weekly":
            return amt / 38.0
        if per == "monthly":
            return amt / (1976.0 / 12.0)
        if per == "yearly":
            return amt / 1976.0
        return amt

    def to_annual(amt: float, per: str) -> float:
        if per == "yearly":
            return amt
        if per == "monthly":
            return amt * 12.0
        if per == "weekly":
            return amt * 52.0
        return to_hourly(amt, per) * 1976.0

    warnings: list[str] = []
    unsupported_currencies: set[str] = set()
    for amount, period, currency in candidates:
        if period == "unknown":
            continue

        hourly = to_hourly(amount, period)

        if lane == RoleLane.AI_EVAL_GIG and currency in {"AUD", "USD"}:
            hourly_usd = hourly / 1.5 if currency == "AUD" else hourly
            if hourly_usd < ai_eval_hourly:
                return (
                    f"pay_below_floor: AI eval gig ~US${hourly_usd:.2f}/hr below strict "
                    f"US${ai_eval_hourly:.0f}/hr minimum"
                ), True, warnings
            continue

        if currency not in {"AUD", "USD"}:
            unsupported_currencies.add(str(currency or "UNKNOWN"))
            continue

        if currency == "USD":
            if is_remote:
                if hourly < remote_hourly:
                    return (
                        f"pay_below_floor: remote hourly ~US${hourly:.2f} below "
                        f"US${remote_hourly:.0f}/hr minimum"
                    ), True, warnings
            else:
                if hourly * 1.5 < au_hourly:
                    return (
                        f"pay_below_floor: hourly ~A${hourly * 1.5:.2f} below "
                        f"A${au_hourly:.0f}/hr minimum"
                    ), True, warnings
        elif currency == "AUD":
            if period in {"yearly", "monthly", "weekly"}:
                annual = to_annual(amount, period)
                if annual < au_annual:
                    return (
                        f"pay_below_floor: AU annual salary {annual:.0f} below "
                        f"{au_annual:.0f} AUD minimum"
                    ), True, warnings
                continue
            if hourly < au_hourly:
                return (
                    f"pay_below_floor: hourly A${hourly:.2f} below A${au_hourly:.0f}/hr minimum"
                ), True, warnings

    for currency in sorted(unsupported_currencies):
        safe_currency = re.sub(r"[^A-Za-z0-9._-]", "", currency)[:20] or "UNKNOWN"
        warnings.append(f"pay_currency_unsupported:{safe_currency}")

    return None, pay_stated, warnings


def _check_pay_floor(
    raw: RawJob,
    desc: str,
    lane: RoleLane,
    cfg: RuntimeConfig,
) -> tuple[str | None, bool]:
    """Return (reject_reason_or_none, pay_was_stated)."""
    reason, stated, _warnings = _check_pay_floor_details(raw, desc, lane, cfg)
    return reason, stated


def _determine_submission_tier(raw: RawJob) -> SubmissionTier:
    url = (raw.url or "").lower()
    apply_url = (raw.apply_url or "").lower()
    ats_vendor = (raw.ats_vendor or "").lower()
    source_kind = (raw.source_kind or "").lower()
    ats_slug = (raw.ats_slug or "").lower()
    blob = " ".join([url, apply_url, ats_vendor, ats_slug])

    if (
        url.startswith("mailto:")
        or apply_url.startswith("mailto:")
        or "mailto:" in url
        or "mailto:" in apply_url
        or ats_vendor in {"email", "direct_email"}
    ):
        return SubmissionTier.TIER1_EMAIL
    if any(token in blob for token in ("greenhouse", "lever", "ashby")):
        return SubmissionTier.TIER2_ATS_PREFILL
    if ats_vendor in {"greenhouse", "lever", "ashby"}:
        return SubmissionTier.TIER2_ATS_PREFILL
    if "email" in source_kind or source_kind in {"email", "imap"}:
        return SubmissionTier.TIER1_EMAIL
    return SubmissionTier.TIER3_HUMAN_PACK


def _load_profile_safe(cfg: RuntimeConfig) -> Any:
    try:
        return cfg.load_profile()
    except Exception:
        return None


def _norm_phrase(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


# ---------------------------------------------------------------------------
# Engagement type (ABN contractor vs PAYG/TFN employee)
# ---------------------------------------------------------------------------

_CONTRACTOR_CUE_PATTERNS = [
    re.compile(r"\bindependent\s+contractors?\b", re.IGNORECASE),
    re.compile(r"\bsub[\s-]?contractors?\b", re.IGNORECASE),
    re.compile(r"\bcontractors?\b", re.IGNORECASE),
    re.compile(r"\bsole\s+trader\b", re.IGNORECASE),
    re.compile(r"\baustralian\s+business\s+number\b", re.IGNORECASE),
    re.compile(r"\babn\b", re.IGNORECASE),
    re.compile(r"\bno\s+(?:superannuation|super)\b", re.IGNORECASE),
    re.compile(r"\bwithout\s+(?:superannuation|super|paid\s+leave)\b", re.IGNORECASE),
    re.compile(
        r"\b(?:submit|send|issue|provide|raise)\s+(?:an?\s+|your\s+|monthly\s+)?invoices?\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\binvoice\s+(?:basis|for\s+(?:your\s+)?(?:hours|work|services)|monthly|weekly)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bpaid\s+(?:on|by|via)\s+invoice\b", re.IGNORECASE),
    re.compile(
        r"(?<!process\s)(?<!processing\s)(?<!pay\s)(?<!paying\s)(?<!manage\s)"
        r"(?<!managing\s)(?<!handle\s)(?<!handling\s)(?<!reconcile\s)"
        r"(?<!reconciling\s)\binvoices?\b"
        r"(?!\s+(?:processing|payable|receivable|management|reconciliation))",
        re.IGNORECASE,
    ),
    re.compile(r"\bown\s+(?:equipment|computer|laptop|device)\b", re.IGNORECASE),
    re.compile(r"\bset\s+your\s+own\s+hours\b", re.IGNORECASE),
    re.compile(
        r"\b(?:paid|payments?|payouts?)\s+(?:via|through|by)\s+(?:stripe|wise|paypal)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bcontractor\s+(?:role|position|agreement|basis|engagement)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bas\s+an?\s+(?:independent\s+)?contractor\b", re.IGNORECASE),
]

_EMPLOYEE_CUE_PATTERNS = [
    re.compile(r"\bpayg\b", re.IGNORECASE),
    re.compile(r"\b(?:tfn|tax\s+file\s+number)\b", re.IGNORECASE),
    re.compile(r"\bsuperannuation\b", re.IGNORECASE),
    re.compile(r"\bsuper\s+guarantee\b", re.IGNORECASE),
    re.compile(r"\b(?:11\.5|12(?:\.0)?)\s*%\s*super(?:annuation)?\b", re.IGNORECASE),
    re.compile(
        r"\b(?:salary|wage|package|pay)\s+plus\s+super(?:annuation)?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bplus\s+super(?:annuation)?\b", re.IGNORECASE),
    re.compile(r"\+\s*super(?:annuation)?\b", re.IGNORECASE),
    re.compile(r"\bcasual\s+loading\b", re.IGNORECASE),
    re.compile(r"\bleave\s+entitlements?\b", re.IGNORECASE),
    re.compile(r"\b(?:annual|paid|sick|personal)\s+leave\b", re.IGNORECASE),
    re.compile(r"\bemployer\s+of\s+record\b", re.IGNORECASE),
    re.compile(r"\bagency\s+payroll\b", re.IGNORECASE),
    re.compile(r"\bemployee\s+(?:role|position|contract|engagement)\b", re.IGNORECASE),
    re.compile(
        r"\b(?:full[\s-]?time|part[\s-]?time|permanent)\s+"
        r"(?:employee|employment|position|role)\b",
        re.IGNORECASE,
    ),
]

_CONTRACTOR_PLATFORM_NAMES = (
    "dataannotation",
    "data annotation",
    "outlier",
    "mercor",
    "alignerr",
    "micro1",
    "prolific",
    "meridial",
    "turing",
    "invisible technologies",
)
_EMPLOYEE_PLATFORM_NAMES = (
    "hatch",
    "hays",
    "randstad",
    "robert half",
    "hudson",
    "michael page",
    "people2people",
)

_NEGATED_CUE_PREFIX_RE = re.compile(
    r"(?:^|\b)(?:no|not|without|non)\b(?:\s+\w+){0,2}\s*$",
    re.IGNORECASE,
)


def _has_unnegated_cue(text: str, patterns: list[re.Pattern[str]]) -> bool:
    for pattern in patterns:
        for match in pattern.finditer(text):
            prefix = text[max(0, match.start() - 32) : match.start()]
            if _NEGATED_CUE_PREFIX_RE.search(prefix):
                continue
            return True
    return False


def _detect_engagement_type(raw: RawJob, desc: str) -> str:
    """Detect engagement type: contractor_abn | employee_tfn | unknown.

    Explicit ad text (ABN/independent contractor/invoice/no super vs
    PAYG/TFN/superannuation/casual loading) overrides known platform
    defaults.  Contractor is not a hard block; it is surfaced in warning
    flags so outbox alerts can show [CONTRACTOR · ABN] vs [EMPLOYEE · TFN].
    """
    text = "\n".join(
        part
        for part in [raw.title or "", raw.employment_type or "", desc or ""]
        if part
    )
    contractor_explicit = _has_unnegated_cue(text, _CONTRACTOR_CUE_PATTERNS)
    employee_explicit = _has_unnegated_cue(text, _EMPLOYEE_CUE_PATTERNS)
    if contractor_explicit and not employee_explicit:
        return "contractor_abn"
    if employee_explicit and not contractor_explicit:
        return "employee_tfn"
    if contractor_explicit and employee_explicit:
        return "unknown"

    company_norm = _norm_phrase(raw.company or "")
    for name in _CONTRACTOR_PLATFORM_NAMES:
        if _keyword_in_norm(_norm_phrase(name), company_norm):
            return "contractor_abn"
    for name in _EMPLOYEE_PLATFORM_NAMES:
        if _keyword_in_norm(_norm_phrase(name), company_norm):
            return "employee_tfn"
    return "unknown"


# ---------------------------------------------------------------------------
# Tier 0 evaluation
# ---------------------------------------------------------------------------


def evaluate_tier0(
    raw: RawJob,
    cfg: RuntimeConfig,
    *,
    repost_count: int = 0,
) -> Tier0Result:
    """Run all deterministic Tier 0 gates and return a Tier0Result."""
    now = datetime.now(timezone.utc)
    profile = _load_profile_safe(cfg)
    rubric = cfg.rubric or {}
    tier0_cfg = rubric.get("tier0_filters", {}) or {}
    thresholds = rubric.get("thresholds", {}) or {}
    scam_hard_block = int(thresholds.get("scam_hard_block", 65))

    integrity = scan_untrusted_text(raw.description_text or "", raw.description_html)
    desc = integrity.sanitized_text
    if not desc and raw.description_html:
        desc = scan_untrusted_text("", raw.description_html).sanitized_text

    title = raw.title or ""
    company = raw.company or ""
    reasoning: list[str] = []
    warnings: list[str] = []

    # --- Hard invalid records --------------------------------------------
    if not title.strip():
        reasoning.append("invalid_title")
    if not company.strip():
        reasoning.append("invalid_company")
    if not (raw.url or "").strip():
        reasoning.append("invalid_url")
    deadline = _parse_deadline_dt(raw.deadline_at, profile)
    if deadline is not None and deadline <= now:
        reasoning.append("expired_deadline")

    combined_text = "\n".join(
        part
        for part in [
            title,
            company,
            raw.location or "",
            raw.employment_type or "",
            raw.seniority or "",
            desc,
        ]
        if part
    )
    combined_norm = _norm_phrase(combined_text)

    # --- Non-target title gate (0 tokens, title only) ---------------------
    non_target_patterns = tier0_cfg.get("non_target_title_patterns", []) or []
    for pattern in non_target_patterns:
        try:
            rx = re.compile(str(pattern), re.IGNORECASE)
        except re.error:
            continue
        match = rx.search(title)
        if match:
            reasoning.append(
                f"non_target_title: {match.group(0).strip().lower()}"
            )
            break

    # --- Role lane -------------------------------------------------------
    role_lane = classify_role_lane(title, desc, raw.remote_mode, cfg)

    # --- Unclassified role-lane guardrail --------------------------------
    if role_lane == RoleLane.UNCLASSIFIED:
        fallback_cfg = tier0_cfg.get("unclassified_fallback", {}) or {}
        strong_terms = [
            str(term)
            for term in (fallback_cfg.get("strong_title_terms", []) or [])
            if str(term).strip()
        ]
        skill_terms = [
            str(term)
            for term in (fallback_cfg.get("skill_terms", []) or [])
            if str(term).strip()
        ]
        try:
            min_skill_hits = int(fallback_cfg.get("min_skill_hits", 2))
        except (TypeError, ValueError):
            min_skill_hits = 2
        title_norm = _norm_phrase(title)
        jd_norm = _norm_phrase(title + "\n" + desc)
        strong_title_hit = any(
            _term_prefix_in(term, title_norm) for term in strong_terms
        )
        skill_hits = sum(
            1
            for term in skill_terms
            if _keyword_in_norm(_norm_phrase(term), jd_norm)
        )
        if not strong_title_hit or skill_hits < min_skill_hits:
            reasoning.append(
                "unclassified_off_target: role_lane unclassified "
                f"(title_signal={strong_title_hit}, "
                f"skill_hits={skill_hits}/{min_skill_hits})"
            )

    # --- Seniority disqualifiers ----------------------------------------
    reject_patterns = tier0_cfg.get("reject_title_patterns", []) or []
    matched_terms: list[str] = []
    fund_manager_title = bool(
        re.search(r"\bfund\s+manager\b", title, re.IGNORECASE)
    )
    for pattern in reject_patterns:
        try:
            rx = re.compile(str(pattern), re.IGNORECASE)
        except re.error:
            continue
        for field_name, field_value in (
            ("title", title),
            ("seniority", raw.seniority or ""),
        ):
            for match in rx.finditer(field_value):
                if (
                    field_name == "title"
                    and match.group(0).strip().lower() == "manager"
                    and fund_manager_title
                ):
                    continue
                matched_terms.append(
                    f"{field_name}:{match.group(0).strip().lower()}"
                )
                break
    if not matched_terms:
        seniority_norm = (raw.seniority or "").strip().lower()
        if seniority_norm in _SENIORITY_FALLBACK and not (
            seniority_norm == "manager" and fund_manager_title
        ):
            matched_terms.append(f"seniority:{seniority_norm}")
    if matched_terms:
        reasoning.append("seniority_title: " + ", ".join(dict.fromkeys(matched_terms)))

    max_years = int(tier0_cfg.get("max_required_years_experience", 3))
    required_years = _extract_required_years(title + "\n" + (raw.seniority or "") + "\n" + desc)
    excess_years = sorted(y for y in required_years if y > max_years)
    if excess_years:
        reasoning.append(
            f"seniority_experience_requirement: {excess_years[-1]}+ years "
            f"(max {max_years} allowed)"
        )

    # --- Work-rights eligibility ----------------------------------------
    work_rights = str(getattr(profile, "work_rights", "au_citizen_pr") or "au_citizen_pr").lower()
    if work_rights in {"student_visa", "temp_visa"}:
        for pattern in _WORK_RIGHT_PATTERNS:
            hit = None
            for m in pattern.finditer(combined_text):
                if not _is_negated_requirement(combined_text, m.start(), m.end()):
                    hit = m
                    break
            if hit is not None:
                reasoning.append(
                    f"work_rights_ineligible: requires '{hit.group(0).strip()}' "
                    f"({work_rights})"
                )
                break

    # --- Geographic / remote eligibility --------------------------------
    geo_reason = _check_geo_eligibility(raw, desc)
    if geo_reason:
        reasoning.append(geo_reason)

    # --- Blocked organizations / deal-breakers / excluded companies -----
    blocked_orgs = [
        str(org).strip().lower()
        for org in (tier0_cfg.get("blocked_organizations", []) or [])
        if str(org).strip()
    ]
    company_norm = _norm_phrase(company)
    for org in blocked_orgs:
        org_norm = _norm_phrase(org)
        if org_norm and _keyword_in_norm(org_norm, company_norm):
            reasoning.append(f"blocked_organization: {org}")

    if profile is not None:
        for excluded in getattr(profile, "excluded_companies", []) or []:
            ex_norm = _norm_phrase(str(excluded))
            if ex_norm and _keyword_in_norm(ex_norm, company_norm):
                reasoning.append(f"excluded_company: {excluded}")
                break
        for breaker in getattr(profile, "deal_breakers", []) or []:
            phrase = _norm_phrase(str(breaker))
            if phrase and phrase in combined_norm:
                reasoning.append(f"deal_breaker: {breaker}")

    # --- Scam signals ----------------------------------------------------
    scam_risk, scam_flags, hard_block = score_scam_signals(raw, cfg)
    warnings.extend(scam_flags)
    if hard_block or scam_risk >= scam_hard_block:
        if scam_flags:
            for flag in scam_flags:
                reasoning.append(f"scam_hard_block: {flag}")
        else:
            reasoning.append("scam_hard_block")

    # --- Pay floor -------------------------------------------------------
    pay_reason, pay_stated, pay_warnings = _check_pay_floor_details(
        raw, desc, role_lane, cfg
    )
    if pay_reason:
        reasoning.append(pay_reason)
    warnings.extend(pay_warnings)
    if not pay_stated:
        warnings.append("pay_not_stated")

    # --- Engagement type (ABN contractor vs TFN employee) ---------------
    engagement_type = _detect_engagement_type(raw, desc)
    warnings.append(f"engagement:{engagement_type}")

    # --- Freshness / ghost risk -----------------------------------------
    payload = raw.raw_payload if isinstance(raw.raw_payload, dict) else {}
    first_seen_payload = payload.get("first_seen_at")
    freshness_cfg = tier0_cfg.get("freshness", {}) or {}
    freshness_score, priority_band = compute_freshness_score(
        raw.posted_at,
        first_seen_payload,
        title=title,
        role_lane=role_lane,
        p3_decay_days=_cfg_float(freshness_cfg, "p3_decay_days", 42.0),
        p3_floor=_cfg_float(freshness_cfg, "p3_floor", 15.0),
        p3_full_stale_days=_cfg_float(freshness_cfg, "p3_full_stale_days", 90.0),
        grad_program_grace_days=_cfg_float(
            freshness_cfg, "grad_program_grace_days", 60.0
        ),
        grad_program_floor=_cfg_float(freshness_cfg, "grad_program_floor", 35.0),
    )

    timestamps = [
        dt
        for dt in (_parse_dt(raw.posted_at), _parse_dt(first_seen_payload))
        if dt is not None
    ]
    if timestamps:
        age_days = max(0.0, (now - min(timestamps)).total_seconds() / 86400.0)
    else:
        age_days = 0.0
    ghost_risk, ghost_flags = compute_ghost_risk(
        repost_count=repost_count,
        age_days=age_days,
        is_direct_employer=bool(raw.is_direct_employer),
        description_text=desc,
        applicant_count=raw.applicant_count,
    )
    warnings.extend(ghost_flags)

    # --- Integrity -------------------------------------------------------
    if integrity.flagged:
        warnings.append("integrity_flagged")
        warnings.extend(f"integrity:{flag}" for flag in integrity.flags)

    # --- Submission tier -------------------------------------------------
    submission_tier = _determine_submission_tier(raw)

    # --- Legitimacy tier -------------------------------------------------
    if hard_block or scam_risk >= scam_hard_block:
        legitimacy = LegitimacyTier.SCAM_BLOCKED
    elif integrity.severity in {"high", "critical"}:
        legitimacy = LegitimacyTier.SUSPICIOUS
    elif scam_risk >= 45 or ghost_risk >= 70:
        legitimacy = LegitimacyTier.SUSPICIOUS
    elif integrity.flagged or scam_risk >= 20 or ghost_risk >= 45:
        legitimacy = LegitimacyTier.CAUTION
    else:
        legitimacy = LegitimacyTier.LIKELY_LEGIT

    reject_reasons = list(dict.fromkeys(reasoning))
    warning_flags = list(dict.fromkeys(warnings))

    return Tier0Result(
        passed=not reject_reasons,
        reject_reasons=reject_reasons,
        warning_flags=warning_flags,
        scam_risk=scam_risk,
        ghost_risk=ghost_risk,
        freshness_score=freshness_score,
        priority_band=priority_band,
        role_lane=role_lane,
        submission_tier=submission_tier,
        integrity=integrity,
        legitimacy_tier=legitimacy,
    )
