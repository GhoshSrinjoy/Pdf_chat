"""The built-in local AI: open chat models run by llama.cpp's server on this computer.

The "local-ai" add-on (see :mod:`pdfchat.core.addons`) downloads llama.cpp's official prebuilt
release for this computer's graphics hardware (Metal on Apple silicon, CUDA for NVIDIA cards,
Vulkan for other graphics cards, otherwise the CPU) and models from :data:`CATALOG`, each pinned
by its SHA-256. On first use :func:`running_server` starts ``llama-server`` on 127.0.0.1 at a
free port with a key of its own, and keeps it until the app quits, the add-on is removed or
another model is asked for. When idle the server unloads the model, freeing memory, and loads it
again for the next question. :class:`LlamaProvider` chats with it through the OpenAI-compatible
API, so documents and questions never leave the computer.
"""

import atexit
import contextlib
import json
import logging
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import httpx

from pdfchat.core import addons

from . import AIError
from .providers import OpenAIProvider

log = logging.getLogger(__name__)

ADDON = "local-ai"
ENGINE = "engine"
"""Sub-folder of the add-on with llama.cpp's programs."""
MODELS = "models"
"""Sub-folder of the add-on with the downloaded models, kept when the engine is repaired."""

LLAMA_BUILD = "b11669"
"""llama.cpp's build of its v0.7.0 release (15 October 2026)."""
RELEASE_URL = "https://github.com/ggml-org/llama.cpp/releases/download/{build}/{name}"
RELEASE = {
    "llama-b11669-bin-win-cpu-x64.zip": (
        "37b3efcf962847ca869745fd4ccf7f5e7e8dacfeff9fa3523b4ca8cdc66d632b",
        19_537_886,
    ),
    "llama-b11669-bin-win-cpu-arm64.zip": (
        "9cff39ffed17edcd03a7d876073f74d7b48cd43a1e5eafdd59ee094185ad871b",
        12_442_177,
    ),
    "llama-b11669-bin-win-vulkan-x64.zip": (
        "2c07574e7bde71321cb785282b20cc821e951132149eeceeea32ddebdbf0598e",
        32_182_350,
    ),
    "llama-b11669-bin-win-vulkan-arm64.zip": (
        "963d3b185362cadca3de643409f916a5ce95dd0f7fd8617ba9ee5d8833ac1ef3",
        24_817_965,
    ),
    "llama-b11669-bin-win-cuda-12.4-x64.zip": (
        "c2da1f73ed176ae093ac5aceb978a7b167a16113f6d74c6789eeaee2135cb8dc",
        266_582_698,
    ),
    "cudart-llama-bin-win-cuda-12.4-x64.zip": (
        "8c79a9b226de4b3cacfd1f83d24f962d0773be79f1e7b75c6af4ded7e32ae1d6",
        391_443_627,
    ),
    "llama-b11669-bin-win-cuda-13.4-x64.zip": (
        "3b92d5c064f5032e603e531d3ec8961f3bd6613e5dfad047399a92dec8e95dbc",
        154_582_227,
    ),
    "cudart-llama-bin-win-cuda-13.4-x64.zip": (
        "738f8c251ac22b70c3ae6f83a10cf222725df0395246a2cf58f32bdb85fbe668",
        423_535_356,
    ),
    "llama-b11669-bin-macos-arm64.tar.gz": (
        "dbed55493d72bc1ba2babc8770d669c2289b5bc4ee9fb2a4dfc158d45b7d13fd",
        12_191_582,
    ),
    "llama-b11669-bin-macos-x64.tar.gz": (
        "cab28238d78158109b48deb27b05d50e0dcef56275d2e76da9ca8281526c7532",
        11_677_404,
    ),
    "llama-b11669-bin-ubuntu-x64.tar.gz": (
        "cf07c1c112d709bd67e522017471de57ed0ec8bea031d732c5422351c07f65ac",
        17_851_611,
    ),
    "llama-b11669-bin-ubuntu-arm64.tar.gz": (
        "9ac6fda2058d35677608a06f751a50122ddfa4ce0ddb7f084466b8e79b6d4a99",
        13_900_160,
    ),
    "llama-b11669-bin-ubuntu-vulkan-x64.tar.gz": (
        "e8709e5ba6c1b093dea7f3de57f4aba842f9a188fba6b465782d65d6fcfa4d9f",
        30_497_889,
    ),
    "llama-b11669-bin-ubuntu-vulkan-arm64.tar.gz": (
        "d283522e479c0d532e3a04d715dd852ffb2d95925caa6d41ef2ba53a65e46a51",
        24_187_561,
    ),
    "llama-b11669-bin-ubuntu-cuda-12.8-x64.tar.gz": (
        "4703ed1a3cd6e8504affb6cb9866f501e96d634d68a002dc9a8251c9e2819b49",
        172_525_113,
    ),
    "cudart-llama-b11669-bin-ubuntu-cuda-12.8-x64.tar.gz": (
        "ab3eda89a82096bcba00b6448218c3c11eec2016b0f38d64884dc29736549f26",
        594_377_811,
    ),
    "llama-b11669-bin-ubuntu-cuda-13.4-x64.tar.gz": (
        "80878473d27278dbe9c38fb7e704f292a51e889d3c28a1e863137cdee1e2ba4e",
        153_679_828,
    ),
    "cudart-llama-b11669-bin-ubuntu-cuda-13.4-x64.tar.gz": (
        "1108bd9300a281e8eabb18d3fa028d4240ecd983f9f90dbbbc3297671016d697",
        440_236_547,
    ),
    "llama-b11669-bin-ubuntu-cuda-13.4-arm64.tar.gz": (
        "19902edd0c02942ac736c2dea5e104ff219a196a5cd07f125a7adcd44c103e6b",
        149_286_186,
    ),
    "cudart-llama-b11669-bin-ubuntu-cuda-13.4-arm64.tar.gz": (
        "6c81453d16a574eef3273662a7a8ceafa3537699a5b2ffec3fc853eb1a08f67c",
        552_521_396,
    ),
}
"""SHA-256 and size in bytes of each release archive used, as GitHub lists them."""
CUDA_13_DRIVER = 580
"""CUDA 13 needs NVIDIA's driver 580 or later, and a card from 2018 on (Turing)."""
CUDA_12_DRIVER = {"Windows": 528, "Linux": 525}
PRE_TURING = re.compile(
    r"\b(gtx\s*(9\d\d|10[5-8]0)|gtx titan|titan (x|xp|v)\b|quadro\s*([kmp]\d|gv)|"
    r"tesla\s*[kmpv]\d|gt\s*\d{3,4}\b|mx\s*[1-3]\d\d\b)",
    re.IGNORECASE,
)
"""NVIDIA cards older than Turing (GeForce 900 and 10 series, Titan X and V, Quadro M and P,
Tesla K, M, P and V): CUDA 13 no longer runs on them."""
KINDS = {
    "metal": (
        "Metal",
        "on your Mac's graphics processor (Metal)",
        "Uses the graphics processor, which shares your Mac's memory",
    ),
    "cuda": (
        "NVIDIA CUDA",
        "on your NVIDIA graphics card (CUDA)",
        "Includes NVIDIA's CUDA libraries, so the download is large",
    ),
    "vulkan": (
        "Vulkan",
        "on your graphics card (Vulkan)",
        "Works with AMD, Intel and NVIDIA graphics cards",
    ),
    "cpu": ("CPU only", "on the CPU", ""),
}
"""Title, where the work happens and a note, for each kind of llama.cpp build."""

