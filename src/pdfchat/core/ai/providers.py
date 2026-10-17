"""Chat model providers: a local Ollama server, ChatGPT plans, Claude and OpenAI-compatible APIs.

Each provider lists its models and streams replies as text chunks. Failures raise
:class:`~pdfchat.core.ai.AIError` with a message meant for the user.
"""

import json
import logging
import re
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlparse

import httpx

from pdfchat import APP_NAME

from . import AIError
from .auth import USAGE_URL, ChatGPTAuth, SignInRequired
from .ollama import base_url as ollama_base_url

if TYPE_CHECKING:
    from .secrets import KeyStore

log = logging.getLogger(__name__)

LIST_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
STREAM_TIMEOUT = httpx.Timeout(300.0, connect=10.0)
"""Generous between-chunk timeout: a model may load or reason for minutes before replying."""

OPENAI_URL = "https://api.openai.com/v1"
ANTHROPIC_URL = "https://api.anthropic.com/v1"
ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_MAX_TOKENS = 16_000
"""Room for the answer plus any reasoning the model does first, which counts against it."""
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_SNAPSHOT = re.compile(r"-\d{4}-\d{2}-\d{2}$")


class SetupNeeded(AIError):
    """A failure fixed in AI settings: a missing or rejected API key or sign-in, or no Ollama."""


class UsageLimitReached(AIError):
    """A ChatGPT usage limit was reached, for the whole plan or for this app's share of it."""

    manage_url = USAGE_URL
    """Where the user reviews the limit; worth offering as the main way forward."""

    def __init__(self, message: str = "") -> None:
        super().__init__(
            message
            or f"You've reached a ChatGPT usage limit, for your plan or for {APP_NAME}. "
            f"You can review it in ChatGPT settings: {USAGE_URL}"
        )


class ChatProvider(Protocol):
    """A chat model service that lists its models and streams replies."""

    id: str
    """Stable identifier; also names the provider's entry in the key store."""
    name: str
    """Short display name, e.g. "Claude"."""
    local: bool
    """True when prompts never leave this computer."""

    @property
    def default_model(self) -> str:
        """The model to use when the user hasn't picked one."""
        ...

    def list_models(self) -> list[str]: ...

    def stream(self, messages: list[dict[str, str]], model: str, *, system: str) -> Iterator[str]:
        """Yield the reply to ``messages`` as text chunks; raises AIError on failure."""
        ...


class _HTTPProvider:
    """Shared plumbing: short-lived HTTP clients and readable errors."""

    id = ""
    name = ""
    local = False

    def __init__(self, base_url: str, transport: httpx.BaseTransport | None) -> None:
        self.base_url = base_url.rstrip("/")
        self._transport = transport
        self._models: list[str] | None = None

    def _headers(self) -> dict[str, str]:
        return {}

    def _client(self, timeout: httpx.Timeout) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            headers=self._headers(),
            timeout=timeout,
            transport=self._transport,
        )

    def _get(self, path: str, **params: str | int) -> dict:
        with self._errors(), self._client(LIST_TIMEOUT) as http:
            response = http.get(path, params=params)
            if response.status_code != 200:
                raise self._failure(response)
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("expected a JSON object")
            return body

    def _post_lines(self, path: str, body: dict, model: str) -> Iterator[str]:
        with self._client(STREAM_TIMEOUT) as http, http.stream("POST", path, json=body) as response:
            if response.status_code != 200:
                response.read()
                raise self._failure(response, model)
            yield from response.iter_lines()

    @contextmanager
    def _errors(self) -> Iterator[None]:
        try:
            yield
        except AIError:
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise self._unreachable() from None
        except httpx.TimeoutException:
            raise AIError(f"{self.name} took too long to respond. Try again.") from None
        except httpx.InvalidURL:
            raise AIError(f"{self.base_url} isn't a valid server address.") from None
        except httpx.HTTPError as exc:
            raise AIError(f"{self.name} request failed: {exc}") from None
        except (ValueError, KeyError, TypeError, AttributeError):
            log.warning("Unreadable reply from %s", self.name, exc_info=True)
            raise AIError(f"{self.name} sent a reply that couldn't be read.") from None

    def _unreachable(self) -> AIError:
        return AIError(f"Can't connect to {self.name}. Check your internet connection.")

    def _failure(self, response: httpx.Response, model: str | None = None) -> AIError:
        status = response.status_code
        detail, code = _error_detail(response)
        if status in (401, 403):
            return SetupNeeded(
                f"The {self.name} API key was rejected{_aside(detail)}. Check it in AI Settings."
            )
        if status == 429:
            if "quota" in code or "quota" in detail.lower() or "credit" in detail.lower():
                return AIError(f"{self.name} says the account is out of credit: {detail}")
            return AIError(f"Rate limited by {self.name}, try again shortly.")
        if status == 404 and model is not None:
            return self._missing_model(model, detail)
        if status in (503, 529):
            return AIError(f"{self.name} is overloaded right now, try again shortly.")
        if status >= 500:
            return AIError(f"{self.name} had a server problem (HTTP {status}), try again shortly.")
        return AIError(f"{self.name} returned HTTP {status}{_aside(detail)}.")

    def _missing_model(self, model: str, detail: str) -> AIError:
        return AIError(f"{self.name} doesn't offer the model {model!r}{_aside(detail)}.")


