"""Structured JSON logging with rotation and automatic secret redaction."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Iterable

_SECRET_PATTERNS = [
    re.compile(r'("?(?:api[-_]?key|api[-_]?secret|signature|secret|token|password)"?\s*[:=]\s*)"?([^"\s,}]+)"?', re.IGNORECASE),
    re.compile(r"(bot\d+:[A-Za-z0-9_-]{20,})"),
]


class SecretRedactingFilter(logging.Filter):
    """Redacts API keys, secrets, signatures, and explicit secret values from logs."""

    def __init__(self, explicit_secrets: Iterable[str] | None = None) -> None:
        super().__init__()
        self._explicit_secrets = [s for s in (explicit_secrets or []) if s and len(s) >= 6]

    def _redact(self, text: str) -> str:
        for secret in self._explicit_secrets:
            if secret in text:
                text = text.replace(secret, "***REDACTED***")
        for pattern in _SECRET_PATTERNS:
            if pattern.groups == 2:
                text = pattern.sub(r'\1"***REDACTED***"', text)
            else:
                text = pattern.sub("***REDACTED***", text)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: self._redact(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    self._redact(a) if isinstance(a, str) else a for a in record.args
                )
        extra = getattr(record, "extra_data", None)
        if isinstance(extra, dict):
            record.extra_data = self._redact_dict(extra)
        return True

    def _redact_dict(self, data: dict[str, Any]) -> dict[str, Any]:
        sanitized: dict[str, Any] = {}
        sensitive_keys = {"api_key", "api-key", "api_secret", "signature", "secret", "token", "password"}
        for key, value in data.items():
            if str(key).lower() in sensitive_keys:
                sanitized[key] = "***REDACTED***"
            elif isinstance(value, dict):
                sanitized[key] = self._redact_dict(value)
            elif isinstance(value, str):
                sanitized[key] = self._redact(value)
            else:
                sanitized[key] = value
        return sanitized


class JsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra = getattr(record, "extra_data", None)
        if isinstance(extra, dict) and extra:
            payload["data"] = extra
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


def setup_logging(
    log_dir: str | Path = "logs",
    level: str = "INFO",
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 5,
    explicit_secrets: Iterable[str] | None = None,
) -> logging.Logger:
    """Configure root logger with console + rotating JSON file handlers."""
    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger("delta_autopilot")
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.handlers.clear()
    root.propagate = False

    redactor = SecretRedactingFilter(explicit_secrets=explicit_secrets)
    formatter = JsonFormatter()

    file_handler = RotatingFileHandler(
        log_path / "autopilot.jsonl",
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.addFilter(redactor)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redactor)

    root.addHandler(file_handler)
    root.addHandler(stream_handler)
    return root
