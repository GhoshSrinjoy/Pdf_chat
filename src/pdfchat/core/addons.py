"""Add-ons: optional features that the standard download leaves out, installed on demand.

Each add-on lives in a folder of its own under the user's data folder
(``data_dir()/addons/<id>``), never in the app's install folder, and is made of either or both:

- Python packages, installed into an environment of its own. The frozen app has no pip or venv,
  so a pinned release of uv (Astral's Python package manager) is downloaded and its SHA-256
  checked; uv then fetches a Python build of its own and the pinned packages. Code runs in that
  environment in a separate process: for text recognition that is :mod:`pdfchat.core.ocr_helper`,
  which works the same from source and from the frozen app.
- Files (:class:`Download`): prebuilt release archives, unpacked into the folder, and files kept
  as they are, such as AI models. Each is checked against a pinned SHA-256, and an interrupted
  download continues where it stopped the next time.

The "ocr" add-on is RapidOCR on ONNX Runtime. ONNX Runtime comes in builds for different
accelerators (DirectML on Windows, Core ML on Apple silicon, CUDA for NVIDIA cards on Linux, or
the CPU); :func:`accelerators` lists what this computer can use, best first, and a smoke test
after installing confirms which one really works, falling back to the CPU. The "local-ai" add-on
is llama.cpp's official build for the graphics hardware plus a chat model (see
:mod:`pdfchat.core.ai.llama`), tested the same way. The outcome is kept in the add-on's
``addon.json``. Nothing here uses Qt; the UI runs these functions on a worker thread.
"""

import contextlib
import functools
import hashlib
import importlib.util
import json
import logging
import os
import platform
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from pdfchat import __version__
from pdfchat.core.paths import data_dir

log = logging.getLogger(__name__)

UV_VERSION = "0.12.21"
UV_URL = "https://github.com/astral-sh/uv/releases/download/{version}/uv-{target}.{extension}"
UV_SHA256 = {
    "x86_64-pc-windows-msvc": "5d223efa0bf00208c3853246af09420419dfbd352536aa6bb8163d6170e23890",
    "aarch64-pc-windows-msvc": "93ed53b94e9cec000cacdfd18ca67bc4cb2b6a5f5ec041edd7f2a3dae365ce79",
    "aarch64-apple-darwin": "b88bda573e566ef9bced66b155fe0408626fbbc053aee1c30ba686f0728c9447",
    "x86_64-apple-darwin": "2b336763b396ec6afa20c5a8b083538ca7402445b868311979d740a4344c17d8",
    "x86_64-unknown-linux-gnu": "23f02075b652bb1df64178cfae41b5caf160822e720e2663568f3f5d63bc52c0",
    "aarch64-unknown-linux-gnu": "030b69227b40af8c1981b7301793dc66e71ed3c796ea8688209dd268bd91ec51",
    "x86_64-unknown-linux-musl": "d69d543a55ec9cdf9d3d9f2648b0a161847e3dbddc477e3be6b5813a6d46f639",
    "aarch64-unknown-linux-musl": (
        "67389a674e62adffa5a395d9a3b80688731c4aa7b33a6def3e62d00f7fec821f"
    ),
}
"""SHA-256 of each uv release archive, from the release's .sha256 files."""
PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"
"""The add-on environments use the app's own Python version, so the helper runs unchanged."""
EXCLUDE_NEWER = "2026-10-15T00:00:00Z"
"""Packages are resolved as PyPI stood on this date, so every install gets the same versions."""
MANIFEST = "addon.json"
PARTIAL = ".partial"
"""Sub-folder for release archives being downloaded, kept when an installation stops so that the
next one continues the download."""
SPACE_FACTOR = 3
"""Free space needed, as a multiple of the download: the download, unpacked files and the cache."""
VIRTUAL_ADAPTERS = (
    "basic display", "basic render", "remote display", "virtual", "parsec", "hyper-v",
    "vmware", "virtualbox", "citrix", "spacedesk", "displaylink", "idd ",
)  # fmt: skip
"""Words in the names of Windows display adapters that can't run DirectML work."""
CUDA_BUILDS = (
    (580, "onnxruntime-gpu[cuda,cudnn]==1.31.0", 1720),
    (525, "onnxruntime-gpu[cuda,cudnn]==1.26.0", 2220),
)
"""(minimum NVIDIA driver, ONNX Runtime build with its CUDA libraries, download in MB): CUDA 13
needs driver 580 or later, CUDA 12 driver 525."""
OFFLINE = (
    "dns error", "failed to lookup address", "connection refused", "error sending request",
    "tcp connect error", "could not connect", "timed out", "network is unreachable",
    "no such host", "connection reset", "proxy",
)  # fmt: skip
DISK_FULL = ("no space left on device", "not enough space on the disk", "os error 112")
NO_WHEELS = ("matching platform tag", "has no wheels", "no solution found")


class AddonError(Exception):
    """Installing, repairing or removing an add-on failed; the message is meant for people."""


class InstallCancelled(AddonError):
    """The person stopped the installation."""


@dataclass(frozen=True)
class Progress:
    """How an installation is going: what happens now, an optional line of detail (like
    "12.3 of 15.3 MB"), and the share of the whole job done so far when known."""

    message: str
    fraction: float | None = None
    detail: str = ""


@dataclass(frozen=True)
class Machine:
    """What decides which builds an add-on needs."""

    system: str
    """``platform.system()``: "Windows", "Darwin" or "Linux"."""
    arch: str
    """"x86_64" or "arm64"."""
    gpus: tuple[str, ...] = ()
    """Graphics adapters (Windows), or NVIDIA graphics cards (Linux)."""
    nvidia_driver: int | None = None
    """Major version of the NVIDIA driver."""
    musl: bool = False
    memory_mb: int = 0
    """Installed memory (RAM); 0 when unknown."""
    gpu_memory_mb: int = 0
    """Memory of the largest graphics card that has its own; 0 when unknown or none (integrated
    graphics and Apple silicon share the computer's memory)."""
    vulkan: bool = False
    """A Vulkan driver for a real graphics processor is installed (Windows: every usable adapter
    has one)."""


