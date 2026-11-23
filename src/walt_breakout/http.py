from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request


def post_json(url: str, payload: dict, *, timeout: int = 10) -> dict | list:
    from . import go_transport

    if go_transport.current() is not None:
        return go_transport.post_json(url, payload, timeout=timeout)
    request = urllib.request.Request(
        url,
        json.dumps(payload).encode(),
        {"Content-Type": "application/json", "User-Agent": "walt-breakout-paper/0.1"},
    )
    # Callers pass fixed https endpoints; redirects are disabled by Go transport.
    with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310
        if response.status != 200:
            raise OSError("Non-200 response")
        return json.loads(response.read(8_000_000))


async def info(payload: dict, *, attempts: int = 3) -> dict | list:
    # This public endpoint is documented and READ-ONLY, despite its HTTP POST method.
    for attempt in range(attempts):
        try:
            return await asyncio.to_thread(post_json, "https://api.hyperliquid.xyz/info", payload)
        except (OSError, ValueError):
            if attempt + 1 == attempts:
                raise
            await asyncio.sleep(min(2**attempt, 8))
    raise RuntimeError("Unreachable")
