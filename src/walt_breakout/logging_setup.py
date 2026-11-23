from __future__ import annotations

import json
import logging
import os
import re
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .models import jsonable


def redact(text: str) -> str:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if token:
        text = text.replace(token, "<redacted>")
    return re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot<redacted>", text)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        event = getattr(record, "event", {})
        return redact(
            json.dumps(
                {
                    "time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "level": record.levelname,
                    "message": record.getMessage(),
                    "event": jsonable(event),
                },
                ensure_ascii=False,
            )
        )


def setup_logging(directory: Path) -> logging.Logger:
    directory.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("walt_breakout")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    for handler in (
        logging.StreamHandler(),
        RotatingFileHandler(
            directory / "bot.jsonl", maxBytes=5_000_000, backupCount=5, encoding="utf-8"
        ),
    ):
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    return logger
