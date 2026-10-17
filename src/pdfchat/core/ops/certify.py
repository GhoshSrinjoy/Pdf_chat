"""Certificate signatures: digital IDs, signing with them, and checking the signatures in a PDF.

Signatures are PAdES baseline (B-B, or B-T with an RFC 3161 time stamp) and made with pyHanko.
pyHanko and the cryptography libraries are imported on first use: pyHanko takes a moment to
load, and most sessions never sign.
"""

import contextlib
import functools
import html
import io
import logging
import os
import re
import warnings
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pymupdf

from pdfchat import APP_NAME, __version__
from pdfchat.core.engine.errors import EngineError, InvalidPassword, PasswordRequired
from pdfchat.core.engine.types import DigitalID, Rect, SignatureInfo
from pdfchat.core.paths import data_dir

from . import OpContext, operation

if TYPE_CHECKING:
    from cryptography import x509
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    from pyhanko.sign.signers import SimpleSigner
    from pyhanko.sign.validation import EmbeddedPdfSignature
    from pyhanko.stamp import BaseStampStyle

log = logging.getLogger(__name__)

KEY_TYPES = ("rsa", "ecdsa")
"""Key types for new digital IDs: RSA 3072 and ECDSA P-256."""
MIN_PASSPHRASE = 6
MAX_YEARS = 20
MAX_NAME = 64
"""Longest name or organization a certificate holds (RFC 5280)."""
MIN_SIDE = 12.0
"""Smallest side of a visible signature, in points."""
TIMESTAMP_TIMEOUT = 20
TIME_FORMAT = "%Y-%m-%dT%H:%M:%S%z"
EXTENDED_USAGES = (
    "1.3.6.1.5.5.7.3.4",  # email protection
    "1.3.6.1.4.1.311.10.3.12",  # Microsoft document signing
    "1.2.840.113583.1.1.5",  # Adobe authentic documents trust
)
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_UNSAFE_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = re.compile(r"(CON|PRN|AUX|NUL|COM\d|LPT\d)(\..*)?", re.IGNORECASE)
TEXT_COLOR = "#1d1d1f"


@dataclass(frozen=True, slots=True)
class _Widget:
    name: str
    page: int
    rect: Rect | None
    rotation: int
    signed: bool


@operation("certify.create_id", needs_document=False)
def create_id(
    full_name: str,
    passphrase: str,
    *,
    email: str = "",
    organization: str = "",
    key_type: str = "rsa",
    years: int = 5,
) -> str:
    """Create a self-signed digital ID and return its file: a passphrase-protected .p12 in the
    user's certificates folder. ``key_type`` is "rsa" (RSA 3072) or "ecdsa" (ECDSA P-256)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    full_name, email, organization = full_name.strip(), email.strip(), organization.strip()
    if not full_name:
        raise EngineError("Enter the name to sign with")
    if len(full_name) > MAX_NAME or len(organization) > MAX_NAME:
        raise EngineError(f"Names and organizations can be at most {MAX_NAME} characters long")
    if email and not (email.isascii() and EMAIL.fullmatch(email)):
        raise EngineError(f"“{email}” isn't an email address")
    if len(passphrase) < MIN_PASSPHRASE:
        raise EngineError(f"Choose a passphrase of at least {MIN_PASSPHRASE} characters")
    if key_type not in KEY_TYPES:
        raise EngineError(f"Unknown key type {key_type!r}")
    if not 1 <= years <= MAX_YEARS:
        raise EngineError(f"A digital ID can be valid for 1 to {MAX_YEARS} years")

    if key_type == "rsa":
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    else:
        key = ec.generate_private_key(ec.SECP256R1())
    attributes = [x509.NameAttribute(NameOID.COMMON_NAME, full_name)]
    if organization:
        attributes.append(x509.NameAttribute(NameOID.ORGANIZATION_NAME, organization))
    if email:
        attributes.append(x509.NameAttribute(NameOID.EMAIL_ADDRESS, email))
    subject = x509.Name(attributes)
    now = datetime.now(UTC)
    usage = x509.KeyUsage(
        digital_signature=True,
        content_commitment=True,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=False,
        crl_sign=False,
        encipher_only=False,
        decipher_only=False,
    )
    purposes = [ExtendedKeyUsageOID.EMAIL_PROTECTION]
    purposes += [x509.ObjectIdentifier(oid) for oid in EXTENDED_USAGES[1:]]
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(_years_later(now, years))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(usage, critical=True)
        .add_extension(x509.ExtendedKeyUsage(purposes), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
    )
    if email:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.RFC822Name(email)]), critical=False
        )
    certificate = builder.sign(key, hashes.SHA256())
    data = pkcs12.serialize_key_and_certificates(
        full_name.encode(),
        key,
        certificate,
        None,
        serialization.BestAvailableEncryption(passphrase.encode()),
    )
    folder = data_dir() / "certificates"
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise EngineError(f"Can't create {folder}: {exc.strerror or exc}") from None
    path = folder / f"{_safe_stem(full_name)}.p12"
    copy = 1
    while path.exists():
        copy += 1
        path = folder / f"{_safe_stem(full_name)} ({copy}).p12"
    _write_file(str(path), data, mode=0o600)
    return str(path)


@operation("certify.id_info", needs_document=False)
def id_info(path: str, passphrase: str) -> DigitalID:
    """Unlock a digital ID file and describe its certificate. A wrong passphrase raises
    InvalidPassword; an ID that can't sign (expired, no private key…) raises EngineError."""
    _key, certificate, _chain = _open_id(path, passphrase)
    return _describe_id(path, certificate)


