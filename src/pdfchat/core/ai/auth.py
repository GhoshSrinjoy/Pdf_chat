"""Sign in with ChatGPT, so chat can use a ChatGPT plan instead of an OpenAI API key.

OpenAI lets open-source apps that run on the user's computer register themselves during the
first sign-in, so the app ships no client secret. Signing in is OpenID Connect with PKCE: the
system browser shows OpenAI's sign-in page, which sends the browser back to a small web server
that listens on 127.0.0.1 only while a sign-in is under way. The tokens are kept in a file
encrypted with a key held in the system keychain (some keychains can't hold anything that big),
and the access token is renewed shortly before it expires.

The protocol: https://developers.openai.com/siwc/token-sharing-open-source/sign-in
"""

import base64
import binascii
import contextlib
import hashlib
import hmac
import html
import json
import logging
import os
import queue
import secrets
import socket
import socketserver
import threading
import time
import uuid
import webbrowser
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from pdfchat import APP_ID, APP_NAME, __version__
from pdfchat.core.paths import data_dir

from . import AIError
from .secrets import KeyStore, SecretFile, SecretFileError

log = logging.getLogger(__name__)

ISSUER = "https://auth.openai.com"
DISCOVERY_URL = f"{ISSUER}/.well-known/openid-configuration"
RESOURCE = "https://api.openai.com/v1"
"""The API the tokens are for; every authorization and token request names it."""
REGISTRATION_CLIENT_ID = "dynamic_agent_client"
"""The client id of a first sign-in, which registers the app with the user's account."""
PLAN_SCOPE = "chatgpt.tokens.use.direct"
"""Permission to answer with the user's ChatGPT plan."""
SCOPES = ("openid", "profile", "email", "offline_access", "resource.invoke", PLAN_SCOPE)
CALLBACK_PATH = "/auth/callback"
USAGE_URL = "https://chatgpt.com/settings/usage"
"""Where people see how much of their plan apps use and change each app's access."""
USER_AGENT = f"{APP_ID}/{__version__}"

SIGN_IN_TIMEOUT = 600.0
"""Seconds to wait for the browser to come back before giving up."""
REFRESH_MARGIN = 300.0
"""Renew the access token once it has less than this many seconds left."""
CLOCK_SKEW = 60.0
"""Seconds this computer's clock may differ from OpenAI's."""
HTTP_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
REVOKE_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
REVOKE_RETRY_DELAYS = (0.5, 1.5)
"""Pauses before asking OpenAI again to end a session when it couldn't be reached."""
PAGE_WAIT = 90.0
"""Longest the browser waits for the page that says whether signing in worked."""
CREDENTIALS_FILE = "chatgpt-credentials.bin"
CREDENTIALS_KEY_ID = "chatgpt-credentials-key"
"""The keychain entry holding the key that encrypts the credentials file."""
TOKEN_FIELDS = (
    "id_token",
    "access_token",
    "refresh_token",
    "token_type",
    "expires_at",
    "earliest_refresh_at",
    "scopes",
    "saved_at",
)
ENDED_SESSION_CODES = frozenset(
    "invalid_grant invalid_refresh_token token_expired refresh_token_expired "
    "refresh_token_invalidated refresh_token_reused".split()
)
"""Refresh errors that mean the session is over and the user must sign in again."""

SIGN_IN_NEEDED = "Sign in with ChatGPT in AI Settings."
SESSION_ENDED = "Your ChatGPT sign-in has ended. Sign in with ChatGPT again in AI Settings."
PLAN_NOT_ALLOWED = (
    f"{APP_NAME} isn't allowed to use your ChatGPT plan yet. "
    "Continue with ChatGPT in AI Settings to allow it."
)
UNVERIFIED = (
    "The sign-in couldn't be verified. Check that this computer's date and time are right, "
    "then try again."
)


class AuthError(AIError):
    """Signing in, renewing the sign-in or signing out failed; the message is for the user."""


class SignInCancelled(AuthError):
    """The user cancelled signing in."""


class SignInRequired(AuthError):
    """There is no usable sign-in: never signed in, signed out, or the session ended."""


