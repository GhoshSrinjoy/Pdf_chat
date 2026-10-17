import io
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pymupdf
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.sign import fields
from pyhanko.sign.validation import SignatureCoverageLevel, validate_pdf_signature
from pyhanko_certvalidator import ValidationContext
from PySide6.QtWidgets import QFileDialog, QInputDialog

from helpers import ink
from pdfchat.core.engine import EngineError, InvalidPassword, PasswordRequired
from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine
from pdfchat.core.paths import data_dir
from pdfchat.core.worker import EngineClient

PASSPHRASE = "correct horse"
RECT = (300.0, 600.0, 500.0, 680.0)
TIMEOUT = 60


@pytest.fixture
def engine():
    engine = PyMuPDFEngine()
    yield engine
    engine.close_all()


@pytest.fixture(scope="module")
def digital_id() -> str:
    """A self-signed RSA digital ID for "Ada Lovelace", made once for the module."""
    engine = PyMuPDFEngine()
    try:
        return engine.run(
            None,
            "certify.create_id",
            {"full_name": "Ada Lovelace", "passphrase": PASSPHRASE, "email": "ada@example.com"},
        )
    finally:
        engine.close_all()


def run(engine, doc_id, name, **kwargs):
    return engine.run(doc_id, name, kwargs)


def sign(engine, doc_id, output, digital_id, **kwargs):
    kwargs = {"certificate": digital_id, "passphrase": PASSPHRASE, **kwargs}
    return run(engine, doc_id, "certify.sign", output=str(output), **kwargs)


def validate(path, password: str | None = None) -> list:
    """(field name, pyHanko status) for each signature, trusting each signer's own certificate."""
    reader = PdfFileReader(io.BytesIO(Path(path).read_bytes()))
    if password is not None:
        reader.decrypt(password)
    statuses = []
    for embedded in reader.embedded_signatures:
        context = ValidationContext(trust_roots=[embedded.signer_cert], allow_fetching=False)
        statuses.append((embedded.field_name, validate_pdf_signature(embedded, context)))
    return statuses


def certificate_of(path: str) -> x509.Certificate:
    _key, certificate, _chain = pkcs12.load_key_and_certificates(
        Path(path).read_bytes(), PASSPHRASE.encode()
    )
    return certificate


