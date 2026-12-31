"""Typer CLI entrypoint for the Hermes-native jobsearch pipeline.

Design rules:
- Sibling pipeline modules (ingest, liveness, tailor, submit, notify) are
  imported lazily inside commands so ``jobsearch --help`` is instant and the
  admin/analytics commands remain usable in isolation.
- Hermes ``no_agent`` cron commands (``--quiet`` or outbox/watchdog) emit
  nothing on stdout for a clean/silent tick. Gate commands print exactly one
  JSON object with ``wakeAgent`` semantics.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import platform
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from collections.abc import Callable
from typing import Any

import typer

from jobsearch.config import (
    RuntimeConfig,
    load_runtime_config,
    resolve_default_config_dir,
    resolve_home,
)
from jobsearch.db.store import JobStore, utcnow, utcnow_iso
from jobsearch.models import (
    ApplicationStatus,
    AutonomyMode,
    CandidateProfile,
    TailoringPlan,
    TailoredBullet,
    TailoredExperienceEntry,
    TailoredParagraph,
    TailoredProjectEntry,
)

app = typer.Typer(
    name="jobsearch",
    help="Hermes-native autonomous job discovery, evaluation, tailoring, and submission CLI.",
    add_completion=False,
    no_args_is_help=True,
)
profile_app = typer.Typer(
    name="profile",
    help="Candidate profile validation and CV import.",
    add_completion=False,
    no_args_is_help=True,
)
app.add_typer(profile_app, name="profile")


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------
def _eprint(message: str) -> None:
    typer.echo(message, err=True)


def _fail(message: str, code: int = 1) -> None:
    _eprint(f"Error: {message}")
    raise typer.Exit(code=code)


def _load_cfg_and_store() -> tuple[RuntimeConfig, JobStore]:
    cfg = load_runtime_config()
    return cfg, JobStore(cfg.db_path)


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    return str(value)


def _dump_json(data: Any) -> str:
    return json.dumps(data, indent=2, sort_keys=True, default=_json_default)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _filter_kwargs(fn: Callable[..., Any], options: dict[str, Any]) -> dict[str, Any]:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return dict(options)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_var_kw:
        return dict(options)
    accepted = {
        name
        for name, p in params.items()
        if p.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    return {k: v for k, v in options.items() if k in accepted}


def _maybe_await(result: Any) -> Any:
    if inspect.isawaitable(result):
        import asyncio

        return asyncio.run(result)
    return result


def _invoke_roles(
    fn: Callable[..., Any],
    *,
    cfg: RuntimeConfig | None = None,
    store: JobStore | None = None,
    job: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    aliases: dict[str, str] | None = None,
) -> Any:
    """Invoke a sibling function using whichever signature it exposes.

    Maps well-known parameter names (cfg/config, store/db, job/job_row) and
    accepts alias pairs from ``aliases`` (e.g. ``source`` <-> ``source_id``).
    Unknown required parameters are filled positionally in the order
    job -> cfg -> store, which keeps integration resilient while sibling
    modules evolve independently.
    """
    alias_map = aliases or {}
    try:
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
    except (TypeError, ValueError):
        return _maybe_await(fn(cfg, store, **(extra or {})))

    values: dict[str, Any] = {}
    canonical = {
        "cfg": cfg,
        "config": cfg,
        "runtime_config": cfg,
        "settings": cfg,
        "store": store,
        "job_store": store,
        "db": store,
        "job": job,
        "job_row": job,
    }
    if job is not None and "id" in job:
        canonical["job_id"] = int(job["id"])
    if extra:
        canonical.update(extra)
    for key, val in list(canonical.items()):
        if val is not None:
            values[key] = val
    # Alias propagation only for values that exist.
    for target, source in alias_map.items():
        if target not in values and source in values:
            values[target] = values[source]
        if source not in values and target in values:
            values[source] = values[target]

    ordered_roles = [v for v in (job, cfg, store) if v is not None]
    call_args: list[Any] = []
    call_kwargs: dict[str, Any] = {}
    role_idx = 0
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    for p in params:
        if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if p.name in values:
            val = values[p.name]
            if p.kind == inspect.Parameter.POSITIONAL_ONLY:
                call_args.append(val)
            else:
                call_kwargs[p.name] = val
        elif p.default is inspect.Parameter.empty:
            if role_idx < len(ordered_roles):
                val = ordered_roles[role_idx]
                role_idx += 1
            else:
                raise TypeError(
                    f"Cannot satisfy required parameter '{p.name}' of {getattr(fn, '__name__', fn)}"
                )
            if p.kind == inspect.Parameter.POSITIONAL_ONLY:
                call_args.append(val)
            else:
                call_kwargs[p.name] = val
    if has_var_kw and extra:
        for k, v in extra.items():
            if k not in call_kwargs:
                call_kwargs[k] = v
    return _maybe_await(fn(*call_args, **call_kwargs))


def _configured_source_info(sources_cfg: dict[str, Any]) -> dict[str, Any]:
    skip = {"defaults", "search_queries", "locations"}
    enabled_adapters: list[str] = []
    disabled_adapters: list[str] = []
    configured_boards = 0
    if not isinstance(sources_cfg, dict):
        return {
            "enabled_adapters": [],
            "disabled_adapters": [],
            "configured_boards": 0,
            "enabled_boards": 0,
        }
    enabled_boards = 0
    for key, val in sources_cfg.items():
        if key in skip or not isinstance(val, dict):
            continue
        if key == "remote_feeds":
            for feed_name, feed in val.items():
                if not isinstance(feed, dict):
                    continue
                configured_boards += 1
                if feed.get("enabled"):
                    enabled_boards += 1
                    enabled_adapters.append(str(feed_name))
                else:
                    disabled_adapters.append(str(feed_name))
            continue
        if "enabled" not in val:
            continue
        configured_boards += 1
        adapter_id = "imap" if key == "imap_alerts" else str(key)
        if val.get("enabled"):
            enabled_adapters.append(adapter_id)
            enabled_boards += 1
        else:
            disabled_adapters.append(adapter_id)
        boards = val.get("boards")
        if isinstance(boards, list):
            configured_boards += len(boards)
            if val.get("enabled"):
                enabled_boards += len(boards)
    return {
        "enabled_adapters": enabled_adapters,
        "disabled_adapters": disabled_adapters,
        "configured_boards": configured_boards,
        "enabled_boards": enabled_boards,
    }


# ---------------------------------------------------------------------------
# init / doctor
# ---------------------------------------------------------------------------
@app.command()
def init(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON summary."),
) -> None:
    """Create $JOBSEARCH_HOME directories, copy default configs, initialize DB."""
    home = resolve_home()
    directories = {
        "home": home,
        "config": home / "config",
        "state": home / "state",
        "artifacts": home / "artifacts",
        "reports": home / "reports",
        "weekly_reports": home / "reports" / "weekly",
        "logs": home / "logs",
        "backups": home / "backups",
    }
    for directory in directories.values():
        directory.mkdir(parents=True, exist_ok=True)

    copied: list[str] = []
    skipped: list[str] = []
    default_config_dir = resolve_default_config_dir()
    for filename in ("pipeline.yaml", "sources.yaml", "rubric.yaml", "profile.example.yaml"):
        src = default_config_dir / filename
        dst = home / "config" / filename
        if not src.exists():
            continue
        if dst.exists():
            skipped.append(filename)
        else:
            shutil.copy2(src, dst)
            copied.append(filename)

    cfg = load_runtime_config(home=home)
    store = JobStore(cfg.db_path)
    store.log_event("cli.init", actor="cli", payload={"home": str(home)})

    summary = {
        "ok": True,
        "home": str(home),
        "config_dir": str(cfg.config_dir),
        "db_path": str(cfg.db_path),
        "copied_configs": copied,
        "kept_existing_configs": skipped,
        "profile_path": str(cfg.profile_path),
        "profile_placeholders": cfg.profile_path.name != "profile.yaml"
        or _profile_has_placeholders(cfg),
    }
    if as_json:
        typer.echo(_dump_json(summary))
    else:
        typer.echo(f"Initialized jobsearch home: {home}")
        typer.echo(f"Config dir: {cfg.config_dir} (copied: {', '.join(copied) or 'none'})")
        typer.echo(f"Database: {cfg.db_path}")
        if summary["profile_placeholders"]:
            typer.echo(
                "Profile still contains placeholder values — copy profile.example.yaml to "
                "profile.yaml and fill in your details."
            )


def _profile_has_placeholders(cfg: RuntimeConfig) -> bool:
    try:
        return cfg.load_profile().has_placeholders()
    except Exception:
        return True


@app.command()
def doctor(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON report."),
) -> None:
    """Check Python, DB WAL/integrity, profile, browser/PDF tools, Hermes paths, sources."""
    cfg = load_runtime_config()
    errors: list[str] = []
    warnings: list[str] = []

    python_ok = sys.version_info >= (3, 11)
    python_info = {
        "ok": python_ok,
        "version": platform.python_version(),
        "executable": sys.executable,
    }
    if not python_ok:
        errors.append("Python >= 3.11 is required")

    # --- SQLite database ---
    db_path = cfg.db_path
    db_info: dict[str, Any] = {
        "path": str(db_path),
        "exists": db_path.exists(),
        "journal_mode": None,
        "integrity_check": None,
        "jobs": 0,
        "applications": 0,
        "queue_counts": {},
        "ok": False,
    }
    if db_path.exists():
        try:
            store = JobStore(db_path)
            conn = store.connect()
            try:
                journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
                integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
                jobs = int(conn.execute("SELECT COUNT(*) AS c FROM jobs").fetchone()["c"])
                apps = int(
                    conn.execute("SELECT COUNT(*) AS c FROM applications").fetchone()["c"]
                )
                migrations = int(
                    conn.execute("SELECT COUNT(*) AS c FROM schema_migrations").fetchone()["c"]
                )
            finally:
                conn.close()
            db_info.update(
                {
                    "journal_mode": str(journal),
                    "integrity_check": str(integrity),
                    "jobs": jobs,
                    "applications": apps,
                    "schema_migrations": migrations,
                    "queue_counts": store.queue_counts(),
                    "ok": str(integrity).lower() == "ok"
                    and str(journal).lower() == "wal",
                }
            )
            if str(integrity).lower() != "ok":
                errors.append(f"SQLite integrity_check failed: {integrity}")
            if str(journal).lower() != "wal":
                warnings.append(f"SQLite journal_mode is {journal}, expected wal")
        except Exception as exc:  # pragma: no cover - defensive
            db_info["error"] = str(exc)
            errors.append(f"Database check failed: {exc}")
    else:
        errors.append(f"Database missing at {db_path} (run `jobsearch init`)")

    # --- Profile ---
    profile_info: dict[str, Any] = {
        "path": str(cfg.profile_path),
        "exists": cfg.profile_path.exists(),
        "is_example": cfg.profile_path.name == "profile.example.yaml",
        "valid": False,
        "has_placeholders": True,
        "evidence_count": 0,
        "name": None,
    }
    try:
        if cfg.profile_path.exists():
            profile = cfg.load_profile()
            profile_info.update(
                {
                    "valid": True,
                    "has_placeholders": profile.has_placeholders(),
                    "evidence_count": len(profile.all_evidence_map()),
                    "name": profile.name,
                    "city": profile.city,
                    "timezone": profile.timezone,
                }
            )
            if profile.has_placeholders():
                warnings.append(
                    "Profile still contains [YOUR_*] placeholders — edit profile.yaml before live use"
                )
            if profile_info["is_example"]:
                warnings.append(
                    "Using profile.example.yaml; copy to profile.yaml and fill in real details"
                )
        else:
            errors.append(f"Profile config missing at {cfg.profile_path}")
    except Exception as exc:
        errors.append(f"Profile validation failed: {exc}")

    # --- Browser / PDF binaries ---
    browser_cfg = cfg.pipeline.get("browser") or {}
    chromium_path = str(browser_cfg.get("chromium_executable", "") or "").strip()
    resolved_chromium: str | None = None
    chromium_resolve_error: str | None = None
    configured_chromium_valid = True
    try:
        from jobsearch.tailor.renderer_chromium import find_chromium_executable

        resolved_raw = find_chromium_executable(cfg)
        from jobsearch.submit.adapters.base import resolve_chromium_path

        resolved_chromium = resolve_chromium_path(resolved_raw) if resolved_raw else None
        if chromium_path:
            configured_chromium_valid = resolve_chromium_path(chromium_path) is not None
            if not configured_chromium_valid:
                resolved_chromium = None
    except Exception as exc:
        chromium_resolve_error = str(exc)
        if chromium_path:
            configured_chromium_valid = False
    chromium_exists = bool(resolved_chromium) and configured_chromium_valid
    chromium_info = {
        "configured_path": chromium_path,
        "resolved_path": resolved_chromium,
        "resolved_executable": resolved_chromium,
        "configured_exists": bool(chromium_path) and Path(chromium_path).exists(),
        "exists": chromium_exists,
        "ok": chromium_exists,
    }
    if chromium_resolve_error:
        chromium_info["error"] = chromium_resolve_error
    if not chromium_exists:
        detail = f"resolved={resolved_chromium or '<none>'}"
        if chromium_resolve_error:
            detail += f", error={chromium_resolve_error}"
        warnings.append(
            f"Chromium executable not found/usable at {chromium_path or '<unset>'} "
            f"({detail}; expected inside Hermes Docker image)"
        )

    pdftotext = shutil.which("pdftotext")
    pdfinfo = shutil.which("pdfinfo")
    pdf_tools = {
        "pdftotext": pdftotext,
        "pdfinfo": pdfinfo,
        "ok": bool(pdftotext and pdfinfo),
    }
    if not pdf_tools["ok"]:
        warnings.append("poppler-utils missing: install pdftotext and pdfinfo for QA rendering")

    # --- Hermes runtime paths ---
    hermes_home = Path(os.environ.get("HERMES_HOME", "/opt/data"))
    hermes_paths = {
        "hermes_home": str(hermes_home),
        "home_exists": hermes_home.exists(),
        "config_yaml": (hermes_home / "config.yaml").exists(),
        "jobsearch_dir": (hermes_home / "jobsearch").exists(),
        "venv_jobsearch": (hermes_home / "venvs" / "jobsearch" / "bin" / "jobsearch").exists(),
        "scripts_dir": (hermes_home / "scripts").exists(),
        "skills_dir": (hermes_home / "skills").exists(),
        "cron_jobs": (hermes_home / "cron" / "jobs.json").exists(),
    }
    if not hermes_paths["home_exists"]:
        warnings.append(f"Hermes home {hermes_home} not found (expected in Docker deployment)")

    # --- Sources ---
    source_info = _configured_source_info(cfg.sources)
    db_sources: list[dict[str, Any]] = []
    if db_path.exists():
        try:
            store = JobStore(db_path)
            with store.read_conn() as conn:
                rows = conn.execute(
                    "SELECT source_id, tier, enabled, circuit_state, consecutive_failures "
                    "FROM job_sources ORDER BY source_id"
                ).fetchall()
                db_sources = [dict(r) for r in rows]
        except Exception:
            db_sources = []
    sources_info = {
        **source_info,
        "configured_adapters_count": len(source_info["enabled_adapters"])
        + len(source_info["disabled_adapters"]),
        "enabled_adapters_count": len(source_info["enabled_adapters"]),
        "db_registered_count": len(db_sources),
        "db_enabled_count": sum(1 for s in db_sources if s.get("enabled")),
        "db_open_circuits": sum(
            1 for s in db_sources if s.get("circuit_state") == "open"
        ),
        "db_sources": db_sources,
    }

    report = {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "checks": {
            "python": python_info,
            "database": db_info,
            "profile": profile_info,
            "chromium": chromium_info,
            "pdf_tools": pdf_tools,
            "hermes": hermes_paths,
            "sources": sources_info,
        },
        "versions": {
            "policy_version": cfg.policy_version,
            "rubric_version": cfg.rubric_version,
            "profile_version": cfg.profile_version,
        },
        "autonomy_mode": cfg.autonomy_mode.value,
        "delivery_channel": cfg.delivery_channel,
    }

    if as_json:
        typer.echo(_dump_json(report))
    else:
        typer.echo(f"jobsearch doctor: {'OK' if report['ok'] else 'FAILED'}")
        typer.echo(f"  Python: {python_info['version']} ({'ok' if python_ok else 'fail'})")
        typer.echo(
            f"  Database: {db_info['path']} "
            f"(exists={db_info['exists']}, journal={db_info['journal_mode']}, "
            f"integrity={db_info['integrity_check']})"
        )
        typer.echo(
            f"  Profile: {profile_info['path']} "
            f"(valid={profile_info['valid']}, placeholders={profile_info['has_placeholders']})"
        )
        typer.echo(
            f"  Chromium: configured={chromium_info['configured_path'] or '<unset>'} "
            f"resolved={chromium_info['resolved_path'] or '<missing>'} "
            f"({'ok' if chromium_info['ok'] else 'missing'})"
        )
        typer.echo(
            f"  Tools: chromium={'ok' if chromium_info['ok'] else 'missing'}, "
            f"pdftotext={'ok' if pdftotext else 'missing'}, "
            f"pdfinfo={'ok' if pdfinfo else 'missing'}"
        )
        typer.echo(
            f"  Sources: {sources_info['enabled_adapters_count']} enabled adapters, "
            f"{sources_info['db_registered_count']} registered in DB"
        )
        for warning in warnings:
            typer.echo(f"  WARN: {warning}")
        for error in errors:
            typer.echo(f"  ERROR: {error}")

    if errors:
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# scan / liveness
# ---------------------------------------------------------------------------
@app.command()
def scan(
    tier: str = typer.Option("all", "--tier", help="fast | slow | email | all"),
    source: str | None = typer.Option(None, "--source", help="Limit to a single source id"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Fetch but do not persist"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Emit nothing on success"),
) -> None:
    """Run zero-token job discovery (lazy-imports ingest.runner.run_scan)."""
    tier_norm = tier.lower().strip()
    if tier_norm not in {"fast", "slow", "email", "all"}:
        _fail(f"Invalid --tier '{tier}'. Choose from fast, slow, email, all.")

    cfg, store = _load_cfg_and_store()
    try:
        from jobsearch.ingest.runner import run_scan
    except Exception as exc:
        _fail(f"Could not import jobsearch.ingest.runner.run_scan: {exc}")

    extra: dict[str, Any] = {
        "tier": None if tier_norm == "all" else tier_norm,
        "dry_run": dry_run,
    }
    if source is not None:
        extra["sources"] = [source]
        extra["source_id"] = source
        extra["source"] = source
    try:
        result = _invoke_roles(
            run_scan,
            cfg=cfg,
            store=store,
            extra=extra,
            aliases={"source_id": "source", "source": "source_id"},
        )
    except Exception as exc:
        _fail(f"scan failed: {exc}")

    if quiet:
        return
    if isinstance(result, (dict, list)):
        typer.echo(_dump_json(result))
    elif result is None:
        typer.echo("scan complete")
    else:
        typer.echo(str(result))


@app.command()
def liveness(
    limit: int = typer.Option(40, "--limit", min=1, help="Maximum jobs to check"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Emit nothing on success"),
) -> None:
    """Check active jobs for expiry/ghost signals (lazy-imports liveness module)."""
    cfg, store = _load_cfg_and_store()
    try:
        from jobsearch.liveness import check_active_jobs_liveness
    except Exception as exc:
        _fail(f"Could not import jobsearch.liveness.check_active_jobs_liveness: {exc}")

    try:
        result = _invoke_roles(
            check_active_jobs_liveness,
            cfg=cfg,
            store=store,
            extra={"limit": limit},
        )
    except Exception as exc:
        _fail(f"liveness failed: {exc}")

    if quiet:
        return
    if isinstance(result, (dict, list)):
        typer.echo(_dump_json(result))
    elif result is None:
        typer.echo("liveness complete")
    else:
        typer.echo(str(result))


@app.command("outcomes-watch")
def outcomes_watch(
    limit: int = typer.Option(50, "--limit", min=1, help="Maximum inbound emails per run"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Emit nothing on success"),
) -> None:
    """Classify inbound outcome/OA emails and emit due assessment reminders."""
    cfg, store = _load_cfg_and_store()
    try:
        from jobsearch.ingest.imap_outcomes import run_outcome_watch
    except Exception as exc:
        _fail(f"Could not import jobsearch.ingest.imap_outcomes: {exc}")

    try:
        watch_result = _invoke_roles(
            run_outcome_watch,
            cfg=cfg,
            store=store,
            extra={"max_messages": limit},
        )
    except Exception as exc:
        _fail(f"outcomes-watch failed: {exc}")

    failed = (
        isinstance(watch_result, dict)
        and watch_result.get("ok") is False
        and watch_result.get("reason") != "imap_not_configured"
    )
    if quiet:
        if failed:
            reason = watch_result.get("reason") or watch_result.get("errors") or "unknown error"
            _eprint(f"outcomes-watch failed: {reason}")
            raise typer.Exit(code=1)
        return
    typer.echo(_dump_json({"watch": watch_result}))
    if failed:
        raise typer.Exit(code=1)


@app.command("outreach-remind")
def outreach_remind(
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Emit nothing on success"),
) -> None:
    """Enqueue due outreach follow-up reminders (lazy-imports outreach_helper)."""
    cfg, store = _load_cfg_and_store()
    try:
        from jobsearch.tailor.outreach_helper import emit_due_outreach_followups
    except Exception as exc:
        _fail(
            "Could not import "
            f"jobsearch.tailor.outreach_helper.emit_due_outreach_followups: {exc}"
        )

    try:
        result = _invoke_roles(
            emit_due_outreach_followups,
            cfg=cfg,
            store=store,
        )
    except Exception as exc:
        _fail(f"outreach-remind failed: {exc}")

    if quiet:
        return
    if isinstance(result, (dict, list)):
        typer.echo(_dump_json(result))
    elif result is None:
        typer.echo("outreach-remind complete")
    else:
        typer.echo(str(result))


@app.command("prep-pack")
def prep_pack(
    job_id: int = typer.Argument(..., help="Job id to generate a prep pack for"),
    stage: str = typer.Option(..., "--stage", help="Prep stage: oa | interview"),
    vendor: str | None = typer.Option(None, "--vendor", help="Assessment/interview vendor (optional)"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Emit nothing on success"),
) -> None:
    """Generate a deadline-aware OA/interview prep pack for one job."""
    stage_norm = stage.lower().strip()
    if stage_norm not in {"oa", "interview"}:
        _fail(f"Invalid --stage '{stage}'. Choose from oa, interview.")

    cfg, store = _load_cfg_and_store()
    job = _require_job(store, job_id)
    try:
        from jobsearch.tailor.prep_pack import generate_prep_pack
    except Exception as exc:
        _fail(f"Could not import jobsearch.tailor.prep_pack.generate_prep_pack: {exc}")

    try:
        result = _invoke_roles(
            generate_prep_pack,
            cfg=cfg,
            store=store,
            job=job,
            extra={
                "job_id": job_id,
                "stage": stage_norm,
                "vendor_override": vendor,
            },
        )
    except Exception as exc:
        _fail(f"prep-pack failed: {exc}")

    if isinstance(result, tuple) and len(result) == 2:
        path, summary = result
        if isinstance(summary, dict):
            result = {"path": str(path), **summary}
        else:
            result = {"path": str(path), "summary": summary}

    if quiet:
        return
    if isinstance(result, (dict, list)):
        typer.echo(_dump_json(result))
    elif result is None:
        typer.echo(f"Prep pack generated for job {job_id} ({stage_norm}).")
    else:
        typer.echo(str(result))


# ---------------------------------------------------------------------------
# gate (Hermes wakeAgent pre-check)
# ---------------------------------------------------------------------------
def _emit_gate(payload: dict[str, Any]) -> None:
    # Compact-ish single JSON line matching Hermes' wakeAgent gate contract.
    typer.echo(json.dumps(payload, default=_json_default))


def _gate_false() -> None:
    _emit_gate({"wakeAgent": False})


def _day_start_iso(cfg: RuntimeConfig | None = None) -> str:
    tz_name = str((cfg.pipeline if cfg else {}).get("timezone", "UTC") or "UTC")
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    local_now = datetime.now(tz)
    local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return local_midnight.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _latest_iso(store: JobStore, table: str, where: str = "1=1", column: str = "created_at") -> str | None:
    try:
        with store.read_conn() as conn:
            row = conn.execute(
                f"SELECT MAX({column}) AS ts FROM {table} WHERE {where}"
            ).fetchone()
        return str(row["ts"]) if row and row["ts"] else None
    except sqlite3.Error:
        return None


def _count_since(store: JobStore, sql: str, params: list[Any]) -> int:
    with store.read_conn() as conn:
        row = conn.execute(sql, params).fetchone()
    return int(row["c"]) if row else 0


def _gate_stage(
    stage: str,
    cfg: RuntimeConfig,
    store: JobStore,
) -> dict[str, Any]:
    if store.is_paused():
        _gate_false()
        raise typer.Exit()

    now = utcnow()
    now_iso = now.replace(microsecond=0).isoformat()
    budgets = cfg.pipeline.get("budgets") or {}

    if stage == "weekly":
        with store.read_conn() as conn:
            total_jobs = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM jobs WHERE merged_into_id IS NULL"
                ).fetchone()["c"]
            )
        if total_jobs == 0:
            _gate_false()
            raise typer.Exit()
        from jobsearch.analytics.metrics import resolve_period_key

        tz_name = str(cfg.pipeline.get("timezone", "UTC") or "UTC")
        period_key = resolve_period_key(now, tz_name=tz_name)
        report_path = cfg.reports_dir / "weekly" / f"{period_key}.md"
        preg_wake = os.environ.get("JOBSEARCH_WEEKLY_PREGENERATED", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if report_path.exists() and not preg_wake:
            _gate_false()
            raise typer.Exit()
        _emit_gate(
            {
                "wakeAgent": True,
                "context": {
                    "stage": "weekly",
                    "period_key": period_key,
                    "jobs_total": total_jobs,
                    "reports_dir": str(cfg.reports_dir / "weekly"),
                    "delivery_channel": cfg.delivery_channel,
                    "autonomy_mode": cfg.autonomy_mode.value,
                },
            }
        )
        raise typer.Exit()

    stage_settings = {
        "t1": {
            "state": "t1_pending",
            "min_queue_key": "t1_min_queue_to_wake",
            "min_queue_default": 3,
            "max_wait_key": "t1_max_wait_minutes",
            "max_wait_default": 30,
            "batch_key": "t1_batch_size",
            "batch_default": 8,
            "cap_key": "t1_daily_cap",
            "cap_default": 120,
            "budget_table": "evaluations",
            "budget_sql": "SELECT COUNT(*) AS c FROM evaluations WHERE tier = 't1' AND created_at >= ?",
        },
        "t2": {
            "state": "t2_pending",
            "min_queue_key": "t2_min_queue_to_wake",
            "min_queue_default": 1,
            "max_wait_key": "t2_max_wait_minutes",
            "max_wait_default": 30,
            "batch_key": "t2_batch_size",
            "batch_default": 1,
            "cap_key": "t2_daily_cap",
            "cap_default": 25,
            "budget_table": "evaluations",
            "budget_sql": "SELECT COUNT(*) AS c FROM evaluations WHERE tier = 't2' AND created_at >= ?",
        },
        "tailor": {
            "state": "tailor_pending",
            "min_queue_key": "tailor_min_queue_to_wake",
            "min_queue_default": 1,
            "max_wait_key": "tailor_max_wait_minutes",
            "max_wait_default": 30,
            "batch_key": "tailor_batch_size",
            "batch_default": 3,
            "cap_key": "tailor_daily_cap",
            "cap_default": 15,
            "budget_table": "documents",
            "budget_sql": "SELECT COUNT(*) AS c FROM documents WHERE kind = 'tailor_plan' AND created_at >= ?",
        },
    }.get(stage)
    if stage_settings is None:
        _fail(f"Unknown gate stage: {stage}")

    # Budget check
    day_start = _day_start_iso(cfg)
    used = _count_since(store, stage_settings["budget_sql"], [day_start])
    cap = int(budgets.get(stage_settings["cap_key"], stage_settings["cap_default"]))
    if used >= cap:
        _gate_false()
        raise typer.Exit()

    with store.read_conn() as conn:
        pending_total = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM jobs WHERE pipeline_state = ? AND merged_into_id IS NULL",
                (stage_settings["state"],),
            ).fetchone()["c"]
        )
        ready_rows = conn.execute(
            """
            SELECT id, pipeline_state, priority_band, role_lane, worth_it_score,
                   first_seen_at, updated_at, next_action_at
            FROM jobs
            WHERE pipeline_state = ?
              AND merged_into_id IS NULL
              AND (next_action_at IS NULL OR next_action_at <= ?)
              AND (lease_expires_at IS NULL OR lease_expires_at <= ?)
            ORDER BY freshness_score DESC, first_seen_at DESC
            """,
            (stage_settings["state"], now_iso, now_iso),
        ).fetchall()
        ready = [dict(r) for r in ready_rows]

    if not ready:
        _gate_false()
        raise typer.Exit()

    min_queue = int(budgets.get(stage_settings["min_queue_key"], stage_settings["min_queue_default"]))
    max_wait_min = int(
        budgets.get(stage_settings["max_wait_key"], stage_settings["max_wait_default"])
    )
    batch_size = int(budgets.get(stage_settings["batch_key"], stage_settings["batch_default"]))

    should_wake = len(ready) >= min_queue
    if not should_wake and max_wait_min >= 0:
        # If the oldest ready job has waited past max_wait_minutes, wake for a partial batch.
        refs = [
            _parse_iso(r.get("next_action_at"))
            or _parse_iso(r.get("updated_at"))
            or _parse_iso(r.get("first_seen_at"))
            for r in ready
        ]
        refs = [r for r in refs if r is not None]
        if refs:
            oldest = min(refs)
            if now - oldest >= timedelta(minutes=max_wait_min):
                should_wake = True

    if not should_wake:
        _gate_false()
        raise typer.Exit()

    n_to_process = min(batch_size, len(ready))
    _emit_gate(
        {
            "wakeAgent": True,
            "context": {
                "stage": stage,
                "queue_state": stage_settings["state"],
                "queue_count": len(ready),
                "pending_total": pending_total,
                "min_queue_to_wake": min_queue,
                "max_wait_minutes": max_wait_min,
                "batch_size": batch_size,
                "recommended_job_ids": [int(r["id"]) for r in ready[:n_to_process]],
                "daily_used": used,
                "daily_cap": cap,
                "autonomy_mode": cfg.autonomy_mode.value,
                "delivery_channel": cfg.delivery_channel,
                "policy_version": cfg.policy_version,
                "rubric_version": cfg.rubric_version,
                "profile_version": cfg.profile_version,
            },
        }
    )
    raise typer.Exit()


@app.command()
def gate(
    stage: str = typer.Option(..., "--stage", help="t1 | t2 | tailor | weekly"),
) -> None:
    """Print Hermes wakeAgent pre-check JSON for a pipeline stage."""
    stage_norm = stage.lower().strip()
    if stage_norm not in {"t1", "t2", "tailor", "weekly"}:
        _fail(f"Invalid --stage '{stage}'. Choose from t1, t2, tailor, weekly.")
    cfg, store = _load_cfg_and_store()
    _gate_stage(stage_norm, cfg, store)


# ---------------------------------------------------------------------------
# render-qa
# ---------------------------------------------------------------------------
def _build_deterministic_plan(
    job: dict[str, Any],
    profile: CandidateProfile,
    cfg: RuntimeConfig,
) -> TailoringPlan:
    lane = str(job.get("role_lane") or "gateway_data_commercial")
    summary = profile.summary_variants.get(lane) or next(
        iter(profile.summary_variants.values()),
        f"{profile.headline} Seeking the {job.get('title', 'role')} position at "
        f"{job.get('company', 'your team')}.",
    )
    summary = " ".join(str(summary).split())
    if len(summary) < 40:
        summary = (summary + " " + ("Evidence-backed analytics and reporting skills.")).strip()
    summary = summary[:450]

    evidence = profile.all_evidence_map()
    evidence_ids = list(evidence.keys())
    first_evidence = evidence_ids[0] if evidence_ids else "edu_bcom"

    selected_skills: dict[str, list[str]] = {}
    for idx, (category, skills) in enumerate(profile.skills.items()):
        if idx >= 3:
            break
        selected_skills[str(category)] = [str(s) for s in skills[:3]]
        if len(selected_skills) >= 2:
            break
    if not selected_skills:
        selected_skills = {"Skills": ["SQL", "Python", "Excel"]}

    experience_entries: list[TailoredExperienceEntry] = []
    for exp in profile.experience[:3]:
        bullets: list[TailoredBullet] = []
        for bullet in exp.bullets[:2]:
            text = " ".join(bullet.text.split())[:260]
            if len(text) < 10:
                continue
            bullets.append(TailoredBullet(evidence_id=bullet.id, text=text))
        if bullets:
            experience_entries.append(
                TailoredExperienceEntry(experience_id=exp.id, bullets=bullets)
            )

    project_entries: list[TailoredProjectEntry] = []
    for proj in profile.projects[:2]:
        bullets = []
        for bullet in proj.bullets[:2]:
            text = " ".join(bullet.text.split())[:260]
            if len(text) < 10:
                continue
            bullets.append(TailoredBullet(evidence_id=bullet.id, text=text))
        if bullets:
            project_entries.append(
                TailoredProjectEntry(project_id=proj.id, bullets=bullets)
            )

    title = str(job.get("title") or "the advertised role")[:120]
    company = str(job.get("company") or "your organisation")[:120]
    skills_flat = [s for vals in selected_skills.values() for s in vals]
    skills_phrase = ", ".join(skills_flat[:3]) or "SQL, Python, and Excel"
    p1_text = (
        f"I am applying for the {title} role at {company}. My Commerce background in "
        f"Economics and Data Analytics, combined with hands-on {skills_phrase} experience, "
        "maps directly to the responsibilities described in the posting."
    )[:700]
    p2_text = (
        f"I would welcome the opportunity to discuss how my evidence-backed experience in "
        f"{skills_phrase} and structured reporting can help {company} deliver reliable, "
        "decision-ready insights. Thank you for considering my application."
    )[:700]

    answer_bank = profile.answer_bank
    screening_answers = {
        "work_authorization_au": answer_bank.work_authorization_au,
        "requires_sponsorship": "No" if not answer_bank.requires_sponsorship else "Yes",
        "availability_hours_per_week": answer_bank.availability_hours_per_week,
        "notice_period": answer_bank.notice_period,
        "expected_hourly_aud": str(answer_bank.expected_hourly_aud),
        "expected_hourly_usd_remote": str(answer_bank.expected_hourly_usd_remote),
    }
    screening_answers.update(answer_bank.custom_answers)

    plan = TailoringPlan(
        job_id=int(job["id"]),
        target_title=title,
        summary_text=summary,
        summary_evidence_ids=[first_evidence],
        selected_skills=selected_skills,
        experience=experience_entries,
        projects=project_entries,
        cover_letter_salutation="Dear Hiring Team,",
        cover_letter_paragraphs=[
            TailoredParagraph(text=p1_text, evidence_ids=[first_evidence]),
            TailoredParagraph(
                text=p2_text,
                evidence_ids=[first_evidence, *evidence_ids[1:2]],
            ),
        ],
        screening_answers=screening_answers,
        needs_user_questions=[],
        outreach_note="",
        template_name="student_ats_1p",
    )
    return plan


@app.command("render-qa")
def render_qa(
    limit: int = typer.Option(5, "--limit", min=1, help="Maximum pending jobs to process"),
    auto_plan: bool = typer.Option(
        False,
        "--auto-plan",
        help="Build deterministic tailoring plans for tailor_pending jobs without an LLM",
    ),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Emit nothing on success"),
) -> None:
    """Render PDFs/DOCX and run deterministic mechanical QA on pending jobs."""
    cfg, store = _load_cfg_and_store()
    try:
        from jobsearch.tailor.pipeline import render_and_qa_job
    except Exception as exc:
        _fail(f"Could not import jobsearch.tailor.pipeline.render_and_qa_job: {exc}")

    auto_planned: list[int] = []
    processed: list[dict[str, Any]] = []
    if auto_plan:
        try:
            profile = cfg.load_profile()
        except Exception as exc:
            _fail(f"Cannot auto-plan without a valid profile: {exc}")
        try:
            from jobsearch.tailor.pipeline import build_deterministic_tailoring_plan
        except Exception:
            build_deterministic_tailoring_plan = None  # type: ignore[assignment]
        tailor_jobs = store.claim_jobs_for_state(
            from_state="tailor_pending",
            to_state="tailor_pending",
            lease_owner="cli_render_qa_auto_plan",
            limit=limit,
            lease_seconds=600,
        )
        for job in tailor_jobs:
            evaluation = store.get_latest_evaluation(int(job["id"]), tier="t2") or store.get_latest_evaluation(
                int(job["id"])
            )
            if build_deterministic_tailoring_plan is not None:
                plan = build_deterministic_tailoring_plan(job, profile, evaluation)
            else:
                plan = _build_deterministic_plan(job, profile, cfg)
            payload = plan.model_dump(mode="json")
            out_dir = cfg.artifacts_dir / f"job_{job['id']}"
            out_dir.mkdir(parents=True, exist_ok=True)
            plan_path = out_dir / "tailor_plan.json"
            serialized = json.dumps(payload, indent=2, sort_keys=True)
            plan_path.write_text(serialized + "\n", encoding="utf-8")
            store.insert_document(
                job_id=int(job["id"]),
                kind="tailor_plan",
                content_hash=hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16],
                file_path=str(plan_path),
                template_name=plan.template_name,
                qa_passed=True,
                qa_report={"auto_plan": True},
            )
            store.update_job_fields(
                int(job["id"]),
                pipeline_state="render_pending",
                lease_owner=None,
                lease_expires_at=None,
                next_action_at=None,
            )
            store.log_event(
                "tailor.auto_plan",
                job_id=int(job["id"]),
                actor="cli",
                payload={"plan_path": str(plan_path)},
            )
            auto_planned.append(int(job["id"]))

    jobs = store.claim_jobs_for_state(
        from_state="render_pending",
        to_state="render_pending",
        lease_owner="cli_render_qa",
        limit=limit,
        lease_seconds=600,
    )
    errors: list[str] = []
    for job in jobs:
        try:
            result = _invoke_roles(
                render_and_qa_job,
                cfg=cfg,
                store=store,
                job=job,
            )
            processed.append(
                {
                    "job_id": int(job["id"]),
                    "result": result if isinstance(result, (dict, list, str, int, float, bool)) else str(result),
                }
            )
        except Exception as exc:
            errors.append(f"job {job['id']}: {exc}")
            store.log_event(
                "render_qa.error",
                job_id=int(job["id"]),
                actor="cli",
                payload={"error": str(exc)},
            )
            try:
                store.update_job_fields(
                    int(job["id"]),
                    lease_owner=None,
                    lease_expires_at=None,
                )
            except Exception:
                pass

    if not quiet:
        typer.echo(
            _dump_json(
                {
                    "auto_planned": auto_planned,
                    "processed": processed,
                    "errors": errors,
                }
            )
        )
    if errors:
        for err in errors:
            _eprint(f"render-qa error: {err}")
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# submit
# ---------------------------------------------------------------------------
@app.command()
def submit(
    limit: int = typer.Option(2, "--limit", min=1, help="Maximum applications to process"),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--live",
        help="Dry-run by default; --live enables actual submission within policy caps",
    ),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Emit nothing on success"),
) -> None:
    """Run the staged-autonomy submission worker."""
    cfg, store = _load_cfg_and_store()
    if not dry_run and cfg.autonomy_mode == AutonomyMode.DRAFT_ONLY:
        _fail("Refusing --live while pipeline.autonomy.mode is draft_only")
    try:
        from jobsearch.submit.worker import run_submission_worker
    except Exception as exc:
        _fail(f"Could not import jobsearch.submit.worker.run_submission_worker: {exc}")

    try:
        result = _invoke_roles(
            run_submission_worker,
            cfg=cfg,
            store=store,
            extra={"limit": limit, "dry_run": dry_run, "live": not dry_run},
            aliases={"dry_run": "live"},
        )
    except Exception as exc:
        _fail(f"submit failed: {exc}")

    if quiet:
        return
    if isinstance(result, (dict, list)):
        typer.echo(_dump_json(result))
    elif result is None:
        typer.echo("submit complete")
    else:
        typer.echo(str(result))


# ---------------------------------------------------------------------------
# outbox (no_agent delivery)
# ---------------------------------------------------------------------------
def _format_outbox_item(item: dict[str, Any]) -> str:
    severity = str(item.get("severity") or "info").upper()
    title = str(item.get("title") or "").strip()
    body = str(item.get("body") or "").strip()
    header = f"[{severity}] {title}".strip()
    return f"{header}\n{body}".strip()


@app.command()
def outbox(
    limit: int = typer.Option(20, "--limit", min=1, help="Maximum unsent messages"),
    no_mark_sent: bool = typer.Option(
        False, "--no-mark-sent", help="Print without marking messages as sent"
    ),
) -> None:
    """Print formatted unsent notifications verbatim for Hermes no_agent cron delivery."""
    cfg, store = _load_cfg_and_store()
    pending = store.fetch_unsent_outbox(limit=limit)

    messages: list[Any] | None = None
    try:
        from jobsearch.notify.outbox import flush_outbox
    except Exception:
        flush_outbox = None  # type: ignore[assignment]

    if flush_outbox is not None:
        try:
            res = _invoke_roles(
                flush_outbox,
                cfg=cfg,
                store=store,
                extra={
                    "limit": limit,
                    "mark_sent": not no_mark_sent,
                    "no_mark_sent": no_mark_sent,
                },
                aliases={"mark_sent": "no_mark_sent"},
            )
            if isinstance(res, str):
                messages = [res]
            elif isinstance(res, list):
                messages = res
            elif isinstance(res, dict) and isinstance(res.get("messages"), list):
                messages = res["messages"]
            elif res is None:
                messages = [_format_outbox_item(item) for item in pending]
            else:
                messages = [str(res)]
        except Exception as exc:
            if not pending:
                return
            _eprint(f"outbox flush error: {exc}")
            raise typer.Exit(code=1)
    else:
        messages = [_format_outbox_item(item) for item in pending]
        if not no_mark_sent:
            for item in pending:
                store.mark_outbox_sent(int(item["id"]))

    if not messages:
        return
    rendered: list[str] = []
    for msg in messages:
        if isinstance(msg, dict):
            rendered.append(_format_outbox_item(msg))
        else:
            rendered.append(str(msg))
    typer.echo("\n\n".join(rendered))


# ---------------------------------------------------------------------------
# approval & lifecycle commands
# ---------------------------------------------------------------------------
def _require_job(store: JobStore, job_id: int) -> dict[str, Any]:
    job = store.get_job(job_id)
    if not job:
        _fail(f"Job {job_id} not found")
    return job


@app.command()
def approve(job_id: int = typer.Argument(..., help="Job id to approve")) -> None:
    """Approve a drafted job/application for submission."""
    cfg, store = _load_cfg_and_store()
    job = _require_job(store, job_id)
    state = str(job.get("pipeline_state") or "").strip().lower()
    legitimacy = str(job.get("legitimacy_tier") or "").strip().lower()
    if state in {"t0_rejected", "expired", "skipped", "error"}:
        _fail(f"Refusing to approve job {job_id}: pipeline_state={state}")
    if legitimacy == "scam_blocked":
        _fail(f"Refusing to approve job {job_id}: legitimacy_tier=scam_blocked")
    thresholds = (cfg.rubric or {}).get("thresholds", {}) or {}
    try:
        scam_hard_block = int(thresholds.get("scam_hard_block", 65))
    except Exception:
        scam_hard_block = 65
    try:
        scam_risk = int(job.get("scam_risk") or 0)
    except Exception:
        scam_risk = 0
    if scam_risk >= scam_hard_block:
        _fail(
            f"Refusing to approve job {job_id}: scam_risk={scam_risk} "
            f">= scam_hard_block={scam_hard_block}"
        )

    from jobsearch.submit.adapters import select_adapter

    selected_adapter = select_adapter(job)
    tier_by_adapter = {
        "direct_email": "tier1_email",
        "greenhouse": "tier2_ats_prefill",
        "lever": "tier2_ats_prefill",
        "ashby": "tier2_ats_prefill",
        "human_pack": "tier3_human_pack",
    }
    now = utcnow_iso()
    app = store.get_application_for_job(job_id)
    if app is None:
        template_name = "student_ats_1p"
        latest_doc = store.get_latest_document(job_id, "tailor_plan")
        if latest_doc:
            template_name = str(latest_doc.get("template_name") or template_name)
        submission_tier = str(
            job.get("submission_tier")
            or tier_by_adapter.get(selected_adapter, "tier3_human_pack")
        )
        app_id, _created = store.create_or_get_application(
            job_id=job_id,
            idempotency_key=f"app:job:{job_id}",
            autonomy_mode=cfg.autonomy_mode.value,
            submission_tier=submission_tier,
            adapter_name=selected_adapter,
            status="approved",
            policy_version=cfg.policy_version,
            profile_version=cfg.profile_version,
            rubric_version=cfg.rubric_version,
            template_version=template_name,
        )
        store.update_application(
            app_id,
            status="approved",
            approved_at=now,
            approved_by="cli",
            needs_user_reason=None,
            lease_owner=None,
            lease_expires_at=None,
        )
    else:
        app_id = int(app["id"])
        app_status = str(app.get("status") or "").strip().lower()
        if app_status in {"submitted", "submitting", "outcome_unknown"}:
            _fail(
                f"Refusing to approve job {job_id}: application {app_id} "
                f"is already '{app_status}'"
            )
        update_fields: dict[str, Any] = {
            "status": "approved",
            "approved_at": now,
            "approved_by": "cli",
            "needs_user_reason": None,
            "lease_owner": None,
            "lease_expires_at": None,
        }
        current_adapter = str(app.get("adapter_name") or "").strip().lower()
        if current_adapter in {"", "base", "human_pack", "cli_manual"} and (
            current_adapter in {"", "base", "cli_manual"}
            or selected_adapter != "human_pack"
        ):
            update_fields["adapter_name"] = selected_adapter
        store.update_application(app_id, **update_fields)
    store.update_job_fields(
        job_id,
        pipeline_state="approved",
        lease_owner=None,
        lease_expires_at=None,
        next_action_at=None,
        failure_class=None,
    )
    store.log_event(
        "application.approved",
        job_id=job_id,
        application_id=app_id,
        actor="cli",
        payload={"approved_at": now},
    )
    typer.echo(f"Approved job {job_id} (application {app_id}).")


@app.command()
def skip(
    job_id: int = typer.Argument(..., help="Job id to skip"),
    reason: str = typer.Option("", "--reason", help="Reason for skipping"),
) -> None:
    """Skip a job and record the reason."""
    _cfg, store = _load_cfg_and_store()
    _require_job(store, job_id)
    store.update_job_fields(job_id, pipeline_state="skipped", next_action_at=None)
    app = store.get_application_for_job(job_id)
    app_id = None
    if app:
        app_id = int(app["id"])
        store.update_application(app_id, status="skipped")
    store.log_event(
        "job.skipped",
        job_id=job_id,
        application_id=app_id,
        actor="cli",
        payload={"reason": reason},
    )
    typer.echo(f"Skipped job {job_id}" + (f": {reason}" if reason else "."))


@app.command()
def pause(
    reason: str = typer.Option("", "--reason", help="Reason for pausing the pipeline"),
) -> None:
    """Pause all agent/submission pipelines via the global kill switch."""
    _cfg, store = _load_cfg_and_store()
    store.set_paused(True, actor="cli", reason=reason)
    typer.echo("Pipeline paused." + (f" Reason: {reason}" if reason else ""))


@app.command()
def resume() -> None:
    """Resume the pipeline after a pause."""
    _cfg, store = _load_cfg_and_store()
    store.set_paused(False, actor="cli", reason="resumed via cli")
    typer.echo("Pipeline resumed.")


@app.command()
def outcome(
    job_id: int = typer.Argument(..., help="Job id"),
    status: str = typer.Argument(..., help="Outcome status (interview, offer, rejected, ...)"),
) -> None:
    """Record an application outcome for a job."""
    cfg, store = _load_cfg_and_store()
    _require_job(store, job_id)
    status_norm = status.lower().strip()
    valid_statuses = {s.value for s in ApplicationStatus}
    if status_norm not in valid_statuses:
        _fail(
            f"Invalid outcome status '{status}'. Valid values: "
            + ", ".join(sorted(valid_statuses))
        )
    now = utcnow_iso()
    app = store.get_application_for_job(job_id)
    if app is None:
        job = _require_job(store, job_id)
        from jobsearch.submit.adapters import select_adapter

        adapter_name = select_adapter(job)
        app_id, _created = store.create_or_get_application(
            job_id=job_id,
            idempotency_key=f"app:job:{job_id}",
            autonomy_mode=cfg.autonomy_mode.value,
            submission_tier=str(job.get("submission_tier") or "tier3_human_pack"),
            adapter_name=adapter_name,
            status=status_norm,
            policy_version=cfg.policy_version,
            profile_version=cfg.profile_version,
            rubric_version=cfg.rubric_version,
        )
    else:
        app_id = int(app["id"])
    store.update_application(
        app_id,
        status=status_norm,
        outcome_status=status_norm,
        outcome_updated_at=now,
    )
    store.log_event(
        "application.outcome",
        job_id=job_id,
        application_id=app_id,
        actor="cli",
        payload={"status": status_norm},
    )
    typer.echo(f"Recorded outcome '{status_norm}' for job {job_id} (application {app_id}).")


# ---------------------------------------------------------------------------
# stats / weekly-report / backup / watchdog
# ---------------------------------------------------------------------------
@app.command()
def stats(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON stats."),
) -> None:
    """Show queue, application, source, and outbox counts."""
    cfg, store = _load_cfg_and_store()
    from jobsearch.analytics.metrics import resolve_period_key

    with store.read_conn() as conn:
        total_jobs = int(conn.execute("SELECT COUNT(*) AS c FROM jobs").fetchone()["c"])
        app_rows = conn.execute(
            "SELECT status, COUNT(*) AS c FROM applications GROUP BY status ORDER BY status"
        ).fetchall()
        apps_by_status = {str(r["status"]): int(r["c"]) for r in app_rows}
        outbox_pending = int(
            conn.execute("SELECT COUNT(*) AS c FROM outbox WHERE sent_at IS NULL").fetchone()["c"]
        )
        source_row = conn.execute(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END), 0) AS enabled, "
            "COALESCE(SUM(CASE WHEN circuit_state = 'open' THEN 1 ELSE 0 END), 0) AS open "
            "FROM job_sources"
        ).fetchone()
        last_run_row = conn.execute(
            "SELECT MAX(started_at) AS ts FROM source_runs"
        ).fetchone()

    payload = {
        "paused": store.is_paused(),
        "autonomy_mode": cfg.autonomy_mode.value,
        "delivery_channel": cfg.delivery_channel,
        "db_path": str(cfg.db_path),
        "home": str(cfg.home),
        "current_week_period_key": resolve_period_key(
            tz_name=str(cfg.pipeline.get("timezone", "UTC") or "UTC")
        ),
        "total_jobs": total_jobs,
        "queue_counts": store.queue_counts(),
        "applications_by_status": apps_by_status,
        "total_applications": sum(apps_by_status.values()),
        "outbox_pending": outbox_pending,
        "sources": {
            "total": int(source_row["total"]) if source_row else 0,
            "enabled": int(source_row["enabled"]) if source_row else 0,
            "open_circuits": int(source_row["open"]) if source_row else 0,
        },
        "last_source_run_at": last_run_row["ts"] if last_run_row else None,
        "versions": {
            "policy_version": cfg.policy_version,
            "rubric_version": cfg.rubric_version,
            "profile_version": cfg.profile_version,
        },
    }

    if as_json:
        typer.echo(_dump_json(payload))
        return
    typer.echo(f"Jobs: {total_jobs} | Applications: {sum(apps_by_status.values())} | "
               f"Outbox pending: {outbox_pending}")
    typer.echo(f"Paused: {store.is_paused()} | Autonomy: {cfg.autonomy_mode.value}")
    for state, count in sorted(payload["queue_counts"].items()):
        typer.echo(f"  {state}: {count}")
    for status_name, count in sorted(apps_by_status.items()):
        typer.echo(f"  app[{status_name}]: {count}")
    sources = payload["sources"]
    typer.echo(
        f"Sources: {sources['enabled']}/{sources['total']} enabled, "
        f"{sources['open_circuits']} open circuit(s)"
    )


@app.command("weekly-report")
def weekly_report_cmd(
    as_json: bool = typer.Option(False, "--json", help="Emit summary JSON only."),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Emit nothing on success"),
) -> None:
    """Generate the current ISO week's markdown + JSON analytics report."""
    from jobsearch.analytics.weekly import generate_weekly_report

    cfg, store = _load_cfg_and_store()
    md_path, json_path, summary = generate_weekly_report(cfg, store)
    if quiet:
        return
    if as_json:
        typer.echo(_dump_json(summary))
        return
    typer.echo(f"Weekly report written: {md_path}")
    typer.echo(f"Weekly metrics JSON: {json_path}")
    if summary["low_sample"]:
        typer.echo(
            f"Low sample (n={summary['n']} < {summary['min_sample_size']}): "
            "percentages suppressed; raw counts only."
        )
    typer.echo(
        f"Funnel counts: {json.dumps(summary['funnel_counts'], sort_keys=True)}"
    )
    typer.echo(f"Tuning proposals: {summary['tuning_proposals_count']}")


