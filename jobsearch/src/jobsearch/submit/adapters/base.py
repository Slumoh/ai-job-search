"""Base submission adapter contracts and shared deterministic prefill helpers.

Playwright is imported lazily/optionally so unit tests can inject lightweight
mock page objects and still exercise the exact same deterministic flow.
"""

from __future__ import annotations

import inspect
import ipaddress
import json
import os
import socket
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

from jobsearch.config import RuntimeConfig
from jobsearch.db.store import JobStore
from jobsearch.models import CandidateProfile, SubmissionTier
from jobsearch.submit.answer_bank import resolve_form_fields
from jobsearch.submit.detectors import detect_blockers

STANDARD_FIELD_DEFINITIONS: list[dict[str, Any]] = [
    {"name": "first_name", "label": "First name", "type": "text"},
    {"name": "last_name", "label": "Last name", "type": "text"},
    {"name": "full_name", "label": "Full name", "type": "text"},
    {"name": "email", "label": "Email", "type": "email"},
    {"name": "phone", "label": "Phone", "type": "tel"},
    {"name": "city", "label": "City", "type": "text"},
    {"name": "location", "label": "Location", "type": "text"},
    {"name": "linkedin", "label": "LinkedIn profile", "type": "url"},
    {"name": "github", "label": "GitHub profile", "type": "url"},
    {"name": "portfolio", "label": "Portfolio / website", "type": "url"},
    {"name": "work_authorization", "label": "Work authorization", "type": "text"},
    {"name": "sponsorship", "label": "Will you require sponsorship?", "type": "text"},
    {"name": "notice_period", "label": "Notice period", "type": "text"},
    {"name": "availability", "label": "Availability / hours per week", "type": "text"},
    {"name": "salary_expectation", "label": "Salary expectation", "type": "text"},
    {"name": "willing_to_relocate", "label": "Willing to relocate?", "type": "text"},
]

STANDARD_CANONICAL_KEYS = {f["name"] for f in STANDARD_FIELD_DEFINITIONS}

_PAGE_FIELD_DISCOVERY_JS = """
() => Array.from(document.querySelectorAll('input, textarea, select')).map(el => {
  const id = el.id || '';
  let label = '';
  if (id) {
    try {
      const l = document.querySelector('label[for="' + id.replace(/"/g, '\\\\"') + '"]');
      if (l) label = l.innerText || l.textContent || '';
    } catch (e) {}
  }
  if (!label) {
    const parent = el.closest('label');
    if (parent) label = parent.innerText || parent.textContent || '';
  }
  if (!label) label = el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
  const cls = (el.className || '').toString();
  return {
    name: el.name || '',
    id: id,
    label: (label || '').trim(),
    type: (el.type || el.tagName || '').toLowerCase(),
    tag: (el.tagName || '').toLowerCase(),
    placeholder: el.getAttribute('placeholder') || '',
    autocomplete: el.getAttribute('autocomplete') || '',
    required: !!el.required,
    options: el.tagName && el.tagName.toLowerCase() === 'select'
      ? Array.from(el.options).map(o => o.text)
      : [],
    react_select: cls.includes('select__input') || !!el.closest('[class*="select__"]')
  };
})
"""

_LOCATOR_FIELD_DISCOVERY_JS = """
els => els.map(el => {
  const id = el.id || '';
  let label = '';
  if (id) {
    try {
      const l = document.querySelector('label[for="' + id.replace(/"/g, '\\\\"') + '"]');
      if (l) label = l.innerText || l.textContent || '';
    } catch (e) {}
  }
  if (!label) {
    const parent = el.closest('label');
    if (parent) label = parent.innerText || parent.textContent || '';
  }
  if (!label) label = el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
  const cls = (el.className || '').toString();
  return {
    name: el.name || '',
    id: id,
    label: (label || '').trim(),
    type: (el.type || el.tagName || '').toLowerCase(),
    tag: (el.tagName || '').toLowerCase(),
    placeholder: el.getAttribute('placeholder') || '',
    autocomplete: el.getAttribute('autocomplete') || '',
    required: !!el.required,
    options: el.tagName && el.tagName.toLowerCase() === 'select'
      ? Array.from(el.options).map(o => o.text)
      : [],
    react_select: cls.includes('select__input') || !!el.closest('[class*="select__"]')
  };
})
"""


@dataclass
class AdapterResult:
    status: str
    confirmation_id: str | None = None
    pre_submit_screenshot: str | None = None
    post_submit_screenshot: str | None = None
    readback_mismatches: list[str] = field(default_factory=list)
    unknown_questions: list[str] = field(default_factory=list)
    blockers: list[dict[str, str]] = field(default_factory=list)
    notes: str = ""
    apply_pack_path: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "confirmation_id": self.confirmation_id,
            "pre_submit_screenshot": self.pre_submit_screenshot,
            "post_submit_screenshot": self.post_submit_screenshot,
            "readback_mismatches": list(self.readback_mismatches),
            "unknown_questions": list(self.unknown_questions),
            "blockers": [dict(b) for b in self.blockers],
            "notes": self.notes,
            "apply_pack_path": self.apply_pack_path,
        }


def select_adapter(job: dict[str, Any]) -> str:
    """Deterministically route a job to a submission adapter.

    Returns one of: ``direct_email | greenhouse | lever | ashby | human_pack``.
    """
    apply_url = str(job.get("apply_url") or "").strip()
    canonical_url = str(job.get("canonical_url") or "").strip()
    ats_vendor = str(job.get("ats_vendor") or "").strip().lower()
    submission_tier = str(job.get("submission_tier") or "").strip().lower()

    if apply_url.lower().startswith("mailto:") or "mailto:" in apply_url.lower():
        return "direct_email"
    if ats_vendor in {"email", "direct_email", "tier1_email"} or submission_tier == "tier1_email":
        return "direct_email"

    urls = [u for u in (apply_url, canonical_url) if u]
    hosts: list[str] = []
    for url in urls:
        try:
            host = (urlparse(url).hostname or "").lower()
        except Exception:
            host = ""
        if host:
            hosts.append(host)

    if "greenhouse" in ats_vendor or any(
        h == "greenhouse.io" or h.endswith(".greenhouse.io") or h.endswith("grnhse.com")
        for h in hosts
    ):
        return "greenhouse"
    if "lever" in ats_vendor or any(h == "lever.co" or h.endswith(".lever.co") for h in hosts):
        return "lever"
    if "ashby" in ats_vendor or any(h == "ashbyhq.com" or h.endswith(".ashbyhq.com") for h in hosts):
        return "ashby"
    return "human_pack"


