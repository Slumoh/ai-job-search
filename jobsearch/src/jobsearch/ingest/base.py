"""Shared ingestion primitives: SSRF guard, rate limiting, HTTP retries, parsing."""

from __future__ import annotations

import html as html_lib
import ipaddress
import logging
import math
import os
import re
import socket
import threading
import time
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from jobsearch.models import RawJob, RemoteMode

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "HermesJobSearch/0.1 (personal-job-search; contact=local)"

_METADATA_IPS = {
    "169.254.169.254",  # AWS / GCP / Azure / OpenStack IMDS
    "100.100.100.200",  # Alibaba Cloud IMDS
    "168.63.129.16",  # Azure WireServer
    "169.254.170.2",  # AWS ECS task metadata
}

_METADATA_HOSTNAMES = {
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
    "instance-data.ec2.internal",
}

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


class UnsafeUrlError(ValueError):
    """Raised when a URL fails SSRF validation."""


class SourceError(Exception):
    """Base error for source fetching."""


class SourceHttpError(SourceError):
    def __init__(
        self,
        status_code: int,
        url: str,
        *,
        retry_after: float | None = None,
        body: str = "",
    ) -> None:
        self.status_code = int(status_code)
        self.url = url
        self.retry_after = retry_after
        self.body = body[:500]
        super().__init__(f"HTTP {status_code} for {url}")


class SourceNetworkError(SourceError):
    def __init__(self, message: str, *, url: str = "") -> None:
        self.url = url
        super().__init__(message)


class CircuitOpenError(SourceError):
    """Raised when a source circuit breaker is open."""


def _env_allow_local() -> bool:
    return os.environ.get("JOBSEARCH_ALLOW_LOCAL_URLS", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _normalize_ip(ip: ipaddress._BaseAddress) -> ipaddress._BaseAddress:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_metadata_ip(ip: ipaddress._BaseAddress) -> bool:
    return str(_normalize_ip(ip)) in _METADATA_IPS


def _is_blocked_ip(ip: ipaddress._BaseAddress) -> bool:
    ip = _normalize_ip(ip)
    if str(ip) in _METADATA_IPS:
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


_dns_cache: dict[str, tuple[float, tuple[str, ...]]] = {}
_dns_lock = threading.Lock()
_DNS_TTL_S = 300.0


def _resolve_host_ips(host: str) -> tuple[str, ...]:
    now = time.monotonic()
    with _dns_lock:
        cached = _dns_cache.get(host)
        if cached and now - cached[0] < _DNS_TTL_S and cached[1]:
            return cached[1]
    ips: list[str] = []
    try:
        for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP):
            sockaddr = info[4]
            if sockaddr:
                ips.append(str(sockaddr[0]))
    except OSError:
        # Never cache transient DNS failures as an empty-IP result.
        return ()
    result = tuple(dict.fromkeys(ips))
    if result:
        with _dns_lock:
            _dns_cache[host] = (now, result)
    return result


