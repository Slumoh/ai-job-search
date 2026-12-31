"""Hermes outbox message formatting and flush helpers.

``flush_outbox`` returns formatted messages for a Hermes cron tick to deliver
over Telegram/Discord/Email. An empty list means there is nothing to send and
the cron tick should stay silent.
"""

from __future__ import annotations

import json
import re
from typing import Any

from jobsearch.config import RuntimeConfig
from jobsearch.db.store import JobStore

_MARKER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("[JOBSEARCH APPLY PACK]", re.compile(r"\[\s*JOBSEARCH\s+APPLY[\s_-]*PACK\s*\]", re.I)),
    ("[JOBSEARCH APPROVAL]", re.compile(r"\[\s*JOBSEARCH\s+APPROVAL\s*\]", re.I)),
    ("[JOBSEARCH ACTION REQUIRED]", re.compile(r"\[\s*JOBSEARCH\s+ACTION[\s_-]*REQUIRED\s*\]", re.I)),
)


def _detect_marker(row: dict[str, Any]) -> str:
    title = str(row.get("title") or "")
    body = str(row.get("body") or "")
    for text in (title, body):
        for marker, pattern in _MARKER_PATTERNS:
            if pattern.search(text):
                return marker

    severity = str(row.get("severity") or "").strip().lower().replace("-", "_")
    haystack = f"{title}\n{body}".lower()
    if severity in {"approval", "approve"}:
        return "[JOBSEARCH APPROVAL]"
    if severity in {"apply_pack", "applypack", "apply"}:
        return "[JOBSEARCH APPLY PACK]"
    if severity in {"action_required", "action", "urgent", "error"}:
        if "apply pack" in haystack or "apply_pack" in haystack or "apply-pack" in haystack:
            return "[JOBSEARCH APPLY PACK]"
        return "[JOBSEARCH ACTION REQUIRED]"
    if "apply pack" in haystack or "apply_pack" in haystack or "apply-pack" in haystack:
        return "[JOBSEARCH APPLY PACK]"
    if "approval" in haystack or "approve" in haystack and "reply" in haystack:
        return "[JOBSEARCH APPROVAL]"
    if severity == "digest":
        return "[JOBSEARCH DIGEST]"
    return "[JOBSEARCH NOTICE]"


def _strip_leading_markers(text: str) -> str:
    cleaned = str(text or "")
    for _ in range(3):
        new = re.sub(r"^\s*\[JOBSEARCH[^\]]*\]\s*", "", cleaned, flags=re.I)
        if new == cleaned:
            break
        cleaned = new
    return cleaned.strip()


def _parse_attachments(row: dict[str, Any]) -> list[str]:
    raw = row.get("attachments_json")
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if str(x).strip()]
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except Exception:
        return [raw.strip()] if raw.strip() else []
    if isinstance(parsed, list):
        return [str(x) for x in parsed if str(x).strip()]
    if isinstance(parsed, str) and parsed.strip():
        return [parsed.strip()]
    return []


def format_outbox_message(row: dict[str, Any]) -> str:
    """Format an outbox row into a crisp, scannable notification string."""
    marker = _detect_marker(row)
    title = _strip_leading_markers(str(row.get("title") or ""))
    body = _strip_leading_markers(str(row.get("body") or ""))
    # Remove marker lines repeated inside the body.
    body_lines = []
    for line in body.splitlines():
        if any(p.search(line) and p.sub("", line).strip() == "" for _, p in _MARKER_PATTERNS):
            continue
        body_lines.append(line.rstrip())
    body = "\n".join(body_lines).strip()

    app_id = row.get("application_id")
    job_id = row.get("job_id")
    # Action commands must always target the job id: Telegram/Discord/Email
    # reply handlers call ops_approve(job_id) / ops_skip(job_id) / cli approve.
    ref = job_id if job_id is not None else app_id

    lines: list[str] = [marker]
    if title:
        lines.append(title)
    if body:
        lines.append("")
        lines.append(body)

    id_parts: list[str] = []
    if app_id is not None:
        id_parts.append(f"App ID: {app_id}")
    if job_id is not None:
        id_parts.append(f"Job ID: {job_id}")
    if id_parts:
        lines.append("")
        lines.append(" | ".join(id_parts))

    attachments = _parse_attachments(row)
    if attachments:
        lines.append("")
        lines.append("Attachments:")
        for path in attachments:
            lines.append(f"- {path}")

    if ref is not None:
        lines.append("")
        if marker == "[JOBSEARCH APPROVAL]":
            lines.append(f"Reply: approve {ref} | skip {ref}")
        else:
            lines.append(f"Reply: resolved {ref}")

    message = "\n".join(lines).strip()
    message = re.sub(r"\n{3,}", "\n\n", message)
    return message


def flush_outbox(
    cfg: RuntimeConfig,
    store: JobStore,
    *,
    limit: int = 20,
    mark_sent: bool = True,
) -> list[str]:
    """Read unsent outbox rows, format them, and optionally mark them sent.

    Returns a list of formatted message strings. An empty list means there was
    nothing to send (silent Hermes cron tick).
    """
    _ = cfg
    rows = store.fetch_unsent_outbox(limit=limit)
    messages: list[str] = []
    seen_keys: set[str] = set()
    for row in rows:
        outbox_id = row.get("id")
        dedupe_key = str(row.get("dedupe_key") or outbox_id or "")
        if dedupe_key and dedupe_key in seen_keys:
            if mark_sent and outbox_id is not None:
                store.mark_outbox_sent(int(outbox_id))
            continue
        if dedupe_key:
            seen_keys.add(dedupe_key)
        try:
            message = format_outbox_message(row)
        except Exception as exc:  # pragma: no cover - defensive
            if outbox_id is not None:
                store.mark_outbox_sent(int(outbox_id), error_text=str(exc))
            continue
        if message in messages:
            if mark_sent and outbox_id is not None:
                store.mark_outbox_sent(int(outbox_id))
            continue
        messages.append(message)
        if mark_sent and outbox_id is not None:
            store.mark_outbox_sent(int(outbox_id))
    return messages


__all__ = ["format_outbox_message", "flush_outbox"]
