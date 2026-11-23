from __future__ import annotations

import asyncio
import json
import logging
import os

from .http import post_json
from .models import jsonable


class TelegramNotifier:
    """Optional, bounded best-effort notifications; never block market processing."""

    def __init__(
        self,
        enabled: bool,
        logger: logging.Logger,
        *,
        token: str | None = None,
        chat_id: str | None = None,
    ):
        self.logger = logger
        self.token = (
            (os.environ.get("TELEGRAM_BOT_TOKEN", "") if token is None else token)
            if enabled
            else ""
        )
        self.chat_id = (
            (os.environ.get("TELEGRAM_CHAT_ID", "") if chat_id is None else chat_id)
            if enabled
            else ""
        )
        if enabled and (not self.token or not self.chat_id):
            raise ValueError("Telegram enabled but TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID missing")
        self.queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=100)
        self.enabled = enabled

    def enqueue(self, event: dict) -> None:
        if not self.enabled or event.get("type") not in {
            "paper_open",
            "paper_close",
            "risk_halt",
            "startup",
            "shutdown",
            "feed_down",
            "feed_up",
        }:
            return
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            self.logger.warning("Telegram queue full; notification dropped (ledger intact)")

    async def run(self) -> None:
        if not self.enabled:
            await asyncio.Future()
        while True:
            event = await self.queue.get()
            text = "PAPER ONLY | " + json.dumps(jsonable(event), ensure_ascii=False)
            try:
                # Do not log the request URL, token, remote exception text or response body.
                result = await asyncio.to_thread(
                    post_json,
                    f"https://api.telegram.org/bot{self.token}/sendMessage",
                    {"chat_id": self.chat_id, "text": text[:3900]},
                    timeout=8,
                )
                if not isinstance(result, dict) or not result.get("ok"):
                    self.logger.warning("Telegram rejected a notification")
            except (OSError, ValueError):
                self.logger.warning("Telegram delivery failed; see local trade ledger")
            finally:
                self.queue.task_done()
            # No automatic retry after ambiguous POST: avoid duplicate messages.
            await asyncio.sleep(1)