def validate_url(
    url: str,
    *,
    allow_local: bool | None = None,
    allow_private: bool | None = None,
    resolve_dns: bool = True,
) -> str:
    """Validate a URL is http(s) and does not target private/internal/metadata IPs.

    Raises :class:`UnsafeUrlError` on failure and returns the stripped URL.
    ``allow_local=True`` (or its alias ``allow_private=True``, or env
    ``JOBSEARCH_ALLOW_LOCAL_URLS=1``) permits local addresses for
    unit/integration tests.
    """
    if allow_local is None:
        allow_local = (
            bool(allow_private) if allow_private is not None else _env_allow_local()
        )
    elif allow_private:
        allow_local = True
    if not url or not str(url).strip():
        raise UnsafeUrlError("empty URL")
    raw = str(url).strip()
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise UnsafeUrlError(f"invalid URL: {exc}") from exc

    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise UnsafeUrlError(f"disallowed URL scheme: {scheme or '<none>'}")
    if not parts.hostname:
        raise UnsafeUrlError("missing hostname")

    host = parts.hostname.strip().rstrip(".").lower()
    if not host:
        raise UnsafeUrlError("missing hostname")

    # Block credential/ambiguous hosts and obvious metadata names.
    if "%" in host:
        raise UnsafeUrlError("percent-encoded hostnames are not allowed")

    if host in _METADATA_HOSTNAMES:
        raise UnsafeUrlError(f"blocked metadata hostname: {host}")

    if host in _BLOCKED_HOSTNAMES or host.endswith((".localhost", ".internal")):
        if not allow_local:
            raise UnsafeUrlError(f"blocked internal hostname: {host}")
        return raw

    # IP literal handling.
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_metadata_ip(literal_ip):
            raise UnsafeUrlError(f"blocked metadata IP: {literal_ip}")
        if _is_blocked_ip(literal_ip) and not allow_local:
            raise UnsafeUrlError(f"blocked private/loopback/metadata IP: {literal_ip}")
        return raw

    if resolve_dns:
        try:
            resolved_ips = _resolve_host_ips(host)
        except Exception as exc:
            raise UnsafeUrlError(f"DNS resolution failed for {host}: {exc}") from exc
        resolved_any = False
        for ip_str in resolved_ips:
            try:
                resolved_ip = ipaddress.ip_address(ip_str)
            except ValueError:
                continue
            resolved_any = True
            if _is_metadata_ip(resolved_ip):
                raise UnsafeUrlError(
                    f"hostname {host} resolves to metadata IP {resolved_ip}"
                )
            if _is_blocked_ip(resolved_ip) and not allow_local:
                raise UnsafeUrlError(
                    f"hostname {host} resolves to blocked IP {resolved_ip}"
                )
        if not resolved_any and not allow_local:
            raise UnsafeUrlError(f"hostname {host} did not resolve to any valid IP")
    return raw


def is_safe_url(
    url: str,
    *,
    allow_local: bool | None = None,
    allow_private: bool | None = None,
) -> bool:
    try:
        validate_url(url, allow_local=allow_local, allow_private=allow_private)
        return True
    except UnsafeUrlError:
        return False


is_url_safe = is_safe_url


def parse_retry_after(value: str | None) -> float | None:
    """Parse Retry-After header (seconds or HTTP date) to a non-negative delay."""
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
        return max(0.0, seconds)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except Exception:
        return None


class RateLimiter:
    """Simple per-source min-interval limiter that also honors Retry-After."""

    def __init__(self, rpm: float = 0.0, *, sleep_fn: Any = None) -> None:
        self.rpm = float(rpm or 0)
        self.min_interval = (60.0 / self.rpm) if self.rpm > 0 else 0.0
        self._sleep_fn = sleep_fn
        self._last_request = 0.0
        self._cooldown_until = 0.0
        self._lock = threading.Lock()

    def _sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        fn = self._sleep_fn or time.sleep
        fn(seconds)

    def notify_retry_after(self, seconds: float | None) -> None:
        if seconds is None or seconds <= 0:
            return
        with self._lock:
            self._cooldown_until = max(
                self._cooldown_until, time.monotonic() + float(seconds)
            )

    respect_retry_after = notify_retry_after

    def acquire(self) -> None:
        with self._lock:
            now = time.monotonic()
            wait_until = self._cooldown_until
            if self._last_request and self.min_interval > 0:
                wait_until = max(wait_until, self._last_request + self.min_interval)
            delay = wait_until - now
            if delay > 0:
                self._sleep(delay)
                now = time.monotonic()
            self._last_request = now


_rate_limiters: dict[str, RateLimiter] = {}
_rate_limiters_lock = threading.Lock()


def get_rate_limiter(
    source_id: str,
    rpm: float = 0.0,
    *,
    sleep_fn: Any = None,
) -> RateLimiter:
    key = source_id or f"__anon_{id(rpm)}"
    with _rate_limiters_lock:
        limiter = _rate_limiters.get(key)
        if limiter is None or (rpm and limiter.rpm != float(rpm)):
            limiter = RateLimiter(rpm, sleep_fn=sleep_fn)
            _rate_limiters[key] = limiter
        elif sleep_fn is not None:
            limiter._sleep_fn = sleep_fn
        return limiter


def reset_rate_limiters() -> None:
    with _rate_limiters_lock:
        _rate_limiters.clear()


