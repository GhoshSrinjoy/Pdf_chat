"""Crash recovery: copies of documents with unsaved changes, offered again after a crash.

Each running window holds a lock file. Copies whose window no longer holds its lock were
left behind by a crash; copies of a window that is still running are left alone.
"""

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QLockFile

from pdfchat.core.paths import data_dir


@dataclass(frozen=True)
class RecoveredCopy:
    path: Path
    """The recovered PDF."""
    original: str
    """The file the changes were made to."""
    saved: float
    """When the copy was written (seconds since the epoch)."""


class Recovery:
    def __init__(self, folder: Path | None = None) -> None:
        self.folder = folder if folder is not None else data_dir() / "recovery"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.owner = str(os.getpid())
        self._lock = QLockFile(str(self.folder / f"{self.owner}.lock"))
        self._lock.tryLock(0)
        for path in self.folder.glob("*.lock"):  # locks of windows that are gone, copies or not
            owner = path.stem
            if owner != self.owner and not any(self.folder.glob(f"{owner}-*.json")):
                self._crashed(owner)  # taking over a stale lock and releasing it deletes it

    def copy_path(self, doc_id: int) -> Path:
        return self.folder / f"{self.owner}-{doc_id}.pdf"

    def saved(self, doc_id: int, original: str) -> None:
        """Note that the recovery copy of ``doc_id`` (changes to ``original``) was written."""
        record = {"original": original, "saved": time.time()}
        self.copy_path(doc_id).with_suffix(".json").write_text(json.dumps(record), "utf-8")

    def discard(self, doc_id: int) -> None:
        """The document was saved or closed: its recovery copy isn't needed any more."""
        for path in (self.copy_path(doc_id), self.copy_path(doc_id).with_suffix(".json")):
            path.unlink(missing_ok=True)

    def discard_all(self) -> None:
        for path in self.folder.glob(f"{self.owner}-*"):
            path.unlink(missing_ok=True)

    def close(self) -> None:
        """A normal exit: drop this window's copies and its lock."""
        self.discard_all()
        self._lock.unlock()

    def left_behind(self) -> list[RecoveredCopy]:
        """Copies written by windows that have crashed, newest first."""
        copies = []
        for record_path in self.folder.glob("*-*.json"):
            owner = record_path.name.split("-", 1)[0]
            if owner == self.owner or not self._crashed(owner):
                continue
            copy = record_path.with_suffix(".pdf")
            try:
                record = json.loads(record_path.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            if copy.is_file() and isinstance(record, dict):
                saved = record.get("saved")
                when = float(saved) if isinstance(saved, int | float) else copy.stat().st_mtime
                copies.append(RecoveredCopy(copy, str(record.get("original", "")), when))
        return sorted(copies, key=lambda copy: copy.saved, reverse=True)

    def keep(self, copy: RecoveredCopy) -> Path:
        """Move a recovered copy where it is kept until the user deletes it, named after the
        original, e.g. "report (recovered).pdf"; returns its new path."""
        folder = self.folder.parent / "recovered"
        folder.mkdir(parents=True, exist_ok=True)
        stem = Path(copy.original).stem or "document"
        target = folder / f"{stem} (recovered).pdf"
        number = 2
        while target.exists():
            target = folder / f"{stem} (recovered {number}).pdf"
            number += 1
        copy.path.replace(target)
        copy.path.with_suffix(".json").unlink(missing_ok=True)
        return target

    def forget(self, copy: RecoveredCopy) -> None:
        copy.path.unlink(missing_ok=True)
        copy.path.with_suffix(".json").unlink(missing_ok=True)

    def _crashed(self, owner: str) -> bool:
        lock = QLockFile(str(self.folder / f"{owner}.lock"))
        if lock.tryLock(0):  # its window is gone (a stale lock is taken over)
            lock.unlock()
            return True
        return False