@dataclass(frozen=True)
class Download:
    """A file an add-on downloads: a release archive to unpack, or a file kept as it is (a model).
    Its SHA-256 is checked, and an interrupted download continues where it stopped."""

    url: str
    sha256: str
    size: int
    """Bytes."""
    path: str
    """Where it goes, relative to the add-on folder: the folder an archive is unpacked into
    (leaving out the one folder holding everything in it), or the file itself."""
    title: str = "the engine"
    """What it is, for progress messages: "Downloading {title}…"."""
    unpack: bool = True

    @property
    def name(self) -> str:
        return self.url.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class Accelerator:
    """One way to run an add-on: the hardware it uses and the packages and files that needs."""

    id: str
    """"directml", "coreml", "cuda", "metal", "vulkan" or "cpu"."""
    title: str
    where: str
    """Where the work happens, for sentences: "on your graphics card (DirectML)"."""
    summary: str
    """What the add-on does there, for status lines: "RapidOCR on the CPU"."""
    packages: tuple[str, ...]
    download_mb: int
    """The download in MB: packages with the installer (uv) and a Python build, or files."""
    note: str = ""
    files: tuple[Download, ...] = ()
    """Release archives unpacked into the add-on folder: programs that need no Python."""


@dataclass(frozen=True)
class AddonSpec:
    id: str
    title: str
    description: str
    accelerators: Callable[[Machine], list[Accelerator]]
    """Usable accelerators for a machine, best first; the CPU last."""
    smoke_test: Callable[[Path, list[str], "Runner", threading.Event | None], dict]
    """Run the installed add-on with each accelerator id; returns {"results": [...], ...}. The
    other keys go into the manifest."""
    release_operation: str | None = None
    """An engine operation that stops processes using the add-on, run before removing it."""
    program: str = ""
    """For add-ons made of files: the program (without ".exe") that must be among them. Its path
    goes into the manifest, which counts as installed only while it is there."""
    extras: Callable[[dict, Machine], list[Download]] | None = None
    """Files to fetch along with the accelerator's, for the options given to :func:`install`
    (the local AI's model)."""
    keep: tuple[str, ...] = ()
    """Sub-folders kept when the add-on is installed again or an installation fails (downloaded
    models); removing the add-on deletes them too."""
    release: Callable[[], None] | None = None
    """Stops this app's own use of the add-on (the local AI's server), run before removing or
    repairing it."""


Downloader = Callable[[str, Path, Callable[[int, int | None], None], threading.Event | None], None]
"""download(url, target, on_bytes(done, total), cancel)."""
Runner = Callable[..., int]
"""run(command, *, env, cwd, on_line, cancel) -> exit code."""


# Machines and accelerators


@functools.cache
def this_machine() -> Machine:
    """The computer this runs on."""
    system = platform.system()
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    if system == "Darwin" and arch == "x86_64" and _apple_silicon():
        arch = "arm64"  # the app runs translated by Rosetta; the add-on can run natively
    gpus: tuple[str, ...] = ()
    driver, gpu_memory, vulkan = None, 0, False
    if system == "Windows":
        adapters = _windows_adapters()
        gpus = tuple(usable_adapters([name for name, _memory, _version in adapters]))
        sizes = [memory for name, memory, _version in adapters if name in gpus]
        gpu_memory = max(sizes, default=0) // 2**20
        driver = next(
            (
                windows_nvidia_driver(version)
                for name, _memory, version in adapters
                if name in gpus and "nvidia" in name.lower()
            ),
            None,
        )
        vulkan = bool(gpus)
    elif system == "Linux":
        driver = _nvidia_driver()
        gpus = tuple(_linux_nvidia_names())
        gpu_memory = _linux_gpu_memory(driver is not None)
        vulkan = _linux_vulkan()
    musl = system == "Linux" and platform.libc_ver()[0] != "glibc" and _has_musl()
    return Machine(system, arch, gpus, driver, musl, _installed_memory(), gpu_memory, vulkan)


def _apple_silicon() -> bool:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        found = subprocess.run(
            ["sysctl", "-n", "hw.optional.arm64"], capture_output=True, text=True, timeout=5
        )
        return found.stdout.strip() == "1"
    return False


def _windows_adapters() -> list[tuple[str, int, str]]:
    """(name, bytes of graphics memory, driver version) of each display adapter with a driver,
    from the registry."""
    try:
        import winreg
    except ImportError:
        return []
    found = []
    key = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    with contextlib.suppress(OSError), winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as root:
        for index in range(64):
            try:
                name = winreg.EnumKey(root, index)
            except OSError:
                break
            with contextlib.suppress(OSError), winreg.OpenKey(root, name) as adapter:
                title = str(winreg.QueryValueEx(adapter, "DriverDesc")[0])
                values = {}
                for value in ("HardwareInformation.qwMemorySize", "DriverVersion"):
                    with contextlib.suppress(OSError):
                        values[value] = winreg.QueryValueEx(adapter, value)[0]
                memory = values.get("HardwareInformation.qwMemorySize")
                version = values.get("DriverVersion")
                found.append(
                    (
                        title,
                        memory if isinstance(memory, int) else 0,
                        version if isinstance(version, str) else "",
                    )
                )
    return found


def usable_adapters(names: Sequence[str]) -> list[str]:
    """The display adapters that can run DirectML work: no virtual or basic ones."""
    return [n for n in names if not any(word in n.lower() for word in VIRTUAL_ADAPTERS)]


def windows_nvidia_driver(version: str) -> int | None:
    """The NVIDIA driver's major version in Windows' version of it: "32.0.15.6094" is 560.94."""
    parts = version.strip().split(".")
    if len(parts) != 4 or not all(part.isdigit() for part in parts):
        return None
    return int((parts[2] + parts[3].zfill(4))[-5:-2])


