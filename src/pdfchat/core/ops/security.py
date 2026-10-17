"""Password protection: save an encrypted copy, or a copy with the security removed.

Both operations write a new file and leave the open document alone. Changing or removing the
security of a document that restricts what its readers may do needs its permissions (owner)
password, as in Acrobat.

Never save or serialize the open document with any encryption but ``PDF_ENCRYPT_KEEP``: MuPDF
then rewrites the document's own trailer, and its later saves come out unreadable. Work on a
copy instead (:func:`unlocked_copy`).
"""

import contextlib
import os
from collections.abc import Collection

import pymupdf

from pdfchat.core.engine.errors import EngineError, InvalidPassword, PasswordRequired

from . import OpContext, operation

PERMISSIONS = {
    "print": pymupdf.PDF_PERM_PRINT | pymupdf.PDF_PERM_PRINT_HQ,
    "copy": pymupdf.PDF_PERM_COPY,
    "modify": pymupdf.PDF_PERM_MODIFY,
    "annotate": pymupdf.PDF_PERM_ANNOTATE,
    "fill_forms": pymupdf.PDF_PERM_FORM,
    "assemble": pymupdf.PDF_PERM_ASSEMBLE,
}
"""What a protected copy may allow, by name. Screen readers are always allowed."""

OWNER_ACCESS = 4
"""Bit in Document.authenticate()'s result meaning the owner password matched."""


@operation("protect.save_encrypted")
def save_encrypted(
    ctx: OpContext,
    path: str,
    user_password: str = "",
    owner_password: str = "",
    permissions: Collection[str] | None = None,
    current_password: str | None = None,
) -> str:
    """Save an AES-256 encrypted copy and return its path.

    ``user_password`` is needed to open the copy ("" opens freely); ``permissions`` names what
    readers may do (see :data:`PERMISSIONS`; None allows everything) and anything withheld needs
    an ``owner_password`` to lift. ``current_password`` unlocks an already encrypted document
    (see :func:`unlocked_copy`).
    """
    allowed = (
        set(PERMISSIONS) if permissions is None else {p.replace("-", "_") for p in permissions}
    )
    if unknown := allowed - set(PERMISSIONS):
        raise EngineError(f"Unknown permissions: {', '.join(sorted(unknown))}")
    restricted = allowed != set(PERMISSIONS)
    if not user_password and not restricted:
        raise EngineError("Set a password to open the document, or restrict what readers can do")
    if restricted and not owner_password:
        raise EngineError("Restricting printing, copying or editing needs a permissions password")
    if restricted and owner_password == user_password:
        raise EngineError("The permissions password must differ from the password to open")
    bits = pymupdf.PDF_PERM_ACCESSIBILITY
    for name in allowed:
        bits |= PERMISSIONS[name]
    target = check_target(ctx, path)
    copy = unlocked_copy(ctx, current_password)
    try:
        write_copy(
            copy,
            target,
            garbage=3,
            deflate=True,
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            user_pw=user_password,
            owner_pw=owner_password or user_password,
            permissions=bits,
        )
    finally:
        copy.close()
    return target


@operation("protect.save_decrypted")
def save_decrypted(ctx: OpContext, path: str, password: str | None = None) -> str:
    """Save a copy without passwords or restrictions and return its path. ``password`` unlocks
    the document (see :func:`unlocked_copy`)."""
    if not is_encrypted(ctx.doc):
        raise EngineError("This document isn't protected")
    target = check_target(ctx, path)
    copy = unlocked_copy(ctx, password)
    try:
        write_copy(copy, target, garbage=3, deflate=True, encryption=pymupdf.PDF_ENCRYPT_NONE)
    finally:
        copy.close()
    return target


def is_encrypted(doc: pymupdf.Document) -> bool:
    # Never ask doc.needs_pass of an unlocked document: it retries the empty password, which
    # resets the decryption key and garbles everything read afterwards.
    return bool((doc.metadata or {}).get("encryption"))


def has_full_access(doc: pymupdf.Document) -> bool:
    """Whether every permission is granted (always true without encryption or as owner)."""
    granted = doc.permissions
    return all(granted & bits for bits in PERMISSIONS.values())


def unlocked_copy(ctx: OpContext, password: str | None) -> pymupdf.Document:
    """An in-memory copy of the document that may be saved with other security, or none.

    The copy is made with the document's own encryption, so it has to be unlocked again: with
    the permissions password when the document restricts its readers, else with the password
    that opens it (none when it opens freely). Raises PasswordRequired or InvalidPassword.
    """
    data = ctx.doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_KEEP, no_new_id=True)
    copy = pymupdf.open(stream=data, filetype="pdf")
    try:
        restricted = is_encrypted(ctx.doc) and not has_full_access(ctx.doc)
        if copy.needs_pass or restricted:  # a copy that isn't unlocked yet may be asked
            if not password:
                raise PasswordRequired(
                    "Enter the document's permissions password"
                    if restricted
                    else "Enter the password that opens this document"
                )
            rights = copy.authenticate(password)
            if not rights or (restricted and not rights & OWNER_ACCESS):
                raise InvalidPassword(
                    "Wrong permissions password" if restricted else "Wrong password"
                )
    except BaseException:
        copy.close()
        raise
    return copy


def check_target(ctx: OpContext, path: str) -> str:
    """The absolute output path, refusing the open document's own file."""
    target = os.path.abspath(path)
    if ctx.doc.name and os.path.normcase(target) == os.path.normcase(os.path.abspath(ctx.doc.name)):
        raise EngineError("Choose another file name: this document is open")
    return target


def write_copy(doc: pymupdf.Document, path: str, **options: object) -> int:
    """Save ``doc`` to ``path`` atomically (never leaving half a file); returns the size."""
    temporary = path + ".pdfchat-saving"
    try:
        doc.save(temporary, **options)
        os.replace(temporary, path)
    except (RuntimeError, OSError, ValueError) as exc:
        with contextlib.suppress(OSError):
            os.remove(temporary)
        raise EngineError(f"Could not save {os.path.basename(path)}: {exc}") from None
    return os.path.getsize(path)
