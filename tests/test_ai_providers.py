import json

import httpx
import pytest
from keyring.backends.fail import Keyring as NoKeyring
from keyring.errors import PasswordDeleteError

from pdfchat.core.ai import AIError
from pdfchat.core.ai.auth import SIGN_IN_NEEDED, Account, SignInRequired
from pdfchat.core.ai.providers import (
    ANTHROPIC_MAX_TOKENS,
    AnthropicProvider,
    ChatGPTProvider,
    OllamaProvider,
    OpenAIProvider,
    SetupNeeded,
    UsageLimitReached,
    available_providers,
    sse_events,
)
from pdfchat.core.ai.secrets import KeyStore, KeyStoreError

USER = [{"role": "user", "content": "hi"}]
CONVERSATION = [
    {"role": "user", "content": "What is this about?"},
    {"role": "assistant", "content": "Owls [p. 1]."},
    {"role": "user", "content": "Which owls?"},
]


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


def mock(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def reply(status: int, **kwargs):
    return mock(lambda request: httpx.Response(status, **kwargs))


def sse(*events: dict) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def failing(error: type[httpx.TransportError]):
    def handler(request: httpx.Request) -> httpx.Response:
        raise error("simulated", request=request)

    return mock(handler)


# Ollama


def test_ollama_lists_chat_models_and_prefers_known_families():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "http://ollama.test/api/tags"
        names = ["phi4:latest", "nomic-embed-text:latest", "qwen2.5:7b", "llama3.1:8b"]
        return httpx.Response(200, json={"models": [{"name": name} for name in names]})

    provider = OllamaProvider("http://ollama.test", transport=mock(handler))
    assert provider.local
    assert provider.default_model == "llama3", "the fallback before anything is listed"
    assert provider.list_models() == ["phi4:latest", "qwen2.5:7b", "llama3.1:8b"]
    assert provider.default_model == "llama3.1:8b"


@pytest.mark.parametrize(
    ("installed", "expected"),
    [
        ([], "llama3"),
        (["phi4:latest", "gemma3:4b", "qwen3:8b"], "qwen3:8b"),
        (["phi4:latest", "mistral:7b", "gemma3:4b"], "gemma3:4b"),
        (["phi4:latest", "deepseek-r1:7b"], "phi4:latest"),
    ],
)
def test_ollama_default_model(installed, expected):
    models = {"models": [{"name": name} for name in installed]}
    provider = OllamaProvider("http://ollama.test", transport=reply(200, json=models))
    provider.list_models()
    assert provider.default_model == expected


def test_ollama_streams_ndjson_after_the_system_prompt():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        lines = [
            {"message": {"content": "Hel"}, "done": False},
            {"message": {"content": "lo"}, "done": False},
            {"message": {"content": ""}, "done": True},
        ]
        return httpx.Response(200, text="\n".join(json.dumps(line) for line in lines))

    provider = OllamaProvider("http://ollama.test", transport=mock(handler))
    assert list(provider.stream(USER, "llama3", system="Be brief.")) == ["Hel", "lo"]
    body = seen["body"]
    assert body["messages"] == [{"role": "system", "content": "Be brief."}, *USER]
    assert body["model"] == "llama3" and body["stream"] is True
    assert body["options"]["num_ctx"] >= 8192, "the document excerpts must fit Ollama's context"


def test_ollama_failures_are_explained():
    provider = OllamaProvider("http://ollama.test", transport=failing(httpx.ConnectError))
    with pytest.raises(SetupNeeded, match=r"Can't reach Ollama at http://ollama\.test\. Is it"):
        provider.list_models()

    missing = reply(404, json={"error": "model 'llama3' not found"})
    provider = OllamaProvider("http://ollama.test", transport=missing)
    with pytest.raises(AIError, match="ollama pull llama3"):
        list(provider.stream(USER, "llama3", system=""))

    broken = reply(200, text=json.dumps({"error": "out of memory"}))
    provider = OllamaProvider("http://ollama.test", transport=broken)
    with pytest.raises(AIError, match="out of memory"):
        list(provider.stream(USER, "llama3", system=""))


# OpenAI


def openai_with(ids: list[str]) -> OpenAIProvider:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://api.openai.com/v1/models"
        assert request.headers["Authorization"] == "Bearer sk-test"
        return httpx.Response(200, json={"object": "list", "data": [{"id": i} for i in ids]})

    provider = OpenAIProvider("sk-test", transport=mock(handler))
    provider.list_models()
    return provider


def test_openai_lists_chat_models_without_duplicate_snapshots():
    ids = ["text-embedding-3-large", "gpt-4o", "gpt-4o-2024-08-06", "gpt-5-mini", "gpt-5"]
    ids += ["whisper-1", "o3", "gpt-4.1", "tts-1", "gpt-4.1-2025-04-14", "gpt-3.5-turbo-0125"]
    provider = openai_with(ids)
    assert provider.list_models() == [
        "gpt-3.5-turbo-0125",
        "gpt-4.1",
        "gpt-4o",
        "gpt-5",
        "gpt-5-mini",
        "o3",
    ]
    assert not provider.local


@pytest.mark.parametrize(
    ("ids", "expected"),
    [
        (["gpt-4o", "gpt-5-mini", "gpt-5", "gpt-4.1"], "gpt-5"),
        (["gpt-4.1-mini", "gpt-4.1", "gpt-4o"], "gpt-4.1"),
        (["gpt-4o-mini", "gpt-4o", "o3"], "gpt-4o"),
        (["llama-3.2-3b-instruct", "qwen2.5-7b"], "llama-3.2-3b-instruct"),
        ([], "gpt-4o-mini"),
    ],
)
def test_openai_default_model(ids, expected):
    assert openai_with(ids).default_model == expected


def test_openai_falls_back_to_gpt_4o_mini_when_listing_fails():
    provider = OpenAIProvider("sk-test", transport=reply(500, json={"error": {"message": "x"}}))
    with pytest.raises(AIError, match="server problem"):
        provider.list_models()
    assert provider.default_model == "gpt-4o-mini"


def test_openai_streams_server_sent_events_until_done():
    seen = {}
    events = (
        b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
        b": keep-alive\n\n"
        b'data: {"choices":[{"delta":{"content":" there"}}]}\n\n'
        b'data: {"choices":[],"usage":{"total_tokens":9}}\n\n'
        b"data: [DONE]\n\n"
        b'data: {"choices":[{"delta":{"content":"ignored"}}]}\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        seen["request"] = request
        # Split mid-line so the parser has to reassemble lines across network chunks.
        return httpx.Response(200, content=iter([events[:70], events[70:]]))

    provider = OpenAIProvider("sk-test", transport=mock(handler))
    assert list(provider.stream(USER, "gpt-5", system="Sys")) == ["Hello", " there"]
    request = seen["request"]
    assert request.url == "https://api.openai.com/v1/chat/completions"
    body = json.loads(request.content)
    assert body["model"] == "gpt-5" and body["stream"] is True
    assert body["messages"] == [{"role": "system", "content": "Sys"}, *USER]


def test_openai_compatible_server_on_this_computer():
    provider = OpenAIProvider("none", "localhost:1234/v1/", transport=reply(200, json={"data": []}))
    assert provider.base_url == "http://localhost:1234/v1"
    assert provider.local, "a server on this computer needs no upload prompt"
    assert OpenAIProvider("k", "llm.example.com/v1").base_url == "https://llm.example.com/v1"


@pytest.mark.parametrize(
    ("status", "error", "message"),
    [
        (401, {"message": "Incorrect API key", "code": "invalid_api_key"}, "API key was rejected"),
        (429, {"message": "Rate limit reached", "code": "rate_limit_exceeded"}, "(?i)rate limited"),
        (
            429,
            {"message": "You exceeded your current quota", "code": "insufficient_quota"},
            "credit",
        ),
        (404, {"message": "The model does not exist", "code": "model_not_found"}, "'gpt-9'"),
        (400, {"message": "context_length_exceeded"}, "HTTP 400 .context_length_exceeded"),
        (503, {"message": "busy"}, "overloaded"),
    ],
)
def test_openai_http_errors(status, error, message):
    provider = OpenAIProvider("sk-test", transport=reply(status, json={"error": error}))
    with pytest.raises(AIError, match=message):
        list(provider.stream(USER, "gpt-9", system=""))


def test_rejected_keys_and_rate_limits_read_as_the_spec_says():
    provider = OpenAIProvider("sk-bad", transport=reply(401, json={"error": {"message": "no"}}))
    with pytest.raises(SetupNeeded, match="OpenAI API key was rejected"):
        provider.list_models()
    provider = OpenAIProvider("sk", transport=reply(429, json={"error": {"message": "slow"}}))
    with pytest.raises(AIError, match="Rate limited by OpenAI, try again shortly"):
        list(provider.stream(USER, "gpt-5", system=""))


def test_openai_error_inside_the_stream():
    events = b'data: {"error": {"message": "The server had an error"}}\n\n'
    provider = OpenAIProvider("sk-test", transport=reply(200, content=events))
    with pytest.raises(AIError, match="The server had an error"):
        list(provider.stream(USER, "gpt-5", system=""))


def test_timeouts_and_refused_connections():
    provider = OpenAIProvider("sk-test", transport=failing(httpx.ReadTimeout))
    with pytest.raises(AIError, match="took too long"):
        list(provider.stream(USER, "gpt-5", system=""))
    provider = OpenAIProvider("sk-test", transport=failing(httpx.ConnectError))
    with pytest.raises(AIError, match="Can't connect to OpenAI"):
        provider.list_models()
    provider = AnthropicProvider("sk-ant", transport=failing(httpx.ConnectTimeout))
    with pytest.raises(AIError, match="Can't connect to Claude"):
        list(provider.stream(USER, "claude-opus-5-5", system=""))


def test_unreadable_replies():
    provider = OpenAIProvider("sk-test", transport=reply(200, content=b"data: {not json\n\n"))
    with pytest.raises(AIError, match="couldn't be read"):
        list(provider.stream(USER, "gpt-5", system=""))


# Anthropic


def test_anthropic_streams_text_deltas_only():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["request"] = request
        events = sse(
            {"type": "message_start", "message": {"id": "msg_1", "content": []}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "ping"},
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "Hi"},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "!"},
            },
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        )
        return httpx.Response(200, content=events)

    provider = AnthropicProvider("sk-ant", transport=mock(handler))
    assert list(provider.stream(USER, "claude-opus-5-5", system="Sys")) == ["Hi", "!"]
    request = seen["request"]
    assert request.url == "https://api.anthropic.com/v1/messages"
    assert request.headers["x-api-key"] == "sk-ant"
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert json.loads(request.content) == {
        "model": "claude-opus-5-5",
        "max_tokens": ANTHROPIC_MAX_TOKENS,
        "system": "Sys",
        "messages": USER,
        "stream": True,
    }


