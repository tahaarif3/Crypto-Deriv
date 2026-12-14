"""Startup configuration and immutable, validated strategy settings."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

LIVE_SETTINGS = ("max_risk_usd", "alerts_enabled")


def _parse(name: str, value: object, default: object) -> Decimal | bool:
    raw = str(value).strip()
    if isinstance(default, bool):
        if raw.lower() in {"true", "1", "yes", "on"}:
            return True
        if raw.lower() in {"false", "0", "no", "off"}:
            return False
        raise ValueError(f"{name} must be true or false")
    try:
        number = Decimal(raw)
    except InvalidOperation:
        raise ValueError(f"{name} must be a decimal number") from None
    if not number.is_finite():
        raise ValueError(f"{name} must be finite")
    return number


@dataclass(frozen=True, slots=True)
class Strategy:
    max_risk_usd: Decimal = Decimal("2.50")
    alerts_enabled: bool = True

    def __post_init__(self) -> None:
        cap = self.max_risk_usd
        if not 2 <= cap <= 5 or cap * 100 != int(cap * 100):
            raise ValueError("Use whole cents from $2.00 through $5.00 for max_risk_usd.")

    def with_updates(self, overrides: Mapping[str, object]) -> Strategy:
        unknown = set(overrides).difference(LIVE_SETTINGS)
        if unknown:
            raise ValueError(f"Unknown live setting: {', '.join(sorted(unknown))}")
        return replace(self, **{
            key: _parse(key, value, getattr(self, key)) for key, value in overrides.items()
        })

    def as_strings(self) -> dict[str, str]:
        return {name: str(getattr(self, name)).lower() for name in LIVE_SETTINGS}

    def with_saved_settings(self, values: Mapping[str, object]) -> Strategy:
        # Retain an existing pause. Old signal parameters and sizing do not apply.
        current = {"alerts_enabled": values["alerts_enabled"]} if "alerts_enabled" in values else {}
        current.update({key: values[f"scalp_{key}"] for key in LIVE_SETTINGS if f"scalp_{key}" in values})
        return self.with_updates(current)


@dataclass(frozen=True, slots=True)
class Config:
    token: str = field(repr=False)
    channel_id: int | None
    user_id: int
    kalshi_base_url: str
    gold: bool
    database_path: str
    strategy: Strategy
    guild_id: int | None = None
    ml_collection_enabled: bool = True


def _discord_id(name: str) -> int:
    value = os.getenv(name, "").strip()
    if not (value.isascii() and value.isdigit() and len(value) <= 20 and 0 < int(value) < 2**64):
        raise ValueError(f"Set {name} to the numeric ID copied from Discord")
    return int(value)


def _optional_id(name: str) -> int | None:
    return _discord_id(name) if os.getenv(name, "").strip() else None


def _default_database() -> Path:
    if os.name == "nt":
        directory = Path(os.getenv("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        directory = Path(os.getenv("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    return directory / "crypto-scanner" / "scanner.sqlite3"


def collection_config(env_file: str | Path = ".env") -> tuple[str, str]:
    """Public feeds and SQLite are usable without a Discord login."""
    load_dotenv(dotenv_path=env_file, override=False)
    base_url = os.getenv("KALSHI_BASE_URL", "https://external-api.kalshi.com/trade-api/v2").strip().rstrip("/")
    url = urlsplit(base_url)
    if url.scheme not in {"https", "http"} or not url.hostname or url.query or url.fragment or url.username:
        raise ValueError("KALSHI_BASE_URL must be an HTTP(S) base URL with an optional path")
    database_path = os.getenv("DATABASE_PATH")
    if database_path is None:
        try:
            database_path = str(_default_database())
        except RuntimeError:
            raise ValueError("Set DATABASE_PATH when the system user has no home directory") from None
    database_path = database_path.strip()
    if not database_path:
        raise ValueError("DATABASE_PATH must identify a SQLite database")
    return base_url, database_path


def load_config(env_file: str | Path = ".env") -> Config:
    """Process environment takes precedence over values in the local .env."""
    base_url, database_path = collection_config(env_file)
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("Set DISCORD_BOT_TOKEN in the environment or .env")
    settings = {
        item.name: _parse(item.name.upper(), os.environ[item.name.upper()], item.default)
        for item in fields(Strategy) if item.name.upper() in os.environ
    }
    channel_id = _optional_id("DISCORD_SCALP_CHANNEL_ID")
    guild_id = _optional_id("DISCORD_GUILD_ID")
    if channel_id is None and guild_id is None:
        raise ValueError("Set DISCORD_SCALP_CHANNEL_ID or DISCORD_GUILD_ID for #15min-scalp.")
    return Config(
        token=token,
        channel_id=channel_id,
        user_id=_discord_id("DISCORD_USER_ID"),
        kalshi_base_url=base_url,
        gold=bool(_parse("ROBINHOOD_GOLD_ENABLED", os.getenv("ROBINHOOD_GOLD_ENABLED", "false"), False)),
        database_path=database_path,
        strategy=Strategy(**settings),
        ml_collection_enabled=_parse("ML_COLLECTION_ENABLED", os.getenv("ML_COLLECTION_ENABLED", "true"), True),
        guild_id=guild_id,
    )
