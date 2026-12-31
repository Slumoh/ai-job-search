"""Evidence-locked CV/cover-letter tailoring, rendering, and mechanical QA."""

from __future__ import annotations

from jobsearch.tailor.claims import verify_tailoring_plan
from jobsearch.tailor.compose import (
    build_deterministic_tailoring_plan,
    extract_jd_keywords,
    render_html_documents,
)
from jobsearch.tailor.pipeline import render_and_qa_job
from jobsearch.tailor.profile import (
    import_cv_file_to_profile,
    import_cv_text_to_profile,
    validate_profile,
)
from jobsearch.tailor.qa import run_document_qa

__all__ = [
    "build_deterministic_tailoring_plan",
    "extract_jd_keywords",
    "import_cv_file_to_profile",
    "import_cv_text_to_profile",
    "render_and_qa_job",
    "render_html_documents",
    "run_document_qa",
    "validate_profile",
    "verify_tailoring_plan",
]
