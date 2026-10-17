import json

import httpx
import pytest

from pdfchat.core.ai import AIError
from pdfchat.core.ai.ollama import OllamaClient, base_url


def client_for(handler) -> OllamaClient:
    return OllamaClient("http://ollama.test", "llama3", transport=httpx.MockTransport(handler))


def test_base_url_from_argument_environment_or_default(monkeypatch):
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    assert base_url() == "http://localhost:11434"
    monkeypatch.setenv("OLLAMA_HOST", "10.0.0.5:11434")
    assert base_url() == "http://10.0.0.5:11434"
    assert base_url("https://gpu-box:443/") == "https://gpu-box:443"


def test_chat_streams_chunks_until_done():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        lines = [
            {"message": {"content": "Hello"}, "done": False},
            {"message": {"content": ", world"}, "done": False},
            {"message": {"content": ""}, "done": True},
        ]
        return httpx.Response(200, text="\n".join(json.dumps(line) for line in lines))

    with client_for(handler) as client:
        chunks = list(client.chat([{"role": "user", "content": "hi"}]))
    assert chunks == ["Hello", ", world"]
    assert seen["body"]["model"] == "llama3" and seen["body"]["stream"] is True


def test_missing_model_explains_how_to_install_it():
    def handler(request):
        return httpx.Response(404, json={"error": "model 'llama3' not found"})

    with client_for(handler) as client, pytest.raises(AIError, match="ollama pull llama3"):
        list(client.chat([]))


def test_error_inside_the_stream():
    def handler(request):
        return httpx.Response(200, text=json.dumps({"error": "out of memory"}))

    with client_for(handler) as client, pytest.raises(AIError, match="out of memory"):
        list(client.chat([]))


def test_unreachable_server():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    with client_for(handler) as client, pytest.raises(AIError, match="Is it running"):
        list(client.chat([]))