@operation("certify.sign")
def sign(
    ctx: OpContext,
    output: str,
    certificate: str,
    passphrase: str,
    *,
    field: str = "",
    page: int | None = None,
    rect: Rect | None = None,
    image: bytes | None = None,
    reason: str = "",
    location: str = "",
    contact: str = "",
    timestamp_url: str = "",
    document_password: str | None = None,
) -> str:
    """Sign the document as it is now into a new file at ``output``; returns its path.

    ``certificate`` is a .pfx/.p12 digital ID unlocked with ``passphrase``. The signature goes
    into the empty signature field named ``field``, or into a new field: visible at ``rect`` on
    ``page`` (displayed coordinates), or invisible without them. A visible signature shows
    ``image`` (PNG, optional) beside "Digitally signed by …", the date, and the reason and
    location when given. ``timestamp_url`` adds a time stamp from that RFC 3161 server.

    Earlier signatures stay valid: a document that is already signed is signed as saved, so it
    must not have unsaved changes. ``document_password`` unlocks a password-protected document;
    without it, or with a wrong one, this raises PasswordRequired or InvalidPassword.
    """
    from pyhanko.pdf_utils.misc import PdfError
    from pyhanko.sign import fields, signers
    from pyhanko.sign.general import SigningError
    from pyhanko.sign.signers.pdf_byterange import BuildProps
    from pyhanko.sign.timestamps import HTTPTimeStamper, TimestampRequestError

    target = os.path.abspath(output)
    if ctx.doc.name and _same_path(target, ctx.doc.name):
        raise EngineError("Choose another file name: this document is open")
    key, cert, chain = _open_id(certificate, passphrase)
    signer_name = _cryptography_name(cert.subject)
    if image is not None:
        _check_image(image)

    widgets = _signature_widgets(ctx)
    spec = None
    if field:
        widget = next((w for w in widgets if w.name == field), None)
        if widget is None:
            raise EngineError(f"There's no signature field named “{field}”")
        if widget.signed:
            raise EngineError(f"“{field}” is already signed")
        name, rotation = field, widget.rotation
    else:
        name, rotation = _new_field_name(ctx), 0
        if page is None and rect is None:
            spec = fields.SigFieldSpec(sig_field_name=name)
        elif page is None or rect is None:
            raise EngineError("A visible signature needs both a page and a rectangle")
        else:
            p = ctx.page(page)
            x0, y0, x1, y1 = rect
            if abs(x1 - x0) < MIN_SIDE or abs(y1 - y0) < MIN_SIDE:
                raise EngineError("Drag a larger area for the signature")
            rotation = p.rotation
            spec = fields.SigFieldSpec(sig_field_name=name, on_page=page, box=_pdf_box(p, rect))

    if _is_encrypted(ctx.doc) and not ctx.doc.permissions & (
        pymupdf.PDF_PERM_FORM | pymupdf.PDF_PERM_ANNOTATE
    ):
        raise EngineError("This document's security settings don't allow signing it")
    writer = _writer(_signing_input(ctx.doc, widgets, document_password), document_password)

    def draw(width: float, height: float, when: datetime) -> bytes:
        lines = _appearance_lines(signer_name, when, reason, location)
        return _appearance_pdf(width, height, rotation, lines, signer_name, image)

    meta = signers.PdfSignatureMetadata(
        field_name=name,
        reason=reason.strip() or None,
        location=location.strip() or None,
        contact_info=contact.strip() or None,
        subfilter=fields.SigSeedSubFilter.PADES,
        app_build_props=BuildProps(name=APP_NAME, revision=__version__),
    )
    url = timestamp_url.strip()
    pdf_signer = signers.PdfSigner(
        meta,
        _signer(key, cert, chain),
        timestamper=HTTPTimeStamper(url, timeout=TIMESTAMP_TIMEOUT) if url else None,
        stamp_style=_appearance_style(draw),
        new_field_spec=spec,
    )
    try:
        signed = pdf_signer.sign_pdf(writer, existing_fields_only=bool(field)).getvalue()
    except TimestampRequestError as exc:
        reason_text = exc.__cause__ or exc
        raise EngineError(f"Couldn't get a time stamp from {url}: {reason_text}") from None
    except (SigningError, PdfError) as exc:
        raise EngineError(f"Couldn't sign the document: {exc}") from None
    _write_file(target, signed)
    return target


