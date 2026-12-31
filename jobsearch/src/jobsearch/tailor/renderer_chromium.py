"""Chromium HTML -> PDF rendering with zero external network access.

Supports Playwright Chromium when installed, and falls back to a headless
Chromium CLI if Playwright is unavailable.  If neither is present the caller
gets ``(False, "chromium_unavailable")`` cleanly instead of a crash.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from jobsearch.config import RuntimeConfig

_CHROMIUM_BINARIES = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "chrome",
    "headless_shell",
)

_NETWORK_ISOLATION_FLAGS = (
    "--host-resolver-rules=MAP * ~NOTFOUND",
    "--disable-background-networking",
    "--disable-extensions",
    "--disable-component-update",
    "--disable-sync",
)


def _needs_no_sandbox() -> bool:
    try:
        if os.geteuid() == 0:
            return True
    except (AttributeError, OSError):
        pass
    return Path("/.dockerenv").exists()


def _sandbox_flags() -> list[str]:
    return ["--no-sandbox"] if _needs_no_sandbox() else []


def _resolve_configured_executable(configured: str) -> str | None:
    if not configured:
        return None
    path = Path(configured).expanduser()
    if not path.exists():
        return None
    if path.is_dir():
        for name in _CHROMIUM_BINARIES:
            candidate = path / name
            if candidate.exists() and os.access(candidate, os.X_OK):
                return str(candidate)
        return None
    if not path.is_file():
        return None

    # Detect whether the configured path is a binary executable or a small
    # text pointer file (e.g. /etc/hermes/chromium-executable-path in Hermes).
    # Read at most 4 KiB: never load a large Chromium binary into memory.
    try:
        with path.open("rb") as handle:
            head = handle.read(4096)
    except OSError:
        return None
    is_binary = (
        head.startswith(b"\x7fELF")
        or head.startswith(b"\xcf\xfa\xed\xfe")
        or head.startswith(b"\xfe\xed\xfa\xcf")
        or head.startswith(b"\xca\xfe\xba\xbe")
        or b"\x00" in head[:1024]
    )
    if is_binary:
        if os.access(path, os.X_OK):
            return str(path)
        return None

    try:
        text = head.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError:
        return str(path) if os.access(path, os.X_OK) else None

    if not text:
        # Empty file is not a valid executable or pointer.
        return None

    # A pointer file normally contains one filesystem path (possibly with a
    # trailing newline).  Treat a single-line path-like value as a pointer.
    first_line = text.splitlines()[0].strip().strip('"').strip("'")
    looks_like_path = (
        "\n" not in text
        and len(text) <= 1024
        and not first_line.startswith("#!")
        and (first_line.startswith("/") or first_line.startswith("~") or "/" in first_line)
    )
    if looks_like_path:
        target = Path(first_line).expanduser()
        if target.exists() and target.is_file() and os.access(target, os.X_OK):
            return str(target)
        # Never return a non-binary pointer file itself when its target is invalid.
        return None

    if os.access(path, os.X_OK):
        return str(path)
    return None


def find_chromium_executable(cfg: RuntimeConfig) -> str | None:
    """Locate a Chromium executable from config (binary or path file) or PATH."""

    browser_cfg: dict[str, Any] = {}
    if isinstance(cfg.pipeline, dict):
        raw = cfg.pipeline.get("browser")
        if isinstance(raw, dict):
            browser_cfg = raw
    configured = str(browser_cfg.get("chromium_executable") or os.environ.get("CHROMIUM_EXECUTABLE") or "")
    if configured:
        resolved = _resolve_configured_executable(configured)
        if resolved:
            return resolved
    for name in _CHROMIUM_BINARIES:
        found = shutil.which(name)
        if found:
            return found
    return None


def _render_with_playwright(
    html_file: Path,
    pdf_path: Path,
    cfg: RuntimeConfig,
    executable: str | None,
    page_format: str,
) -> bool:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except Exception:
        return False

    browser_cfg: dict[str, Any] = {}
    if isinstance(cfg.pipeline, dict) and isinstance(cfg.pipeline.get("browser"), dict):
        browser_cfg = cfg.pipeline["browser"]
    timeout_ms = int(browser_cfg.get("navigation_timeout_ms") or 30000)
    viewport = {
        "width": int(browser_cfg.get("viewport_width") or 1280),
        "height": int(browser_cfg.get("viewport_height") or 900),
    }

    try:
        with sync_playwright() as pw:
            launch_kwargs: dict[str, Any] = {
                "headless": True,
                "args": [
                    *_sandbox_flags(),
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    *_NETWORK_ISOLATION_FLAGS,
                ],
            }
            if executable:
                launch_kwargs["executable_path"] = executable
            browser = pw.chromium.launch(**launch_kwargs)
            try:
                context = browser.new_context(
                    viewport=viewport,
                    locale=str(browser_cfg.get("locale") or "en-AU"),
                    timezone_id=str(browser_cfg.get("timezone") or "Australia/Sydney"),
                )

                def _route_handler(route: Any) -> None:
                    url = route.request.url
                    # Zero external network access: only local file:// pages may load.
                    if url.startswith("file://"):
                        route.continue_()
                    else:
                        route.abort()

                context.route("**/*", _route_handler)
                page = context.new_page()
                page.goto(html_file.resolve().as_uri(), wait_until="load", timeout=timeout_ms)
                page.emulate_media(media="print")
                page.pdf(
                    path=str(pdf_path),
                    format=page_format,
                    prefer_css_page_size=True,
                    print_background=True,
                )
                context.close()
            finally:
                browser.close()
        return pdf_path.exists() and pdf_path.stat().st_size > 0
    except Exception:
        return False


def render_html_to_pdf(
    html_path: Path,
    pdf_path: Path,
    cfg: RuntimeConfig,
    *,
    page_format: str = "A4",
) -> tuple[bool, str]:
    """Render a local HTML file to PDF via Playwright Chromium or headless CLI.

    Returns ``(ok, reason)`` where reason is one of ``playwright``,
    ``chromium_cli``, ``chromium_unavailable``, ``html_missing``, or an error
    detail string.
    """

    html_file = Path(html_path)
    pdf_file = Path(pdf_path)
    if not html_file.exists():
        return (False, "html_missing")
    pdf_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        if pdf_file.exists():
            pdf_file.unlink()
    except OSError:
        pass

    executable = find_chromium_executable(cfg)

    if _render_with_playwright(html_file, pdf_file, cfg, executable, page_format):
        return (True, "playwright")

    if not executable:
        try:
            if pdf_file.exists():
                pdf_file.unlink()
        except OSError:
            pass
        return (False, "chromium_unavailable")

    try:
        if pdf_file.exists():
            pdf_file.unlink()
    except OSError:
        pass
    cmd = [
        executable,
        "--headless",
        *_sandbox_flags(),
        "--disable-gpu",
        "--disable-dev-shm-usage",
        *_NETWORK_ISOLATION_FLAGS,
        f"--print-to-pdf={pdf_file.resolve()}",
        html_file.resolve().as_uri(),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if (
            proc.returncode != 0
            and "--no-sandbox" not in cmd
            and "no usable sandbox" in (proc.stderr or "").lower()
        ):
            retry_cmd = [cmd[0], "--no-sandbox", *cmd[1:]]
            proc = subprocess.run(retry_cmd, capture_output=True, text=True, timeout=90)
    except Exception as exc:
        return (False, f"chromium_cli_failed: {exc}")
    if proc.returncode == 0 and pdf_file.exists() and pdf_file.stat().st_size > 0:
        return (True, "chromium_cli")
    detail = (proc.stderr or proc.stdout or "").strip()[:200]
    return (False, f"chromium_cli_failed: {detail or 'no output pdf'}")
