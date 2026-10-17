import hashlib
import io
import json
import struct
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest

from pdfchat.core.addons import UV_VERSION, AddonError, InstallCancelled, Machine, env_python
from pdfchat.core.ai import AIError, copilot
from pdfchat.core.ai.auth import AuthError, SignInCancelled, SignInRequired
from pdfchat.core.ai.copilot import (
    AUTO,
    CLIENT_ID_VARIABLE,
    DEVICE_GRANT,
    NOT_CONFIGURED,
    SDK_VERSION,
    STOP_WAIT,
    USAGE_URL,
    CopilotAuth,
    CopilotLimitReached,
    CopilotProvider,
    CopilotRuntime,
    GitHubAccount,
    SignInRejected,
    copilot_error,
    copilot_providers,
    model_label,
    read_frame,
    runtime_platform,
    write_frame,
)
from pdfchat.core.ai.providers import SetupNeeded, UsageLimitReached
from pdfchat.core.ai.secrets import KeyStore
from test_ai_auth import MemoryKeyring

CLIENT_ID = "Ov23liTestClient"
TOKEN = "gho_" + "t" * 36
USER = {"login": "octocat", "name": "Mona Lisa Octocat", "id": 583231}
WINDOWS = Machine("Windows", "x86_64")

FAKE_SDK = {
    "copilot/__init__.py": r'''
"""A stand-in for GitHub's Copilot SDK: just enough of CopilotClient for PDF Chat's helper.

The access token picks what happens: "quota…", "expired…", "slow…", "free…" and
"broken-start…" act out those cases; any other token gets a short streamed answer.
"""

import asyncio
import json
import os


def note(home, **entry):
    with open(os.path.join(home, "fake.jsonl"), "a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")


class Event:
    def __init__(self, kind, data, agent=None):
        self.kind, self.data, self.agent = kind, data, agent

    def to_dict(self):
        wire = {"type": self.kind, "data": self.data, "id": "event"}
        if self.agent:
            wire["agentId"] = self.agent
        return wire


class Policy:
    def __init__(self, state):
        self.state = state


class Model:
    def __init__(self, id, name, state=None):
        self.id, self.name = id, name
        self.policy = Policy(state) if state else None


class Status:
    version = "9.9.9"


class CopilotClient:
    def __init__(self, **options):
        self.options = options
        self.token = options.get("github_token") or ""
        self.home = options["base_directory"]
        note(self.home, event="client", options=options)

    async def start(self):
        if self.token.startswith("broken-start"):
            raise RuntimeError(
                "Copilot runtime bundle is not cached in X and automatic downloads are disabled."
            )

    async def stop(self):
        note(self.home, event="stop")

    async def force_stop(self):
        pass

    async def get_status(self):
        return Status()

    async def list_models(self):
        if not self.token:
            raise RuntimeError(
                "JSON-RPC Error -32603: Request models.list failed with message: "
                "Not authenticated. Please authenticate first."
            )
        if self.token.startswith("free"):
            return []
        return [
            Model("gpt-5.4", "GPT-5.4"),
            Model("claude-sonnet-5", "Claude Sonnet 5", "enabled"),
            Model("claude-opus-5.5", "Claude Opus 5.5", "disabled"),
            Model("claude-sonnet-5.5", "Sonnet 5.5", "enabled"),
            Model("gemini-4-argon", "Gemini 4 Argon", "unconfigured"),
        ]

    async def create_session(self, **config):
        shown = {key: value for key, value in config.items() if key != "on_permission_request"}
        note(self.home, event="session", config=shown)
        return Session(self)

    async def delete_session(self, session_id):
        note(self.home, event="delete", session=session_id)


class Session:
    session_id = "session-1"

    def __init__(self, client):
        self.client = client
        self.handler = None
        self.task = None

    def on(self, handler):
        self.handler = handler
        return lambda: None

    async def send(self, prompt):
        note(self.client.home, event="send", prompt=prompt)
        self.task = asyncio.get_running_loop().create_task(self.play())
        return "message-1"

    async def play(self):
        emit, token = self.handler, self.client.token
        if token.startswith("quota"):
            error = {"errorType": "quota", "message": "Monthly allowance used", "statusCode": 402}
            emit(Event("session.error", error))
        elif token.startswith("expired"):
            error = {"errorType": "authentication", "message": "Bad credentials", "statusCode": 401}
            emit(Event("session.error", error))
        elif token.startswith("slow"):
            emit(Event("assistant.message_delta", {"messageId": "m1", "deltaContent": "Thinking"}))
            await asyncio.sleep(60)
        else:
            emit(Event("assistant.turn_start", {}))
            emit(Event("assistant.message_delta", {"messageId": "m1", "deltaContent": "Hello"}))
            emit(
                Event(
                    "assistant.message_delta",
                    {"messageId": "m9", "deltaContent": "(a sub-agent)"},
                    agent="sub-agent",
                )
            )
            emit(Event("assistant.message_delta", {"messageId": "m1", "deltaContent": " world"}))
            emit(Event("assistant.message", {"messageId": "m1", "content": "Hello world"}))
            emit(Event("assistant.message", {"messageId": "m2", "content": "!"}))
            emit(Event("session.idle", {}))

    async def abort(self):
        note(self.client.home, event="abort")
        if self.task:
            self.task.cancel()

    async def disconnect(self):
        note(self.client.home, event="disconnect")
''',
    "copilot/_cli_version.py": r"""
CLI_VERSION = "1.2.3"


def get_runtime_platform():
    return "win32-x64"


def get_release_asset_name(version, runtime_platform=None):
    return f"github-copilot-{version}-{runtime_platform}.tgz"


def get_download_url(version, archive_name):
    return f"https://github.com/github/copilot-cli/releases/download/v{version}/{archive_name}"


def get_checksums_url(version):
    return get_download_url(version, "SHA256SUMS.txt")
""",
    "copilot/generated/__init__.py": "",
    "copilot/generated/rpc.py": r"""
class PermissionDecisionReject:
    def __init__(self, feedback=None):
        self.feedback = feedback
""",
}
LAUNCHER = """import runpy
import sys

sys.path.insert(0, {sdk!r})
runpy.run_path({helper!r}, run_name="__main__")
"""


