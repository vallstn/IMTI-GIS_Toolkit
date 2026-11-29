"""Single source of truth for the version string shown in the Processing provider / About box."""

import configparser
import os


def _read_version() -> str:
    cfg = configparser.ConfigParser(interpolation=None)
    meta = os.path.join(os.path.dirname(os.path.dirname(__file__)), "metadata.txt")
    try:
        cfg.read(meta, encoding="utf-8")
        return cfg["general"]["version"].strip()
    except (OSError, KeyError, configparser.Error):
        return "unknown"


PLUGIN_VERSION = _read_version()
