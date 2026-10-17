"""Add-ons: choosing accelerators, the installer's steps, the OCR helper protocol and the dialog."""

import hashlib
import http.server
import io
import json
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import httpx
import pymupdf
import pytest

from pdfchat.core import addons, ocr_helper
from pdfchat.ui.addons import AddonInstaller, AddonsDialog, addon_events, running_job

TIMEOUT_MS = 10_000
WINDOWS = addons.Machine("Windows", "x86_64", ("NVIDIA GeForce RTX 3090",))
LANGUAGES = ["ch", "de", "en"]
NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


@pytest.fixture(autouse=True)
def data_dir(monkeypatch, tmp_path) -> Path:
    """Each test gets its own, empty data folder."""
    folder = tmp_path / "data"
    monkeypatch.setenv("PDFCHAT_DATA_DIR", str(folder))
    return folder


def ok(accelerator: str, seconds: float) -> dict:
    providers = {"directml": "DmlExecutionProvider", "cpu": "CPUExecutionProvider"}
    return {
        "accelerator": accelerator,
        "ok": True,
        "providers": [providers.get(accelerator, "CPUExecutionProvider")],
        "seconds": seconds,
        "text": "Scanned pages become searchable",
        "error": "",
    }


def failed(accelerator: str, error: str) -> dict:
    return {"accelerator": accelerator, "ok": False, "error": error}


class FakeInstaller:
    """Stands in for the network and for uv: serves a uv archive, plays uv's output, and answers
    the helper's self-test with ``results`` (no output at all when ``crash`` is in the list of
    accelerators tried)."""

    def __init__(self, results: list[dict] | None = None, crash: str = "") -> None:
        self.results = results or [ok("directml", 0.2), ok("cpu", 1.0)]
        self.crash = crash
        self.downloads: list[str] = []
        self.commands: list[list[str]] = []
        self.environments: list[dict] = []

    @staticmethod
    def archive(machine: addons.Machine = WINDOWS) -> bytes:
        target, extension = addons.uv_target(machine)
        buffer = io.BytesIO()
        if extension == "zip":
            with zipfile.ZipFile(buffer, "w") as bundle:
                bundle.writestr("uv.exe", b"fake uv")
        else:
            with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
                info = tarfile.TarInfo(f"uv-{target}/uv")
                info.size = 7
                bundle.addfile(info, io.BytesIO(b"fake uv"))
        return buffer.getvalue()

    def download(self, url, target, on_bytes, cancel) -> None:
        self.downloads.append(url)
        if cancel is not None and cancel.is_set():
            raise addons.InstallCancelled("Cancelled")
        data = self.archive()
        target.write_bytes(data)
        on_bytes(len(data) // 2, len(data))
        on_bytes(len(data), len(data))

    def run(self, command, *, env, cwd, on_line, cancel) -> int:
        self.commands.append(list(command))
        self.environments.append(env)
        if command[1] == "venv":
            python = addons.env_python(Path(command[2]).parent)
            python.parent.mkdir(parents=True)
            python.write_bytes(b"")
            on_line("Downloading cpython-3.12.14-windows-x86_64-none (download) (21.0MiB)")
            on_line(" Downloaded cpython-3.12.14-windows-x86_64-none (download)")
        elif command[1:3] == ["pip", "install"]:
            on_line("Downloading numpy (12.0MiB)")
            on_line("Downloading rapidocr (26.0MiB)")
            on_line(" Downloaded numpy")
            on_line(" Downloaded rapidocr")
            on_line("Installed 23 packages in 628ms")
        elif "self-test" in command:
            tried = command[command.index("self-test") + 1 :]
            if self.crash and self.crash in tried:
                on_line("Windows fatal exception: access violation")
                return 3
            report = {
                "results": [r for r in self.results if r["accelerator"] in tried],
                "languages": LANGUAGES,
                "onnxruntime": "1.24.4",
            }
            on_line("@@result " + json.dumps(report))
        return 0

    def install(self, preference: str = "auto", **options) -> dict:
        return addons.install(
            "ocr", preference, download=self.download, run=self.run, machine=WINDOWS, **options
        )


@pytest.fixture
def fake(monkeypatch) -> FakeInstaller:
    target, _extension = addons.uv_target(WINDOWS)
    digest = hashlib.sha256(FakeInstaller.archive()).hexdigest()
    monkeypatch.setitem(addons.UV_SHA256, target, digest)
    return FakeInstaller()


# Accelerators


CPU = "onnxruntime==1.31.0"


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        (WINDOWS, [("directml", "onnxruntime-directml==1.24.4"), ("cpu", CPU)]),
        (addons.Machine("Windows", "x86_64"), [("cpu", CPU)]),
        (addons.Machine("Windows", "arm64", ("Qualcomm Adreno",)), [("cpu", CPU)]),
        (addons.Machine("Darwin", "arm64"), [("coreml", CPU), ("cpu", CPU)]),
        (addons.Machine("Darwin", "x86_64"), [("cpu", "onnxruntime==1.23.2")]),
        (
            addons.Machine("Linux", "x86_64", nvidia_driver=590),
            [("cuda", "onnxruntime-gpu[cuda,cudnn]==1.31.0"), ("cpu", CPU)],
        ),
        (
            addons.Machine("Linux", "x86_64", nvidia_driver=550),
            [("cuda", "onnxruntime-gpu[cuda,cudnn]==1.26.0"), ("cpu", CPU)],
        ),
        (addons.Machine("Linux", "x86_64", nvidia_driver=470), [("cpu", CPU)]),
        (addons.Machine("Linux", "arm64"), [("cpu", CPU)]),
    ],
    ids=[
        "windows-gpu", "windows", "windows-arm", "mac-apple-silicon", "mac-intel",
        "linux-cuda13", "linux-cuda12", "linux-old-driver", "linux-arm",
    ],
)  # fmt: skip
def test_accelerators_follow_the_hardware(machine, expected):
    found = addons.accelerators("ocr", machine)
    assert [(a.id, a.packages[-1]) for a in found] == expected
    assert all(a.packages[0] == "rapidocr==3.10.0" for a in found)
    assert addons.resolve("ocr", "auto", machine).id == expected[0][0]
    assert addons.resolve("ocr", "cpu", machine).id == "cpu"
    for accelerator in found:  # CUDA brings NVIDIA's libraries along, and says so
        assert (accelerator.download_mb > 1000) == (accelerator.id == "cuda")
        assert accelerator.summary == f"RapidOCR {accelerator.where}"