class Clock:
    """Time that moves only when the sign-in waits between polls."""

    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeGitHub:
    """GitHub's device flow and user API behind httpx.MockTransport."""

    def __init__(self) -> None:
        self.polls: list[str] = []
        """OAuth error codes for the next polls, in order; then the token comes."""
        self.approved: threading.Event | None = None
        """When set to an event, polls stay pending until it is set."""
        self.offline_polls = 0
        self.token: dict = {"access_token": TOKEN, "token_type": "bearer", "scope": "read:user"}
        self.refresh_reply: dict = {}
        self.requests: list[tuple[str, dict]] = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["User-Agent"].startswith("pdfchat/")
        url = str(request.url)
        if url == "https://api.github.com/user":
            assert request.method == "GET"
            self.requests.append(("user", {"authorization": request.headers["Authorization"]}))
            if request.headers["Authorization"] != f"Bearer {self.token['access_token']}":
                return httpx.Response(401, json={"message": "Bad credentials"})
            return httpx.Response(200, json=USER)
        assert request.method == "POST" and request.headers["Accept"] == "application/json"
        form = dict(parse_qsl(request.content.decode()))
        if url == "https://github.com/login/device/code":
            self.requests.append(("code", form))
            return httpx.Response(
                200,
                json={
                    "device_code": "device-1",
                    "user_code": "WDJB-MJHT",
                    "verification_uri": "https://github.com/login/device",
                    "expires_in": 900,
                    "interval": 5,
                },
            )
        assert url == "https://github.com/login/oauth/access_token"
        self.requests.append(("token", form))
        assert "client_secret" not in form, "a desktop app has no secret"
        if form["grant_type"] == "refresh_token":
            return httpx.Response(200, json=self.refresh_reply)
        assert form["grant_type"] == DEVICE_GRANT and form["device_code"] == "device-1"
        if self.offline_polls:
            self.offline_polls -= 1
            raise httpx.ConnectError("offline", request=request)
        if self.polls:
            error = self.polls.pop(0)
            body = {"error": error, "error_description": f"{error} happened"}
            if error == "slow_down":
                body["interval"] = 10
            return httpx.Response(200, json=body)
        if self.approved is not None and not self.approved.is_set():
            return httpx.Response(200, json={"error": "authorization_pending"})
        return httpx.Response(200, json=self.token)

    def polled(self) -> int:
        return sum(1 for kind, form in self.requests if kind == "token")


