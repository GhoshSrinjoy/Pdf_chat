"""Add-ons: optional features that the standard download leaves out, installed on demand.

An add-on is a set of Python packages installed into an environment of its own under the user's
data folder (``data_dir()/addons/<id>``), never into the app's install folder. The frozen app has
no pip or venv, so a pinned release of uv (Astral's Python package manager) is downloaded and its
SHA-256 checked; uv then fetches a Python build of its own and the pinned packages. Code runs in
that environment in a separate process: for text recognition that is
:mod:`pdfchat.core.ocr_helper`, which works the same from source and from the frozen app.

The "ocr" add-on is RapidOCR on ONNX Runtime. ONNX Runtime comes in builds for different
accelerators (DirectML on Windows, Core ML on Apple silicon, CUDA for NVIDIA cards on Linux, or
the CPU); :func:`accelerators` lists what this computer can use, best first, and a smoke test
after installing confirms which one really works, falling back to the CPU. The outcome is kept in
the add-on's ``addon.json``. Nothing here uses Qt; the UI runs these functions on a worker thread.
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
    """Graphics adapters (Windows)."""
    nvidia_driver: int | None = None
    """Major version of the NVIDIA driver (Linux)."""
    musl: bool = False


@dataclass(frozen=True)
class Accelerator:
    """One way to run an add-on: the hardware it uses and the packages that needs."""

    id: str
    """"directml", "coreml", "cuda" or "cpu"."""
    title: str
    where: str
    """Where the work happens, for sentences: "on your graphics card (DirectML)"."""
    summary: str
    """What the add-on does there, for status lines: "RapidOCR on the CPU"."""
    packages: tuple[str, ...]
    download_mb: int
    """The download, the installer (uv) and a Python build included, in MB."""
    note: str = ""


@dataclass(frozen=True)
class AddonSpec:
    id: str
    title: str
    description: str
    accelerators: Callable[[Machine], list[Accelerator]]
    """Usable accelerators for a machine, best first; the CPU last."""
    smoke_test: Callable[[Path, list[str], "Runner", threading.Event | None], dict]
    """Run the installed add-on with each accelerator id; returns {"results": [...], ...}."""
    release_operation: str | None = None
    """An engine operation that stops processes using the add-on, run before removing it."""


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
    gpus = tuple(_windows_gpus()) if system == "Windows" else ()
    driver = _nvidia_driver() if system == "Linux" else None
    musl = system == "Linux" and platform.libc_ver()[0] != "glibc" and _has_musl()
    return Machine(system, arch, gpus, driver, musl)


def _apple_silicon() -> bool:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        found = subprocess.run(
            ["sysctl", "-n", "hw.optional.arm64"], capture_output=True, text=True, timeout=5
        )
        return found.stdout.strip() == "1"
    return False


def _windows_gpus() -> list[str]:
    """Names of the display adapters with a driver, from the registry."""
    try:
        import winreg
    except ImportError:
        return []
    names = []
    key = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    with contextlib.suppress(OSError), winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as root:
        for index in range(64):
            try:
                name = winreg.EnumKey(root, index)
            except OSError:
                break
            with contextlib.suppress(OSError), winreg.OpenKey(root, name) as adapter:
                names.append(str(winreg.QueryValueEx(adapter, "DriverDesc")[0]))
    return usable_adapters(names)


def usable_adapters(names: Sequence[str]) -> list[str]:
    """The display adapters that can run DirectML work: no virtual or basic ones."""
    return [n for n in names if not any(word in n.lower() for word in VIRTUAL_ADAPTERS)]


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
    for line in reversed(lines):
        if line.startswith("@@result "):
            return json.loads(line.removeprefix("@@result "))
    tail = " ".join(lines[-3:])[-300:]
    error = f"The test stopped (exit code {code}): {tail}" if tail else f"exit code {code}"
    return {"results": [{"accelerator": c, "ok": False, "error": error} for c in candidates]}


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
    )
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
    if not isinstance(data, dict) or not env_python(folder).is_file():
        return None
    return data


def disk_usage(addon_id: str) -> int:
    """Bytes the add-on takes on disk."""
    total = 0
    for root, _dirs, files in os.walk(addon_dir(addon_id)):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, name)).st_size
    return total


# Installing


def install(
    addon_id: str,
    preference: str = "auto",
    *,
    progress: Callable[[Progress], None] | None = None,
    cancel: threading.Event | None = None,
    download: Downloader | None = None,
    run: Runner | None = None,
    machine: Machine | None = None,
) -> dict:
    """Install (or reinstall) an add-on and return its manifest.

    ``preference`` is "auto" or an accelerator id from :func:`accelerators`. ``progress`` may
    be called from this thread or from the one reading uv's output; setting ``cancel`` stops the
    job soon after (InstallCancelled). Anything half-installed is removed when the job fails or
    is cancelled.
    """
    spec = _spec(addon_id)
    machine = machine or this_machine()
    accelerator = resolve(addon_id, preference, machine)
    download = download or download_file
    run = run or run_process
    report = _Reporter(progress, accelerator.download_mb)
    folder = addon_dir(addon_id)
    root = addons_root()
    root.mkdir(parents=True, exist_ok=True)
    _check_space(root, accelerator.download_mb)
    if folder.exists():
        _remove_folder(folder)
    folder.mkdir(parents=True)
    started = time.monotonic()
    try:
        uv = ensure_uv(machine, download, report, cancel)
        environment = uv_environment(folder)
        report.stage("Downloading Python…", 0.08)
        _uv(run, venv_command(uv, folder), environment, folder, report, cancel)
        report.stage("Downloading the engine…", 0.2)
        command = install_command(uv, folder, accelerator.packages)
        _uv(run, command, environment, folder, report, cancel)
        candidates = [accelerator.id] if accelerator.id == "cpu" else [accelerator.id, "cpu"]
        report.stage(_testing_message(accelerator), 0.88)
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
            "uv_version": UV_VERSION,
            "python": PYTHON,
            "requested": preference,
            "accelerator": chosen,
            "summary": summary,
            "note": note,
            "packages": list(accelerator.packages),
            "download_mb": accelerator.download_mb,
            "test": test.get("results") or [],
            "languages": test.get("languages") or [],
            "onnxruntime": test.get("onnxruntime", ""),
            "seconds": round(time.monotonic() - started, 1),
            "disk_bytes": disk_usage(addon_id),  # walking 10,000 files is too slow for a UI
        }
        _write_json(folder / MANIFEST, data)
        shutil.rmtree(root / ".cache", ignore_errors=True)
        report.stage("Installed", 1.0)
        return data
    except BaseException:
        with contextlib.suppress(OSError):
            _remove_tree(folder)
        raise


def repair(addon_id: str, **options) -> dict:
    """Install again from scratch, with the accelerator preference used last time."""
    previous = manifest(addon_id) or {}
    return install(addon_id, previous.get("requested", "auto"), **options)


def remove(addon_id: str) -> None:
    """Delete an add-on's folder; uv and its cache go too when no add-on is left. Processes
    using the add-on must be stopped first (see AddonSpec.release_operation)."""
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

    def stage(self, message: str, fraction: float) -> None:
        self._message, self._fraction = message, fraction
        self._emit(Progress(message, fraction))

    def bytes(self, done: int, total: int | None) -> None:
        share = done / total if total else 0.0
        detail = _megabytes(done) + (f" of {_megabytes(total)}" if total else "")
        self._emit(Progress(self._message, 0.07 * share, detail))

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


def _check_space(folder: Path, download_mb: int) -> None:
    needed = download_mb * 1_000_000 * SPACE_FACTOR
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
) -> None:
    """Stream ``url`` into ``target``, honoring the system's proxy settings and certificates."""
    proxy = None if urllib.request.proxy_bypass(httpx.URL(url).host) else (
        _system_proxies().get("https")
    )  # fmt: skip
    client = httpx.Client(
        follow_redirects=True,
        timeout=httpx.Timeout(30.0),
        verify=_ssl_context(),
        proxy=proxy,
        headers={"User-Agent": f"PDF-Chat/{__version__}"},
    )
    with client, client.stream("GET", url) as response:
        response.raise_for_status()
        total = int(response.headers.get("content-length") or 0) or None
        done = 0
        with open(target, "wb") as handle:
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


def _spec(addon_id: str) -> AddonSpec:
    try:
        return ADDONS[addon_id]
    except KeyError:
        raise AddonError(f"There's no add-on called {addon_id!r}") from None
