"""Shared runtime state container for FastAPI, Telegram, and bot runner."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from delta_autopilot.config.schema import AppConfig
from delta_autopilot.data.db import Database
from delta_autopilot.execution.order_manager import OrderManager
from delta_autopilot.risk.engine import RiskEngine


@dataclass
class BotRuntimeState:
    cfg: AppConfig
    db: Database
    risk_engine: RiskEngine
    order_manager: OrderManager | None = None
    running: bool = False
    last_scan_ts: int | None = None
    active_zones: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