def test_anthropic_error_events_and_refusals():
    overloaded = sse(
        {"type": "message_start", "message": {}},
        {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
    )
    provider = AnthropicProvider("sk-ant", transport=reply(200, content=overloaded))
    with pytest.raises(AIError, match="overloaded right now, try again shortly"):
        list(provider.stream(USER, "claude-opus-5-5", system=""))

    refused = sse(
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Part"}},
        {"type": "message_delta", "delta": {"stop_reason": "refusal"}},
    )
    provider = AnthropicProvider("sk-ant", transport=reply(200, content=refused))
    chunks = provider.stream(USER, "claude-opus-5-5", system="")
    assert next(chunks) == "Part"
    with pytest.raises(AIError, match="declined"):
        next(chunks)


@pytest.mark.parametrize(
    ("status", "kind", "message"),
    [
        (401, "authentication_error", "Claude API key was rejected .invalid x-api-key"),
        (404, "not_found_error", "doesn't offer the model 'claude-nope'"),
        (429, "rate_limit_error", "Rate limited by Claude"),
        (529, "overloaded_error", "overloaded"),
    ],
)
def test_anthropic_http_errors(status, kind, message):
    body = {"type": "error", "error": {"type": kind, "message": "invalid x-api-key"}}
    provider = AnthropicProvider("sk-ant", transport=reply(status, json=body))
    with pytest.raises(AIError, match=message):
        list(provider.stream(USER, "claude-nope", system=""))


def test_anthropic_lists_models_and_defaults_to_opus():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models"
        assert request.headers["x-api-key"] == "sk-ant"
        models = [{"id": "claude-opus-5-5", "type": "model"}, {"id": "claude-sonnet-5-5"}]
        return httpx.Response(200, json={"data": models, "has_more": False})

    provider = AnthropicProvider("sk-ant", transport=mock(handler))
    assert provider.default_model == "claude-opus-5-5"
    assert provider.list_models() == ["claude-opus-5-5", "claude-sonnet-5-5"]
    assert provider.default_model == "claude-opus-5-5"


def test_anthropic_falls_back_to_the_first_listed_model():
    models = {"data": [{"id": "claude-sonnet-5-5"}, {"id": "claude-haiku-5-5"}]}
    provider = AnthropicProvider("sk-ant", transport=reply(200, json=models))
    provider.list_models()
    assert provider.default_model == "claude-sonnet-5-5"


# ChatGPT plans


class Tokens:
    """Stands in for the ChatGPT sign-in: hands out tokens and renews a rejected one."""

    def __init__(self, *tokens: str, plan: bool = True) -> None:
        self.tokens = list(tokens)
        self.plan = plan
        self.rejections: list[str | None] = []

    def access_token(self, *, rejected: str | None = None) -> str:
        self.rejections.append(rejected)
        if self.tokens and rejected == self.tokens[0]:
            self.tokens.pop(0)
        if not self.tokens:
            raise SignInRequired(SIGN_IN_NEEDED)
        return self.tokens[0]

    def account(self) -> Account | None:
        return Account("reader@example.com", "", "user-1", self.plan) if self.tokens else None


RESPONSES_STREAM = (
    # Recorded from the Responses API's streaming format, ids shortened.
    b'event: response.created\ndata: {"type":"response.created","sequence_number":0,'
    b'"response":{"id":"resp_1","object":"response","status":"in_progress","output":[]}}\n\n'
    b'event: response.in_progress\ndata: {"type":"response.in_progress","sequence_number":1,'
    b'"response":{"id":"resp_1","status":"in_progress"}}\n\n'
    b'event: response.output_item.added\ndata: {"type":"response.output_item.added",'
    b'"sequence_number":2,"output_index":0,"item":{"id":"rs_1","type":"reasoning",'
    b'"summary":[]}}\n\n'
    b'event: response.output_item.done\ndata: {"type":"response.output_item.done",'
    b'"sequence_number":3,"output_index":0,"item":{"id":"rs_1","type":"reasoning"}}\n\n'
    b'event: response.output_item.added\ndata: {"type":"response.output_item.added",'
    b'"sequence_number":4,"output_index":1,"item":{"id":"msg_1","type":"message",'
    b'"status":"in_progress","role":"assistant","content":[]}}\n\n'
    b'event: response.content_part.added\ndata: {"type":"response.content_part.added",'
    b'"sequence_number":5,"item_id":"msg_1","output_index":1,"content_index":0,'
    b'"part":{"type":"output_text","text":"","annotations":[]}}\n\n'
    b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta",'
    b'"sequence_number":6,"item_id":"msg_1","output_index":1,"content_index":0,'
    b'"delta":"Barn owls"}\n\n'
    b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta",'
    b'"sequence_number":7,"item_id":"msg_1","output_index":1,"content_index":0,'
    b'"delta":" [p. 2]."}\n\n'
    b'event: response.output_text.done\ndata: {"type":"response.output_text.done",'
    b'"sequence_number":8,"item_id":"msg_1","output_index":1,"content_index":0,'
    b'"text":"Barn owls [p. 2]."}\n\n'
    b'event: response.completed\ndata: {"type":"response.completed","sequence_number":9,'
    b'"response":{"id":"resp_1","status":"completed","usage":{"total_tokens":42}}}\n\n'
)


def test_chatgpt_streams_the_responses_api_by_the_plan_rules():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=iter([RESPONSES_STREAM[:333], RESPONSES_STREAM[333:]]))

    provider = ChatGPTProvider(Tokens("token-1"), transport=mock(handler))
    assert (provider.id, provider.name, provider.local) == ("chatgpt", "ChatGPT", False)
    chunks = list(provider.stream(CONVERSATION, "gpt-6.1-sol", system="Answer from the PDF."))
    assert chunks == ["Barn owls", " [p. 2]."]
    (request,) = seen
    assert request.url == "https://api.openai.com/v1/responses"
    assert request.headers["Authorization"] == "Bearer token-1"
    assert json.loads(request.content) == {
        "model": "gpt-6.1-sol",
        "instructions": "Answer from the PDF.",
        "input": CONVERSATION,
        "store": False,
        "stream": True,
    }, "the whole history, no system item and none of the unsupported fields"


