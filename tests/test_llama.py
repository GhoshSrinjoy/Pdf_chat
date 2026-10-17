"""The built-in local AI: llama.cpp builds for each computer, the model catalog and its
recommendations, model downloads, the server's life and the chat provider (with a stand-in for
llama-server that answers over HTTP), the install's smoke test, and the add-on's dialog."""

import dataclasses
import hashlib
import http.server
import io
import itertools
import json
import threading
import zipfile
from pathlib import Path

import pytest
from PySide6.QtWidgets import QMessageBox

from pdfchat.core import addons
from pdfchat.core.ai import AIError, llama
from pdfchat.ui.addons import AddonsDialog, LocalAIInstaller, running_job

TIMEOUT_MS = 10_000
RTX_3090 = addons.Machine(
    "Windows", "x86_64", ("NVIDIA GeForce RTX 3090",), 610,
    memory_mb=32_768, gpu_memory_mb=24_576, vulkan=True,
)  # fmt: skip
LAPTOP = addons.Machine("Windows", "x86_64", memory_mb=16_384)
"""No graphics card llama.cpp can use: the CPU only."""
MODEL_DATA = bytes(range(256)) * 400
BIG_DATA = bytes(reversed(range(256))) * 300


@pytest.fixture(autouse=True)
def data_dir(monkeypatch, tmp_path) -> Path:
    """Each test gets its own, empty data folder, and no server outlives it."""
    folder = tmp_path / "data"
    monkeypatch.setenv("PDFCHAT_DATA_DIR", str(folder))
    yield folder
    llama.stop_server()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def catalog(monkeypatch) -> tuple[llama.Model, llama.Model]:
    """Two tiny models in place of the real catalog."""
    tiny = llama.Model(
        id="tiny", title="Tiny", note="Small.", publisher="Tests", repo="tests/tiny",
        revision="0" * 40, file="tiny.gguf", sha256=sha(MODEL_DATA), size=len(MODEL_DATA),
        memory_gb=4, gpu_gb=2, args=("--temp", "0.5"),
    )  # fmt: skip
    big = dataclasses.replace(
        tiny, id="big", title="Big", file="big.gguf", sha256=sha(BIG_DATA), size=len(BIG_DATA),
        memory_gb=64, gpu_gb=48, args=(),
    )  # fmt: skip
    monkeypatch.setattr(llama, "CATALOG", (tiny, big))
    monkeypatch.setattr(llama, "DEFAULT_MODEL", "tiny")
    return tiny, big


class Network:
    """Serves files by URL, continuing from what the target already holds; ``stop_at`` ends a
    download part way, as a cancellation would."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.requests: list[tuple[str, int]] = []
        self.stop_at: dict[str, int] = {}

    def download(self, url, target, on_bytes, cancel) -> None:
        data = self.files[url]
        have = target.stat().st_size if target.exists() else 0
        self.requests.append((url.rsplit("/", 1)[-1], have))
        with open(target, "ab") as handle:
            for start in range(have, len(data), 8192):
                if start >= self.stop_at.get(url, len(data)) or (cancel and cancel.is_set()):
                    self.stop_at.pop(url, None)
                    raise addons.InstallCancelled("Cancelled")
                chunk = data[start : start + 8192]
                handle.write(chunk)
                on_bytes(start + len(chunk), len(data))


class FakeProcess:
    _pids = itertools.count(4000)

    def __init__(self, server: http.server.HTTPServer | None, code: int | None = None) -> None:
        self.pid = next(self._pids)
        self.server = server
        self.code = code

    def poll(self) -> int | None:
        return self.code

    def terminate(self) -> None:
        if self.code is None:
            self.code = 0
            self.server.shutdown()
            self.server.server_close()

    kill = terminate

    def wait(self, timeout: float | None = None) -> int | None:
        return self.code


class FakeLlama:
    """Stands in for llama-server: listens on the port it's given and answers like the real
    one, writing the lines llama.cpp logs about where the model went."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.environments: list[dict[str, str]] = []
        self.processes: list[FakeProcess] = []
        self.chats: list[dict] = []
        self.speed = {"gpu": 150.0, "cpu": 15.0}
        self.loading = 1
        self.crash = False
        self.gpu_ignored = False

    def __call__(self, command, *, env, cwd, output) -> FakeProcess:
        self.commands.append(command)
        self.environments.append(env)

        def option(name: str) -> str | None:
            return command[command.index(name) + 1] if name in command else None

        cpu = option("--device") == "none"
        if self.crash:
            output.write(b"0.01.000 E llama_model_load: error loading model: out of memory\n")
            process = FakeProcess(None, code=1)
        else:
            if cpu or self.gpu_ignored:
                output.write(b"0.01.000 I load_tensors: CPU_Mapped model buffer size = 497 MiB\n")
            else:
                output.write(
                    b"0.00.600 I llama_prepare_model_devices: using device CUDA0 (NVIDIA "
                    b"GeForce RTX 3090) (0000:01:00.0) - 23332 MiB free\n"
                    b"0.01.000 I load_tensors:   CPU_Mapped model buffer size = 497.31 MiB\n"
                    b"0.01.000 I load_tensors:        CUDA0 model buffer size = 2571.63 MiB\n"
                )
            speed = self.speed["cpu" if cpu or self.gpu_ignored else "gpu"]
            port, key = int(option("--port")), env["LLAMA_API_KEY"]
            process = FakeProcess(self._serve(port, key, speed, option("--alias")))
        self.processes.append(process)
        return process

    def running(self) -> list[FakeProcess]:
        return [process for process in self.processes if process.poll() is None]

    def _serve(self, port: int, key: str, speed: float, alias: str) -> http.server.HTTPServer:
        fake, health = self, {"polls": 0}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                health["polls"] += 1
                if health["polls"] <= fake.loading:
                    self._json(503, {"error": {"code": 503, "message": "Loading model"}})
                else:
                    self._json(200, {"status": "ok"})

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.headers.get("Authorization") != f"Bearer {key}":
                    self._json(401, {"error": {"message": "Invalid API Key"}})
                elif self.path == "/completion":
                    tokens = body["n_predict"]
                    timings = {
                        "prompt_n": 12, "prompt_per_second": 10 * speed, "predicted_n": tokens,
                        "predicted_ms": tokens / speed * 1000, "predicted_per_second": speed,
                    }  # fmt: skip
                    self._json(200, {"content": "A press…", "timings": timings})
                else:
                    fake.chats.append({"path": self.path, **body})
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for text in ("The press", " came in 1440", " [p. 1]."):
                        chunk = {"model": alias, "choices": [{"delta": {"content": text}}]}
                        self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                    self.wfile.write(b"data: [DONE]\n\n")

            def _json(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args) -> None:
                pass

        server = http.server.ThreadingHTTPServer((llama.HOST, port), Handler)
        serve = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        serve.start()
        return server


