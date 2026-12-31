"""Tier 2 deterministic Greenhouse prefill adapter.

Handles hosted and embedded (iframe) Greenhouse application forms, React-Select
character-by-character typing, CV upload, DOM readback verification, and clean
handoff for human 1-click submit. Never solves/bypasses CAPTCHAs and never
clicks the final submit button.
"""

from __future__ import annotations

from typing import Any

from jobsearch.models import SubmissionTier
from jobsearch.submit.adapters.base import AdapterResult, SubmissionAdapter


class GreenhouseAdapter(SubmissionAdapter):
    adapter_name = "greenhouse"
    submission_tier = SubmissionTier.TIER2_ATS_PREFILL
    expected_domains = [
        "greenhouse.io",
        "boards.greenhouse.io",
        "job-boards.greenhouse.io",
        "grnhse.com",
    ]

    STANDARD_SELECTORS: dict[str, list[str]] = {
        "first_name": [
            "#first_name",
            "input[name='first_name']",
            "input[name=\"first_name\"]",
        ],
        "last_name": [
            "#last_name",
            "input[name='last_name']",
            "input[name=\"last_name\"]",
        ],
        "email": [
            "#email",
            "input[name='email']",
            "input[type='email']",
        ],
        "phone": [
            "#phone",
            "input[name='phone']",
            "input[type='tel']",
        ],
        "location": [
            "#location",
            "input[name='location']",
            "input[name='city']",
        ],
        "city": [
            "input[name='city']",
        ],
        "linkedin": [
            "input[name='urls[LinkedIn]']",
            "input[name='linkedin']",
            "input[name='linkedin_url']",
        ],
        "github": [
            "input[name='urls[GitHub]']",
            "input[name='github']",
            "input[name='github_url']",
        ],
        "portfolio": [
            "input[name='urls[Portfolio]']",
            "input[name='portfolio']",
            "input[name='website']",
        ],
        "work_authorization": [
            "#work_authorization",
            "select[name='work_authorization']",
            "input[name='work_authorization']",
        ],
        "sponsorship": [
            "#sponsorship",
            "select[name='sponsorship']",
            "input[name='sponsorship']",
        ],
        "notice_period": [
            "#notice_period",
            "input[name='notice_period']",
        ],
        "availability": [
            "#availability",
            "input[name='availability']",
        ],
        "salary_expectation": [
            "#salary_expectation",
            "input[name='salary_expectation']",
        ],
        "willing_to_relocate": [
            "#willing_to_relocate",
            "select[name='willing_to_relocate']",
            "input[name='willing_to_relocate']",
        ],
    }

    FILE_SELECTORS: list[str] = [
        "#resume",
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
            allow_react_select=True,
            blur_after=False,
            skip_choice_types=True,
            react_select_keys={"work_authorization", "sponsorship", "willing_to_relocate"},
        )


__all__ = ["GreenhouseAdapter"]
