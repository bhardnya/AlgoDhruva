"""Multi-pair Supply & Demand scanner ranking top setups across configured symbols."""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from delta_autopilot.config.schema import AppConfig
from delta_autopilot.strategy.entry import TradeSignal, generate_signals_for_symbol
from delta_autopilot.strategy.zones import SupplyDemandZone


@dataclass
class ScanReport:
    signals: list[TradeSignal]
    zones_by_symbol: dict[str, list[SupplyDemandZone]]


def scan_universe(
    candles_4h: dict[str, pd.DataFrame],
    candles_1d: dict[str, pd.DataFrame],
    candles_ltf: dict[str, pd.DataFrame],
    funding_rates: dict[str, float],
    cfg: AppConfig,
) -> ScanReport:
    """Scan all configured symbols and return signals ranked by quality score & RR."""
    all_signals: list[TradeSignal] = []
    zones_by_symbol: dict[str, list[SupplyDemandZone]] = {}

    for symbol in cfg.trading.symbols:
        df_4h = candles_4h.get(symbol, pd.DataFrame())
        df_1d = candles_1d.get(symbol, pd.DataFrame())
        df_ltf = candles_ltf.get(symbol, pd.DataFrame())
        funding = funding_rates.get(symbol, 0.0)

        sigs, zones = generate_signals_for_symbol(
            symbol=symbol,
            df_4h_closed=df_4h,
            df_1d_closed=df_1d,
            df_ltf_closed=df_ltf,
            zone_cfg=cfg.zones,
            filter_cfg=cfg.filters,
            entry_cfg=cfg.entry_exit,
            funding_rate=funding,
        )
        zones_by_symbol[symbol] = zones
        all_signals.extend(sigs)

    # Rank setups by composite score * RR bonus + BOS confluence.
    all_signals.sort(
        key=lambda s: (
            s.zone_score + (5.0 if s.metadata.get("caused_bos") else 0.0),
            s.rr_ratio,
        ),
        reverse=True,
    )
    return ScanReport(signals=all_signals, zones_by_symbol=zones_by_symbol)