HOST = "127.0.0.1"
CONTEXT = 16_384
"""Tokens of context: the document excerpts a question sends (``context.LOCAL_BUDGET``), the
conversation so far and the answer, with room to spare."""
SLEEP_SECONDS = 900
"""After this long without a question the server unloads the model to free memory; the next
question loads it again, which takes a few seconds."""
LOAD_TIMEOUT = 300.0
"""Seconds to wait for a model to load: big ones on slow disks take minutes."""
TEST_TIMEOUT = 240.0
TEST_TOKENS = 32
TEST_PROMPT = "Explain in one paragraph how a printing press works."
LOG_FILE = "server.log"
DEFAULT_MEMORY_MB = 8192
"""What a computer whose memory can't be told is taken to have."""
DEVICE_LINE = re.compile(r"^\s*(\S+): (.+) \((\d+) MiB, (\d+) MiB free\)\s*$")
"""A line of ``llama-server --list-devices``."""
USING_DEVICE = re.compile(r"using device (\S+) \((.+?)\)")
MODEL_BUFFER = re.compile(r"(\S+) model buffer size =\s*([\d.]+) MiB")


# The models


@dataclass(frozen=True)
class Model:
    """A chat model of the catalog: one GGUF file, pinned to a commit and a SHA-256."""

    id: str
    title: str
    note: str
    """What it's like, for people."""
    publisher: str
    """Who made it and who quantized it, for people."""
    repo: str
    revision: str
    file: str
    sha256: str
    size: int
    """Bytes."""
    memory_gb: int
    """Memory a computer needs to run it on the CPU, or on Apple silicon."""
    gpu_gb: int
    """Graphics memory needed to run it entirely on a graphics card."""
    cpu_ok: bool = True
    """Fast enough on the CPU alone."""
    license: str = "Apache-2.0"
    args: tuple[str, ...] = ()
    """Server options for it: the sampling its makers recommend."""

    @property
    def url(self) -> str:
        return f"https://huggingface.co/{self.repo}/resolve/{self.revision}/{self.file}"

    @property
    def page(self) -> str:
        return f"https://huggingface.co/{self.repo}"

    @property
    def download(self) -> addons.Download:
        return addons.Download(
            self.url, self.sha256, self.size, f"{MODELS}/{self.file}", self.title, unpack=False
        )


