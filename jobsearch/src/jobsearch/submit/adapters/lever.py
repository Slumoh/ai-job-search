"""Tier 2 deterministic Lever prefill adapter.

Fills text/textarea/select inputs and uploads the resume ONLY. Checkboxes and
radio buttons are NEVER clicked or checked programmatically (avoids triggering
Lever's hCaptcha); skipped choices are listed with recommended values for the
human 1-click submit handoff.
"""

from __future__ import annotations

from typing import Any

from jobsearch.models import SubmissionTier
from jobsearch.submit.adapters.base import AdapterResult, SubmissionAdapter


class LeverAdapter(SubmissionAdapter):
    adapter_name = "lever"
    submission_tier = SubmissionTier.TIER2_ATS_PREFILL
    expected_domains = ["lever.co", "jobs.lever.co"]

    STANDARD_SELECTORS: dict[str, list[str]] = {
        "full_name": [
            "input[name='name']",
            "#name",
        ],
        "email": [
            "input[name='email']",
            "#email",
            "input[type='email']",
        ],
        "phone": [
            "input[name='phone']",
            "#phone",
            "input[type='tel']",
        ],
        "location": [
            "input[name='location']",
            "#location",
            "input[name='city']",
        ],
        "linkedin": [
            "input[name='urls[LinkedIn]']",
            "input[name='linkedin']",
        ],
        "github": [
            "input[name='urls[GitHub]']",
            "input[name='github']",
        ],
        "portfolio": [
            "input[name='urls[Portfolio]']",
            "input[name='portfolio']",
            "input[name='website']",
        ],
        "work_authorization": [
            "select[name='work_authorization']",
            "input[name='work_authorization']",
        ],
        "sponsorship": [
            "select[name='sponsorship']",
            "input[name='sponsorship']",
        ],
        "notice_period": [
            "input[name='notice_period']",
        ],
        "availability": [
            "input[name='availability']",
        ],
        "salary_expectation": [
            "input[name='salary_expectation']",
        ],
        "willing_to_relocate": [
            "select[name='willing_to_relocate']",
            "input[name='willing_to_relocate']",
        ],
    }

    FILE_SELECTORS: list[str] = [
        "input[type='file'][name='resume']",
        "input[name='resume']",
        "input[type='file']",
    ]

    def run(
        self,
        job: dict[str, Any],
        application: dict[str, Any] | None = None,
        *,
        answers: dict[str, str] | None = None,
        documents: dict[str, str] | None = None,
    ) -> AdapterResult:
        return self._execute_prefill(
            job,
            application,
            answers=answers,
            documents=documents,
            standard_selectors=self.STANDARD_SELECTORS,
            file_upload_selectors=self.FILE_SELECTORS,
            allow_react_select=False,
            blur_after=False,
            skip_choice_types=True,
            extra_notes="Lever rule: checkboxes/radios were never clicked programmatically; review recommendations and submit manually.",
        )


__all__ = ["LeverAdapter"]
