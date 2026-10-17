"""Text recognition helper: runs RapidOCR inside the OCR add-on's own Python environment.

The installer copies this file into the add-on folder (see pdfchat.core.addons), and PDF Chat's
engine process starts it as ``python ocr_helper.py serve --accelerator directml``. Requests and
replies are length-prefixed messages on stdin and stdout: a 4-byte big-endian length and a JSON
header, then a 4-byte length and a binary payload (an 8-bit grayscale page image for
"recognize"). Anything the libraries print goes to stderr, so it can't corrupt the stream.

``python ocr_helper.py self-test directml cpu`` tries accelerators in turn on a generated page and
prints one line, ``@@result`` and JSON, saying which really ran on the device and how fast.

Only the standard library is imported at the top: the engine process imports this module for
the message format, and the add-on's packages (rapidocr, onnxruntime, numpy, Pillow) are loaded
only when recognition starts.
"""

import json
import os
import struct
import sys
import time

PROTOCOL = 1
RESULT_PREFIX = "@@result "
LENGTH = struct.Struct(">I")
MAX_HEADER = 16 * 1024 * 1024
MAX_PAYLOAD = 512 * 1024 * 1024
ACCELERATOR_PARAMS = {
    "cpu": {},
    "directml": {"EngineConfig.onnxruntime.use_dml": True},
    "coreml": {"EngineConfig.onnxruntime.use_coreml": True},
    "cuda": {"EngineConfig.onnxruntime.use_cuda": True},
}
DEVICE_PROVIDERS = {
    "directml": "DmlExecutionProvider",
    "coreml": "CoreMLExecutionProvider",
    "cuda": "CUDAExecutionProvider",
}
MAX_SIDE = 2000
TEST_TEXT = (
    "Scanned pages become searchable",
    "PDF Chat checks text recognition",
    "The quick brown fox jumps over",
    "the lazy dog 0123456789",
)


class ProtocolError(Exception):
    """The other side sent something that isn't a message."""


def write_message(stream, header: dict, payload: bytes | memoryview = b"") -> None:
    data = json.dumps(header, separators=(",", ":")).encode()
    stream.write(LENGTH.pack(len(data)) + data + LENGTH.pack(len(payload)))
    if payload:
        stream.write(payload)
    stream.flush()


def read_message(stream) -> tuple[dict, bytes] | None:
    """The next message, or None when the stream ended cleanly before one started."""
    prefix = _read_exact(stream, LENGTH.size, allow_eof=True)
    if prefix is None:
        return None
    size = LENGTH.unpack(prefix)[0]
    if size > MAX_HEADER:
        raise ProtocolError(f"header of {size} bytes")
    header = json.loads(_read_exact(stream, size))
    payload_size = LENGTH.unpack(_read_exact(stream, LENGTH.size))[0]
    if payload_size > MAX_PAYLOAD:
        raise ProtocolError(f"payload of {payload_size} bytes")
    return header, _read_exact(stream, payload_size)


def _read_exact(stream, size: int, allow_eof: bool = False):
    chunks, missing = [], size
    while missing:
        chunk = stream.read(missing)
        if not chunk:
            if allow_eof and missing == size:
                return None
            raise ProtocolError("the stream ended in the middle of a message")
        chunks.append(chunk)
        missing -= len(chunk)
    return b"".join(chunks)


# Recognition (needs the add-on's packages)


def make_engine(accelerator: str, language: str | None = None):
    """A RapidOCR engine using ``accelerator``; ONNX Runtime falls back to the CPU itself if
    the device can't be used."""
    if accelerator == "cuda":
        _preload_cuda()
    from rapidocr import RapidOCR

    params = {
        "Global.log_level": "error",
        "Global.max_side_len": MAX_SIDE,
        "Global.return_word_box": True,
        **ACCELERATOR_PARAMS[accelerator],
    }
    if accelerator == "coreml":  # keep compiled models next to this file, not in /tmp
        cache = os.path.join(os.path.dirname(os.path.abspath(__file__)), "coreml-cache")
        params["EngineConfig.onnxruntime.coreml_ep_cfg.ModelCacheDirectory"] = cache
    if language:
        params["Rec.lang_type"] = language
    return RapidOCR(params=params)


def _preload_cuda() -> None:
    """Load the CUDA and cuDNN libraries that came as Python packages, where ONNX Runtime
    wouldn't look for them by itself."""
    try:
        import onnxruntime

        onnxruntime.preload_dlls()
    except Exception as exc:  # the CUDA provider then fails to start and the CPU takes over
        print(f"Couldn't preload CUDA libraries: {exc}", file=sys.stderr)


def providers(engine) -> list[str]:
    """The execution providers the detection model really runs on, preferred first."""
    try:
        return list(engine.text_det.session.session.get_providers())
    except AttributeError:
        return []