QWEN_SAMPLING = ("--temp", "0.7", "--top-p", "0.8", "--top-k", "20", "--presence-penalty", "1.5")
"""Qwen's recommendation for answers without thinking first."""
GEMMA_SAMPLING = ("--temp", "1.0", "--top-p", "0.95", "--top-k", "64")
CATALOG = (
    Model(
        id="qwen3.5-2b",
        title="Qwen3.5 2B",
        note="Small and quick, for computers with little memory. Answers are simpler and may "
        "miss details in long documents.",
        publisher="Qwen (Alibaba), quantized by LM Studio's community",
        repo="lmstudio-community/Qwen3.5-2B-GGUF",
        revision="bb84e11355a036e28f080c7793fa6d22b7c4e344",
        file="Qwen3.5-2B-Q4_K_M.gguf",
        sha256="0bfe35afc9f05b7fac3fa04925e051ac7939a42a8a17ea11afc99701bea826cc",
        size=1_270_808_032,
        memory_gb=4,
        gpu_gb=3,
        args=QWEN_SAMPLING,
    ),
    Model(
        id="qwen3.5-4b",
        title="Qwen3.5 4B",
        note="Strong answers for its size, reads long documents well and knows about 200 "
        "languages. Runs on most computers.",
        publisher="Qwen (Alibaba), quantized by LM Studio's community",
        repo="lmstudio-community/Qwen3.5-4B-GGUF",
        revision="f9f88ac3e234be915e23811a6d28ea287bdb927e",
        file="Qwen3.5-4B-Q4_K_M.gguf",
        sha256="25082a7dd3776cc3c741c6347d3bd04523f05796607b3fbc32fa3a25dfa1418c",
        size=2_707_513_696,
        memory_gb=8,
        gpu_gb=4,
        args=QWEN_SAMPLING,
    ),
    Model(
        id="gemma-4-12b",
        title="Gemma 4 12B",
        note="More thorough answers and better reasoning over long documents. Best with a "
        "graphics card; slow on the CPU alone.",
        publisher="Google (Google's own quantization-aware build)",
        repo="google/gemma-4-12B-it-qat-q4_0-gguf",
        revision="29d097773436b69ff9feafd636ab4cf873786537",
        file="gemma-4-12b-it-qat-q4_0.gguf",
        sha256="93567e57a8fe10b23569b9d9ec38cd005deedf71e29477c421a4b83f418a538b",
        size=6_975_879_296,
        memory_gb=16,
        gpu_gb=10,
        cpu_ok=False,
        args=GEMMA_SAMPLING,
    ),
    Model(
        id="gemma-4-26b-a4b",
        title="Gemma 4 26B A4B",
        note="The most capable. A mixture of experts that uses 4B of its 26B parameters at "
        "a time, so it's quick for its size, but it needs plenty of memory.",
        publisher="Google (Google's own quantization-aware build)",
        repo="google/gemma-4-26B-A4B-it-qat-q4_0-gguf",
        revision="d1c082be9cf3c8a514acf63b8761f4b41935842e",
        file="gemma-4-26B_q4_0-it.gguf",
        sha256="3eca3b8f6d7baf218a7dd6bba5fb59a56ee25fe2d567b6f5f589b4f697eca51d",
        size=14_439_363_584,
        memory_gb=32,
        gpu_gb=18,
        args=GEMMA_SAMPLING,
    ),
)
"""Strong, permissively licensed chat models whose files need no sign-in, smallest first."""
DEFAULT_MODEL = "qwen3.5-4b"


def find_model(model_id: str | None) -> Model | None:
    return next((model for model in CATALOG if model.id == model_id), None)


def models_dir() -> Path:
    return addons.addon_dir(ADDON) / MODELS


def model_path(model: Model) -> Path:
    return models_dir() / model.file


def installed_models() -> list[Model]:
    """The downloaded models, smallest first. A file only gets its name once its checksum
    matched, so being there is enough."""
    return [model for model in CATALOG if model_path(model).is_file()]


def partial_bytes(model: Model) -> int:
    """Bytes of an unfinished download of ``model``, which the next download continues."""
    with contextlib.suppress(OSError):
        return model_path(model).with_name(model.file + ".part").stat().st_size
    return 0


def fits(model: Model, machine: addons.Machine) -> bool:
    """Whether ``model`` runs well on ``machine``: entirely on its graphics card, in Apple
    silicon's shared memory, or on the CPU when it's light enough for that."""
    memory = machine.memory_mb or DEFAULT_MEMORY_MB
    enough = memory >= model.memory_gb * 1024 * 0.9  # "8 GB" computers report a bit less
    if machine.system == "Darwin" and machine.arch == "arm64":
        return enough
    if machine.gpu_memory_mb >= model.gpu_gb * 1024 * 0.9:
        return True
    return model.cpu_ok and enough


