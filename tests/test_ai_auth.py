import base64
import hashlib
import json
import re
import socket
import threading
import time
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from keyring.errors import PasswordDeleteError

from pdfchat.core.ai import auth
from pdfchat.core.ai.auth import (
    PLAN_SCOPE,
    SCOPES,
    Account,
    AuthError,
    ChatGPTAuth,
    SignInCancelled,
    SignInRequired,
)
from pdfchat.core.ai.secrets import KeyStore, SecretFile, SecretFileError

ISSUED = "oaiapp_test123"
EMAIL = "reader@example.com"
FULL_SCOPE = " ".join(sorted(SCOPES))
NO_PLAN_SCOPE = " ".join(sorted(set(SCOPES) - {PLAN_SCOPE}))
SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
DISCOVERY = {
    "issuer": "https://auth.openai.com",
    "authorization_endpoint": "https://auth.openai.com/api/accounts/authorize",
    "token_endpoint": "https://auth.openai.com/api/accounts/oauth/token",
    "revocation_endpoint": "https://auth.openai.com/api/accounts/oauth/revoke",
    "jwks_uri": "https://auth.openai.com/.well-known/jwks.json",
    "id_token_signing_alg_values_supported": ["RS256"],
    "code_challenge_methods_supported": ["S256"],
}
LOOPBACK = httpx.Client(trust_env=False, timeout=30)
"""Real requests to the sign-in's server on 127.0.0.1, as the browser would make them."""