def _installed_memory() -> int:
    """The computer's memory (RAM) in MB, or 0 when it can't be told."""
    if sys.platform == "win32":
        import ctypes

        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("length", ctypes.c_ulong),
                ("load", ctypes.c_ulong),
                ("total", ctypes.c_ulonglong),
                ("available", ctypes.c_ulonglong),
                ("total_page_file", ctypes.c_ulonglong),
                ("available_page_file", ctypes.c_ulonglong),
                ("total_virtual", ctypes.c_ulonglong),
                ("available_virtual", ctypes.c_ulonglong),
                ("available_extended_virtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.total // 2**20
        return 0
    with contextlib.suppress(ValueError, OSError, AttributeError):
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2**20
    return 0


def _linux_nvidia_names() -> list[str]:
    """Models of the NVIDIA graphics cards the driver knows, from /proc."""
    names = []
    for information in sorted(Path("/proc/driver/nvidia/gpus").glob("*/information")):
        with contextlib.suppress(OSError):
            for line in information.read_text(errors="replace").splitlines():
                if line.startswith("Model:"):
                    names.append(line.removeprefix("Model:").strip())
    return names


def _linux_gpu_memory(nvidia: bool) -> int:
    """MB of memory on the largest graphics card with its own: AMD's from sysfs, NVIDIA's from
    nvidia-smi."""
    sizes = [0]
    for path in Path("/sys/class/drm").glob("card*/device/mem_info_vram_total"):
        with contextlib.suppress(OSError, ValueError):
            sizes.append(int(path.read_text().strip()) // 2**20)
    if nvidia and shutil.which("nvidia-smi"):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            query = ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"]
            output = subprocess.run(query, capture_output=True, text=True, timeout=10).stdout
            sizes.extend(int(line) for line in output.split() if line.strip().isdigit())
    return max(sizes)


def _linux_vulkan() -> bool:
    """Whether Vulkan's loader and a driver for a real graphics processor are installed (not
    a software one such as lavapipe)."""
    import ctypes.util

    if not ctypes.util.find_library("vulkan"):
        return False
    folders = ("/usr/share/vulkan/icd.d", "/etc/vulkan/icd.d", "/usr/local/share/vulkan/icd.d")
    for folder in folders:
        for driver in Path(folder).glob("*.json"):
            if not any(word in driver.name for word in ("lvp", "swiftshader")):
                return True
    return False


def _nvidia_driver() -> int | None:
    """Major version of the loaded NVIDIA driver, or None without one."""
    with contextlib.suppress(OSError):
        return driver_version(Path("/proc/driver/nvidia/version").read_text(errors="replace"))
    if shutil.which("nvidia-smi"):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            query = ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"]
            return driver_version(
                subprocess.run(query, capture_output=True, text=True, timeout=10).stdout
            )
    return None


def driver_version(text: str) -> int | None:
    """The major version in /proc/driver/nvidia/version's text or nvidia-smi's "550.54.14"."""
    found = re.search(r"Kernel Module(?: for \S+)?\s+(\d+)\.", text) or re.match(
        r"\s*(\d+)\.\d+", text
    )
    return int(found.group(1)) if found else None


def _has_musl() -> bool:
    return any(Path("/lib").glob("ld-musl-*"))


def ocr_accelerators(machine: Machine) -> list[Accelerator]:
    """ONNX Runtime builds for RapidOCR on ``machine``, best first, the CPU last."""
    if machine.system not in ("Windows", "Darwin", "Linux"):
        raise AddonError(f"Text recognition isn't available for {machine.system} yet")
    if machine.musl:
        raise AddonError(
            "Text recognition isn't available for Linux systems built on musl, such as Alpine"
        )
    base = ("rapidocr==3.10.0",)
    mac = machine.system == "Darwin"
    intel_mac = mac and machine.arch == "x86_64"
    cpu_runtime = "onnxruntime==1.23.2" if intel_mac else "onnxruntime==1.31.0"
    cpu_size = {"Windows": 150, "Darwin": 140 if intel_mac else 145}.get(machine.system, 190)
    found = []
    if mac and machine.arch == "arm64":
        found.append(
            Accelerator(
                "coreml",
                "Core ML",
                "with Core ML",
                "RapidOCR with Core ML",
                (*base, "onnxruntime==1.31.0"),
                145,
                "Uses the Neural Engine and graphics processor, which share your Mac's memory",
            )
        )
    if machine.system == "Windows" and machine.arch == "x86_64" and machine.gpus:
        found.append(
            Accelerator(
                "directml",
                "DirectML",
                "on your graphics card (DirectML)",
                "RapidOCR on your graphics card (DirectML)",
                (*base, "onnxruntime-directml==1.24.4"),
                170,
                "Works with any graphics card that supports DirectX 12",
            )
        )
    if machine.system == "Linux" and machine.nvidia_driver:
        for minimum, runtime, size in CUDA_BUILDS:
            if machine.nvidia_driver >= minimum:
                found.append(
                    Accelerator(
                        "cuda",
                        "NVIDIA CUDA",
                        "on your NVIDIA graphics card (CUDA)",
                        "RapidOCR on your NVIDIA graphics card (CUDA)",
                        (*base, runtime),
                        size,
                        "Includes NVIDIA's CUDA libraries, so the download is large",
                    )
                )
                break
    found.append(
        Accelerator(
            "cpu", "CPU only", "on the CPU", "RapidOCR on the CPU", (*base, cpu_runtime), cpu_size
        )
    )
    return found


def _ocr_smoke_test(
    folder: Path, candidates: list[str], run: Runner, cancel: threading.Event | None
) -> dict:
    lines: list[str] = []
    command = [str(env_python(folder)), str(write_helper(folder)), "self-test", *candidates]
    code = run(command, env=helper_environment(), cwd=folder, on_line=lines.append, cancel=cancel)
    found = {"languages": [], "onnxruntime": ""}
    for line in reversed(lines):
        if line.startswith("@@result "):
            return {**found, **json.loads(line.removeprefix("@@result "))}
    tail = " ".join(lines[-3:])[-300:]
    error = f"The test stopped (exit code {code}): {tail}" if tail else f"exit code {code}"
    failures = [{"accelerator": c, "ok": False, "error": error} for c in candidates]
    return {**found, "results": failures}


def _local_ai(name: str) -> Callable:
    """A function of the local AI add-on. It lives with its chat provider in
    :mod:`pdfchat.core.ai.llama`, imported when first used."""

    def call(*args, **kwargs):
        from pdfchat.core.ai import llama

        return getattr(llama, name)(*args, **kwargs)

    call.__name__ = call.__qualname__ = name
    return call


ADDONS = {
    "ocr": AddonSpec(
        id="ocr",
        title="Text recognition engine",
        description=(
            "RapidOCR reads scanned pages in about 50 languages, using your graphics card "
            "when it can. Everything runs on this computer."
        ),
        accelerators=ocr_accelerators,
        smoke_test=_ocr_smoke_test,
        release_operation="ocr.release",
    ),
    "local-ai": AddonSpec(
        id="local-ai",
        title="Local AI model",
        description=(
            "Chat about your PDFs with an AI model that runs on this computer, so your "
            "documents and questions never leave it. Uses llama.cpp, on your graphics card "
            "when it can."
        ),
        accelerators=_local_ai("accelerators"),
        smoke_test=_local_ai("smoke_test"),
        program="llama-server",
        extras=_local_ai("install_files"),
        keep=("models",),
        release=_local_ai("stop_server"),
    ),
}


def accelerators(addon_id: str, machine: Machine | None = None) -> list[Accelerator]:
    """What ``addon_id`` can use on this computer, best first; AddonError when unsupported."""
    return _spec(addon_id).accelerators(machine or this_machine())


def resolve(addon_id: str, preference: str = "auto", machine: Machine | None = None) -> Accelerator:
    """The accelerator for a preference: "auto" (the best) or an accelerator id."""
    found = accelerators(addon_id, machine)
    if preference == "auto":
        return found[0]
    for accelerator in found:
        if accelerator.id == preference:
            return accelerator
    raise AddonError(f"{preference!r} isn't available on this computer")


# State


def addons_root() -> Path:
    return data_dir() / "addons"


def addon_dir(addon_id: str) -> Path:
    _spec(addon_id)
    return addons_root() / addon_id


def env_python(folder: Path) -> Path:
    """The Python of the environment in an add-on folder."""
    if sys.platform == "win32":
        return folder / "env" / "Scripts" / "python.exe"
    return folder / "env" / "bin" / "python"


def manifest(addon_id: str) -> dict | None:
    """What was installed, or None when the add-on isn't (completely) installed."""
    folder = addon_dir(addon_id)
    try:
        data = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    program = data.get("program")
    if isinstance(program, str) and program:
        present = (folder / program).is_file()
    else:
        present = env_python(folder).is_file()
    return data if present else None


def disk_usage(addon_id: str, leave_out: Sequence[str] = ()) -> int:
    """Bytes the add-on takes on disk, without the sub-folders named in ``leave_out``."""
    total = 0
    top = addon_dir(addon_id)
    for root, dirs, files in os.walk(top):
        if Path(root) == top:
            dirs[:] = [name for name in dirs if name not in leave_out]
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, name)).st_size
    return total