@pytest.mark.parametrize(
    "machine",
    [addons.Machine("Linux", "x86_64", musl=True), addons.Machine("FreeBSD", "x86_64")],
    ids=["alpine", "freebsd"],
)
def test_unsupported_systems_get_a_clear_message(machine):
    with pytest.raises(addons.AddonError, match="isn't available"):
        addons.accelerators("ocr", machine)
    with pytest.raises(addons.AddonError, match="isn't available on this computer"):
        addons.resolve("ocr", "cuda", WINDOWS)


def test_hardware_probes_read_drivers_and_skip_virtual_adapters():
    kernel = "NVRM version: NVIDIA UNIX x86_64 Kernel Module  550.54.14  Thu Feb 22 01:44 UTC"
    open_module = "NVRM version: NVIDIA UNIX Open Kernel Module for x86_64  580.65.06  Release"
    assert addons.driver_version(kernel) == 550
    assert addons.driver_version(open_module) == 580
    assert addons.driver_version("590.12.01\n") == 590
    assert addons.driver_version("NVIDIA-SMI has failed") is None
    names = [
        "Parsec Virtual Display Adapter",
        "Intel(R) UHD Graphics 770",
        "Microsoft Basic Display Adapter",
        "NVIDIA GeForce RTX 3090",
    ]
    assert addons.usable_adapters(names) == ["Intel(R) UHD Graphics 770", "NVIDIA GeForce RTX 3090"]
    machine = addons.this_machine()
    assert machine.system in ("Windows", "Darwin", "Linux") and machine.arch in ("x86_64", "arm64")


