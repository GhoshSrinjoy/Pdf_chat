import threading

import pytest

from helpers import ink
from pdfchat.core.engine import (
    DocumentOpenError,
    EngineCrashed,
    EngineError,
    InvalidPassword,
    PasswordRequired,
)
from pdfchat.core.worker import EngineClient

TIMEOUT = 60


@pytest.fixture
def client():
    with EngineClient() as client:
        yield client


def test_open_and_render_through_shared_memory(client, sample_pdf):
    info = client.open(sample_pdf).result(TIMEOUT)
    assert info.page_count == 3
    image = client.render(info.doc_id, 0, 1.0).result(TIMEOUT)
    assert (image.width, image.height) == (612, 792)
    assert ink(image.data) > 0.01
    assert "Sample page 3" in client.page_text(info.doc_id, 2).result(TIMEOUT)
    assert len(client.outline(info.doc_id).result(TIMEOUT)) == 3


@pytest.mark.parametrize(
    "options", [{"slot_size": 1024}, {"slot_count": 0}], ids=["oversized", "no-shm"]
)
def test_renders_fall_back_to_the_pipe(sample_pdf, options):
    with EngineClient(**options) as client:
        info = client.open(sample_pdf).result(TIMEOUT)
        image = client.render(info.doc_id, 0, 1.0).result(TIMEOUT)
        assert len(image.data) == image.stride * image.height
        assert ink(image.data) > 0.01


def test_many_concurrent_requests_recycle_slots(client, sample_pdf):
    info = client.open(sample_pdf).result(TIMEOUT)
    futures = []
    lock = threading.Lock()

    def submit():
        for index in range(10):
            future = client.render(info.doc_id, index % 3, 0.5)
            with lock:
                futures.append(future)

    threads = [threading.Thread(target=submit) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    images = [future.result(TIMEOUT) for future in futures]
    assert len(images) == 40
    assert all(ink(image.data) > 0.01 for image in images)


def test_errors_cross_the_process_boundary(client, sample_pdf, encrypted_pdf, tmp_path):
    with pytest.raises(PasswordRequired):
        client.open(encrypted_pdf).result(TIMEOUT)
    with pytest.raises(InvalidPassword):
        client.open(encrypted_pdf, "wrong").result(TIMEOUT)
    (tmp_path / "garbage.pdf").write_bytes(b"not a pdf")
    with pytest.raises(DocumentOpenError):
        client.open(tmp_path / "garbage.pdf").result(TIMEOUT)
    info = client.open(sample_pdf).result(TIMEOUT)
    with pytest.raises(EngineError, match="out of range"):
        client.render(info.doc_id, 99, 1.0).result(TIMEOUT)


def test_crash_fails_pending_requests_then_restarts_and_reopens(client, sample_pdf):
    info = client.open(sample_pdf).result(TIMEOUT)
    with pytest.raises(EngineCrashed):
        client._submit("crash_for_testing").result(TIMEOUT)
    image = client.render(info.doc_id, 1, 0.5).result(TIMEOUT)
    assert ink(image.data) > 0.01
    assert client.restarts == 1


def test_closed_documents_are_not_reopened_after_a_crash(client, sample_pdf):
    info = client.open(sample_pdf).result(TIMEOUT)
    client.close_document(info.doc_id).result(TIMEOUT)
    with pytest.raises(EngineCrashed):
        client._submit("crash_for_testing").result(TIMEOUT)
    with pytest.raises(EngineError, match="No open document"):
        client.render(info.doc_id, 0, 0.5).result(TIMEOUT)


def test_shutdown_is_idempotent_and_rejects_new_work(sample_pdf):
    client = EngineClient()
    client.open(sample_pdf).result(TIMEOUT)
    client.shutdown()
    client.shutdown()
    with pytest.raises(EngineError, match="shut down"):
        client.render(1, 0, 1.0).result(TIMEOUT)


def test_operations_undo_and_save_through_the_worker(client, sample_pdf, tmp_path):
    path = tmp_path / "work.pdf"
    path.write_bytes(sample_pdf.read_bytes())
    info = client.open(path).result(TIMEOUT)
    words = client.run(info.doc_id, "text.words", page=0).result(TIMEOUT)
    added = client.run(
        info.doc_id, "annots.add", page=0, kind="underline", rects=[words[0].rect]
    ).result(TIMEOUT)
    assert added.state.can_undo
    assert client.undo(info.doc_id).result(TIMEOUT).state.can_redo
    assert client.redo(info.doc_id).result(TIMEOUT).state.can_undo
    saved = client.save(info.doc_id).result(TIMEOUT)
    assert not saved.state.dirty
    assert len(client.pages(info.doc_id).result(TIMEOUT)) == 3