# Installing


def install(
    addon_id: str,
    preference: str = "auto",
    *,
    options: dict | None = None,
    progress: Callable[[Progress], None] | None = None,
    cancel: threading.Event | None = None,
    download: Downloader | None = None,
    run: Runner | None = None,
    machine: Machine | None = None,
) -> dict:
    """Install (or reinstall) an add-on and return its manifest.

    ``preference`` is "auto" or an accelerator id from :func:`accelerators`; ``options`` go to
    the add-on's :attr:`AddonSpec.extras` (the local AI takes ``{"model": id}``). ``progress``
    may be called from this thread or from the one reading uv's output; setting ``cancel`` stops
    the job soon after (InstallCancelled). Anything half-installed is removed when the job fails
    or is cancelled, except the folders the add-on keeps and unfinished downloads, which the
    next attempt continues.
    """
    spec = _spec(addon_id)
    machine = machine or this_machine()
    accelerator = resolve(addon_id, preference, machine)
    fetcher = download or continue_download
    download = download or download_file
    run = run or run_process
    report = _Reporter(progress, accelerator.download_mb)
    folder = addon_dir(addon_id)
    extras = spec.extras(dict(options or {}), machine) if spec.extras else []
    files = [*accelerator.files, *(item for item in extras if not (folder / item.path).is_file())]
    root = addons_root()
    root.mkdir(parents=True, exist_ok=True)
    check_space(root, _space_needed(accelerator, files))
    keep = (*spec.keep, PARTIAL)
    if folder.exists():
        _clear_folder(folder, keep)
    folder.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    try:
        if accelerator.packages:
            uv = ensure_uv(machine, download, report, cancel)
            environment = uv_environment(folder)
            report.stage("Downloading Python…", 0.08)
            _uv(run, venv_command(uv, folder), environment, folder, report, cancel)
            report.stage("Downloading the engine…", 0.2)
            command = install_command(uv, folder, accelerator.packages)
            _uv(run, command, environment, folder, report, cancel)
        testing = 0.88 if accelerator.packages else 0.9
        if files:  # after packages, if any; otherwise downloads are most of the job
            start = testing if accelerator.packages else 0.0
            _fetch_files(files, folder, fetcher, report, cancel, (start, testing))
        program = _find_program(folder, spec.program, machine) if spec.program else ""
        candidates = [accelerator.id] if accelerator.id == "cpu" else [accelerator.id, "cpu"]
        report.stage(_testing_message(accelerator), testing)
        test = spec.smoke_test(folder, candidates, run, cancel)
        results = test.get("results") or []
        if len(candidates) > 1 and not any(result.get("ok") for result in results):
            # A device that crashes the test takes the CPU's turn down with it: try the CPU alone.
            retry = spec.smoke_test(folder, ["cpu"], run, cancel)
            test = {**retry, "results": results[:1] + (retry.get("results") or [])}
        chosen, note = _choose(test.get("results") or [], accelerator, preference)
        log.info("Add-on %s smoke test: %s", addon_id, test.get("results"))
        summary = next(a.summary for a in accelerators(addon_id, machine) if a.id == chosen)
        data = {
            "id": addon_id,
            "format": 1,
            "installed": datetime.now(UTC).isoformat(timespec="seconds"),
            "app_version": __version__,
        }
        if accelerator.packages:
            data.update(uv_version=UV_VERSION, python=PYTHON)
        data.update(requested=preference, accelerator=chosen, summary=summary, note=note)
        if accelerator.packages:
            data["packages"] = list(accelerator.packages)
        if accelerator.files:
            data["files"] = [item.name for item in accelerator.files]
        if program:
            data["program"] = program
        data["download_mb"] = accelerator.download_mb
        data.update({key: value for key, value in test.items() if key != "results"})
        data.update(
            test=test.get("results") or [],
            seconds=round(time.monotonic() - started, 1),
            # Walking 10,000 files is too slow for a UI, so the size is kept; kept folders such
            # as models change later and are measured where they're shown.
            disk_bytes=disk_usage(addon_id, spec.keep),
        )
        _write_json(folder / MANIFEST, data)
        shutil.rmtree(root / ".cache", ignore_errors=True)
        shutil.rmtree(folder / PARTIAL, ignore_errors=True)
        report.stage("Installed", 1.0)
        return data
    except BaseException:
        with contextlib.suppress(OSError):
            _clear_folder(folder, keep, failed=True)
        raise


