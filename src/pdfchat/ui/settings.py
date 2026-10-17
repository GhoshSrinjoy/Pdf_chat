"""Persistent UI settings, kept in an INI file in the user config folder."""

import os

from PySide6.QtCore import QSettings

from pdfchat.core.paths import config_dir

MAX_RECENT_FILES = 10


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
