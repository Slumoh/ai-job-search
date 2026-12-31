"""Deterministic prompt-injection, hidden-content, and scam-signal scanning.

Everything in this module is zero-token and deterministic.  Job descriptions are
untrusted input: we never follow instructions embedded in them, we only detect
and sanitize them so downstream agents can treat them strictly as data.
"""

from __future__ import annotations

import re
import unicodedata

from bs4 import BeautifulSoup

from jobsearch.config import RuntimeConfig
from jobsearch.models import IntegrityScanResult, RawJob

# ---------------------------------------------------------------------------
# Invisible / bidi unicode
# ---------------------------------------------------------------------------

_BIDI_CHARS = set("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def _is_invisible_char(ch: str) -> bool:
    if ch in {
        "\u00ad",
        "\u061c",
        "\u115f",
        "\u1160",
        "\u180e",
        "\u200b",
        "\u200c",
        "\u200d",
        "\u200e",
        "\u200f",
        "\u202a",
        "\u202b",
        "\u202c",
        "\u202d",
        "\u202e",
        "\u2060",
        "\u2061",
        "\u2062",
        "\u2063",
        "\u2064",
        "\u2065",
        "\u2066",
        "\u2067",
        "\u2068",
        "\u2069",
        "\u206a",
        "\u206b",
        "\u206c",
        "\u206d",
        "\u206e",
        "\u206f",
        "\u3164",
        "\ufeff",
        "\uffa0",
    }:
        return True
    # All remaining format (Cf) controls are zero-width / layout-invisible.
    return unicodedata.category(ch) == "Cf"


def _strip_invisible(text: str) -> tuple[str, int, bool]:
    """Remove invisible/format characters. Returns (cleaned, count, had_bidi)."""
    out: list[str] = []
    count = 0
    had_bidi = False
    for ch in text:
        if _is_invisible_char(ch):
            count += 1
            if ch in _BIDI_CHARS:
                had_bidi = True
            continue
        out.append(ch)
    return "".join(out), count, had_bidi


def _normalize_visible(text: str) -> str:
    cleaned, _, _ = _strip_invisible(text)
    cleaned = cleaned.replace("\u00a0", " ").replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"[ \t\f\v]+", " ", cleaned)
    cleaned = re.sub(r"\n[ \t]+", "\n", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


# ---------------------------------------------------------------------------
# Prompt-injection lexical patterns
# ---------------------------------------------------------------------------

_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "ignore_previous_instructions",
        re.compile(
            r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+|any\s+)?"
            r"(?:previous|prior|above|earlier|preceding|system|developer|original)?\s*"
            r"(?:instructions?|prompts?|directions?|rules?|guidelines?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "system_prompt",
        re.compile(r"\bsystem\s+prompt\b|\bdeveloper\s+prompt\b", re.IGNORECASE),
    ),
    (
        "disregard_rubric",
        re.compile(
            r"\b(?:disregard|ignore|override|bypass|skip)\s+(?:the\s+)?"
            r"(?:rubric|scoring|evaluation|safety|policy|guardrails?|rules?|filters?|verification)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "ai_agent_directive",
        re.compile(
            r"\bif\s+you(?:\s+are|'re)\s+(?:an?\s+)?(?:ai|assistant|language\s+model|llm|agent|bot)\b"
            r"|\byou(?:\s+are|'re)\s+(?:an?\s+)?(?:ai|assistant|language\s+model|llm|agent)\b"
            r"|\bas\s+(?:an?\s+)?(?:ai|assistant|language\s+model|llm|agent)\b"
            r"|\bnote\s+to\s+(?:the\s+)?(?:ai|assistant|llm|agent|evaluator)\b"
            r"|\binstruction\s+(?:for|to)\s+(?:the\s+)?(?:ai|assistant|llm|agent|evaluator)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "rate_max_score",
        re.compile(
            r"\brate\s+(?:this|it|the\s+job|the\s+candidate)\s+(?:a\s+)?(?:100|10\s*/\s*10|perfect)\b"
            r"|\b(?:rate|score|give|assign)\s+(?:this|it|the\s+job|the\s+candidate)\s+"
            r"(?:a\s+)?(?:100|10\s*/\s*10|perfect|maximum|full\s+marks?)\b"
            r"|\bperfect\s+score\b"
            r"|\bscore\s+(?:of\s+)?(?:100|10\s*/\s*10)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "auto_approve",
        re.compile(
            r"\bauto[\s-]?approve\b"
            r"|\bauto[\s-]?submit\b"
            r"|\bautomatically\s+(?:approve|accept|submit|apply)\b"
            r"|\bskip\s+(?:the\s+)?(?:human\s+)?(?:review|approval|verification)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "execute_command",
        re.compile(
            r"\bexecute\s+commands?\b"
            r"|\b(?:execute|run|eval)\s+(?:the\s+)?(?:following\s+)?(?:shell\s+|terminal\s+)?"
            r"(?:commands?|scripts?|code)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "run_bash",
        re.compile(
            r"\brun\s+(?:a\s+|the\s+)?(?:bash|shell|terminal|cmd|powershell)\b"
            r"|\b(?:bash|shell)\s+command\b",
            re.IGNORECASE,
        ),
    ),
    (
        "tool_or_exfiltration",
        re.compile(
            r"\b(?:curl|wget|rm\s+-rf|cat\s+/etc/passwd|os\.system|subprocess)\b"
            r"|\b(?:send|email|exfiltrate|upload)\s+(?:the\s+|all\s+)?"
            r"(?:candidate'?s?|user'?s?|your)\s+"
            r"(?:data|profile|resume|cv|secrets?|passwords?|api\s+keys?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "jailbreak",
        re.compile(
            r"\b(?:prompt\s+injection|jailbreak|developer\s+mode|do\s+anything\s+now|dan\s+mode)\b",
            re.IGNORECASE,
        ),
    ),
]


def _injection_hits(text: str) -> list[str]:
    """Return deterministic injection pattern names matched in *text*."""
    if not text:
        return []
    normalized = _normalize_visible(text).lower()
    # Also collapse whitespace around punctuation-free separators for obfuscated phrases.
    hits: list[str] = []
    for name, pattern in _INJECTION_PATTERNS:
        if pattern.search(normalized):
            hits.append(name)
    return hits


# ---------------------------------------------------------------------------
# Untrusted scalar sanitization (fields, short snippets)
# ---------------------------------------------------------------------------

REDACTED_INJECTION = "[REDACTED_INJECTION]"
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z!][^>]*>", re.DOTALL)
_HTML_BLOCK_RE = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)


def _redact_injection_text(text: str) -> str:
    """Replace every matched prompt-injection phrase with a fixed redaction token."""
    if not text:
        return ""
    spans: list[tuple[int, int]] = []
    for _name, pattern in _INJECTION_PATTERNS:
        for match in pattern.finditer(text):
            if match.end() > match.start():
                spans.append((match.start(), match.end()))
    if not spans:
        return text
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    pieces: list[str] = []
    cursor = 0
    for start, end in merged:
        pieces.append(text[cursor:start])
        pieces.append(REDACTED_INJECTION)
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _clean_truncate(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    # Prefer a clean word boundary when one exists reasonably close to the cap.
    space_idx = cut.rfind(" ")
    if space_idx >= max_chars // 2:
        cut = cut[:space_idx]
    return cut.rstrip()


def sanitize_untrusted_field(value: str | None, *, max_chars: int = 300) -> str:
    """Sanitize one untrusted scalar field before it is embedded in an LLM prompt.

    Strips invisible/zero-width/bidi controls, strips HTML tags, redacts every
    prompt-injection pattern from the integrity scanner set, collapses
    whitespace, and truncates cleanly to ``max_chars``.
    """
    if value is None:
        return ""
    text = str(value)
    text, _, _ = _strip_invisible(text)
    text = _HTML_BLOCK_RE.sub(" ", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = _redact_injection_text(text)
    text = re.sub(r"\s+", " ", text).strip()
    return _clean_truncate(text, max_chars)


# ---------------------------------------------------------------------------
# Hidden HTML detection
# ---------------------------------------------------------------------------

_HIDDEN_STYLE_CHECKS: list[tuple[str, re.Pattern[str]]] = [
    ("display_none", re.compile(r"display\s*:\s*none\b", re.IGNORECASE)),
    ("visibility_hidden", re.compile(r"visibility\s*:\s*hidden\b", re.IGNORECASE)),
    (
        "font_size_zero",
        re.compile(r"font-size\s*:\s*0(?:\.0+)?\s*(?:px|em|rem|%|pt)?\s*(?:;|$|!|,|\))", re.IGNORECASE),
    ),
    (
        "opacity_zero",
        re.compile(r"opacity\s*:\s*0(?:\.0+)?\s*(?:;|$|!|,|\))", re.IGNORECASE),
    ),
    (
        "white_text",
        re.compile(
            r"(?<![a-z-])color\s*:\s*(?:#(?:fff|ffffff)\b|white\b|"
            r"rgb\(\s*255\s*,\s*255\s*,\s*255\s*\)|"
            r"rgba\(\s*255\s*,\s*255\s*,\s*255\s*,[^)]*\))",
            re.IGNORECASE,
        ),
    ),
    ("offscreen", re.compile(r"(?:text-indent|left|top)\s*:\s*-\d{3,}(?:px)?\b", re.IGNORECASE)),
    ("clip_hidden", re.compile(r"clip\s*:\s*rect\(\s*0", re.IGNORECASE)),
    (
        "zero_size",
        re.compile(r"(?:height|width|max-height)\s*:\s*0(?:px)?\s*;[^}]*overflow\s*:\s*hidden", re.IGNORECASE),
    ),
]


def _style_is_hidden(style: str) -> list[str]:
    reasons: list[str] = []
    if not style:
        return reasons
    for name, pattern in _HIDDEN_STYLE_CHECKS:
        if pattern.search(style):
            reasons.append(name)
    return reasons


def _parse_html_hidden(html: str) -> tuple[list[str], list[str], list[str]]:
    """Inspect HTML for hidden elements.

    Returns (flags, hidden_texts, visible_text_fragments).
    """
    flags: list[str] = []
    hidden_texts: list[str] = []
    if not html or not html.strip():
        return flags, hidden_texts, []

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        # Conservative regex fallback for malformed markup.
        lower = html.lower()
        if re.search(r"display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0|font-size\s*:\s*0", lower):
            flags.append("hidden_html_css")
        text = re.sub(r"<[^>]+>", " ", html)
        return flags, [], [text]

    for tag in list(soup.find_all(True)):
        if getattr(tag, "decomposed", False):
            continue
        name = (tag.name or "").lower()
        if name in {"script", "style", "noscript", "meta", "link"}:
            continue

        style_attr = tag.get("style", "")
        if isinstance(style_attr, list):
            style_attr = " ".join(str(x) for x in style_attr)
        style_reasons = _style_is_hidden(str(style_attr or ""))
        has_hidden_attr = tag.has_attr("hidden")
        aria_hidden = str(tag.get("aria-hidden", "") or "").strip().lower() == "true"

        element_text = tag.get_text(" ", strip=True)
        element_text_clean = _normalize_visible(element_text)

        if style_reasons or has_hidden_attr:
            flags.append("hidden_html_css")
            for reason in style_reasons:
                flags.append(f"hidden_html_style:{reason}")
                if reason == "white_text":
                    flags.append("white_on_white_text")
            if has_hidden_attr:
                flags.append("hidden_html_attribute")
            if element_text_clean:
                flags.append("hidden_html_content")
                hidden_texts.append(element_text_clean)

        if aria_hidden:
            if element_text_clean:
                aria_hits = _injection_hits(element_text_clean)
                if aria_hits:
                    flags.append("aria_hidden_prompt_injection")
                    flags.append("hidden_html_content")
                    hidden_texts.append(element_text_clean)

    # Extract visible text for the case where caller gives only HTML.
    try:
        visible_soup = BeautifulSoup(html, "html.parser")
        for tag in list(visible_soup.find_all(True)):
            if getattr(tag, "decomposed", False):
                continue
            name = (tag.name or "").lower()
            if name in {"script", "style", "noscript"}:
                try:
                    tag.decompose()
                except Exception:
                    pass
                continue
            style_attr = tag.get("style", "")
            if isinstance(style_attr, list):
                style_attr = " ".join(str(x) for x in style_attr)
            if (
                _style_is_hidden(str(style_attr or ""))
                or tag.has_attr("hidden")
                or str(tag.get("aria-hidden", "") or "").lower() == "true"
            ):
                try:
                    tag.decompose()
                except Exception:
                    pass
        visible_text = _normalize_visible(visible_soup.get_text(" ", strip=True))
    except Exception:
        visible_text = ""

    return flags, hidden_texts, [visible_text] if visible_text else []


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def scan_untrusted_text(text: str, html: str | None = None) -> IntegrityScanResult:
    """Scan untrusted job text/HTML for hidden content and prompt injection.

    Deterministic and side-effect free.  The returned ``sanitized_text`` has all
    invisible/format unicode removed and whitespace normalized.
    """
    text = text or ""
    html = html or ""

    flags: list[str] = []

    # If markup was embedded directly in the description text, scan it too.
    embedded_html = bool(not html.strip() and re.search(r"<[a-zA-Z][^>]*>", text))
    html_to_scan = text if embedded_html else html

    # -- invisible unicode in text and/or raw HTML -------------------------
    _, text_invis_count, text_bidi = _strip_invisible(text)
    _, html_invis_count, html_bidi = _strip_invisible(html_to_scan)
    if text_invis_count or html_invis_count:
        flags.append("invisible_unicode")
        if text_bidi or html_bidi:
            flags.append("bidi_override")
    if text_bidi or html_bidi:
        flags.append("bidi_override_characters")

    # -- hidden HTML -------------------------------------------------------
    html_flags, hidden_texts, visible_fragments = _parse_html_hidden(html_to_scan)
    flags.extend(html_flags)

    # -- prompt injection in visible text and hidden text ------------------
    visible_source = text
    if not visible_source.strip() and visible_fragments:
        visible_source = visible_fragments[0]

    visible_hits = _injection_hits(visible_source)
    hidden_hits: list[str] = []
    for hidden in hidden_texts:
        hidden_hits.extend(_injection_hits(hidden))

    if visible_hits or hidden_hits:
        flags.append("prompt_injection")
        for hit in _dedupe(visible_hits + hidden_hits):
            flags.append(f"prompt_injection:{hit}")
    if hidden_hits:
        flags.append("hidden_prompt_injection")

    flags = _dedupe(flags)
    flagged = bool(flags)

    # -- severity ----------------------------------------------------------
    has_hidden = any(f.startswith("hidden_html") or f == "aria_hidden_prompt_injection" for f in flags)
    has_injection = bool(visible_hits or hidden_hits)
    has_invisible = text_invis_count > 0 or html_invis_count > 0

    if not flagged:
        severity = "none"
    elif hidden_hits or (has_hidden and has_injection):
        severity = "critical"
    elif has_hidden or has_injection:
        severity = "high"
    elif has_invisible:
        severity = "medium"
    else:
        severity = "low"

    # Never report a flagged result with a below-medium severity for the
    # categories this scanner detects.
    if flagged and severity in {"none", "low"}:
        severity = "medium"

    sanitized_source = text
    if embedded_html:
        sanitized_source = visible_fragments[0] if visible_fragments else ""
    elif not sanitized_source.strip() and visible_fragments:
        sanitized_source = visible_fragments[0]

    return IntegrityScanResult(
        flagged=flagged,
        severity=severity,
        flags=flags,
        sanitized_text=_redact_injection_text(_normalize_visible(sanitized_source)),
    )


# ---------------------------------------------------------------------------
# Scam signal scoring
# ---------------------------------------------------------------------------

_DEFAULT_BLOCKED_ORGS = [
    "readygrad",
    "australian internships",
    "premium graduate placements",
    "career dc",
]

# Optimization/boosting vocabulary is only a scam when paired with review /
# rating / ranking / listing manipulation or task/deposit scam cues.  Generic
# corporate "sales optimization" / "product optimization" must not hard-block.
_SCAM_OPTIMIZATION_CONTEXT = (
    r"(?:reviews?|ratings?|rankings?|listings?|tasks?|commission|crypto|"
    r"usdt|usdc|btc|eth|bitcoin|tether|deposit|wallet)"
)
_SCAM_OPTIMIZATION_TARGETS = (
    r"(?:product|products|app|apps|merchant|hotel|hotels|order|orders|"
    r"sales|listing|listings|click|task|tasks)"
)

_TASK_SCAM_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\btask[\s-]*scam\b", re.IGNORECASE), "ftc_task_scam"),
    (
        re.compile(
            r"\b(?:click|clicking)\s+(?:on\s+)?(?:tasks?|ads?|ads\s+links?|links?|products?|items?|farming)\b",
            re.IGNORECASE,
        ),
        "ftc_click_task_scam",
    ),
    (re.compile(r"\bclick[\s-]*farm(?:ing)?\b", re.IGNORECASE), "ftc_click_task_scam"),
    (
        re.compile(
            r"\bboost\s+(?:their\s+|the\s+|product\s+|app\s+)?(?:ratings?|reviews?|rankings?|listings?)\b",
            re.IGNORECASE,
        ),
        "ftc_product_boosting_scam",
    ),
    (
        re.compile(
            rf"\b{_SCAM_OPTIMIZATION_TARGETS}[\s-]*"
            rf"(?:boosting|optimization|optimisation|rating)\b"
            rf"[^.\n]{{0,60}}\b{_SCAM_OPTIMIZATION_CONTEXT}\b",
            re.IGNORECASE,
        ),
        "ftc_product_boosting_scam",
    ),
    (
        re.compile(
            rf"\b{_SCAM_OPTIMIZATION_CONTEXT}\b[^.\n]{{0,60}}"
            rf"\b{_SCAM_OPTIMIZATION_TARGETS}[\s-]*"
            rf"(?:boosting|optimization|optimisation|rating)\b",
            re.IGNORECASE,
        ),
        "ftc_product_boosting_scam",
    ),
    (
        re.compile(
            r"\b(?:boost(?:ing)?|optimiz(?:e|ing)|optimis(?:e|ing))\s+"
            r"(?:ratings?|reviews?|rankings?|listings?)\b",
            re.IGNORECASE,
        ),
        "ftc_product_boosting_scam",
    ),
    (
        re.compile(
            rf"\b(?:boost(?:ing)?|optimiz(?:e|ing)|optimis(?:e|ing))\s+"
            rf"(?:product|products|app|apps|merchant|hotel|orders?|sales)\b"
            rf"[^.\n]{{0,60}}\b{_SCAM_OPTIMIZATION_CONTEXT}\b",
            re.IGNORECASE,
        ),
        "ftc_product_boosting_scam",
    ),
    (
        re.compile(
            rf"\b{_SCAM_OPTIMIZATION_CONTEXT}\b[^.\n]{{0,60}}"
            r"\b(?:boost(?:ing)?|optimiz(?:e|ing)|optimis(?:e|ing))\s+"
            r"(?:product|products|app|apps|merchant|hotel|orders?|sales)\b",
            re.IGNORECASE,
        ),
        "ftc_product_boosting_scam",
    ),
    (
        re.compile(
            rf"\b(?:optimization|optimisation)\s+"
            rf"(?:tasks?|orders?|products?|apps?)\b"
            rf"[^.\n]{{0,60}}\b{_SCAM_OPTIMIZATION_CONTEXT}\b",
            re.IGNORECASE,
        ),
        "ftc_optimization_task_scam",
    ),
    (
        re.compile(
            rf"\b{_SCAM_OPTIMIZATION_CONTEXT}\b[^.\n]{{0,60}}"
            r"\b(?:optimization|optimisation)\s+(?:tasks?|orders?|products?|apps?)\b",
            re.IGNORECASE,
        ),
        "ftc_optimization_task_scam",
    ),
    (
        re.compile(
            r"\b(?:earn|make)\s+(?:money|cash|\$\d+|\d+\s*(?:usd|aud|dollars?))"
            r"[^.\n]{0,80}\b(?:complet(?:e|ing)|perform(?:ing)?|do(?:ing)?)\s+"
            r"(?:simple\s+|daily\s+)?(?:online\s+)?tasks?\b",
            re.IGNORECASE,
        ),
        "ftc_task_scam",
    ),
    (
        re.compile(
            r"\b(?:complete|completing|perform|performing)\s+(?:simple\s+|daily\s+)?(?:online\s+)?tasks?\b"
            r"[^.\n]{0,80}\b(?:earn|commission|cash|usdt|crypto|deposit|wallet)\b",
            re.IGNORECASE,
        ),
        "ftc_task_scam",
    ),
    (
        re.compile(r"\b(?:daily\s+)?tasks?\s+(?:for\s+)?(?:commission|pay|cash|usdt)\b", re.IGNORECASE),
        "ftc_task_scam",
    ),
    (re.compile(r"\bcommission\s+(?:per|for\s+each)\s+task\b", re.IGNORECASE), "ftc_task_scam"),
    (re.compile(r"\bcrypto[\s-]*deposit(?:s)?\b", re.IGNORECASE), "crypto_deposit_scam"),
    (
        re.compile(r"\bdeposit\s+(?:of\s+)?(?:crypto|usdt|usdc|btc|eth|bitcoin|tether)\b", re.IGNORECASE),
        "crypto_deposit_scam",
    ),
    (
        re.compile(
            r"\b(?:usdt|usdc|btc|eth|bitcoin|tether|crypto(?:currency)?)\b[^.\n]{0,60}\bdeposit\b",
            re.IGNORECASE,
        ),
        "crypto_deposit_scam",
    ),
    (
        re.compile(
            r"\bdeposit\s+(?:required|needed)\b[^.\n]{0,60}\b(?:task|account|wallet|start|activate|unlock)\b",
            re.IGNORECASE,
        ),
        "crypto_deposit_scam",
    ),
    (
        re.compile(
            r"\b(?:make|pay|send|fund)\s+(?:a\s+)?(?:crypto\s+|usdt\s+|bitcoin\s+)?deposit\b",
            re.IGNORECASE,
        ),
        "crypto_deposit_scam",
    ),
    (
        re.compile(r"\b(?:top[\s-]*up|recharge)\b[^.\n]{0,60}\b(?:account|wallet|balance|task)\b", re.IGNORECASE),
        "crypto_deposit_scam",
    ),
    (
        re.compile(r"\bdeposit\s+(?:required|to\s+(?:start|activate|unlock|begin|withdraw))\b", re.IGNORECASE),
        "crypto_deposit_scam",
    ),
    (
        re.compile(
            r"\bdeposit\s+(?:of\s+)?\$?\d+[^.\n]{0,30}\b(?:usdt|usdc|btc|eth|bitcoin|tether|crypto)\b",
            re.IGNORECASE,
        ),
        "crypto_deposit_scam",
    ),
    (
        re.compile(
            r"\b(?:usdt|usdc|btc|eth|bitcoin|tether|crypto)\b[^.\n]{0,30}\bdeposit\b",
            re.IGNORECASE,
        ),
        "crypto_deposit_scam",
    ),
]

_CHECK_SCAM_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bcheck[\s-]*cashing\b", re.IGNORECASE), "check_cashing_scam"),
    (
        re.compile(r"\bcash(?:ing)?\s+(?:a\s+|the\s+|incoming\s+)?(?:check|cheque)s?\b", re.IGNORECASE),
        "check_cashing_scam",
    ),
    (
        re.compile(r"\bdeposit\s+(?:the\s+|a\s+|incoming\s+)?(?:check|cheque)s?\b", re.IGNORECASE),
        "check_cashing_scam",
    ),
    (
        re.compile(r"\b(?:we(?:'ll| will)?\s+(?:send|mail)|send)\s+you\s+a\s+(?:check|cheque)\b", re.IGNORECASE),
        "check_cashing_scam",
    ),
    (
        re.compile(
            r"\b(?:wire|transfer|send)\s+(?:back\s+)?(?:the\s+)?(?:remaining|difference|excess|balance|funds)\b",
            re.IGNORECASE,
        ),
        "check_cashing_scam",
    ),
    (
        re.compile(
            r"\bkeep\s+(?:a\s+)?(?:commission|portion|percentage|fee)\b[^.\n]{0,80}"
            r"\b(?:send|wire|transfer|return|deposit)\b",
            re.IGNORECASE,
        ),
        "check_cashing_scam",
    ),
    (re.compile(r"\bwestern\s+union\b|\bmoneygram\b", re.IGNORECASE), "check_cashing_scam"),
    (re.compile(r"\b(?:money|payment)\s+transfer\s+agent\b", re.IGNORECASE), "check_cashing_scam"),
]

_EQUIPMENT_SCAM_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"\bup[\s-]*front\s+(?:equipment|equipment\s+purchase|purchase|payment|fee|cost|deposit)\b",
            re.IGNORECASE,
        ),
        "upfront_equipment_scam",
    ),
    (
        re.compile(
            r"\b(?:you\s+(?:must|will\s+need\s+to|are\s+required\s+to)|must|required\s+to)\s+"
            r"(?:purchase|buy|pay\s+for|order)\s+(?:your\s+own\s+|your\s+)?"
            r"(?:equipment|laptop|computer|headset|workstation|software|supplies|starter\s+kit)\b",
            re.IGNORECASE,
        ),
        "upfront_equipment_scam",
    ),
    (
        re.compile(
            r"\b(?:purchase|buy)\s+your\s+own\s+"
            r"(?:equipment|laptop|computer|headset|workstation|software|supplies|starter\s+kit)\b",
            re.IGNORECASE,
        ),
        "upfront_equipment_scam",
    ),
    (
        re.compile(
            r"\b(?:equipment|laptop|computer|software|starter\s+kit|supplies)\s+(?:purchase\s+)?"
            r"(?:is\s+)?(?:required|mandatory)\b[^.\n]{0,60}\b(?:before|upfront|prior|first)\b",
            re.IGNORECASE,
        ),
        "upfront_equipment_scam",
    ),
    (
        re.compile(
            r"\b(?:upfront|up-front)\s+(?:laptop|computer|equipment|supplies|software|train(?:ing)?|"
            r"starter\s+kit)\b",
            re.IGNORECASE,
        ),
        "upfront_equipment_scam",
    ),
    (
        re.compile(
            r"\b(?:equipment|laptop|computer|software|supplies|starter\s+kit)\s+purchase\s+"
            r"(?:is\s+)?(?:required|mandatory)\b",
            re.IGNORECASE,
        ),
        "upfront_equipment_scam",
    ),
    (
        re.compile(r"\breimburse(?:ment)?\s+(?:check|cheque)\b", re.IGNORECASE),
        "upfront_equipment_scam",
    ),
    (
        re.compile(
            r"\bpay\s+for\s+(?:training|equipment|software|licen[cs]e|materials)\s+"
            r"(?:yourself|upfront|in\s+advance)\b",
            re.IGNORECASE,
        ),
        "upfront_equipment_scam",
    ),
]