def test_chatgpt_answers_count_only_once_completed():
    cut_off = RESPONSES_STREAM.split(b"event: response.output_text.done")[0]
    provider = ChatGPTProvider(Tokens("token-1"), transport=reply(200, content=cut_off))
    chunks = provider.stream(USER, "gpt-6.1-sol", system="")
    assert next(chunks) == "Barn owls"
    assert next(chunks) == " [p. 2]."
    with pytest.raises(AIError, match="ended before the answer was finished"):
        next(chunks)


@pytest.mark.parametrize(
    ("event", "error", "message"),
    [
        (
            {"type": "response.failed", "response": {"error": {"code": "server_error"}}},
            AIError,
            "ChatGPT: server_error",
        ),
        (
            {
                "type": "response.failed",
                "response": {"error": {"code": "subscription_sharing_usage_limit_exceeded"}},
            },
            UsageLimitReached,
            r"usage limit.*chatgpt\.com/settings/usage",
        ),
        (
            {"type": "response.incomplete", "response": {"incomplete_details": {"reason": "x_y"}}},
            AIError,
            r"stopped before finishing the answer \(x y\)",
        ),
        (
            {"type": "error", "code": "rate_limit_exceeded", "message": "Slow down"},
            AIError,
            "Rate limited by ChatGPT",
        ),
    ],
)
def test_chatgpt_failures_inside_the_stream(event, error, message):
    events = sse({"type": "response.output_text.delta", "delta": "Part"}, event)
    provider = ChatGPTProvider(Tokens("token-1"), transport=reply(200, content=events))
    chunks = provider.stream(USER, "gpt-6.1-sol", system="")
    assert next(chunks) == "Part"
    with pytest.raises(error, match=message) as caught:
        next(chunks)
    if error is UsageLimitReached:
        assert caught.value.manage_url == "https://chatgpt.com/settings/usage"


