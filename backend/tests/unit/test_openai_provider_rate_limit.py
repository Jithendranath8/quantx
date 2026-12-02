"""
QuantX — The OpenAI-compatible provider waits out short rate limits.

Groq's free tier allows 8,000 tokens per minute for gpt-oss-120b, and one
multi-agent run spends more than that in a burst. The 429 that followed was
raised straight out of the run as a 500, although the provider had said to
retry in under a second.
"""

from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openai import RateLimitError

from app.agents.llm import openai_provider
from app.agents.llm.base import ChatMessage
from app.agents.llm.openai_provider import MAX_RATE_LIMIT_WAIT_SECONDS, RATE_LIMIT_RETRIES, OpenAIProvider


def _rate_limited(headers: dict[str, str]) -> RateLimitError:
    request = httpx.Request("POST", "https://llm.test/v1/chat/completions")
    response = httpx.Response(429, headers=headers, request=request)
    return RateLimitError("Rate limit reached on tokens per minute", response=response, body=None)


def _completion(text: str) -> Any:
    message = SimpleNamespace(content=text, tool_calls=None)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        model="test-model",
    )


class ScriptedCompletions:
    def __init__(self, failures: list[RateLimitError]) -> None:
        self._failures = list(failures)
        self.calls = 0

    async def create(self, **_: Any) -> Any:
        self.calls += 1
        if self._failures:
            raise self._failures.pop(0)
        return _completion("ok")


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []

    async def _sleep(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr(openai_provider.asyncio, "sleep", _sleep)
    return recorded


def _provider(completions: ScriptedCompletions) -> OpenAIProvider:
    provider = OpenAIProvider(api_key="test", model="test-model", base_url="https://llm.test/v1")
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=completions))  # type: ignore[assignment]
    return provider


MESSAGES = [ChatMessage(role="user", content="hello")]


@pytest.mark.unit
class TestRateLimitRetry:
    @pytest.mark.asyncio
    async def test_short_rate_limits_are_waited_out(self, waits: list[float]) -> None:
        completions = ScriptedCompletions(
            [_rate_limited({"retry-after-ms": "577"}), _rate_limited({"retry-after": "1"})]
        )
        response = await _provider(completions).chat(MESSAGES)

        assert response.text == "ok"
        assert completions.calls == 3
        assert waits == [pytest.approx(0.577), pytest.approx(1.0)]

    @pytest.mark.asyncio
    async def test_a_long_wait_fails_at_once(self, waits: list[float]) -> None:
        """A daily quota says to come back in minutes: not worth holding a request for."""
        completions = ScriptedCompletions([_rate_limited({"retry-after": str(MAX_RATE_LIMIT_WAIT_SECONDS + 600)})])

        with pytest.raises(RateLimitError):
            await _provider(completions).chat(MESSAGES)
        assert completions.calls == 1
        assert waits == []

    @pytest.mark.asyncio
    async def test_retries_are_bounded(self, waits: list[float]) -> None:
        completions = ScriptedCompletions([_rate_limited({"retry-after": "0.1"})] * (RATE_LIMIT_RETRIES + 5))

        with pytest.raises(RateLimitError):
            await _provider(completions).chat(MESSAGES)
        assert completions.calls == RATE_LIMIT_RETRIES + 1
        assert len(waits) == RATE_LIMIT_RETRIES