@pytest.fixture
def store() -> KeyStore:
    return KeyStore(MemoryKeyring())


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def auth(store, github, clock, tmp_path) -> CopilotAuth:
    return CopilotAuth(
        store,
        path=tmp_path / "copilot.bin",
        client_id=CLIENT_ID,
        transport=github.transport,
        clock=clock,
        sleep=clock.sleep,
    )


def fake_helper_command(folder: Path) -> list[str]:
    """Runs the real helper script of a runtime in ``folder`` with the stand-in SDK."""
    sdk = folder.parent / f"{folder.name}-sdk"
    for name, text in FAKE_SDK.items():
        path = sdk / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.lstrip(), encoding="utf-8")
    launcher = folder.parent / f"{folder.name}-launch.py"
    helper = folder / copilot.HELPER_FILE
    launcher.write_text(LAUNCHER.format(sdk=str(sdk), helper=str(helper)), encoding="utf-8")
    return [sys.executable, "-I", str(launcher)]


def make_runtime(folder: Path, *, installed: bool = True) -> CopilotRuntime:
    """A runtime whose helper is the real helper script, run with the stand-in SDK."""
    runtime = CopilotRuntime(folder, command=fake_helper_command(folder))
    if installed:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "addon.json").write_text(json.dumps({"id": "copilot"}), encoding="utf-8")
    return runtime


def fake_log(runtime: CopilotRuntime) -> list[dict]:
    path = runtime.folder / "home" / "fake.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def sign_in(auth: CopilotAuth, github: FakeGitHub, token: str = TOKEN, **more) -> GitHubAccount:
    github.token = {"access_token": token, "token_type": "bearer", **more}
    return auth.sign_in(on_code=lambda code: None, opener=lambda url: True).run()


# Signing in


def test_the_device_flow_signs_in_and_keeps_the_token_encrypted(auth, github, clock, store):
    github.polls = ["authorization_pending", "slow_down", "authorization_pending"]
    codes, opened = [], []
    account = auth.sign_in(
        on_code=codes.append, opener=lambda url: opened.append(url) or True
    ).run()

    assert account == GitHubAccount("octocat", "Mona Lisa Octocat", 583231)
    assert account.label == "octocat"
    assert [code.user_code for code in codes] == ["WDJB-MJHT"]
    assert opened == ["https://github.com/login/device"], "the browser opens after the code shows"
    assert clock.sleeps == [5, 5, 10, 10], "polls wait the interval, longer after slow_down"
    assert github.requests[0] == ("code", {"client_id": CLIENT_ID, "scope": "read:user"})
    assert github.requests[-1] == ("user", {"authorization": f"Bearer {TOKEN}"})

    assert auth.access_token() == TOKEN
    assert TOKEN.encode() not in auth.path.read_bytes(), "the token is encrypted on disk"
    assert store.get(copilot.CREDENTIALS_KEY_ID), "the key is in the keychain"
    again = CopilotAuth(store, path=auth.path, client_id=CLIENT_ID)
    assert again.account() == account

    auth.sign_out()
    assert auth.account() is None and not auth.path.exists()
    with pytest.raises(SignInRequired):
        auth.access_token()


@pytest.mark.parametrize(
    ("error", "message"),
    [
        ("expired_token", "expired before it was entered"),
        ("access_denied", "declined on GitHub"),
        ("device_flow_disabled", "isn't set up"),
        ("incorrect_client_credentials", "GitHub refused the sign-in"),
    ],
)
def test_device_flow_failures_are_explained(auth, github, error, message):
    github.polls = ["authorization_pending", error]
    with pytest.raises(AuthError, match=message):
        sign_in(auth, github)
    assert auth.account() is None