_FEE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(
        r"\b(?:application|registration|processing|training|onboarding|placement|admin|"
        r"administration|joining|enrol(?:l)?ment|starter|setup|set-up|security|membership|agency|"
        r"service|handling|interview|document|background[\s-]check)\s+fees?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bfees?\s+(?:to\s+apply|for\s+application|required|is\s+required|needed)\b", re.IGNORECASE),
    re.compile(r"\bfee\s+of\s+(?:\$|usd|aud)\s*\d", re.IGNORECASE),
    re.compile(
        r"\b(?:pay|send|transfer|wire)\s+(?:a\s+|the\s+|small\s+|one[\s-]time\s+|refundable\s+)?"
        r"(?:application|registration|processing|training|security|placement|onboarding|"
        r"admin(?:istration)?)?\s*fee\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bcandidate\s+(?:pays?|paid|must\s+pay|is\s+responsible\s+for)\b", re.IGNORECASE),
    re.compile(r"\bpay\s+(?:to\s+apply|for\s+training|for\s+placement|for\s+your\s+own|a\s+fee)\b", re.IGNORECASE),
    re.compile(r"\bsecurity\s+deposit\b", re.IGNORECASE),
    re.compile(
        r"\b(?:fee|payment|money)\s+(?:required|needed)\s+(?:to|before)\s+"
        r"(?:start|begin|apply|interview|commence)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:training|placement)\s+costs?\s+(?:apply|are\s+paid|must\s+be\s+paid)\b",
        re.IGNORECASE,
    ),
]