def test_chatgpt_renews_a_refused_token_and_tries_once_more():
    authorizations = []

    def handler(request: httpx.Request) -> httpx.Response:
        authorizations.append(request.headers["Authorization"])
        if len(authorizations) == 1:
            return httpx.Response(401, json={"error": {"message": "expired", "code": None}})
        return httpx.Response(200, content=RESPONSES_STREAM)

    tokens = Tokens("token-1", "token-2")
    provider = ChatGPTProvider(tokens, transport=mock(handler))
    assert "".join(provider.stream(USER, "gpt-6.1-sol", system="")) == "Barn owls [p. 2]."
    assert authorizations == ["Bearer token-1", "Bearer token-2"]
    assert tokens.rejections == [None, "token-1"]


def test_chatgpt_asks_to_sign_in_again_when_the_renewed_token_is_refused_too():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(401, json={"detail": "Missing direct permission"})

    provider = ChatGPTProvider(Tokens("token-1", "token-2"), transport=mock(handler))
    with pytest.raises(SetupNeeded, match=r"didn't accept your sign-in \(Missing direct perm"):
        list(provider.stream(USER, "gpt-6.1-sol", system=""))
    assert len(calls) == 2, "one retry, not a loop"


def test_chatgpt_when_signed_out():
    calls = []
    provider = ChatGPTProvider(Tokens(), transport=mock(lambda request: calls.append(request)))
    with pytest.raises(SetupNeeded, match="Sign in with ChatGPT in AI Settings"):
        list(provider.stream(USER, "gpt-6.1-sol", system=""))
    with pytest.raises(SetupNeeded, match="Sign in with ChatGPT"):
        provider.list_models()
    assert calls == []