@app.command()
def backup(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON summary."),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Emit nothing on success"),
) -> None:
    """Create a consistent online SQLite backup under $JOBSEARCH_HOME/backups."""
    cfg, store = _load_cfg_and_store()
    cfg.backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = cfg.backups_dir / f"jobsearch-{stamp}.db"
    counter = 1
    while dest.exists():
        dest = cfg.backups_dir / f"jobsearch-{stamp}-{counter}.db"
        counter += 1
    store.backup_to(dest)
    store.log_event("cli.backup", actor="cli", payload={"path": str(dest)})
    info = {"ok": True, "backup_path": str(dest), "bytes": dest.stat().st_size}
    if quiet:
        return
    if as_json:
        typer.echo(_dump_json(info))
    else:
        typer.echo(f"Backup written: {dest} ({info['bytes']} bytes)")


@app.command()
def watchdog(
    max_age_hours: float = typer.Option(
        26.0, "--max-age-hours", help="Alert if latest successful ingestion is older than this"
    ),
) -> None:
    """Alert ONLY if DB is broken/stale or source health is degraded; silent when healthy."""
    cfg = load_runtime_config()
    alerts: list[str] = []

    if not cfg.db_path.exists():
        typer.echo(f"ALERT: jobsearch database missing at {cfg.db_path}")
        return

    try:
        store = JobStore(cfg.db_path)
        conn = store.connect()
        try:
            integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
            journal = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
            if integrity.lower() != "ok":
                alerts.append(f"database integrity_check failed: {integrity}")
            if journal.lower() != "wal":
                alerts.append(f"database journal_mode is '{journal}' (expected 'wal')")
            sources = [
                dict(r)
                for r in conn.execute(
                    "SELECT source_id, enabled, circuit_state, consecutive_failures, "
                    "last_success_at, created_at FROM job_sources ORDER BY source_id"
                ).fetchall()
            ]
            job_activity = conn.execute(
                "SELECT MAX(last_seen_at) AS ts, COUNT(*) AS c FROM jobs"
            ).fetchone()
            run_activity = conn.execute(
                "SELECT MAX(COALESCE(finished_at, started_at)) AS ts "
                "FROM source_runs WHERE ok = 1"
            ).fetchone()
        finally:
            conn.close()
    except Exception as exc:
        typer.echo(f"ALERT: jobsearch database error: {exc}")
        return

    now = utcnow()
    max_age = timedelta(hours=max_age_hours)
    timestamps = [
        ts
        for ts in (
            _parse_iso(job_activity["ts"]) if job_activity else None,
            _parse_iso(run_activity["ts"]) if run_activity else None,
        )
        if ts is not None
    ]
    has_jobs = bool(job_activity and int(job_activity["c"]) > 0)
    if not timestamps and not has_jobs:
        alerts.append(
            f"no ingestion activity recorded yet (database {cfg.db_path} has no successful runs)"
        )
    else:
        latest = max(timestamps) if timestamps else None
        if latest is None:
            alerts.append("no successful source run has been recorded")
        elif now - latest > max_age:
            age_h = (now - latest).total_seconds() / 3600.0
            alerts.append(
                f"ingestion is stale: last activity {latest.isoformat()} "
                f"({age_h:.1f}h ago > {max_age_hours:g}h threshold)"
            )

    for source in sources:
        if not source.get("enabled"):
            continue
        source_id = source["source_id"]
        if source.get("circuit_state") == "open":
            alerts.append(
                f"source {source_id} circuit is open "
                f"(failures={source.get('consecutive_failures', 0)})"
            )
        elif int(source.get("consecutive_failures") or 0) >= 5:
            alerts.append(
                f"source {source_id} has {source.get('consecutive_failures')} consecutive failures"
            )
        last_success = _parse_iso(source.get("last_success_at"))
        if last_success is not None and now - last_success > max_age:
            age_h = (now - last_success).total_seconds() / 3600.0
            alerts.append(
                f"source {source_id} last succeeded {age_h:.1f}h ago "
                f"(> {max_age_hours:g}h threshold)"
            )

    if alerts:
        for alert in alerts:
            typer.echo(f"ALERT: {alert}")
    # Silent when healthy.
    return