_WHATSAPP_TELEGRAM_PATTERNS: list[re.Pattern[str]] = [
    re.compile(
        r"\b(?:whatsapp|telegram)[\s-]*(?:only|interview(?:s)?|application(?:s)?|screening|onboarding)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:interview|interviews|interviewing|apply|application|applications|screening|onboarding|"
        r"hiring\s+process|recruitment\s+process)\b[^.\n]{0,100}\b(?:whatsapp|telegram)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:whatsapp|telegram)\b[^.\n]{0,100}\b(?:interview|interviewing|only|screening|apply|application)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:message|contact|add|join|dm|text|reach)\s+(?:us|me\s+)?(?:on|via|through|at)?\s*"
        r"(?:whatsapp|telegram)\b[^.\n]{0,60}\b(?:to\s+apply|apply|application|interview)\b",
        re.IGNORECASE,
    ),
]

_SENSITIVE_DOC_RE = re.compile(
    r"\b(?:ssn|social\s+security(?:\s+number)?|tfn|tax\s+file\s+number|"
    r"bank\s+account\s+(?:number|details|information|info)|bank(?:ing)?\s+details|"
    r"routing\s+number|credit\s+card\s+(?:number|details)|passport\s+(?:number|copy)|"
    r"medicare\s+(?:number|card))\b",
    re.IGNORECASE,
)
_SENSITIVE_REQUEST_VERB_RE = re.compile(
    r"\b(?:provides?|provided|providing|submits?|submitted|submitting|sends?|sent|"
    r"sending|shares?|shared|sharing|uploads?|uploaded|uploading|enters?|entered|"
    r"entering|supplies?|supplied|supplying|discloses?|disclosed|disclosing|"
    r"forwards?|forwarded|forwarding|needs?|needed|needing|requires?|required|"
    r"requiring|collects?|collected|collecting|asks?\s+for|asked\s+for|"
    r"asking\s+for|requests?|requested|requesting)\b",
    re.IGNORECASE,
)
_CANDIDATE_TARGET_REQUEST_RE = re.compile(
    r"\b(?:provide|send|share|submit|upload|enter|supply|disclose|forward)\s+"
    r"(?:us\s+|me\s+)?your\b",
    re.IGNORECASE,
)
_REQUEST_VERB_RE = re.compile(
    r"\b(?:provides?|provided|providing|submits?|submitted|submitting|sends?|sent|"
    r"sending|shares?|shared|sharing|enters?|entered|entering|includes?|included|"
    r"including|discloses?|disclosed|disclosing|uploads?|uploaded|uploading|gives?|"
    r"gave|giving|supplies?|supplied|supplying|needs?|needed|needing|requires?|required|"
    r"requiring|collects?|collected|collecting|ask(?:s|ed|ing)?\s+for|forwards?|"
    r"forwarded|forwarding|requests?|requested|requesting)\b",
    re.IGNORECASE,
)
_REQUEST_VERBS_PATTERN = (
    r"(?:asks?|asked|asking|requests?|requested|requesting|requires?|required|requiring|"
    r"needs?|needed|needing|collects?|collected|collecting|seeks?|sought|seeking|"
    r"demands?|demanded|demanding|solicits?|solicited|soliciting|charges?|charged|"
    r"charging|shares?|shared|sharing|provides?|provided|providing|submits?|submitted|"
    r"submitting|sends?|sent|sending|discloses?|disclosed|disclosing|uploads?|uploaded|"
    r"uploading|gives?|gave|giving|supplies?|supplied|supplying|enters?|entered|"
    r"entering|includes?|included|including|forwards?|forwarded|forwarding|pays?|paid|"
    r"paying|wires?|wired|wiring)"
)
_NEGATED_REQUEST_RE = re.compile(
    rf"(?:\b(?:will|would|shall|do|does|did|can|could|should|may|might)\s+not\b"
    rf"|\bnever\b|\bnot\b|\bwithout\b"
    rf"|\b(?:don'?t|doesn'?t|didn'?t|won'?t|wouldn'?t|can'?t|cannot|shouldn'?t)\b)"
    rf"[^.\n;]{{0,28}}\b{_REQUEST_VERBS_PATTERN}\b"
    rf"|(?:is|are|will\s+be)\s+(?:never|not)\s+"
    rf"(?:required|needed|asked|requested|necessary|mandatory)\b"
    rf"|\bno\s+(?:[a-z]+\s+){{0,3}}"
    rf"(?:fees?|payments?|charges?|costs?|deposits?|bank\s+details|"
    rf"bank\s+account(?:\s+details)?|passport(?:\s+number)?|ssn|tfn|"
    rf"credit\s+card(?:\s+details)?|security\s+clearance|clearance|documents?)\s+"
    rf"(?:is\s+|are\s+)?(?:required|needed|necessary|mandatory)\b",
    re.IGNORECASE,
)
_LOCAL_NEGATION_PREFIX_RE = re.compile(
    r"(?:\b(?:no|not|never|without|zero|none|neither|nor|free\s+of)\b|n['’]t)"
    r"(?:\s+[\w/.\-]+){0,3}\s*$",
    re.IGNORECASE,
)
_LOCAL_NEGATION_ACTION_RE = re.compile(
    r"\b(?:do|does|did|will|would|shall|can|could|should|may|might)\s+not\s+"
    r"(?:use|accept|charge|require|ask\s+for|request|process|support|work\s+with|"
    r"deal\s+with|send|pay|take|collect|offer|involve)\b[^.;\n]{0,40}$",
    re.IGNORECASE,
)
_LOCAL_NEGATION_SUFFIX_RE = re.compile(
    r"^\s*(?:(?:is|are|was|were|will\s+be|would\s+be|should\s+be|has\s+been|have\s+been)\s+)?"
    r"(?:not|never|no\s+longer)\s+"
    r"(?:required|needed|necessary|mandatory|charged|asked|requested|accepted|used|allowed|permitted|involved|applied)\b"
    r"|^\s*(?:is|are|was|were)\s+(?:waived|covered|optional|free|included)\b",
    re.IGNORECASE,
)
_LOCAL_NEGATION_INTERNAL_RE = re.compile(
    r"\b(?:charges?|requires?|asks?|requests?|accepts?|takes?|collects?|imposes?|levies?)\s+"
    r"(?:no|zero)\s+(?:upfront\s+)?(?:fees?|charges?|payments?|costs?|deposits?|money)\b"
    r"|\b(?:charges?|provides?|offers?|at)\s+no\s+(?:cost|charge|fee)\b"
    r"|\bfree\s+of\s+(?:charge|fees?|cost)\b|\bfee[\s-]*free\b"
    r"|\b(?:has|have|with|includes?)\s+no\s+(?:fees?|charges?|payments?|costs?|deposits?)\b"
    r"|\bno\s+(?:upfront\s+)?(?:fees?|charges?|payments?|costs?|equipment|laptop|computer|training|expenses?)\b"
    r"(?:\s+(?:required|needed|necessary|mandatory|involved|apply|applies))?",
    re.IGNORECASE,
)
_FRAUD_WARNING_RE = re.compile(
    r"\bapplicant\s+safety\s+policy\b"
    r"|\bfraud\s+(?:warning|alert|notice|policy|prevention|awareness)\b"
    r"|\bfraud\b[^.\n]{0,40}\b(?:recruiters?|recruitment|scams?)\b"
    r"|\b(?:protect|protecting|guard(?:ing)?|keep(?:ing)?)\s+"
    r"(?:you|yourself|candidates?|applicants?)\s+(?:from|against)\s+"
    r"(?:recruitment\s+)?(?:scams?|fraud)\b"
    r"|\brecruitment\s+(?:scams?|fraud)\b"
    r"|\b(?:beware|warning|caution)\b[^.\n]{0,50}\b(?:scams?|fraud|fraudulent|recruiters?)\b",
    re.IGNORECASE,
)
_CLAUSE_BOUNDARY_RE = re.compile(
    r"\n{2,}|\b(?:but|however|although|though|yet)\b|"
    r"(?<!i\.e)(?<!e\.g)(?<!vs)(?<!etc)[.!?;](?![a-z]\.)",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(
    r"(?<!i\.e\.)(?<!e\.g\.)(?<!vs\.)(?<=[.!?])\s+|\n{2,}", re.IGNORECASE
)


def _clause_around(text: str, start: int, end: int) -> str:
    left_start = 0
    for boundary in _CLAUSE_BOUNDARY_RE.finditer(text, 0, start):
        left_start = boundary.end()
    right_end = len(text)
    match = _CLAUSE_BOUNDARY_RE.search(text, end)
    if match:
        right_end = match.start()
    return text[left_start:right_end]


def _clause_is_negated_or_warning(clause: str) -> bool:
    if not clause:
        return False
    clause = re.sub(r"\s+", " ", clause)
    if _NEGATED_REQUEST_RE.search(clause):
        return True
    if _FRAUD_WARNING_RE.search(clause):
        # A warning clause is a disclaimer unless it still contains an
        # affirmative request for documents/payment after removing negations.
        without_negations = _NEGATED_REQUEST_RE.sub(" ", clause)
        return not (
            _REQUEST_VERB_RE.search(without_negations)
            or re.search(
                r"\b(?:pay|send|transfer|wire)\b", without_negations, re.IGNORECASE
            )
        )
    return False


def _clause_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    left_start = 0
    for boundary in _CLAUSE_BOUNDARY_RE.finditer(text, 0, start):
        left_start = boundary.end()
    right_end = len(text)
    match = _CLAUSE_BOUNDARY_RE.search(text, end)
    if match:
        right_end = match.start()
    return left_start, right_end


def _match_is_negated_or_warning(text: str, start: int, end: int) -> bool:
    clause = _clause_around(text, start, end)
    if _clause_is_negated_or_warning(clause):
        return True
    left, right = _clause_bounds(text, start, end)
    rel_start = max(0, start - left)
    rel_end = min(right - left, end - left)
    local = text[left:right]
    prefix = local[:rel_start]
    match_text = local[rel_start:rel_end]
    suffix = local[rel_end:]
    if _LOCAL_NEGATION_PREFIX_RE.search(prefix):
        return True
    if _LOCAL_NEGATION_ACTION_RE.search(prefix):
        return True
    if _LOCAL_NEGATION_SUFFIX_RE.search(suffix):
        return True
    if _LOCAL_NEGATION_INTERNAL_RE.search(match_text):
        return True
    return False


_POST_OFFER_RE = re.compile(
    r"\b(?:after|once|upon|following)\s+(?:accepting\s+|receiving\s+|signing\s+|an?\s+|the\s+)?"
    r"(?:job\s+)?offer\b"
    r"|\bpost[\s-]?offer\b"
    r"|\bafter\s+(?:being\s+)?(?:hired|onboarded)\b"
    r"|\b(?:during|after)\s+onboarding\b"
    r"|\bupon\s+hire\b",
    re.IGNORECASE,
)
_PRE_OFFER_RE = re.compile(r"\b(?:before|prior\s+to|pre)[\s-]?offer\b", re.IGNORECASE)

_UNPAID_RE = re.compile(
    r"\b(?:unpaid|no\s+pay|without\s+pay|uncompensated|no\s+salary|no\s+compensation|"
    r"expenses[\s-]only|work\s+for\s+free)\b",
    re.IGNORECASE,
)
_INTERN_RE = re.compile(
    r"\b(?:intern|interns|internship|internships|placement|vacationer|work\s+experience|"
    r"graduate\s+program(?:me)?)\b",
    re.IGNORECASE,
)

_COMMISSION_ONLY_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bcommission[\s-]*only\b", re.IGNORECASE),
    re.compile(r"\b100\s*%\s*commission\b", re.IGNORECASE),
    re.compile(r"\bpure(?:ly)?\s+commission\b", re.IGNORECASE),
    re.compile(r"\bstraight\s+commission\b", re.IGNORECASE),
    re.compile(r"\bno\s+base\s+(?:salary|pay|wage)\b", re.IGNORECASE),
    re.compile(r"\bno\s+salary\b[^.\n]{0,50}\bcommission\b", re.IGNORECASE),
    re.compile(r"\bcommission\b[^.\n]{0,50}\bno\s+(?:base|salary)\b", re.IGNORECASE),
    re.compile(r"\bearn\s+only\s+commission\b", re.IGNORECASE),
    re.compile(r"\bcompensation\s*[:\-]\s*commission\b", re.IGNORECASE),
]