@operation("certify.list")
def list_signatures(
    ctx: OpContext,
    *,
    trusted: list[bytes] | None = None,
    document_password: str | None = None,
) -> list[SignatureInfo]:
    """The document's signatures in the order they were made, then its empty signature fields.

    Signatures are checked against the saved file, which is what they were made over; unsaved
    changes in the open document count as changes after signing. Certificates are trusted when
    they lead to one of the system's trusted roots or to a certificate in ``trusted`` (DER or
    PEM). A password-protected document with signatures needs ``document_password``.
    """
    from pyhanko.pdf_utils.misc import PdfError
    from pyhanko.pdf_utils.reader import PdfFileReader
    from pyhanko.sign.fields import enumerate_sig_fields

    widgets = {widget.name: widget for widget in _signature_widgets(ctx)}
    if not any(widget.signed for widget in widgets.values()):
        return [SignatureInfo(w.name, w.page, w.rect, signed=False) for w in widgets.values()]

    saved = _saved_file(ctx.doc)
    if saved is None:
        data = ctx.doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_KEEP, no_new_id=True)
        unsaved = False
    else:
        data = saved
        unsaved = not _unchanged(ctx.doc, saved, document_password, "check its signatures")
    try:
        reader = PdfFileReader(io.BytesIO(data), strict=False)
        if reader.encrypted:
            _unlock(reader.decrypt, document_password, "check its signatures")
        roots = _trust_roots(trusted or [])
        found = []
        with _quiet("pyhanko"):
            for embedded in reader.embedded_signatures:
                found.append(_check(embedded, roots, unsaved, widgets.get(embedded.field_name)))
            for name, _value, _ref in enumerate_sig_fields(reader, filled_status=False):
                widget = widgets.get(name)
                page, rect = (widget.page, widget.rect) if widget else (None, None)
                found.append(SignatureInfo(name, page, rect, signed=False))
    except (PdfError, ValueError) as exc:
        raise EngineError(f"Can't read this document's signatures: {exc}") from None
    return found


# Digital IDs