class OllamaProvider(_HTTPProvider):
    """Models served by a local Ollama; nothing leaves the computer."""

    id = "ollama"
    name = "Local"
    local = True
    FALLBACK_MODEL = "llama3"
    PREFERRED = ("llama3", "qwen", "gemma", "mistral")

    def __init__(
        self,
        host: str | None = None,
        *,
        context_tokens: int = 16_384,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """``context_tokens`` sizes Ollama's context window to fit the document excerpts."""
        super().__init__(ollama_base_url(host), transport)
        self.context_tokens = context_tokens

    @property
    def default_model(self) -> str:
        models = self._models or []
        for prefix in self.PREFERRED:
            for model in models:
                if model.startswith(prefix):
                    return model
        return models[0] if models else self.FALLBACK_MODEL

    def list_models(self) -> list[str]:
        entries = self._get("/api/tags").get("models") or []
        names = [entry.get("name") or entry.get("model") for entry in entries]
        self._models = [name for name in names if name and "embed" not in name]
        return list(self._models)

    def stream(self, messages: list[dict[str, str]], model: str, *, system: str) -> Iterator[str]:
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system}, *messages],
            "stream": True,
            "options": {"num_ctx": self.context_tokens},
        }
        with self._errors(), closing(self._post_lines("/api/chat", body, model)) as lines:
            for line in lines:
                if not line.strip():
                    continue
                data = json.loads(line)
                if error := data.get("error"):
                    raise AIError(f"Ollama: {error}")
                if chunk := (data.get("message") or {}).get("content"):
                    yield chunk
                if data.get("done"):
                    return

    def _unreachable(self) -> AIError:
        return SetupNeeded(f"Can't reach Ollama at {self.base_url}. Is it running?")

    def _missing_model(self, model: str, detail: str) -> AIError:
        return AIError(f"The model {model!r} isn't installed. Run: ollama pull {model}")


class OpenAIProvider(_HTTPProvider):
    """OpenAI's API, or any server that speaks its chat completions protocol."""

    id = "openai"
    name = "OpenAI"
    FALLBACK_MODEL = "gpt-4o-mini"
    PREFERRED = ("gpt-5", "gpt-4.1", "gpt-4o")
    NOT_CHAT = (
        "embedding audio realtime transcribe tts whisper dall-e image moderation davinci "
        "babbage sora"
    ).split()

    def __init__(
        self,
        api_key: str,
        base_url: str = OPENAI_URL,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(_with_scheme(base_url or OPENAI_URL), transport)
        self._key = api_key
        self.local = urlparse(self.base_url).hostname in LOCAL_HOSTS

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key}"}

    @property
    def default_model(self) -> str:
        models = self._models
        if not models:
            return self.FALLBACK_MODEL
        for needle in self.PREFERRED:
            if matches := [model for model in models if needle in model]:
                return min(matches, key=lambda model: (len(model), model))
        return models[0]

    def list_models(self) -> list[str]:
        entries = self._get("/models").get("data") or []
        ids = {entry["id"] for entry in entries if isinstance(entry, dict) and entry.get("id")}
        self._models = sorted(model for model in ids if self._is_chat_model(model, ids))
        return list(self._models)

    def _is_chat_model(self, model: str, ids: set[str]) -> bool:
        if any(word in model.lower() for word in self.NOT_CHAT):
            return False
        alias = _SNAPSHOT.sub("", model)  # "gpt-4o-2024-08-06" duplicates "gpt-4o"
        return alias == model or alias not in ids

    def stream(self, messages: list[dict[str, str]], model: str, *, system: str) -> Iterator[str]:
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system}, *messages],
            "stream": True,
        }
        with self._errors(), closing(self._post_lines("/chat/completions", body, model)) as lines:
            for _event, data in sse_events(lines):
                if data.strip() == "[DONE]":
                    return
                chunk = json.loads(data)
                if error := chunk.get("error"):
                    message = error.get("message") if isinstance(error, dict) else error
                    raise AIError(f"{self.name}: {message}")
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if text := delta.get("content") or delta.get("refusal"):
                        yield text