class _TokenError(AuthError):
    """OpenAI's token endpoint refused a request with an OAuth error code."""

    def __init__(self, status: int, code: str, description: str) -> None:
        super().__init__(f"OpenAI refused the request{_aside(description or code)}.")
        self.status = status
        self.code = code
        self.description = description


@dataclass(frozen=True)
class Account:
    """The ChatGPT account that is signed in."""

    email: str
    name: str
    subject: str
    """OpenAI's stable, opaque id for the account."""
    plan_enabled: bool
    """Whether the user allowed this app to use their ChatGPT plan."""

    @property
    def label(self) -> str:
        """How to name the account to its owner: the email address when there is one."""
        return self.email or self.name or "your ChatGPT account"


@dataclass(frozen=True)
class _Endpoints:
    authorize: str
    token: str
    jwks: str
    revoke: str


class ChatGPTAuth:
    """This computer's ChatGPT sign-in: signing in and out, and current access tokens.

    Instances for the same file share a lock, so renewals never overlap: OpenAI replaces the
    refresh token on every renewal and rejects one that was used before.
    """

    def __init__(
        self,
        store: KeyStore,
        *,
        path: Path | None = None,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """``transport`` and ``clock`` stand in for the network and the time in tests."""
        self.path = Path(path) if path is not None else data_dir() / CREDENTIALS_FILE
        self._store = store
        self._file = SecretFile(self.path, store, CREDENTIALS_KEY_ID)
        self._transport = transport
        self._clock = clock
        self._lock = _lock_for(self.path)
        self._endpoints: _Endpoints | None = None
        self._keys: list[dict] | None = None

    def available(self) -> bool:
        """Whether a working keychain exists, so a sign-in can be kept."""
        return self._store.available()

    def account(self) -> Account | None:
        """The signed-in account, read from this computer only; ``None`` when signed out."""
        record = self._load()
        if not record.get("subject") or not _has_tokens(record):
            return None
        return Account(
            email=str(record.get("email") or ""),
            name=str(record.get("name") or ""),
            subject=str(record["subject"]),
            plan_enabled=PLAN_SCOPE in (record.get("scopes") or []),
        )

    def has_registration(self) -> bool:
        """Whether a ChatGPT account registered this app before, signed in or not."""
        return bool(self._load().get("client_id"))

    def sign_in(
        self,
        *,
        new_account: bool = False,
        consent: bool = False,
        opener: Callable[[str], bool] | None = None,
        timeout: float = SIGN_IN_TIMEOUT,
    ) -> "SignIn":
        """An attempt at signing in, to :meth:`SignIn.run` on a worker thread.

        Signing in again reuses this computer's registration unless ``new_account`` asks to
        register with another account. ``consent`` asks again for permission to use the
        plan, after the user declined it. ``opener`` shows a web page and returns whether it
        could; by default the system browser opens.
        """
        return SignIn(
            self,
            new_account=new_account,
            consent=consent,
            opener=opener or webbrowser.open,
            timeout=timeout,
        )

    def access_token(self, *, rejected: str | None = None) -> str:
        """A current access token, renewed first when it is about to expire.

        ``rejected`` is a token the API just refused: it is renewed unless another request has
        replaced it already. Raises :class:`SignInRequired` when there is no usable sign-in,
        and :class:`AuthError` when renewing fails for now, e.g. offline.
        """
        with self._lock:
            record = self._load()
            token = record.get("access_token")
            if not record.get("subject") or not _has_tokens(record):
                raise SignInRequired(SIGN_IN_NEEDED)
            if PLAN_SCOPE not in (record.get("scopes") or []):
                raise SignInRequired(PLAN_NOT_ALLOWED)
            if token and token != rejected and not self._due(record):
                return token
            if not record.get("refresh_token"):
                self._forget_tokens(record)
                raise SignInRequired(SESSION_ENDED)
            return self._refresh(record)["access_token"]

    def sign_out(self) -> bool:
        """End the session at OpenAI, then forget the tokens on this computer.

        Returns whether OpenAI confirmed that the session ended. The tokens are forgotten
        either way; the registration stays for the next sign-in.
        """
        with self._lock:
            record = self._load()
            refresh_token, client_id = record.get("refresh_token"), record.get("client_id")
            revoked = True
            if refresh_token and client_id:
                revoked = self._revoke(refresh_token, client_id)
            if _has_tokens(record):
                self._forget_tokens(record)
            return revoked

    # Tokens

    def _due(self, record: dict) -> bool:
        """Whether the access token has expired or should be renewed now."""
        now = self._clock()
        expires_at = _number(record.get("expires_at"))
        if now >= expires_at:
            return True
        return now >= expires_at - REFRESH_MARGIN and now >= _number(
            record.get("earliest_refresh_at")
        )

    def _refresh(self, record: dict) -> dict:
        """Renew the tokens; OpenAI sends a new refresh token each time."""
        action = "renew your ChatGPT sign-in"
        try:
            tokens = self._token_request(
                self._discover().token,
                {
                    "grant_type": "refresh_token",
                    "client_id": record.get("client_id") or "",
                    "refresh_token": record["refresh_token"],
                    "resource": RESOURCE,
                },
                action,
            )
        except _TokenError as exc:
            if exc.code == "invalid_client":  # the registration is gone: register again
                record.pop("client_id", None)
            elif exc.code not in ENDED_SESSION_CODES:
                raise AuthError(
                    f"Couldn't {action}{_aside(exc.description or exc.code)}. Try again shortly."
                ) from None
            self._forget_tokens(record)
            raise SignInRequired(SESSION_ENDED) from None
        record.update(self._token_fields(tokens, previous=record))
        self._save(record)
        return record

    def _token_fields(
        self, tokens: dict, *, previous: dict | None = None, granted: str = ""
    ) -> dict:
        """What to keep from a token response; ``granted`` is the callback's scope."""
        access = tokens.get("access_token")
        if not isinstance(access, str) or not access:
            raise AuthError("OpenAI's reply had no access token. Try signing in again.")
        now = self._clock()
        scope = tokens.get("scope")
        if isinstance(scope, str) and scope.strip():
            scopes = sorted(set(scope.split()))
        elif previous and previous.get("scopes"):
            scopes = list(previous["scopes"])
        else:
            scopes = sorted(set(granted.split())) or _token_scopes(access)
        fields = {
            "access_token": access,
            "refresh_token": str(
                tokens.get("refresh_token") or (previous or {}).get("refresh_token") or ""
            ),
            "token_type": str(tokens.get("token_type") or "Bearer"),
            "expires_at": now + (_number(tokens.get("expires_in")) or 3600.0),
            "earliest_refresh_at": _moment(tokens.get("earliest_refresh_at"), now),
            "scopes": scopes,
            "saved_at": now,
        }
        if isinstance(tokens.get("id_token"), str):
            fields["id_token"] = tokens["id_token"]
        return fields

    def _forget_tokens(self, record: dict) -> None:
        for name in TOKEN_FIELDS:
            record.pop(name, None)
        try:
            self._file.write(record)
        except SecretFileError:
            log.warning("Couldn't update the ChatGPT credentials, removing them", exc_info=True)
            with contextlib.suppress(SecretFileError):
                self._file.delete()

    def _keep_registration(self, client_id: str, host_id: str) -> None:
        """Remember a new registration whose sign-in failed, to finish it on the next try."""
        with self._lock:
            if _has_tokens(self._load()):
                return  # never disturb a working sign-in
            kept = {"ext_agent_host_id": host_id, "client_id": client_id}
            try:
                self._save(kept)
            except AuthError:
                log.warning("Couldn't remember the ChatGPT registration", exc_info=True)

    def _revoke(self, token: str, client_id: str) -> bool:
        form = {"token": token, "token_type_hint": "refresh_token", "client_id": client_id}
        for delay in (0.0, *REVOKE_RETRY_DELAYS):
            time.sleep(delay)
            try:
                endpoint = self._discover().revoke
                if not endpoint:
                    return False
                with self._client(REVOKE_TIMEOUT) as http:
                    response = http.post(endpoint, data=form)
            except (AuthError, httpx.HTTPError):
                continue  # offline or timed out: ask again
            if response.status_code == 200:
                return True
            if response.status_code < 500:
                return False  # refused; asking again won't help
        return False

    # OpenAI's sign-in service

    def _discover(self) -> _Endpoints:
        """The service's endpoints, from its OpenID Connect discovery document."""
        if self._endpoints is None:
            with self._network("get OpenAI's sign-in details"):
                data = self._get_json(DISCOVERY_URL)
                if data.get("issuer") != ISSUER:
                    raise AuthError("OpenAI's sign-in service sent unexpected details. Try later.")
                revoke = data.get("revocation_endpoint")
                self._endpoints = _Endpoints(
                    authorize=_https(data["authorization_endpoint"]),
                    token=_https(data["token_endpoint"]),
                    jwks=_https(data["jwks_uri"]),
                    revoke=_https(revoke) if revoke else "",
                )
        return self._endpoints

    def _token_request(self, url: str, form: dict[str, str], action: str) -> dict:
        with self._network(action), self._client() as http:
            response = http.post(url, data=form, headers={"Accept": "application/json"})
            if response.status_code != 200:
                raise _TokenError(response.status_code, *_oauth_error(response))
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            return data

    def _get_json(self, url: str) -> dict:
        with self._client() as http:
            response = http.get(url, headers={"Accept": "application/json"})
        if response.status_code != 200:
            raise AuthError(
                f"OpenAI's sign-in service returned HTTP {response.status_code}. Try again shortly."
            )
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data

    def _verify_id_token(self, token: str, *, audience: str, nonce: str) -> dict:
        """The claims of an ID token whose signature, issuer, audience, age and nonce check out."""
        try:
            header_part, claims_part, signature_part = token.split(".")
            header = json.loads(_unbase64(header_part))
            claims = json.loads(_unbase64(claims_part))
            signature = _unbase64(signature_part)
        except (ValueError, binascii.Error):
            raise AuthError(UNVERIFIED) from None
        if not isinstance(header, dict) or not isinstance(claims, dict):
            raise AuthError(UNVERIFIED)
        if header.get("alg") != "RS256":  # the only algorithm OpenAI's discovery lists
            raise AuthError(UNVERIFIED)
        key = self._signing_key(header.get("kid"))
        try:
            key.verify(
                signature,
                f"{header_part}.{claims_part}".encode("ascii"),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
        except (InvalidSignature, UnicodeEncodeError):
            raise AuthError(UNVERIFIED) from None
        now = self._clock()
        audiences = claims.get("aud")
        audiences = [audiences] if isinstance(audiences, str) else audiences
        expires, issued = claims.get("exp"), claims.get("iat")
        claimed_nonce, subject = claims.get("nonce"), claims.get("sub")
        if (
            claims.get("iss") != ISSUER
            or not isinstance(audiences, list)
            or audience not in audiences
            or not isinstance(expires, int | float)
            or expires < now - CLOCK_SKEW
            or not isinstance(issued, int | float)
            or issued > now + CLOCK_SKEW
            or not isinstance(claimed_nonce, str)
            or not hmac.compare_digest(claimed_nonce.encode(), nonce.encode())
            or not isinstance(subject, str)
            or not subject
        ):
            raise AuthError(UNVERIFIED)
        return claims

    def _signing_key(self, kid: object) -> rsa.RSAPublicKey:
        """The service's public key named ``kid``, fetching the key set again if it's new."""
        for attempt in range(2):
            if self._keys is None or attempt:
                with self._network("check the sign-in"):
                    keys = self._get_json(self._discover().jwks).get("keys")
                    if not isinstance(keys, list):
                        raise ValueError("no key list")
                self._keys = [k for k in keys if isinstance(k, dict) and k.get("kty") == "RSA"]
            matches = [k for k in self._keys if kid is not None and k.get("kid") == kid]
            if kid is None and len(self._keys) == 1:
                matches = self._keys
            if matches:
                return _rsa_key(matches[0])
        raise AuthError(UNVERIFIED)

    @contextlib.contextmanager
    def _network(self, action: str) -> Iterator[None]:
        """Turn network failures into messages for the user."""
        try:
            yield
        except AuthError:
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise AuthError("Can't reach OpenAI. Check your internet connection.") from None
        except httpx.TimeoutException:
            raise AuthError(f"OpenAI took too long to respond. Couldn't {action}.") from None
        except httpx.HTTPError as exc:
            raise AuthError(f"Couldn't {action}: {exc}") from None
        except (ValueError, KeyError, TypeError):
            log.warning("Unreadable reply from OpenAI's sign-in service", exc_info=True)
            raise AuthError(
                f"OpenAI sent a reply that couldn't be read. Couldn't {action}."
            ) from None

    def _client(self, timeout: httpx.Timeout = HTTP_TIMEOUT) -> httpx.Client:
        return httpx.Client(
            timeout=timeout, transport=self._transport, headers={"User-Agent": USER_AGENT}
        )

    # The credentials file

    def _load(self) -> dict:
        try:
            return self._file.read() or {}
        except SecretFileError as exc:
            log.warning("Ignoring the saved ChatGPT sign-in: %s", exc)
            return {}

    def _save(self, record: dict) -> None:
        try:
            self._file.write(record)
        except SecretFileError as exc:
            raise AuthError(f"Couldn't keep the ChatGPT sign-in. {exc}") from None


class SignIn:
    """One attempt at signing in with ChatGPT.

    :meth:`run` opens the browser and blocks until OpenAI sends it back, the attempt is
    cancelled, or it times out. :meth:`cancel` may be called from any thread.
    """

    def __init__(
        self,
        auth: ChatGPTAuth,
        *,
        new_account: bool,
        consent: bool,
        opener: Callable[[str], bool],
        timeout: float,
    ) -> None:
        self._auth = auth
        self._new_account = new_account
        self._consent = consent
        self._opener = opener
        self._timeout = timeout
        self._cancelled = threading.Event()
        self._host_id = ""

    def cancel(self) -> None:
        """Stop waiting for the browser; :meth:`run` then raises :class:`SignInCancelled`."""
        self._cancelled.set()

    def run(self) -> Account:
        """Sign in and keep the tokens, or raise :class:`AuthError` saying what went wrong."""
        auth = self._auth
        if not auth.available():
            raise AuthError(
                f"No system keychain is available, so {APP_NAME} can't keep you signed in."
            )
        endpoints = auth._discover()
        self._check()
        with auth._lock:
            record = auth._load()
            if not record.get("ext_agent_host_id"):  # chosen once, before the first sign-in
                record["ext_agent_host_id"] = f"urn:uuid:{uuid.uuid4()}"
                auth._save(record)
        self._host_id = str(record["ext_agent_host_id"])
        client_id = None if self._new_account else record.get("client_id") or None
        verifier, state, nonce = _random(64), _random(32), _random(32)
        server = _listen()
        try:
            redirect_uri = f"http://127.0.0.1:{server.server_port}{CALLBACK_PATH}"
            params = {
                "client_id": client_id or REGISTRATION_CLIENT_ID,
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "scope": " ".join(SCOPES),
                "resource": RESOURCE,
                "state": state,
                "nonce": nonce,
                "code_challenge": _challenge(verifier),
                "code_challenge_method": "S256",
                "ext_agent_host_id": self._host_id,
            }
            if client_id is None:
                params["agent_name_hint"] = APP_NAME
            else:  # the account signed in before: let OpenAI skip choosing it again
                if record.get("id_token"):
                    params["id_token_hint"] = record["id_token"]
                if record.get("email"):
                    params["login_hint"] = record["email"]
            if self._consent:
                params["prompt"] = "consent"
            self._open(f"{endpoints.authorize}?{urlencode(params, quote_via=quote)}")
            callback = self._wait(server)
            try:
                account = self._finish(
                    callback,
                    endpoints=endpoints,
                    record=record,
                    client_id=client_id,
                    expected=(state, nonce),
                    verifier=verifier,
                    redirect_uri=redirect_uri,
                )
            except AuthError as exc:
                server.answer(
                    400, _page("Signing in didn't finish", f"{exc} Return to {APP_NAME}.")
                )
                raise
            text = f"You can close this tab and return to {APP_NAME}."
            server.answer(200, _page("You're signed in", text, ok=True))
            return account
        finally:
            server.stop()

    def _open(self, url: str) -> None:
        try:
            opened = self._opener(url)
        except Exception:  # e.g. webbrowser.Error when no browser is set up
            log.warning("Couldn't open the browser to sign in", exc_info=True)
            opened = False
        if not opened:
            raise AuthError("Couldn't open your web browser to sign in. Check that one is set up.")

    def _wait(self, server: "_CallbackServer") -> dict[str, str]:
        deadline = time.monotonic() + self._timeout
        while True:
            self._check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AuthError(
                    "Signing in took too long, so it was stopped. If the browser window was "
                    "closed, try again."
                )
            with contextlib.suppress(queue.Empty):
                return server.callbacks.get(timeout=min(remaining, 0.1))

    def _finish(
        self,
        callback: dict[str, str],
        *,
        endpoints: _Endpoints,
        record: dict,
        client_id: str | None,
        expected: tuple[str, str],
        **more: str,
    ) -> Account:
        """Check the browser's return, then trade its code for tokens and keep them.

        ``client_id`` is the saved registration's, or ``None`` when this sign-in registers.
        """
        auth = self._auth
        state, nonce = expected
        if not hmac.compare_digest(callback.get("state", "").encode(), state.encode()):
            raise AuthError(
                "The browser came back from a different sign-in, so it was ignored. Try again."
            )
        if error := callback.get("error"):
            if error == "access_denied":
                raise AuthError("Signing in was declined in the browser, so you're not signed in.")
            raise AuthError(
                f"Signing in failed{_aside(callback.get('error_description') or error)}."
            )
        code = callback.get("code")
        if not code:
            raise AuthError("OpenAI didn't send a sign-in code. Try again.")
        returned = callback.get("client_id", "")
        if client_id is not None:
            if returned and returned != client_id:
                raise AuthError("The sign-in came back for a different registration. Try again.")
            return self._complete(callback, code, client_id, record, endpoints, nonce, **more)
        # The first sign-in names the client id issued to this registration; it is kept even
        # if the rest fails, so trying again finishes this registration instead of adding one.
        if not returned or returned == REGISTRATION_CLIENT_ID:
            raise AuthError(f"OpenAI didn't finish registering {APP_NAME}. Try again.")
        try:
            return self._complete(callback, code, returned, None, endpoints, nonce, **more)
        except AuthError:
            auth._keep_registration(returned, self._host_id)
            raise

    def _complete(
        self,
        callback: dict[str, str],
        code: str,
        client_id: str,
        returning: dict | None,
        endpoints: _Endpoints,
        nonce: str,
        *,
        verifier: str,
        redirect_uri: str,
    ) -> Account:
        """Trade the code for tokens, check the ID token and keep it all.

        ``returning`` is the saved record when an account signs in again, so the new sign-in
        must be the same account.
        """
        auth = self._auth
        self._check()
        try:
            tokens = auth._token_request(
                endpoints.token,
                {
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code,
                    "code_verifier": verifier,
                    "redirect_uri": redirect_uri,
                    "resource": RESOURCE,
                },
                "finish signing in",
            )
        except _TokenError as exc:
            if exc.code == "invalid_grant":
                raise AuthError("The sign-in expired before it could finish. Try again.") from None
            raise AuthError(
                f"OpenAI refused the sign-in{_aside(exc.description or exc.code)}."
            ) from None
        id_token = tokens.get("id_token")
        if not isinstance(id_token, str):
            raise AuthError("OpenAI's reply had no ID token. Try signing in again.")
        claims = auth._verify_id_token(id_token, audience=client_id, nonce=nonce)
        if returning and returning.get("subject") and claims["sub"] != returning["subject"]:
            raise AuthError(
                "That's a different ChatGPT account from the one this computer signed in with "
                "before. To use it, choose “Use a different account”."
            )
        self._check()
        fields = auth._token_fields(tokens, granted=callback.get("scope", ""))
        email, name = claims.get("email"), claims.get("name")
        with auth._lock:
            auth._save(
                {
                    "issuer": ISSUER,
                    "ext_agent_host_id": self._host_id,
                    "client_id": client_id,
                    "subject": claims["sub"],
                    "email": email if isinstance(email, str) else "",
                    "name": name if isinstance(name, str) else "",
                    **fields,
                }
            )
        account = auth.account()
        if account is None:
            raise AuthError("Couldn't keep the ChatGPT sign-in. Try again.")
        return account

    def _check(self) -> None:
        if self._cancelled.is_set():
            raise SignInCancelled("Signing in was cancelled.")


class _CallbackServer(ThreadingHTTPServer):
    """Receives the browser's return from OpenAI at http://127.0.0.1:<port>/auth/callback.

    The first callback goes to the waiting sign-in, and the browser gets the page it answers
    with; anything else is turned away.
    """

    daemon_threads = True
    allow_reuse_address = False  # HTTPServer's default would let another program share the port

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _CallbackHandler)
        self.callbacks: queue.Queue[dict[str, str]] = queue.Queue()
        self._mutex = threading.Lock()
        self._taken = False
        self._page = (200, "")
        self._answered = threading.Event()
        self._sent = threading.Event()
        self._thread = threading.Thread(
            target=self.serve_forever, args=(0.1,), name="pdfchat-sign-in", daemon=True
        )
        self._thread.start()

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: no other program may share it
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # TCPServer's bind skips HTTPServer's reverse DNS lookup, which can stall for seconds.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    @property
    def authority(self) -> str:
        return f"127.0.0.1:{self.server_port}"

    def take(self, callback: dict[str, str]) -> tuple[int, str]:
        """Hand the first callback to the sign-in and wait for the page to show for it."""
        with self._mutex:
            first, self._taken = not self._taken, True
        if not first:
            return 409, _page("Already done", f"This sign-in has finished. Return to {APP_NAME}.")
        self.callbacks.put(callback)
        if not self._answered.wait(PAGE_WAIT):
            return 202, _page("Almost there", f"Return to {APP_NAME} to see if signing in worked.")
        return self._page

    def answer(self, status: int, page: str) -> None:
        """The page for the browser that brought the callback."""
        with self._mutex:
            if not self._answered.is_set():
                self._page = (status, page)
                self._answered.set()

    def sent(self) -> None:
        self._sent.set()

    def stop(self) -> None:
        """Answer any waiting browser, give it a moment to receive the page, and close."""
        self.answer(200, _page("Signing in stopped", f"Return to {APP_NAME} to try again."))
        if self._taken:
            self._sent.wait(2.0)
        self.shutdown()
        self.server_close()

    def handle_error(self, request: object, client_address: object) -> None:
        log.debug("Sign-in callback request failed", exc_info=True)


class _CallbackHandler(BaseHTTPRequestHandler):
    server: _CallbackServer
    timeout = 10  # drop connections that send nothing; browsers open spare ones
    server_version = APP_ID
    sys_version = ""

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if self.headers.get("Host") != self.server.authority:
            self._reply(400, _page("Wrong address", f"Return to {APP_NAME}."))
        elif url.path != CALLBACK_PATH:
            self._reply(404, _page("Not found", f"Return to {APP_NAME}."))
        else:
            query = parse_qs(url.query, keep_blank_values=True)
            status, page = self.server.take({name: values[0] for name, values in query.items()})
            self._reply(status, page)
            self.server.sent()

    def _reply(self, status: int, page: str) -> None:
        body = page.encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'"
            )
            self.end_headers()
            self.wfile.write(body)
        except OSError:  # the browser went away
            pass

    def log_message(self, format: str, *args: object) -> None:
        """Stay quiet: request lines carry the one-time sign-in code."""