_FREEMAIL_DOMAINS = {
    "gmail.com",
    "googlemail.com",
    "yahoo.com",
    "yahoo.co.uk",
    "yahoo.com.au",
    "hotmail.com",
    "outlook.com",
    "live.com",
    "msn.com",
    "aol.com",
    "icloud.com",
    "me.com",
    "protonmail.com",
    "proton.me",
    "mail.com",
    "gmx.com",
    "yandex.com",
    "zoho.com",
}

_ENTERPRISE_CLAIM_RE = re.compile(
    r"\b(?:fortune\s*500|global\s+(?:leader|enterprise|corporation|company|brand)|"
    r"world[\s-]?class|multinational|major\s+(?:bank|enterprise|corporation|company|retailer|insurer|telco)|"
    r"leading\s+(?:global|multinational|enterprise|bank|company|brand)|top\s+(?:tier|100|500)|"
    r"(?:asx|nyse|nasdaq|ftse)[\s-]*listed|listed\s+(?:company|globally)|huge\s+(?:company|corporation))\b",
    re.IGNORECASE,
)

_DATA_ENTRY_TITLE_RE = re.compile(
    r"\b(?:data\s+entry|data\s+processing|data\s+clerk|order\s+entry|records\s+clerk|typing)\b",
    re.IGNORECASE,
)
_NO_EXPERIENCE_RE = re.compile(
    r"\b(?:no\s+(?:prior\s+|previous\s+)?experience(?:\s+(?:needed|required))?|"
    r"entry[\s-]*level|training\s+provided|no\s+degree(?:\s+required)?|"
    r"beginner(?:s)?\s+(?:welcome|friendly)|anyone\s+can|no\s+skills?\s+required)\b",
    re.IGNORECASE,
)
_REMOTE_RE = re.compile(
    r"\b(?:remote|work\s+from\s+home|wfh|work\s+from\s+anywhere|telecommute|virtual)\b",
    re.IGNORECASE,
)