def test_a_code_nobody_enters_expires(auth, github, clock):
    github.approved = threading.Event()  # never approved
    with pytest.raises(AuthError, match="expired before it was entered"):
        sign_in(auth, github)
    assert clock.now - 1_800_000_000.0 >= 900
    assert 170 <= github.polled() <= 180, "polls at the interval until the code expires"


def test_signing_in_keeps_polling_through_a_short_outage(auth, github):
    github.offline_polls = 2
    assert sign_in(auth, github).login == "octocat"


def test_signing_in_can_be_cancelled(auth, github):
    cancel = threading.Event()
    attempt = auth.sign_in(
        on_code=lambda code: cancel.set(), opener=lambda url: True, cancel=cancel
    )
    with pytest.raises(SignInCancelled):
        attempt.run()
    assert github.polled() == 0 and auth.account() is None


def test_signing_in_needs_the_app_registration(store, github, monkeypatch):
    monkeypatch.delenv(CLIENT_ID_VARIABLE, raising=False)
    unregistered = CopilotAuth(store, client_id="", transport=github.transport)
    assert not unregistered.configured()
    with pytest.raises(AuthError, match="isn't set up"):
        unregistered.sign_in(on_code=lambda code: None).run()
    assert github.requests == []
    assert NOT_CONFIGURED.startswith("GitHub sign-in isn't set up")

    monkeypatch.setenv(CLIENT_ID_VARIABLE, " Ov23liFromEnvironment ")
    assert CopilotAuth(store).client_id == "Ov23liFromEnvironment"


def test_expiring_tokens_are_renewed_without_a_secret(auth, github, clock):
    sign_in(
        auth,
        github,
        "gho_first",
        expires_in=28800,
        refresh_token="ghr_first",
        refresh_token_expires_in=15897600,
    )
    assert auth.access_token() == "gho_first" and auth.renewable()

    github.refresh_reply = {"access_token": "gho_second", "expires_in": 28800}
    clock.now += 28800 - 60  # inside the renewal margin
    assert auth.access_token() == "gho_second"
    assert github.requests[-1] == (
        "token",
        {"client_id": CLIENT_ID, "grant_type": "refresh_token", "refresh_token": "ghr_first"},
    )
    assert auth.renewable(), "the refresh token stays when GitHub doesn't send a new one"

    github.refresh_reply = {"access_token": "gho_third", "expires_in": 28800}
    assert auth.access_token(rejected="gho_second") == "gho_third", "a refused token is renewed"

    github.refresh_reply = {"error": "bad_refresh_token"}
    clock.now += 28800
    with pytest.raises(SignInRequired, match="has ended"):
        auth.access_token()
    assert auth.account() is None


def test_a_refused_token_that_cant_be_renewed_asks_to_sign_in_again(auth, github):
    sign_in(auth, github)
    assert not auth.renewable()
    with pytest.raises(SignInRejected, match="Sign in with GitHub again"):
        auth.access_token(rejected=TOKEN)
    assert auth.account() is not None, "kept: it may have been a passing refusal"


# Chatting through the helper


def test_models_are_listed_claude_first_with_readable_names(tmp_path, auth, github):
    sign_in(auth, github, "gho_models")
    runtime = make_runtime(tmp_path / "copilot")
    provider = CopilotProvider(auth, runtime)
    assert (provider.id, provider.name, provider.local) == ("copilot", "GitHub Copilot", False)
    assert provider.default_model == AUTO, "Copilot's own choice until the list arrives"

    models = provider.list_models()
    assert models == ["claude-sonnet-5", "claude-sonnet-5.5", "gpt-5.4", "gemini-4-argon"]
    assert provider.label("claude-sonnet-5.5") == "Claude Sonnet 5.5", "Claude stands out"
    assert provider.label("gpt-5.4") == "GPT-5.4"
    assert provider.default_model == "claude-sonnet-5.5", "the newest Claude Sonnet"

    client = next(entry for entry in fake_log(runtime) if entry["event"] == "client")
    options = client["options"]
    assert options["github_token"] == "gho_models" and options["use_logged_in_user"] is False
    assert options["mode"] == "empty"
    assert options["base_directory"] == str(runtime.folder / "home")
    assert options["client_info"]["application_name"] == "pdfchat"