# ---------------------------------------------------------------------------
# Terminal command center: dashboard / inbox
# ---------------------------------------------------------------------------
_QUEUE_KEYS = (
    "t1_pending",
    "t2_pending",
    "awaiting_approval",
    "approved",
    "submitted",
    "needs_user",
)


def _dashboard_job_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    return {
        "job_id": int(data.get("id") or 0),
        "company": data.get("company") or "",
        "title": data.get("title") or "",
        "lane": data.get("role_lane") or "",
        "role_lane": data.get("role_lane") or "",
        "worth_it_score": data.get("worth_it_score"),
        "tier": data.get("submission_tier") or "",
        "submission_tier": data.get("submission_tier") or "",
        "priority_band": data.get("priority_band") or "",
        "freshness_score": data.get("freshness_score"),
        "fit_score": data.get("fit_score"),
        "legitimacy_tier": data.get("legitimacy_tier") or "",
        "pipeline_state": data.get("pipeline_state") or "",
        "state": data.get("pipeline_state") or "",
        "needs_user_reason": data.get("needs_user_reason"),
        "updated_at": data.get("updated_at"),
        "first_seen_at": data.get("first_seen_at"),
    }


def _dashboard_payload(cfg: RuntimeConfig, store: JobStore) -> dict[str, Any]:
    autonomy = cfg.pipeline.get("autonomy") or {}
    paused = store.is_paused()
    try:
        daily_cap = int(autonomy.get("daily_submission_cap", 8) or 8)
    except (TypeError, ValueError):
        daily_cap = 8
    dry_run = bool(autonomy.get("dry_run", True))
    day_start = _day_start_iso(cfg)

    with store.read_conn() as conn:
        submissions_today = 0
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM applications "
                "WHERE submitted_at IS NOT NULL AND submitted_at >= ?",
                (day_start,),
            ).fetchone()
            submissions_today = int(row["c"]) if row else 0
        except sqlite3.Error:
            submissions_today = 0

        approval_rows = conn.execute(
            """
            SELECT id, company, title, role_lane, worth_it_score, submission_tier,
                   priority_band, freshness_score, fit_score, legitimacy_tier,
                   pipeline_state, updated_at, first_seen_at
            FROM jobs
            WHERE pipeline_state = 'awaiting_approval' AND merged_into_id IS NULL
            ORDER BY COALESCE(worth_it_score, -1) DESC, freshness_score DESC,
                     first_seen_at DESC
            LIMIT 25
            """
        ).fetchall()
        pending_approvals = [_dashboard_job_row(r) for r in approval_rows]

        needs_user_rows = conn.execute(
            """
            SELECT j.id, j.company, j.title, j.role_lane, j.worth_it_score,
                   j.submission_tier, j.priority_band, j.freshness_score,
                   j.fit_score, j.legitimacy_tier, j.pipeline_state,
                   j.updated_at, j.first_seen_at,
                   (
                       SELECT a.needs_user_reason FROM applications a
                       WHERE a.job_id = j.id AND a.needs_user_reason IS NOT NULL
                       ORDER BY a.id DESC LIMIT 1
                   ) AS needs_user_reason
            FROM jobs j
            WHERE j.pipeline_state = 'needs_user' AND j.merged_into_id IS NULL
            ORDER BY j.updated_at DESC, j.id DESC
            LIMIT 25
            """
        ).fetchall()
        needs_user = [_dashboard_job_row(r) for r in needs_user_rows]

        urgent_assessments: list[dict[str, Any]] = []
        try:
            assessment_rows = conn.execute(
                """
                SELECT id, application_id, job_id, company, role, provider,
                       deadline_at, deadline_raw, link, status
                FROM application_assessments
                WHERE status = 'pending'
                ORDER BY CASE WHEN deadline_at IS NULL THEN 1 ELSE 0 END,
                         deadline_at ASC, id ASC
                LIMIT 25
                """
            ).fetchall()
            for r in assessment_rows:
                d = dict(r)
                urgent_assessments.append(
                    {
                        "assessment_id": int(d.get("id") or 0),
                        "id": int(d.get("id") or 0),
                        "application_id": d.get("application_id"),
                        "job_id": d.get("job_id"),
                        "company": d.get("company") or "",
                        "role": d.get("role") or "",
                        "title": d.get("role") or "",
                        "provider": d.get("provider") or "",
                        "deadline_at": d.get("deadline_at"),
                        "deadline_raw": d.get("deadline_raw") or "",
                        "link": d.get("link") or "",
                        "status": d.get("status") or "pending",
                    }
                )
        except sqlite3.Error:
            urgent_assessments = []

        top_rows = conn.execute(
            """
            SELECT id, company, title, role_lane, worth_it_score, submission_tier,
                   priority_band, freshness_score, fit_score, legitimacy_tier,
                   pipeline_state, updated_at, first_seen_at
            FROM jobs
            WHERE merged_into_id IS NULL
              AND pipeline_state NOT IN
                  ('t0_rejected', 'expired', 'skipped', 'error', 'withdrawn')
            ORDER BY COALESCE(worth_it_score, -1) DESC, freshness_score DESC,
                     first_seen_at DESC
            LIMIT 10
            """
        ).fetchall()
        top_jobs = [_dashboard_job_row(r) for r in top_rows]

        source_rows = conn.execute(
            """
            SELECT source_id, kind, enabled, circuit_state, consecutive_failures,
                   last_success_at, open_until, updated_at
            FROM job_sources
            ORDER BY source_id
            """
        ).fetchall()
        source_items: list[dict[str, Any]] = []
        last_success_at: str | None = None
        for r in source_rows:
            d = dict(r)
            enabled = bool(d.get("enabled"))
            circuit = str(d.get("circuit_state") or "closed")
            item_ok = enabled and circuit != "open"
            last_success = d.get("last_success_at")
            if isinstance(last_success, str) and last_success:
                if last_success_at is None or last_success > last_success_at:
                    last_success_at = last_success
            source_items.append(
                {
                    "source_id": d.get("source_id"),
                    "kind": d.get("kind") or "",
                    "enabled": enabled,
                    "circuit_state": circuit,
                    "consecutive_failures": int(d.get("consecutive_failures") or 0),
                    "last_success_at": last_success,
                    "ok": item_ok,
                    "status": "OK" if item_ok else ("OPEN-CIRCUIT" if circuit == "open" else "DISABLED"),
                }
            )

    queue_counts_raw = store.queue_counts()
    queue_counts = {key: int(queue_counts_raw.get(key, 0)) for key in _QUEUE_KEYS}
    for key, val in queue_counts_raw.items():
        queue_counts.setdefault(key, int(val))
    open_circuits = sum(1 for s in source_items if s["circuit_state"] == "open")
    healthy_sources = sum(1 for s in source_items if s["ok"])
    enabled_sources = sum(1 for s in source_items if s["enabled"])

    pipeline_status = {
        "status": "PAUSED" if paused else "RUNNING",
        "paused": paused,
        "autonomy_mode": cfg.autonomy_mode.value,
        "dry_run": dry_run,
        "submissions_today": submissions_today,
        "daily_submission_cap": daily_cap,
        "submission_cap": daily_cap,
        "delivery_channel": cfg.delivery_channel,
        "timezone": str(cfg.pipeline.get("timezone", "UTC") or "UTC"),
    }
    sources_summary = {
        "status": "OK" if open_circuits == 0 else "OPEN-CIRCUIT",
        "ok": open_circuits == 0,
        "total": len(source_items),
        "enabled": enabled_sources,
        "healthy": healthy_sources,
        "ok_count": healthy_sources,
        "open_circuits": open_circuits,
        "last_success_at": last_success_at,
        "last_success": last_success_at,
        "items": source_items,
    }
    return {
        "pipeline": pipeline_status,
        "status": pipeline_status["status"],
        "paused": paused,
        "autonomy_mode": pipeline_status["autonomy_mode"],
        "dry_run": dry_run,
        "submissions_today": submissions_today,
        "daily_submission_cap": daily_cap,
        "queue_counts": queue_counts,
        "pending_approvals": pending_approvals,
        "urgent_assessments": urgent_assessments,
        "needs_user": needs_user,
        "urgent": urgent_assessments + needs_user,
        "top_jobs": top_jobs,
        "sources": sources_summary,
    }