def recommended_model(machine: addons.Machine | None = None) -> Model:
    """The most capable model that runs well on this computer, else the smallest."""
    machine = hardware(machine)
    suitable = [model for model in CATALOG if fits(model, machine)]
    return suitable[-1] if suitable else CATALOG[0]


def preferred_model(machine: addons.Machine | None = None) -> Model:
    """The model chats use unless the reader picks another: the most capable downloaded one
    that runs well here, else the smallest downloaded, else the default."""
    installed = installed_models()
    if not installed:
        return find_model(DEFAULT_MODEL)
    machine = hardware(machine)
    suitable = [model for model in installed if fits(model, machine)]
    return suitable[-1] if suitable else installed[0]


def hardware(machine: addons.Machine | None = None) -> addons.Machine:
    """``machine`` (by default this computer), corrected by what the add-on's test found: no
    graphics card when the CPU was chosen; the memory of the NVIDIA cards llama.cpp used when
    the system didn't tell. (For integrated graphics llama.cpp counts the shared memory, which
    says nothing about speed, so other devices' figures aren't used.)"""
    machine = machine or addons.this_machine()
    manifest = addons.manifest(ADDON)
    if not manifest:
        return machine
    if manifest.get("accelerator") == "cpu":
        return replace(machine, gpu_memory_mb=0)
    if machine.gpu_memory_mb or manifest.get("accelerator") != "cuda":
        return machine
    used = next(
        (
            result.get("devices") or []
            for result in manifest.get("test") or []
            if isinstance(result, dict) and result.get("accelerator") == manifest["accelerator"]
        ),
        [],
    )
    sizes = {
        device.get("id"): device.get("memory_mb", 0)
        for device in manifest.get("devices") or []
        if isinstance(device, dict)
    }
    memory = sum(sizes.get(device, 0) for device in used)
    return replace(machine, gpu_memory_mb=memory) if memory else machine


def install_files(options: dict, machine: addons.Machine) -> list[addons.Download]:
    """The model downloaded with the add-on: ``options["model"]``; otherwise (a repair) none
    when a model is already there, else the recommended one."""
    model = find_model(options.get("model"))
    if model is None and installed_models():
        return []
    return [(model or recommended_model(machine)).download]


def download_model(
    model_id: str,
    *,
    progress: Callable[[addons.Progress], None] | None = None,
    cancel: threading.Event | None = None,
    download: addons.Downloader | None = None,
) -> Path:
    """Download a model of the catalog, continuing an unfinished download, and check it.
    Raises AddonError (InstallCancelled when ``cancel`` is set) with a message for people."""
    model = _model(model_id)
    target = model_path(model)
    if target.is_file():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    addons.check_space(target.parent, model.size - partial_bytes(model))
    message = f"Downloading {model.title}…"

    def report(update: addons.Progress) -> None:
        if progress is not None:
            progress(update)

    def on_bytes(done: int, total: int | None) -> None:
        total = total or model.size
        report(addons.Progress(message, done / total, f"{_gb(done)} of {_gb(total)}"))

    report(addons.Progress(message, partial_bytes(model) / model.size))
    addons.fetch(
        model.download,
        target,
        download or addons.continue_download,
        on_bytes,
        cancel,
        lambda: report(addons.Progress(f"Checking {model.title}…", None)),
    )
    report(addons.Progress("Downloaded", 1.0))
    return target


def delete_model(model_id: str) -> None:
    """Delete a downloaded model, and any unfinished download of it, stopping the server first
    when it has the model loaded."""
    model = _model(model_id)
    path = model_path(model)
    with _lock:
        if _server is not None and _server.model == path:
            stop_server()
    try:
        for file in (path, path.with_name(path.name + ".part")):
            file.unlink(missing_ok=True)
    except OSError as exc:
        raise addons.AddonError(
            f"{model.title} couldn't be deleted: {exc.strerror or exc}. Restart PDF Chat and "
            "try again."
        ) from None


def models_disk_usage() -> int:
    """Bytes the downloaded models (and unfinished downloads) take."""
    total = 0
    with contextlib.suppress(OSError):
        for path in models_dir().iterdir():
            with contextlib.suppress(OSError):
                total += path.stat().st_size
    return total


def _model(model_id: str) -> Model:
    model = find_model(model_id)
    if model is None:
        raise addons.AddonError(f"There's no model called {model_id!r}")
    return model


def _gb(count: int) -> str:
    return f"{count / 1e9:.1f} GB" if count >= 1e9 else f"{count / 1e6:.0f} MB"