def test_answers_stream_through_the_helper(tmp_path, auth, github):
    sign_in(auth, github)
    runtime = make_runtime(tmp_path / "copilot")
    provider = CopilotProvider(auth, runtime)
    messages = [
        {"role": "user", "content": "What is this?"},
        {"role": "assistant", "content": "A report."},
        {"role": "user", "content": "Who wrote it?"},
    ]
    chunks = list(provider.stream(messages, "claude-sonnet-5.5", system="Cite pages."))
    assert chunks == ["Hello", " world", "!"], "sub-agent text and repeated messages are left out"

    log = fake_log(runtime)
    session = next(entry for entry in log if entry["event"] == "session")["config"]
    assert session["model"] == "claude-sonnet-5.5"
    assert session["system_message"] == {"mode": "replace", "content": "Cite pages."}
    assert session["available_tools"] == [] and session["streaming"] is True
    prompt = next(entry for entry in log if entry["event"] == "send")["prompt"]
    assert "User: What is this?\n\nAssistant: A report." in prompt
    assert prompt.endswith("Who wrote it?")
    assert [entry["event"] for entry in log][-3:] == ["disconnect", "delete", "stop"]


def test_a_free_plan_gets_copilots_own_model_choice(tmp_path, auth, github):
    sign_in(auth, github, "free-plan")
    runtime = make_runtime(tmp_path / "copilot")
    provider = CopilotProvider(auth, runtime)
    assert provider.list_models() == [AUTO]
    assert provider.label(AUTO) == "Auto (Copilot picks the model)"
    assert provider.default_model == AUTO
    assert "".join(provider.stream([{"role": "user", "content": "Hi"}], AUTO, system="")) == (
        "Hello world!"
    )
    session = next(entry for entry in fake_log(runtime) if entry["event"] == "session")["config"]
    assert session["model"] is None, "an unlisted 'auto' leaves the choice to Copilot"


@pytest.mark.parametrize(
    ("token", "error", "message"),
    [
        ("quota-used", CopilotLimitReached, "usage limit"),
        ("expired-token", SetupNeeded, "Sign in with GitHub again"),
        ("broken-start", SetupNeeded, "runtime is missing or damaged"),
    ],
)
def test_failures_are_explained(tmp_path, auth, github, token, error, message):
    sign_in(auth, github, token)
    provider = CopilotProvider(auth, make_runtime(tmp_path / "copilot"))
    with pytest.raises(error, match=message) as raised:
        list(provider.stream([{"role": "user", "content": "Hi"}], "gpt-5.4", system=""))
    if error is CopilotLimitReached:
        assert isinstance(raised.value, UsageLimitReached)
        assert raised.value.manage_url == USAGE_URL == "https://github.com/settings/billing"


def test_chatting_needs_a_sign_in(tmp_path, auth):
    provider = CopilotProvider(auth, make_runtime(tmp_path / "copilot"))
    with pytest.raises(SetupNeeded, match="Sign in with GitHub"):
        provider.list_models()


def test_a_refused_token_is_renewed_and_the_question_sent_again(tmp_path, auth, github):
    sign_in(auth, github, "expired-first", expires_in=28800, refresh_token="ghr_first")
    github.refresh_reply = {"access_token": "gho_renewed", "expires_in": 28800}
    runtime = make_runtime(tmp_path / "copilot")
    provider = CopilotProvider(auth, runtime)
    assert "".join(provider.stream([{"role": "user", "content": "Hi"}], "gpt-5.4", system="")) == (
        "Hello world!"
    )
    tokens = [e["options"]["github_token"] for e in fake_log(runtime) if e["event"] == "client"]
    assert tokens == ["expired-first", "gho_renewed"]


