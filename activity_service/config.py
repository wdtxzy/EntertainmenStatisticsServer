import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography.fernet import Fernet

DEFAULT_CONFIG_PATH = "config/local.toml"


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
    interval: int


def load_musicops() -> MusicOpsConfig | None:
    section = _read_config().get("musicops", {})
    if not isinstance(section, dict):
        raise ConfigurationError("Invalid MusicOps configuration")
    origin = os.environ.get("MUSICOPS_BASE_URL") or section.get("base_url")
    key = os.environ.get("MUSICOPS_ENCRYPTION_KEY") or section.get("encryption_key")
    interval = os.environ.get("MUSICOPS_SYNC_INTERVAL_SECONDS") or section.get(
        "sync_interval_seconds", 1800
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
        if type(interval) not in (int, str) or not 1 <= int(interval) <= 2**31 - 1:
            raise ValueError
        return MusicOpsConfig(origin.rstrip("/"), Fernet(key), int(interval))
    except (ValueError, TypeError):
        raise ConfigurationError("Invalid MusicOps configuration") from None