class MemoryKeyring:
    """A keyring backend that keeps passwords in a dict instead of the OS keychain."""

    def __init__(self) -> None:
        self.passwords: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.passwords.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.passwords[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if self.passwords.pop((service, username), None) is None:
            raise PasswordDeleteError(username)


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwt(claims: dict, key: rsa.RSAPrivateKey = SIGNING_KEY, kid: str = "key-1") -> str:
    header = b64(json.dumps({"alg": "RS256", "kid": kid, "typ": "JWT"}).encode())
    payload = b64(json.dumps(claims).encode())
    signature = key.sign(f"{header}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{b64(signature)}"


def oauth_error(code: str, status: int = 400) -> httpx.Response:
    return httpx.Response(status, json={"error": code, "error_description": f"{code} happened"})


class FakeOpenAI:
    """OpenAI's sign-in service behind httpx.MockTransport, and a browser that signs in."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.subject = "user-1"
        self.scope = FULL_SCOPE
        self.claims: dict = {}
        """Overrides for the next ID tokens' claims."""
        self.signing_key = SIGNING_KEY
        self.earliest_refresh: object = None
        self.refresh_error = ""
        self.offline = False
        self.authorizations: list[dict] = []
        self.token_requests: list[dict] = []
        self.revocations: list[dict] = []
        self.pages: list[httpx.Response] = []
        self.codes: dict[str, dict] = {}
        self.live_refresh_tokens: dict[str, str] = {}
        self.issued = 0
        self._visits: list[threading.Thread] = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.offline:
            raise httpx.ConnectError("offline", request=request)
        assert request.url.host == "auth.openai.com", request.url
        path = request.url.path
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json=DISCOVERY)
        if path == "/.well-known/jwks.json":
            numbers = SIGNING_KEY.public_key().public_numbers()
            n = numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")
            key = {"kty": "RSA", "kid": "key-1", "use": "sig", "alg": "RS256", "e": "AQAB"}
            return httpx.Response(200, json={"keys": [{**key, "n": b64(n)}]})
        form = dict(parse_qsl(request.content.decode()))
        if path == "/api/accounts/oauth/token":
            self.token_requests.append(form)
            return self._token(form)
        if path == "/api/accounts/oauth/revoke":
            self.revocations.append(form)
            self.live_refresh_tokens.pop(form["token"], None)
            return httpx.Response(200)
        return httpx.Response(404)

    def _token(self, form: dict) -> httpx.Response:
        assert form["resource"] == "https://api.openai.com/v1"
        if form["grant_type"] == "authorization_code":
            grant = self.codes.pop(form["code"], None)
            if grant is None:
                return oauth_error("invalid_grant")
            challenge = b64(hashlib.sha256(form["code_verifier"].encode()).digest())
            assert challenge == grant["challenge"], "PKCE: the verifier must match the challenge"
            assert form["redirect_uri"] == grant["redirect_uri"]
            assert form["client_id"] == grant["client_id"]
            return self._tokens(form["client_id"], grant["nonce"])
        assert form["grant_type"] == "refresh_token" and "scope" not in form
        if self.refresh_error:
            return oauth_error(self.refresh_error)
        if self.live_refresh_tokens.pop(form["refresh_token"], None) != form["client_id"]:
            return oauth_error("refresh_token_reused")  # rotated away, revoked or unknown
        return self._tokens(form["client_id"], None)

    def _tokens(self, client_id: str, nonce: str | None) -> httpx.Response:
        self.issued += 1
        refresh_token = f"refresh-{self.issued}"
        self.live_refresh_tokens[refresh_token] = client_id
        now = int(self.clock())
        claims = {
            "iss": "https://auth.openai.com",
            "aud": client_id,
            "sub": self.subject,
            "email": EMAIL,
            "iat": now,
            "exp": now + 3600,
            **({"nonce": nonce} if nonce else {}),
            **self.claims,
        }
        body = {
            "access_token": f"access-{self.issued}",
            "refresh_token": refresh_token,
            "id_token": jwt(claims, self.signing_key),
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": self.scope,
        }
        if self.earliest_refresh is not None:
            body["earliest_refresh_at"] = self.earliest_refresh
        return httpx.Response(200, json=body)

    def browser(self, *, forget_code: bool = False, **back: str | None):
        """An opener playing the browser: the user signs in and OpenAI redirects back.

        ``back`` changes what the redirect carries (None leaves a parameter out), and
        ``forget_code`` makes the code expire before it is used.
        """

        def open_url(url: str) -> bool:
            assert url.startswith(DISCOVERY["authorization_endpoint"] + "?")
            query = {name: values[0] for name, values in parse_qs(urlsplit(url).query).items()}
            self.authorizations.append(query)
            registering = query["client_id"] == "dynamic_agent_client"
            client_id = ISSUED if registering else query["client_id"]
            code = f"code-{len(self.authorizations)}"
            if not forget_code:
                self.codes[code] = {
                    "challenge": query["code_challenge"],
                    "redirect_uri": query["redirect_uri"],
                    "client_id": client_id,
                    "nonce": query["nonce"],
                }
            params = {"code": code, "scope": self.scope, "state": query["state"]}
            if registering:
                params["client_id"] = ISSUED
            params.update(back)
            params = {name: value for name, value in params.items() if value is not None}
            self.visit(f"{query['redirect_uri']}?{urlencode(params)}")
            return True

        return open_url

    def visit(self, url: str) -> None:
        """Load ``url`` like a browser would, on another thread."""

        def load() -> None:
            self.pages.append(LOOPBACK.get(url))

        thread = threading.Thread(target=load, daemon=True)
        thread.start()
        self._visits.append(thread)

    def finished_pages(self) -> list[httpx.Response]:
        for thread in self._visits:
            thread.join(30)
        return self.pages


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def fake(clock: Clock) -> FakeOpenAI:
    return FakeOpenAI(clock)


@pytest.fixture
def backend() -> MemoryKeyring:
    return MemoryKeyring()


@pytest.fixture
def chatgpt(backend, fake, clock, tmp_path) -> ChatGPTAuth:
    return ChatGPTAuth(
        KeyStore(backend), path=tmp_path / "chatgpt.bin", transport=fake.transport, clock=clock
    )


def sign_in(chatgpt: ChatGPTAuth, fake: FakeOpenAI, **options) -> Account:
    back = {key: options.pop(key) for key in list(options) if key not in ("new_account", "consent")}
    return chatgpt.sign_in(opener=fake.browser(**back), **options).run()


def run_in_thread(function) -> tuple[threading.Thread, dict]:
    outcome: dict = {}

    def run() -> None:
        try:
            outcome["result"] = function()
        except Exception as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def wait_for(condition, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def port_of(url: str) -> int:
    redirect = parse_qs(urlsplit(url).query)["redirect_uri"][0]
    return urlsplit(redirect).port


def released(port: int) -> bool:
    """Whether nothing listens on ``port`` any more, so it can be taken again."""
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


# Signing in


def test_first_sign_in_registers_with_pkce_and_keeps_the_tokens(chatgpt, fake, backend):
    account = sign_in(chatgpt, fake)
    assert account == Account(email=EMAIL, name="", subject="user-1", plan_enabled=True)
    assert account.label == EMAIL

    query = fake.authorizations[0]
    assert query["client_id"] == "dynamic_agent_client"
    assert query["agent_name_hint"] == "PDF Chat"
    assert re.fullmatch(r"urn:uuid:[0-9a-f-]{36}", query["ext_agent_host_id"])
    assert query["response_type"] == "code"
    assert query["scope"].split() == list(SCOPES)
    assert query["resource"] == "https://api.openai.com/v1"
    assert query["code_challenge_method"] == "S256"
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/auth/callback", query["redirect_uri"])
    assert len(query["state"]) >= 32 and len(query["nonce"]) >= 32
    assert query["state"] != query["nonce"]
    assert not {"id_token_hint", "login_hint", "prompt"} & query.keys()

    exchange = fake.token_requests[0]
    assert exchange["grant_type"] == "authorization_code"
    assert exchange["client_id"] == ISSUED, "the issued id, never dynamic_agent_client"
    assert 43 <= len(exchange["code_verifier"]) <= 128
    assert exchange["redirect_uri"] == query["redirect_uri"]

    (page,) = fake.finished_pages()
    assert page.status_code == 200 and "signed in" in page.text
    assert page.headers["Cache-Control"] == "no-store"
    assert page.headers["Content-Type"].startswith("text/html")

    raw = chatgpt.path.read_bytes()
    for secret in (b"access-1", b"refresh-1", EMAIL.encode(), ISSUED.encode()):
        assert secret not in raw, "the credentials file must be encrypted"
    key = backend.passwords[("pdfchat", "chatgpt-credentials-key")]
    assert len(key) < 2560, "keychain entries stay small"
    assert chatgpt.access_token() == "access-1"
    assert chatgpt.account() == account and chatgpt.has_registration()


def test_signing_in_again_reuses_the_registration(chatgpt, fake):
    sign_in(chatgpt, fake)
    first = fake.authorizations[0]
    sign_in(chatgpt, fake, consent=True)  # e.g. after the plan permission was declined
    again = fake.authorizations[1]
    assert again["client_id"] == ISSUED and "agent_name_hint" not in again
    assert again["ext_agent_host_id"] == first["ext_agent_host_id"]
    assert again["login_hint"] == EMAIL and again["id_token_hint"].count(".") == 2
    assert again["prompt"] == "consent"
    assert again["state"] != first["state"] and again["code_challenge"] != first["code_challenge"]

    assert chatgpt.sign_out()
    sign_in(chatgpt, fake)
    after = fake.authorizations[2]
    assert after["client_id"] == ISSUED and after["login_hint"] == EMAIL
    assert "id_token_hint" not in after, "no ID token hint after signing out"
    assert chatgpt.access_token() == "access-3"


def test_a_forged_state_is_rejected_before_any_code_is_used(chatgpt, fake):
    with pytest.raises(AuthError, match="different sign-in"):
        sign_in(chatgpt, fake, state="forged")
    assert fake.token_requests == []
    (page,) = fake.finished_pages()
    assert page.status_code == 400 and "finish" in page.text
    assert chatgpt.account() is None


def test_declined_consent(chatgpt, fake):
    with pytest.raises(AuthError, match="declined"):
        sign_in(chatgpt, fake, error="access_denied", code=None, client_id=None)
    assert fake.token_requests == [] and chatgpt.account() is None


def test_a_registration_without_an_issued_client_id_is_incomplete(chatgpt, fake):
    with pytest.raises(AuthError, match="didn't finish registering"):
        sign_in(chatgpt, fake, client_id=None)
    assert fake.token_requests == [] and not chatgpt.has_registration()


def test_signing_in_again_for_another_registration_is_rejected(chatgpt, fake):
    sign_in(chatgpt, fake)
    chatgpt.sign_out()
    with pytest.raises(AuthError, match="different registration"):
        sign_in(chatgpt, fake, client_id="oaiapp_someone_else")
    assert len(fake.token_requests) == 1


def test_an_expired_code_keeps_the_new_registration_for_the_next_try(chatgpt, fake):
    with pytest.raises(AuthError, match="expired"):
        sign_in(chatgpt, fake, forget_code=True)
    assert chatgpt.account() is None and chatgpt.has_registration()
    sign_in(chatgpt, fake)
    retry = fake.authorizations[1]
    assert retry["client_id"] == ISSUED, "finish the registration instead of making another"
    assert retry["ext_agent_host_id"] == fake.authorizations[0]["ext_agent_host_id"]
    assert chatgpt.account().email == EMAIL


@pytest.mark.parametrize(
    "claims",
    [
        {"nonce": "replayed"},
        {"aud": "oaiapp_someone_else"},
        {"iss": "https://evil.example"},
        {"exp": 1_700_000_000},
        {"iat": 1_900_000_000},
        {"sub": ""},
    ],
)
def test_id_tokens_are_checked(chatgpt, fake, claims):
    fake.claims = claims
    with pytest.raises(AuthError, match="couldn't be verified"):
        sign_in(chatgpt, fake)
    assert chatgpt.account() is None


def test_id_tokens_signed_by_another_key_are_rejected(chatgpt, fake):
    fake.signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(AuthError, match="couldn't be verified"):
        sign_in(chatgpt, fake)


def test_another_account_cannot_replace_the_saved_one(chatgpt, fake):
    sign_in(chatgpt, fake)
    chatgpt.sign_out()
    fake.subject = "user-2"
    with pytest.raises(AuthError, match="different ChatGPT account"):
        sign_in(chatgpt, fake)
    assert chatgpt.account() is None and chatgpt.has_registration()
    assert sign_in(chatgpt, fake, new_account=True).subject == "user-2"
    assert fake.authorizations[-1]["client_id"] == "dynamic_agent_client"


def test_declining_plan_use_keeps_the_sign_in_without_it(chatgpt, fake):
    fake.scope = NO_PLAN_SCOPE
    account = sign_in(chatgpt, fake)
    assert account.email == EMAIL and not account.plan_enabled
    with pytest.raises(SignInRequired, match="isn't allowed to use your ChatGPT plan"):
        chatgpt.access_token()
    fake.scope = FULL_SCOPE
    assert sign_in(chatgpt, fake, consent=True).plan_enabled
    assert chatgpt.access_token() == "access-2"


def test_cancelling_stops_waiting_and_closes_the_port(chatgpt):
    opened: list[str] = []
    attempt = chatgpt.sign_in(opener=lambda url: opened.append(url) or True)
    thread, outcome = run_in_thread(attempt.run)
    wait_for(lambda: opened)
    assert not released(port_of(opened[0])), "listening while the browser is out"
    attempt.cancel()
    thread.join(10)
    assert isinstance(outcome.get("error"), SignInCancelled)
    assert released(port_of(opened[0]))


def test_giving_up_after_the_timeout(chatgpt):
    with pytest.raises(AuthError, match="took too long"):
        chatgpt.sign_in(opener=lambda url: True, timeout=0.3).run()


def test_a_browser_that_does_not_open(chatgpt):
    with pytest.raises(AuthError, match="Couldn't open your web browser"):
        chatgpt.sign_in(opener=lambda url: False).run()

    def broken(url: str) -> bool:
        raise RuntimeError("no browser")

    with pytest.raises(AuthError, match="Couldn't open your web browser"):
        chatgpt.sign_in(opener=broken).run()


def test_a_blocked_port(chatgpt, monkeypatch):
    def blocked() -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(auth, "_CallbackServer", blocked)
    with pytest.raises(AuthError, match=r"couldn't open a local port .*\(Permission denied\)"):
        chatgpt.sign_in(opener=lambda url: True).run()


def test_offline(chatgpt, fake):
    fake.offline = True
    with pytest.raises(AuthError, match="Can't reach OpenAI"):
        sign_in(chatgpt, fake)


def test_no_keychain(fake, tmp_path):
    from keyring.backends.fail import Keyring as NoKeyring

    chatgpt = ChatGPTAuth(KeyStore(NoKeyring()), path=tmp_path / "c.bin", transport=fake.transport)
    with pytest.raises(AuthError, match="No system keychain"):
        sign_in(chatgpt, fake)
    assert fake.authorizations == []


def test_the_loopback_server_turns_other_requests_away(chatgpt, fake):
    opened: list[str] = []
    attempt = chatgpt.sign_in(opener=lambda url: opened.append(url) or True, timeout=20)
    thread, outcome = run_in_thread(attempt.run)
    wait_for(lambda: opened)
    port = port_of(opened[0])
    assert LOOPBACK.get(f"http://127.0.0.1:{port}/favicon.ico").status_code == 404
    callback = f"http://127.0.0.1:{port}/auth/callback?code=x&state=y"
    rebound = LOOPBACK.get(callback, headers={"Host": f"evil.example:{port}"})
    assert rebound.status_code == 400, "requests for other host names are refused"
    assert thread.is_alive(), "neither request ends the sign-in"
    attempt.cancel()
    thread.join(10)
    assert isinstance(outcome.get("error"), SignInCancelled)


# The credentials file


def test_secret_file_round_trip_and_tamper_detection(tmp_path, backend):
    store = KeyStore(backend)
    secret = SecretFile(tmp_path / "secret.bin", store, "test-key")
    assert secret.read() is None
    secret.write({"token": "s3cret", "count": 2})
    assert secret.read() == {"token": "s3cret", "count": 2}
    assert b"s3cret" not in secret.path.read_bytes()

    data = bytearray(secret.path.read_bytes())
    data[-1] ^= 0x01
    secret.path.write_bytes(bytes(data))
    with pytest.raises(SecretFileError, match="damaged or was changed"):
        secret.read()

    secret.write({"token": "again"})
    other = SecretFile(secret.path, store, "another-key")  # another kind of file
    store.set("another-key", backend.passwords[("pdfchat", "test-key")])
    with pytest.raises(SecretFileError, match="damaged or was changed"):
        other.read()

    secret.path.write_bytes(b"not a secret file")
    with pytest.raises(SecretFileError, match="damaged"):
        secret.read()

    secret.write({"token": "fresh"})
    store.delete("test-key")
    with pytest.raises(SecretFileError, match="missing from the keychain"):
        secret.read()
    secret.write({"token": "new key"})  # a new key replaces the unreadable file
    assert secret.read() == {"token": "new key"}
    secret.delete()
    assert not secret.path.exists() and ("pdfchat", "test-key") not in backend.passwords


def test_a_damaged_credentials_file_reads_as_signed_out(chatgpt, fake):
    sign_in(chatgpt, fake)
    data = bytearray(chatgpt.path.read_bytes())
    data[len(data) // 2] ^= 0xFF
    chatgpt.path.write_bytes(bytes(data))
    assert chatgpt.account() is None
    with pytest.raises(SignInRequired):
        chatgpt.access_token()
    assert sign_in(chatgpt, fake).email == EMAIL
    assert fake.authorizations[-1]["client_id"] == "dynamic_agent_client"


# Renewing


def test_tokens_are_renewed_before_they_expire_and_rotate(chatgpt, fake, clock):
    sign_in(chatgpt, fake)
    clock.now += 3000
    assert chatgpt.access_token() == "access-1", "not due yet"
    assert len(fake.token_requests) == 1

    clock.now += 400  # less than five minutes left
    assert chatgpt.access_token() == "access-2"
    refresh = fake.token_requests[-1]
    assert refresh == {
        "grant_type": "refresh_token",
        "client_id": ISSUED,
        "refresh_token": "refresh-1",
        "resource": "https://api.openai.com/v1",
    }
    clock.now += 7200  # expired
    assert chatgpt.access_token() == "access-3"
    assert fake.token_requests[-1]["refresh_token"] == "refresh-2", "the rotated token"
    assert chatgpt.account().plan_enabled


@pytest.mark.parametrize("earliest", [1_800_003_500, "2027-01-15T08:58:20Z"])
def test_renewal_waits_for_earliest_refresh_at(chatgpt, fake, clock, earliest):
    fake.earliest_refresh = earliest  # 3,500 seconds after the clock's start, either way
    sign_in(chatgpt, fake)
    clock.now += 3400
    assert chatgpt.access_token() == "access-1"
    clock.now += 100
    assert chatgpt.access_token() == "access-2"


def test_a_rejected_token_is_renewed_once(chatgpt, fake):
    sign_in(chatgpt, fake)
    assert chatgpt.access_token(rejected="access-1") == "access-2"
    assert chatgpt.access_token(rejected="access-1") == "access-2", "already replaced"
    assert len(fake.token_requests) == 2


def test_concurrent_renewals_happen_once(chatgpt, fake, clock):
    sign_in(chatgpt, fake)
    clock.now += 3500
    runs = [run_in_thread(chatgpt.access_token) for _ in range(4)]
    for thread, _outcome in runs:
        thread.join(10)
    assert [outcome.get("result") for _thread, outcome in runs] == ["access-2"] * 4
    assert len(fake.token_requests) == 2, "one sign-in, one renewal"


@pytest.mark.parametrize("code", ["invalid_grant", "refresh_token_reused", "refresh_token_expired"])
def test_an_ended_session_needs_signing_in_again(chatgpt, fake, clock, code):
    sign_in(chatgpt, fake)
    fake.refresh_error = code
    clock.now += 3600
    with pytest.raises(SignInRequired, match="has ended"):
        chatgpt.access_token()
    assert chatgpt.account() is None and chatgpt.has_registration()


def test_an_unknown_client_starts_over(chatgpt, fake, clock):
    sign_in(chatgpt, fake)
    fake.refresh_error = "invalid_client"
    clock.now += 3600
    with pytest.raises(SignInRequired):
        chatgpt.access_token()
    assert not chatgpt.has_registration()


def test_renewing_offline_keeps_the_sign_in(chatgpt, fake, clock):
    sign_in(chatgpt, fake)
    clock.now += 3600
    fake.offline = True
    with pytest.raises(AuthError, match="Can't reach OpenAI") as caught:
        chatgpt.access_token()
    assert not isinstance(caught.value, SignInRequired)
    assert chatgpt.account() is not None
    fake.offline = False
    assert chatgpt.access_token() == "access-2"


def test_not_signed_in(chatgpt):
    assert chatgpt.account() is None and not chatgpt.has_registration()
    with pytest.raises(SignInRequired, match="Sign in with ChatGPT in AI Settings"):
        chatgpt.access_token()


# Signing out


def test_signing_out_revokes_the_session_and_keeps_the_registration(chatgpt, fake):
    sign_in(chatgpt, fake)
    assert chatgpt.sign_out()
    assert fake.revocations == [
        {"token": "refresh-1", "token_type_hint": "refresh_token", "client_id": ISSUED}
    ]
    assert chatgpt.account() is None and chatgpt.has_registration()
    with pytest.raises(SignInRequired):
        chatgpt.access_token()
    assert chatgpt.sign_out(), "signing out twice is fine"
    assert len(fake.revocations) == 1


def test_signing_out_offline_still_forgets_the_tokens(chatgpt, fake, backend, monkeypatch):
    monkeypatch.setattr(auth, "REVOKE_RETRY_DELAYS", (0.0, 0.0))
    sign_in(chatgpt, fake)
    fake.offline = True
    assert not chatgpt.sign_out(), "OpenAI couldn't confirm it"
    assert chatgpt.account() is None
    record = SecretFile(chatgpt.path, KeyStore(backend), "chatgpt-credentials-key").read()
    assert not {"access_token", "refresh_token", "id_token"} & record.keys()
    assert record["client_id"] == ISSUED and record["ext_agent_host_id"].startswith("urn:uuid:")