def test_stopping_an_answer_cancels_it_in_the_helper(tmp_path, auth, github):
    sign_in(auth, github, "slow-answer")
    runtime = make_runtime(tmp_path / "copilot")
    provider = CopilotProvider(auth, runtime)
    answer = provider.stream([{"role": "user", "content": "Hi"}], "gpt-5.4", system="")
    assert next(answer) == "Thinking"
    started = time.monotonic()
    answer.close()
    assert time.monotonic() - started < STOP_WAIT, "the helper stopped by itself"
    events = [entry["event"] for entry in fake_log(runtime)]
    assert "abort" in events and events[-1] == "stop"


def test_a_helper_that_dies_is_reported(tmp_path, auth, github):
    sign_in(auth, github)
    folder = tmp_path / "copilot"
    folder.mkdir()
    crash = "import sys; print('something broke', file=sys.stderr); sys.exit(3)"
    provider = CopilotProvider(auth, CopilotRuntime(folder, command=[sys.executable, "-c", crash]))
    with pytest.raises(AIError, match=r"stopped before answering.*something broke"):
        provider.list_models()
    missing = CopilotRuntime(folder, command=[str(folder / "no-such-python")])
    with pytest.raises(SetupNeeded, match="missing or damaged"):
        CopilotProvider(auth, missing).list_models()


def test_messages_are_framed_with_their_length():
    stream = io.BytesIO()
    write_frame(stream, {"type": "delta", "text": "Grüße"})
    write_frame(stream, {"type": "done"})
    stream.seek(0)
    assert read_frame(stream) == {"type": "delta", "text": "Grüße"}
    assert read_frame(stream) == {"type": "done"}
    assert read_frame(stream) is None
    with pytest.raises(ValueError):
        read_frame(io.BytesIO(struct.pack(">I", 10) + b"{}"))
    with pytest.raises(ValueError):
        read_frame(io.BytesIO(struct.pack(">I", copilot.MAX_FRAME + 1)))


@pytest.mark.parametrize(
    ("model", "name", "label"),
    [
        ("claude-sonnet-5.5", "", "Claude Sonnet 5.5"),
        ("claude-opus-4.8", "Opus 4.8", "Claude Opus 4.8"),
        ("claude-haiku-4.5", "Claude Haiku 4.5", "Claude Haiku 4.5"),
        ("gpt-5.4-mini", "", "GPT-5.4 mini"),
        ("gpt-5.3-codex", "", "GPT-5.3 Codex"),
        ("gemini-4-argon", "", "Gemini 4 Argon"),
        ("grok-4.7", "Grok 4.7", "Grok 4.7"),
        (AUTO, "", "Auto (Copilot picks the model)"),
    ],
)
def test_model_labels(model, name, label):
    assert model_label(model, name) == label


@pytest.mark.parametrize(
    ("reply", "error", "message"),
    [
        ({"errorType": "quota", "message": "Out"}, CopilotLimitReached, "usage limit"),
        ({"message": "You have exceeded your monthly allowance"}, CopilotLimitReached, "limit"),
        ({"errorType": "rate_limit", "status": 429}, AIError, "Rate limited"),
        ({"message": "Not authenticated. Please authenticate first."}, SignInRejected, "again"),
        ({"errorType": "query", "message": "No GitHub OAuth token provided"}, SignInRejected, ""),
        ({"message": "User is not licensed for Copilot", "status": 403}, SetupNeeded, "Free"),
        ({"message": "Model claude-x is not supported", "status": 400}, AIError, "doesn't offer"),
        ({"status": 503, "message": "Service Unavailable"}, AIError, "server problem"),
        ({"kind": "ModuleNotFoundError", "message": "No module named 'copilot'"}, SetupNeeded, ""),
        ({"stage": "start", "message": "spawn failed"}, AIError, "couldn't start"),
        ({"message": "Something odd"}, AIError, "GitHub Copilot: Something odd"),
    ],
)
def test_copilot_errors_are_explained(reply, error, message):
    explained = copilot_error(reply, "claude-x")
    assert type(explained) is error
    assert message in str(explained)