class AnthropicProvider(_HTTPProvider):
    """Claude models through Anthropic's Messages API."""

    id = "anthropic"
    name = "Claude"
    DEFAULT_MODEL = "claude-opus-5-5"

    def __init__(self, api_key: str, *, transport: httpx.BaseTransport | None = None) -> None:
        super().__init__(ANTHROPIC_URL, transport)
        self._key = api_key

    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self._key, "anthropic-version": ANTHROPIC_VERSION}

    @property
    def default_model(self) -> str:
        models = self._models
        if models and self.DEFAULT_MODEL not in models:
            return models[0]
        return self.DEFAULT_MODEL

    def list_models(self) -> list[str]:
        entries = self._get("/models", limit=100).get("data") or []
        self._models = [e["id"] for e in entries if isinstance(e, dict) and e.get("id")]
        return list(self._models)

    def stream(self, messages: list[dict[str, str]], model: str, *, system: str) -> Iterator[str]:
        body = {
            "model": model,
            "max_tokens": ANTHROPIC_MAX_TOKENS,
            "system": system,
            "messages": messages,
            "stream": True,
        }
        with self._errors(), closing(self._post_lines("/messages", body, model)) as lines:
            for event, data in sse_events(lines):
                payload = json.loads(data)
                kind = payload.get("type") or event
                if kind == "content_block_delta":
                    delta = payload.get("delta") or {}
                    if delta.get("type") == "text_delta" and (text := delta.get("text")):
                        yield text
                elif kind == "message_delta":
                    if (payload.get("delta") or {}).get("stop_reason") == "refusal":
                        raise AIError(
                            "Claude declined to answer this request. Try rephrasing it or "
                            "choosing another model."
                        )
                elif kind == "error":
                    raise self._stream_error(payload.get("error") or {})
                elif kind == "message_stop":
                    return

    def _stream_error(self, error: dict) -> AIError:
        kind = error.get("type", "")
        if kind == "overloaded_error":
            return AIError(f"{self.name} is overloaded right now, try again shortly.")
        if kind == "rate_limit_error":
            return AIError(f"Rate limited by {self.name}, try again shortly.")
        return AIError(f"{self.name}: {error.get('message') or kind or 'the request failed'}")


class TokenSource(Protocol):
    """Hands out OAuth access tokens, such as :class:`~pdfchat.core.ai.auth.ChatGPTAuth`."""

    def access_token(self, *, rejected: str | None = None) -> str:
        """A current token, renewed when ``rejected`` (just refused by the API) is still it."""
        ...


