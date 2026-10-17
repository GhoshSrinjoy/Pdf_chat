"""The Preferences window: appearance, how documents open, and the name on comments."""

import getpass
from collections.abc import Callable

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

THEMES = (("system", "Match the system"), ("light", "Light"), ("dark", "Dark"))
LAYOUTS = (("single", "Single page"), ("two", "Two pages"), ("cover", "Two pages with cover"))
FITS = (("width", "Fit width"), ("page", "Fit page"), ("actual", "Actual size"))
COLORS = (("normal", "Original"), ("night", "Night"), ("sepia", "Sepia"))


def preference(settings: QSettings, key: str) -> object:
    """A preference's value, or its default."""
    defaults: dict[str, object] = {
        "appearance/theme": "system",
        "session/restore": True,
        "session/positions": True,
        "view/layout": "single",
        "view/fit": "width",
        "view/continuous": True,
        "view/pageColors": "normal",
        "comments/author": _user_name(),
    }
    value = settings.value(key, defaults[key])
    if isinstance(defaults[key], bool):  # INI files keep booleans as text
        return value if isinstance(value, bool) else str(value).lower() == "true"
    return str(value)


def _user_name() -> str:
    try:
        return getpass.getuser()
    except Exception:  # no login name in this environment
        return ""


class PreferencesDialog(QDialog):
    """Edits the preferences in ``settings``; ``open_ai_settings`` and ``open_addons`` show
    the AI setup and the optional extras."""

    def __init__(
        self,
        settings: QSettings,
        parent: QWidget | None = None,
        open_ai_settings: Callable[[], None] | None = None,
        open_addons: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent, windowTitle="Preferences")
        self.settings = settings
        self.theme = _choice(THEMES, preference(settings, "appearance/theme"))
        self.restore = QCheckBox(
            "Reopen the documents that were open last time",
            checked=preference(settings, "session/restore"),
        )
        self.positions = QCheckBox(
            "Open documents where I left off", checked=preference(settings, "session/positions")
        )
        self.layout_choice = _choice(LAYOUTS, preference(settings, "view/layout"))
        self.fit = _choice(FITS, preference(settings, "view/fit"))
        self.continuous = QCheckBox(
            "Scroll continuously", checked=preference(settings, "view/continuous")
        )
        self.colors = _choice(COLORS, preference(settings, "view/pageColors"))
        self.author = QLineEdit(str(preference(settings, "comments/author")))
        self.author.setPlaceholderText("Shown on your comments")

        form = QFormLayout()
        form.addRow(_heading("General"))
        form.addRow("Appearance", self.theme)
        form.addRow("", self.restore)
        form.addRow("", self.positions)
        form.addRow(_heading("New documents"))
        form.addRow("Page layout", self.layout_choice)
        form.addRow("Zoom", self.fit)
        form.addRow("", self.continuous)
        form.addRow("Page colors", self.colors)
        form.addRow(_heading("Comments"))
        form.addRow("Author", self.author)
        if open_ai_settings is not None:
            ai = QPushButton("AI Models and Keys…")
            ai.clicked.connect(open_ai_settings)
            form.addRow(_heading("AI"))
            form.addRow("", ai)
        if open_addons is not None:
            addons = QPushButton("Add-ons…")
            addons.setToolTip("Optional extras, such as the text recognition engine")
            addons.clicked.connect(open_addons)
            form.addRow(_heading("Add-ons"))
            form.addRow("", addons)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def accept(self) -> None:
        values = {
            "appearance/theme": self.theme.currentData(),
            "session/restore": self.restore.isChecked(),
            "session/positions": self.positions.isChecked(),
            "view/layout": self.layout_choice.currentData(),
            "view/fit": self.fit.currentData(),
            "view/continuous": self.continuous.isChecked(),
            "view/pageColors": self.colors.currentData(),
            "comments/author": self.author.text().strip(),
        }
        for key, value in values.items():
            self.settings.setValue(key, value)
        super().accept()


def _choice(options: tuple[tuple[str, str], ...], current: object) -> QComboBox:
    box = QComboBox()
    for key, title in options:
        box.addItem(title, key)
    box.setCurrentIndex(max(0, box.findData(current)))
    return box


def _heading(text: str) -> QLabel:
    label = QLabel(text)
    label.setStyleSheet("font-weight: 600; padding-top: 8px;")
    return label
