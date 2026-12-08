import os
import tomllib
from pathlib import Path

DEFAULT_CONFIG_PATH = "config/local.toml"


class ConfigurationError(ValueError):
    pass


def load_ptgen_key() -> str:
    path = Path(os.environ.get("ACTIVITY_CONFIG_PATH") or DEFAULT_CONFIG_PATH)
    try:
        with path.open("rb") as config_file:
            config = tomllib.load(config_file)
    except FileNotFoundError:
        config = {}
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise ConfigurationError(
            "Unable to read the service TOML configuration"
        ) from None

    ptgen = config.get("ptgen", {})
    if not isinstance(ptgen, dict) or not isinstance(ptgen.get("key", ""), str):
        raise ConfigurationError(
            "The PTGen configuration must use a string at ptgen.key"
        )
    return ptgen.get("key", "").strip() or os.environ.get("PTGEN_TOKEN", "").strip()