def repair(addon_id: str, **options) -> dict:
    """Install again from scratch, with the accelerator preference used last time."""
    previous = manifest(addon_id) or {}
    return install(addon_id, previous.get("requested", "auto"), **options)


def remove(addon_id: str) -> None:
    """Delete an add-on's folder, models and all; uv and its cache go too when no add-on is
    left. Processes using the add-on must be stopped first (see AddonSpec.release_operation and
    AddonSpec.release)."""
    folder = addon_dir(addon_id)
    if folder.exists():
        _remove_folder(folder)
    root = addons_root()
    if root.is_dir() and not any(p.name in ADDONS for p in root.iterdir()):
        for leftover in (".tools", ".cache"):
            shutil.rmtree(root / leftover, ignore_errors=True)


def ensure_uv(
    machine: Machine,
    download: Downloader,
    report: "_Reporter",
    cancel: threading.Event | None,
) -> Path:
    """The pinned uv, downloaded and verified on first use."""
    target, extension = uv_target(machine)
    folder = addons_root() / ".tools" / f"uv-{UV_VERSION}"
    executable = folder / ("uv.exe" if machine.system == "Windows" else "uv")
    if executable.is_file():
        return executable
    url = UV_URL.format(version=UV_VERSION, target=target, extension=extension)
    report.stage("Downloading the installer…", 0.0)
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as scratch:
        archive = Path(scratch) / f"uv.{extension}"
        try:
            download(url, archive, report.bytes, cancel)
        except InstallCancelled:
            raise
        except httpx.HTTPStatusError as exc:
            raise AddonError(
                f"The installer couldn't be downloaded (HTTP {exc.response.status_code})"
            ) from None
        except httpx.HTTPError as exc:
            raise AddonError(_offline_message(exc)) from None
        except OSError as exc:
            raise _os_error(exc) from None
        if _sha256(archive) != UV_SHA256[target]:
            raise AddonError(
                "The downloaded installer was damaged on the way (its checksum doesn't match). "
                "Please try again."
            )
        _extract_uv(archive, extension, executable)
    return executable


def venv_command(uv: Path, folder: Path) -> list[str]:
    """Create the add-on's environment with a Python build of uv's own, never the system's."""
    return [
        str(uv), "venv", str(folder / "env"), "--python", PYTHON,
        "--python-preference", "only-managed", "--no-project",
    ]  # fmt: skip


def install_command(uv: Path, folder: Path, packages: Sequence[str]) -> list[str]:
    """Install pinned packages from wheels only (nothing to compile), resolved as of
    EXCLUDE_NEWER."""
    return [
        str(uv), "pip", "install", "--python", str(env_python(folder)),
        "--only-binary", ":all:", "--exclude-newer", EXCLUDE_NEWER, *packages,
    ]  # fmt: skip


def uv_target(machine: Machine) -> tuple[str, str]:
    """uv's release name for a machine, and its archive type."""
    arch = {"x86_64": "x86_64", "arm64": "aarch64"}.get(machine.arch)
    if arch and machine.system == "Windows":
        return f"{arch}-pc-windows-msvc", "zip"
    if arch and machine.system == "Darwin":
        return f"{arch}-apple-darwin", "tar.gz"
    if arch and machine.system == "Linux":
        return f"{arch}-unknown-linux-{'musl' if machine.musl else 'gnu'}", "tar.gz"
    raise AddonError(f"Add-ons aren't available for {machine.system} on {machine.arch} yet")


def uv_environment(folder: Path) -> dict[str, str]:
    """Environment for uv: its Python builds go into the add-on folder, its cache next to it,
    no user configuration applies, the system's certificates and proxy settings do."""
    environment = _clean_environment()
    environment.update(
        UV_PYTHON_INSTALL_DIR=str(folder / "python"),
        UV_CACHE_DIR=str(addons_root() / ".cache"),
        UV_NO_CONFIG="1",
        UV_SYSTEM_CERTS="1",
        UV_PYTHON_DOWNLOADS="automatic",
        UV_PYTHON_PREFERENCE="only-managed",
        NO_COLOR="1",
    )
    for scheme, address in _system_proxies().items():
        variable = "NO_PROXY" if scheme == "no" else f"{scheme.upper()}_PROXY"
        if variable not in environment and variable.lower() not in environment:
            environment[variable] = address
    return environment


def helper_environment() -> dict[str, str]:
    """Environment for processes running in an add-on: nothing from the user's own Python."""
    environment = _clean_environment()
    environment.update(PYTHONNOUSERSITE="1", PYTHONUTF8="1")
    return environment