class ChatGPTProvider(_HTTPProvider):
    """ChatGPT models paid for by the user's ChatGPT plan, after Sign in with ChatGPT.

    Requests go to OpenAI's Responses API with the sign-in's access token. That route wants
    ``store: false`` and ``stream: true``, the whole conversation in ``input``, the system
    prompt in ``instructions`` (system messages are refused) and none of the tuning fields.
    See https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations
    """

    id = "chatgpt"
    name = "ChatGPT"
    FALLBACK_MODEL = "gpt-6.1-sol"
    """The model OpenAI's guide uses, until the account's own list arrives."""
    UNAVAILABLE = frozenset(
        {"subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable"}
    )

    def __init__(
        self,
        auth: TokenSource,
        *,
        base_url: str = OPENAI_URL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(base_url, transport)
        self._auth = auth
        self._labels: dict[str, str] = {}

    @property
    def default_model(self) -> str:
        """The first model of the account's list, which OpenAI orders, or the fallback."""
        return self._models[0] if self._models else self.FALLBACK_MODEL

    def label(self, model: str) -> str:
        """The name OpenAI shows for ``model``, e.g. "GPT-6.1 Sol" for "gpt-6.1-sol"."""
        return self._labels.get(model, model)

    def list_models(self) -> list[str]:
        """The account's own models, in OpenAI's order, leaving out those not meant for lists."""
        with self._errors():
            body = self._get_signed("/models")
            entries = body.get("models")
            if entries is None:  # the API's usual list shape
                data = body.get("data") or []
                entries = [{"slug": e.get("id")} for e in data if isinstance(e, dict)]
            models, labels = [], {}
            for entry in entries:
                slug = entry.get("slug") if isinstance(entry, dict) else None
                if not slug or entry.get("visibility", "list") != "list" or slug in labels:
                    continue
                models.append(slug)
                labels[slug] = str(entry.get("display_name") or slug)
        self._models, self._labels = models, labels
        return list(models)

    def stream(self, messages: list[dict[str, str]], model: str, *, system: str) -> Iterator[str]:
        body = {
            "model": model,
            "instructions": system,
            "input": [
                {
                    "role": "developer" if m["role"] == "system" else m["role"],
                    "content": m["content"],
                }
                for m in messages
            ],
            "store": False,
            "stream": True,
        }
        with self._errors(), closing(self._post_lines("/responses", body, model)) as lines:
            for event, data in sse_events(lines):
                payload = json.loads(data)
                kind = payload.get("type") or event
                if kind in ("response.output_text.delta", "response.refusal.delta"):
                    if text := payload.get("delta"):
                        yield text
                elif kind == "response.completed":
                    return
                elif kind == "response.failed":
                    raise self._stream_error((payload.get("response") or {}).get("error") or {})
                elif kind == "response.incomplete":
                    details = (payload.get("response") or {}).get("incomplete_details") or {}
                    reason = str(details.get("reason") or "").replace("_", " ")
                    raise AIError(f"ChatGPT stopped before finishing the answer{_aside(reason)}.")
                elif kind == "error":
                    error = payload.get("error")
                    raise self._stream_error(error if isinstance(error, dict) else payload)
        raise AIError("The connection to ChatGPT ended before the answer was finished. Try again.")

    def _signed_client(self, timeout: httpx.Timeout, rejected: str | None) -> httpx.Client:
        """A client sending a current access token; a renewed one when ``rejected`` was refused.

        The token goes with each client rather than on the provider, since models may be
        listed on one thread while an answer streams on another.
        """
        try:
            token = self._auth.access_token(rejected=rejected)
        except SignInRequired as exc:
            raise SetupNeeded(str(exc)) from None
        client = self._client(timeout)
        client.headers["Authorization"] = f"Bearer {token}"
        return client

    def _get_signed(self, path: str) -> dict:
        """GET ``path``, renewing the sign-in and trying once more if it's refused."""
        rejected = None
        while True:
            with self._signed_client(LIST_TIMEOUT, rejected) as http:
                response = http.get(path)
                if response.status_code == 401 and rejected is None:
                    rejected = http.headers["Authorization"].removeprefix("Bearer ")
                    continue
            if response.status_code != 200:
                raise self._failure(response)
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("expected a JSON object")
            return body

    def _post_lines(self, path: str, body: dict, model: str) -> Iterator[str]:
        rejected = None
        while True:
            with (
                self._signed_client(STREAM_TIMEOUT, rejected) as http,
                http.stream("POST", path, json=body) as reply,
            ):
                if reply.status_code == 401 and rejected is None:
                    reply.read()  # the token may have been revoked or expired: renew it once
                    rejected = http.headers["Authorization"].removeprefix("Bearer ")
                    continue
                if reply.status_code != 200:
                    reply.read()
                    raise self._failure(reply, model)
                yield from reply.iter_lines()
                return

    def _failure(self, response: httpx.Response, model: str | None = None) -> AIError:
        detail, code = _error_detail(response)
        status = response.status_code
        if code == "subscription_sharing_usage_limit_exceeded":
            return UsageLimitReached()
        if code == "subscription_sharing_user_not_eligible":
            return SetupNeeded(
                f"Your ChatGPT plan can't be used in {APP_NAME}{_aside(detail)}. "
                "You can add an OpenAI API key in AI Settings instead."
            )
        if status == 401:
            return SetupNeeded(
                f"ChatGPT didn't accept your sign-in{_aside(detail)}. "
                "Sign in with ChatGPT again in AI Settings."
            )
        if code in self.UNAVAILABLE or status == 503:
            return AIError(
                "ChatGPT plan use isn't available right now. Try again in a few minutes."
            )
        if code == "subscription_sharing_unsupported_capability":
            return AIError(f"Your ChatGPT plan can't be used for this{_aside(detail)}.")
        if status == 403:
            return AIError(f"ChatGPT refused the request{_aside(detail)}.")
        return super()._failure(response, model)

    def _stream_error(self, error: dict) -> AIError:
        code = str(error.get("code") or error.get("type") or "")
        message = str(error.get("message") or "")
        if code == "subscription_sharing_usage_limit_exceeded":
            return UsageLimitReached()
        if code == "subscription_sharing_user_not_eligible":
            return SetupNeeded(
                f"Your ChatGPT plan can't be used in {APP_NAME}{_aside(message)}. "
                "You can add an OpenAI API key in AI Settings instead."
            )
        if code in self.UNAVAILABLE:
            return AIError(
                "ChatGPT plan use isn't available right now. Try again in a few minutes."
            )
        if code in ("rate_limit_exceeded", "rate_limit_error"):
            return AIError(f"Rate limited by {self.name}, try again shortly.")
        return AIError(f"{self.name}: {message or code or 'the request failed'}")


def available_providers(
    store: "KeyStore",
    *,
    ollama_host: str | None = None,
    openai_base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
    chatgpt: ChatGPTAuth | None = None,
) -> list[ChatProvider]:
    """Ollama always (it may not be running), then ChatGPT when signed in with plan use
    allowed, then each provider with a stored API key: Claude, then OpenAI or a compatible
    server. ``chatgpt`` is the ChatGPT sign-in to use; by default this computer's."""
    providers: list[ChatProvider] = [OllamaProvider(ollama_host, transport=transport)]
    auth = chatgpt if chatgpt is not None else ChatGPTAuth(store, transport=transport)
    account = auth.account()
    if account is not None and account.plan_enabled:
        providers.append(ChatGPTProvider(auth, transport=transport))
    if key := store.get(AnthropicProvider.id):
        providers.append(AnthropicProvider(key, transport=transport))
    if key := store.get(OpenAIProvider.id):
        providers.append(OpenAIProvider(key, openai_base_url or OPENAI_URL, transport=transport))
    return providers


def sse_events(lines: Iterable[str]) -> Iterator[tuple[str, str]]:
    """``(event, data)`` pairs from the lines of a server-sent event stream."""
    event, data = "", []
    for line in lines:
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = "", []
            continue
        if line.startswith(":"):
            continue  # a comment, used as a keep-alive
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
    if data:
        yield event, "\n".join(data)


def _error_detail(response: httpx.Response) -> tuple[str, str]:
    """The message and code of an API error body, whatever its shape."""
    try:
        body = response.json()
    except ValueError:
        return response.text.strip()[:300], ""
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or ""), str(error.get("code") or error.get("type") or "")
    if error is None and isinstance(body, dict) and isinstance(body.get("detail"), str):
        return body["detail"], ""  # e.g. ChatGPT plan admission: {"detail": "..."}
    return str(error or ""), ""


def _aside(detail: str) -> str:
    return f" ({detail.rstrip('.')})" if detail else ""


def _with_scheme(url: str) -> str:
    """``url`` with a scheme: http:// for this computer, https:// for anything else."""
    url = url.strip()
    if "://" in url:
        return url
    host = urlparse(f"//{url}").hostname
    return f"{'http' if host in LOCAL_HOSTS else 'https'}://{url}"