def recognize(engine, image) -> dict:
    """RapidOCR's result for a grayscale image, as JSON-friendly lists."""
    result = engine(image)
    texts = list(getattr(result, "txts", None) or ())
    if not texts:
        return {"txts": [], "boxes": [], "scores": [], "words": []}
    words = getattr(result, "word_results", None) or ()
    return {
        "txts": [str(text) for text in texts],
        "boxes": [_points(box) for box in result.boxes],
        "scores": [float(score) for score in result.scores],
        "words": [
            [[str(text), float(score), _points(box)] for text, score, box in line] for line in words
        ]
        if len(words) == len(texts)
        else [],
    }


def _points(box) -> list[list[float]]:
    return [[float(point[0]), float(point[1])] for point in box]


def serve(accelerator: str) -> int:
    """Answer requests until stdin closes."""
    requests, replies = _protocol_streams()
    engine, engine_language = None, ""
    while True:
        message = read_message(requests)
        if message is None:
            return 0
        header, payload = message
        operation = header.get("op")
        try:
            if operation == "recognize":
                language = header.get("language") or ""
                if engine is None or language != engine_language:
                    engine = None  # one set of models in memory at a time
                    engine, engine_language = make_engine(accelerator, language or None), language
                import numpy

                shape = (int(header["height"]), int(header["width"]))
                image = numpy.frombuffer(payload, dtype=numpy.uint8).reshape(shape)
                reply = {"ok": True, **recognize(engine, image)}
            elif operation == "ping":
                reply = {"ok": True, "protocol": PROTOCOL, "accelerator": accelerator}
                if engine is not None:
                    reply["providers"] = providers(engine)
            elif operation == "quit":
                write_message(replies, {"ok": True})
                return 0
            else:
                reply = {"ok": False, "error": f"Unknown request {operation!r}"}
        except Exception as exc:
            reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        write_message(replies, reply)


def _protocol_streams():
    """Binary stdin and a private duplicate of stdout; the real stdout then points at stderr."""
    replies = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    sys.stdout = sys.stderr
    return sys.stdin.buffer, replies


def self_test(candidates: list[str]) -> dict:
    """Recognize a generated page with each accelerator in turn: whether it ran on its device
    and found the text, and the seconds a page took once warmed up."""
    import numpy

    image = numpy.asarray(_test_image())
    results = []
    for accelerator in candidates:
        try:
            engine = make_engine(accelerator)
            engine(image)  # the first run also loads the models and compiles for the device
            started = time.perf_counter()
            found = " ".join(recognize(engine, image)["txts"])
            seconds = time.perf_counter() - started
            used = providers(engine)
            device = DEVICE_PROVIDERS.get(accelerator)
            on_device = device is None or used[:1] == [device]
            error = "" if on_device else f"{device} wasn't used ({', '.join(used) or 'none'})"
            if not found:
                error = error or "no text was found on the test page"
            results.append(
                {
                    "accelerator": accelerator,
                    "ok": not error,
                    "providers": used,
                    "seconds": round(seconds, 3),
                    "text": found[:120],
                    "error": error,
                }
            )
            del engine
        except Exception as exc:
            results.append({"accelerator": accelerator, "ok": False, "error": f"{exc}"[:500]})
    return {"results": results, **_runtime_facts()}


def _runtime_facts() -> dict:
    facts: dict = {"languages": []}
    try:
        import onnxruntime

        facts["onnxruntime"] = onnxruntime.__version__
        facts["available"] = list(onnxruntime.get_available_providers())
        from rapidocr import RapidOCR

        rec = make_engine("cpu").cfg.Rec
        listed = RapidOCR.list_supported_langs("rec", rec.ocr_version, rec.model_type)
        facts["languages"] = [str(code) for code in listed if code not in ("french", "german")]
    except Exception as exc:
        facts["facts_error"] = f"{exc}"[:300]
    return facts


def _test_image():
    """A page-like grayscale image with a few lines of large text."""
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("L", (1240, 900), 255)
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.load_default(size=44)
    except TypeError:  # Pillow before 10.1 has only a small bitmap font
        font = ImageFont.load_default()
    for number, line in enumerate(TEST_TEXT * 2):
        draw.text((80, 70 + number * 95), line, fill=0, font=font)
    return image


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "serve" and argv[1] == "--accelerator":
        return serve(argv[2] if len(argv) > 2 else "cpu")
    if argv and argv[0] == "self-test":
        report = self_test([a for a in argv[1:] if a in ACCELERATOR_PARAMS] or ["cpu"])
        print(RESULT_PREFIX + json.dumps(report), flush=True)
        return 0
    if argv and argv[0] == "version":
        print(PROTOCOL)
        return 0
    print("usage: ocr_helper.py serve --accelerator NAME | self-test NAME... | version")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