def circuit_breaker_state(store: Any, source_id: str) -> tuple[bool, str]:
    """Return ``(is_open, reason)`` using the persisted ``job_sources`` row."""
    try:
        source = store.get_source(source_id)
    except Exception:
        return False, ""
    if not source:
        return False, ""
    if str(source.get("circuit_state") or "closed").lower() != "open":
        return False, ""
    open_until = source.get("open_until")
    if not open_until:
        return True, "circuit_open"
    try:
        raw = str(open_until).replace("Z", "+00:00")
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt > datetime.now(timezone.utc):
            return True, f"circuit_open_until:{open_until}"
        return False, ""
    except ValueError:
        return True, "circuit_open"


def check_circuit_breaker(store: Any, source_id: str) -> bool:
    """Return True when the source circuit breaker is open (skip source)."""
    is_open, _ = circuit_breaker_state(store, source_id)
    return is_open


_MAX_REDIRECT_HOPS = 5
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})


class HttpFetcher:
    """Rate-limited, retrying, SSRF-safe JSON/XML/HTML fetcher."""

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        source_id: str = "",
        rpm: float = 0.0,
        timeout_s: float = 20.0,
        max_retries: int = 3,
        user_agent: str = DEFAULT_USER_AGENT,
        allow_local: bool | None = None,
        allow_private: bool | None = None,
        backoff_base_s: float = 0.5,
        max_sleep_s: float = 60.0,
        sleep_fn: Any = None,
        limiter: RateLimiter | None = None,
    ) -> None:
        self.source_id = source_id
        self.timeout_s = float(timeout_s)
        self.max_retries = max(0, int(max_retries))
        self.user_agent = user_agent or DEFAULT_USER_AGENT
        if allow_local is None:
            self.allow_local = (
                bool(allow_private) if allow_private is not None else _env_allow_local()
            )
        else:
            self.allow_local = bool(allow_local) or bool(allow_private)
        self.backoff_base_s = float(backoff_base_s)
        self.max_sleep_s = float(max_sleep_s)
        self._sleep_fn = sleep_fn
        self.owns_client = client is None
        if client is None:
            self.client = httpx.Client(
                timeout=self.timeout_s,
                follow_redirects=False,
                headers={"User-Agent": self.user_agent},
            )
        else:
            self.client = client
        self.limiter = limiter or get_rate_limiter(
            source_id or f"fetcher-{id(self)}", rpm, sleep_fn=sleep_fn
        )
        self.http_429_count = 0

    def _sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        fn = self._sleep_fn or time.sleep
        fn(min(seconds, self.max_sleep_s))

    def close(self) -> None:
        if self.owns_client:
            try:
                self.client.close()
            except Exception:
                pass

    def __enter__(self) -> "HttpFetcher":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _request_following_redirects(
        self,
        method: str,
        url: str,
        *,
        params: Any,
        headers: dict[str, str],
        json: Any,
        data: Any,
    ) -> httpx.Response:
        current_url = url
        current_method = method.upper()
        current_params = params
        current_json = json
        current_data = data
        for hop in range(_MAX_REDIRECT_HOPS + 1):
            response = self.client.request(
                current_method,
                current_url,
                params=current_params,
                headers=headers,
                json=current_json,
                data=current_data,
                follow_redirects=False,
            )
            if response.status_code not in _REDIRECT_STATUS_CODES:
                return response
            location = response.headers.get("location")
            if not location:
                return response
            redirect_status = response.status_code
            response.close()
            if hop >= _MAX_REDIRECT_HOPS:
                raise SourceError(f"too many redirects for {url}")
            next_url = urljoin(current_url, location)
            validate_url(next_url, allow_local=self.allow_local)
            if redirect_status == 303 or (
                redirect_status in (301, 302)
                and current_method not in ("GET", "HEAD")
            ):
                current_method = "GET"
                current_json = None
                current_data = None
            current_url = next_url
            current_params = None
        raise SourceError(f"too many redirects for {url}")  # pragma: no cover

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Any = None,
        headers: dict[str, str] | None = None,
        json: Any = None,
        data: Any = None,
        max_retries: int | None = None,
    ) -> httpx.Response:
        url = validate_url(url, allow_local=self.allow_local)
        attempts = self.max_retries if max_retries is None else max(0, int(max_retries))
        req_headers = {"User-Agent": self.user_agent}
        if headers:
            req_headers.update(headers)

        last_network_error: Exception | None = None
        for attempt in range(attempts + 1):
            self.limiter.acquire()
            try:
                response = self._request_following_redirects(
                    method,
                    url,
                    params=params,
                    headers=req_headers,
                    json=json,
                    data=data,
                )
            except httpx.HTTPError as exc:
                last_network_error = exc
                if attempt >= attempts:
                    raise SourceNetworkError(
                        f"{type(exc).__name__}: {exc}", url=url
                    ) from exc
                self._sleep(self.backoff_base_s * (2**attempt))
                continue

            status = response.status_code
            retry_after = parse_retry_after(response.headers.get("Retry-After"))

            if status == 429:
                self.http_429_count += 1
                if retry_after is not None:
                    self.limiter.notify_retry_after(retry_after)
                if attempt >= attempts:
                    raise SourceHttpError(
                        status,
                        url,
                        retry_after=retry_after,
                        body=self._safe_text(response),
                    )
                if retry_after is not None:
                    if retry_after > self.max_sleep_s:
                        raise SourceHttpError(
                            status,
                            url,
                            retry_after=retry_after,
                            body=self._safe_text(response),
                        )
                    self._sleep(retry_after)
                else:
                    self._sleep(self.backoff_base_s * (2**attempt))
                continue

            if status in (500, 502, 503, 504, 507, 508, 520, 521, 522, 523, 524):
                if retry_after is not None:
                    self.limiter.notify_retry_after(retry_after)
                if attempt >= attempts:
                    raise SourceHttpError(
                        status,
                        url,
                        retry_after=retry_after,
                        body=self._safe_text(response),
                    )
                if retry_after is not None:
                    if retry_after > self.max_sleep_s:
                        raise SourceHttpError(
                            status,
                            url,
                            retry_after=retry_after,
                            body=self._safe_text(response),
                        )
                    self._sleep(retry_after)
                else:
                    self._sleep(self.backoff_base_s * (2**attempt))
                continue

            if status >= 400 and status != 304:
                raise SourceHttpError(
                    status,
                    url,
                    retry_after=retry_after,
                    body=self._safe_text(response),
                )
            return response

        if last_network_error is not None:
            raise SourceNetworkError(str(last_network_error), url=url)
        raise SourceNetworkError("request failed after retries", url=url)

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", url, **kwargs)

    @staticmethod
    def _safe_text(response: httpx.Response) -> str:
        try:
            return response.text[:500]
        except Exception:
            return ""