# The runtime


def test_runtime_platforms_and_download_size(tmp_path, monkeypatch):
    monkeypatch.setenv("PDFCHAT_DATA_DIR", str(tmp_path))
    assert runtime_platform(WINDOWS) == "win32-x64"
    assert runtime_platform(Machine("Darwin", "arm64")) == "darwin-arm64"
    assert runtime_platform(Machine("Linux", "x86_64", musl=True)) == "linuxmusl-x64"
    with pytest.raises(AddonError):
        runtime_platform(Machine("FreeBSD", "x86_64"))
    runtime = CopilotRuntime()
    assert runtime.folder == tmp_path / "addons" / "copilot"
    assert runtime.download_mb(WINDOWS) == 67 + copilot.ENVIRONMENT_MB + copilot.UV_MB
    uv = tmp_path / "addons" / ".tools" / f"uv-{UV_VERSION}" / "uv.exe"
    uv.parent.mkdir(parents=True)
    uv.write_bytes(b"uv")
    assert runtime.download_mb(WINDOWS) == 67 + copilot.ENVIRONMENT_MB, "uv is there already"


def test_the_helper_sees_none_of_the_users_github_settings(tmp_path, monkeypatch):
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN", "COPILOT_PROVIDER_BASE_URL"):
        monkeypatch.setenv(name, "from-the-user")
    monkeypatch.setenv("PYTHONPATH", "somewhere")
    environment = CopilotRuntime(tmp_path / "copilot").environment()
    assert not {"GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN", "PYTHONPATH"} & {
        key.upper() for key in environment
    }
    assert "COPILOT_PROVIDER_BASE_URL" not in environment
    assert environment["COPILOT_CLI_EXTRACT_DIR"] == str(tmp_path / "copilot" / "runtime")
    assert environment["COPILOT_SKIP_CLI_DOWNLOAD"] == "1"


class FakeInstaller:
    """Stands in for downloads and for uv and the SDK's unpacking during an installation."""

    ASSET = "github-copilot-1.2.3-win32-x64.tgz"
    BASE = "https://github.com/github/copilot-cli/releases/download/v1.2.3/"

    def __init__(self, runtime: CopilotRuntime, *, checksum: str | None = None) -> None:
        self.runtime = runtime
        self.package = b"runtime package " * 4096
        self.checksum = checksum or hashlib.sha256(self.package).hexdigest()
        self.commands: list[list[str]] = []
        self.urls: list[str] = []
        self.cancel_during_download: threading.Event | None = None

    def download(self, url, target, on_bytes, cancel=None) -> None:
        self.urls.append(url)
        if self.cancel_during_download is not None and url.endswith(".tgz"):
            self.cancel_during_download.set()
        if cancel is not None and cancel.is_set():
            raise InstallCancelled("Cancelled")
        if url.endswith("SHA256SUMS.txt"):
            data = f"{'0' * 64}  other.tgz\n{self.checksum}  {self.ASSET}\n".encode()
        else:
            assert url == self.BASE + self.ASSET
            data = self.package
        half = len(data) // 2
        on_bytes(half, len(data))
        on_bytes(len(data), len(data))
        Path(target).write_bytes(data)

    def run(self, command, *, env, cwd, on_line, cancel=None) -> int:
        self.commands.append(list(command))
        folder = self.runtime.folder
        if "venv" in command:
            python = env_python(folder)
            python.parent.mkdir(parents=True)
            python.write_bytes(b"")
        elif "pip" in command:
            on_line("Downloading pydantic-core (2.1MiB)")
        elif command[-3:] == ["download-runtime", "--version", "1.2.3"]:
            base = env["COPILOT_CLI_DOWNLOAD_BASE_URL"]
            assert base == (folder / ".download").as_uri()
            assert (folder / ".download" / "v1.2.3" / self.ASSET).read_bytes() == self.package
            assert env["COPILOT_CLI_EXTRACT_DIR"] == str(folder / "runtime")
            assert "COPILOT_SKIP_CLI_DOWNLOAD" not in env
            (folder / "runtime").mkdir()
            on_line("Downloading Copilot runtime v1.2.3...")
        else:
            raise AssertionError(f"unexpected command {command}")
        return 0


