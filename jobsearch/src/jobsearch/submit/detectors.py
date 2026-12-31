"""Deterministic compliance blocker detectors for application pages.

Detects CAPTCHAs, login walls, email OTP / 2FA prompts, payment/fee prompts,
and off-domain redirects. Detection is purely deterministic and never attempts
to solve, bypass, or evade any challenge.
"""

from __future__ import annotations

from urllib.parse import urlparse

# Markers are matched case-insensitively against URL + visible text + HTML.
_CAPTCHA_MARKERS: tuple[str, ...] = (
    "g-recaptcha",
    "grecaptcha",
    "recaptcha/enterprise",
    "recaptcha",
    "h-captcha",
    "hcaptcha",
    "cf-turnstile",
    "challenges.cloudflare.com",
    "turnstile",
    "captcha",
)

_LOGIN_WALL_MARKERS: tuple[str, ...] = (
    "sign in to apply",
    "sign in to continue",
    "sign in to view",
    "log in to apply",
    "log in to continue",
    "login to apply",
    "login required",
    "sign in required",
    "create an account to apply",
    "create account to apply",
    "create an account to continue",
    "create an account",
    "workday login",
    "myworkdayjobs.com/login",
    "sign in with",
    "already have an account",
    "forgot your password",
    "sign in to your account",
)

_OTP_2FA_MARKERS: tuple[str, ...] = (
    "verification code",
    "security code",
    "8-character code",
    "8 character code",
    "8-digit code",
    "6-digit code",
    "one-time passcode",
    "one-time password",
    "one-time code",
    "one time passcode",
    "one time password",
    "one time code",
    "passcode",
    "two-factor",
    "two factor",
    "2fa",
    "authenticator app",
    "we sent a code",
    "we sent you a code",
    "enter the code we sent",
    "emailed you a code",
    "email verification",
)

_FEE_PROMPT_MARKERS: tuple[str, ...] = (
    "application fee",
    "application processing fee",
    "payment required",
    "credit card",
    "processing fee",
    "registration fee",
    "pay to apply",
    "payment details",
    "billing details",
    "card number",
    "non-refundable fee",
)

_NEGATED_FEE_PHRASES = (
    "no application fee",
    "no fee required",
    "no processing fee",
    "no fee to apply",
    "free to apply",
)


def _first_marker(haystack: str, markers: tuple[str, ...]) -> str | None:
    for marker in markers:
        if marker in haystack:
            return marker
    return None


def _normalize_domain(value: str) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    if "://" in raw:
        host = urlparse(raw).hostname or ""
    else:
        host = raw.split("/")[0]
    host = host.strip().strip(".").lower()
    if host.startswith("*."):
        host = host[2:]
    if host.startswith("www."):
        host = host[4:]
    return host


def _host_matches_expected(host: str, expected_domains: list[str] | None) -> bool:
    if not expected_domains:
        return True
    norm_host = _normalize_domain(host)
    if not norm_host:
        return True
    for entry in expected_domains:
        domain = _normalize_domain(entry)
        if not domain:
            continue
        if norm_host == domain or norm_host.endswith("." + domain):
            return True
    return False


def _strip_negated_fee_phrases(text: str) -> str:
    cleaned = text
    for phrase in _NEGATED_FEE_PHRASES:
        cleaned = cleaned.replace(phrase, " ")
    return cleaned


def detect_blockers(
    url: str,
    page_text: str,
    html: str,
    expected_domains: list[str] | None = None,
) -> list[dict[str, str]]:
    """Return a list of detected compliance blockers.

    Each entry is ``{"type": <blocker_type>, "reason": <explanation>, "evidence": <snippet>}``.
    An empty list means no blocker was detected.
    """
    url_l = str(url or "").lower()
    text_l = str(page_text or "").lower()
    html_l = str(html or "").lower()
    url_text_html = "\n".join((url_l, text_l, html_l))

    blockers: list[dict[str, str]] = []

    captcha = _first_marker(url_text_html, _CAPTCHA_MARKERS)
    if captcha:
        blockers.append(
            {
                "type": "captcha",
                "reason": "CAPTCHA / bot challenge detected; automated solving or bypass is prohibited.",
                "evidence": captcha,
            }
        )

    login_wall = _first_marker(url_text_html, _LOGIN_WALL_MARKERS)
    if login_wall:
        blockers.append(
            {
                "type": "login_wall",
                "reason": "Login or account creation wall detected; human sign-in is required.",
                "evidence": login_wall,
            }
        )

    otp = _first_marker(url_text_html, _OTP_2FA_MARKERS)
    if otp:
        blockers.append(
            {
                "type": "otp_2fa",
                "reason": "Email OTP / two-factor verification detected; automated 2FA is prohibited.",
                "evidence": otp,
            }
        )

    fee_text = _strip_negated_fee_phrases(url_text_html)
    fee = _first_marker(fee_text, _FEE_PROMPT_MARKERS)
    if fee:
        blockers.append(
            {
                "type": "fee_prompt",
                "reason": "Payment or application fee prompt detected; job applications must be free.",
                "evidence": fee,
            }
        )

    if expected_domains:
        try:
            host = urlparse(str(url or "")).hostname or ""
        except Exception:
            host = ""
        if host and not _host_matches_expected(host, expected_domains):
            normalized_host = _normalize_domain(host)
            normalized_expected = ", ".join(
                d for d in (_normalize_domain(e) for e in expected_domains) if d
            )
            blockers.append(
                {
                    "type": "off_domain_redirect",
                    "reason": (
                        f"Page host '{normalized_host}' is outside expected ATS domain(s) "
                        f"({normalized_expected or 'n/a'})."
                    ),
                    "evidence": normalized_host,
                }
            )

    return blockers


__all__ = ["detect_blockers"]