def _open_id(path: str, passphrase: str) -> tuple:
    """The private key, certificate and other certificates in a .pfx/.p12 file, after checking
    that they can sign now."""
    from cryptography import x509
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed448, ed25519, rsa
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, pkcs12

    name = os.path.basename(path)
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError as exc:
        raise EngineError(f"Can't read the digital ID {name}: {exc.strerror or exc}") from None
    loaded = None
    for secret in [passphrase.encode()] + ([None] if not passphrase else []):
        try:
            loaded = pkcs12.load_key_and_certificates(data, secret)
        except ValueError:  # a wrong passphrase, or not PKCS#12 at all
            continue
        except UnsupportedAlgorithm:
            raise EngineError(f"{name} is protected in a way PDF Chat can't open") from None
        break
    if loaded is None:
        if not _is_pkcs12(data):
            raise EngineError(f"{name} isn't a digital ID file (.pfx or .p12)")
        raise InvalidPassword(f"Wrong passphrase for the digital ID {name}")
    key, certificate, chain = loaded

    if key is None:
        raise EngineError(f"The digital ID {name} has no private key, so it can't sign")
    if certificate is None:
        raise EngineError(f"The digital ID {name} has no certificate")
    signing_keys = (
        rsa.RSAPrivateKey,
        ec.EllipticCurvePrivateKey,
        ed25519.Ed25519PrivateKey,
        ed448.Ed448PrivateKey,
        dsa.DSAPrivateKey,
    )
    if not isinstance(key, signing_keys):
        raise EngineError(f"The key in the digital ID {name} can't sign documents")
    spki = (Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    if key.public_key().public_bytes(*spki) != certificate.public_key().public_bytes(*spki):
        raise EngineError(f"The key in the digital ID {name} doesn't belong to its certificate")
    now = datetime.now(UTC)
    if now < certificate.not_valid_before_utc:
        start = certificate.not_valid_before_utc.astimezone()
        raise EngineError(f"The digital ID {name} isn't valid until {start:%Y-%m-%d}")
    if now > certificate.not_valid_after_utc:
        end = certificate.not_valid_after_utc.astimezone()
        raise EngineError(f"The digital ID {name} expired on {end:%Y-%m-%d}")
    try:
        usage = certificate.extensions.get_extension_for_class(x509.KeyUsage).value
    except x509.ExtensionNotFound:
        usage = None
    if usage is not None and not (usage.digital_signature or usage.content_commitment):
        raise EngineError(f"The digital ID {name} isn't meant for signing documents")
    return key, certificate, list(chain)


def _is_pkcs12(data: bytes) -> bool:
    from asn1crypto import pkcs12

    try:
        return pkcs12.Pfx.load(data)["auth_safe"]["content_type"].native is not None
    except (ValueError, TypeError, KeyError):
        return False


def _describe_id(path: str, certificate: "x509.Certificate") -> DigitalID:
    from cryptography.exceptions import InvalidSignature
    from cryptography.x509.oid import NameOID

    def first(oid) -> str:
        values = certificate.subject.get_attributes_for_oid(oid)
        return str(values[0].value) if values else ""

    self_signed = certificate.issuer == certificate.subject
    if self_signed:
        try:
            certificate.verify_directly_issued_by(certificate)
        except (ValueError, TypeError, InvalidSignature):
            self_signed = False
    return DigitalID(
        path=path,
        name=_cryptography_name(certificate.subject),
        email=first(NameOID.EMAIL_ADDRESS),
        organization=first(NameOID.ORGANIZATION_NAME),
        issuer=_cryptography_name(certificate.issuer),
        valid_until=certificate.not_valid_after_utc,
        self_signed=self_signed,
    )


def _cryptography_name(name) -> str:
    """The best short name in a certificate subject or issuer (cryptography's x509.Name)."""
    from cryptography.x509.oid import NameOID

    for oid in (NameOID.COMMON_NAME, NameOID.ORGANIZATION_NAME, NameOID.EMAIL_ADDRESS):
        values = name.get_attributes_for_oid(oid)
        if values:
            return str(values[0].value)
    return name.rfc4514_string()


def _signer(key, certificate, chain) -> "SimpleSigner":
    from asn1crypto import keys
    from asn1crypto import x509 as asn1_x509
    from cryptography.hazmat.primitives import serialization
    from pyhanko.sign.signers import SimpleSigner
    from pyhanko_certvalidator.registry import SimpleCertificateStore

    der = serialization.Encoding.DER

    def load(cert) -> asn1_x509.Certificate:
        return asn1_x509.Certificate.load(cert.public_bytes(der))

    private = key.private_bytes(
        der, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return SimpleSigner(
        signing_cert=load(certificate),
        signing_key=keys.PrivateKeyInfo.load(private),
        cert_registry=SimpleCertificateStore.from_certs([load(c) for c in chain]),
    )


# What to sign


def _signing_input(doc: pymupdf.Document, widgets: list[_Widget], password: str | None) -> bytes:
    """The bytes to sign: the document as it is now. An already signed document is signed as
    saved, which keeps its signatures valid, so it may not have unsaved changes."""
    if not any(widget.signed for widget in widgets):
        return doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_KEEP, no_new_id=True)
    saved = _saved_file(doc)
    if saved is None or not _unchanged(doc, saved, password, "sign it"):
        raise EngineError(
            "This document is already signed and has unsaved changes. Save it first, so its "
            "signatures stay valid, then sign it"
        )
    return saved


def _saved_file(doc: pymupdf.Document) -> bytes | None:
    """The document's file as saved, when the document came from a file that is still there."""
    if not doc.name or not os.path.isfile(doc.name):
        return None
    try:
        with open(doc.name, "rb") as handle:
            return handle.read()
    except OSError:
        return None


def _unchanged(doc: pymupdf.Document, saved: bytes, password: str | None, purpose: str) -> bool:
    """Whether the open document is exactly the saved file. (PyMuPDF's is_dirty can't tell:
    it stays set after an incremental save.)"""
    # Writing the open document out without its encryption would rewrite its trailer and spoil
    # every later save, so both sides go through the same round trip: written out encrypted as
    # they are, reopened, then compared unencrypted.
    keep = {"no_new_id": True, "encryption": pymupdf.PDF_ENCRYPT_KEEP}
    copy = pymupdf.open(stream=saved, filetype="pdf")
    try:
        if copy.needs_pass and not copy.authenticate(password or ""):
            raise _password_error(password, purpose)
        saved_again = copy.tobytes(**keep)
    finally:
        copy.close()
    current = doc.tobytes(**keep)
    return _plain(saved_again, password, purpose) == _plain(current, password, purpose)


def _plain(data: bytes, password: str | None, purpose: str) -> bytes:
    """A document's bytes without encryption, written out the same way whatever their source."""
    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        if doc.needs_pass and not doc.authenticate(password or ""):
            raise _password_error(password, purpose)
        return doc.tobytes(no_new_id=True, encryption=pymupdf.PDF_ENCRYPT_NONE)
    finally:
        doc.close()


def _writer(data: bytes, password: str | None) -> "IncrementalPdfFileWriter":
    from pyhanko.pdf_utils import generic
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    from pyhanko.pdf_utils.misc import PdfError

    try:
        writer = IncrementalPdfFileWriter(io.BytesIO(data), strict=False)
        if writer.prev.encrypted:
            _unlock(writer.encrypt, password, "sign it")
            if isinstance(writer._encrypt, generic.DictionaryObject):
                # MuPDF writes the encryption dictionary inline; pyHanko needs a reference.
                writer._encrypt = writer.add_object(writer._encrypt)
    except PdfError as exc:
        raise EngineError(f"Can't sign this document: {exc}") from None
    return writer


def _unlock(decrypt: Callable, password: str | None, purpose: str) -> None:
    """Unlock a pyHanko reader or writer; "" opens files protected by an owner password only."""
    from pyhanko.pdf_utils.crypt import AuthStatus

    if decrypt(password or "").status == AuthStatus.FAILED:
        raise _password_error(password, purpose)


def _password_error(password: str | None, purpose: str) -> PasswordRequired:
    if password is None:
        return PasswordRequired(
            f"This document is password protected. Enter its password to {purpose}"
        )
    return InvalidPassword("That isn't this document's password")


def _is_encrypted(doc: pymupdf.Document) -> bool:
    # Not doc.needs_pass: after authenticate() it retries the empty password, which resets the
    # decryption key.
    return bool((doc.metadata or {}).get("encryption"))


# Fields and coordinates


def _signature_widgets(ctx: OpContext) -> list[_Widget]:
    if not ctx.doc.is_form_pdf:
        return []
    found = []
    for page in ctx.pages():
        for widget in page.widgets(types=[pymupdf.PDF_WIDGET_TYPE_SIGNATURE]):
            visible = widget.rect.width >= 1 and widget.rect.height >= 1
            rect = ctx.to_display(page, widget.rect) if visible else None
            signed = bool(widget.is_signed)
            found.append(_Widget(widget.field_name, page.number, rect, page.rotation, signed))
    return found


def _new_field_name(ctx: OpContext) -> str:
    taken = set()
    if ctx.doc.is_form_pdf:
        taken = {widget.field_name for page in ctx.pages() for widget in page.widgets()}
    number = 1
    while f"Signature{number}" in taken:
        number += 1
    return f"Signature{number}"


def _pdf_box(page: pymupdf.Page, rect: Rect) -> tuple[float, float, float, float]:
    """A displayed-page rectangle in PDF user space (origin at the bottom left of the MediaBox).

    PyMuPDF's unrotated coordinates start at the CropBox's top-left corner. (Its
    transformation_matrix ignores the CropBox's offset on rotated pages.)
    """
    r = OpContext.to_pdf(page, rect)
    left = page.cropbox.x0
    top = page.mediabox.y1 - page.cropbox.y0
    return (left + r.x0, top - r.y1, left + r.x1, top - r.y0)


# The visible signature


def _appearance_lines(signer: str, when: datetime, reason: str, location: str) -> list[str]:
    offset = when.strftime("%z")
    zone = f" {offset[:3]}'{offset[3:]}'" if offset else ""
    lines = [
        f"Digitally signed by <b>{html.escape(signer)}</b>",
        f"Date: {when:%Y.%m.%d %H:%M:%S}{zone}",
    ]
    if reason.strip():
        lines.append(f"Reason: {html.escape(reason.strip())}")
    if location.strip():
        lines.append(f"Location: {html.escape(location.strip())}")
    return lines


def _appearance_pdf(
    width: float,
    height: float,
    rotation: int,
    lines: list[str],
    signer: str,
    image: bytes | None,
) -> bytes:
    """A one-page PDF the size of the field in unrotated page space, showing the signature
    upright on a page rotated by ``rotation``: ``image`` (or the signer's name in large type)
    beside or above the ``lines`` of HTML text."""
    turned = rotation % 180 != 0
    upright = pymupdf.open()
    try:
        w, h = (height, width) if turned else (width, height)
        page = upright.new_page(width=w, height=h)
        pad = max(1.5, min(w, h) * 0.06)
        area = pymupdf.Rect(pad, pad, w - pad, h - pad)
        if w >= 1.6 * h:
            split = area.x0 + area.width * 0.42
            mark = pymupdf.Rect(area.x0, area.y0, split - pad / 2, area.y1)
            text = pymupdf.Rect(split + pad / 2, area.y0, area.x1, area.y1)
        else:
            split = area.y0 + area.height * 0.5
            mark = pymupdf.Rect(area.x0, area.y0, area.x1, split - pad / 2)
            text = pymupdf.Rect(area.x0, split + pad / 2, area.x1, area.y1)
        if image is not None:
            page.insert_image(mark, stream=image, keep_proportion=True)
        else:
            name = f"<p>{html.escape(signer)}</p>"
            page.insert_htmlbox(mark, name, css=_css(mark.height * 0.5))
        size = max(3.0, min(11.0, text.height / (len(lines) * 1.3)))
        body = "".join(f"<p>{line}</p>" for line in lines)
        page.insert_htmlbox(text, body, css=_css(size))
        if rotation % 360 == 0:
            return upright.tobytes(deflate=True)
        out = pymupdf.open()
        try:
            target = out.new_page(width=width, height=height)
            target.show_pdf_page(target.rect, upright, 0, rotate=rotation % 360)
            return out.tobytes(deflate=True)
        finally:
            out.close()
    finally:
        upright.close()


def _css(size: float) -> str:
    return (
        f"* {{ font-family: sans-serif; color: {TEXT_COLOR}; }}"
        f" p {{ margin: 0; font-size: {size:.1f}px; line-height: 1.2; }}"
    )


def _appearance_style(draw: Callable[[float, float, datetime], bytes]) -> "BaseStampStyle":
    """A pyHanko stamp style whose whole appearance is the one-page PDF ``draw(width, height,
    signing time)`` returns. pyHanko calls it with the field's size and its own signing time,
    so the date shown is the date in the signature."""
    from pyhanko.pdf_utils import content, layout
    from pyhanko.pdf_utils.reader import PdfFileReader
    from pyhanko.stamp import StaticContentStamp, StaticStampStyle, TextStampStyle

    class Page(content.PdfContent):
        def __init__(self, pdf: bytes) -> None:
            super().__init__()
            self.pdf = pdf

        def render(self) -> bytes:
            reader = PdfFileReader(io.BytesIO(self.pdf))
            xobject = self._ensure_writer.import_page_as_xobject(reader)
            self.resources.xobject["/Appearance"] = xobject
            x0, y0, x1, y1 = xobject.get_object()["/BBox"]
            self.box = layout.BoxConstraints(width=abs(x1 - x0), height=abs(y1 - y0))
            return b"/Appearance Do"

    class Style(TextStampStyle):
        def create_stamp(self, writer, box, text_params) -> StaticContentStamp:
            when = datetime.strptime(text_params["ts"], TIME_FORMAT)
            style = StaticStampStyle(
                background=Page(draw(box.width, box.height, when)),
                border_width=0,
                background_opacity=1.0,
                background_layout=layout.SimpleBoxLayoutRule(
                    x_align=layout.AxisAlignment.ALIGN_MID,
                    y_align=layout.AxisAlignment.ALIGN_MID,
                ),
            )
            return StaticContentStamp(writer=writer, style=style, box=box)

    return Style(timestamp_format=TIME_FORMAT)


def _check_image(image: bytes) -> None:
    try:
        pymupdf.Pixmap(image)
    except (RuntimeError, ValueError, TypeError):
        raise EngineError("The signature picture can't be used") from None


# Checking signatures


def _check(
    embedded: "EmbeddedPdfSignature", roots: list, unsaved: bool, widget: _Widget | None
) -> SignatureInfo:
    from pyhanko.sign.diff_analysis import ModificationLevel
    from pyhanko.sign.validation import (
        KeyUsageConstraints,
        SignatureCoverageLevel,
        validate_pdf_signature,
        validate_pdf_timestamp,
    )
    from pyhanko_certvalidator import ValidationContext

    page, rect = (widget.page, widget.rect) if widget else (None, None)
    info = {
        "reason": str(embedded.sig_object.get("/Reason", "")),
        "location": str(embedded.sig_object.get("/Location", "")),
    }
    context = ValidationContext(trust_roots=roots, allow_fetching=False)
    try:
        signer = _asn1_name(embedded.signer_cert.subject)
        if embedded.sig_object_type == "/DocTimeStamp":
            status = validate_pdf_timestamp(embedded, validation_context=context)
            when, timestamped = status.timestamp, True
        else:
            usage = KeyUsageConstraints(key_usage={"digital_signature", "non_repudiation"})
            status = validate_pdf_signature(embedded, context, key_usage_settings=usage)
            stamp = status.timestamp_validity
            timestamped = stamp is not None and stamp.intact and stamp.valid
            when = stamp.timestamp if timestamped else status.signer_reported_dt
    except Exception:  # a signature that can't even be read counts as broken
        log.debug("Signature %s can't be checked", embedded.field_name, exc_info=True)
        name = embedded.field_name
        return SignatureInfo(name, page, rect, signed=True, trust="untrusted", **info)

    whole = status.coverage == SignatureCoverageLevel.ENTIRE_FILE
    level = status.modification_level
    allowed = (
        ModificationLevel.NONE,
        ModificationLevel.LTA_UPDATES,
        ModificationLevel.FORM_FILLING,
    )
    if unsaved:
        changes = "unsaved"
    elif whole:
        changes = ""
    elif level == ModificationLevel.ANNOTATIONS:
        changes = "comments"
    elif status.docmdp_ok and level in allowed:
        changes = "allowed"
    else:
        changes = "other"
    if status.trusted:
        trust = "trusted"
    elif status.revoked:
        trust = "revoked"
    elif embedded.signer_cert.self_signed != "no":
        trust = "self-signed"
    else:
        trust = "untrusted"
    return SignatureInfo(
        embedded.field_name,
        page,
        rect,
        signed=True,
        signer=signer,
        signing_time=when,
        timestamped=timestamped,
        intact=bool(status.intact and status.valid),
        covers_whole_file=whole and not unsaved,
        changes=changes,
        trust=trust,
        **info,
    )


def _asn1_name(name) -> str:
    """The best short name in a certificate subject (asn1crypto's x509.Name)."""
    native = name.native
    for key in ("common_name", "organization_name", "email_address"):
        value = native.get(key)
        if isinstance(value, list):
            value = value[0] if value else ""
        if value:
            return str(value)
    return name.human_friendly


def _trust_roots(extra: list[bytes]) -> list:
    from asn1crypto import pem
    from asn1crypto import x509 as asn1_x509

    roots = list(_system_roots())
    for data in extra:
        if pem.detect(data):
            _type, _headers, data = pem.unarmor(data)
        try:
            roots.append(asn1_x509.Certificate.load(data))
        except ValueError:
            raise EngineError("One of the trusted certificates can't be read") from None
    return roots


@functools.cache
def _system_roots() -> tuple:
    """The operating system's trusted root certificates (none when they can't be read)."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)  # oscrypto still uses utcnow()
            from oscrypto import trust_list

            return tuple(entry[0] for entry in trust_list.get_list())
    except Exception:
        log.warning("Couldn't read the system's trusted certificates", exc_info=True)
        return ()


@contextlib.contextmanager
def _quiet(name: str) -> Iterator[None]:
    """Mute a library's logging: pyHanko logs every untrusted or modified signature with a
    traceback, which the result already reports."""
    logger = logging.getLogger(name)
    level = logger.level
    logger.setLevel(logging.CRITICAL)
    try:
        yield
    finally:
        logger.setLevel(level)


# Files


def _years_later(moment: datetime, years: int) -> datetime:
    try:
        return moment.replace(year=moment.year + years)
    except ValueError:  # February 29th
        return moment.replace(year=moment.year + years, day=28)


def _safe_stem(text: str) -> str:
    """``text`` made usable as a file name on every platform."""
    stem = _UNSAFE_CHARS.sub("_", text)[:80].strip().rstrip(". ")
    if _RESERVED_NAMES.fullmatch(stem):
        stem = f"_{stem}"
    return stem or "Digital ID"


def _same_path(first: str, second: str) -> bool:
    return os.path.normcase(os.path.abspath(first)) == os.path.normcase(os.path.abspath(second))


def _write_file(path: str, data: bytes, mode: int = 0o666) -> None:
    """Write ``data`` through a temporary file, so a failure never leaves half a file."""
    temporary = path + ".pdfchat-saving"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    try:
        with os.fdopen(os.open(temporary, flags, mode), "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.remove(temporary)
        name = os.path.basename(path)
        raise EngineError(f"Could not save {name}: {exc.strerror or exc}") from None