# The builds


def accelerators(machine: addons.Machine) -> list[addons.Accelerator]:
    """llama.cpp builds that suit ``machine``, best first, the CPU last."""
    arch = {"x86_64": "x64", "arm64": "arm64"}.get(machine.arch)
    if machine.system not in ("Windows", "Darwin", "Linux") or arch is None:
        raise addons.AddonError(
            f"The local AI isn't available for {machine.system} on {machine.arch} yet"
        )
    if machine.musl:
        raise addons.AddonError(
            "The local AI isn't available for Linux systems built on musl, such as Alpine"
        )
    build = LLAMA_BUILD
    if machine.system == "Darwin":
        archive = f"llama-{build}-bin-macos-{arch}.tar.gz"
        kinds = ("metal", "cpu") if arch == "arm64" else ("cpu",)
        return [_accelerator(kind, archive) for kind in kinds]
    windows = machine.system == "Windows"
    system, extension = ("win", "zip") if windows else ("ubuntu", "tar.gz")
    found = []
    if cuda := cuda_version(machine):
        runtime = (
            f"cudart-llama-bin-win-cuda-{cuda}-{arch}.zip"
            if windows
            else f"cudart-llama-{build}-bin-ubuntu-cuda-{cuda}-{arch}.tar.gz"
        )
        engine = f"llama-{build}-bin-{system}-cuda-{cuda}-{arch}.{extension}"
        found.append(_accelerator("cuda", engine, runtime))
    if machine.vulkan:
        found.append(
            _accelerator("vulkan", f"llama-{build}-bin-{system}-vulkan-{arch}.{extension}")
        )
    cpu = "win-cpu" if windows else "ubuntu"
    found.append(_accelerator("cpu", f"llama-{build}-bin-{cpu}-{arch}.{extension}"))
    return found


def cuda_version(machine: addons.Machine) -> str | None:
    """The CUDA build for the machine's NVIDIA card: 13.4 for cards from 2018 on with driver 580
    or later, 12.x for older ones, None without a usable driver."""
    driver = machine.nvidia_driver
    if not driver or machine.system not in CUDA_12_DRIVER:
        return None
    # On Linux every name comes from NVIDIA's driver ("Tesla V100-PCIE-16GB" doesn't say so).
    linux = machine.system == "Linux"
    nvidia = [name for name in machine.gpus if linux or "nvidia" in name.lower()]
    if machine.system == "Windows" and (machine.arch != "x86_64" or not nvidia):
        return None
    if driver >= CUDA_13_DRIVER and not any(PRE_TURING.search(name) for name in nvidia):
        return "13.4"
    if machine.arch == "x86_64" and driver >= CUDA_12_DRIVER[machine.system]:
        return "12.4" if machine.system == "Windows" else "12.8"
    return None


def _accelerator(kind: str, *names: str) -> addons.Accelerator:
    title, where, note = KINDS[kind]
    files = tuple(
        _release(name, "NVIDIA's CUDA libraries" if name.startswith("cudart") else "the engine")
        for name in names
    )
    size = sum(item.size for item in files)
    return addons.Accelerator(
        kind, title, where, f"llama.cpp {where}", (), round(size / 1e6), note, files
    )


def _release(name: str, title: str) -> addons.Download:
    sha256, size = RELEASE[name]
    url = RELEASE_URL.format(build=LLAMA_BUILD, name=name)
    return addons.Download(url, sha256, size, ENGINE, title)


# The server


class ServerError(AIError):
    """llama-server didn't start, or stopped; the message is meant for people."""