@pytest.fixture
def addons_home(tmp_path, monkeypatch) -> Path:
    """An empty data folder whose add-ons already have uv, so nothing is downloaded for it."""
    monkeypatch.setenv("PDFCHAT_DATA_DIR", str(tmp_path / "data"))
    uv = tmp_path / "data" / "addons" / ".tools" / f"uv-{UV_VERSION}" / "uv.exe"
    uv.parent.mkdir(parents=True)
    uv.write_bytes(b"uv")
    return tmp_path / "data" / "addons"


def test_installing_the_runtime(addons_home):
    runtime = make_runtime(addons_home / "copilot", installed=False)
    fake = FakeInstaller(runtime)
    steps = []
    assert not runtime.installed()
    manifest = runtime.install(
        progress=steps.append, download=fake.download, run=fake.run, machine=WINDOWS
    )

    assert runtime.installed() and manifest == runtime.manifest()
    assert manifest["sdk"] == SDK_VERSION and manifest["runtime"] == "1.2.3"
    assert manifest["runtime_reported"] == "9.9.9", "the installed runtime started"
    assert manifest["platform"] == "win32-x64"
    venv, pip, unpack = fake.commands
    assert "venv" in venv
    assert f"github-copilot-sdk=={SDK_VERSION}" in pip and "--compile-bytecode" in pip
    assert unpack[1:] == ["-I", "-m", "copilot", "download-runtime", "--version", "1.2.3"]
    assert fake.urls == [fake.BASE + "SHA256SUMS.txt", fake.BASE + fake.ASSET]
    assert not (runtime.folder / ".download").exists()

    messages = [step.message for step in steps]
    assert "Downloading the Copilot runtime…" in messages and messages[-1] == "Installed"
    fractions = [step.fraction for step in steps if step.fraction is not None]
    assert fractions == sorted(fractions) and fractions[-1] == 1.0
    assert any(step.detail.endswith("of 0.1 MB") for step in steps), "bytes are counted"


def test_a_damaged_runtime_download_is_refused(addons_home):
    runtime = make_runtime(addons_home / "copilot", installed=False)
    fake = FakeInstaller(runtime, checksum="f" * 64)
    with pytest.raises(AddonError, match="damaged"):
        runtime.install(download=fake.download, run=fake.run, machine=WINDOWS)
    assert not runtime.folder.exists(), "nothing half-installed is left"


def test_installing_can_be_cancelled(addons_home):
    runtime = make_runtime(addons_home / "copilot", installed=False)
    fake = FakeInstaller(runtime)
    cancel = threading.Event()
    fake.cancel_during_download = cancel
    with pytest.raises(InstallCancelled):
        runtime.install(download=fake.download, run=fake.run, machine=WINDOWS, cancel=cancel)
    assert not runtime.folder.exists()


def test_copilot_is_offered_once_installed_and_signed_in(tmp_path, monkeypatch, store, github):
    monkeypatch.setenv("PDFCHAT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(CLIENT_ID_VARIABLE, CLIENT_ID)
    assert copilot_providers(store) == []
    folder = tmp_path / "addons" / "copilot"
    python = env_python(folder)
    python.parent.mkdir(parents=True)
    python.write_bytes(b"")
    (folder / "addon.json").write_text("{}", encoding="utf-8")
    assert copilot_providers(store) == [], "installed, but nobody is signed in"

    clock = Clock()
    auth = CopilotAuth(store, transport=github.transport, clock=clock, sleep=clock.sleep)
    assert auth.path == tmp_path / "copilot-credentials.bin"
    sign_in(auth, github)
    (provider,) = copilot_providers(store)
    assert isinstance(provider, CopilotProvider) and provider.id == "copilot"
