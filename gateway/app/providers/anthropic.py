"""Backend for the Claude API (Messages endpoint), called over plain HTTP.

Plain httpx instead of the SDK keeps the error mapping identical to the
self-hosted adapter, so fallback decisions are made on the same terms.
"""

from __future__ import annotations

import httpx

from .base import Completion, Message, ProviderError, Usage, classify_http_status

API_VERSION = "2023-06-01"


class AnthropicProvider:
    def __init__(
        self,
        api_key: str | None,
        model: str,
        *,
        timeout_s: float,
        connect_timeout_s: float = 5.0,
        send_temperature: bool = False,
        thinking: str | None = "disabled",
        base_url: str = "https://api.anthropic.com",
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.name = "anthropic"
        self.model = model
        self._api_key = api_key
        self._send_temperature = send_temperature
        self._thinking = thinking
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout_s, connect=connect_timeout_s),
            transport=transport,
        )

    async def complete(
        self, messages: list[Message], *, max_tokens: int, temperature: float
    ) -> Completion:
        if not self._api_key:
            raise ProviderError("not_configured", "ANTHROPIC_API_KEY is not set", retryable=False)

        # The Messages API takes system prompts as a separate field.
        system = "\n\n".join(m.content for m in messages if m.role == "system")
        body: dict = {
            "model": self.model,
            "max_tokens": max_tokens,
            "messages": [m.model_dump() for m in messages if m.role != "system"],
        }
        # Off by default: newer models answer `temperature` with a 400
        # ("`temperature` is deprecated for this model."), incident #2.
        if self._send_temperature:
            body["temperature"] = temperature
        # Haiku 5.5 thinks by default, and thinking counts against max_tokens:
        # with the small budgets callers send, it used them all and returned
        # empty or cut-off text (incident #15). "disabled" for this gateway's
        # short answers; None omits the field, for models that reject it.
        if self._thinking:
            body["thinking"] = {"type": self._thinking}
        if system:
            body["system"] = system

        headers = {"x-api-key": self._api_key, "anthropic-version": API_VERSION}
        try:
            resp = await self._client.post("/v1/messages", json=body, headers=headers)
        except httpx.ConnectTimeout as exc:
            raise ProviderError("connect_timeout", "anthropic connect timed out", retryable=True) from exc
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout", "anthropic timed out", retryable=True) from exc
        except httpx.TransportError as exc:
            raise ProviderError("connect_error", f"anthropic unreachable: {exc}", retryable=True) from exc

        if resp.status_code != 200:
            reason, retryable = classify_http_status(resp.status_code)
            try:
                retry_after = max(1, int(float(resp.headers.get("retry-after", ""))))
            except ValueError:
                retry_after = None
            raise ProviderError(
                reason,
                f"anthropic returned {resp.status_code}: {resp.text[:300]}",
                retryable=retryable,
                status=resp.status_code,
                retry_after_s=retry_after,
            )

        try:
            data = resp.json()
            content = "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")
        except (ValueError, KeyError, TypeError) as exc:
            raise ProviderError("bad_response", "anthropic sent an unexpected body", retryable=True) from exc

        usage = data.get("usage") or {}
        return Completion(
            content=content,
            model=data.get("model", self.model),
            usage=Usage(
                input_tokens=usage.get("input_tokens", 0),
                output_tokens=usage.get("output_tokens", 0),
            ),
            finish_reason=data.get("stop_reason"),
        )

    async def aclose(self) -> None:
        await self._client.aclose()