@pytest.fixture
def fake_llama(monkeypatch) -> FakeLlama:
    fake = FakeLlama()
    monkeypatch.setattr(llama, "launch", fake)
    return fake


def installed(data_dir: Path, models=("tiny",), accelerator: str = "cuda") -> Path:
    """The local AI as an installation leaves it, without running one."""
    folder = data_dir / "addons" / llama.ADDON
    program = folder / "engine" / "llama-server.exe"
    program.parent.mkdir(parents=True)
    program.write_bytes(b"")
    (folder / "models").mkdir()
    for model_id in models:
        model = llama.find_model(model_id)
        (folder / "models" / model.file).write_bytes(b"gguf")
    manifest = {
        "id": llama.ADDON,
        "program": "engine/llama-server.exe",
        "accelerator": accelerator,
        "summary": "llama.cpp on your NVIDIA graphics card (CUDA)",
        "note": "",
        "disk_bytes": 1_000_000,
        "devices": [{"id": "CUDA0", "name": "NVIDIA GeForce RTX 3090", "memory_mb": 24575}],
        "test": [{"accelerator": "cuda", "ok": True, "devices": ["CUDA0"]}],
    }
    (folder / addons.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    return folder


# Builds


def files(accelerator: addons.Accelerator) -> list[str]:
    return [item.name for item in accelerator.files]


B = llama.LLAMA_BUILD


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        (RTX_3090, [
            ("cuda", [f"llama-{B}-bin-win-cuda-13.4-x64.zip",
                      "cudart-llama-bin-win-cuda-13.4-x64.zip"]),
            ("vulkan", [f"llama-{B}-bin-win-vulkan-x64.zip"]),
            ("cpu", [f"llama-{B}-bin-win-cpu-x64.zip"]),
        ]),
        (addons.Machine("Windows", "x86_64", ("NVIDIA GeForce GTX 1080 Ti",), 581, vulkan=True), [
            ("cuda", [f"llama-{B}-bin-win-cuda-12.4-x64.zip",
                      "cudart-llama-bin-win-cuda-12.4-x64.zip"]),
            ("vulkan", [f"llama-{B}-bin-win-vulkan-x64.zip"]),
            ("cpu", [f"llama-{B}-bin-win-cpu-x64.zip"]),
        ]),
        (addons.Machine("Windows", "x86_64", ("NVIDIA GeForce RTX 3060",), 512, vulkan=True), [
            ("vulkan", [f"llama-{B}-bin-win-vulkan-x64.zip"]),
            ("cpu", [f"llama-{B}-bin-win-cpu-x64.zip"]),
        ]),
        (addons.Machine("Windows", "x86_64", ("AMD Radeon RX 7800 XT",), vulkan=True), [
            ("vulkan", [f"llama-{B}-bin-win-vulkan-x64.zip"]),
            ("cpu", [f"llama-{B}-bin-win-cpu-x64.zip"]),
        ]),
        (LAPTOP, [("cpu", [f"llama-{B}-bin-win-cpu-x64.zip"])]),
        (addons.Machine("Windows", "arm64", ("Qualcomm(R) Adreno(TM) X1-85 GPU",), vulkan=True), [
            ("vulkan", [f"llama-{B}-bin-win-vulkan-arm64.zip"]),
            ("cpu", [f"llama-{B}-bin-win-cpu-arm64.zip"]),
        ]),
        (addons.Machine("Darwin", "arm64", memory_mb=16_384), [
            ("metal", [f"llama-{B}-bin-macos-arm64.tar.gz"]),
            ("cpu", [f"llama-{B}-bin-macos-arm64.tar.gz"]),
        ]),
        (addons.Machine("Darwin", "x86_64"), [("cpu", [f"llama-{B}-bin-macos-x64.tar.gz"])]),
        (addons.Machine("Linux", "x86_64", ("NVIDIA GeForce RTX 4090",), 590, vulkan=True), [
            ("cuda", [f"llama-{B}-bin-ubuntu-cuda-13.4-x64.tar.gz",
                      f"cudart-llama-{B}-bin-ubuntu-cuda-13.4-x64.tar.gz"]),
            ("vulkan", [f"llama-{B}-bin-ubuntu-vulkan-x64.tar.gz"]),
            ("cpu", [f"llama-{B}-bin-ubuntu-x64.tar.gz"]),
        ]),
        (addons.Machine("Linux", "x86_64", ("Tesla V100-PCIE-16GB",), 590), [
            ("cuda", [f"llama-{B}-bin-ubuntu-cuda-12.8-x64.tar.gz",
                      f"cudart-llama-{B}-bin-ubuntu-cuda-12.8-x64.tar.gz"]),
            ("cpu", [f"llama-{B}-bin-ubuntu-x64.tar.gz"]),
        ]),
        (addons.Machine("Linux", "x86_64", vulkan=True), [
            ("vulkan", [f"llama-{B}-bin-ubuntu-vulkan-x64.tar.gz"]),
            ("cpu", [f"llama-{B}-bin-ubuntu-x64.tar.gz"]),
        ]),
        (addons.Machine("Linux", "arm64", nvidia_driver=580), [
            ("cuda", [f"llama-{B}-bin-ubuntu-cuda-13.4-arm64.tar.gz",
                      f"cudart-llama-{B}-bin-ubuntu-cuda-13.4-arm64.tar.gz"]),
            ("cpu", [f"llama-{B}-bin-ubuntu-arm64.tar.gz"]),
        ]),
        (addons.Machine("Linux", "arm64", nvidia_driver=550), [
            ("cpu", [f"llama-{B}-bin-ubuntu-arm64.tar.gz"]),
        ]),
    ],
    ids=[
        "windows-rtx", "windows-pascal", "windows-old-driver", "windows-amd", "windows-cpu",
        "windows-arm", "mac-apple-silicon", "mac-intel", "linux-rtx", "linux-volta",
        "linux-amd", "linux-arm-cuda", "linux-arm-old-driver",
    ],
)  # fmt: skip
def test_builds_follow_the_hardware(machine, expected):
    found = llama.accelerators(machine)
    assert [(a.id, files(a)) for a in found] == expected
    assert addons.resolve(llama.ADDON, "auto", machine).id == expected[0][0]
    for accelerator in found:
        assert accelerator.download_mb == round(sum(i.size for i in accelerator.files) / 1e6)
        assert accelerator.summary == f"llama.cpp {accelerator.where}" and not accelerator.packages
        for item in accelerator.files:
            assert item.url == llama.RELEASE_URL.format(build=B, name=item.name)
            assert (item.sha256, item.size) == llama.RELEASE[item.name] and item.unpack
            assert item.path == llama.ENGINE
    cuda = next((a for a in found if a.id == "cuda"), None)
    if cuda is not None:  # NVIDIA's libraries come along, and the UI says so
        assert cuda.download_mb > 500 and cuda.files[1].title == "NVIDIA's CUDA libraries"


