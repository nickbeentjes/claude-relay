"""Optional passthrough to a memory service.

If ``RELAY_MEMORY_URL`` is set, owner callers get two MCP tools that forward
to that service. The upstream contract is deliberately small:

* ``GET  <url>/search?q=<text>`` returns a JSON object;
* ``POST <url>/turns`` accepts ``{"role", "content", "source"}`` and returns a
  JSON object.

The base URL comes from configuration only and the paths are fixed, so a
caller cannot steer the relay to another host. Query text is passed as a
parameter and encoded by the HTTP client, never formatted into the URL.
"""

from __future__ import annotations

from typing import Any

import httpx

from claude_relay.errors import BackendError

MAX_RESPONSE_BYTES = 262_144
_TIMEOUT_SECONDS = 8.0


class MemoryBackend:
    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._transport = transport

    async def search(self, query: str) -> dict[str, Any]:
        return await self._request("GET", "/search", params={"q": query})

    async def log_turn(self, role: str, content: str) -> dict[str, Any]:
        body = {"role": role, "content": content, "source": "claude-relay"}
        return await self._request("POST", "/turns", json=body)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                headers=self._headers,
                timeout=_TIMEOUT_SECONDS,
                transport=self._transport,
            ) as client:
                response = await client.request(method, path, params=params, json=json)
        except httpx.HTTPError as exc:
            raise BackendError("memory backend is unreachable") from exc
        if response.status_code >= 400:
            raise BackendError(f"memory backend returned HTTP {response.status_code}")
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise BackendError("memory backend response is too large")
        try:
            data = response.json()
        except ValueError as exc:
            raise BackendError("memory backend returned a non-JSON response") from exc
        if not isinstance(data, dict):
            raise BackendError("memory backend returned an unexpected JSON shape")
        return data
