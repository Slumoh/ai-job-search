"""Configuration loading, path resolution, and immutable config version hashing."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from jobsearch.models import AutonomyMode, CandidateProfile

PACKAGE_DIR = Path(__file__).resolve().parent        # .../jobsearch
PACKAGE_ROOT = Path(__file__).resolve().parents[2]   # repo jobsearch/ in editable dev


def resolve_default_config_dir() -> Path:
    """Resolve packaged default config dir for both editable dev and wheel installs."""
    for candidate in (PACKAGE_ROOT / "config", PACKAGE_DIR / "_bundled" / "config"):
        if candidate.is_dir():
            return candidate.resolve()
    return (PACKAGE_ROOT / "config").resolve()


def resolve_templates_dir() -> Path:
    """Resolve packaged Jinja/outreach templates dir for both editable dev and wheel installs."""
    env_tpl = os.environ.get("JOBSEARCH_TEMPLATES_DIR")
    if env_tpl:
        return Path(env_tpl).expanduser().resolve()
    for candidate in (PACKAGE_ROOT / "templates", PACKAGE_DIR / "_bundled" / "templates"):
        if candidate.is_dir():
            return candidate.resolve()
    return (PACKAGE_ROOT / "templates").resolve()


DEFAULT_CONFIG_DIR = resolve_default_config_dir()


def _sha256_file_or_dict(data: Any) -> str:
    raw = yaml.safe_dump(data, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def resolve_home() -> Path:
    """Resolve persistent runtime root ($JOBSEARCH_HOME or /opt/data/jobsearch or repo local)."""
    env_home = os.environ.get("JOBSEARCH_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    hermes_default = Path("/opt/data/jobsearch")
    if hermes_default.exists():
        return hermes_default
    return (PACKAGE_ROOT / "data").resolve()


def resolve_config_dir(home: Path | None = None) -> Path:
    env_cfg = os.environ.get("JOBSEARCH_CONFIG_DIR")
    if env_cfg:
        return Path(env_cfg).expanduser().resolve()
    if home and (home / "config").exists():
        return (home / "config").resolve()
    return DEFAULT_CONFIG_DIR


def load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class RuntimeConfig:
    home: Path
    config_dir: Path
    db_path: Path
    artifacts_dir: Path
    reports_dir: Path
    logs_dir: Path
    backups_dir: Path
    pipeline: dict[str, Any]
    sources: dict[str, Any]
    rubric: dict[str, Any]
    profile_path: Path
    policy_version: str
    rubric_version: str
    profile_version: str

    @property
    def autonomy_mode(self) -> AutonomyMode:
        raw = str(self.pipeline.get("autonomy", {}).get("mode", AutonomyMode.APPROVAL_REQUIRED))
        return AutonomyMode(raw)

    @property
    def delivery_channel(self) -> str:
        return str(self.pipeline.get("notifications", {}).get("channel", "telegram"))

    def load_profile(self) -> CandidateProfile:
        data = load_yaml(self.profile_path)
        return CandidateProfile.model_validate(data)


def load_runtime_config(
    home: Path | str | None = None,
    config_dir: Path | str | None = None,
) -> RuntimeConfig:
    resolved_home = Path(home).expanduser().resolve() if home else resolve_home()
    resolved_cfg = (
        Path(config_dir).expanduser().resolve()
        if config_dir
        else resolve_config_dir(resolved_home)
    )

    pipeline = load_yaml(resolved_cfg / "pipeline.yaml")
    sources = load_yaml(resolved_cfg / "sources.yaml")
    rubric = load_yaml(resolved_cfg / "rubric.yaml")

    profile_path = resolved_cfg / "profile.yaml"
    if not profile_path.exists():
        profile_path = resolved_cfg / "profile.example.yaml"
    profile_raw = load_yaml(profile_path)

    state_dir = resolved_home / "state"
    artifacts_dir = resolved_home / "artifacts"
    reports_dir = resolved_home / "reports"
    logs_dir = resolved_home / "logs"
    backups_dir = resolved_home / "backups"

    return RuntimeConfig(
        home=resolved_home,
        config_dir=resolved_cfg,
        db_path=state_dir / "jobsearch.db",
        artifacts_dir=artifacts_dir,
        reports_dir=reports_dir,
        logs_dir=logs_dir,
        backups_dir=backups_dir,
        pipeline=pipeline,
        sources=sources,
        rubric=rubric,
        profile_path=profile_path,
        policy_version=_sha256_file_or_dict(pipeline),
        rubric_version=_sha256_file_or_dict(rubric),
        profile_version=_sha256_file_or_dict(profile_raw),
    )