def _render_dashboard(payload: dict[str, Any]) -> None:
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table

    console = Console(width=120)
    pipeline = payload["pipeline"]
    status_color = "red" if pipeline["paused"] else "green"
    console.print(
        Panel(
            f"[bold {status_color}]{pipeline['status']}[/bold {status_color}]  |  "
            f"autonomy: {pipeline['autonomy_mode']}  |  "
            f"dry_run: {pipeline['dry_run']}  |  "
            f"submissions today: {pipeline['submissions_today']}/{pipeline['daily_submission_cap']}",
            title="JobSearch Command Center",
            subtitle=f"timezone: {pipeline.get('timezone', 'UTC')}",
        )
    )

    queue_table = Table(title="Funnel Queue Counts", show_header=True, header_style="bold")
    queue_table.add_column("Queue state")
    queue_table.add_column("Count", justify="right")
    for state in _QUEUE_KEYS:
        queue_table.add_row(state, str(payload["queue_counts"].get(state, 0)))
    for state, count in sorted(payload["queue_counts"].items()):
        if state not in _QUEUE_KEYS:
            queue_table.add_row(state, str(count))
    console.print(queue_table)

    approvals_table = Table(title="Pending Approvals", show_header=True, header_style="bold")
    approvals_table.add_column("Job ID", justify="right")
    approvals_table.add_column("Company")
    approvals_table.add_column("Title")
    approvals_table.add_column("Lane")
    approvals_table.add_column("Worth-it", justify="right")
    approvals_table.add_column("Tier")
    for row in payload["pending_approvals"]:
        score = row.get("worth_it_score")
        approvals_table.add_row(
            str(row.get("job_id", "")),
            str(row.get("company", "")),
            str(row.get("title", "")),
            str(row.get("lane", "")),
            "—" if score is None else f"{float(score):.1f}",
            str(row.get("tier", "")),
        )
    if not payload["pending_approvals"]:
        approvals_table.add_row("—", "No pending approvals", "", "", "", "")
    console.print(approvals_table)

    urgent_table = Table(
        title="Urgent Assessments / Needs User",
        show_header=True,
        header_style="bold",
    )
    urgent_table.add_column("Type")
    urgent_table.add_column("Company")
    urgent_table.add_column("Role")
    urgent_table.add_column("Deadline / Reason")
    urgent_table.add_column("Provider / ID")
    for row in payload["urgent_assessments"]:
        urgent_table.add_row(
            "Assessment",
            str(row.get("company", "")),
            str(row.get("role", "")),
            str(row.get("deadline_at") or row.get("deadline_raw") or "—"),
            str(row.get("provider", "")),
        )
    for row in payload["needs_user"]:
        urgent_table.add_row(
            "Needs user",
            str(row.get("company", "")),
            str(row.get("title", "")),
            str(row.get("needs_user_reason") or "human review required"),
            f"job {row.get('job_id', '')}",
        )
    if not payload["urgent_assessments"] and not payload["needs_user"]:
        urgent_table.add_row("—", "Nothing urgent", "", "", "")
    console.print(urgent_table)

    top_table = Table(
        title="Top 10 Active Jobs (score / freshness)",
        show_header=True,
        header_style="bold",
    )
    top_table.add_column("Job ID", justify="right")
    top_table.add_column("Company")
    top_table.add_column("Title")
    top_table.add_column("Lane")
    top_table.add_column("Score", justify="right")
    top_table.add_column("Fresh", justify="right")
    top_table.add_column("State")
    top_table.add_column("Tier")
    for row in payload["top_jobs"]:
        score = row.get("worth_it_score")
        top_table.add_row(
            str(row.get("job_id", "")),
            str(row.get("company", "")),
            str(row.get("title", "")),
            str(row.get("lane", "")),
            "—" if score is None else f"{float(score):.1f}",
            str(row.get("freshness_score") or 0),
            str(row.get("state", "")),
            str(row.get("tier", "")),
        )
    if not payload["top_jobs"]:
        top_table.add_row("—", "No active jobs", "", "", "", "", "", "")
    console.print(top_table)

    sources = payload["sources"]
    console.print(
        Panel(
            f"Status: {sources['status']}  |  "
            f"Open-circuit: {sources['open_circuits']}  |  "
            f"Last success: {sources['last_success_at'] or 'never'}  |  "
            f"Healthy: {sources['healthy']}/{sources['enabled']} enabled "
            f"({sources['total']} total)",
            title="Source Health",
        )
    )
    if sources["items"]:
        source_table = Table(show_header=True, header_style="bold")
        source_table.add_column("Source")
        source_table.add_column("Enabled")
        source_table.add_column("Circuit")
        source_table.add_column("Failures", justify="right")
        source_table.add_column("Last success")
        for item in sources["items"]:
            source_table.add_row(
                str(item.get("source_id", "")),
                "yes" if item.get("enabled") else "no",
                str(item.get("circuit_state", "")),
                str(item.get("consecutive_failures", 0)),
                str(item.get("last_success_at") or "never"),
            )
        console.print(source_table)


