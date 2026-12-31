"""Tier 2 deterministic Ashby prefill adapter.

Checks duplicate-company application history first, fills React inputs
sequentially with blur/readback verification, uploads the CV, and hands off for
human review/submit. Never clicks submit or bypasses challenges.
"""

from __future__ import annotations

import re
from typing import Any

from jobsearch.models import SubmissionTier
from jobsearch.submit.adapters.base import AdapterResult, SubmissionAdapter


class AshbyAdapter(SubmissionAdapter):
    adapter_name = "ashby"
    submission_tier = SubmissionTier.TIER2_ATS_PREFILL
    expected_domains = ["ashbyhq.com", "jobs.ashbyhq.com"]

    STANDARD_SELECTORS: dict[str, list[str]] = {
        "full_name": [
            "#_systemfield_name",
            "input[name='_systemfield_name']",
            "input[name='name']",
        ],
        "email": [
            "#_systemfield_email",
            "input[name='_systemfield_email']",
            "input[name='email']",
            "input[type='email']",
        ],
        "phone": [
            "#_systemfield_phone",
            "input[name='_systemfield_phone']",
            "input[name='phone']",
            "input[type='tel']",
        ],
        "location": [
            "#_systemfield_location",
            "input[name='_systemfield_location']",
            "input[name='location']",
        ],
        "linkedin": [
            "#_systemfield_linkedin",
            "input[name='_systemfield_linkedin']",
            "input[name='linkedin']",
            "input[name='urls[LinkedIn]']",
        ],
        "github": [
            "#_systemfield_github",
            "input[name='_systemfield_github']",
            "input[name='github']",
        ],
        "portfolio": [
            "#_systemfield_website",
            "input[name='_systemfield_website']",
            "input[name='website']",
            "input[name='portfolio']",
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
        "#_systemfield_resume",
        "input[type='file'][name='_systemfield_resume']",
        "input[name='_systemfield_resume']",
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
        company_norm = str(job.get("company_norm") or "").strip().lower()
        if not company_norm:
            company_norm = re.sub(r"[^a-z0-9]+", " ", str(job.get("company") or "").lower()).strip()
        autonomy = self.cfg.pipeline.get("autonomy", {}) or {}
        cooldown_days = int(autonomy.get("company_cooldown_days", 30))
        if company_norm and cooldown_days > 0:
            try:
                prior_count = self.store.count_company_applications_since(
                    company_norm, days=cooldown_days
                )
            except Exception:
                prior_count = 0
            if prior_count > 0:
                return AdapterResult(
                    status="skipped",
                    notes=(
                        f"Duplicate company application history found for '{job.get('company', company_norm)}' "
                        f"within {cooldown_days} days; skipped to respect company cooldown."
                    ),
                )

        return self._execute_prefill(
            job,
            application,
            answers=answers,
            documents=documents,
            standard_selectors=self.STANDARD_SELECTORS,
            file_upload_selectors=self.FILE_SELECTORS,
            allow_react_select=False,
            blur_after=True,
            skip_choice_types=True,
            extra_notes="Ashby fields filled sequentially with blur/readback; human must review and submit manually.",
        )


__all__ = ["AshbyAdapter"]