@pytest.mark.parametrize(
    "machine",
    [
        addons.Machine("Linux", "x86_64", musl=True),
        addons.Machine("FreeBSD", "x86_64"),
        addons.Machine("Linux", "riscv64"),
    ],
    ids=["alpine", "freebsd", "riscv"],
)
def test_unsupported_systems_get_a_clear_message(machine):
    with pytest.raises(addons.AddonError, match="isn't available"):
        llama.accelerators(machine)


def test_every_release_file_is_pinned():
    for name, (digest, size) in llama.RELEASE.items():
        assert B in name or name.startswith("cudart-llama-bin-win")
        assert len(digest) == 64 and int(digest, 16) and size > 10_000_000


# The catalog


def test_the_catalog_is_open_ungated_and_pinned():
    assert [model.id for model in llama.CATALOG] == [
        "qwen3.5-2b", "qwen3.5-4b", "gemma-4-12b", "gemma-4-26b-a4b",
    ]  # fmt: skip
    sizes = [model.size for model in llama.CATALOG]
    assert sizes == sorted(sizes)
    for model in llama.CATALOG:
        assert model.license == "Apache-2.0" and len(model.sha256) == 64
        assert len(model.revision) == 40 and model.file.endswith(".gguf")
        assert model.url == (
            f"https://huggingface.co/{model.repo}/resolve/{model.revision}/{model.file}"
        )
        assert model.download.path == f"models/{model.file}" and not model.download.unpack
        assert model.memory_gb > model.size / 1e9 and model.gpu_gb > model.size / 1e9
    default = llama.find_model(llama.DEFAULT_MODEL)
    assert 2e9 < default.size < 4e9 and default.memory_gb == 8 and default.cpu_ok


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        (addons.Machine("Windows", "x86_64", memory_mb=4_096), "qwen3.5-2b"),
        (addons.Machine("Windows", "x86_64", memory_mb=7_900), "qwen3.5-4b"),  # "8 GB"
        (LAPTOP, "qwen3.5-4b"),  # 12B is too slow on the CPU alone
        (addons.Machine("Linux", "x86_64", memory_mb=65_536), "gemma-4-26b-a4b"),  # experts
        (addons.Machine("Windows", "x86_64", ("RTX 3060",), memory_mb=16_384,
                        gpu_memory_mb=12_288), "gemma-4-12b"),
        (addons.Machine("Windows", "x86_64", ("RTX 4060",), memory_mb=8_192,
                        gpu_memory_mb=8_192), "qwen3.5-4b"),
        (RTX_3090, "gemma-4-26b-a4b"),
        (addons.Machine("Darwin", "arm64", memory_mb=8_192), "qwen3.5-4b"),
        (addons.Machine("Darwin", "arm64", memory_mb=16_384), "gemma-4-12b"),
        (addons.Machine("Darwin", "arm64", memory_mb=36_864), "gemma-4-26b-a4b"),
        (addons.Machine("Windows", "x86_64"), "qwen3.5-4b"),  # memory unknown
        (addons.Machine("Windows", "x86_64", memory_mb=2_048), "qwen3.5-2b"),  # nothing fits
    ],
    ids=[
        "4gb", "8gb", "16gb-cpu", "64gb-cpu", "12gb-card", "8gb-card", "24gb-card",
        "mac-8gb", "mac-16gb", "mac-36gb", "unknown", "2gb",
    ],
)  # fmt: skip
def test_the_recommendation_follows_memory(machine, expected):
    assert llama.recommended_model(machine).id == expected