def write_helper(folder: Path) -> Path:
    """Copy the OCR helper into an add-on folder (as source when this build has it, else as
    bytecode for the same Python version) and return its path. Rewritten only when changed."""
    from pdfchat.core import ocr_helper

    loader = ocr_helper.__spec__.loader
    source = None
    with contextlib.suppress(Exception):
        source = loader.get_source(ocr_helper.__name__)
    if source:
        path, data = folder / "ocr_helper.py", source.encode("utf-8")
    else:  # the frozen app keeps only bytecode inside its archive
        import marshal

        code = loader.get_code(ocr_helper.__name__)
        path = folder / "ocr_helper.pyc"
        data = importlib.util.MAGIC_NUMBER + bytes(12) + marshal.dumps(code)
    with contextlib.suppress(OSError):
        if path.read_bytes() == data:
            return path
    folder.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)
    return path


def fetch(
    item: Download,
    target: Path,
    download: Downloader,
    on_bytes: Callable[[int, int | None], None],
    cancel: threading.Event | None = None,
    checking: Callable[[], None] | None = None,
) -> None:
    """Download ``item`` to ``target`` and check its SHA-256.

    The bytes go to ``target`` + ".part" first, which a later call continues after an
    interruption or cancellation (InstallCancelled); a damaged download is deleted.
    ``checking`` is called before the checksum is computed, which takes a while for big files.
    """
    partial = target.with_name(target.name + ".part")
    target.parent.mkdir(parents=True, exist_ok=True)
    have = partial.stat().st_size if partial.is_file() else 0
    if have > item.size:
        partial.unlink()
        have = 0
    if have < item.size:
        try:
            download(item.url, partial, on_bytes, cancel)
        except InstallCancelled:
            raise
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            raise AddonError(f"Couldn't download {item.title} (HTTP {code}).") from None
        except httpx.HTTPError as exc:
            raise AddonError(_offline_message(exc)) from None
        except OSError as exc:
            raise _os_error(exc) from None
    else:
        on_bytes(have, item.size)
    if checking is not None:
        checking()
    if _sha256(partial) != item.sha256:
        partial.unlink(missing_ok=True)
        raise AddonError(
            f"The download of {item.title} was damaged on the way (its checksum doesn't match). "
            "Please try again."
        )
    os.replace(partial, target)


def unpack(archive: Path, into: Path) -> None:
    """Unpack a .zip or .tar.gz release archive into ``into``, leaving out the one folder that
    holds everything in it (as in "llama-b11669/llama-server"). Nothing may land outside."""
    into.mkdir(parents=True, exist_ok=True)
    if archive.name.endswith(".zip"):
        base = into.resolve()
        with zipfile.ZipFile(archive) as bundle:
            members = [info for info in bundle.infolist() if not info.is_dir()]
            prefix = _common_folder([info.filename for info in members])
            for info in members:
                target = (into / info.filename.removeprefix(prefix)).resolve()
                if target == base or not target.is_relative_to(base):
                    raise AddonError(f"{archive.name} holds a file outside its folder")
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(info) as source, open(target, "wb") as sink:
                    shutil.copyfileobj(source, sink, 1 << 20)
                if (info.external_attr >> 16) & 0o111:
                    target.chmod(0o755)
        return
    with tarfile.open(archive) as bundle:
        members = bundle.getmembers()
        prefix = _common_folder([member.name for member in members if not member.isdir()])
        chosen = []
        for member in members:
            name = member.name.removeprefix(prefix)
            if not name or name == prefix.rstrip("/"):
                continue
            changes = {"name": name}
            if member.islnk():
                changes["linkname"] = member.linkname.removeprefix(prefix)
            chosen.append(member.replace(**changes, deep=False))
        bundle.extractall(into, members=chosen, filter="data")


def _common_folder(names: Sequence[str]) -> str:
    """The top folder holding every name, as "top/", or "" when there is none."""
    tops = {name.split("/", 1)[0] for name in names}
    if len(tops) == 1 and all("/" in name for name in names):
        return f"{tops.pop()}/"
    return ""


def _fetch_files(
    items: Sequence[Download],
    folder: Path,
    download: Downloader,
    report: "_Reporter",
    cancel: threading.Event | None,
    span: tuple[float, float],
) -> None:
    """Download each file (the progress bar moving across ``span`` by bytes), unpacking
    archives into their folders and keeping the others where they belong."""
    total = sum(item.size for item in items) or 1
    done = 0
    for item in items:
        position = span[0] + (span[1] - span[0]) * (done / total)
        done += item.size
        end = span[0] + (span[1] - span[0]) * (done / total)
        report.stage(f"Downloading {item.title}…", position)
        report.span(position, end)
        target = folder / PARTIAL / item.name if item.unpack else folder / item.path

        def checking(item: Download = item, end: float = end) -> None:
            report.stage(f"Checking {item.title}…", end)

        fetch(item, target, download, report.bytes, cancel, checking)
        if item.unpack:
            report.stage(f"Unpacking {item.title}…", end)
            try:
                unpack(target, folder / item.path)
            except OSError as exc:
                raise _os_error(exc) from None
            except (zipfile.BadZipFile, tarfile.TarError, ValueError) as exc:
                raise AddonError(f"Couldn't unpack {item.title}: {exc}") from None
            target.unlink(missing_ok=True)


def _find_program(folder: Path, name: str, machine: Machine) -> str:
    """The path of an add-on's program among its unpacked files, relative to its folder."""
    executable = f"{name}.exe" if machine.system == "Windows" else name
    for path in sorted(folder.rglob(executable)):
        relative = path.relative_to(folder)
        if relative.parts[0] != PARTIAL and path.is_file():
            return relative.as_posix()
    raise AddonError(f"The download doesn't contain {executable}.")


def _space_needed(accelerator: Accelerator, files: Sequence[Download]) -> int:
    """Bytes of free space an installation needs: room for packages, uv's cache and unpacked
    archives, and the files kept as they are."""
    needed = accelerator.download_mb * 1_000_000 * SPACE_FACTOR if accelerator.packages else 0
    return needed + sum(item.size * (SPACE_FACTOR if item.unpack else 1) for item in files)


