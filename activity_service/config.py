import logging
import os
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date, time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography.fernet import Fernet

DEFAULT_CONFIG_PATH = "config/local.toml"
DEFAULT_SYNC_TIMES = (time(6), time(12), time(18))
log = logging.getLogger("uvicorn.error.activity")


class ConfigurationError(ValueError):
    pass


def _read_config() -> dict[str, Any]:
    path = Path(os.environ.get("ACTIVITY_CONFIG_PATH") or DEFAULT_CONFIG_PATH)
    try:
        with path.open("rb") as config_file:
            return tomllib.load(config_file)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise ConfigurationError(
            "Unable to read the service TOML configuration"
        ) from None


def load_ptgen_key() -> str:
    ptgen = _read_config().get("ptgen", {})
    if not isinstance(ptgen, dict) or not isinstance(ptgen.get("key", ""), str):
        raise ConfigurationError(
            "The PTGen configuration must use a string at ptgen.key"
        )
    return ptgen.get("key", "").strip() or os.environ.get("PTGEN_TOKEN", "").strip()


@dataclass(frozen=True)
class MusicOpsConfig:
    origin: str = field(repr=False)
    cipher: Fernet = field(repr=False)
    sync_times: tuple[time, ...] = DEFAULT_SYNC_TIMES
    incremental: bool = False
    artwork: bool = False


def music_cutoff() -> str:
    raw = os.getenv("ACTIVITY_MUSIC_MANUAL_CUTOFF_DATE", "")
    if raw:
        try:
            if date.fromisoformat(raw).isoformat() == raw:
                return raw
        except ValueError:
            pass
        raise ConfigurationError(
            "Expected ACTIVITY_MUSIC_MANUAL_CUTOFF_DATE=YYYY-MM-DD"
        )
    return ""


def _sync_times(value: object) -> tuple[time, ...]:
    parts = value.split(",") if isinstance(value, str) else []
    if (
        parts
        and len(set(parts)) == len(parts)
        and all(
            re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", part) for part in parts
        )
    ):
        return tuple(time.fromisoformat(part) for part in sorted(parts))
    log.warning("Invalid MUSICOPS_SYNC_TIMES; using 06:00,12:00,18:00")
    return DEFAULT_SYNC_TIMES


def load_musicops() -> MusicOpsConfig | None:
    section = _read_config().get("musicops", {})
    if not isinstance(section, dict):
        raise ConfigurationError("Invalid MusicOps configuration")
    origin = os.environ.get("MUSICOPS_BASE_URL") or section.get("base_url")
    key = os.environ.get("MUSICOPS_ENCRYPTION_KEY") or section.get("encryption_key")
    times = os.environ.get(
        "MUSICOPS_SYNC_TIMES", section.get("sync_times", "06:00,12:00,18:00")
    )
    if not origin or not key:
        return None
    try:
        if not isinstance(origin, str) or not isinstance(key, str):
            raise TypeError
        parts = urlsplit(origin)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.path not in ("", "/")
            or parts.port == 0
            or any(c in origin for c in "?#\\")
            or not origin.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in origin)
        ):
            raise ValueError
        return MusicOpsConfig(
            origin.rstrip("/"),
            Fernet(key),
            _sync_times(times),
            os.getenv("ACTIVITY_MUSICOPS_INCREMENTAL") == "1",
            os.getenv("ACTIVITY_MUSICOPS_ARTWORK") == "1",
        )
    except (ValueError, TypeError):
        raise ConfigurationError("Invalid MusicOps configuration") from None