def test_what_the_install_found_corrects_the_recommendation(data_dir):
    folder = installed(data_dir, ("qwen3.5-4b",))
    assert llama.hardware(LAPTOP).gpu_memory_mb == 24575  # the card llama.cpp used
    assert llama.recommended_model(LAPTOP).id == "gemma-4-26b-a4b"
    manifest = json.loads((folder / addons.MANIFEST).read_text(encoding="utf-8"))
    manifest["accelerator"] = "cpu"  # the card didn't work out
    (folder / addons.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    assert llama.recommended_model(RTX_3090).id == "gemma-4-26b-a4b"  # 32 GB, experts on CPU
    assert llama.hardware(RTX_3090).gpu_memory_mb == 0
    assert llama.install_files({"model": "qwen3.5-2b"}, LAPTOP)[0].title == "Qwen3.5 2B"
    assert llama.install_files({}, LAPTOP) == []  # a repair: a model is there already
    (folder / "models" / "Qwen3.5-4B-Q4_K_M.gguf").unlink()
    assert llama.install_files({}, LAPTOP)[0].path == "models/Qwen3.5-4B-Q4_K_M.gguf"


# Downloading models


def test_model_downloads_continue_and_are_checked(data_dir, catalog):
    tiny, _big = catalog
    network = Network({tiny.url: MODEL_DATA})
    network.stop_at[tiny.url] = 40_000
    with pytest.raises(addons.InstallCancelled):
        llama.download_model("tiny", download=network.download)
    assert llama.partial_bytes(tiny) == 40_960 and llama.installed_models() == []
    events: list[addons.Progress] = []
    path = llama.download_model("tiny", progress=events.append, download=network.download)
    assert network.requests == [("tiny.gguf", 0), ("tiny.gguf", 40_960)]
    assert path.read_bytes() == MODEL_DATA and llama.installed_models() == [tiny]
    assert llama.partial_bytes(tiny) == 0 and llama.models_disk_usage() == len(MODEL_DATA)
    assert [e.message for e in events][-3:] == [
        "Downloading Tiny…", "Checking Tiny…", "Downloaded",
    ]  # fmt: skip
    fractions = [e.fraction for e in events if e.fraction is not None]
    assert fractions[0] == 40_960 / len(MODEL_DATA) and fractions == sorted(fractions)
    assert fractions[-1] == 1.0
    llama.download_model("tiny", download=network.download)  # already there: nothing to do
    assert len(network.requests) == 2

    llama.delete_model("tiny")
    network.files[tiny.url] = b"x" * len(MODEL_DATA)
    with pytest.raises(addons.AddonError, match="Tiny was damaged"):
        llama.download_model("tiny", download=network.download)
    assert llama.installed_models() == [] and llama.partial_bytes(tiny) == 0
    with pytest.raises(addons.AddonError, match="no model called"):
        llama.download_model("nonsense")


def test_downloads_need_room(data_dir, catalog, monkeypatch):
    usage = type("Usage", (), {"total": 10**12, "used": 10**12, "free": 1_000})
    monkeypatch.setattr(addons.shutil, "disk_usage", lambda path: usage)
    with pytest.raises(addons.AddonError, match="enough free disk space"):
        llama.download_model("tiny", download=Network({}).download)


# The server


def test_the_server_starts_on_first_use_and_stops(data_dir, catalog, fake_llama, monkeypatch):
    tiny, big = catalog
    monkeypatch.setenv("LLAMA_ARG_CTX_SIZE", "512")  # the user's own settings don't apply
    folder = installed(data_dir, ("tiny", "big"))
    server = llama.running_server(tiny)
    assert server.alive() and server.base_url == f"http://127.0.0.1:{server.port}"
    command = fake_llama.commands[0]
    assert command[0] == str(folder / "engine" / "llama-server.exe")
    for flag, value in (
        ("--model", str(folder / "models" / "tiny.gguf")), ("--host", "127.0.0.1"),
        ("--port", str(server.port)), ("--ctx-size", str(llama.CONTEXT)), ("--parallel", "1"),
        ("--alias", "tiny"), ("--reasoning", "off"), ("--temp", "0.5"),
    ):  # fmt: skip
        assert command[command.index(flag) + 1] == value
    assert "--no-webui" in command and "--device" not in command  # llama.cpp picks the card
    assert server.api_key not in command  # the key goes in the environment, unseen by others
    environment = fake_llama.environments[0]
    assert environment["LLAMA_API_KEY"] == server.api_key
    assert "LLAMA_ARG_CTX_SIZE" not in environment
    assert llama.running_server(tiny) is server and len(fake_llama.commands) == 1

    other = llama.running_server(big)  # another model: the server restarts with it
    assert other is not server and not server.alive() and len(fake_llama.running()) == 1
    llama.delete_model("big")  # deleting the loaded model stops the server first
    assert not other.alive() and llama._server is None and fake_llama.running() == []
    llama.running_server(tiny)
    llama.stop_server()
    assert fake_llama.running() == [] and llama._server is None


def test_the_cpu_choice_keeps_the_model_off_the_graphics_card(data_dir, catalog, fake_llama):
    installed(data_dir, accelerator="cpu")
    llama.running_server(catalog[0])
    command = fake_llama.commands[0]
    assert command[command.index("--device") + 1] == "none"


def test_server_failures_are_explained(data_dir, catalog, fake_llama, tmp_path):
    tiny, big = catalog
    with pytest.raises(AIError, match="isn't installed"):
        llama.running_server(tiny)
    installed(data_dir)
    with pytest.raises(AIError, match="Big isn't downloaded"):
        llama.running_server(big)
    fake_llama.crash = True
    with pytest.raises(llama.ServerError, match=r"stopped while loading.*out of memory"):
        llama.running_server(tiny)
    fake_llama.crash = False
    fake_llama.loading = 10**6  # never ready
    program = data_dir / "addons" / llama.ADDON / "engine" / "llama-server.exe"
    server = llama.LlamaServer(program, tmp_path / "tiny.gguf", log=tmp_path / "server.log")
    with pytest.raises(llama.ServerError, match="took too long"):
        server.start(timeout=0.5)
    assert not server.alive()
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(addons.InstallCancelled):
        server.start(cancel)
    assert fake_llama.running() == []


def test_the_log_tells_where_the_model_went():
    log = (
        "0.00.619 I llama_prepare_model_devices: using device CUDA0 (NVIDIA GeForce RTX 3090) "
        "(0000:01:00.0) - 23332 MiB free\n"
        "0.00.957 I load_tensors: offloaded 33/33 layers to GPU\n"
        "0.00.957 I load_tensors:   CPU_Mapped model buffer size =   497.31 MiB\n"
        "0.00.957 I load_tensors:        CUDA0 model buffer size =  2571.63 MiB\n"
    )
    assert llama.offload(log) == (["CUDA0"], 2571.63)
    cpu_only = "load_tensors: offloaded 33/33 layers to GPU\nCPU_Mapped model buffer size = 497 MiB"
    assert llama.offload(cpu_only) == ([], 0)  # the "offloaded" line isn't to be trusted

    def run(command, *, env, cwd, on_line, cancel) -> int:
        assert command[1:] == ["--list-devices"]
        for line in (
            "Available devices:",
            "  CUDA0: NVIDIA GeForce RTX 3090 (24575 MiB, 23332 MiB free)",
            "  Vulkan1: Intel(R) UHD Graphics 770 (16276 MiB, 15508 MiB free)",
        ):
            on_line(line)
        return 0

    assert llama.list_devices(Path("llama-server"), run) == [
        {"id": "CUDA0", "name": "NVIDIA GeForce RTX 3090", "memory_mb": 24575, "free_mb": 23332},
        {"id": "Vulkan1", "name": "Intel(R) UHD Graphics 770", "memory_mb": 16276,
         "free_mb": 15508},
    ]  # fmt: skip


def test_servers_left_by_a_crashed_app_are_stopped(tmp_path, monkeypatch):
    killed: list[int] = []
    monkeypatch.setattr(llama, "_alive", lambda pid: pid in (111, 222, 333))
    monkeypatch.setattr(llama, "_program_of", lambda pid: "/x/engine/llama-server")
    monkeypatch.setattr(llama.os, "kill", lambda pid, sig: killed.append(pid))
    (tmp_path / "server-999.json").write_text(json.dumps({"pid": 111}))  # owner gone
    (tmp_path / "server-222.json").write_text(json.dumps({"pid": 333}))  # owner still running
    assert llama.end_stale_servers(tmp_path) == [111] and killed == [111]
    assert [p.name for p in tmp_path.iterdir()] == ["server-222.json"]


# The provider


def test_the_provider_appears_once_a_model_is_installed(data_dir, catalog):
    assert llama.local_providers(None) == []
    folder = installed(data_dir, models=())
    assert llama.local_providers(None) == []  # installed, but no model yet
    (folder / "models" / "big.gguf").write_bytes(b"gguf")
    (folder / "models" / "tiny.gguf").write_bytes(b"gguf")
    [provider] = llama.local_providers(None)
    assert (provider.id, provider.name, provider.local) == ("llamacpp", "On this computer", True)
    assert provider.list_models() == ["tiny", "big"] and provider.label("big") == "Big"
    assert provider.default_model == "tiny"  # big doesn't suit this computer
    roomy = addons.Machine("Windows", "x86_64", memory_mb=99_999)
    assert llama.preferred_model(roomy).id == "big"


def test_ai_settings_picks_the_provider_up(data_dir, catalog):
    ai_settings = pytest.importorskip("pdfchat.ui.ai_settings")
    sources = getattr(ai_settings, "PROVIDER_SOURCES", ())
    if ("pdfchat.core.ai.llama", "local_providers") not in sources:
        pytest.skip("this build of AI settings doesn't look for optional providers")
    installed(data_dir)
    store = ai_settings.KeyStore()
    assert "llamacpp" in [provider.id for provider in ai_settings.configured_providers(store)]


def test_the_provider_chats_through_the_server(data_dir, catalog, fake_llama):
    installed(data_dir)
    [provider] = llama.local_providers(None)
    messages = [{"role": "user", "content": "When was the press invented?"}]
    chunks = list(provider.stream(messages, "tiny", system="Answer from the document."))
    assert "".join(chunks) == "The press came in 1440 [p. 1]."
    [chat] = fake_llama.chats
    assert chat["path"] == "/v1/chat/completions" and chat["model"] == "tiny" and chat["stream"]
    assert chat["messages"][0] == {"role": "system", "content": "Answer from the document."}
    assert provider.base_url == f"{llama._server.base_url}/v1"
    llama.stop_server()  # a server that went away starts again with the next question
    assert list(provider.stream(messages, "tiny", system="Answer.")) == chunks
    assert len(fake_llama.commands) == 2
    with pytest.raises(AIError, match="isn't one of"):
        list(provider.stream(messages, "gpt-5", system=""))


# Installing: the smoke test


def engine_archive() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("llama-server.exe", b"MZ fake server")
        bundle.writestr("ggml-cuda.dll", b"cuda backend")
    return buffer.getvalue()


def runtime_archive() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("cudart64_13.dll", b"runtime")
    return buffer.getvalue()


@pytest.fixture
def release(monkeypatch, catalog, fake_llama) -> Network:
    """llama.cpp's release archives and the tiny models, served by a fake network."""
    tiny, big = catalog
    archives = {}
    for name in llama.RELEASE:
        data = runtime_archive() if name.startswith("cudart") else engine_archive()
        monkeypatch.setitem(llama.RELEASE, name, (sha(data), len(data)))
        archives[llama.RELEASE_URL.format(build=B, name=name)] = data
    return Network({**archives, tiny.url: MODEL_DATA, big.url: BIG_DATA})


def list_devices_run(command, *, env, cwd, on_line, cancel) -> int:
    on_line("  CUDA0: NVIDIA GeForce RTX 3090 (24575 MiB, 23332 MiB free)")
    return 0


def install(release: Network, preference: str = "auto", **options) -> dict:
    return addons.install(
        llama.ADDON, preference, options={"model": "tiny"}, download=release.download,
        run=list_devices_run, machine=RTX_3090, **options,
    )  # fmt: skip


def test_installing_tests_the_card_and_keeps_it_when_faster(data_dir, release, fake_llama):
    events: list[addons.Progress] = []
    manifest = install(release, progress=events.append)
    folder = data_dir / "addons" / llama.ADDON
    assert [name for name, _offset in release.requests] == [
        f"llama-{B}-bin-win-cuda-13.4-x64.zip", "cudart-llama-bin-win-cuda-13.4-x64.zip",
        "tiny.gguf",
    ]  # fmt: skip
    assert manifest["accelerator"] == "cuda" and manifest["note"] == ""
    assert manifest["summary"] == "llama.cpp on your NVIDIA graphics card (CUDA)"
    assert manifest["program"] == "engine/llama-server.exe"
    assert (folder / "engine" / "cudart64_13.dll").read_bytes() == b"runtime"
    assert manifest["devices"][0]["memory_mb"] == 24575 and manifest["llama_build"] == B
    gpu, cpu = manifest["test"]
    assert gpu["ok"] and gpu["devices"] == ["CUDA0"] and gpu["gpu_mb"] == 2572
    assert gpu["tokens_per_second"] == 150.0 and cpu["tokens_per_second"] == 15.0
    assert cpu["devices"] == [] and gpu["seconds"] < cpu["seconds"]
    assert fake_llama.commands[1][-2:] == ["--device", "none"]  # the CPU's turn
    assert fake_llama.running() == [] and not (folder / "test.log").exists()
    assert manifest["disk_bytes"] < 10_000  # the engine; models are counted where shown
    assert llama.installed_models()[0].id == "tiny"
    assert list(dict.fromkeys(e.message for e in events)) == [
        "Downloading the engine…", "Checking the engine…", "Unpacking the engine…",
        "Downloading NVIDIA's CUDA libraries…", "Checking NVIDIA's CUDA libraries…",
        "Unpacking NVIDIA's CUDA libraries…", "Downloading Tiny…", "Checking Tiny…",
        "Testing NVIDIA CUDA on this computer…", "Installed",
    ]  # fmt: skip
    assert [p.id for p in llama.local_providers(None)] == ["llamacpp"]


@pytest.mark.parametrize(
    ("setup", "preference", "chosen", "note"),
    [
        ({"gpu_ignored": True}, "auto", "cpu", "wasn't loaded onto the graphics card"),
        ({"speed": {"gpu": 5.0, "cpu": 15.0}}, "auto", "cpu", "slower than the CPU"),
        ({"speed": {"gpu": 5.0, "cpu": 15.0}}, "cuda", "cuda", ""),
        ({}, "cpu", "cpu", ""),
    ],
    ids=["card-unused", "card-slower", "card-chosen", "cpu-chosen"],
)
def test_the_smoke_test_falls_back_to_the_cpu(release, fake_llama, setup, preference, chosen, note):
    for key, value in setup.items():
        setattr(fake_llama, key, value)
    manifest = install(release, preference)
    assert manifest["accelerator"] == chosen and note in manifest["note"]
    if preference == "cpu":
        assert release.requests[0][0] == f"llama-{B}-bin-win-cpu-x64.zip"
        assert len(fake_llama.commands) == 1


def test_a_cancelled_install_keeps_the_model_download_for_next_time(data_dir, release, catalog):
    tiny, _big = catalog
    release.stop_at[tiny.url] = 50_000
    with pytest.raises(addons.InstallCancelled):
        install(release)
    folder = data_dir / "addons" / llama.ADDON
    assert [p.name for p in folder.iterdir()] == ["models"]  # the engine went
    assert llama.partial_bytes(tiny) == 57_344 and addons.manifest(llama.ADDON) is None
    install(release)
    assert release.requests[-1] == ("tiny.gguf", 57_344)
    # Repairing downloads the engine again but keeps the models; removing deletes everything.
    addons.repair(llama.ADDON, download=release.download, run=list_devices_run, machine=RTX_3090)
    assert release.requests[-1][0] == "cudart-llama-bin-win-cuda-13.4-x64.zip"
    assert llama.installed_models() == [tiny]
    addons.remove(llama.ADDON)
    assert not folder.exists() and llama.local_providers(None) == []


# The dialog


class UiJobs:
    """Replaces installing and downloading for widget tests: each reports progress, then waits
    for ``gate``."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.gate = threading.Event()
        self.gate.set()
        self.installs: list[tuple[str, dict]] = []
        self.downloads: list[str] = []

    def _wait(self, cancel) -> None:
        while not self.gate.wait(0.02):
            if cancel.is_set():
                raise addons.InstallCancelled("Cancelled")

    def install(self, addon_id, preference="auto", *, options=None, progress=None, cancel=None):
        self.installs.append((preference, options))
        progress(addons.Progress("Downloading the engine…", 0.3, "120.0 MB of 578.0 MB"))
        self._wait(cancel)
        if addon_id != llama.ADDON:
            raise addons.AddonError("not this one")
        folder = installed(self.data_dir, models=(options["model"],))
        return json.loads((folder / addons.MANIFEST).read_text(encoding="utf-8"))

    def download(self, model_id, *, progress=None, cancel=None):
        self.downloads.append(model_id)
        progress(addons.Progress(f"Downloading {model_id}…", 0.5, "1.0 GB of 2.0 GB"))
        self._wait(cancel)
        model = llama.find_model(model_id)
        llama.model_path(model).write_bytes(b"gguf")
        return llama.model_path(model)


@pytest.fixture
def ui_jobs(monkeypatch, data_dir) -> UiJobs:
    monkeypatch.setattr(addons, "this_machine", lambda: LAPTOP)
    jobs = UiJobs(data_dir)
    monkeypatch.setattr(addons, "install", jobs.install)
    monkeypatch.setattr(llama, "download_model", jobs.download)
    return jobs


def test_dialog_installs_with_the_chosen_model(qtbot, ui_jobs):
    dialog = AddonsDialog(focus="local-ai")
    qtbot.addWidget(dialog)
    dialog.show()
    card = dialog.installers["local-ai"]
    assert isinstance(card, LocalAIInstaller) and card.title.text() == "Local AI model"
    assert [row.title.text() for row in card.rows.values()] == [
        "Qwen3.5 2B", "Qwen3.5 4B", "Gemma 4 12B", "Gemma 4 26B A4B",
    ]  # fmt: skip
    recommended = [m for m, row in card.rows.items() if row.badge.isVisibleTo(card)]
    assert recommended == ["qwen3.5-4b"] and card.selected_model() == "qwen3.5-4b"
    assert card.status.text() == "Runs on the CPU. Downloads about 2.7 GB."
    assert "may be too big" in card.rows["gemma-4-12b"].details.text()
    assert "may be too big" not in card.rows["qwen3.5-4b"].details.text()
    assert all(row.choice.isVisible() and not row.button.isVisible() for row in card.rows.values())
    card.rows["qwen3.5-2b"].choice.setChecked(True)
    assert card.status.text() == "Runs on the CPU. Downloads about 1.3 GB."
    card.install_button.click()
    qtbot.waitUntil(lambda: card.status.text().startswith("Installed"), timeout=TIMEOUT_MS)
    assert ui_jobs.installs == [("auto", {"model": "qwen3.5-2b"})]
    assert card.status.text().endswith("· 1 MB on disk")  # the engine and the model
    small, default = card.rows["qwen3.5-2b"], card.rows["qwen3.5-4b"]
    assert small.button.text() == "Delete" and small.state.text() == "Downloaded"
    assert default.button.text() == "Download" and not default.choice.isVisible()
    assert card.remove_button.isVisible() and card.repair_button.isVisible()


def test_models_download_cancel_and_delete(qtbot, ui_jobs, data_dir, monkeypatch):
    installed(data_dir, models=("qwen3.5-2b",))
    card = LocalAIInstaller()
    qtbot.addWidget(card)
    card.show()
    default = card.rows["qwen3.5-4b"]
    ui_jobs.gate.clear()
    default.button.click()
    qtbot.waitUntil(lambda: card.progress_detail.text() == "1.0 GB of 2.0 GB")
    assert card.progress_label.text() == "Downloading qwen3.5-4b…" and card.busy()
    assert not default.button.isEnabled() and running_job("local-ai").action == "download"
    other = LocalAIInstaller()  # another window shows the same job
    qtbot.addWidget(other)
    assert other.busy() and other.progress_label.text() == "Downloading qwen3.5-4b…"
    card.cancel_button.click()
    qtbot.waitUntil(lambda: not card.busy(), timeout=TIMEOUT_MS)
    assert card.error.text() == LocalAIInstaller.CANCELLED

    ui_jobs.gate.set()
    default.button.click()
    qtbot.waitUntil(lambda: default.button.text() == "Delete", timeout=TIMEOUT_MS)
    assert ui_jobs.downloads == ["qwen3.5-4b", "qwen3.5-4b"]
    assert default.state.text() == "Downloaded"
    qtbot.waitUntil(lambda: other.rows["qwen3.5-4b"].button.text() == "Delete")

    answers = [QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Yes]
    monkeypatch.setattr(QMessageBox, "question", lambda *args: answers.pop(0))
    default.button.click()  # asked, and the answer is no
    assert not card.busy() and llama.model_path(default.model).is_file()
    default.button.click()
    qtbot.waitUntil(lambda: default.button.text() == "Download", timeout=TIMEOUT_MS)
    assert not llama.model_path(default.model).exists()


def test_removing_asks_first_and_stops_the_server(qtbot, ui_jobs, data_dir, monkeypatch):
    folder = installed(data_dir, models=("qwen3.5-4b",))
    stopped: list[bool] = []
    monkeypatch.setattr(llama, "stop_server", lambda: stopped.append(True))
    asked: list[str] = []
    answers = [QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Yes]

    def question(parent, title, text, *args):
        asked.append(text)
        return answers.pop(0)

    monkeypatch.setattr(QMessageBox, "question", question)
    dialog = AddonsDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    card = dialog.installers["local-ai"]
    card.remove_button.click()
    assert not card.busy() and folder.exists()
    assert "llama.cpp and the 1 downloaded model" in asked[0]
    card.remove_button.click()
    qtbot.waitUntil(lambda: card.install_button.isVisible(), timeout=TIMEOUT_MS)
    assert stopped == [True] and not folder.exists()
    assert all(row.choice.isVisible() for row in card.rows.values())


def test_installed_without_models_says_what_to_do(qtbot, ui_jobs, data_dir):
    installed(data_dir, models=())
    card = LocalAIInstaller()
    qtbot.addWidget(card)
    card.show()
    assert card.note.text() == "Download a model below to chat with it."
    assert all(row.button.text() == "Download" for row in card.rows.values())
    compact = LocalAIInstaller(compact=True)  # e.g. the chat panel's offer
    qtbot.addWidget(compact)
    compact.show()
    assert not any(row.isVisible() for row in compact.rows.values())


def test_the_card_follows_the_theme(qtbot, ui_jobs):
    from pdfchat.ui.theme import current_theme

    card = LocalAIInstaller()
    qtbot.addWidget(card)
    card.show()
    theme = current_theme()
    for mode in ("dark", "light"):
        theme.set_mode(mode)
        assert card.styleSheet() and ("#ff6961" in card.styleSheet()) == (mode == "dark")
    theme.set_mode("system")