PAGE = Template("""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>$title</title>
<style>
:root { --page: #f5f5f7; --card: #ffffff; --text: #1d1d1f; --muted: #6e6e73; }
@media (prefers-color-scheme: dark) {
  :root { --page: #1c1c1e; --card: #2c2c2e; --text: #f5f5f7; --muted: #98989f; }
}
body {
  margin: 0; min-height: 100vh; display: grid; place-items: center; background: var(--page);
  color: var(--text); font: 15px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI Variable Text",
  "Segoe UI", system-ui, sans-serif;
}
main {
  background: var(--card); border-radius: 18px; padding: 34px 40px; margin: 16px;
  max-width: 360px; text-align: center; box-shadow: 0 12px 32px rgba(0, 0, 0, 0.08);
}
.mark {
  width: 44px; height: 44px; margin: 0 auto 14px; border-radius: 50%; display: grid;
  place-items: center; background: $color; color: #ffffff; font-size: 24px; font-weight: 600;
}
h1 { font-size: 20px; font-weight: 600; margin: 0 0 6px; }
p { margin: 0; color: var(--muted); }
</style></head>
<body><main><div class="mark">$mark</div><h1>$heading</h1><p>$text</p></main></body></html>
""")


def _page(heading: str, text: str, *, ok: bool = False) -> str:
    """A small page for the browser in the app's style, light or dark; ``ok`` shows a tick."""
    return PAGE.substitute(
        title=html.escape(f"{heading} · {APP_NAME}"),
        heading=html.escape(heading),
        text=html.escape(text),
        mark="✓" if ok else "!",
        color="#34c759" if ok else "#8e8e93",
    )