def _run_dashboard(as_json: bool) -> None:
    cfg, store = _load_cfg_and_store()
    payload = _dashboard_payload(cfg, store)
    if as_json:
        typer.echo(_dump_json(payload))
        return
    _render_dashboard(payload)


@app.command()
def dashboard(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON dashboard payload."),
) -> None:
    """Show the Rich terminal command center (pipeline, queues, approvals, jobs, sources)."""
    _run_dashboard(as_json)


@app.command()
def inbox(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON dashboard payload."),
) -> None:
    """Alias for ``jobsearch dashboard``."""
    _run_dashboard(as_json)


# ---------------------------------------------------------------------------
# profile subcommands
# ---------------------------------------------------------------------------
@profile_app.command("validate")
def profile_validate(
    as_json: bool = typer.Option(False, "--json", help="Emit JSON result."),
) -> None:
    """Validate candidate profile schema, evidence ledger, and placeholder status."""
    cfg = load_runtime_config()
    errors: list[str] = []
    result: dict[str, Any] = {
        "valid": False,
        "profile_path": str(cfg.profile_path),
        "is_example": cfg.profile_path.name == "profile.example.yaml",
        "has_placeholders": True,
        "evidence_count": 0,
        "errors": errors,
    }
    profile: CandidateProfile | None = None
    try:
        profile = cfg.load_profile()
        result.update(
            {
                "valid": True,
                "has_placeholders": profile.has_placeholders(),
                "evidence_count": len(profile.all_evidence_map()),
                "name": profile.name,
                "email": profile.email,
            }
        )
    except Exception as exc:
        errors.append(str(exc))

    # Lazy-import sibling validator when available, but keep local schema check authoritative.
    try:
        from jobsearch.tailor.profile import validate_profile

        if profile is not None:
            extra = _invoke_roles(
                validate_profile,
                cfg=cfg,
                extra={"profile": profile},
                aliases={"profile": "candidate_profile"},
            )
            if isinstance(extra, (tuple, list)) and len(extra) == 3:
                ok, errs, warns = extra
                result["module_validation"] = {
                    "ok": bool(ok),
                    "errors": list(errs or []),
                    "warnings": list(warns or []),
                }
                result["warnings"] = list(warns or [])
                if not ok:
                    result["valid"] = False
                    errors.extend(str(e) for e in (errs or []))
            elif isinstance(extra, dict):
                result["module_validation"] = extra
                if extra.get("valid") is False or extra.get("ok") is False:
                    result["valid"] = False
                    errors.extend(str(e) for e in extra.get("errors", []))
            else:
                result["module_validation"] = extra
    except ImportError:
        pass
    except Exception as exc:
        errors.append(f"tailor.profile.validate_profile failed: {exc}")
        result["valid"] = False

    if as_json:
        typer.echo(_dump_json(result))
    else:
        if result["valid"]:
            typer.echo(
                f"Profile valid: {result['profile_path']} "
                f"(evidence={result['evidence_count']}, "
                f"placeholders={result['has_placeholders']})"
            )
        else:
            typer.echo(f"Profile invalid: {result['profile_path']}")
            for error in errors:
                typer.echo(f"  ERROR: {error}")
        if result["has_placeholders"]:
            typer.echo("  WARN: profile contains [YOUR_*] placeholder values")
    if not result["valid"]:
        raise typer.Exit(code=1)


