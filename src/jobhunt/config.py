"""Settings read from environment variables (or a local .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # repo root, so paths work no matter which folder launches the server

try:  # .env is optional; in AWS the values come from Lambda settings / SSM Parameter Store
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:  # pragma: no cover
    pass


def _load_ssm_parameters() -> None:
    """On AWS, read secrets from SSM Parameter Store (SecureString, free to store) under SSM_PARAMETER_PATH,
    e.g. /job-hunt-mcp/ANTHROPIC_API_KEY. Values never go into code, images or environment config."""
    path = os.getenv("SSM_PARAMETER_PATH")
    if not path:
        return
    import boto3

    ssm = boto3.client("ssm")
    kwargs = {"Path": path, "WithDecryption": True, "Recursive": False}
    while True:
        resp = ssm.get_parameters_by_path(**kwargs)
        for p in resp.get("Parameters", []):
            os.environ.setdefault(p["Name"].rsplit("/", 1)[-1], p["Value"])
        if not resp.get("NextToken"):
            break
        kwargs["NextToken"] = resp["NextToken"]


_load_ssm_parameters()


def _path(name: str, default: str) -> Path:
    p = Path(os.getenv(name, default))
    return p if p.is_absolute() else ROOT / p


def _csv(name: str, default: str) -> list[str]:
    return [h.strip() for h in os.getenv(name, default).split(",") if h.strip()]


@dataclass(frozen=True)
class Settings:
    anthropic_api_key: str | None = field(default_factory=lambda: os.getenv("ANTHROPIC_API_KEY"))
    claude_model: str = field(default_factory=lambda: os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5"))
    mcp_api_key: str | None = field(default_factory=lambda: os.getenv("MCP_API_KEY"))
    allowed_hosts: list[str] = field(default_factory=lambda: _csv("ALLOWED_HOSTS", "localhost,127.0.0.1"))
    profile_text: str | None = field(default_factory=lambda: os.getenv("PROFILE_TEXT"))
    profile_path: Path = field(default_factory=lambda: _path("PROFILE_PATH", "data/profile.md"))
    db_path: Path = field(default_factory=lambda: _path("DB_PATH", "data/jobhunt.db"))
    default_boards: list[str] = field(default_factory=lambda: _csv("SEARCH_BOARDS", ""))
    store_backend: str = field(default_factory=lambda: os.getenv("STORE_BACKEND", "sqlite").lower())
    dynamodb_table: str = field(default_factory=lambda: os.getenv("DYNAMODB_TABLE", ""))
    port: int = field(default_factory=lambda: int(os.getenv("PORT", "8000")))
    max_job_age_days: int = field(default_factory=lambda: int(os.getenv("MAX_JOB_AGE_DAYS", "14")))  # 0 = off


settings = Settings()