def test_every_platform_gets_a_pinned_uv_build():
    cases = {
        WINDOWS: ("x86_64-pc-windows-msvc", "zip"),
        addons.Machine("Windows", "arm64"): ("aarch64-pc-windows-msvc", "zip"),
        addons.Machine("Darwin", "arm64"): ("aarch64-apple-darwin", "tar.gz"),
        addons.Machine("Darwin", "x86_64"): ("x86_64-apple-darwin", "tar.gz"),
        addons.Machine("Linux", "x86_64"): ("x86_64-unknown-linux-gnu", "tar.gz"),
        addons.Machine("Linux", "arm64", musl=True): ("aarch64-unknown-linux-musl", "tar.gz"),
    }
    for machine, expected in cases.items():
        assert addons.uv_target(machine) == expected
        assert len(addons.UV_SHA256[expected[0]]) == 64
    with pytest.raises(addons.AddonError, match="riscv64"):
        addons.uv_target(addons.Machine("Linux", "riscv64"))


# Commands and environments


def test_commands_use_uvs_own_python_and_pinned_wheels(tmp_path):
    uv, folder = tmp_path / "uv.exe", tmp_path / "ocr"
    assert addons.venv_command(uv, folder) == [
        str(uv), "venv", str(folder / "env"), "--python", addons.PYTHON,
        "--python-preference", "only-managed", "--no-project",
    ]  # fmt: skip
    command = addons.install_command(uv, folder, ("rapidocr==3.10.0", CPU))
    assert command[:5] == [str(uv), "pip", "install", "--python", str(addons.env_python(folder))]
    assert command[5:9] == ["--only-binary", ":all:", "--exclude-newer", addons.EXCLUDE_NEWER]
    assert command[9:] == ["rapidocr==3.10.0", CPU]


def test_environments_stay_inside_the_addon_folder(monkeypatch, data_dir):
    monkeypatch.setenv("VIRTUAL_ENV", str(data_dir / "elsewhere"))
    monkeypatch.setenv("PYTHONPATH", str(data_dir / "elsewhere"))
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    proxies = {"https": "http://proxy.example:8080", "ftp": "ftp://proxy.example"}
    monkeypatch.setattr(addons.urllib.request, "getproxies", lambda: proxies)
    folder = addons.addon_dir("ocr")
    environment = addons.uv_environment(folder)
    assert environment["UV_PYTHON_INSTALL_DIR"] == str(folder / "python")
    assert environment["UV_CACHE_DIR"] == str(data_dir / "addons" / ".cache")
    assert environment["UV_NO_CONFIG"] == "1" and environment["UV_SYSTEM_CERTS"] == "1"
    assert environment["UV_PYTHON_PREFERENCE"] == "only-managed"
    assert environment["HTTPS_PROXY"] == "http://proxy.example:8080"
    assert "FTP_PROXY" not in environment and "VIRTUAL_ENV" not in environment
    helper = addons.helper_environment()
    assert helper["PYTHONNOUSERSITE"] == "1" and "PYTHONPATH" not in helper


# Installing


def test_install_gets_uv_builds_the_environment_and_records_the_accelerator(data_dir, fake):
    events: list[addons.Progress] = []
    manifest = fake.install(progress=events.append)
    folder = data_dir / "addons" / "ocr"
    uv = data_dir / "addons" / ".tools" / f"uv-{addons.UV_VERSION}" / "uv.exe"
    url = addons.UV_URL.format(
        version=addons.UV_VERSION, target="x86_64-pc-windows-msvc", extension="zip"
    )
    assert fake.downloads == [url] and uv.read_bytes() == b"fake uv"
    packages = ("rapidocr==3.10.0", "onnxruntime-directml==1.24.4")
    assert fake.commands[0] == addons.venv_command(uv, folder)
    assert fake.commands[1] == addons.install_command(uv, folder, packages)
    helper = folder / "ocr_helper.py"
    assert fake.commands[2][1:] == [str(helper), "self-test", "directml", "cpu"]
    assert helper.read_text(encoding="utf-8") == Path(ocr_helper.__file__).read_text("utf-8")
    assert fake.environments[0]["UV_PYTHON_INSTALL_DIR"] == str(folder / "python")
    assert manifest["accelerator"] == "directml" and manifest["note"] == ""
    assert manifest["summary"] == "RapidOCR on your graphics card (DirectML)"
    assert manifest["packages"] == list(packages) and manifest["languages"] == LANGUAGES
    assert (
        manifest["disk_bytes"] == addons.disk_usage("ocr") - (folder / "addon.json").stat().st_size
    )
    assert addons.manifest("ocr") == manifest
    fractions = [event.fraction for event in events if event.fraction is not None]
    assert fractions == sorted(fractions) and fractions[-1] == 1.0
    assert list(dict.fromkeys(event.message for event in events)) == [
        "Downloading the installer…",
        "Downloading Python…",
        "Downloading the engine…",
        "Testing DirectML on this computer…",
        "Installed",
    ]
    assert any(event.detail.endswith(" MB") for event in events)  # bytes of the download
    assert any(event.detail == "Downloaded numpy" for event in events)  # uv's own lines
    assert not (data_dir / "addons" / ".cache").exists()

    fake.install("cpu")  # reinstalling reuses the verified uv
    assert len(fake.downloads) == 1
    assert addons.manifest("ocr")["accelerator"] == "cpu"
    assert fake.commands[-1][-2:] == ["self-test", "cpu"]