@profile_app.command("import-cv")
def profile_import_cv(
    path: Path = typer.Argument(..., help="Path to CV text/markdown (or PDF with pdftotext)"),
) -> None:
    """Import CV text into the candidate profile (lazy-imports tailor.profile)."""
    if not path.exists():
        _fail(f"CV file not found: {path}")
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        pdftotext = shutil.which("pdftotext")
        if not pdftotext:
            _fail("pdftotext is required to import a PDF CV")
        import subprocess

        proc = subprocess.run(
            [pdftotext, "-layout", str(path), "-"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            _fail(f"pdftotext failed: {proc.stderr.strip()}")
        cv_text = proc.stdout
    elif suffix == ".docx":
        try:
            from docx import Document

            doc = Document(str(path))
            cv_text = "\n".join(p.text for p in doc.paragraphs)
        except Exception as exc:
            _fail(f"Could not read DOCX CV: {exc}")
    else:
        cv_text = path.read_text(encoding="utf-8")

    try:
        from jobsearch.tailor.profile import import_cv_text_to_profile
    except Exception as exc:
        _fail(f"Could not import jobsearch.tailor.profile.import_cv_text_to_profile: {exc}")

    cfg = load_runtime_config()
    target_path = cfg.profile_path
    if target_path.name == "profile.example.yaml":
        target_path = cfg.config_dir / "profile.yaml"
    try:
        result = _invoke_roles(
            import_cv_text_to_profile,
            cfg=cfg,
            extra={
                "cv_text": cv_text,
                "text": cv_text,
                "raw_text": cv_text,
                "out_path": target_path,
                "profile_path": target_path,
            },
            aliases={
                "cv_text": "text",
                "text": "cv_text",
                "out_path": "profile_path",
                "profile_path": "out_path",
            },
        )
    except Exception as exc:
        _fail(f"CV import failed: {exc}")

    if hasattr(result, "model_dump"):
        data = result.model_dump(mode="json")
        typer.echo(
            _dump_json(
                {
                    "ok": True,
                    "profile_path": str(target_path),
                    "name": data.get("name"),
                    "email": data.get("email"),
                    "evidence_count": len(result.all_evidence_map()),
                }
            )
        )
    elif isinstance(result, (dict, list)):
        typer.echo(_dump_json(result))
    elif result is None:
        typer.echo(f"Imported CV from {path} into {cfg.profile_path}")
    else:
        typer.echo(str(result))


def main() -> None:  # pragma: no cover - console script wrapper
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