class LlamaServer:
    """``llama-server`` with one model on 127.0.0.1, at a free port and with a key of its own.

    ``accelerator`` "cpu" keeps the model off any graphics card; otherwise llama.cpp picks the
    graphics card and puts as much of the model on it as fits. Its output goes to ``log``.
    """

    def __init__(
        self,
        program: Path,
        model: Path,
        *,
        accelerator: str = "auto",
        alias: str = "model",
        args: Sequence[str] = (),
        context: int = CONTEXT,
        log: Path | None = None,
    ) -> None:
        self.program = program
        self.model = model
        self.accelerator = accelerator
        self.alias = alias
        self.args = tuple(args)
        self.context = context
        self.log = log or model.parent / LOG_FILE
        self.api_key = secrets.token_urlsafe(24)
        self.port = 0
        self.process: subprocess.Popen | None = None

    @property
    def base_url(self) -> str:
        return f"http://{HOST}:{self.port}"

    def command(self) -> list[str]:
        command = [
            str(self.program), "--model", str(self.model), "--alias", self.alias,
            "--host", HOST, "--port", str(self.port), "--ctx-size", str(self.context),
            "--parallel", "1", "--no-webui", "--reasoning", "off", "--cache-ram", "0",
            "--sleep-idle-seconds", str(SLEEP_SECONDS), "--log-verbosity", "4",
            "--log-colors", "off",
        ]  # fmt: skip
        if self.accelerator == "cpu":
            command += ["--device", "none"]
        return [*command, *self.args]

    def start(self, cancel: threading.Event | None = None, timeout: float = LOAD_TIMEOUT) -> None:
        """Start the server and wait until the model is loaded. Raises ServerError, or
        InstallCancelled when ``cancel`` is set meanwhile."""
        if self.alive():
            return
        self.port = free_port()
        self.log.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(self.log, "wb") as output:
                self.process = launch(
                    self.command(),
                    env=server_environment(self.program, self.api_key),
                    cwd=self.program.parent,
                    output=output,
                )
        except OSError as exc:
            raise ServerError(f"The local AI couldn't start: {exc.strerror or exc}") from None
        _contain(self.process)
        try:
            self._wait(cancel, timeout)
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        process, self.process = self.process, None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(5)

    def alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def complete(self, prompt: str, tokens: int, timeout: float = 120.0) -> dict:
        """Generate exactly ``tokens`` tokens after ``prompt``; returns llama-server's timings
        (``predicted_per_second`` and so on)."""
        body = {
            "prompt": prompt,
            "n_predict": tokens,
            "ignore_eos": True,
            "temperature": 0,
            "cache_prompt": False,
        }
        try:
            with self._client(timeout) as http:
                response = http.post("/completion", json=body)
            response.raise_for_status()
            return response.json().get("timings") or {}
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            raise ServerError(self._failure(f"failed to answer ({exc})")) from None

    def log_text(self) -> str:
        with contextlib.suppress(OSError):
            return self.log.read_text(encoding="utf-8", errors="replace")
        return ""

    def _client(self, timeout: float) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=timeout,
            trust_env=False,  # never through a proxy
        )

    def _wait(self, cancel: threading.Event | None, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        with self._client(2.0) as http:
            while True:
                code = self.process.poll()
                if code is not None:
                    raise ServerError(self._failure(f"stopped while loading (exit code {code})"))
                with contextlib.suppress(httpx.HTTPError, ValueError, AttributeError):
                    response = http.get("/health")
                    if response.status_code == 200 and response.json().get("status") == "ok":
                        return
                if cancel is not None and cancel.is_set():
                    raise addons.InstallCancelled("Cancelled")
                if time.monotonic() > deadline:
                    raise ServerError(self._failure("took too long to load the model"))
                time.sleep(0.2)

    def _failure(self, reason: str) -> str:
        """Why the server failed, with the most telling line of its output."""
        lines = [line.strip() for line in self.log_text().splitlines() if line.strip()]
        telling = [
            line for line in lines if re.search(r"error|fail|unable|out of memory", line, re.I)
        ]
        detail = (telling or lines[-1:] or [""])[-1]
        detail = re.sub(r"^[\d.]+ [A-Z] ", "", detail)[:300]  # the time and level
        return f"The local AI {reason}" + (f": {detail}" if detail else ".")


def launch(command: list[str], *, env: dict[str, str], cwd: Path, output) -> subprocess.Popen:
    """Start llama-server without a console window, its output going to ``output``."""
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    return subprocess.Popen(
        command,
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=output,
        stderr=subprocess.STDOUT,
        creationflags=flags,
    )


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((HOST, 0))
        return probe.getsockname()[1]


def server_environment(program: Path, api_key: str) -> dict[str, str]:
    """The environment for llama-server: its key, its own libraries first (Linux), and none of
    the user's own llama.cpp settings, which would override the app's."""
    environment = {
        key: value
        for key, value in addons.clean_environment().items()
        if not key.upper().startswith(("LLAMA_ARG_", "LLAMA_API_KEY"))
    }
    if api_key:
        environment["LLAMA_API_KEY"] = api_key
    if sys.platform.startswith("linux"):
        paths = [str(program.parent), environment.get("LD_LIBRARY_PATH", "")]
        environment["LD_LIBRARY_PATH"] = os.pathsep.join(path for path in paths if path)
    return environment


def list_devices(
    program: Path, run: addons.Runner, cancel: threading.Event | None = None
) -> list[dict]:
    """The graphics devices this llama.cpp build finds, with their memory in MB."""
    lines: list[str] = []
    try:
        run(
            [str(program), "--list-devices"],
            env=server_environment(program, ""),
            cwd=program.parent,
            on_line=lines.append,
            cancel=cancel,
        )
    except addons.InstallCancelled:
        raise
    except (addons.AddonError, OSError) as exc:
        log.warning("Listing llama.cpp's devices failed: %s", exc)
    return [
        {"id": found[1], "name": found[2], "memory_mb": int(found[3]), "free_mb": int(found[4])}
        for line in lines
        if (found := DEVICE_LINE.match(line))
    ]


def offload(log_text: str) -> tuple[list[str], float]:
    """The graphics devices a server used and the MB of model it put on them, from its output.
    (Its "offloaded N layers to GPU" line counts layers even when they stay on the CPU.)"""
    devices = list(dict.fromkeys(found[1] for found in USING_DEVICE.finditer(log_text)))
    on_devices = sum(
        float(found[2])
        for found in MODEL_BUFFER.finditer(log_text)
        if not found[1].upper().startswith("CPU")
    )
    return devices, on_devices


_job = None
"""Windows job object that ends the servers when PDF Chat ends, even after a crash."""


def _contain(process: subprocess.Popen) -> None:
    """On Windows, tie the server's life to PDF Chat's with a job object."""
    global _job
    if sys.platform != "win32" or not hasattr(process, "_handle"):
        return
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = (
            ("per_process_time", ctypes.c_int64),
            ("per_job_time", ctypes.c_int64),
            ("limit_flags", wintypes.DWORD),
            ("minimum_working_set", ctypes.c_size_t),
            ("maximum_working_set", ctypes.c_size_t),
            ("active_processes", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority_class", wintypes.DWORD),
            ("scheduling_class", wintypes.DWORD),
        )

    class Extended(ctypes.Structure):
        _fields_ = (
            ("basic", Basic),
            ("io_counters", ctypes.c_uint64 * 6),
            ("process_memory_limit", ctypes.c_size_t),
            ("job_memory_limit", ctypes.c_size_t),
            ("peak_process_memory", ctypes.c_size_t),
            ("peak_job_memory", ctypes.c_size_t),
        )

    kill_on_job_close, extended_limits = 0x2000, 9
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD
    )  # fmt: skip
    kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    if _job is None:
        job = kernel32.CreateJobObjectW(None, None)
        limits = Extended()
        limits.basic.limit_flags = kill_on_job_close
        size = ctypes.sizeof(limits)
        if not job or not kernel32.SetInformationJobObject(
            job, extended_limits, ctypes.byref(limits), size
        ):
            log.warning("Couldn't set up a job object for llama-server")
            return
        _job = job
    if not kernel32.AssignProcessToJobObject(_job, int(process._handle)):
        log.warning("Couldn't tie llama-server to PDF Chat (%s)", ctypes.get_last_error())


def _record(server: LlamaServer, folder: Path) -> None:
    """Note the running server, so that a later PDF Chat can stop it if this one crashes
    (Windows does that by itself, see :func:`_contain`)."""
    if sys.platform == "win32" or server.process is None:
        return
    with contextlib.suppress(OSError):
        record = {"pid": server.process.pid, "program": str(server.program)}
        (folder / f"server-{os.getpid()}.json").write_text(json.dumps(record), encoding="utf-8")


def _forget(folder: Path) -> None:
    with contextlib.suppress(OSError):
        (folder / f"server-{os.getpid()}.json").unlink(missing_ok=True)


def end_stale_servers(folder: Path) -> list[int]:
    """Stop servers left behind by PDF Chats that ended without stopping them; returns their
    process ids."""
    ended = []
    for record in folder.glob("server-*.json"):
        owner = record.stem.removeprefix("server-")
        if not owner.isdigit() or _alive(int(owner)):
            continue
        try:
            data = json.loads(record.read_text(encoding="utf-8"))
            record.unlink()
        except (OSError, ValueError):
            continue
        pid = data.get("pid") if isinstance(data, dict) else None
        if isinstance(pid, int) and _alive(pid) and _program_of(pid).endswith("llama-server"):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM)
                ended.append(pid)
    return ended