@pytest.mark.parametrize(
    ("preference", "results", "chosen", "note"),
    [
        ("auto", [failed("directml", "DmlExecutionProvider wasn't used"), ok("cpu", 1.0)],
         "cpu", "DirectML didn't work here (DmlExecutionProvider wasn't used)"),
        ("auto", [ok("directml", 2.0), ok("cpu", 0.5)], "cpu", "slower than the CPU"),
        ("directml", [ok("directml", 2.0), ok("cpu", 0.5)], "directml", ""),
    ],
    ids=["device-fails", "device-slower", "device-chosen"],
)  # fmt: skip
def test_the_smoke_test_decides_what_runs(fake, preference, results, chosen, note):
    fake.results = results
    manifest = fake.install(preference)
    assert manifest["accelerator"] == chosen and note in manifest["note"]
    assert manifest["requested"] == preference
    assert manifest["summary"] == next(
        a.summary for a in addons.accelerators("ocr", WINDOWS) if a.id == chosen
    )


def test_a_device_that_crashes_the_test_falls_back_to_the_cpu(fake):
    fake.crash = "directml"
    manifest = fake.install()
    assert manifest["accelerator"] == "cpu"
    assert "exit code 3" in manifest["note"] and "access violation" in manifest["note"]
    tried = [c[c.index("self-test") + 1 :] for c in fake.commands if "self-test" in c]
    assert tried == [["directml", "cpu"], ["cpu"]]


def test_an_engine_that_doesnt_run_isnt_left_behind(data_dir, fake):
    fake.results = [failed("directml", "no device"), failed("cpu", "DLL load failed")]
    with pytest.raises(addons.AddonError, match="DLL load failed"):
        fake.install()
    assert not (data_dir / "addons" / "ocr").exists() and addons.manifest("ocr") is None


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (httpx.ConnectError("no route to host"), "connect to the internet"),
        (
            httpx.HTTPStatusError(
                "missing", request=httpx.Request("GET", "https://x"), response=httpx.Response(404)
            ),
            "HTTP 404",
        ),
        (OSError(28, "No space left on device"), "free disk space"),
    ],
    ids=["offline", "missing", "disk-full"],
)
def test_download_problems_become_clear_messages(data_dir, fake, error, message):
    def download(url, target, on_bytes, cancel):
        raise error

    with pytest.raises(addons.AddonError, match=message):
        addons.install("ocr", download=download, run=fake.run, machine=WINDOWS)
    assert not (data_dir / "addons" / "ocr").exists()


def test_a_damaged_download_is_refused(monkeypatch, data_dir):
    monkeypatch.setitem(addons.UV_SHA256, "x86_64-pc-windows-msvc", "0" * 64)
    with pytest.raises(addons.AddonError, match="damaged"):
        FakeInstaller().install()
    assert not (data_dir / "addons" / ".tools" / f"uv-{addons.UV_VERSION}" / "uv.exe").exists()


def test_disk_space_is_checked_before_downloading(monkeypatch, fake):
    usage = SimpleNamespace(total=10**12, used=10**12, free=50_000_000)
    monkeypatch.setattr(addons.shutil, "disk_usage", lambda path: usage)
    with pytest.raises(addons.AddonError, match="about 510 MB, and 50 MB is free"):
        fake.install()
    assert fake.downloads == []