def make_id(
    path: Path,
    *,
    expired: bool = False,
    signing_usage: bool = True,
    with_key: bool = True,
) -> str:
    """A digital ID built by hand, to try the ones that can't sign."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Signer")])
    now = datetime.now(UTC)
    start, end = (now - timedelta(days=30), now - timedelta(days=1)) if expired else (now, now)
    usage = x509.KeyUsage(
        digital_signature=signing_usage,
        content_commitment=False,
        key_encipherment=not signing_usage,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=False,
        crl_sign=False,
        encipher_only=False,
        decipher_only=False,
    )
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start - timedelta(minutes=5))
        .not_valid_after(end + timedelta(days=0 if expired else 365))
        .add_extension(usage, critical=True)
        .sign(key, hashes.SHA256())
    )
    data = pkcs12.serialize_key_and_certificates(
        b"test",
        key if with_key else None,
        certificate,
        None,
        serialization.BestAvailableEncryption(PASSPHRASE.encode()),
    )
    path.write_bytes(data)
    return str(path)


def with_empty_field(source: Path, target: Path, name: str, page: int, box) -> Path:
    with open(source, "rb") as handle:
        writer = IncrementalPdfFileWriter(handle)
        fields.append_signature_field(writer, fields.SigFieldSpec(name, on_page=page, box=box))
        out = io.BytesIO()
        writer.write(out)
    target.write_bytes(out.getvalue())
    return target


# Digital IDs


def test_create_id_saves_a_passphrase_protected_p12(engine):
    path = run(
        engine,
        None,
        "certify.create_id",
        full_name="Grace Hopper",
        passphrase="cobol-1959",
        email="grace@example.com",
        organization="US Navy",
        key_type="ecdsa",
        years=2,
    )
    assert Path(path) == data_dir() / "certificates" / "Grace Hopper.p12"
    data = Path(path).read_bytes()
    with pytest.raises(ValueError):
        pkcs12.load_key_and_certificates(data, None)
    key, certificate, _chain = pkcs12.load_key_and_certificates(data, b"cobol-1959")
    assert key.curve.name == "secp256r1"
    usage = certificate.extensions.get_extension_for_class(x509.KeyUsage).value
    assert usage.digital_signature and usage.content_commitment
    purposes = certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert ExtendedKeyUsageOID.EMAIL_PROTECTION in purposes

    info = run(engine, None, "certify.id_info", path=path, passphrase="cobol-1959")
    assert (info.name, info.email, info.organization) == (
        "Grace Hopper",
        "grace@example.com",
        "US Navy",
    )
    assert info.self_signed and info.issuer == "Grace Hopper"
    assert 700 < (info.valid_until - datetime.now(UTC)).days < 760
    with pytest.raises(InvalidPassword, match="Wrong passphrase"):
        run(engine, None, "certify.id_info", path=path, passphrase="cobol-1960")

    again = run(engine, None, "certify.create_id", full_name="Grace Hopper", passphrase="x" * 8)
    assert Path(again).name == "Grace Hopper (2).p12"
    rsa_key, _, _ = pkcs12.load_key_and_certificates(Path(again).read_bytes(), b"x" * 8)
    assert rsa_key.key_size == 3072


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"full_name": "  "}, "Enter the name"),
        ({"passphrase": "short"}, "at least 6 characters"),
        ({"email": "not an address"}, "isn't an email address"),
        ({"key_type": "dsa"}, "Unknown key type"),
        ({"years": 0}, "1 to 20 years"),
    ],
)
def test_create_id_checks_its_details(engine, changes, message):
    details = {"full_name": "Test", "passphrase": PASSPHRASE, **changes}
    with pytest.raises(EngineError, match=message):
        run(engine, None, "certify.create_id", **details)


# Signing


def test_sign_visibly_and_invisibly(engine, sample_pdf, tmp_path, digital_id):
    picture = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 240, 80), True)
    picture.set_rect(picture.irect, (20, 30, 120, 255))
    info = engine.open(str(sample_pdf))
    visible = sign(
        engine, info.doc_id, tmp_path / "visible.pdf", digital_id, page=0, rect=RECT,
        reason="Approved", location="London", image=picture.tobytes("png"),
    )  # fmt: skip
    invisible = sign(engine, info.doc_id, tmp_path / "invisible.pdf", digital_id)
    assert not run(engine, info.doc_id, "certify.list"), "the open document is left alone"

    for path in (visible, invisible):
        [(name, status)] = validate(path)
        assert name == "Signature1"
        assert status.intact and status.valid and status.trusted
        assert status.coverage == SignatureCoverageLevel.ENTIRE_FILE
    [(_, status)] = validate(visible)
    assert status.signing_cert.subject.native["common_name"] == "Ada Lovelace"
    [embedded] = PdfFileReader(io.BytesIO(Path(visible).read_bytes())).embedded_signatures
    assert embedded.sig_object["/SubFilter"] == "/ETSI.CAdES.detached", "PAdES"
    assert (embedded.sig_object["/Reason"], embedded.sig_object["/Location"]) == (
        "Approved",
        "London",
    )

    doc = pymupdf.open(visible)
    [widget] = list(doc[0].widgets())
    assert tuple(widget.rect) == pytest.approx(RECT, abs=0.5)
    assert ink(doc[0].get_pixmap(clip=widget.rect, annots=True).samples) > 0.05
    doc.close()
    doc = pymupdf.open(invisible)
    [widget] = [w for page in doc for w in page.widgets()]
    assert widget.rect.is_empty
    doc.close()


def test_signature_on_a_rotated_page_reads_upright(engine, sample_pdf, tmp_path, digital_id):
    shown = (400.0, 300.0, 580.0, 380.0)  # page 3 is rotated 90 degrees
    info = engine.open(str(sample_pdf))
    path = sign(engine, info.doc_id, tmp_path / "rotated.pdf", digital_id, page=2, rect=shown)
    signed = engine.open(path)
    [entry] = run(engine, signed.doc_id, "certify.list")
    assert entry.page == 2 and entry.rect == pytest.approx(shown, abs=0.5)

    doc = pymupdf.open(path)
    doc.bake()  # the signature's appearance becomes page content, so its words can be read
    page = doc[2]
    words = {w[4]: pymupdf.Rect(w[:4]) * page.rotation_matrix for w in page.get_text("words")}
    first, second = words["Digitally"], words["signed"]
    assert pymupdf.Rect(shown).contains(first)
    assert first.x1 <= second.x0 and abs(first.y1 - second.y1) < 1, "left to right on screen"
    doc.close()


def test_wrong_passphrase_and_unusable_ids_are_refused(engine, sample_pdf, tmp_path, digital_id):
    info = engine.open(str(sample_pdf))
    output = tmp_path / "signed.pdf"
    with pytest.raises(InvalidPassword, match="Wrong passphrase for the digital ID Ada"):
        sign(engine, info.doc_id, output, digital_id, passphrase="Correct Horse")
    notes = tmp_path / "notes.p12"
    notes.write_bytes(b"not a digital ID")
    cases = [
        (str(notes), "isn't a digital ID file"),
        (make_id(tmp_path / "expired.p12", expired=True), "expired on"),
        (make_id(tmp_path / "encrypt.p12", signing_usage=False), "isn't meant for signing"),
        (make_id(tmp_path / "public.p12", with_key=False), "has no private key"),
        (str(tmp_path / "missing.p12"), "Can't read the digital ID"),
    ]
    for certificate, message in cases:
        with pytest.raises(EngineError, match=message):
            sign(engine, info.doc_id, output, certificate)
    with pytest.raises(EngineError, match="this document is open"):
        sign(engine, info.doc_id, sample_pdf, digital_id)
    with pytest.raises(EngineError, match="larger area"):
        sign(engine, info.doc_id, output, digital_id, page=0, rect=(10, 10, 14, 14))
    assert not output.exists()


def test_sign_an_existing_empty_field(engine, sample_pdf, tmp_path, digital_id):
    form = with_empty_field(sample_pdf, tmp_path / "form.pdf", "Approval", 1, (300, 100, 500, 160))
    info = engine.open(str(form))
    [empty] = run(engine, info.doc_id, "certify.list")
    assert (empty.field, empty.page, empty.signed) == ("Approval", 1, False)
    assert empty.rect == pytest.approx((300, 632, 500, 692), abs=0.5)
    with pytest.raises(EngineError, match="no signature field named"):
        sign(engine, info.doc_id, tmp_path / "x.pdf", digital_id, field="Approved")

    path = sign(engine, info.doc_id, tmp_path / "approved.pdf", digital_id, field="Approval")
    [(name, status)] = validate(path)
    assert name == "Approval" and status.intact and status.valid
    assert status.coverage == SignatureCoverageLevel.ENTIRE_FILE
    doc = pymupdf.open(path)
    [widget] = list(doc[1].widgets())
    assert ink(doc[1].get_pixmap(clip=widget.rect, annots=True).samples) > 0.02
    doc.close()
    signed = engine.open(path)
    with pytest.raises(EngineError, match="already signed"):
        sign(engine, signed.doc_id, tmp_path / "again.pdf", digital_id, field="Approval")


def test_signing_again_keeps_earlier_signatures_valid(engine, sample_pdf, tmp_path, digital_id):
    info = engine.open(str(sample_pdf))
    first = sign(engine, info.doc_id, tmp_path / "first.pdf", digital_id, page=0, rect=RECT)
    signed = engine.open(first)
    second = sign(engine, signed.doc_id, tmp_path / "second.pdf", digital_id, page=1, rect=RECT)
    statuses = validate(second)
    assert [name for name, _ in statuses] == ["Signature1", "Signature2"]
    assert all(status.intact and status.valid for _, status in statuses)
    assert statuses[0][1].coverage == SignatureCoverageLevel.ENTIRE_REVISION
    assert statuses[1][1].coverage == SignatureCoverageLevel.ENTIRE_FILE
    both = engine.open(second)
    assert [e.changes for e in run(engine, both.doc_id, "certify.list")] == ["allowed", ""]

    # Unsaved edits to a signed document: signing it would drop them, so it's refused.
    run(engine, signed.doc_id, "annots.add", page=0, kind="note", point=(100, 100), text="later")
    with pytest.raises(EngineError, match="unsaved changes"):
        sign(engine, signed.doc_id, tmp_path / "third.pdf", digital_id)
    [entry] = run(engine, signed.doc_id, "certify.list")
    assert entry.intact and entry.changes == "unsaved" and entry.changed_after_signing
    engine.save(signed.doc_id)
    [entry] = run(engine, signed.doc_id, "certify.list")
    assert entry.intact and entry.changed_after_signing and entry.changes != "unsaved"
    third = sign(engine, signed.doc_id, tmp_path / "third.pdf", digital_id)
    assert [status.intact for _, status in validate(third)] == [True, True]


def test_changes_appended_after_signing_are_reported(engine, sample_pdf, tmp_path, digital_id):
    info = engine.open(str(sample_pdf))
    path = sign(engine, info.doc_id, tmp_path / "signed.pdf", digital_id, page=0, rect=RECT)
    doc = pymupdf.open(path)
    doc[1].add_text_annot((72, 400), "Added after signing")
    doc.saveIncr()
    doc.close()

    [(_, status)] = validate(path)
    assert status.intact and status.coverage == SignatureCoverageLevel.ENTIRE_REVISION
    changed = engine.open(path)
    [entry] = run(engine, changed.doc_id, "certify.list")
    assert entry.signed and entry.intact
    assert entry.changed_after_signing and not entry.covers_whole_file
    assert entry.changes in ("comments", "other")


def test_list_reports_signer_details_and_trust(engine, sample_pdf, tmp_path, digital_id):
    info = engine.open(str(sample_pdf))
    before = datetime.now(UTC) - timedelta(seconds=5)
    path = sign(
        engine, info.doc_id, tmp_path / "signed.pdf", digital_id, page=0, rect=RECT,
        reason="Approved", location="London",
    )  # fmt: skip
    signed = engine.open(path)
    [entry] = run(engine, signed.doc_id, "certify.list")
    assert (entry.field, entry.page, entry.signer) == ("Signature1", 0, "Ada Lovelace")
    assert entry.rect == pytest.approx(RECT, abs=0.5)
    assert (entry.reason, entry.location) == ("Approved", "London")
    assert entry.intact and entry.covers_whole_file and not entry.changed_after_signing
    assert entry.trust == "self-signed" and not entry.timestamped
    assert before <= entry.signing_time <= datetime.now(UTC) + timedelta(seconds=5)

    certificate = certificate_of(digital_id)
    for encoding in (serialization.Encoding.DER, serialization.Encoding.PEM):
        trusted = [certificate.public_bytes(encoding)]
        [entry] = run(engine, signed.doc_id, "certify.list", trusted=trusted)
        assert entry.trust == "trusted"


def test_tampering_breaks_the_signature(engine, sample_pdf, tmp_path, digital_id):
    info = engine.open(str(sample_pdf))
    path = Path(sign(engine, info.doc_id, tmp_path / "signed.pdf", digital_id, page=0, rect=RECT))
    data = bytearray(path.read_bytes())
    assert data.startswith(b"%PDF-1.")
    data[7] = ord("6") if data[7] != ord("6") else ord("5")  # the version: inside the signed range
    tampered = tmp_path / "tampered.pdf"
    tampered.write_bytes(bytes(data))
    opened = engine.open(str(tampered))
    [entry] = run(engine, opened.doc_id, "certify.list")
    assert entry.signed and not entry.intact


def test_password_protected_document(engine, encrypted_pdf, tmp_path, digital_id):
    info = engine.open(str(encrypted_pdf), "user-pw")
    output = tmp_path / "signed.pdf"
    with pytest.raises(PasswordRequired, match="password protected"):
        sign(engine, info.doc_id, output, digital_id, page=0, rect=RECT)
    with pytest.raises(InvalidPassword, match="isn't this document's password"):
        sign(engine, info.doc_id, output, digital_id, page=0, rect=RECT, document_password="no")
    path = sign(
        engine, info.doc_id, output, digital_id, page=0, rect=RECT, document_password="user-pw"
    )
    doc = pymupdf.open(path)
    assert doc.needs_pass and doc.authenticate("user-pw")
    assert "Secret content" in doc[0].get_text()
    doc.close()
    [(_, status)] = validate(path, password="user-pw")
    assert status.intact and status.coverage == SignatureCoverageLevel.ENTIRE_FILE

    signed = engine.open(path, "user-pw")
    with pytest.raises(PasswordRequired):
        run(engine, signed.doc_id, "certify.list")
    [entry] = run(engine, signed.doc_id, "certify.list", document_password="user-pw")
    assert entry.intact and entry.covers_whole_file


def test_time_stamp(engine, sample_pdf, tmp_path, digital_id, monkeypatch):
    from asn1crypto import keys
    from asn1crypto import x509 as asn1_x509
    from pyhanko.sign import timestamps

    info = engine.open(str(sample_pdf))
    with pytest.raises(EngineError, match="Couldn't get a time stamp from"):
        sign(
            engine, info.doc_id, tmp_path / "x.pdf", digital_id, timestamp_url="http://127.0.0.1:9"
        )

    # A local time stamp authority stands in for the server (pyHanko's needs an RSA key).
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test TSA")])
    now = datetime.now(UTC)
    tsa = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.TIME_STAMPING]), critical=True)
        .sign(key, hashes.SHA256())
    )
    der = serialization.Encoding.DER
    private = key.private_bytes(
        der, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    stamper = timestamps.DummyTimeStamper(
        tsa_cert=asn1_x509.Certificate.load(tsa.public_bytes(der)),
        tsa_key=keys.PrivateKeyInfo.load(private),
    )
    urls = []
    monkeypatch.setattr(
        timestamps, "HTTPTimeStamper", lambda url, **_kwargs: urls.append(url) or stamper
    )
    path = sign(
        engine, info.doc_id, tmp_path / "stamped.pdf", digital_id, timestamp_url="https://tsa.test"
    )
    assert urls == ["https://tsa.test"]
    signed = engine.open(path)
    [entry] = run(engine, signed.doc_id, "certify.list")
    assert entry.intact and entry.timestamped
    assert abs((entry.signing_time - datetime.now(UTC)).total_seconds()) < 60


# The panel


class FakeHost:
    """Just enough of the main window for the panel."""

    def __init__(self, engine: EngineClient, info) -> None:
        self.engine = engine
        self.info = info
        self.page = 0
        self.areas: list = []
        self.opened: list[str] = []
        self.messages: list[str] = []
        self.errors: list[tuple[str, str]] = []
        self.tools: list[str] = []

    def document(self):
        return self.info

    def current_page(self) -> int:
        return self.page

    def go_to_page(self, index: int) -> None:
        self.page = index

    def apply_edit(self, future) -> None:
        pass

    def request_area(self, prompt, callback) -> None:
        self.areas.append(callback)

    def request_point(self, prompt, callback) -> None:
        pass

    def set_overlays(self, rects_by_page) -> None:
        pass

    def set_view_tool(self, name: str, **options) -> None:
        self.tools.append(name)

    def open_paths(self, paths) -> None:
        self.opened.extend(paths)

    def show_message(self, text: str) -> None:
        self.messages.append(text)

    def show_error(self, title: str, text: str) -> None:
        self.errors.append((title, text))


@pytest.fixture(scope="module")
def client():
    with EngineClient() as client:
        yield client


def answer(monkeypatch, *replies: str) -> list[str]:
    """Answer the panel's passphrase and password prompts in turn; returns the prompts."""
    prompts, queue = [], list(replies)

    def get_text(parent, title, label, *args, **kwargs):
        prompts.append(label)
        return queue.pop(0), True

    monkeypatch.setattr(QInputDialog, "getText", staticmethod(get_text))
    return prompts