def _clear_folder(folder: Path, keep: Sequence[str], *, failed: bool = False) -> None:
    """Delete an add-on folder except the sub-folders in ``keep``; after a failed installation
    empty kept folders go too, and the folder itself when nothing is left."""
    if not folder.exists():
        return
    try:
        for child in folder.iterdir():
            if child.name in keep and child.is_dir():
                if failed and not any(child.iterdir()):
                    child.rmdir()
            elif child.is_dir() and not child.is_symlink():
                _remove_tree(child)
            else:
                _remove_file(child)
        if failed and not any(folder.iterdir()):
            folder.rmdir()
    except OSError as exc:
        if failed:
            raise
        raise AddonError(
            "Some of the add-on's files are in use. Close the documents being recognized, or "
            f"restart PDF Chat, and try again. ({exc.strerror or exc})"
        ) from None


def _choose(results: list[dict], requested: Accelerator, preference: str) -> tuple[str, str]:
    """The accelerator to use after the smoke test, and a note when it isn't the one asked for."""
    by_id = {result.get("accelerator"): result for result in results}
    device, cpu = by_id.get(requested.id) if requested.id != "cpu" else None, by_id.get("cpu")
    if device and device.get("ok"):
        if (
            preference == "auto"
            and cpu
            and cpu.get("ok")
            and cpu.get("seconds", 1e9) * 1.25 < device.get("seconds", 0)
        ):
            return "cpu", f"{requested.title} was slower than the CPU here, so the CPU is used."
        return requested.id, ""
    if cpu and cpu.get("ok"):
        if device:
            reason = device.get("error") or "it didn't run"
            return "cpu", f"{requested.title} didn't work here ({reason}), so the CPU is used."
        return "cpu", ""
    failure = (cpu or device or {}).get("error") or "the test didn't finish"
    raise AddonError(f"The add-on was installed but doesn't run on this computer: {failure}")


def _testing_message(accelerator: Accelerator) -> str:
    if accelerator.id == "cpu":
        return "Testing the engine…"
    return f"Testing {accelerator.title} on this computer…"


def _uv(
    run: Runner,
    command: list[str],
    environment: dict[str, str],
    folder: Path,
    report: "_Reporter",
    cancel: threading.Event | None,
) -> None:
    lines: list[str] = []

    def on_line(line: str) -> None:
        lines.append(line)
        report.uv_line(line)

    log.info("Running %s", " ".join(command))
    code = run(command, env=environment, cwd=folder, on_line=on_line, cancel=cancel)
    if code != 0:
        log.warning("uv failed (%s):\n%s", code, "\n".join(lines[-40:]))
        raise AddonError(_uv_error(lines, code))


def _uv_error(lines: list[str], code: int) -> str:
    text = "\n".join(lines).lower()
    last = next((line for line in reversed(lines) if line.strip()), f"exit code {code}")
    if any(words in text for words in DISK_FULL):
        return "There isn't enough free disk space to install the add-on."
    if any(words in text for words in NO_WHEELS):
        return f"The add-on isn't available for this computer's system. ({last.strip()})"
    if any(words in text for words in OFFLINE):
        return (
            "Couldn't download the add-on. Check your internet connection (and proxy "
            f"settings), then try again. ({last.strip()})"
        )
    return f"The installation stopped with an error: {last.strip()}"


class _Reporter:
    """Turns download bytes and uv's output into Progress for the caller."""

    def __init__(self, callback: Callable[[Progress], None] | None, download_mb: int) -> None:
        self._callback = callback
        self._expected = max(download_mb, 1) * 1_000_000
        self._announced: dict[str, float] = {}
        self._finished = 0.0
        self._message = ""
        self._fraction = 0.0
        self._span = (0.0, 0.07)

    def stage(self, message: str, fraction: float) -> None:
        self._message, self._fraction = message, fraction
        self._emit(Progress(message, fraction))

    def span(self, start: float, end: float) -> None:
        """The share of the job the next download fills (at first uv's: 0 to 7%)."""
        self._span = (start, end)

    def bytes(self, done: int, total: int | None) -> None:
        start, end = self._span
        share = min(done / total, 1.0) if total else 0.0
        detail = _megabytes(done) + (f" of {_megabytes(total)}" if total else "")
        fraction = end if share == 1 else start + (end - start) * share
        self._emit(Progress(self._message, fraction, detail))

    def uv_line(self, line: str) -> None:
        text = line.strip()
        if found := re.match(r"Downloading (\S+).*\(([\d.]+)\s*([KMG])iB\)", text):
            size = float(found.group(2)) * 1024 ** "KMG".index(found.group(3)) * 1024
            self._announced[found.group(1)] = size
        elif found := re.match(r"Download(?:ed|ing) (\S+)$", text):
            self._finished += self._announced.pop(found.group(1), 0.0)
        if self._fraction >= 0.2:  # the package stage: from 20% to 88%, by bytes downloaded
            share = min(self._finished / self._expected, 1.0)
            self._emit(Progress(self._message, 0.2 + 0.68 * share, text))
        else:
            self._emit(Progress(self._message, self._fraction, text))

    def _emit(self, progress: Progress) -> None:
        if self._callback is not None:
            self._callback(progress)


def _megabytes(count: int) -> str:
    return f"{count / 1_000_000:.1f} MB"


def check_space(folder: Path, needed: int) -> None:
    free = shutil.disk_usage(folder).free
    if free < needed:
        raise AddonError(
            f"There isn't enough free disk space: the add-on needs about {_size(needed)}, and "
            f"{_size(free)} is free."
        )


def _size(count: float) -> str:
    return f"{count / 1e9:.1f} GB" if count >= 1e9 else f"{count / 1e6:.0f} MB"