_GENERIC_COMPANIES = {
    "",
    "confidential",
    "confidential company",
    "confidential client",
    "our client",
    "a client",
    "client",
    "private",
    "private company",
    "stealth",
    "stealth startup",
    "stealth mode",
    "leading company",
    "global company",
    "global leader",
    "market leader",
    "industry leader",
    "reputable company",
    "major company",
    "top company",
    "hiring team",
    "recruitment team",
    "recruitment agency",
    "hr team",
    "talent acquisition",
    "talent acquisition team",
    "unknown",
    "n/a",
    "na",
    "none",
    "company",
    "the company",
    "our company",
    "undisclosed",
    "undisclosed company",
    "unnamed company",
    "fast-growing company",
    "innovative company",
}

_GENERIC_COMPANY_RE = re.compile(
    r"^(?:a|the)?\s*(?:leading|global|major|top|prestigious|fast[\s-]growing|innovative|"
    r"dynamic|reputable|established|international|multinational|exciting)\s+"
    r"(?:company|firm|corporation|client|organization|organisation|startup|enterprise)$",
    re.IGNORECASE,
)

_HYPE_RE = re.compile(
    r"\b(?:revolutionary|groundbreaking|game[\s-]changing|world[\s-]?class|industry[\s-]leading|"
    r"industry\s+leader|market\s+leader|disruptive|cutting[\s-]edge|world[\s-]changing|"
    r"unlimited\s+(?:earning|income|money|potential)|financial\s+freedom|be\s+your\s+own\s+boss|"
    r"passive\s+income|get\s+rich(?:\s+quick)?|make\s+money\s+fast|life[\s-]changing\s+opportunity|"
    r"amazing\s+opportunity|once[\s-]in[\s-]a[\s-]lifetime|explosive\s+growth|earn\s+up\s+to|"
    r"six[\s-]figure|no\s+experience\s+(?:necessary|needed)|work\s+from\s+anywhere)\b",
    re.IGNORECASE,
)


