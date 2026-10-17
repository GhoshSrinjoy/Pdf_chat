"""Streaming chat with a local model served by Ollama."""

import json
import os
from collections.abc import Iterator

import httpx

from . import AIError

DEFAULT_HOST = "http://localhost:11434"
DEFAULT_MODEL = "llama3"


def base_url(host: str | None = None) -> str:
    """Ollama's address: ``host``, else $OLLAMA_HOST, else the default local port."""
    host = host or os.environ.get("OLLAMA_HOST") or DEFAULT_HOST
    if "://" not in host:
        host = f"http://{host}"
    return host.rstrip("/")


class OllamaClient:
    def __init__(
        self,
        host: str | None = None,
        model: str = DEFAULT_MODEL,
        *,
        timeout: float = 300.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url(host)
        self.model = model
        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout, connect=5.0),
            transport=transport,
        )

    def __enter__(self) -> "OllamaClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def chat(self, messages: list[dict[str, str]]) -> Iterator[str]:
        """Stream the model's reply to ``messages`` as text chunks."""
        body = {"model": self.model, "messages": messages, "stream": True}
        try:
            with self._http.stream("POST", "/api/chat", json=body) as response:
                if response.status_code != 200:
                    response.read()
                    raise AIError(self._describe_failure(response))
                for line in response.iter_lines():
                    if not line.strip():
                        continue
                    data = json.loads(line)
                    if error := data.get("error"):
                        raise AIError(f"Ollama: {error}")
                    if chunk := data.get("message", {}).get("content"):
                        yield chunk
                    if data.get("done"):
                        return
        except httpx.ConnectError:
            raise AIError(f"Can't reach Ollama at {self.base_url}. Is it running?") from None
        except httpx.HTTPError as exc:
            raise AIError(f"Ollama request failed: {exc}") from None

    def _describe_failure(self, response: httpx.Response) -> str:
        try:
            detail = response.json().get("error", "")
        except ValueError:
            detail = response.text
        if response.status_code == 404 and "not found" in detail:
            return f"Model {self.model!r} isn't installed. Run: ollama pull {self.model}"
        return f"Ollama returned HTTP {response.status_code}: {detail}"