class BaseSource(ABC):
    """Base class for all zero-token ingestion adapters."""

    kind: str = "base"

    def __init__(
        self,
        source_id: str,
        config: dict[str, Any] | None = None,
        *,
        client: httpx.Client | None = None,
        store: Any = None,
        defaults: dict[str, Any] | None = None,
        allow_local: bool | None = None,
        allow_private: bool | None = None,
        fetcher: HttpFetcher | None = None,
        sleep_fn: Any = None,
    ) -> None:
        self.source_id = source_id
        self.config = dict(config or {})
        self.store = store
        self.defaults = dict(defaults or {})
        if allow_local is None:
            self.allow_local = (
                bool(allow_private) if allow_private is not None else _env_allow_local()
            )
        else:
            self.allow_local = bool(allow_local) or bool(allow_private)
        self.next_cursor: dict[str, Any] | None = None
        self.next_etag: str | None = None
        self.next_last_modified: str | None = None

        rpm = self.config.get("rate_limit_rpm", self.defaults.get("rate_limit_rpm", 0))
        timeout = self.config.get(
            "request_timeout_s", self.defaults.get("request_timeout_s", 20)
        )
        retries = self.config.get("max_retries", self.defaults.get("max_retries", 3))
        user_agent = self.config.get(
            "user_agent", self.defaults.get("user_agent", DEFAULT_USER_AGENT)
        )
        if fetcher is not None:
            self.fetcher = fetcher
        else:
            self.fetcher = HttpFetcher(
                client=client,
                source_id=source_id,
                rpm=float(rpm or 0),
                timeout_s=float(timeout or 20),
                max_retries=int(retries),
                user_agent=str(user_agent),
                allow_local=self.allow_local,
                sleep_fn=sleep_fn,
            )

    @property
    def http_429_count(self) -> int:
        return int(getattr(self.fetcher, "http_429_count", 0))

    def close(self) -> None:
        try:
            self.fetcher.close()
        except Exception:
            pass

    def __enter__(self) -> "BaseSource":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @abstractmethod
    def fetch(self) -> list[RawJob]:
        raise NotImplementedError