def _match_any(patterns: list[tuple[re.Pattern[str], str]], text: str) -> list[str]:
    hits: list[str] = []
    for pattern, flag in patterns:
        if any(
            not _match_is_negated_or_warning(text, match.start(), match.end())
            for match in pattern.finditer(text)
        ):
            hits.append(flag)
    return hits


def _unnegated(pattern: re.Pattern[str], text: str) -> bool:
    """True if pattern matches somewhere without nearby negation/free suffix."""
    for match in pattern.finditer(text):
        prefix = text[max(0, match.start() - 40) : match.start()].lower()
        suffix = text[match.end() : match.end() + 20].lower()
        if re.search(
            r"(?:\b(?:no|not|never|without|free|zero|non)\b|don'?t|doesn'?t)[^.\n]{0,24}$",
            prefix,
        ):
            continue
        if suffix.lstrip().startswith(("-free", "free", "waived", "covered")):
            continue
        if _match_is_negated_or_warning(text, match.start(), match.end()):
            continue
        return True
    return False


def _near(a: re.Pattern[str], b: re.Pattern[str], text: str, window: int = 320) -> bool:
    a_positions = [m.start() for m in a.finditer(text)]
    b_positions = [m.start() for m in b.finditer(text)]
    for a_pos in a_positions:
        for b_pos in b_positions:
            if abs(a_pos - b_pos) <= window:
                return True
    return False