@pytest.mark.parametrize(
    ("status", "body", "error", "message"),
    [
        (
            403,
            {"error": {"code": "subscription_sharing_user_not_eligible", "message": "Free plan"}},
            SetupNeeded,
            r"plan can't be used in PDF Chat \(Free plan\).*API key",
        ),
        (
            429,
            {"error": {"code": "subscription_sharing_usage_limit_exceeded", "message": "x"}},
            UsageLimitReached,
            "usage limit",
        ),
        (503, {"detail": "Direct routing is unavailable"}, AIError, "isn't available right now"),
        (
            400,
            {
                "error": {
                    "code": "subscription_sharing_unsupported_capability",
                    "message": "Unsupported tool",
                    "param": "tools",
                }
            },
            AIError,
            r"can't be used for this \(Unsupported tool\)",
        ),
        (403, {"detail": "Not available in your region"}, AIError, "refused the request .Not av"),
        (404, {"error": {"message": "No such model"}}, AIError, "doesn't offer the model"),
    ],
)
def test_chatgpt_plan_errors_before_the_stream(status, body, error, message):
    provider = ChatGPTProvider(Tokens("token-1"), transport=reply(status, json=body))
    with pytest.raises(error, match=message):
        list(provider.stream(USER, "gpt-6.1-sol", system=""))