def save_as(monkeypatch, path: Path) -> list[str]:
    """Answer the panel's save dialog with ``path``; returns the suggested names."""
    suggested = []

    def get_save_file_name(parent, caption, default, *args, **kwargs):
        suggested.append(default)
        return str(path), "PDF files (*.pdf)"

    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(get_save_file_name))
    return suggested


def make_panel(qtbot, client, info, tmp_path):
    from pdfchat.ui.signature_dialog import SignatureStore
    from pdfchat.ui.tools import certificate

    host = FakeHost(client, info)
    panel = certificate.CertificatePanel(host, store=SignatureStore(tmp_path / "signatures"))
    qtbot.addWidget(panel)
    panel.show()
    panel.document_changed(info)
    return host, panel


def test_panel_creates_an_id_and_places_a_signature(
    qtbot, client, sample_pdf, tmp_path, monkeypatch
):
    from pdfchat.ui.tools import certificate

    info = client.open(sample_pdf).result(TIMEOUT)
    host, panel = make_panel(qtbot, client, info, tmp_path)
    qtbot.waitUntil(
        lambda: panel.list_label.text() == "This document has no signatures.",
        timeout=TIMEOUT * 1000,
    )

    details = {
        "full_name": "Panel Signer", "passphrase": PASSPHRASE, "email": "", "organization": "",
        "key_type": "ecdsa", "years": 3,
    }  # fmt: skip
    monkeypatch.setattr(
        certificate.CreateIDDialog, "ask", staticmethod(lambda parent=None: details)
    )
    panel.create_button.click()
    qtbot.waitUntil(
        lambda: (panel.current_id() or "").endswith("Panel Signer.p12"), timeout=TIMEOUT * 1000
    )
    assert host.messages[-1] == "Created the digital ID “Panel Signer”"

    assert panel.appearance() == ("name", None), "no saved signatures: name and details"
    panel.reason_edit.setText("Approved")
    panel.sign_button.click()
    assert len(host.areas) == 1
    prompts = answer(monkeypatch, "wrong passphrase", PASSPHRASE)
    output = tmp_path / "chosen.pdf"
    suggested = save_as(monkeypatch, output)
    host.areas.pop()(0, RECT)
    qtbot.waitUntil(lambda: host.opened == [str(output)], timeout=TIMEOUT * 1000)
    assert prompts[1].startswith("Wrong passphrase.")
    assert Path(suggested[0]) == sample_pdf.with_name("sample (signed).pdf")
    assert "save any later changes as a new file" in host.messages[-1]
    assert not host.errors
    [(_, status)] = validate(output)
    assert status.intact and status.coverage == SignatureCoverageLevel.ENTIRE_FILE
    reader = PdfFileReader(io.BytesIO(output.read_bytes()))
    assert reader.embedded_signatures[0].sig_object["/Reason"] == "Approved"
    assert "Panel Signer" in panel.id_label.text() and "self-signed" in panel.id_label.text()