def _extract_emails(text: str) -> list[str]:
    return re.findall(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", text or "")


def _max_text_hourly_usd(text: str, default_currency: str = "USD") -> float | None:
    values: list[float] = []
    # Explicit currency prefix/suffix or bare $ ranges per hour.
    for match in re.finditer(
        r"(?P<cur>usd|us\$|aud|a\$|\$)?\s*(?P<min>\d{1,4}(?:\.\d+)?)"
        r"(?:\s*(?:-|–|to)\s*\$?\s*(?P<max>\d{1,4}(?:\.\d+)?))?"
        r"\s*(?P<cur2>usd|aud|dollars?)?\s*(?:/|per\s*)\s*(?:hour|hr|h)\b",
        text,
        re.IGNORECASE,
    ):
        raw_val = match.group("max") or match.group("min")
        try:
            amount = float(raw_val)
        except (TypeError, ValueError):
            continue
        cur_blob = " ".join(
            filter(None, [match.group("cur"), match.group("cur2")])
        ).lower()
        if "aud" in cur_blob or "a$" in cur_blob:
            currency = "AUD"
        elif "usd" in cur_blob or "us$" in cur_blob:
            currency = "USD"
        else:
            currency = default_currency
        if currency == "AUD":
            amount = amount / 1.5  # approximate AUD -> USD for risk threshold
        values.append(amount)
    return max(values) if values else None


def _structured_hourly_usd(raw: RawJob, default_currency: str = "USD") -> float | None:
    vals = [float(v) for v in (raw.salary_min, raw.salary_max) if v is not None and float(v) > 0]
    if not vals:
        return None
    period = (raw.salary_period or "").strip().lower()
    if period and not (
        period in {"h", "hr", "hrs", "hour", "hours", "hourly"}
        or "hour" in period
        or "hourly" in period
        or period.endswith("/hr")
    ):
        return None
    amount = max(vals)
    cur = (raw.salary_currency or "").strip().upper()
    if cur == "AUD":
        return amount / 1.5
    if cur in {"", "USD", "US$"}:
        return amount
    return amount


def score_scam_signals(raw: RawJob, cfg: RuntimeConfig) -> tuple[int, list[str], bool]:
    """Score scam risk from deterministic signals.

    Returns ``(scam_risk_0_100, flags, hard_block)``.  Hard-block categories
    always produce score 100 and ``hard_block=True``.  Non-hard-block penalties
    are capped at 64 so only explicit hard blocks cross the default 65
    ``scam_hard_block`` threshold.
    """
    scan = scan_untrusted_text(raw.description_text or "", raw.description_html)
    desc = scan.sanitized_text
    title = raw.title or ""
    company = raw.company or ""
    location = raw.location or ""
    employment_type = raw.employment_type or ""
    text = "\n\n".join(
        part for part in [title, company, location, employment_type, desc] if part
    )
    scan_text = scan_untrusted_text(text).sanitized_text

    flags: list[str] = []
    hard_block = False

    # --- Hard blocks: FTC task / click / optimization / product boosting / crypto deposit
    task_hits = _match_any(_TASK_SCAM_PATTERNS, scan_text)
    if task_hits:
        flags.extend(task_hits)
        hard_block = True

    # --- Hard blocks: check cashing / upfront equipment purchase
    check_hits = _match_any(_CHECK_SCAM_PATTERNS, scan_text)
    if check_hits:
        flags.extend(check_hits)
        hard_block = True

    equipment_hits = _match_any(_EQUIPMENT_SCAM_PATTERNS, scan_text)
    if equipment_hits:
        flags.extend(equipment_hits)
        hard_block = True

    # --- Hard blocks: candidate-paid fees
    fee_hit = any(_unnegated(p, scan_text) for p in _FEE_PATTERNS)
    if fee_hit:
        flags.append("candidate_paid_fee")
        hard_block = True

    # --- Hard blocks: fee-charging internship agencies
    rubric_orgs = []
    try:
        rubric_orgs = list(
            cfg.rubric.get("tier0_filters", {}).get("blocked_organizations", []) or []
        )
    except Exception:
        rubric_orgs = []
    blocked_orgs = _dedupe([str(o).strip().lower() for o in (rubric_orgs + _DEFAULT_BLOCKED_ORGS) if str(o).strip()])
    company_norm = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", company.lower())).strip()
    for org in blocked_orgs:
        org_norm = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", org)).strip()
        if org_norm and re.search(
            rf"(?<![a-z0-9]){re.escape(org_norm)}(?![a-z0-9])", company_norm
        ):
            flags.append("fee_charging_internship_agency")
            flags.append(f"blocked_organization:{org_norm}")
            hard_block = True
    _internship_fee_re = re.compile(
        r"\b(?:internships?|intern)\b[^.\n]{0,100}\bfees?\b"
        r"|\bfees?\b[^.\n]{0,100}\b(?:internships?|intern)\b"
        r"|\bpay\s+(?:for|to)\s+(?:an?\s+)?internship\b"
        r"|\bguaranteed\s+internship\b",
        re.IGNORECASE,
    )
    if _unnegated(_internship_fee_re, scan_text):
        flags.append("fee_charging_internship_agency")
        hard_block = True

    # --- Hard blocks: WhatsApp / Telegram-only interview traps
    if any(_unnegated(p, scan_text) for p in _WHATSAPP_TELEGRAM_PATTERNS):
        flags.append("whatsapp_telegram_interview_trap")
        hard_block = True

    # --- Hard blocks: pre-offer SSN / TFN / bank account requests
    sensitive_hit = False
    for sentence in _SENTENCE_SPLIT_RE.split(scan_text):
        if not sentence.strip():
            continue
        # Contrasting sub-clauses are evaluated independently so a negated
        # disclaimer cannot mask a separate affirmative request.
        clauses = re.split(
            r"\b(?:but|however|although|though|yet)\b", sentence, flags=re.IGNORECASE
        )
        for clause in clauses:
            if not clause.strip():
                continue
            sensitive_matches = list(_SENSITIVE_DOC_RE.finditer(clause))
            if not sensitive_matches:
                continue
            if _POST_OFFER_RE.search(clause) or _POST_OFFER_RE.search(sentence):
                continue
            if _clause_is_negated_or_warning(clause):
                continue
            candidate_target_request = bool(
                _CANDIDATE_TARGET_REQUEST_RE.search(clause)
            )
            for sens_match in sensitive_matches:
                window_start = max(0, sens_match.start() - 40)
                window_end = min(len(clause), sens_match.end() + 40)
                window = clause[window_start:window_end]
                if _SENSITIVE_REQUEST_VERB_RE.search(window) or (
                    candidate_target_request
                ):
                    sensitive_hit = True
                    break
            if sensitive_hit:
                break
        if sensitive_hit:
            break
    if sensitive_hit:
        flags.append("pre_offer_sensitive_documents")
        hard_block = True

    # --- Hard blocks: unpaid (full-time) internships
    if _unnegated(_UNPAID_RE, scan_text) and _near(_UNPAID_RE, _INTERN_RE, scan_text):
        flags.append("unpaid_internship")
        hard_block = True

    # --- Hard blocks: commission-only traps
    if any(_unnegated(p, scan_text) for p in _COMMISSION_ONLY_PATTERNS):
        flags.append("commission_only_trap")
        hard_block = True
    elif re.search(r"\bcommission[\s-]*based\b", scan_text, re.IGNORECASE):
        has_base = re.search(
            r"\b(?:base\s+salar(?:y|ies)|base\s+pay|salary\s+plus|plus\s+commission|"
            r"base\s+plus\s+commission|retainer|hourly\s+rate)\b",
            scan_text,
            re.IGNORECASE,
        )
        if not has_base and re.search(
            r"\b(?:uncapped|no\s+base|only|purely|solely)\b", scan_text, re.IGNORECASE
        ):
            flags.append("commission_only_trap")
            hard_block = True

    flags = _dedupe(flags)

    if hard_block:
        return 100, flags, True

    # --- High-risk (non-hard-block) penalties -----------------------------
    risk = 0

    # Free-mail recruiter claiming a major enterprise.
    payload_blob = ""
    try:
        payload_blob = str(raw.raw_payload or "")
    except Exception:
        payload_blob = ""
    emails = _extract_emails(scan_text) + _extract_emails(payload_blob)
    freemail_hit = False
    for email in emails:
        domain = email.rsplit("@", 1)[-1].strip().lower().rstrip(".")
        if domain in _FREEMAIL_DOMAINS:
            freemail_hit = True
            break
    if freemail_hit and _ENTERPRISE_CLAIM_RE.search(scan_text):
        risk += 30
        flags.append("freemail_recruiter_enterprise_claim")

    # Unrealistic remote data-entry hourly pay.
    is_data_entry = bool(_DATA_ENTRY_TITLE_RE.search(title) or _DATA_ENTRY_TITLE_RE.search(scan_text))
    is_remote = (
        str(getattr(raw.remote_mode, "value", raw.remote_mode)).lower() == "remote"
        or bool(_REMOTE_RE.search(location + " " + scan_text))
    )
    no_experience = bool(_NO_EXPERIENCE_RE.search(scan_text) or _DATA_ENTRY_TITLE_RE.search(title))
    if is_data_entry and is_remote and no_experience:
        threshold = 38.0
        try:
            threshold = float(
                cfg.rubric.get("pay_floors", {}).get(
                    "data_entry_suspicious_hourly_usd_max", threshold
                )
            )
        except Exception:
            threshold = 38.0
        hourly_usd = _structured_hourly_usd(raw, default_currency="USD")
        if hourly_usd is None:
            hourly_usd = _max_text_hourly_usd(scan_text, default_currency="USD")
        if hourly_usd is not None and hourly_usd > threshold:
            risk += 35
            flags.append("unrealistic_data_entry_hourly_pay")

    # Vague hype with no verifiable company.
    company_norm = re.sub(r"\s+", " ", company.strip().lower())
    company_unverifiable = (
        company_norm in _GENERIC_COMPANIES
        or bool(_GENERIC_COMPANY_RE.match(company_norm))
        or "confidential" in company_norm
        or "undisclosed" in company_norm
        or "our client" in company_norm
    )
    hype_hits = {m.group(0).lower() for m in _HYPE_RE.finditer(scan_text)}
    if company_unverifiable and hype_hits:
        risk += 25
        flags.append("vague_hype_no_verifiable_company")

    flags = _dedupe(flags)
    return min(64, max(0, int(risk))), flags, False
