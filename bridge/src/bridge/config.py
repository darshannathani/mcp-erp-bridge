"""Settings from the environment and limits from limits.toml."""

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Limits:
    max_days_ahead: int
    max_quantity_change_percent: int
    reason_min_length: int
    reason_max_length: int
    approval_expiry_minutes: int
    erp_timeout_seconds: int
    erp_logoff_timeout_seconds: int
    audit_timeout_seconds: int
    store_statement_timeout_seconds: int
    store_timeout_seconds: int
    lock_retry_interval_seconds: int
    lock_retry_total_seconds: int
    checking_window_minutes: int
    check_interval_seconds: int
    max_resends: int
    worker_poll_interval_seconds: int
    expiry_interval_seconds: int
    shutdown_grace_seconds: int
    tool_calls_per_minute: int


def load_limits(env: Mapping[str, str] = os.environ) -> Limits:
    with open(Path(__file__).with_name("limits.toml"), "rb") as file:
        limits = Limits(**tomllib.load(file))
    override = env.get("TOOL_CALLS_PER_MINUTE")
    if not override:
        return limits
    calls = int(override)
    if calls < 1:
        raise ValueError("TOOL_CALLS_PER_MINUTE must be at least 1")
    return replace(limits, tool_calls_per_minute=calls)


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ValueError(f"{name} must be set")
    return value


def _parse_agent_tokens(value: str) -> dict[str, str]:
    """Parse "name:token,name:token". Errors never quote the value."""
    tokens: dict[str, str] = {}
    for entry in value.split(","):
        name, _, token = (part.strip() for part in entry.partition(":"))
        if not name or not token:
            raise ValueError("AGENT_TOKENS must be a list of name:token, separated by commas")
        if name in tokens or token in tokens.values():
            raise ValueError("AGENT_TOKENS must not repeat a name or a token")
        tokens[name] = token
    return tokens


@dataclass(frozen=True)
class Settings:
    agent_tokens: dict[str, str] = field(repr=False)  # agent name to token
    allowed_origins: frozenset[str]
    erp_read_url: str
    erp_change_url: str
    erp_user: str = field(repr=False)
    erp_password: str = field(repr=False)
    database_url: str = field(repr=False)  # holds a password
    timezone: ZoneInfo
    limits: Limits

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        origins = env.get("ALLOWED_ORIGINS", "").split(",")
        return cls(
            agent_tokens=_parse_agent_tokens(env.get("AGENT_TOKENS", "")),
            allowed_origins=frozenset(o.strip() for o in origins if o.strip()),
            erp_read_url=_required(env, "ERP_READ_URL"),
            erp_change_url=_required(env, "ERP_CHANGE_URL"),
            erp_user=_required(env, "ERP_USER"),
            erp_password=_required(env, "ERP_PASSWORD"),
            database_url=_required(env, "DATABASE_URL"),
            timezone=ZoneInfo(env.get("TIMEZONE") or "UTC"),
            limits=load_limits(env),
        )