def test_panel_lists_signatures_and_signs_fields(
    qtbot, client, engine, sample_pdf, tmp_path, monkeypatch, digital_id
):
    info = engine.open(str(sample_pdf))
    signed = sign(engine, info.doc_id, tmp_path / "signed.pdf", digital_id, page=1, rect=RECT)
    form = with_empty_field(Path(signed), tmp_path / "form.pdf", "Witness", 0, (72, 72, 272, 132))
    opened = client.open(form).result(TIMEOUT)
    host, panel = make_panel(qtbot, client, opened, tmp_path)
    panel.id_box.setCurrentIndex(panel.id_box.findData(digital_id))
    qtbot.waitUntil(lambda: panel.signature_list.count() == 2, timeout=TIMEOUT * 1000)

    first, second = (panel.signature_list.item(i) for i in range(2))
    assert first.text().startswith("Ada Lovelace — ")
    assert first.text().endswith("\nSigned · identity not verified (self-signed)")
    assert panel.signatures[0].changes == "allowed", "adding an empty field is allowed"
    assert second.text().startswith("Witness (empty)")
    panel._item_clicked(first)
    assert host.page == 1

    # Double-clicking the empty field signs it.
    answer(monkeypatch, PASSPHRASE)
    output = tmp_path / "witnessed.pdf"
    save_as(monkeypatch, output)
    panel._item_double_clicked(second)
    qtbot.waitUntil(lambda: host.opened == [str(output)], timeout=TIMEOUT * 1000)
    assert [name for name, _ in validate(output)] == ["Signature1", "Witness"]
    assert all(status.intact for _, status in validate(output))
    assert not host.areas, "signing a field needs no area"

    # An invisible signature goes straight to the passphrase.
    panel.appearance_box.setCurrentIndex(panel.appearance_box.findText("Invisible"))
    panel._update_sign_button()
    assert panel.sign_button.text() == "Sign Document"
    answer(monkeypatch, PASSPHRASE)
    invisible = tmp_path / "invisible.pdf"
    save_as(monkeypatch, invisible)
    panel.sign_button.click()
    qtbot.waitUntil(lambda: str(invisible) in host.opened, timeout=TIMEOUT * 1000)
    assert not host.areas and not host.errors

    # An edit that isn't saved yet shows on the signatures it would change.
    note = {"page": 0, "kind": "note", "point": (300, 300), "text": "later"}
    client.run(opened.doc_id, "annots.add", **note).result(TIMEOUT)
    panel.content_changed()
    qtbot.waitUntil(
        lambda: "unsaved edits since signing" in panel.signature_list.item(0).text(),
        timeout=TIMEOUT * 1000,
    )


