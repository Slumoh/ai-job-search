"""Staged-autonomy submission package: detectors, answer bank, email, adapters, worker."""

from jobsearch.submit.answer_bank import resolve_form_fields
from jobsearch.submit.detectors import detect_blockers
from jobsearch.submit.email_apply import extract_mailto_address, send_email_application
from jobsearch.submit.worker import run_submission_worker

__all__ = [
    "detect_blockers",
    "resolve_form_fields",
    "extract_mailto_address",
    "send_email_application",
    "run_submission_worker",
]