def test_chatgpt_lists_the_account_models_in_openai_order():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["Authorization"])
        assert request.url == "https://api.openai.com/v1/models"
        if len(calls) == 1:
            return httpx.Response(401, json={"error": {"message": "expired"}})
        models = [
            {"slug": "gpt-6.1-sol", "display_name": "GPT-6.1 Sol", "visibility": "list"},
            {"slug": "gpt-internal", "display_name": "Internal", "visibility": "hide"},
            {"slug": "gpt-6.1-mini", "display_name": "GPT-6.1 Mini", "visibility": "list"},
        ]
        return httpx.Response(200, json={"models": models})

    provider = ChatGPTProvider(Tokens("token-1", "token-2"), transport=mock(handler))
    assert provider.default_model == "gpt-6.1-sol", "OpenAI's documented model until listed"
    assert provider.list_models() == ["gpt-6.1-sol", "gpt-6.1-mini"]
    assert calls == ["Bearer token-1", "Bearer token-2"]
    assert provider.default_model == "gpt-6.1-sol"
    assert provider.label("gpt-6.1-mini") == "GPT-6.1 Mini"
    assert provider.label("unknown") == "unknown"


def test_chatgpt_default_model_follows_the_list():
    models = {"models": [{"slug": "gpt-7-terra", "display_name": "GPT-7 Terra"}]}
    provider = ChatGPTProvider(Tokens("token-1"), transport=reply(200, json=models))
    provider.list_models()
    assert provider.default_model == "gpt-7-terra"


# Choosing providers and storing keys


def test_available_providers_put_chatgpt_after_local_models():
    store = KeyStore(MemoryKeyring())
    store.set("anthropic", "sk-ant")
    store.set("openai", "sk-openai")
    providers = available_providers(store, chatgpt=Tokens("token-1"))
    assert [p.id for p in providers] == ["ollama", "chatgpt", "anthropic", "openai"]
    assert isinstance(providers[1], ChatGPTProvider) and not providers[1].local
    no_plan = available_providers(store, chatgpt=Tokens("token-1", plan=False))
    assert [p.id for p in no_plan] == ["ollama", "anthropic", "openai"]
    signed_out = available_providers(store, chatgpt=Tokens())
    assert [p.id for p in signed_out] == ["ollama", "anthropic", "openai"]


def test_available_providers_follow_the_stored_keys():
    store = KeyStore(MemoryKeyring())
    assert [p.id for p in available_providers(store)] == ["ollama"]
    store.set("anthropic", "sk-ant")
    store.set("openai", "sk-openai")
    providers = available_providers(
        store, ollama_host="gpu-box:11434", openai_base_url="http://localhost:1234/v1"
    )
    assert [(p.id, p.name, p.local) for p in providers] == [
        ("ollama", "Local", True),
        ("anthropic", "Claude", False),
        ("openai", "OpenAI", True),
    ]
    assert providers[0].base_url == "http://gpu-box:11434"
    assert providers[2].base_url == "http://localhost:1234/v1"


def test_key_store_round_trip():
    backend = MemoryKeyring()
    store = KeyStore(backend)
    assert store.available()
    assert store.get("openai") is None
    store.set("openai", "sk-1")
    assert backend.passwords == {("pdfchat", "openai"): "sk-1"}
    assert store.get("openai") == "sk-1"
    store.delete("openai")
    store.delete("openai")  # removing a key that isn't there is fine
    assert store.get("openai") is None


def test_key_store_without_a_keychain():
    store = KeyStore(NoKeyring())
    assert not store.available()
    assert store.get("anthropic") is None
    with pytest.raises(KeyStoreError, match="Couldn't save the key"):
        store.set("anthropic", "sk-ant")


def test_server_sent_event_parser():
    lines = [": comment", "event: a", "data: one", "data: two", "", "", "data:last"]
    assert list(sse_events(lines)) == [("a", "one\ntwo"), ("", "last")]