def test_panel_appearance_with_a_drawn_signature(qtbot, client, sample_pdf, tmp_path, monkeypatch):
    from pdfchat.ui.tools import certificate

    picture = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 300, 100), True)
    picture.set_rect(picture.irect, (10, 20, 140, 255))
    png = picture.tobytes("png")
    info = client.open(sample_pdf).result(TIMEOUT)
    _host, panel = make_panel(qtbot, client, info, tmp_path)
    draw = panel.appearance_box.findText("Draw a New Signature…")

    monkeypatch.setattr(
        certificate.SignatureDialog, "get_signature", staticmethod(lambda p=None: None)
    )
    panel.appearance_box.setCurrentIndex(draw)
    panel.appearance_box.activated.emit(draw)
    assert panel.appearance() == ("name", None), "cancelled: back to the previous choice"

    monkeypatch.setattr(
        certificate.SignatureDialog, "get_signature", staticmethod(lambda p=None: png)
    )
    panel.appearance_box.setCurrentIndex(draw)
    panel.appearance_box.activated.emit(draw)
    assert panel.appearance() == ("drawn", None)
    assert panel.appearance_image() == png

    saved = panel.store.save(png)
    panel._fill_appearances()
    assert panel.appearance() == ("saved", saved), "saved signatures come first"