class SubmissionAdapter(ABC):
    """Abstract base class for all submission-tier adapters."""

    adapter_name: str = "base"
    submission_tier: SubmissionTier = SubmissionTier.TIER3_HUMAN_PACK
    expected_domains: list[str] = []

    def __init__(
        self,
        cfg: RuntimeConfig,
        store: JobStore,
        profile: CandidateProfile | None = None,
        *,
        dry_run: bool | None = None,
        page_factory: Any = None,
        artifacts_dir: Path | str | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.profile = profile if profile is not None else cfg.load_profile()
        if dry_run is None:
            dry_run = bool(cfg.pipeline.get("autonomy", {}).get("dry_run", True))
        self.dry_run = bool(dry_run)
        self.page_factory = page_factory
        self.artifacts_dir = Path(artifacts_dir) if artifacts_dir else Path(cfg.artifacts_dir)

    @abstractmethod
    def run(
        self,
        job: dict[str, Any],
        application: dict[str, Any] | None = None,
        *,
        answers: dict[str, str] | None = None,
        documents: dict[str, str] | None = None,
    ) -> AdapterResult:
        raise NotImplementedError

    def execute(
        self,
        job: dict[str, Any],
        application: dict[str, Any] | None = None,
        *,
        answers: dict[str, str] | None = None,
        documents: dict[str, str] | None = None,
    ) -> AdapterResult:
        return self.run(job, application, answers=answers, documents=documents)

    def prefill(
        self,
        job: dict[str, Any],
        application: dict[str, Any] | None = None,
        *,
        answers: dict[str, str] | None = None,
        documents: dict[str, str] | None = None,
    ) -> AdapterResult:
        return self.run(job, application, answers=answers, documents=documents)

    # ------------------------------------------------------------------
    # Browser / page lifecycle
    # ------------------------------------------------------------------
    @contextmanager
    def _open_page(self, url: str) -> Iterator[Any | None]:
        if self.page_factory is not None:
            page = _call_page_factory(self.page_factory, url)
            if page is not None and not hasattr(page, "locator") and callable(getattr(page, "new_page", None)):
                try:
                    page = page.new_page()
                except Exception:
                    pass
            if page is not None:
                self._install_route_guard(page)
            yield page
            return

        if self.dry_run:
            yield None
            return

        try:
            from playwright.sync_api import sync_playwright  # optional dependency
        except Exception as exc:  # pragma: no cover - requires live browser
            raise RuntimeError(
                "Playwright is required for live ATS prefill; install jobsearch[browser]"
            ) from exc

        browser_cfg = self.cfg.pipeline.get("browser", {}) or {}
        launch_kwargs: dict[str, Any] = {
            "headless": bool(browser_cfg.get("headless", True)),
            "args": _browser_launch_args(),
        }
        executable = resolve_chromium_executable(self.cfg)
        if executable:
            launch_kwargs["executable_path"] = executable

        with sync_playwright() as playwright:  # pragma: no cover - requires live browser
            browser = playwright.chromium.launch(**launch_kwargs)
            context = browser.new_context(
                viewport={
                    "width": int(browser_cfg.get("viewport_width", 1280)),
                    "height": int(browser_cfg.get("viewport_height", 900)),
                },
                locale=str(browser_cfg.get("locale", "en-AU")),
                timezone_id=str(browser_cfg.get("timezone", "Australia/Sydney")),
            )
            page = context.new_page()
            self._install_route_guard(page)
            try:
                yield page
            finally:
                try:
                    context.close()
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass

    def _install_route_guard(self, page: Any) -> None:
        """Abort redirects/subresources targeting unsafe or non-HTTPS hosts."""
        route_fn = getattr(page, "route", None)
        if not callable(route_fn):
            return

        def _guard(route: Any, *_args: Any, **_kwargs: Any) -> None:
            request = getattr(route, "request", None)
            url = str(getattr(request, "url", "") or "")
            reason = self._route_block_reason(url)
            try:
                if reason:
                    route.abort()
                else:
                    route.continue_()
            except Exception:
                pass

        try:
            route_fn("**/*", _guard)
        except Exception:
            pass

    def _route_block_reason(self, url: str) -> str | None:
        raw = str(url or "").strip()
        if not raw:
            return "empty request URL"
        try:
            parsed = urlparse(raw)
        except Exception as exc:
            return f"invalid request URL: {exc}"
        scheme = (parsed.scheme or "").lower()
        if scheme != "https":
            return f"non-https request scheme '{scheme or '<none>'}'"
        if parsed.username or parsed.password:
            return "request URL with embedded credentials"
        host = (parsed.hostname or "").strip().rstrip(".").lower()
        if not host:
            return "request URL missing hostname"
        if "%" in host:
            return "percent-encoded hostnames are not allowed"
        if host in _BLOCKED_HOSTNAMES or host.endswith(".localhost") or host.endswith(".internal"):
            return f"blocked internal hostname: {host}"
        try:
            literal_ip: ipaddress._BaseAddress | None = ipaddress.ip_address(host)
        except ValueError:
            literal_ip = None
        if literal_ip is not None:
            if _is_blocked_ip(literal_ip):
                return f"blocked private/loopback/link-local/metadata/CGNAT IP: {literal_ip}"
            return None
        try:
            resolved_ips = _resolve_host_ips(host)
        except Exception as exc:
            return f"could not resolve host for route guard: {host}: {exc}"
        for ip_str in resolved_ips:
            try:
                resolved_ip = ipaddress.ip_address(ip_str)
            except ValueError:
                continue
            if _is_blocked_ip(resolved_ip):
                return f"hostname {host} resolves to blocked IP {resolved_ip}"
        return None

    def _resolve_form_root(self, page: Any) -> Any:
        """Resolve an embedded ATS iframe/frame when present; default is page."""
        frames = getattr(page, "frames", None)
        if isinstance(frames, (list, tuple)):
            for frame in frames:
                if frame is page:
                    continue
                frame_url = str(getattr(frame, "url", "") or "")
                if frame_url and self._host_is_expected(frame_url):
                    if hasattr(frame, "locator"):
                        return frame
        frame_locator = getattr(page, "frame_locator", None)
        if callable(frame_locator):
            for selector in (
                "iframe#grnhse_iframe",
                "iframe[src*='greenhouse.io']",
                "iframe[title*='Greenhouse']",
            ):
                try:
                    loc = page.locator(selector)
                    if _locator_count(loc) > 0:
                        return frame_locator(selector)
                except Exception:
                    continue
            if not isinstance(frames, (list, tuple)):
                # Mock pages may expose only a frame_locator without a frames list.
                try:
                    return frame_locator("iframe#grnhse_iframe")
                except Exception:
                    pass
        return page

    def _host_is_expected(self, url: str) -> bool:
        try:
            host = (urlparse(url).hostname or "").lower()
        except Exception:
            return False
        if not host:
            return False
        for domain in self.expected_domains:
            d = str(domain).lower().removeprefix("www.").strip(".")
            if host == d or host.endswith("." + d):
                return True
        return False

    def _validate_target_url(self, url: str) -> str | None:
        """Validate ``url`` before browser navigation (HTTPS + SSRF + static domain guard).

        Returns ``None`` when safe, otherwise a human-readable block reason.
        """
        raw = str(url or "").strip()
        if not raw:
            return "empty apply URL"
        try:
            parsed = urlparse(raw)
        except Exception as exc:
            return f"invalid URL: {exc}"
        scheme = (parsed.scheme or "").lower()
        if scheme != "https":
            return f"refusing non-https apply URL scheme '{scheme or '<none>'}'"
        if parsed.username or parsed.password:
            return "refusing URL with embedded credentials"
        host = (parsed.hostname or "").strip().rstrip(".").lower()
        if not host:
            return "apply URL missing hostname"
        if "%" in host:
            return "percent-encoded hostnames are not allowed"

        allow_local = _allow_private_network(self.cfg)
        if host in _BLOCKED_HOSTNAMES or host.endswith(".localhost") or host.endswith(".internal"):
            if not allow_local:
                return f"blocked internal hostname: {host}"

        # Static allowlist check must happen BEFORE any DNS lookup so arbitrary
        # job-supplied hosts never trigger network resolution.
        if not self.expected_domains or not self._host_is_expected(raw):
            allowed = ", ".join(str(d) for d in self.expected_domains) or "none"
            return f"host '{host}' is not in adapter allowed domains ({allowed})"

        try:
            literal_ip: ipaddress._BaseAddress | None = ipaddress.ip_address(host)
        except ValueError:
            literal_ip = None
        if literal_ip is not None:
            if _is_blocked_ip(literal_ip) and not allow_local:
                return f"blocked private/loopback/link-local/metadata/CGNAT IP: {literal_ip}"
        else:
            resolved_ips = _resolve_host_ips(host)
            if not resolved_ips and not allow_local:
                return f"could not resolve host for SSRF check: {host}"
            for ip_str in resolved_ips:
                try:
                    resolved_ip = ipaddress.ip_address(ip_str)
                except ValueError:
                    continue
                if _is_blocked_ip(resolved_ip) and not allow_local:
                    return f"hostname {host} resolves to blocked IP {resolved_ip}"
        return None

    # ------------------------------------------------------------------
    # Signals, blockers, screenshots
    # ------------------------------------------------------------------
    def _expected_domains_for_job(self, job: dict[str, Any]) -> list[str]:
        # Only static adapter domains are trusted; never append job-supplied hosts.
        _ = job
        return list(self.expected_domains)

    def _collect_signals(self, page: Any, root: Any, fallback_url: str) -> tuple[str, str, str]:
        urls: list[str] = []
        page_url = getattr(page, "url", None)
        if isinstance(page_url, str) and page_url:
            urls.append(page_url)
        root_url = getattr(root, "url", None)
        if isinstance(root_url, str) and root_url and root_url not in urls:
            urls.append(root_url)
        url = urls[0] if urls else fallback_url

        html_parts: list[str] = []
        text_parts: list[str] = []
        seen: set[int] = set()
        for obj in (page, root):
            if obj is None or id(obj) in seen:
                continue
            seen.add(id(obj))
            html = _safe_call(obj, "content")
            if isinstance(html, bytes):
                html = html.decode("utf-8", errors="replace")
            if isinstance(html, str) and html:
                html_parts.append(html)
            text = _safe_call(obj, "inner_text", "body")
            if text is None:
                text = _safe_call(obj, "text_content", "body")
            if isinstance(text, str) and text:
                text_parts.append(text)
        return url, "\n".join(text_parts), "\n".join(html_parts)

    def _detect_page_blockers(self, page: Any, root: Any, job: dict[str, Any], fallback_url: str) -> list[dict[str, str]]:
        url, text, html = self._collect_signals(page, root, fallback_url)
        expected = self._expected_domains_for_job(job)
        return detect_blockers(url, text, html, expected_domains=expected)

    def _capture_screenshot(self, page: Any, job_id: int, label: str) -> str | None:
        if page is None:
            return None
        directory = self.artifacts_dir / "submit_evidence"
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        path = directory / f"job_{job_id}_{label}_{stamp}.png"
        fn = getattr(page, "screenshot", None)
        if not callable(fn):
            return None
        try:
            fn(path=str(path), full_page=True)
        except TypeError:
            try:
                fn(path=str(path))
            except TypeError:
                try:
                    fn()
                except Exception:
                    return None
            except Exception:
                return None
        except Exception:
            return None
        return str(path)

    # ------------------------------------------------------------------
    # Field discovery & interaction helpers
    # ------------------------------------------------------------------
    def _discover_fields(self, root: Any, page: Any) -> list[dict[str, Any]]:
        for obj in (root, page):
            if obj is None:
                continue
            form_fields = getattr(obj, "form_fields", None)
            if isinstance(form_fields, list):
                return [dict(f) for f in form_fields if isinstance(f, dict)]
        for obj in (root, page):
            if obj is None:
                continue
            if callable(getattr(obj, "evaluate", None)):
                result = _safe_call(obj, "evaluate", _PAGE_FIELD_DISCOVERY_JS)
                if isinstance(result, list) and all(isinstance(x, dict) for x in result):
                    return [dict(x) for x in result]
        for obj in (root, page):
            if obj is None:
                continue
            locator = _safe_call(obj, "locator", "input, textarea, select")
            if locator is not None and callable(getattr(locator, "evaluate_all", None)):
                result = _safe_call(locator, "evaluate_all", _LOCATOR_FIELD_DISCOVERY_JS)
                if isinstance(result, list) and all(isinstance(x, dict) for x in result):
                    return [dict(x) for x in result]
        return []

    def _find_locator(self, root: Any, selectors: list[str] | tuple[str, ...]) -> tuple[Any | None, str | None]:
        for selector in selectors:
            if not selector:
                continue
            loc = _safe_call(root, "locator", selector)
            if loc is None:
                continue
            if _locator_count(loc) <= 0:
                continue
            single = _locator_single(loc)
            if single is not None:
                return single, selector
        return None, None

    def _standard_values(self, tailoring_answers: dict[str, str] | None) -> dict[str, str]:
        resolved, _ = resolve_form_fields(
            [dict(f) for f in STANDARD_FIELD_DEFINITIONS], self.profile, tailoring_answers
        )
        return {str(k): str(v) for k, v in resolved.items()}

    def _fill_locator(self, target: Any, value: Any) -> bool:
        if target is None:
            return False
        text = str(value)
        fill = getattr(target, "fill", None)
        if callable(fill):
            try:
                fill(text)
                return True
            except TypeError:
                try:
                    fill(text, timeout=5000)
                    return True
                except Exception:
                    pass
            except Exception:
                pass
        type_fn = getattr(target, "type", None)
        if callable(type_fn):
            try:
                type_fn(text)
                return True
            except TypeError:
                try:
                    type_fn(text, delay=10)
                    return True
                except Exception:
                    pass
            except Exception:
                pass
        return False

    def _select_locator(self, target: Any, value: Any) -> bool:
        if target is None:
            return False
        text = str(value)
        select_option = getattr(target, "select_option", None)
        if callable(select_option):
            for call in (
                {"label": text},
                {"value": text},
            ):
                try:
                    select_option(**call)
                    return True
                except Exception:
                    pass
            try:
                select_option(text)
                return True
            except Exception:
                pass
            try:
                select_option(label=text, timeout=5000)
                return True
            except Exception:
                pass
        return False

    def _read_locator(self, target: Any) -> str | None:
        if target is None:
            return None
        input_value = getattr(target, "input_value", None)
        if callable(input_value):
            try:
                val = input_value()
                if val is not None:
                    return str(val)
            except Exception:
                pass
        get_attr = getattr(target, "get_attribute", None)
        if callable(get_attr):
            try:
                val = get_attr("value")
                if val is not None:
                    return str(val)
            except Exception:
                pass
        return None

    def _get_text(self, target: Any) -> str:
        if target is None:
            return ""
        for meth in ("inner_text", "text_content"):
            fn = getattr(target, meth, None)
            if callable(fn):
                try:
                    val = fn()
                    if val is not None:
                        return str(val)
                except Exception:
                    pass
        get_attr = getattr(target, "get_attribute", None)
        if callable(get_attr):
            for attr in ("aria-label", "value", "name"):
                try:
                    val = get_attr(attr)
                    if val:
                        return str(val)
                except Exception:
                    pass
        return ""

    def _get_attribute(self, target: Any, name: str) -> str | None:
        if target is None:
            return None
        fn = getattr(target, "get_attribute", None)
        if not callable(fn):
            return None
        try:
            val = fn(name)
            return str(val) if val is not None else None
        except Exception:
            return None

    def _is_non_text_or_choice_input(self, target: Any) -> bool:
        el_type = self._get_attribute(target, "type")
        if el_type is None:
            raw = getattr(target, "type", None)
            if isinstance(raw, str):
                el_type = raw
        el_type = (el_type or "").strip().lower()
        if el_type in {"checkbox", "radio", "file", "hidden", "submit", "button", "reset", "image"}:
            return True
        return False

    def _blur(self, target: Any) -> None:
        if target is None:
            return
        fn = getattr(target, "blur", None)
        if callable(fn):
            try:
                fn()
                return
            except Exception:
                pass
        press = getattr(target, "press", None)
        if callable(press):
            try:
                press("Tab")
                return
            except Exception:
                pass
        dispatch = getattr(target, "dispatch_event", None)
        if callable(dispatch):
            try:
                dispatch("blur")
            except Exception:
                pass

    def _type_sequentially(self, target: Any, text: str) -> bool:
        if target is None:
            return False
        for meth, kwargs in (
            ("press_sequentially", {}),
            ("type", {}),
            ("type", {"delay": 15}),
        ):
            fn = getattr(target, meth, None)
            if callable(fn):
                try:
                    fn(text, **kwargs)
                    return True
                except TypeError:
                    continue
                except Exception:
                    continue
        press = getattr(target, "press", None)
        if callable(press):
            typed = False
            try:
                for ch in text:
                    press(ch)
                    typed = True
                return typed
            except Exception:
                pass
        return False

    def _fill_react_select(
        self, root: Any, field: dict[str, Any], value: str
    ) -> tuple[bool, bool, str | None, str]:
        """React-Select heuristics: click, type character-by-character, choose option."""
        field_id = str(field.get("id") or field.get("selector") or "")
        name = str(field.get("name") or "")
        label = str(field.get("label") or field_id or name or "react-select")
        selectors: list[str] = []
        if field.get("selector"):
            selectors.append(str(field["selector"]))
        if field_id:
            selectors.extend([f"#{field_id}", f"#{field_id} input"])
        if name:
            selectors.extend([f'input[name="{name}"]', f'[name="{name}"]'])
        target, _ = self._find_locator(root, selectors)
        if target is None:
            return False, False, None, label

        click = getattr(target, "click", None)
        if callable(click):
            try:
                click()
            except Exception:
                pass

        typed = self._type_sequentially(target, str(value))
        if not typed:
            return True, False, None, label

        option_loc = _safe_call(
            root,
            "locator",
            ".select__option, [role='option'], [class*='select__option'], [class*='option']",
        )
        chosen_option = None
        if option_loc is not None:
            count = _locator_count(option_loc)
            desired = str(value).strip().lower()
            for index in range(count):
                opt = _locator_nth(option_loc, index)
                if opt is None:
                    continue
                opt_text = self._get_text(opt).strip()
                low = opt_text.lower()
                if low and (low == desired or desired in low or low in desired):
                    chosen_option = opt
                    break
            if chosen_option is None and count > 0:
                chosen_option = _locator_nth(option_loc, 0)
        if chosen_option is not None:
            click_opt = getattr(chosen_option, "click", None)
            if callable(click_opt):
                try:
                    click_opt()
                except Exception:
                    pass
        else:
            press = getattr(target, "press", None)
            if callable(press):
                try:
                    press("Enter")
                except Exception:
                    pass
        self._blur(target)
        return True, True, self._read_locator(target), label

    def _fill_selectors(
        self,
        root: Any,
        key: str,
        selectors: list[str],
        value: str,
        *,
        allow_react_select: bool = False,
        react_select: bool = False,
        blur_after: bool = False,
    ) -> tuple[bool, bool, str | None, str]:
        """Return (present, filled_ok, actual_value, label)."""
        if react_select and allow_react_select:
            return self._fill_react_select(root, {"selector": selectors[0] if selectors else "", "name": key, "label": key}, value)
        target, _selector = self._find_locator(root, selectors)
        if target is None:
            return False, False, None, key
        if self._is_non_text_or_choice_input(target):
            # Never programmatically touch checkboxes/radios/files/hidden inputs.
            return False, False, None, key
        tag = str(getattr(target, "tag", "") or "").lower()
        if tag == "select":
            ok = self._select_locator(target, value)
        else:
            ok = self._fill_locator(target, value)
        if blur_after:
            self._blur(target)
        return True, ok, self._read_locator(target), key

    def _field_selectors(self, field: dict[str, Any]) -> list[str]:
        selectors: list[str] = []
        if field.get("selector"):
            selectors.append(str(field["selector"]))
        field_id = str(field.get("id") or "")
        name = str(field.get("name") or field.get("key") or "")
        if field_id:
            selectors.append(f"#{field_id}")
        if name:
            escaped = name.replace('"', '\\"')
            selectors.append(f'[name="{escaped}"]')
            selectors.append(f'input[name="{escaped}"]')
            selectors.append(f'textarea[name="{escaped}"]')
            selectors.append(f'select[name="{escaped}"]')
        return selectors

    def _fill_field_dict(
        self,
        root: Any,
        field: dict[str, Any],
        value: Any,
        *,
        allow_react_select: bool,
        blur_after: bool,
    ) -> tuple[bool, bool, str | None, str]:
        ftype = str(field.get("type") or field.get("tag") or "").lower()
        field_id = str(field.get("id") or "")
        name = str(field.get("name") or field.get("key") or "")
        label = str(field.get("label") or name or field_id or "field")
        react_select = bool(field.get("react_select")) or "react-select" in ftype or "react_select" in ftype
        if react_select and allow_react_select:
            return self._fill_react_select(root, field, str(value))
        selectors = self._field_selectors(field)
        target, _ = self._find_locator(root, selectors)
        if target is None:
            return False, False, None, label
        if ftype in {"checkbox", "radio", "file", "hidden"} or self._is_non_text_or_choice_input(target):
            return False, False, None, label
        if ftype in {"select", "select-one", "select-multiple"}:
            ok = self._select_locator(target, value)
        else:
            ok = self._fill_locator(target, value)
        if blur_after:
            self._blur(target)
        return True, ok, self._read_locator(target), label

    def _upload_file(self, root: Any, selectors: list[str], path: Path) -> tuple[bool, str]:
        target, selector = self._find_locator(root, selectors)
        if target is None:
            return False, "no file input found"
        set_files = getattr(target, "set_input_files", None)
        if not callable(set_files):
            return False, "file input cannot accept uploads"
        try:
            set_files(str(path))
            return True, selector or ""
        except TypeError:
            try:
                set_files([str(path)])
                return True, selector or ""
            except Exception as exc:
                return False, str(exc)
        except Exception as exc:
            return False, str(exc)

    # ------------------------------------------------------------------
    # Document resolution
    # ------------------------------------------------------------------
    def _resolve_documents(
        self,
        job_id: int,
        application: dict[str, Any] | None,
        documents: dict[str, str] | None,
    ) -> dict[str, str]:
        resolved: dict[str, str] = {}
        id_fields = {
            "cv_pdf": "cv_document_id",
            "cv_docx": "docx_document_id",
            "cover_pdf": "cover_document_id",
            "cover_docx": None,
        }
        for kind in ("cv_pdf", "cv_docx", "cover_pdf", "cover_docx"):
            doc: dict[str, Any] | None = None
            id_field = id_fields.get(kind)
            if application and id_field and application.get(id_field):
                try:
                    with self.store.read_conn() as conn:
                        row = conn.execute(
                            "SELECT * FROM documents WHERE id = ?",
                            (int(application[id_field]),),
                        ).fetchone()
                    if row:
                        doc = dict(row)
                except Exception:
                    doc = None
            if doc is None and job_id:
                try:
                    doc = self.store.get_latest_document(job_id, kind)
                except Exception:
                    doc = None
            if doc and doc.get("file_path"):
                resolved[kind] = str(doc["file_path"])
        if documents:
            for kind, path in documents.items():
                if path:
                    resolved[str(kind)] = str(path)
        return resolved

    # ------------------------------------------------------------------
    # Shared deterministic prefill flow (never clicks submit)
    # ------------------------------------------------------------------
    def _execute_prefill(
        self,
        job: dict[str, Any],
        application: dict[str, Any] | None = None,
        *,
        answers: dict[str, str] | None = None,
        documents: dict[str, str] | None = None,
        standard_selectors: dict[str, list[str]] | None = None,
        file_upload_selectors: list[str] | None = None,
        allow_react_select: bool = False,
        blur_after: bool = False,
        skip_choice_types: bool = True,
        extra_notes: str = "",
        react_select_keys: set[str] | None = None,
    ) -> AdapterResult:
        job_id = int(job.get("id") or 0)
        target_url = str(job.get("apply_url") or job.get("canonical_url") or "").strip()
        tailoring = {str(k): str(v) for k, v in (answers or {}).items() if v is not None and str(v).strip()}

        if application:
            plan = _parse_json_dict(application.get("tailoring_plan_json"))
            for k, v in (plan.get("screening_answers") or {}).items():
                if v is not None and str(v).strip():
                    tailoring.setdefault(str(k), str(v))
            app_answers = _parse_json_dict(application.get("answers_json"))
            for k, v in app_answers.items():
                if isinstance(v, (str, int, float, bool)) and str(v).strip():
                    tailoring.setdefault(str(k), str(v))

        std = self._standard_values(tailoring)

        if not target_url:
            return AdapterResult(
                status="needs_user",
                notes="No apply URL available for prefill.",
            )

        url_error = self._validate_target_url(target_url)
        if url_error:
            return AdapterResult(
                status="needs_user",
                blockers=[
                    {
                        "type": "unsafe_url",
                        "reason": f"Blocked unsafe apply URL: {url_error}",
                        "evidence": target_url,
                    }
                ],
                notes=(
                    "Blocked unsafe apply URL — stopped before browser navigation. "
                    f"{url_error}"
                ),
            )

        if self.page_factory is None and self.dry_run:
            notes = (
                "Dry run: simulated prefill completely without launching a live browser "
                "or clicking any submit button."
            )
            if extra_notes:
                notes = f"{notes} {extra_notes}"
            return AdapterResult(status="prefilled", notes=notes)

        with self._open_page(target_url) as page:
            if page is None:
                notes = (
                    "Dry run: simulated prefill completely without launching a live browser "
                    "or clicking any submit button."
                )
                if extra_notes:
                    notes = f"{notes} {extra_notes}"
                return AdapterResult(status="prefilled", notes=notes)

            goto_error: str | None = None
            goto = getattr(page, "goto", None)
            if callable(goto):
                browser_cfg = self.cfg.pipeline.get("browser", {}) or {}
                try:
                    nav_timeout_ms = int(browser_cfg.get("navigation_timeout_ms") or 30000)
                except (TypeError, ValueError):
                    nav_timeout_ms = 30000
                try:
                    goto(
                        target_url,
                        wait_until="domcontentloaded",
                        timeout=nav_timeout_ms,
                    )
                except TypeError:
                    try:
                        goto(target_url, timeout=nav_timeout_ms)
                    except TypeError:
                        try:
                            goto(target_url)
                        except Exception as exc:
                            goto_error = str(exc)
                    except Exception as exc:
                        goto_error = str(exc)
                except Exception as exc:
                    goto_error = str(exc)
            if goto_error:
                return AdapterResult(
                    status="needs_user",
                    blockers=[
                        {
                            "type": "navigation_error",
                            "reason": f"Failed to load application page: {goto_error}",
                            "evidence": target_url,
                        }
                    ],
                    notes=f"Failed to load application page: {goto_error}",
                )

            root = self._resolve_form_root(page)
            blockers = self._detect_page_blockers(page, root, job, target_url)
            if blockers:
                shot = self._capture_screenshot(page, job_id, "pre_submit_blocked")
                summary = "; ".join(f"{b.get('type')}: {b.get('reason')}" for b in blockers)
                notes = f"Compliance blocker detected — stopped. Human action required. {summary}"
                if extra_notes:
                    notes = f"{notes} {extra_notes}"
                return AdapterResult(
                    status="needs_user",
                    pre_submit_screenshot=shot,
                    blockers=blockers,
                    notes=notes,
                )

            discovered = self._discover_fields(root, page)
            processing_fields: list[dict[str, Any]] = []
            skipped_choice_fields: list[dict[str, Any]] = []
            for f in discovered:
                ftype = str(f.get("type") or f.get("tag") or "").lower()
                if ftype in {"file", "hidden", "submit", "button", "reset", "image"}:
                    continue
                if ftype in {"checkbox", "radio"} and skip_choice_types:
                    skipped_choice_fields.append(f)
                    continue
                processing_fields.append(f)

            discovered_answers: dict[str, Any] = {}
            unknown_questions: list[str] = []
            if processing_fields:
                discovered_answers, unknown_questions = resolve_form_fields(
                    processing_fields, self.profile, tailoring
                )

            mismatches: list[str] = []
            filled_count = 0
            standard_present: set[str] = set()

            # 1. Fill standard canonical fields via adapter selectors.
            if standard_selectors:
                for canonical, selectors in standard_selectors.items():
                    if canonical not in std or not selectors:
                        continue
                    react = canonical in (react_select_keys or set())
                    present, ok, actual, label = self._fill_selectors(
                        root,
                        canonical,
                        selectors,
                        std[canonical],
                        allow_react_select=allow_react_select,
                        react_select=react,
                        blur_after=blur_after,
                    )
                    if not present:
                        continue
                    standard_present.add(canonical)
                    if not ok:
                        mismatches.append(f"{label}: failed to fill expected value '{std[canonical]}'")
                        continue
                    filled_count += 1
                    if actual is not None and str(actual).strip() != str(std[canonical]).strip():
                        mismatches.append(
                            f"{label}: expected '{std[canonical]}' but read back '{actual}'"
                        )

            # 2. Fill any additional discovered/custom resolved fields.
            field_by_key: dict[str, dict[str, Any]] = {}
            for f in processing_fields:
                for key in (f.get("name"), f.get("id"), f.get("key")):
                    if key:
                        field_by_key[str(key)] = f
            for key, value in discovered_answers.items():
                if key in STANDARD_CANONICAL_KEYS and key in standard_present:
                    continue
                field = field_by_key.get(str(key)) or {"name": str(key)}
                present, ok, actual, label = self._fill_field_dict(
                    root,
                    field,
                    value,
                    allow_react_select=allow_react_select,
                    blur_after=blur_after,
                )
                if not present:
                    continue
                if not ok:
                    mismatches.append(f"{label}: failed to fill expected value '{value}'")
                    continue
                filled_count += 1
                if actual is not None and str(actual).strip() != str(value).strip():
                    mismatches.append(f"{label}: expected '{value}' but read back '{actual}'")

            # 3. Resume / CV upload.
            docs = self._resolve_documents(job_id, application, documents)
            cv_path_raw = docs.get("cv_pdf") or docs.get("cv_docx")
            upload_notes: list[str] = []
            if cv_path_raw:
                cv_path = Path(cv_path_raw)
                if cv_path.is_file():
                    if file_upload_selectors:
                        uploaded, detail = self._upload_file(root, file_upload_selectors, cv_path)
                        if uploaded:
                            upload_notes.append(f"Uploaded CV: {cv_path}")
                        elif detail == "no file input found":
                            mismatches.append("cv: resume upload field not found")
                        else:
                            mismatches.append(f"cv: failed to upload {cv_path}: {detail}")
                else:
                    mismatches.append(f"cv: file not found at {cv_path}")
            else:
                upload_notes.append("No CV file path available for upload.")

            # 4. Collect skipped checkbox/radio choices with recommended values.
            if skip_choice_types:
                choices = self._collect_choice_fields(root, skipped_choice_fields)
                for choice in choices:
                    rec_answers, _ = resolve_form_fields([choice], self.profile, tailoring)
                    recommended = next(iter(rec_answers.values()), "human confirm")
                    choice_label = str(choice.get("label") or choice.get("name") or choice.get("id") or "unlabeled")
                    kind = str(choice.get("type") or "checkbox")
                    upload_notes.append(
                        f"Skipped {kind} '{choice_label}' — recommended: {recommended}"
                    )

            shot = self._capture_screenshot(page, job_id, "pre_submit")
            notes_parts: list[str] = []
            if filled_count:
                notes_parts.append(
                    f"Prefilled {filled_count} field(s). No submit button was clicked; "
                    "human review and manual submit required."
                )
            else:
                notes_parts.append(
                    "No fields were prefilled automatically; human review and manual submit required."
                )
            if upload_notes:
                notes_parts.extend(upload_notes)
            if self.dry_run:
                notes_parts.append("Dry-run mode active (no live submission occurred).")
            if extra_notes:
                notes_parts.append(extra_notes.rstrip())

            status = "prefilled"
            if unknown_questions or mismatches:
                status = "needs_user"

            return AdapterResult(
                status=status,
                pre_submit_screenshot=shot,
                post_submit_screenshot=None,
                readback_mismatches=mismatches,
                unknown_questions=unknown_questions,
                blockers=[],
                notes="\n".join(notes_parts),
            )

    def _collect_choice_fields(
        self, root: Any, discovered_choices: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        choices: list[dict[str, Any]] = [dict(c) for c in discovered_choices]
        seen: set[tuple[str, str, str]] = set()
        for c in choices:
            seen.add(
                (
                    str(c.get("id") or ""),
                    str(c.get("name") or ""),
                    str(c.get("label") or ""),
                )
            )
        loc = _safe_call(root, "locator", "input[type='checkbox'], input[type='radio']")
        if loc is None:
            return choices
        count = _locator_count(loc)
        for index in range(count):
            el = _locator_nth(loc, index)
            if el is None:
                continue
            el_id = self._get_attribute(el, "id") or ""
            el_name = self._get_attribute(el, "name") or ""
            el_type = (self._get_attribute(el, "type") or "checkbox").lower()
            label = self._get_attribute(el, "aria-label") or ""
            if el_id:
                label_loc = _safe_call(root, "locator", f"label[for='{el_id}']")
                if label_loc is not None and _locator_count(label_loc) > 0:
                    single = _locator_single(label_loc)
                    label = label or (self._get_text(single) if single is not None else "")
            key = (el_id, el_name, label)
            if key in seen:
                continue
            seen.add(key)
            choices.append(
                {
                    "id": el_id,
                    "name": el_name,
                    "label": label or el_name or el_id,
                    "type": el_type,
                }
            )
        return choices


def _needs_no_sandbox() -> bool:
    try:
        if os.geteuid() == 0:
            return True
    except (AttributeError, OSError):
        pass
    try:
        return Path("/.dockerenv").exists()
    except OSError:
        return False


def _browser_launch_args() -> list[str]:
    args: list[str] = []
    if _needs_no_sandbox():
        args.append("--no-sandbox")
    args.append("--disable-dev-shm-usage")
    return args


def resolve_chromium_path(configured: str | Path | None) -> str | None:
    """Safely resolve a binary, executable script, or one-line text pointer.

    Reads at most 4096 bytes via a streaming file handle (never reading a whole
    potentially huge file) and never returns an unreadable or dangling text
    pointer.
    """
    if configured is None:
        return None
    raw = str(configured).strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    try:
        if path.is_dir():
            for name in (
                "chromium",
                "chromium-browser",
                "google-chrome",
                "google-chrome-stable",
                "chrome",
                "headless_shell",
            ):
                candidate = path / name
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return str(candidate)
            return None
        if not path.is_file():
            return None
    except OSError:
        return None
    try:
        with path.open("rb") as handle:
            head = handle.read(4096)
    except OSError:
        return None
    if not head:
        return str(path) if os.access(path, os.X_OK) else None
    is_binary = (
        head.startswith(b"\x7fELF")
        or head.startswith(b"\xcf\xfa\xed\xfe")
        or head.startswith(b"\xfe\xed\xfa\xcf")
        or head.startswith(b"\xca\xfe\xba\xbe")
        or b"\x00" in head[:1024]
    )
    if is_binary:
        return str(path) if os.access(path, os.X_OK) else None
    try:
        text = head.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError:
        return str(path) if os.access(path, os.X_OK) else None
    if not text:
        return str(path) if os.access(path, os.X_OK) else None
    first_line = text.splitlines()[0].strip().strip('"').strip("'")
    looks_like_pointer = (
        "\n" not in text
        and len(text) <= 1024
        and not first_line.startswith("#!")
        and (first_line.startswith("/") or first_line.startswith("~") or "/" in first_line)
    )
    if looks_like_pointer:
        target = Path(first_line).expanduser()
        try:
            if target.exists() and target.is_file() and os.access(target, os.X_OK):
                return str(target)
        except OSError:
            pass
        # A path-like text pointer whose target is missing/broken is never
        # returned as an executable.
        return None
    return str(path) if os.access(path, os.X_OK) else None


def _fallback_resolve_chromium_executable(cfg: RuntimeConfig) -> str | None:
    browser_cfg = cfg.pipeline.get("browser", {}) or {}
    configured = str(
        browser_cfg.get("chromium_executable")
        or os.environ.get("CHROMIUM_EXECUTABLE")
        or ""
    ).strip()
    if not configured:
        return None
    return resolve_chromium_path(configured)


def resolve_chromium_executable(cfg: RuntimeConfig) -> str | None:
    """Resolve configured Chromium, following Hermes text pointer files.

    Delegates to the PDF renderer's resolver, then validates the result so a
    dangling/broken text pointer is never handed to Playwright.
    """
    try:
        from jobsearch.tailor.renderer_chromium import find_chromium_executable
    except Exception:
        return _fallback_resolve_chromium_executable(cfg)

    try:
        resolved = find_chromium_executable(cfg)
    except Exception:
        return _fallback_resolve_chromium_executable(cfg)

    if resolved:
        return resolve_chromium_path(resolved)
    return _fallback_resolve_chromium_executable(cfg)


# ----------------------------------------------------------------------
# Generic helper functions
# ----------------------------------------------------------------------
_METADATA_IPS = {
    "169.254.169.254",  # AWS / GCP / Azure / OpenStack IMDS
    "100.100.100.200",  # Alibaba Cloud IMDS
    "168.63.129.16",  # Azure WireServer
    "169.254.170.2",  # AWS ECS task metadata
}

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")

_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
    "instance-data.ec2.internal",
    "host.docker.internal",
    "gateway.docker.internal",
    "kubernetes.default.svc",
    "kubernetes.default",
}


def _is_blocked_ip(ip: Any) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if str(ip) in _METADATA_IPS:
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NETWORK:
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _resolve_host_ips(host: str) -> tuple[str, ...]:
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        return ()
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            ips.append(str(sockaddr[0]))
    return tuple(dict.fromkeys(ips))


def _allow_private_network(cfg: RuntimeConfig | None) -> bool:
    for env_name in ("JOBSEARCH_ALLOW_LOCAL_URLS", "JOBSEARCH_ALLOW_PRIVATE_NETWORK"):
        if os.environ.get(env_name, "").strip().lower() in {"1", "true", "yes", "on"}:
            return True
    if cfg is not None:
        browser = cfg.pipeline.get("browser", {}) or {}
        for key in ("allow_private_network", "allow_local_urls", "allow_local"):
            val = browser.get(key)
            if val is True or str(val).strip().lower() in {"1", "true", "yes", "on"}:
                return True
    return False


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def _call_page_factory(factory: Any, url: str) -> Any:
    if not callable(factory):
        return factory
    try:
        signature = inspect.signature(factory)
        positional = [
            p
            for p in signature.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in signature.parameters.values())
    except Exception:
        positional = []
        has_varargs = False
    if positional or has_varargs:
        try:
            return factory(url)
        except TypeError:
            pass
    return factory()


def _safe_call(obj: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    if obj is None:
        return None
    fn = getattr(obj, name, None)
    if not callable(fn):
        return None
    try:
        return fn(*args, **kwargs)
    except TypeError:
        try:
            return fn(*args)
        except Exception:
            return None
    except Exception:
        return None


def _locator_count(loc: Any) -> int:
    if loc is None:
        return 0
    fn = getattr(loc, "count", None)
    if callable(fn):
        try:
            return int(fn())
        except Exception:
            return 0
    return 1


def _locator_single(loc: Any) -> Any | None:
    if loc is None:
        return None
    try:
        first = getattr(loc, "first", None)
        if first is not None and first is not loc:
            return first
    except Exception:
        pass
    fn = getattr(loc, "nth", None)
    if callable(fn):
        try:
            return fn(0)
        except Exception:
            return None
    return loc


def _locator_nth(loc: Any, index: int) -> Any | None:
    if loc is None:
        return None
    fn = getattr(loc, "nth", None)
    if callable(fn):
        try:
            return fn(index)
        except Exception:
            return None
    if index == 0:
        return _locator_single(loc)
    return None


__all__ = [
    "AdapterResult",
    "SubmissionAdapter",
    "STANDARD_FIELD_DEFINITIONS",
    "STANDARD_CANONICAL_KEYS",
    "select_adapter",
]
