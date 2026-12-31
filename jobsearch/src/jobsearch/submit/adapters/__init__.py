"""Deterministic submission adapters for Tier 2 ATS prefill and Tier 3 packs."""

from jobsearch.submit.adapters.ashby import AshbyAdapter
from jobsearch.submit.adapters.base import (
    STANDARD_CANONICAL_KEYS,
    STANDARD_FIELD_DEFINITIONS,
    AdapterResult,
    SubmissionAdapter,
    select_adapter,
)
from jobsearch.submit.adapters.greenhouse import GreenhouseAdapter
from jobsearch.submit.adapters.human_pack import (
    HumanPackAdapter,
    build_apply_pack,
    build_apply_pack_markdown,
    build_human_pack,
    write_apply_pack,
)
from jobsearch.submit.adapters.lever import LeverAdapter

__all__ = [
    "AdapterResult",
    "SubmissionAdapter",
    "select_adapter",
    "STANDARD_FIELD_DEFINITIONS",
    "STANDARD_CANONICAL_KEYS",
    "GreenhouseAdapter",
    "LeverAdapter",
    "AshbyAdapter",
    "HumanPackAdapter",
    "build_apply_pack_markdown",
    "write_apply_pack",
    "build_human_pack",
    "build_apply_pack",
]
