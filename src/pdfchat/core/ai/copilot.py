"""GitHub Copilot in chat: Claude, GPT and other models through the user's Copilot plan.

Copilot plans, Copilot Free included, cover models from Anthropic, OpenAI, Google and others, so
this is how chat reaches Claude without an API key. Three parts:

* Signing in is GitHub's device flow for this app's own GitHub OAuth app, which ships only a
  client id: GitHub shows a short code, the user enters it at github.com/login/device, and the
  app polls until GitHub hands over a user access token. The token is kept in a file encrypted
  with a key held in the system keychain, like the ChatGPT sign-in.
* The Copilot runtime (GitHub's Copilot SDK for Python and the Copilot CLI runtime it drives) is
  installed on request into an environment of its own under the add-ons folder, with the same
  pinned uv the other add-ons use. Nothing of it ships with the app.
* Answers come from a small helper process run in that environment. It reads one request and
  writes its replies as JSON objects, each prefixed with its length, over stdin and stdout;
  closing its stdin cancels the request.

GitHub's documentation for this route: the SDK's "GitHub OAuth" authentication method
(https://docs.github.com/en/copilot/how-tos/copilot-sdk/auth/authenticate) and the device flow
(https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps).
"""

import collections
import contextlib
import hashlib
import json
import logging
import os
import platform
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from pdfchat import APP_ID, APP_NAME, __version__
from pdfchat.core.addons import (
    PYTHON,
    UV_VERSION,
    AddonError,
    InstallCancelled,
    Machine,
    Progress,
    addons_root,
    download_file,
    ensure_uv,
    env_python,
    helper_environment,
    install_command,
    run_process,
    this_machine,
    uv_environment,
    venv_command,
)
from pdfchat.core.paths import data_dir

from . import AIError
from .auth import AuthError, SignInCancelled, SignInRequired
from .providers import ChatProvider, SetupNeeded, UsageLimitReached
from .secrets import KeyStore, SecretFile, SecretFileError

log = logging.getLogger(__name__)

CLIENT_ID = ""
"""The client id of PDF Chat's GitHub OAuth app (device flow enabled; there is no secret).
Empty until the project registers the app; ``PDFCHAT_GITHUB_CLIENT_ID`` overrides it."""
CLIENT_ID_VARIABLE = "PDFCHAT_GITHUB_CLIENT_ID"
SCOPE = "read:user"
"""Read-only access to the profile: enough to name the account and to use Copilot."""
DEVICE_CODE_URL = "https://github.com/login/device/code"
TOKEN_URL = "https://github.com/login/oauth/access_token"
DEVICE_URL = "https://github.com/login/device"
USER_URL = "https://api.github.com/user"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
USAGE_URL = "https://github.com/settings/billing"
"""Where people see how much of their Copilot allowance is used, and raise their budget."""
PLANS_URL = "https://github.com/features/copilot/plans"
APPLICATIONS_URL = "https://github.com/settings/applications"
"""Where people revoke an app's access to their GitHub account."""
USER_AGENT = f"{APP_ID}/{__version__}"
HTTP_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
REFRESH_MARGIN = 300.0
"""Renew an expiring access token once it has less than this many seconds left."""
DEFAULT_INTERVAL = 5.0
"""Seconds between polls when GitHub doesn't say, and the step added on ``slow_down``."""
CREDENTIALS_FILE = "copilot-credentials.bin"
CREDENTIALS_KEY_ID = "copilot-credentials-key"

ADDON_ID = "copilot"
SDK_VERSION = "1.0.22"
"""github-copilot-sdk, published 2026-10-14; it pins Copilot runtime 1.0.98."""
RUNTIME_VERSION = "1.0.98"
RUNTIME_MB = {
    "win32-x64": 67, "win32-arm64": 72, "darwin-arm64": 70, "darwin-x64": 81,
    "linux-x64": 77, "linux-arm64": 79, "linuxmusl-x64": 79, "linuxmusl-arm64": 76,
}  # fmt: skip
"""Download size of the Copilot runtime 1.0.98 package for each platform, in MB."""
ENVIRONMENT_MB = 27
"""Python (22 MB) and the SDK with its packages (4.4 MB), as measured on Windows."""
UV_MB = 18
"""The installer, downloaded only when no add-on has fetched it yet."""
SPACE_FACTOR = 5
"""Free space needed, as a multiple of the download: unpacked files are bigger."""
MANIFEST = "addon.json"
HELPER_FILE = "copilot_helper.py"
MAX_FRAME = 64 * 1024 * 1024
LIST_TIMEOUT = 120.0
"""Seconds to wait for the model list: the runtime starts and signs in first."""
STREAM_TIMEOUT = 300.0
"""Longest pause between two parts of an answer: a model may reason for minutes."""
STOP_WAIT = 5.0
"""Seconds a helper gets to stop cleanly after its request is cancelled."""
AUTO = "auto"
"""Copilot's automatic model choice, the only choice on Copilot Free."""

NOT_CONFIGURED = (
    f"GitHub sign-in isn't set up in this copy of {APP_NAME}, so GitHub Copilot can't be used."
)
SIGN_IN_NEEDED = "Sign in with GitHub in AI Settings to use GitHub Copilot."
SESSION_ENDED = "Your GitHub sign-in has ended. Sign in with GitHub again in AI Settings."
SIGN_IN_AGAIN = (
    "GitHub didn't accept your sign-in. Sign in with GitHub again in AI Settings, or check "
    f"that {APP_NAME} still has access in your GitHub settings."
)
NO_PLAN = (
    "Your GitHub account doesn't have a GitHub Copilot plan that works here. Copilot Free is "
    f"enough: {PLANS_URL}"
)
LIMIT = (
    f"You've reached your GitHub Copilot usage limit for now. You can review it in your GitHub "
    f"billing settings: {USAGE_URL}"
)
RUNTIME_MISSING = (
    "The GitHub Copilot runtime is missing or damaged. Reinstall it in AI Settings "
    "(GitHub Copilot, Reinstall runtime)."
)


class CopilotLimitReached(UsageLimitReached):
    """The Copilot plan's allowance, or a budget set for it, is used up for now."""

    manage_url = USAGE_URL

    def __init__(self, message: str = "") -> None:
        super().__init__(message or LIMIT)


class SignInRejected(SetupNeeded):
    """GitHub refused the access token: it was revoked, or it expired."""

    def __init__(self, message: str = SIGN_IN_AGAIN) -> None:
        super().__init__(message)


@dataclass(frozen=True)
class GitHubAccount:
    """The GitHub account that is signed in."""

    login: str
    name: str
    user_id: int

    @property
    def label(self) -> str:
        """How to name the account to its owner: the user name GitHub shows."""
        return self.login or self.name or "your GitHub account"


@dataclass(frozen=True)
class DeviceCode:
    """What the user needs to approve the sign-in: a code to enter at an address."""

    user_code: str
    verification_uri: str
    expires_in: float
    interval: float