def _alive(pid: int) -> bool:
    """Whether a process runs (POSIX); on Windows, where nothing is recorded, always True."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _program_of(pid: int) -> str:
    with contextlib.suppress(OSError):
        return os.readlink(f"/proc/{pid}/exe")
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        command = ["ps", "-p", str(pid), "-o", "comm="]
        return subprocess.run(command, capture_output=True, text=True, timeout=5).stdout.strip()
    return ""


_lock = threading.RLock()
_server: LlamaServer | None = None


def running_server(model: Model) -> LlamaServer:
    """The server with ``model`` loaded, started (or restarted with it) when needed. Blocks
    while the model loads; raises ServerError."""
    global _server
    with _lock:
        path = model_path(model)
        if _server is not None and _server.model == path and _server.alive():
            return _server
        stop_server()
        manifest = addons.manifest(ADDON)
        if manifest is None:
            raise ServerError("The local AI isn't installed. You can get it in Add-ons.")
        if not path.is_file():
            raise ServerError(f"{model.title} isn't downloaded. You can get it in Add-ons.")
        folder = addons.addon_dir(ADDON)
        end_stale_servers(folder)
        server = LlamaServer(
            folder / manifest["program"],
            path,
            accelerator=str(manifest.get("accelerator", "auto")),
            alias=model.id,
            args=model.args,
            log=folder / LOG_FILE,
        )
        server.start()
        _record(server, folder)
        _server = server
        log.info("Local AI started with %s on port %d", model.id, server.port)
        return server


def stop_server() -> None:
    """Stop the server, if one runs: when the app quits, before the add-on is removed or
    repaired, and before its model is deleted."""
    global _server
    with _lock:
        server, _server = _server, None
        if server is not None:
            server.stop()
            _forget(server.log.parent)


atexit.register(stop_server)


# The smoke test


def smoke_test(
    folder: Path, candidates: list[str], run: addons.Runner, cancel: threading.Event | None
) -> dict:
    """Load a downloaded model with each accelerator id ("cpu" keeps it off the graphics card),
    generate a few words and report whether it worked, where it ran and how fast (see
    :func:`pdfchat.core.addons.install`)."""
    program = _program_in(folder)
    paths = [folder / MODELS / model.file for model in CATALOG]
    model = next((path for path in paths if path.is_file()), None)
    if model is None:
        raise addons.AddonError("There's no model to test the local AI with.")
    devices = list_devices(program, run, cancel)
    results = [_trial(program, model, candidate, folder, cancel) for candidate in candidates]
    return {"results": results, "devices": devices, "llama_build": LLAMA_BUILD}


def _trial(
    program: Path, model: Path, accelerator: str, folder: Path, cancel: threading.Event | None
) -> dict:
    server = LlamaServer(program, model, accelerator=accelerator, log=folder / "test.log")
    started = time.monotonic()
    try:
        server.start(cancel, TEST_TIMEOUT)
        loaded = time.monotonic() - started
        timings = server.complete(TEST_PROMPT, TEST_TOKENS)
        text = server.log_text()
    except ServerError as exc:
        return {"accelerator": accelerator, "ok": False, "error": str(exc)}
    finally:
        server.stop()
        with contextlib.suppress(OSError):
            server.log.unlink(missing_ok=True)
    devices, on_devices = offload(text)
    result = {
        "accelerator": accelerator,
        "ok": True,
        "seconds": round(float(timings.get("predicted_ms") or 0) / 1000, 3),
        "tokens_per_second": round(float(timings.get("predicted_per_second") or 0), 1),
        "prompt_tokens_per_second": round(float(timings.get("prompt_per_second") or 0), 1),
        "load_seconds": round(loaded, 1),
        "devices": devices if on_devices else [],
        "gpu_mb": round(on_devices),
        "error": "",
    }
    if not timings.get("predicted_n"):
        result.update(ok=False, error="the model didn't write anything")
    elif accelerator != "cpu" and not on_devices:
        result.update(ok=False, error="the model wasn't loaded onto the graphics card")
    return result


def _program_in(folder: Path) -> Path:
    for name in ("llama-server.exe", "llama-server"):
        for path in sorted((folder / ENGINE).rglob(name)):
            if path.is_file():
                return path
    raise addons.AddonError("The download doesn't contain llama-server.")


# Chatting


class LlamaProvider(OpenAIProvider):
    """The models downloaded with the local AI add-on, run by llama-server on this computer."""

    id = "llamacpp"
    name = "On this computer"

    def __init__(self, *, transport: httpx.BaseTransport | None = None) -> None:
        super().__init__("", f"http://{HOST}", transport=transport)
        self.local = True

    @property
    def default_model(self) -> str:
        return preferred_model().id

    def list_models(self) -> list[str]:
        """The downloaded models; the server starts only when a question is asked."""
        self._models = [model.id for model in installed_models()]
        return list(self._models)

    def label(self, model: str) -> str:
        """The model's name for people, e.g. "Qwen3.5 4B"."""
        found = find_model(model)
        return found.title if found else model

    def stream(self, messages: list[dict[str, str]], model: str, *, system: str) -> Iterator[str]:
        found = find_model(model)
        if found is None:
            raise AIError(f"{model!r} isn't one of the local AI's models.")
        server = running_server(found)
        self.base_url, self._key = f"{server.base_url}/v1", server.api_key
        yield from super().stream(messages, model, system=system)

    def _client(self, timeout: httpx.Timeout) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            headers=self._headers(),
            timeout=timeout,
            transport=self._transport,
            trust_env=False,  # never through a proxy
        )

    def _unreachable(self) -> AIError:
        return AIError("The local AI stopped unexpectedly. Ask again to start it again.")


def local_providers(store=None) -> list[LlamaProvider]:
    """The local AI's chat provider once the add-on and at least one model are installed (one
    of the sources in AI settings' ``PROVIDER_SOURCES``)."""
    if addons.manifest(ADDON) is None or not installed_models():
        return []
    return [LlamaProvider()]