SourceAdapter = BaseSource


# ---------------------------------------------------------------------------
# Parsing helpers shared by adapters
# ---------------------------------------------------------------------------

_WS_RE = re.compile(r"\s+")
_MULTI_NL_RE = re.compile(r"\n{3,}")


def strip_html(value: str | None) -> str:
    """Convert HTML (or escaped HTML) to readable plain text."""
    if not value:
        return ""
    text = str(value)
    if "<" not in text and "&" not in text:
        return _WS_RE.sub(" ", text).strip()
    if "&lt;" in text and "&gt;" in text and "<" not in text:
        text = html_lib.unescape(text)
    try:
        soup = BeautifulSoup(text, "html.parser")
        for br in soup.find_all("br"):
            br.replace_with("\n")
        for block in soup.find_all(["p", "li", "div", "h1", "h2", "h3", "h4", "tr"]):
            block.append("\n")
        plain = soup.get_text()
    except Exception:
        plain = html_lib.unescape(re.sub(r"<[^>]+>", " ", text))
    plain = html_lib.unescape(plain)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in plain.splitlines()]
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    result = "\n".join(out).strip()
    result = _MULTI_NL_RE.sub("\n\n", result)
    return result


_RELATIVE_DAYS_RE = re.compile(
    r"(?:posted\s+)?(?:today|just\s+now|yesterday|(\d+)\+?\s+days?\s+ago|(\d+)\+?\s+hours?\s+ago)",
    re.IGNORECASE,
)

_DATETIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d %b %Y",
    "%b %d, %Y",
    "%d %B %Y",
    "%B %d, %Y",
)


def parse_datetime(value: Any) -> datetime | None:
    """Parse ISO-8601, RFC-2822, epoch seconds/ms, and relative Workday dates."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except (ValueError, TypeError):
            return None
        if math.isnan(num) or num <= 0:
            return None
        if num > 1e14:
            num /= 1_000_000.0
        elif num > 1e11:
            num /= 1000.0
        try:
            return datetime.fromtimestamp(num, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    raw = str(value).strip()
    if not raw:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        try:
            return parse_datetime(float(raw))
        except ValueError:
            return None

    rel = _RELATIVE_DAYS_RE.search(raw)
    if rel:
        low = raw.lower()
        now = datetime.now(timezone.utc)
        if "today" in low or "just now" in low:
            return now
        if "yesterday" in low:
            return now - timedelta(days=1)
        if rel.group(1):
            return now - timedelta(days=int(rel.group(1)))
        if rel.group(2):
            return now - timedelta(hours=int(rel.group(2)))

    iso_candidate = raw.replace("Z", "+00:00").replace("z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso_candidate)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        pass

    # RFC 2822 / email date
    try:
        dt = parsedate_to_datetime(raw)
        if dt is not None:
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        pass

    for fmt in _DATETIME_FORMATS:
        try:
            dt = datetime.strptime(raw, fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def to_iso(value: Any) -> str | None:
    """Convert any supported date representation to an ISO-8601 UTC string."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        # Already ISO-ish? Normalize to UTC when parseable.
        dt = parse_datetime(value)
        if dt is None:
            return None
        return dt.replace(microsecond=0).isoformat()
    dt = parse_datetime(value)
    return dt.replace(microsecond=0).isoformat() if dt else None