def configured_client_id() -> str:
    """The GitHub OAuth app's client id: the environment's override, else the built-in one."""
    return os.environ.get(CLIENT_ID_VARIABLE, "").strip() or CLIENT_ID


# Signing in


class CopilotAuth:
    """This computer's GitHub sign-in for Copilot: signing in and out, and access tokens.

    GitHub OAuth apps hand out tokens that last until revoked, unless the app opts in to tokens
    that expire after eight hours; those come with a refresh token, which a device-flow sign-in
    may use without a client secret. Both kinds are handled.
    """

    def __init__(
        self,
        store: KeyStore,
        *,
        path: Path | None = None,
        client_id: str | None = None,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        """``client_id`` replaces the configured one; ``transport``, ``clock`` and ``sleep``
        (which waits between polls instead of the cancellable default) are for tests."""
        self.path = Path(path) if path is not None else data_dir() / CREDENTIALS_FILE
        self._store = store
        self._file = SecretFile(self.path, store, CREDENTIALS_KEY_ID)
        self._client_id = client_id
        self._transport = transport
        self._clock = clock
        self._sleep = sleep
        self._lock = _lock_for(self.path)

    @property
    def client_id(self) -> str:
        return configured_client_id() if self._client_id is None else self._client_id

    def configured(self) -> bool:
        """Whether this build can sign in: it knows its GitHub OAuth app."""
        return bool(self.client_id)

    def available(self) -> bool:
        """Whether a working keychain exists, so a sign-in can be kept."""
        return self._store.available()

    def account(self) -> GitHubAccount | None:
        """The signed-in account, read from this computer only; ``None`` when signed out."""
        record = self._load()
        if not record.get("access_token"):
            return None
        return GitHubAccount(
            login=str(record.get("login") or ""),
            name=str(record.get("name") or ""),
            user_id=int(_number(record.get("user_id"))),
        )

    def sign_in(
        self,
        *,
        on_code: Callable[[DeviceCode], None],
        opener: Callable[[str], bool] | None = None,
        cancel: threading.Event | None = None,
    ) -> "DeviceSignIn":
        """An attempt at signing in, to :meth:`DeviceSignIn.run` on a worker thread.

        ``on_code`` receives the code to show, from the worker thread; ``opener`` then shows
        GitHub's page for entering it (by default in the system browser). Setting ``cancel``
        stops the attempt.
        """
        return DeviceSignIn(self, on_code=on_code, opener=opener or webbrowser.open, cancel=cancel)

    def access_token(self, *, rejected: str | None = None) -> str:
        """A current access token, renewed first when it expires soon or was ``rejected``.

        Raises :class:`SignInRequired` when there is no usable sign-in, :class:`SignInRejected`
        when a rejected token can't be renewed, and :class:`AuthError` when renewing fails for
        now, e.g. offline.
        """
        with self._lock:
            record = self._load()
            token = record.get("access_token")
            if not token:
                raise SignInRequired(SIGN_IN_NEEDED)
            if token != rejected and not self._due(record):
                return str(token)
            if not record.get("refresh_token"):
                if token == rejected:
                    raise SignInRejected()
                self._forget()
                raise SignInRequired(SESSION_ENDED)
            return self._refresh(record)

    def renewable(self) -> bool:
        """Whether the access token can be renewed without signing in again."""
        return bool(self._load().get("refresh_token"))

    def sign_out(self) -> None:
        """Forget the sign-in on this computer.

        GitHub only lets an app revoke its tokens with a client secret, which an app on
        people's computers can't keep, so revoking is left to the GitHub settings page
        (:data:`APPLICATIONS_URL`).
        """
        with self._lock:
            self._forget()

    # Tokens

    def _due(self, record: dict) -> bool:
        expires_at = _number(record.get("expires_at"))
        return bool(expires_at) and self._clock() >= expires_at - REFRESH_MARGIN

    def _refresh(self, record: dict) -> str:
        reply = self._post(
            TOKEN_URL,
            {
                "client_id": str(record.get("client_id") or self.client_id),
                "grant_type": "refresh_token",
                "refresh_token": str(record["refresh_token"]),
            },
            "renew your GitHub sign-in",
        )
        error = str(reply.get("error") or "")
        if error in ("bad_refresh_token", "invalid_grant", "unauthorized_client"):
            self._forget()
            raise SignInRequired(SESSION_ENDED)
        if error or not reply.get("access_token"):
            detail = str(reply.get("error_description") or error or "no token came back")
            raise AuthError(f"Couldn't renew your GitHub sign-in{_aside(detail)}. Try again.")
        record.update(self._token_fields(reply, record))
        self._save(record)
        return str(record["access_token"])

    def _token_fields(self, reply: dict, previous: dict | None = None) -> dict:
        now = self._clock()
        fields = {
            "access_token": str(reply["access_token"]),
            "token_type": str(reply.get("token_type") or "bearer"),
            "scope": str(reply.get("scope") or (previous or {}).get("scope") or ""),
            "refresh_token": str(
                reply.get("refresh_token") or (previous or {}).get("refresh_token") or ""
            ),
            "saved_at": now,
        }
        expires_in = _number(reply.get("expires_in"))
        fields["expires_at"] = now + expires_in if expires_in else 0.0
        refresh_in = _number(reply.get("refresh_token_expires_in"))
        if refresh_in:
            fields["refresh_expires_at"] = now + refresh_in
        return fields

    def _complete(self, reply: dict) -> GitHubAccount:
        """Keep the tokens of a finished sign-in, with the account they belong to."""
        record = {"client_id": self.client_id, **self._token_fields(reply)}
        profile = self._profile(record["access_token"])
        login = profile.get("login")
        name = profile.get("name")
        user_id = profile.get("id")
        record.update(
            login=login if isinstance(login, str) else "",
            name=name if isinstance(name, str) else "",
            user_id=user_id if isinstance(user_id, int) else 0,
        )
        with self._lock:
            self._save(record)
        account = self.account()
        if account is None:
            raise AuthError("Couldn't keep the GitHub sign-in. Try again.")
        return account

    def _profile(self, token: str) -> dict:
        with self._network("read your GitHub profile"), self._client() as http:
            response = http.get(
                USER_URL,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
            if response.status_code != 200:
                raise AuthError(
                    f"GitHub didn't share your profile (HTTP {response.status_code}). Try again."
                )
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("expected a JSON object")
            return body

    def _post(self, url: str, form: dict[str, str], action: str) -> dict:
        """POST ``form``; GitHub's OAuth endpoints answer errors in the body, usually with 200."""
        with self._network(action), self._client() as http:
            response = http.post(url, data=form, headers={"Accept": "application/json"})
            try:
                body = response.json()
            except ValueError:
                body = None
            if not isinstance(body, dict):
                if response.status_code != 200:
                    raise AuthError(
                        f"GitHub returned HTTP {response.status_code}. Couldn't {action}."
                    )
                raise ValueError("expected a JSON object")
            if response.status_code != 200 and not body.get("error"):
                body["error"] = f"http_{response.status_code}"
            return body

    @contextlib.contextmanager
    def _network(self, action: str) -> Iterator[None]:
        try:
            yield
        except AuthError:
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise AuthError("Can't reach GitHub. Check your internet connection.") from None
        except httpx.TimeoutException:
            raise AuthError(f"GitHub took too long to respond. Couldn't {action}.") from None
        except httpx.HTTPError as exc:
            raise AuthError(f"Couldn't {action}: {exc}") from None
        except (ValueError, KeyError, TypeError):
            log.warning("Unreadable reply from GitHub", exc_info=True)
            raise AuthError(
                f"GitHub sent a reply that couldn't be read. Couldn't {action}."
            ) from None

    def _client(self) -> httpx.Client:
        return httpx.Client(
            timeout=HTTP_TIMEOUT, transport=self._transport, headers={"User-Agent": USER_AGENT}
        )

    # The credentials file

    def _load(self) -> dict:
        try:
            return self._file.read() or {}
        except SecretFileError as exc:
            log.warning("Ignoring the saved GitHub sign-in: %s", exc)
            return {}

    def _save(self, record: dict) -> None:
        try:
            self._file.write(record)
        except SecretFileError as exc:
            raise AuthError(f"Couldn't keep the GitHub sign-in. {exc}") from None

    def _forget(self) -> None:
        try:
            self._file.delete()
        except SecretFileError:
            log.warning("Couldn't remove the GitHub sign-in", exc_info=True)


class DeviceSignIn:
    """One attempt at signing in with GitHub's device flow.

    :meth:`run` asks GitHub for a code, hands it to ``on_code``, opens the page where it is
    entered and polls until the user approves, declines or the code expires. :meth:`cancel`
    may be called from any thread.
    """

    def __init__(
        self,
        auth: CopilotAuth,
        *,
        on_code: Callable[[DeviceCode], None],
        opener: Callable[[str], bool],
        cancel: threading.Event | None,
    ) -> None:
        self._auth = auth
        self._on_code = on_code
        self._opener = opener
        self._cancelled = cancel if cancel is not None else threading.Event()

    def cancel(self) -> None:
        """Stop waiting; :meth:`run` then raises :class:`SignInCancelled`."""
        self._cancelled.set()

    def run(self) -> GitHubAccount:
        """Sign in and keep the token, or raise :class:`AuthError` saying what went wrong."""
        auth = self._auth
        if not auth.configured():
            raise AuthError(NOT_CONFIGURED)
        if not auth.available():
            raise AuthError(
                f"No system keychain is available, so {APP_NAME} can't keep you signed in."
            )
        self._check()
        code = self._request_code()
        self._check()
        self._on_code(code)
        self._open(code.verification_uri)
        reply = self._poll(code)
        self._check()
        return auth._complete(reply)

    def _request_code(self) -> DeviceCode:
        reply = self._auth._post(
            DEVICE_CODE_URL, {"client_id": self._auth.client_id, "scope": SCOPE}, "start signing in"
        )
        if error := reply.get("error"):
            if error == "device_flow_disabled":
                raise AuthError(NOT_CONFIGURED)
            detail = str(reply.get("error_description") or error)
            raise AuthError(f"GitHub couldn't start the sign-in{_aside(detail)}.")
        user_code, device_code = reply.get("user_code"), reply.get("device_code")
        if not isinstance(user_code, str) or not isinstance(device_code, str):
            raise AuthError("GitHub's reply had no sign-in code. Try again.")
        self._device_code = device_code
        address = reply.get("verification_uri")
        if not isinstance(address, str) or urlsplit(address).scheme != "https":
            address = DEVICE_URL
        return DeviceCode(
            user_code=user_code,
            verification_uri=address,
            expires_in=_number(reply.get("expires_in")) or 900.0,
            interval=_number(reply.get("interval")) or DEFAULT_INTERVAL,
        )

    def _open(self, url: str) -> None:
        """Show GitHub's page; if that fails, the code and address are still on screen."""
        try:
            if not self._opener(url):
                log.warning("No browser opened for the GitHub sign-in")
        except Exception:  # e.g. webbrowser.Error when no browser is set up
            log.warning("Couldn't open the browser for the GitHub sign-in", exc_info=True)

    def _poll(self, code: DeviceCode) -> dict:
        """Ask GitHub for the token every ``interval`` seconds until there is an answer."""
        auth = self._auth
        deadline = auth._clock() + code.expires_in
        interval = max(code.interval, 1.0)
        offline: AuthError | None = None
        form = {
            "client_id": auth.client_id,
            "device_code": self._device_code,
            "grant_type": DEVICE_GRANT,
        }
        while True:
            self._pause(interval)
            if auth._clock() >= deadline:
                if offline is not None:
                    raise offline
                raise AuthError("The sign-in code expired before it was entered. Try again.")
            try:
                reply = auth._post(TOKEN_URL, form, "finish signing in")
            except AuthError as exc:  # offline for a moment: keep trying until the code expires
                log.info("Polling GitHub for the sign-in failed: %s", exc)
                offline = exc
                continue
            offline = None
            error = str(reply.get("error") or "")
            if not error and isinstance(reply.get("access_token"), str):
                return reply
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval = _number(reply.get("interval")) or interval + DEFAULT_INTERVAL
                continue
            if error in ("expired_token", "token_expired"):
                raise AuthError("The sign-in code expired before it was entered. Try again.")
            if error == "access_denied":
                raise AuthError("Signing in was declined on GitHub, so you're not signed in.")
            if error == "device_flow_disabled":
                raise AuthError(NOT_CONFIGURED)
            detail = str(reply.get("error_description") or error or "no token came back")
            raise AuthError(f"GitHub refused the sign-in{_aside(detail)}.")

    def _pause(self, seconds: float) -> None:
        if self._auth._sleep is not None:
            self._auth._sleep(seconds)
        else:
            self._cancelled.wait(seconds)
        self._check()

    def _check(self) -> None:
        if self._cancelled.is_set():
            raise SignInCancelled("Signing in was cancelled.")


# The runtime


def runtime_platform(machine: Machine) -> str:
    """The Copilot runtime's name for a machine, e.g. "win32-x64"; AddonError if unsupported."""
    system = {"Windows": "win32", "Darwin": "darwin", "Linux": "linux"}.get(machine.system)
    arch = {"x86_64": "x64", "arm64": "arm64"}.get(machine.arch)
    if system is None or arch is None:
        raise AddonError(f"GitHub Copilot isn't available for {machine.system} on {machine.arch}")
    if system == "linux" and machine.musl:
        system = "linuxmusl"
    return f"{system}-{arch}"


class CopilotRuntime:
    """The Copilot environment in the add-ons folder, and the helper that runs in it."""

    def __init__(self, folder: Path | None = None, *, command: Sequence[str] | None = None):
        """``command`` runs the helper instead of the environment's Python (for tests)."""
        self.folder = Path(folder) if folder is not None else addons_root() / ADDON_ID
        self._command = list(command) if command else None

    def manifest(self) -> dict | None:
        """What was installed, or None when the runtime isn't (completely) installed."""
        try:
            data = json.loads((self.folder / MANIFEST).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        if self._command is None and not env_python(self.folder).is_file():
            return None
        return data

    def installed(self) -> bool:
        return self.manifest() is not None

    def download_mb(self, machine: Machine | None = None) -> int:
        """About how much installing downloads, in MB; quick enough for the GUI thread."""
        try:
            name = runtime_platform(machine) if machine is not None else _platform_here()
        except AddonError:
            name = ""
        runtime = RUNTIME_MB.get(name, max(RUNTIME_MB.values()))
        uv_folder = addons_root() / ".tools" / f"uv-{UV_VERSION}"
        uv = 0 if any(uv_folder.glob("uv*")) else UV_MB
        return runtime + ENVIRONMENT_MB + uv

    def install(
        self,
        *,
        progress: Callable[[Progress], None] | None = None,
        cancel: threading.Event | None = None,
        download: Callable[..., None] | None = None,
        run: Callable[..., int] | None = None,
        machine: Machine | None = None,
    ) -> dict:
        """Install (or reinstall) the runtime and return its manifest.

        ``progress`` may be called from this thread or from one reading uv's output; setting
        ``cancel`` stops the job soon after (:class:`InstallCancelled`). Anything half-installed
        is removed when the job fails or is cancelled.
        """
        machine = machine or this_machine()
        platform_name = runtime_platform(machine)
        download = download or download_file
        run = run or run_process
        report = _Reporter(progress)
        folder = self.folder
        size_mb = self.download_mb(machine)
        folder.parent.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(folder.parent).free
        if free < size_mb * 1_000_000 * SPACE_FACTOR:
            raise AddonError(
                f"There isn't enough free disk space: GitHub Copilot needs about "
                f"{size_mb * SPACE_FACTOR} MB, and {free // 1_000_000} MB is free."
            )
        if folder.exists():
            _remove_tree(folder)
        folder.mkdir(parents=True)
        started = time.monotonic()
        try:
            uv = ensure_uv(machine, download, report, cancel)
            environment = uv_environment(folder)
            report.stage("Downloading Python…", 0.08)
            self._uv(run, venv_command(uv, folder), environment, report, cancel)
            report.stage("Downloading the Copilot SDK…", 0.15)
            command = [*install_command(uv, folder, [f"github-copilot-sdk=={SDK_VERSION}"])]
            self._uv(run, [*command, "--compile-bytecode"], environment, report, cancel)
            report.stage("Finding the Copilot runtime…", 0.24)
            info = self._ask({"op": "info"}, cancel)
            self._fetch_runtime(info, download, report, cancel)
            report.stage("Unpacking the Copilot runtime…", 0.88)
            self._unpack(info, run, report, cancel)
            report.stage("Testing the Copilot runtime…", 0.95)
            status = self._ask({"op": "check"}, cancel)
            data = {
                "id": ADDON_ID,
                "format": 1,
                "installed": datetime.now(UTC).isoformat(timespec="seconds"),
                "app_version": __version__,
                "python": PYTHON,
                "sdk": SDK_VERSION,
                "runtime": str(info.get("version") or ""),
                "runtime_reported": str(status.get("version") or ""),
                "platform": str(info.get("platform") or platform_name),
                "download_mb": size_mb,
                "seconds": round(time.monotonic() - started, 1),
                "disk_bytes": _disk_usage(folder),
            }
            _write_json(folder / MANIFEST, data)
            shutil.rmtree(folder.parent / ".cache", ignore_errors=True)
            report.stage("Installed", 1.0)
            return data
        except BaseException:
            with contextlib.suppress(OSError):
                _remove_tree(folder)
            raise

    def remove(self) -> None:
        """Delete the runtime's folder; chats with Copilot must have finished."""
        if self.folder.exists():
            try:
                _remove_tree(self.folder)
            except OSError as exc:
                raise AddonError(
                    "Some of GitHub Copilot's files are in use. Wait for answers to finish, or "
                    f"restart {APP_NAME}, and try again. ({exc.strerror or exc})"
                ) from None

    def command(self) -> list[str]:
        """How to start the helper (written first if missing or changed); ``-I`` keeps the
        user's own Python settings out."""
        helper = self.write_helper()
        if self._command is not None:
            return list(self._command)
        return [str(env_python(self.folder)), "-I", str(helper)]

    def environment(self) -> dict[str, str]:
        """The helper's environment: none of the user's GitHub or Copilot settings, the
        runtime from the add-on folder and never a download, and the system's proxies."""
        environment = {
            key: value
            for key, value in helper_environment().items()
            if not key.upper().startswith(("COPILOT_", "GITHUB_COPILOT_", "GH_"))
            and key.upper() not in ("GITHUB_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
        }
        for key, value in uv_environment(self.folder).items():
            if key.upper().endswith("_PROXY"):
                environment.setdefault(key, value)
        environment.update(
            COPILOT_CLI_EXTRACT_DIR=str(self.folder / "runtime"),
            COPILOT_SKIP_CLI_DOWNLOAD="1",
            NO_COLOR="1",
        )
        return environment

    def write_helper(self) -> Path:
        """Write the helper script into the folder (only when it changed) and return its path."""
        path = self.folder / HELPER_FILE
        data = HELPER.encode("utf-8")
        with contextlib.suppress(OSError):
            if path.read_bytes() == data:
                return path
        self.folder.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_bytes(data)
        os.replace(temporary, path)
        return path

    def call(self, request: dict, *, timeout: float) -> "HelperCall":
        """Start the helper on ``request``; ``home`` and the app's identity are added."""
        home = self.folder / "home"
        home.mkdir(parents=True, exist_ok=True)
        message = {
            "home": str(home),
            "app": {"application_name": APP_ID, "application_version": __version__},
            **request,
        }
        return HelperCall(self.command(), self.environment(), self.folder, message, timeout=timeout)

    # Installing

    def _uv(
        self,
        run: Callable[..., int],
        command: list[str],
        environment: dict[str, str],
        report: "_Reporter",
        cancel: threading.Event | None,
    ) -> None:
        lines: collections.deque[str] = collections.deque(maxlen=40)

        def on_line(line: str) -> None:
            lines.append(line)
            report.detail(line.strip())

        log.info("Running %s", " ".join(command))
        code = run(command, env=environment, cwd=self.folder, on_line=on_line, cancel=cancel)
        if code != 0:
            log.warning("Installing GitHub Copilot failed (%s):\n%s", code, "\n".join(lines))
            raise AddonError(_install_error(list(lines), code))

    def _ask(self, request: dict, cancel: threading.Event | None) -> dict:
        """One helper request during installation; its first reply."""
        problem = "it stopped without answering"
        try:
            with self.call(request, timeout=LIST_TIMEOUT) as call:
                for reply in call.replies(cancel):
                    if reply.get("type") != "error":
                        return reply
                    problem = str(reply.get("message") or reply.get("kind") or "it failed")
                    break
        except AIError as exc:
            problem = str(exc)
        raise AddonError(f"The Copilot runtime doesn't run on this computer: {problem}")

    def _fetch_runtime(
        self,
        info: dict,
        download: Callable[..., None],
        report: "_Reporter",
        cancel: threading.Event | None,
    ) -> None:
        """Download the runtime package and its checksum list into ``.download``, laid out as
        on GitHub's release page, and check the package's SHA-256."""
        asset, url, checksums = info.get("asset"), info.get("url"), info.get("checksums")
        if not all(isinstance(value, str) and value for value in (asset, url, checksums)):
            raise AddonError("The Copilot SDK didn't say which runtime it needs.")
        for address in (url, checksums):
            if urlsplit(address).scheme != "https":
                raise AddonError("The Copilot SDK named a runtime address that isn't secure.")
        tag = urlsplit(url).path.rstrip("/").split("/")[-2]
        target = self.folder / ".download" / tag
        target.mkdir(parents=True, exist_ok=True)
        report.stage("Downloading the Copilot runtime…", 0.25)
        try:
            download(checksums, target / "SHA256SUMS.txt", lambda *_: None, cancel)
            report.span(0.25, 0.86)
            download(url, target / asset, report.bytes, cancel)
        except InstallCancelled:
            raise
        except httpx.HTTPStatusError as exc:
            raise AddonError(
                f"The Copilot runtime couldn't be downloaded (HTTP {exc.response.status_code})"
            ) from None
        except httpx.HTTPError as exc:
            raise AddonError(
                "Couldn't connect to the internet to download GitHub Copilot. Check your "
                f"connection (and proxy settings), then try again. ({type(exc).__name__})"
            ) from None
        except OSError as exc:
            raise AddonError(f"Couldn't save the Copilot runtime: {exc.strerror or exc}") from None
        sums = (target / "SHA256SUMS.txt").read_text(encoding="utf-8", errors="replace")
        expected = next(
            (
                line.split()[0].lower()
                for line in sums.splitlines()
                if len(line.split()) == 2 and line.split()[1].lstrip("*") == asset
            ),
            None,
        )
        if expected is None or _sha256(target / asset) != expected:
            raise AddonError(
                "The downloaded Copilot runtime was damaged on the way (its checksum doesn't "
                "match). Please try again."
            )

    def _unpack(
        self,
        info: dict,
        run: Callable[..., int],
        report: "_Reporter",
        cancel: threading.Event | None,
    ) -> None:
        """Let the SDK unpack the package just downloaded, as it would one of its own
        downloads: it reads it from ``.download`` and checks the checksum again."""
        environment = self.environment()
        environment.pop("COPILOT_SKIP_CLI_DOWNLOAD")
        environment["COPILOT_CLI_DOWNLOAD_BASE_URL"] = (self.folder / ".download").as_uri()
        command = [str(env_python(self.folder)), "-I", "-m", "copilot", "download-runtime"]
        if version := info.get("version"):
            command += ["--version", str(version)]
        lines: list[str] = []

        def on_line(line: str) -> None:
            lines.append(line)
            report.detail(line.strip())

        code = run(command, env=environment, cwd=self.folder, on_line=on_line, cancel=cancel)
        shutil.rmtree(self.folder / ".download", ignore_errors=True)
        if code != 0:
            log.warning("Unpacking the Copilot runtime failed (%s):\n%s", code, "\n".join(lines))
            last = next((line for line in reversed(lines) if line.strip()), f"exit code {code}")
            raise AddonError(f"The Copilot runtime couldn't be unpacked: {last.strip()}")


class HelperCall:
    """One request to the helper process, read back as a stream of replies.

    The request stays open (stdin isn't closed) while replies come; :meth:`close` closes
    stdin, which tells the helper to cancel, then waits briefly before stopping it.
    """

    def __init__(
        self,
        command: Sequence[str],
        environment: dict[str, str],
        folder: Path,
        request: dict,
        *,
        timeout: float,
    ) -> None:
        self._timeout = timeout
        self._replies: queue.Queue[dict | BaseException | None] = queue.Queue()
        self._errors: collections.deque[str] = collections.deque(maxlen=30)
        self._finished = False
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            self._process = subprocess.Popen(
                list(command),
                env=environment,
                cwd=folder,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=flags,
            )
        except OSError:
            log.warning("Can't start the GitHub Copilot helper", exc_info=True)
            raise SetupNeeded(RUNTIME_MISSING) from None
        self._threads = [
            threading.Thread(target=self._read, name="copilot-replies", daemon=True),
            threading.Thread(target=self._drain, name="copilot-errors", daemon=True),
        ]
        for thread in self._threads:
            thread.start()
        with contextlib.suppress(OSError):  # the helper died at once: its output says why
            write_frame(self._process.stdin, request)

    def replies(self, cancel: threading.Event | None = None) -> Iterator[dict]:
        """The helper's replies until one ends the request or the helper exits.

        Raises :class:`AIError` when the helper goes quiet for longer than the timeout or
        stops early, and :class:`InstallCancelled` once ``cancel`` is set.
        """
        deadline = time.monotonic() + self._timeout
        while True:
            try:
                reply = self._replies.get(timeout=0.2)
            except queue.Empty:
                if cancel is not None and cancel.is_set():
                    raise InstallCancelled("Cancelled") from None
                if time.monotonic() >= deadline:
                    raise AIError("GitHub Copilot took too long to respond. Try again.") from None
                continue
            deadline = time.monotonic() + self._timeout
            if isinstance(reply, BaseException):
                log.warning("Unreadable reply from the GitHub Copilot helper: %s", reply)
                raise AIError("GitHub Copilot sent a reply that couldn't be read.")
            if reply is None:
                if not self._finished:
                    raise self._stopped()
                return
            if reply.get("type") in ("done", "error", "models", "status", "info"):
                self._finished = True
            yield reply

    def close(self) -> None:
        """End the request: ask the helper to stop, then make sure it does."""
        process = self._process
        with contextlib.suppress(OSError):
            process.stdin.close()
        try:
            process.wait(timeout=STOP_WAIT)
        except subprocess.TimeoutExpired:
            process.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=STOP_WAIT)
        for thread in self._threads:
            thread.join(1.0)
        for stream in (process.stdout, process.stderr):
            with contextlib.suppress(OSError):
                stream.close()

    def __enter__(self) -> "HelperCall":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _read(self) -> None:
        try:
            while (reply := read_frame(self._process.stdout)) is not None:
                self._replies.put(reply)
            self._replies.put(None)
        except (OSError, ValueError) as exc:
            self._replies.put(exc)

    def _drain(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            for line in self._process.stderr:
                text = line.decode("utf-8", "replace").rstrip()
                if text:
                    self._errors.append(text)
                    log.debug("Copilot helper: %s", text)

    def _stopped(self) -> AIError:
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._process.wait(timeout=STOP_WAIT)
        tail = next((line for line in reversed(self._errors) if line.strip()), "")
        log.warning("The GitHub Copilot helper stopped early:\n%s", "\n".join(self._errors))
        if "ModuleNotFoundError" in tail or "No module named" in tail:
            return SetupNeeded(RUNTIME_MISSING)
        if len(tail) > 200:
            tail = tail[:199] + "…"
        return AIError(f"GitHub Copilot stopped before answering{_aside(tail)}. Try again.")


def write_frame(stream, message: dict) -> None:
    """Send ``message`` as 4 bytes of big-endian length and the UTF-8 JSON."""
    body = json.dumps(message).encode("utf-8")
    stream.write(struct.pack(">I", len(body)) + body)
    stream.flush()


def read_frame(stream) -> dict | None:
    """The next message, or ``None`` at the end of the stream."""
    header = _read_up_to(stream, 4)
    if not header:
        return None
    if len(header) < 4:
        raise ValueError("the stream ended inside a message")
    (size,) = struct.unpack(">I", header)
    if size > MAX_FRAME:
        raise ValueError(f"a {size}-byte message is too big")
    body = _read_up_to(stream, size)
    if len(body) < size:
        raise ValueError("the stream ended inside a message")
    message = json.loads(body.decode("utf-8"))
    if not isinstance(message, dict):
        raise ValueError("expected a JSON object")
    return message


def _read_up_to(stream, size: int) -> bytes:
    """``size`` bytes, or fewer when the stream ends first."""
    data = bytearray()
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            break
        data += chunk
    return bytes(data)


# Chatting


class CopilotProvider:
    """Models from the user's GitHub Copilot plan, Claude among them, through the helper."""

    id = "copilot"
    name = "GitHub Copilot"
    local = False

    def __init__(self, auth: CopilotAuth, runtime: CopilotRuntime | None = None) -> None:
        self._auth = auth
        self._runtime = runtime or CopilotRuntime()
        self._models: list[str] | None = None
        self._labels: dict[str, str] = {}
        self._listed: set[str] = set()

    @property
    def default_model(self) -> str:
        """The newest Claude Sonnet the plan offers, else Copilot's automatic choice."""
        models = self._models or []
        sonnets = [model for model in models if model.startswith("claude-sonnet")]
        if sonnets:
            return max(sonnets, key=_version)
        if AUTO in models or not models:
            return AUTO
        return models[0]

    def label(self, model: str) -> str:
        """A readable name, e.g. "Claude Sonnet 5.5" for "claude-sonnet-5.5"."""
        return self._labels.get(model) or model_label(model)

    def list_models(self) -> list[str]:
        """The plan's models, Claude first; just "auto" when the plan only offers that."""
        reply = self._first({"op": "models"}, LIST_TIMEOUT)
        entries = reply.get("models")
        if not isinstance(entries, list):
            raise AIError("GitHub Copilot sent a reply that couldn't be read.")
        models, labels = [], {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            model = entry.get("id")
            if not isinstance(model, str) or not model or model in labels:
                continue
            if str(entry.get("policy") or "").lower() == "disabled":
                continue  # switched off for this account or by its organization
            models.append(model)
            labels[model] = model_label(model, str(entry.get("name") or ""))
        self._listed = set(models)
        if not models:
            models, labels = [AUTO], {AUTO: model_label(AUTO)}
        models.sort(key=lambda model: not model.startswith("claude"))  # stable: plan order kept
        self._models, self._labels = models, labels
        return list(models)

    def stream(self, messages: list[dict[str, str]], model: str, *, system: str) -> Iterator[str]:
        request = {
            "op": "chat",
            # "auto" that the plan didn't list goes as no model at all: the runtime's own choice
            "model": None if model == AUTO and AUTO not in self._listed else model or None,
            "system": system,
            "prompt": conversation_prompt(messages),
        }
        answered = False
        for attempt in range(2):
            token = self._token()
            with self._runtime.call({**request, "token": token}, timeout=STREAM_TIMEOUT) as call:
                for reply in call.replies():
                    kind = reply.get("type")
                    if kind == "delta":
                        if text := reply.get("text"):
                            answered = True
                            yield str(text)
                    elif kind == "done":
                        return
                    elif kind == "error":
                        error = copilot_error(reply, model)
                        if self._renew(error, token, attempt, answered):
                            break
                        raise error
                else:
                    raise AIError(
                        "The connection to GitHub Copilot ended before the answer was finished. "
                        "Try again."
                    )

    def _first(self, request: dict, timeout: float) -> dict:
        """The reply to a request that has a single answer, renewing the sign-in once."""
        for attempt in range(2):
            token = self._token()
            with self._runtime.call({**request, "token": token}, timeout=timeout) as call:
                for reply in call.replies():
                    if reply.get("type") == "error":
                        error = copilot_error(reply)
                        if self._renew(error, token, attempt, answered=False):
                            break
                        raise error
                    return reply
                else:
                    raise AIError("GitHub Copilot didn't answer. Try again.")
        raise SignInRejected()

    def _token(self) -> str:
        try:
            return self._auth.access_token()
        except SignInRequired as exc:
            raise SetupNeeded(str(exc)) from None

    def _renew(self, error: AIError, token: str, attempt: int, answered: bool) -> bool:
        """Whether a rejected sign-in was renewed, so the request is worth sending again."""
        if attempt or answered or not isinstance(error, SignInRejected):
            return False
        if not self._auth.renewable():
            return False
        try:
            self._auth.access_token(rejected=token)
        except SignInRequired as exc:
            raise SetupNeeded(str(exc)) from None
        return True


def copilot_providers(store: KeyStore) -> list[ChatProvider]:
    """GitHub Copilot when its runtime is installed and someone is signed in, else nothing."""
    runtime = CopilotRuntime()
    if not runtime.installed():
        return []
    auth = CopilotAuth(store)
    if auth.account() is None:
        return []
    return [CopilotProvider(auth, runtime)]


def conversation_prompt(messages: list[dict[str, str]]) -> str:
    """One message for the runtime: the latest one, after the conversation so far.

    Each answer runs in a fresh Copilot session, since a session can't be given earlier
    answers; the system prompt goes separately, replacing Copilot's own.
    """
    if not messages:
        raise AIError("There's nothing to send.")
    *earlier, latest = messages
    if not earlier:
        return latest["content"]
    turns = "\n\n".join(
        f"{'User' if turn['role'] == 'user' else 'Assistant'}: {turn['content']}"
        for turn in earlier
    )
    return (
        f"<conversation_so_far>\n{turns}\n</conversation_so_far>\n\n"
        f"Reply to the user's latest message:\n\n{latest['content']}"
    )


FAMILIES = {"claude": "Claude", "gpt": "GPT", "gemini": "Gemini", "grok": "Grok"}
WORDS = {"mini": "mini", "nano": "nano", "codex": "Codex", "preview": "(preview)", "fast": "(fast)"}


def model_label(model: str, name: str = "") -> str:
    """A readable name for a Copilot model: Copilot's own when given, with "Claude" in front
    of Anthropic's models (so they stand out in the list), else one made from the id."""
    if model == AUTO:
        return "Auto (Copilot picks the model)"
    name = name.strip()
    if name:
        if model.lower().startswith("claude") and "claude" not in name.lower():
            return f"Claude {name}"
        return name
    family, *rest = model.split("-")
    words = [WORDS.get(word, word if word[:1].isdigit() else word.capitalize()) for word in rest]
    if family.lower() == "gpt" and words:
        return " ".join([f"GPT-{words[0]}", *words[1:]])
    return " ".join([FAMILIES.get(family.lower(), family.capitalize()), *words])


MISSING_RUNTIME = re.compile(r"not cached|incomplete copilot runtime|no module named")
QUOTA = re.compile(r"quota|allowance|credits? (are|is) (used up|exhausted)|budget")
REJECTED = re.compile(
    r"not authenticated|authenticate first|no github oauth token|bad credentials|unauthorized|"
    r"token (is )?(invalid|expired|revoked)"
)
NO_COPILOT = re.compile(
    r"not licensed|no copilot|copilot (is )?not enabled|not entitled|"
    r"(doesn't|does not|do not|don't) have (access to )?(github )?copilot"
)
UNKNOWN_MODEL = re.compile(r"model.*(not (supported|available|found|enabled)|unknown|disabled)")


def copilot_error(reply: dict, model: str | None = None) -> AIError:
    """The error to show for one the helper passed on from the SDK or the runtime."""
    kind = str(reply.get("errorType") or "").lower()
    code = str(reply.get("errorCode") or "").lower()
    message = str(reply.get("message") or "").strip()
    status = reply.get("status")
    status = status if isinstance(status, int) and not isinstance(status, bool) else None
    text = f"{kind} {code} {message}".lower()
    if reply.get("kind") in ("ModuleNotFoundError", "ImportError") or (
        reply.get("stage") == "start" and MISSING_RUNTIME.search(text)
    ):
        return SetupNeeded(RUNTIME_MISSING)
    if kind == "quota" or status == 402 or QUOTA.search(text):
        return CopilotLimitReached()
    if kind == "rate_limit" or status == 429 or "rate limit" in text:
        return AIError("Rate limited by GitHub Copilot, try again shortly.")
    if kind in ("authentication", "unauthorized") or status == 401 or REJECTED.search(text):
        return SignInRejected()
    if status == 403 or NO_COPILOT.search(text):
        return SetupNeeded(NO_PLAN)
    if model and (status == 404 or UNKNOWN_MODEL.search(text)):
        return AIError(
            f"GitHub Copilot doesn't offer {model_label(model)} on your plan{_aside(message)}. "
            "Choose another model."
        )
    if (status is not None and status >= 500) or kind in ("server", "overloaded"):
        return AIError("GitHub Copilot had a server problem, try again shortly.")
    if reply.get("stage") == "start":
        return AIError(f"The GitHub Copilot runtime couldn't start{_aside(message)}. Try again.")
    return AIError(f"GitHub Copilot: {message or kind or 'the request failed'}")


# Small helpers


class _Reporter:
    """Turns download bytes and installer output into Progress for the caller."""

    def __init__(self, callback: Callable[[Progress], None] | None) -> None:
        self._callback = callback
        self._message = ""
        self._fraction: float | None = 0.0
        self._span = (0.0, 0.07)

    def stage(self, message: str, fraction: float) -> None:
        self._message, self._fraction = message, fraction
        self._emit(Progress(message, fraction))

    def span(self, start: float, end: float) -> None:
        """The share of the job that the next download fills."""
        self._span = (start, end)

    def bytes(self, done: int, total: int | None) -> None:
        start, end = self._span
        share = min(done / total, 1.0) if total else 0.0
        detail = f"{done / 1e6:.1f} MB" + (f" of {total / 1e6:.1f} MB" if total else "")
        self._fraction = start + (end - start) * share
        self._emit(Progress(self._message, self._fraction, detail))

    def detail(self, text: str) -> None:
        if text:
            self._emit(Progress(self._message, self._fraction, text))

    def _emit(self, progress: Progress) -> None:
        if self._callback is not None:
            self._callback(progress)


def _install_error(lines: list[str], code: int) -> str:
    text = "\n".join(lines).lower()
    last = next((line for line in reversed(lines) if line.strip()), f"exit code {code}").strip()
    if any(words in text for words in ("no space left", "not enough space", "os error 112")):
        return "There isn't enough free disk space to install GitHub Copilot."
    if any(
        words in text
        for words in ("dns error", "failed to lookup", "connection refused", "timed out", "proxy")
    ):
        return (
            "Couldn't download GitHub Copilot. Check your internet connection (and proxy "
            f"settings), then try again. ({last})"
        )
    return f"Installing GitHub Copilot stopped with an error: {last}"


def _platform_here() -> str:
    """This computer's runtime platform name, roughly: enough for a download size."""
    system = {"win32": "win32", "darwin": "darwin"}.get(sys.platform, "linux")
    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
    return f"{system}-{arch}"


def _version(model: str) -> tuple[int, ...]:
    return tuple(int(number) for number in re.findall(r"\d+", model))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _disk_usage(folder: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, name)).st_size
    return total


def _write_json(path: Path, data: dict) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def _remove_tree(folder: Path) -> None:
    """Delete a folder, including read-only files (Windows marks some package files so)."""

    def retry(function, path, _info) -> None:
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)
        function(path)

    shutil.rmtree(folder, onexc=retry)


_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def _lock_for(path: Path) -> threading.RLock:
    """One lock per credentials file, shared by every :class:`CopilotAuth` using it."""
    key = os.path.normcase(os.path.abspath(path))
    with _locks_guard:
        return _locks.setdefault(key, threading.RLock())


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return 0.0
    try:
        return float(value)
    except ValueError:
        return 0.0


def _aside(detail: str) -> str:
    return f" ({detail.rstrip('.')})" if detail else ""


HELPER = r'''"""PDF Chat's GitHub Copilot helper, written into its Copilot add-on folder.

It answers one request with GitHub's Copilot SDK. Messages are JSON objects, each sent as four
bytes of big-endian length followed by the UTF-8 JSON: the request arrives on stdin and the
replies leave on stdout. Closing stdin cancels the request.

Requests: {"op": "info"} names the runtime package the SDK needs; {"op": "check"} starts the
runtime; {"op": "models"} lists the account's models; {"op": "chat", "model", "system",
"prompt"} streams an answer. All but "info" carry "token", "home" and "app".
"""

import asyncio
import json
import os
import struct
import sys
import threading

MAX_FRAME = 64 * 1024 * 1024


def read_frame(stream):
    header = read_exactly(stream, 4)
    if header is None:
        return None
    (size,) = struct.unpack(">I", header)
    if size > MAX_FRAME:
        raise ValueError("message too big")
    body = read_exactly(stream, size)
    if body is None:
        return None
    return json.loads(body.decode("utf-8"))


def read_exactly(stream, size):
    data = b""
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            return None
        data += chunk
    return data


class Replies:
    def __init__(self, stream):
        self._stream = stream
        self._lock = threading.Lock()

    def send(self, **reply):
        body = json.dumps(reply, default=str).encode("utf-8")
        with self._lock:
            try:
                self._stream.write(struct.pack(">I", len(body)) + body)
                self._stream.flush()
            except (OSError, ValueError):
                pass  # PDF Chat stopped listening


def failure(exc, **more):
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    reply = {"type": "error", "kind": type(exc).__name__, "message": str(exc) or type(exc).__name__}
    if isinstance(status, int) and not isinstance(status, bool):
        reply["status"] = status
    reply.update(more)
    return reply


def event_parts(event):
    """(type, data, agent id) of an SDK event, from its wire form."""
    try:
        wire = event.to_dict()
    except Exception:
        wire = None
    if not isinstance(wire, dict):
        kind = getattr(event, "type", "")
        wire = {"type": getattr(kind, "value", kind), "data": {}}
    data = wire.get("data")
    return str(wire.get("type") or ""), data if isinstance(data, dict) else {}, wire.get("agentId")


def deny(request, invocation):
    from copilot.generated.rpc import PermissionDecisionReject

    return PermissionDecisionReject(feedback="Tools are turned off in this chat.")


def runtime_info():
    from copilot import _cli_version as cli

    version = cli.CLI_VERSION
    platform_name = cli.get_runtime_platform()
    asset = cli.get_release_asset_name(version, platform_name)
    return {
        "type": "info",
        "version": version,
        "platform": platform_name,
        "asset": asset,
        "url": cli.get_download_url(version, asset),
        "checksums": cli.get_checksums_url(version),
    }


async def chat(client, request, replies, cancelled):
    loop = asyncio.get_running_loop()
    events = asyncio.Queue()
    session = await client.create_session(
        model=request.get("model") or None,
        system_message={"mode": "replace", "content": request.get("system") or ""},
        available_tools=[],
        streaming=True,
        on_permission_request=deny,
        working_directory=request["home"],
    )
    unsubscribe = session.on(lambda event: loop.call_soon_threadsafe(events.put_nowait, event))
    streamed = set()
    try:
        await session.send(request["prompt"])
        while True:
            getter = asyncio.ensure_future(events.get())
            stopper = asyncio.ensure_future(cancelled.wait())
            done, _ = await asyncio.wait({getter, stopper}, return_when=asyncio.FIRST_COMPLETED)
            if stopper in done:
                getter.cancel()
                try:
                    await asyncio.wait_for(session.abort(), 5)
                except Exception:
                    pass
                return
            stopper.cancel()
            kind, data, agent = event_parts(getter.result())
            if agent:
                continue  # a sub-agent's work, not the answer
            if kind == "assistant.message_delta":
                text = data.get("deltaContent")
                if text:
                    streamed.add(data.get("messageId"))
                    replies.send(type="delta", text=text)
            elif kind == "assistant.message":
                text = data.get("content")
                if text and data.get("messageId") not in streamed:
                    replies.send(type="delta", text=text)
            elif kind == "session.error":
                replies.send(
                    type="error",
                    errorType=data.get("errorType"),
                    errorCode=data.get("errorCode"),
                    message=data.get("message"),
                    status=data.get("statusCode"),
                )
                return
            elif kind == "session.idle":
                replies.send(type="done", aborted=bool(data.get("aborted")))
                return
    finally:
        unsubscribe()
        session_id = session.session_id
        try:
            await session.disconnect()
        except Exception:
            pass
        try:
            await client.delete_session(session_id)
        except Exception:
            pass


async def handle(request, replies, cancelled):
    from copilot import CopilotClient

    os.makedirs(request["home"], exist_ok=True)
    options = {
        "mode": "empty",
        "base_directory": request["home"],
        "working_directory": request["home"],
        "log_level": "error",
        "use_logged_in_user": False,
    }
    if request.get("token"):
        options["github_token"] = request["token"]
    if request.get("app"):
        options["client_info"] = request["app"]
    client = CopilotClient(**options)
    try:
        await client.start()
    except Exception as exc:
        replies.send(**failure(exc, stage="start"))
        return
    try:
        op = request.get("op")
        if op == "check":
            status = await client.get_status()
            replies.send(type="status", version=getattr(status, "version", ""))
        elif op == "models":
            models = await client.list_models()
            replies.send(
                type="models",
                models=[
                    {
                        "id": model.id,
                        "name": model.name,
                        "policy": getattr(getattr(model, "policy", None), "state", None),
                    }
                    for model in models
                ],
            )
        elif op == "chat":
            await chat(client, request, replies, cancelled)
        else:
            replies.send(type="error", kind="request", message=f"unknown request {op!r}")
    except Exception as exc:
        replies.send(**failure(exc))
    finally:
        try:
            await asyncio.wait_for(client.stop(), 10)
        except Exception:
            try:
                await client.force_stop()
            except Exception:
                pass


async def serve(request, replies):
    loop = asyncio.get_running_loop()
    cancelled = asyncio.Event()

    def watch():
        try:
            sys.stdin.buffer.read()
        except Exception:
            pass
        try:
            loop.call_soon_threadsafe(cancelled.set)
        except RuntimeError:
            pass  # finished already

    threading.Thread(target=watch, daemon=True).start()
    await handle(request, replies, cancelled)


def main():
    out = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())  # stray output must not mix with replies
    sys.stdout = sys.stderr
    replies = Replies(out)
    try:
        request = read_frame(sys.stdin.buffer)
        if request is None:
            return 0
        if request.get("op") == "info":
            replies.send(**runtime_info())
        else:
            asyncio.run(serve(request, replies))
    except Exception as exc:
        replies.send(**failure(exc, stage="helper"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''
"""The helper script, written into the add-on folder (see :meth:`CopilotRuntime.write_helper`)."""
