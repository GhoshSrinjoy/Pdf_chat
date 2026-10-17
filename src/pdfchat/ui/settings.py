"""Persistent UI settings, kept in an INI file in the user config folder."""

import json
import os

from PySide6.QtCore import QSettings

from pdfchat.core.paths import config_dir

MAX_RECENT_FILES = 10
MAX_POSITIONS = 200


def open_settings() -> QSettings:
    directory = config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    return QSettings(str(directory / "settings.ini"), QSettings.Format.IniFormat)


def recent_files(settings: QSettings) -> list[str]:
    value = settings.value("recentFiles", [])
    if isinstance(value, str):  # INI files store a one-item list as a plain string
        value = [value]
    return [item for item in value or [] if isinstance(item, str)]


def add_recent_file(settings: QSettings, path: str) -> list[str]:
    key = os.path.normcase(path)
    files = [path] + [f for f in recent_files(settings) if os.path.normcase(f) != key]
    files = files[:MAX_RECENT_FILES]
    settings.setValue("recentFiles", files)
    return files


def clear_recent_files(settings: QSettings) -> None:
    settings.remove("recentFiles")


def last_position(settings: QSettings, path: str) -> dict | None:
    """Where a document was left: page, zoom, fit, layout and scrolling, or ``None``."""
    entry = _positions(settings).get(os.path.normcase(path))
    return entry if isinstance(entry, dict) else None


def remember_position(settings: QSettings, path: str, position: dict) -> None:
    positions = _positions(settings)
    key = os.path.normcase(path)
    positions.pop(key, None)
    positions[key] = position
    settings.setValue(
        "documentPositions", json.dumps(dict(list(positions.items())[-MAX_POSITIONS:]))
    )


def _positions(settings: QSettings) -> dict:
    try:
        positions = json.loads(str(settings.value("documentPositions", "{}")))
    except ValueError:
        return {}
    return positions if isinstance(positions, dict) else {}


def save_session(settings: QSettings, paths: list[str], current: str | None) -> None:
    """Remember the open documents, to reopen them next time."""
    settings.setValue("session/files", paths)
    settings.setValue("session/current", current or "")


def session_files(settings: QSettings) -> tuple[list[str], str]:
    """The documents open when the app last quit, and the one that was in front."""
    value = settings.value("session/files", [])
    if isinstance(value, str):
        value = [value]
    files = [item for item in value or [] if isinstance(item, str)]
    return files, str(settings.value("session/current", ""))