def detect_remote_mode(*texts: Any, default: RemoteMode = RemoteMode.UNKNOWN) -> RemoteMode:
    """Infer remote mode from location/title/description strings."""
    joined = " ".join(str(t) for t in texts if t).lower()
    if not joined.strip():
        return default
    is_hybrid = bool(re.search(r"\bhybrid\b|\bpartially\s+remote\b", joined))
    is_remote = bool(
        re.search(
            r"\bremote\b|\bwork\s+from\s+home\b|\bwfh\b|\banywhere\b|\bworldwide\b|"
            r"\btelecommut\w*\b|\bfully\s+distributed\b|\bremote[- ]first\b",
            joined,
        )
    )
    is_onsite = bool(
        re.search(r"\bonsite\b|\bon-site\b|\bin[- ]office\b|\bin\s+person\b", joined)
    )
    if is_hybrid:
        return RemoteMode.HYBRID
    if is_remote and is_onsite and not re.search(r"\bremote\b", joined.split("onsite")[0]):
        # Mixed signals such as "remote or onsite" are best treated as hybrid.
        return RemoteMode.HYBRID
    if is_remote:
        return RemoteMode.REMOTE
    if is_onsite:
        return RemoteMode.ONSITE
    return default


def safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            f = float(value)
        except (TypeError, ValueError):
            return None
        return None if math.isnan(f) or math.isinf(f) else f
    s = str(value).strip()
    if not s or s.lower() in ("nan", "none", "null", "n/a"):
        return None
    s = re.sub(r"[^0-9.\-]", "", s)
    if not s or s in (".", "-", "-."):
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def safe_int(value: Any) -> int | None:
    f = safe_float(value)
    if f is None:
        return None
    return int(f)


def local_name(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag.split(":")[-1]


def _xml_item_text(elem: ET.Element, child_names: tuple[str, ...]) -> str:
    wanted = set(child_names)
    for child in list(elem):
        name = local_name(child.tag).lower()
        if name in wanted:
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return ""


def _xml_item_link(elem: ET.Element, base_url: str | None) -> str:
    for child in list(elem):
        if local_name(child.tag).lower() != "link":
            continue
        rel = (child.get("rel") or "alternate").lower()
        if rel == "next":
            continue
        href = child.get("href")
        if href:
            return urljoin(base_url or "", href.strip()) if base_url else href.strip()
        text = (child.text or "").strip()
        if text:
            return urljoin(base_url, text) if base_url else text
    return ""


def parse_feed_xml(
    xml_text: str,
    base_url: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Parse RSS 2.0 or Atom XML into normalized item dicts plus next-page URL."""
    if not xml_text or not xml_text.strip():
        return [], None
    try:
        root = ET.fromstring(xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text)
    except ET.ParseError as exc:
        raise SourceError(f"invalid feed XML: {exc}") from exc

    items_out: list[dict[str, Any]] = []
    for elem in root.iter():
        if local_name(elem.tag).lower() not in ("item", "entry"):
            continue
        title = _xml_item_text(elem, ("title",))
        link = _xml_item_link(elem, base_url)
        guid = _xml_item_text(elem, ("guid", "id"))
        published = _xml_item_text(
            elem, ("pubdate", "published", "updated", "date", "issued", "created")
        )
        description = _xml_item_text(
            elem, ("encoded", "description", "summary", "content")
        )
        company = _xml_item_text(
            elem, ("company", "employer", "companyname", "creator", "author", "im:creator")
        )
        location = _xml_item_text(
            elem, ("location", "joblocation", "region", "city", "area", "country")
        )
        categories: list[str] = []
        for child in list(elem):
            if local_name(child.tag).lower() == "category":
                cat = (child.text or child.get("term") or "").strip()
                if cat:
                    categories.append(cat)
        items_out.append(
            {
                "title": title,
                "link": link,
                "guid": guid,
                "published": published,
                "description_html": description,
                "company": company,
                "location": location,
                "categories": categories,
            }
        )

    next_url: str | None = None
    for elem in root.iter():
        if local_name(elem.tag).lower() != "link":
            continue
        rel = (elem.get("rel") or "").lower()
        if rel == "next":
            href = elem.get("href") or (elem.text or "").strip()
            if href:
                next_url = urljoin(base_url, href) if base_url else href
                break
        # Some feeds encode pagination as <next href="..."/>
    if next_url is None:
        for elem in root.iter():
            if local_name(elem.tag).lower() == "next":
                href = elem.get("href") or (elem.text or "").strip()
                if href:
                    next_url = urljoin(base_url, href) if base_url else href
                    break

    return items_out, next_url
