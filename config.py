"""Startup configuration and immutable, validated strategy settings."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

LIVE_SETTINGS = (
    "min_divergence_cents", "max_risk_usd", "entry_min_cents",
    "entry_max_cents", "alerts_enabled", "expanded_buys",
)


def _parse(name: str, value: object, default: object) -> int | Decimal | bool:
    raw = str(value).strip()
    if isinstance(default, bool):
        if raw.lower() in {"true", "1", "yes", "on"}:
            return True
        if raw.lower() in {"false", "0", "no", "off"}:
            return False
        raise ValueError(f"{name} must be true or false")
    if isinstance(default, int):
        try:
            return int(raw)
        except ValueError:
            raise ValueError(f"{name} must be a whole number") from None
    try:
        number = Decimal(raw)
    except InvalidOperation:
        raise ValueError(f"{name} must be a decimal number") from None
    if not number.is_finite():
        raise ValueError(f"{name} must be finite")
    return number


@dataclass(frozen=True, slots=True)
class Strategy:
    min_divergence_cents: int = 12
    max_risk_usd: Decimal = Decimal("2.50")
    entry_min_cents: int = 42
    entry_max_cents: int = 52
    arm_min_cents: int = 24
    arm_max_cents: int = 33
    alerts_enabled: bool = True
    eth_overextended_pct: Decimal = Decimal("0.045")
    btc_overextended_pct: Decimal = Decimal("0.050")
    anchor_max_pct: Decimal = Decimal("0.025")
    macro_breakout_pct: Decimal = Decimal("0.035")
    min_eth_volume: int = 2500
    min_btc_volume: int = 25000
    max_spread_cents: int = 2
    anchor_min_cents: int = 42
    anchor_max_cents: int = 58
    min_remaining_seconds: int = 240
    max_remaining_seconds: int = 810
    expanded_buys: bool = False

    def __post_init__(self) -> None:
        if not 42 <= self.entry_min_cents <= self.entry_max_cents <= 52:
            raise ValueError("Near-ATM entry bounds must satisfy 42 ≤ minimum ≤ maximum ≤ 52 cents")
        if not 18 <= self.arm_min_cents <= self.arm_max_cents <= 40:
            raise ValueError("Arming bounds must satisfy 18 ≤ minimum ≤ maximum ≤ 40 cents")
        if not 0 < self.max_risk_usd <= Decimal("2.50"):
            raise ValueError("max_risk_usd must be positive and at most $2.50")
        if not 1 <= self.min_divergence_cents <= 99:
            raise ValueError("min_divergence_cents must be between 1 and 99")
        if not 0 <= self.anchor_max_pct < min(self.eth_overextended_pct, self.btc_overextended_pct):
            raise ValueError("Anchor tolerance must be nonnegative and below both stretch thresholds")
        if self.macro_breakout_pct <= 0:
            raise ValueError("Macro breakout threshold must be positive")
        if min(self.min_eth_volume, self.min_btc_volume) < 0:
            raise ValueError("Volume thresholds must be nonnegative")
        if not 1 <= self.max_spread_cents <= 2:
            raise ValueError("Maximum spread must be 1 or 2 cents")
        if not 1 <= self.anchor_min_cents <= self.anchor_max_cents <= 99:
            raise ValueError("Anchor quote bounds must satisfy 1 ≤ minimum ≤ maximum ≤ 99 cents")
        if not 240 <= self.min_remaining_seconds <= self.max_remaining_seconds <= 810:
            raise ValueError("Remaining-time bounds must satisfy 240 ≤ minimum ≤ maximum ≤ 810 seconds")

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
        """An upgraded journal can also contain a previously customized arming band."""
        arms = {k: _parse(k, v, getattr(self, k)) for k, v in values.items()
                if k in {"arm_min_cents", "arm_max_cents"}}
        return replace(self, **arms).with_updates({k: v for k, v in values.items() if k not in arms})


@dataclass(frozen=True, slots=True)
class Config:
    token: str = field(repr=False)
    channel_id: int
    user_id: int
    kalshi_base_url: str
    gold: bool
    database_path: str
    strategy: Strategy
    lotto_channel_id: int | None = None
    ml_collection_enabled: bool = True


def _discord_id(name: str) -> int:
    value = os.getenv(name, "").strip()
    if not (value.isascii() and value.isdigit() and len(value) <= 20 and 0 < int(value) < 2**64):
        raise ValueError(f"Set {name} to the numeric ID copied from Discord")
    return int(value)


def _optional_channel(name: str, *reserved: int | None) -> int | None:
    if not os.getenv(name, "").strip():
        return None
    try:
        channel_id = _discord_id(name)
    except ValueError as error:
        logging.getLogger(__name__).warning("Channel disabled. %s", error)
        return None
    if channel_id in reserved:
        logging.getLogger(__name__).warning("%s disabled. Use a separate Discord channel.", name)
        return None
    return channel_id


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
    # Earlier installations used the deep-OTM observation band as their entry band.
    # Recognize it without modifying the user's credential file.
    old_band = False
    for bound in ("min", "max"):
        key = f"entry_{bound}_cents"
        if key in settings and 18 <= settings[key] <= 34:
            old_price = settings.pop(key)
            settings.setdefault(f"arm_{bound}_cents", old_price)
            old_band = True
    if settings.get("max_spread_cents") == 3:
        settings["max_spread_cents"] = 2
    if old_band and settings.get("min_remaining_seconds") == 390:
        settings["min_remaining_seconds"] = 240
    if old_band and "min_remaining_seconds" in settings:
        settings["min_remaining_seconds"] = max(240, settings["min_remaining_seconds"])
    if old_band and "max_remaining_seconds" in settings:
        settings["max_remaining_seconds"] = min(810, settings["max_remaining_seconds"])
    fade_channel_id = _discord_id("DISCORD_ALERT_CHANNEL_ID")
    lotto_channel_id = _optional_channel("DISCORD_LOTTO_CHANNEL_ID", fade_channel_id)
    return Config(
        token=token,
        channel_id=fade_channel_id,
        user_id=_discord_id("DISCORD_USER_ID"),
        kalshi_base_url=base_url,
        gold=bool(_parse("ROBINHOOD_GOLD_ENABLED", os.getenv("ROBINHOOD_GOLD_ENABLED", "false"), False)),
        database_path=database_path,
        strategy=Strategy(**settings),
        ml_collection_enabled=_parse("ML_COLLECTION_ENABLED", os.getenv("ML_COLLECTION_ENABLED", "true"), True),
        lotto_channel_id=lotto_channel_id,
    )
