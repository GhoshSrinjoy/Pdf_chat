"""Per-user folders for configuration, data, caches and logs.

Each one can be redirected with an environment variable, which tests and portable installs use.
"""

import os
from pathlib import Path

from platformdirs import PlatformDirs

from pdfchat import APP_ID

_dirs = PlatformDirs(APP_ID, appauthor=False)


def _resolve(variable: str, default: Path) -> Path:
    value = os.environ.get(variable)
    return Path(value) if value else default


def config_dir() -> Path:
    return _resolve("PDFCHAT_CONFIG_DIR", _dirs.user_config_path)


def data_dir() -> Path:
    return _resolve("PDFCHAT_DATA_DIR", _dirs.user_data_path)


def cache_dir() -> Path:
    return _resolve("PDFCHAT_CACHE_DIR", _dirs.user_cache_path)


def log_dir() -> Path:
    return _resolve("PDFCHAT_LOG_DIR", _dirs.user_log_path)