def _listen() -> _CallbackServer:
    try:
        return _CallbackServer()
    except OSError as exc:
        log.warning("Can't listen on 127.0.0.1 for the sign-in", exc_info=True)
        raise AuthError(
            f"{APP_NAME} couldn't open a local port to finish signing in "
            f"({exc.strerror or exc}). A firewall or security program may be blocking it."
        ) from None


_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def _lock_for(path: Path) -> threading.RLock:
    """One lock per credentials file, shared by every :class:`ChatGPTAuth` using it."""
    key = os.path.normcase(os.path.abspath(path))
    with _locks_guard:
        return _locks.setdefault(key, threading.RLock())


def _has_tokens(record: dict) -> bool:
    return bool(record.get("access_token") or record.get("refresh_token"))


def _random(size: int) -> str:
    """``size`` random bytes as URL-safe text, for PKCE verifiers, states and nonces."""
    return secrets.token_urlsafe(size)


def _challenge(verifier: str) -> str:
    """The S256 PKCE challenge: base64url of the verifier's SHA-256, without padding."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _unbase64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _rsa_key(jwk: dict) -> rsa.RSAPublicKey:
    try:
        modulus = int.from_bytes(_unbase64(jwk["n"]), "big")
        exponent = int.from_bytes(_unbase64(jwk["e"]), "big")
        return rsa.RSAPublicNumbers(exponent, modulus).public_key()
    except (KeyError, TypeError, ValueError, binascii.Error):
        raise AuthError(UNVERIFIED) from None


def _token_scopes(token: str) -> list[str]:
    """The scopes an access token says it carries, read without checking it."""
    try:
        claims = json.loads(_unbase64(token.split(".")[1]))
        return sorted(set(str(claims["scope"]).split()))
    except (IndexError, KeyError, TypeError, ValueError, binascii.Error):
        return []


def _oauth_error(response: httpx.Response) -> tuple[str, str]:
    """The code and description of an OAuth error reply, whatever its shape."""
    try:
        body = response.json()
    except ValueError:
        return "", response.text.strip()[:300]
    if not isinstance(body, dict):
        return "", ""
    error = body.get("error")
    if isinstance(error, dict):
        return str(error.get("code") or error.get("type") or ""), str(error.get("message") or "")
    description = body.get("error_description") or body.get("message") or body.get("detail")
    return str(error or body.get("code") or ""), str(description or "")


def _https(url: object) -> str:
    if not isinstance(url, str) or urlsplit(url).scheme != "https":
        raise ValueError(f"not an https address: {url!r}")
    return url


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value)


def _moment(value: object, now: float) -> float:
    """``earliest_refresh_at`` as Unix time, whether it came as Unix time, seconds or ISO 8601."""
    if isinstance(value, str):
        with contextlib.suppress(ValueError):
            return _moment(float(value), now)
        try:
            moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()
    number = _number(value)
    return number if number > 1e9 or number <= 0 else now + number


def _aside(detail: str) -> str:
    return f" ({detail.rstrip('.')})" if detail else ""
