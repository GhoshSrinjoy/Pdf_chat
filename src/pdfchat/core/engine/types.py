"""Plain data types shared by the engine, the worker process and the UI.

Everything here must stay picklable, because these objects cross the process boundary.
Coordinates are PDF points (1/72 inch) on the page as displayed, i.e. after its rotation.
"""

from dataclasses import dataclass
from datetime import datetime

Rect = tuple[float, float, float, float]
"""``(x0, y0, x1, y1)`` with the origin at the top-left corner of the displayed page."""


@dataclass(frozen=True, slots=True)
class PageInfo:
    index: int
    width: float
    height: float
    rotation: int
    label: str = ""
    """The page's own label, such as "iv" or "A-3", when the document defines labels."""
    xref: int = 0
    """The page's object number: it moves with the page, so reordering pages of the same
    size still changes the page list."""


@dataclass(frozen=True, slots=True)
class DocumentInfo:
    doc_id: int
    path: str
    pages: tuple[PageInfo, ...]
    metadata: dict[str, str]
    password_protected: bool
    repaired: bool

    @property
    def page_count(self) -> int:
        return len(self.pages)


@dataclass(frozen=True, slots=True)
class OutlineItem:
    level: int
    title: str
    page: int | None
    """Zero-based target page, or ``None`` when the bookmark points outside the document."""


@dataclass(frozen=True, slots=True)
class RenderedImage:
    """An opaque 8-bit RGB raster whose rows start ``stride`` bytes apart."""

    width: int
    height: int
    stride: int
    data: bytes


@dataclass(frozen=True, slots=True)
class Word:
    rect: Rect
    text: str
    block: int
    line: int
    number: int
    """Position of the word within its line."""


@dataclass(frozen=True, slots=True)
class Link:
    rect: Rect
    kind: str
    """``"page"`` (inside the document), ``"uri"`` (web or mail), or ``"blocked"``: links that
    launch programs or open other files, which the app never follows."""
    page: int | None = None
    point: tuple[float, float] | None = None
    uri: str | None = None


@dataclass(frozen=True, slots=True)
class Annotation:
    page: int
    xref: int
    kind: str
    """The PDF subtype: Highlight, Underline, StrikeOut, Squiggly, Text (a note), FreeText,
    Ink, Square, Circle, Line, Stamp, Redact…"""
    rect: Rect
    color: tuple[float, ...] | None
    contents: str
    author: str
    modified: str


@dataclass(frozen=True, slots=True)
class FormField:
    page: int
    xref: int
    name: str
    kind: str
    """``text``, ``checkbox``, ``radio``, ``combobox``, ``listbox``, ``signature`` or ``button``."""
    rect: Rect
    value: str
    choices: tuple[str, ...]
    on_value: str
    """The value that means "checked" for checkboxes and radio buttons."""
    read_only: bool
    multiline: bool


@dataclass(frozen=True, slots=True)
class SearchHit:
    page: int
    rects: tuple[Rect, ...]
    context: str


@dataclass(frozen=True, slots=True)
class ImageInfo:
    page: int
    xref: int
    rect: Rect
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class Table:
    page: int
    rect: Rect
    rows: tuple[tuple[str, ...], ...]


@dataclass(frozen=True, slots=True)
class EditState:
    dirty: bool
    undo_label: str | None
    redo_label: str | None

    @property
    def can_undo(self) -> bool:
        return self.undo_label is not None

    @property
    def can_redo(self) -> bool:
        return self.redo_label is not None


@dataclass(frozen=True, slots=True)
class EditResult:
    """What a document change returns: its value plus the document's new pages and state."""

    value: object
    pages: tuple[PageInfo, ...]
    state: EditState


@dataclass(frozen=True, slots=True)
class TextBlock:
    """A paragraph of page text with the look of its first line, for editing in place."""

    page: int
    rect: Rect
    text: str
    font_size: float
    font: str
    color: tuple[float, float, float]
    bold: bool
    italic: bool


@dataclass(frozen=True, slots=True)
class Attachment:
    """A file embedded in the document, or attached to a comment on a page."""

    name: str
    """The key in the document's EmbeddedFiles tree; for an annotation, its file name."""
    filename: str
    size: int | None
    """Uncompressed size in bytes, when the PDF records it."""
    description: str
    page: int | None = None
    """For a file attachment annotation, its page; ``None`` for a document attachment."""
    xref: int = 0
    """The file attachment annotation's xref (0 for a document attachment)."""
    modified: str = ""
    """PDF date string, or ""."""


@dataclass(frozen=True, slots=True)
class DigitalID:
    """The certificate in a digital ID file."""

    path: str
    name: str
    email: str
    organization: str
    issuer: str
    """Who vouches for the holder; for a self-signed ID, the holder."""
    valid_until: datetime
    self_signed: bool


@dataclass(frozen=True, slots=True)
class SignatureInfo:
    """A signature field and, once signed, what checking its signature found."""

    field: str
    page: int | None
    rect: Rect | None
    """Where the field shows, in displayed coordinates; None for an invisible signature."""
    signed: bool
    """False for an empty field waiting to be signed; the details below then stay empty."""
    signer: str = ""
    signing_time: datetime | None = None
    """The time stamp's time when there is one, otherwise the time the signer's computer gave."""
    timestamped: bool = False
    reason: str = ""
    location: str = ""
    intact: bool = False
    """The signed bytes are unchanged and the cryptographic signature checks out."""
    covers_whole_file: bool = False
    """Nothing was added after signing; False too while the document has unsaved changes."""
    changes: str = ""
    """What was added after signing: "" (nothing), "allowed" (form filling, more signatures or
    time stamps, which signing permits), "comments", "unsaved" (edits not saved yet) or
    "other"."""
    trust: str = ""
    """"trusted" (the certificate leads to a trusted root), "self-signed" (an ID its holder made
    themselves, so nobody vouches for who signed), "revoked", or "untrusted" (any other
    certificate that can't be traced to a trusted root)."""

    @property
    def changed_after_signing(self) -> bool:
        return self.signed and not self.covers_whole_file