def size_text(download_mb: int) -> str:
    """A download size for people: "about 150 MB", "about 1.7 GB"."""
    if download_mb >= 1000:
        return f"about {download_mb / 1000:.1f} GB"
    return f"about {download_mb} MB"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _extract_uv(archive: Path, extension: str, executable: Path) -> None:
    """Take only the uv program out of its release archive."""
    if extension == "zip":
        with zipfile.ZipFile(archive) as bundle:
            data = bundle.read("uv.exe")
    else:
        with tarfile.open(archive, "r:gz") as bundle:
            member = next(
                (m for m in bundle.getmembers() if m.isfile() and Path(m.name).name == "uv"), None
            )
            extracted = bundle.extractfile(member) if member else None
            if extracted is None:
                raise AddonError("The downloaded installer doesn't contain uv")
            data = extracted.read()
    temporary = executable.with_name(executable.name + ".tmp")
    temporary.write_bytes(data)
    temporary.chmod(0o755)
    os.replace(temporary, executable)


def download_file(
    url: str,
    target: Path,
    on_bytes: Callable[[int, int | None], None],
    cancel: threading.Event | None = None,
    *,
    resume: bool = False,
) -> None:
    """Stream ``url`` into ``target``, honoring the system's proxy settings and certificates.
    With ``resume``, when ``target`` already holds the start of the file only the rest is
    downloaded, if the server allows (otherwise the whole file again)."""
    proxy = None if urllib.request.proxy_bypass(httpx.URL(url).host) else (
        _system_proxies().get("https")
    )  # fmt: skip
    have = target.stat().st_size if resume and target.is_file() else 0
    client = httpx.Client(
        follow_redirects=True,
        timeout=httpx.Timeout(30.0),
        verify=_ssl_context(),
        proxy=proxy,
        headers={"User-Agent": f"PDF-Chat/{__version__}"},
    )
    with client:
        if have:
            with client.stream("GET", url, headers={"Range": f"bytes={have}-"}) as response:
                if response.status_code != 416:  # else the part is no start of this file
                    _save(response, target, have, on_bytes, cancel)
                    return
        with client.stream("GET", url) as response:
            _save(response, target, 0, on_bytes, cancel)


def continue_download(
    url: str,
    target: Path,
    on_bytes: Callable[[int, int | None], None],
    cancel: threading.Event | None = None,
) -> None:
    """:func:`download_file` continuing what ``target`` holds: for big files kept between
    attempts (see :func:`fetch`)."""
    download_file(url, target, on_bytes, cancel, resume=True)


def _save(
    response: httpx.Response,
    target: Path,
    have: int,
    on_bytes: Callable[[int, int | None], None],
    cancel: threading.Event | None,
) -> None:
    """Write a download to ``target``: after its first ``have`` bytes when the server sent
    only the rest (206), else over it."""
    response.raise_for_status()
    length = int(response.headers.get("content-length") or 0)
    resumed = bool(have) and response.status_code == 206
    done = have if resumed else 0
    total = (done + length) or None
    with open(target, "ab" if resumed else "wb") as handle:
        for chunk in response.iter_bytes(1 << 16):
            if cancel is not None and cancel.is_set():
                raise InstallCancelled("Cancelled")
            handle.write(chunk)
            done += len(chunk)
            on_bytes(done, total)


def run_process(
    command: Sequence[str],
    *,
    env: dict[str, str],
    cwd: Path,
    on_line: Callable[[str], None],
    cancel: threading.Event | None = None,
) -> int:
    """Run a program without a console window, passing each output line to ``on_line`` (from
    another thread) until it exits; stops it when ``cancel`` is set (InstallCancelled)."""
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        process = subprocess.Popen(
            list(command),
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        raise _os_error(exc) from None

    def read() -> None:
        for line in process.stdout:
            on_line(line.rstrip("\r\n"))

    reader = threading.Thread(target=read, name="addon-output", daemon=True)
    reader.start()
    while True:
        try:
            code = process.wait(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            if cancel is not None and cancel.is_set():
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                reader.join(2)
                raise InstallCancelled("Cancelled") from None
    reader.join(5)
    return code


def clean_environment() -> dict[str, str]:
    """This process's environment without the variables that would steer another Python."""
    return _clean_environment()


def _clean_environment() -> dict[str, str]:
    stray = (
        "PYTHONHOME",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "UV_PYTHON",
    )
    return {key: value for key, value in os.environ.items() if key.upper() not in stray}


def _system_proxies() -> dict[str, str]:
    """Proxies from the environment or, on Windows and macOS, the system settings."""
    found = urllib.request.getproxies()
    return {key: value for key, value in found.items() if key in ("http", "https", "no")}


def _ssl_context() -> ssl.SSLContext:
    """Trusts the usual public authorities and the system's own (company) certificates."""
    import certifi

    context = ssl.create_default_context(cafile=certifi.where())
    with contextlib.suppress(ssl.SSLError, OSError):
        context.load_default_certs()
    return context


def _offline_message(error: Exception) -> str:
    return (
        "Couldn't connect to the internet to download the add-on. Check your connection "
        f"(and proxy settings), then try again. ({type(error).__name__})"
    )


def _os_error(error: OSError) -> AddonError:
    if error.errno == 28 or getattr(error, "winerror", None) == 112:
        return AddonError("There isn't enough free disk space to install the add-on.")
    return AddonError(f"Couldn't write the add-on's files: {error.strerror or error}")


def _write_json(path: Path, data: dict) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def _remove_folder(folder: Path) -> None:
    try:
        _remove_tree(folder)
    except OSError as exc:
        raise AddonError(
            "Some of the add-on's files are in use. Close the documents being recognized, or "
            f"restart PDF Chat, and try again. ({exc.strerror or exc})"
        ) from None


def _remove_tree(folder: Path) -> None:
    """Delete a folder, including read-only files (Windows marks some package files so)."""

    def retry(function, path, _info) -> None:
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)
        function(path)

    shutil.rmtree(folder, onexc=retry)


def _remove_file(path: Path) -> None:
    """Delete a file or link, including a read-only one."""
    try:
        path.unlink()
    except PermissionError:
        os.chmod(path, 0o700)
        path.unlink()


def _spec(addon_id: str) -> AddonSpec:
    try:
        return ADDONS[addon_id]
    except KeyError:
        raise AddonError(f"There's no add-on called {addon_id!r}") from None
