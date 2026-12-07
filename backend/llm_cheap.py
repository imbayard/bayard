"""Cheap-model client: DeepSeek via the homelab gateway at llm.stable.guru.

The gateway runs on the Dell box behind a Cloudflare Tunnel. It holds the upstream isoquant key,
pins the model, caps max_tokens at 4096, rate-limits, and adds the zero-data-retention header.
Two layers of auth: the Cloudflare Access service-token headers stop everything else at
Cloudflare's edge, then the gateway checks the bearer key.

Server-side only. LLM_API_KEY and the CF_ACCESS_* values must never reach the frontend bundle.

The client is built lazily, so the app still boots without these vars set; only a call fails.
The box is a laptop on home wifi, so callers should treat failures as expected and fall back.

    python -m backend.llm_cheap "Say hello in five words."   # smoke test
"""

import logging
import os
from collections.abc import AsyncIterator

from dotenv import load_dotenv
from openai import AsyncOpenAI

load_dotenv()

log = logging.getLogger(__name__)

MODEL = "deepseek-v4.1-flash-1017-fast"  # the only model the gateway accepts; others get a 400
BASE_URL = os.environ.get("LLM_BASE_URL", "https://llm.stable.guru/v1")
_REQUIRED = ("LLM_API_KEY", "CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET")

_client: AsyncOpenAI | None = None


def _get_client() -> AsyncOpenAI:
    global _client
    if _client is None:
        missing = [name for name in _REQUIRED if not os.environ.get(name)]
        if missing:
            raise RuntimeError(f"Cheap LLM not configured; missing env: {', '.join(missing)}")
        _client = AsyncOpenAI(
            base_url=BASE_URL,
            api_key=os.environ["LLM_API_KEY"],
            default_headers={
                "CF-Access-Client-Id": os.environ["CF_ACCESS_CLIENT_ID"],
                "CF-Access-Client-Secret": os.environ["CF_ACCESS_CLIENT_SECRET"],
            },
            timeout=120,  # matches the gateway's upstream timeout
            max_retries=2,  # the SDK honors Retry-After on the gateway's 429s
        )
    return _client


async def complete(
    messages: list[dict],
    *,
    max_tokens: int = 1000,
    reasoning_effort: str = "low",
) -> str:
    """One non-streaming completion. Reasoning spends output tokens, so a small max_tokens can
    return empty content; keep it in the hundreds or lower reasoning_effort."""
    response = await _get_client().chat.completions.create(
        model=MODEL,
        messages=messages,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
    )
    choice = response.choices[0]
    if not choice.message.content:
        log.warning("cheap llm: empty content (finish_reason=%s)", choice.finish_reason)
    return choice.message.content or ""


async def stream(
    messages: list[dict],
    *,
    max_tokens: int = 1000,
    reasoning_effort: str = "low",
) -> AsyncIterator[str]:
    """Yield content deltas as they arrive."""
    chunks = await _get_client().chat.completions.create(
        model=MODEL,
        messages=messages,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
        stream=True,
    )
    async for chunk in chunks:
        if chunk.choices and chunk.choices[0].delta.content:
            yield chunk.choices[0].delta.content


if __name__ == "__main__":
    import asyncio
    import sys

    async def _main(prompt: str) -> None:
        try:
            print(await complete([{"role": "user", "content": prompt}]))
        finally:
            if _client is not None:
                await _client.close()  # else Windows' Proactor loop warns at exit

    asyncio.run(_main(" ".join(sys.argv[1:]) or "Say hello in five words."))