@pytest.mark.parametrize(
    ("lines", "message"),
    [
        (["error: Failed to install numpy", "  Caused by: No space left on device (os error 28)"],
         "enough free disk space"),
        (["error: Request failed after 3 retries", "  cause: error sending request for url",
          "  cause: tcp connect error"], "Check your internet connection"),
        (["error: No solution found when resolving dependencies",
          "  cause: onnxruntime has no wheels with a matching platform tag"],
         "isn't available for this computer's system"),
        (["something unexpected happened"], "stopped with an error: something unexpected"),
    ],
    ids=["disk-full", "offline", "no-wheels", "other"],
)  # fmt: skip
def test_uv_failures_are_explained(lines, message):
    assert message in addons._uv_error(lines, 2)


def test_cancelling_removes_what_was_started(data_dir, fake):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(addons.InstallCancelled):
        fake.install(cancel=cancel)
    assert not (data_dir / "addons" / "ocr").exists()


def test_a_running_program_stops_when_cancelled(tmp_path):
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    lines: list[str] = []
    started = time.monotonic()
    script = "import time; print('working', flush=True); time.sleep(60)"
    with pytest.raises(addons.InstallCancelled):
        addons.run_process(
            [sys.executable, "-c", script],
            env=addons.helper_environment(),
            cwd=tmp_path,
            on_line=lines.append,
            cancel=cancel,
        )
    assert time.monotonic() - started < 20 and lines == ["working"]
    code = addons.run_process(
        [sys.executable, "-c", "print('a'); print('b'); raise SystemExit(3)"],
        env=addons.helper_environment(),
        cwd=tmp_path,
        on_line=lines.append,
    )
    assert code == 3 and lines[1:] == ["a", "b"]


def test_remove_and_repair(data_dir, fake):
    fake.install("cpu")
    repaired = addons.repair("ocr", download=fake.download, run=fake.run, machine=WINDOWS)
    assert repaired["requested"] == "cpu" and repaired["packages"][-1] == CPU
    assert addons.disk_usage("ocr") > 0
    addons.remove("ocr")
    assert addons.manifest("ocr") is None and not (data_dir / "addons" / "ocr").exists()
    assert not (data_dir / "addons" / ".tools").exists()  # nothing left that needs uv
    addons.remove("ocr")  # removing twice is fine
    with pytest.raises(addons.AddonError, match="no add-on called"):
        addons.addon_dir("nonsense")


@pytest.fixture
def web_server(monkeypatch):
    data = bytes(range(256)) * 4096

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            for start in range(0, len(data), 65536):
                self.wfile.write(data[start : start + 65536])

        def log_message(self, *args) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(addons, "_system_proxies", dict)
    yield f"http://127.0.0.1:{server.server_port}/uv.zip", data
    server.shutdown()


def test_downloads_stream_with_progress_and_stop_when_cancelled(web_server, tmp_path):
    url, data = web_server
    seen: list[tuple[int, int | None]] = []
    target = tmp_path / "uv.zip"
    addons.download_file(url, target, lambda done, total: seen.append((done, total)))
    assert target.read_bytes() == data and seen[-1] == (len(data), len(data)) and len(seen) > 2
    cancel = threading.Event()

    def stop_soon(done: int, total: int | None) -> None:
        cancel.set()

    with pytest.raises(addons.InstallCancelled):
        addons.download_file(url, tmp_path / "again.zip", stop_soon, cancel)


# The helper


def test_messages_round_trip_and_damage_is_noticed():
    stream = io.BytesIO()
    ocr_helper.write_message(stream, {"op": "recognize", "width": 3}, b"\x00\x01\x02")
    ocr_helper.write_message(stream, {"op": "quit"})
    stream.seek(0)
    assert ocr_helper.read_message(stream) == ({"op": "recognize", "width": 3}, b"\x00\x01\x02")
    assert ocr_helper.read_message(stream) == ({"op": "quit"}, b"")
    assert ocr_helper.read_message(stream) is None
    with pytest.raises(ocr_helper.ProtocolError):
        ocr_helper.read_message(io.BytesIO(stream.getvalue()[:10]))
    with pytest.raises(ocr_helper.ProtocolError):
        ocr_helper.read_message(io.BytesIO(ocr_helper.LENGTH.pack(ocr_helper.MAX_HEADER + 1)))