def test_panel_asks_for_the_password_of_a_protected_document(
    qtbot, client, engine, encrypted_pdf, tmp_path, monkeypatch, digital_id
):
    info = engine.open(str(encrypted_pdf), "user-pw")
    path = sign(
        engine, info.doc_id, tmp_path / "signed.pdf", digital_id, page=0, rect=RECT,
        document_password="user-pw",
    )  # fmt: skip
    opened = client.open(path, "user-pw").result(TIMEOUT)
    host, panel = make_panel(qtbot, client, opened, tmp_path)
    qtbot.waitUntil(lambda: panel.signature_list.count() == 1, timeout=TIMEOUT * 1000)
    locked = panel.signature_list.item(0)
    assert locked.text().startswith("Password protected")
    answer(monkeypatch, "user-pw")
    panel._item_clicked(locked)
    qtbot.waitUntil(
        lambda: (
            panel.signature_list.count() == 1
            and panel.signature_list.item(0).text().startswith("Ada Lovelace")
        ),
        timeout=TIMEOUT * 1000,
    )
    assert not host.errors


def test_tool_is_discovered():
    from pdfchat.ui.tools import discover

    spec = next(tool for tool in discover() if tool.id == "certificate")
    assert (spec.title, spec.icon, spec.category) == ("Use a certificate", "lock", "Review & sign")


def test_checking_signatures_leaves_a_protected_document_saveable(
    engine, encrypted_pdf, tmp_path, digital_id
):
    info = engine.open(str(encrypted_pdf), "user-pw")
    path = sign(
        engine,
        info.doc_id,
        tmp_path / "signed.pdf",
        digital_id,
        page=0,
        rect=RECT,
        document_password="user-pw",
    )
    signed = engine.open(path, "user-pw")
    run(engine, signed.doc_id, "certify.list", document_password="user-pw")
    run(engine, signed.doc_id, "annots.add", page=0, kind="rect", rect=(300, 300, 360, 340))
    engine.save(signed.doc_id)
    with pymupdf.open(path) as saved:
        assert saved.needs_pass and saved.authenticate("user-pw")
        assert not saved.is_repaired
        assert "Secret content" in saved[0].get_text(), "the page content survives the save"
        assert "Square" in [annot.type[1] for annot in saved[0].annots()]
    [(_, status)] = validate(path, password="user-pw")
    assert status.intact, "an incremental save keeps the signature valid"
