"""Settings from the environment. Errors name the setting, never its value."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "")
    if not value.strip():
        raise ValueError(f"{name} must be set")
    return value


def _flag(env: Mapping[str, str], name: str) -> bool:
    value = env.get(name, "").strip().lower()
    if value not in ("", "false", "true"):
        raise ValueError(f"{name} must be true or false")
    return value == "true"


@dataclass(frozen=True)
class Settings:
    user: str
    password: str = field(repr=False)
    session_secret: str = field(repr=False)
    database_url: str = field(repr=False)  # holds a password
    # Host names a request may be addressed to, against DNS rebinding.
    allowed_hosts: tuple[str, ...]
    # Marks the cookies Secure. Only for HTTPS: a browser would not send them over HTTP.
    cookie_secure: bool

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        hosts = env.get("APPROVAL_ALLOWED_HOSTS") or "127.0.0.1,localhost"
        return cls(
            user=_required(env, "APPROVAL_USER"),
            password=_required(env, "APPROVAL_PASSWORD"),
            session_secret=_required(env, "APPROVAL_SESSION_SECRET"),
            database_url=_required(env, "DATABASE_URL"),
            allowed_hosts=tuple(h.strip() for h in hosts.split(",") if h.strip()),
            cookie_secure=_flag(env, "APPROVAL_COOKIE_SECURE"),
        )