def test_frozen_builds_get_the_helper_as_bytecode(monkeypatch, tmp_path):
    source = addons.write_helper(tmp_path / "source")
    assert source.name == "ocr_helper.py"
    written = source.stat().st_mtime_ns
    addons.write_helper(tmp_path / "source")  # unchanged: not rewritten
    assert source.stat().st_mtime_ns == written
    monkeypatch.setattr(ocr_helper.__spec__.loader, "get_source", lambda name: None)
    compiled = addons.write_helper(tmp_path / "frozen")
    assert compiled.name == "ocr_helper.pyc"
    version = subprocess.run(
        [sys.executable, str(compiled), "version"],
        capture_output=True,
        text=True,
        timeout=60,
        env=addons.helper_environment(),
        creationflags=NO_WINDOW,
    )
    assert version.stdout.strip() == str(ocr_helper.PROTOCOL)


def test_the_helper_recognizes_a_page_over_its_pipes(corpus, tmp_path):
    pytest.importorskip("rapidocr")
    helper = addons.write_helper(tmp_path)
    process = subprocess.Popen(
        [sys.executable, str(helper), "serve", "--accelerator", "cpu"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=addons.helper_environment(),
        creationflags=NO_WINDOW,
    )
    try:
        ocr_helper.write_message(process.stdin, {"op": "ping"})
        assert ocr_helper.read_message(process.stdout)[0]["protocol"] == ocr_helper.PROTOCOL
        with pymupdf.open(corpus["scanned-image-only"]) as doc:
            pixmap = doc[0].get_pixmap(dpi=150, colorspace=pymupdf.csGRAY)
        size = {"width": pixmap.width, "height": pixmap.height}
        request = {"op": "recognize", "language": "en", **size}
        ocr_helper.write_message(process.stdin, request, pixmap.samples)
        reply, _payload = ocr_helper.read_message(process.stdout)
        assert reply["ok"] and reply["txts"][0] == "Scanned page 1"
        assert len(reply["boxes"]) == len(reply["words"]) == len(reply["txts"])
        assert [word[0] for word in reply["words"][0]] == ["Scanned", "page", "1"]
        ocr_helper.write_message(process.stdin, {"op": "nonsense"})
        assert "Unknown request" in ocr_helper.read_message(process.stdout)[0]["error"]
        ocr_helper.write_message(process.stdin, {"op": "quit"})
        assert ocr_helper.read_message(process.stdout)[0]["ok"]
        assert process.wait(timeout=30) == 0
    finally:
        if process.poll() is None:
            process.kill()


def test_the_helper_self_test_reports_what_ran(tmp_path):
    pytest.importorskip("rapidocr")
    lines: list[str] = []
    code = addons.run_process(
        [sys.executable, str(addons.write_helper(tmp_path)), "self-test", "cpu"],
        env=addons.helper_environment(),
        cwd=tmp_path,
        on_line=lines.append,
    )
    result = json.loads(next(line for line in lines if line.startswith("@@result "))[9:])
    assert code == 0 and result["results"][0]["ok"], result
    assert result["results"][0]["providers"][0] == "CPUExecutionProvider"
    assert "searchable" in result["results"][0]["text"] and "en" in result["languages"]


# The dialog and the installer widget


class FakeEngine:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def run(self, doc_id, name, **kwargs) -> Future:
        self.calls.append(name)
        future: Future = Future()
        future.set_result(None)
        return future


class UiInstall:
    """Replaces addons.install for widget tests: reports progress, then waits for ``gate``."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.gate.set()
        self.error = ""
        self.calls: list[tuple[str, str]] = []

    def __call__(self, addon_id, preference="auto", *, progress=None, cancel=None, **_):
        self.calls.append((addon_id, preference))
        progress(addons.Progress("Downloading the engine…", 0.5, "Downloaded numpy"))
        while not self.gate.wait(0.02):
            if cancel.is_set():
                raise addons.InstallCancelled("Cancelled")
        if self.error:
            raise addons.AddonError(self.error)
        folder = addons.addon_dir(addon_id)
        python = addons.env_python(folder)
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_bytes(b"x" * 2_000_000)
        manifest = {
            "id": addon_id,
            "requested": preference,
            "accelerator": "directml",
            "summary": "RapidOCR on your graphics card (DirectML)",
            "note": "",
            "languages": LANGUAGES,
            "disk_bytes": addons.disk_usage(addon_id),
        }
        (folder / addons.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
        return manifest


@pytest.fixture
def ui_install(monkeypatch) -> UiInstall:
    monkeypatch.setattr(addons, "this_machine", lambda: WINDOWS)
    fake = UiInstall()
    monkeypatch.setattr(addons, "install", fake)
    return fake


def test_dialog_installs_and_removes_the_engine(qtbot, ui_install):
    engine = FakeEngine()
    dialog = AddonsDialog(engine=engine)
    qtbot.addWidget(dialog)
    dialog.show()
    card = dialog.installers["ocr"]
    assert card.title.text() == "Text recognition engine"
    assert card.status.text() == "Runs on your graphics card (DirectML). Downloads about 170 MB."
    combo = card.accelerator_combo
    assert [combo.itemText(i) for i in range(combo.count())] == [
        "Automatic (DirectML)",
        "DirectML · about 170 MB",
        "CPU only · about 150 MB",
    ]
    assert card.install_button.isVisible() and not card.remove_button.isVisible()
    card.install_button.click()
    qtbot.waitUntil(lambda: card.status.text().startswith("Installed"), timeout=TIMEOUT_MS)
    assert ui_install.calls == [("ocr", "auto")]
    assert card.status.text() == (
        "Installed — RapidOCR on your graphics card (DirectML) · 2 MB on disk"
    )
    assert card.remove_button.isVisible() and card.repair_button.isVisible()
    assert not card.install_button.isVisible() and engine.calls == []

    with qtbot.waitSignal(addon_events().changed, timeout=TIMEOUT_MS) as changed:
        card.remove_button.click()
    assert changed.args == ["ocr"]
    qtbot.waitUntil(card.install_button.isVisible, timeout=TIMEOUT_MS)
    assert engine.calls == ["ocr.release"]  # the engine stopped using it before removal
    assert addons.manifest("ocr") is None and not card.remove_button.isVisible()


def test_installers_share_a_job_and_report_cancel_and_failure(qtbot, ui_install):
    ui_install.gate.clear()
    installer = AddonInstaller("ocr")
    qtbot.addWidget(installer)
    installer.show()
    installer.accelerator_combo.setCurrentIndex(2)  # CPU only
    installer.install_button.click()
    qtbot.waitUntil(lambda: installer.progress_detail.text() == "Downloaded numpy")
    assert installer.progress.isVisible() and installer.progress.value() == 500
    assert installer.progress_label.text() == "Downloading the engine…"
    compact = AddonInstaller("ocr", compact=True)  # e.g. the Scan & OCR panel, opened later
    qtbot.addWidget(compact)
    compact.show()
    assert compact.busy() and compact.progress_label.text() == "Downloading the engine…"
    assert compact.title.text() == "Get the text recognition engine (about 170 MB)"
    assert running_job("ocr") is not None and ui_install.calls == [("ocr", "cpu")]

    installer.cancel_button.click()
    qtbot.waitUntil(lambda: not installer.busy() and not compact.busy(), timeout=TIMEOUT_MS)
    assert installer.error.text() == "Cancelled. Nothing was installed."
    assert installer.install_button.isVisible() and running_job("ocr") is None

    ui_install.error = "Couldn't connect to the internet to download the add-on."
    ui_install.gate.set()
    installer.install_button.click()
    qtbot.waitUntil(lambda: installer.error.text() == ui_install.error, timeout=TIMEOUT_MS)
    assert installer.error.isVisible() and installer.install_button.isVisible()


def test_unsupported_computers_cant_start_an_install(qtbot, monkeypatch):
    monkeypatch.setattr(addons, "this_machine", lambda: addons.Machine("FreeBSD", "x86_64"))
    installer = AddonInstaller("ocr")
    qtbot.addWidget(installer)
    installer.show()
    assert not installer.supported() and not installer.install_button.isEnabled()
    assert "isn't available for FreeBSD" in installer.status.text()
