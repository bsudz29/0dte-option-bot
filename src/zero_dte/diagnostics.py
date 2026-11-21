"""Bounded summaries of option contract selection, suitable for the journal and dashboard."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class EvaluationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ContractThresholds(EvaluationModel):
    max_premium: float
    max_spread_absolute: float
    max_spread_pct: float
    max_strike_distance_pct: float
    quote_max_age_seconds: int
    estimated_fee_per_side: float
    initial_stop_pct: float
    exit_buffer_cents: float
    available_cash: float
    remaining_loss_budget: float


class ContractSample(EvaluationModel):
    symbol: str
    strike: float
    bid: float | None = None
    ask: float | None = None
    bid_size: int | None = None
    ask_size: int | None = None
    quote_age_seconds: float | None = None
    premium: float | None = None
    spread_absolute: float | None = None
    spread_pct: float | None = None
    planned_loss: float | None = None
    rejection_reasons: list[str] = Field(default_factory=list)


class ContractEvaluationSummary(EvaluationModel):
    schema_version: Literal[1] = 1
    symbol: str
    direction: str
    evaluated_at: datetime
    spot: float
    config_version: int
    thresholds: ContractThresholds
    universe_count: int
    eligible_count: int
    fresh_executable_count: int = 0
    accepted_count: int = 0
    rejected_count: int = 0
    rejection_counts: dict[str, int] = Field(default_factory=dict)
    metadata_exclusion_counts: dict[str, int] = Field(default_factory=dict)
    selected_symbol: str | None = None
    cheapest_executable: ContractSample | None = None
    tightest_spread_within_budget: ContractSample | None = None
    examples: list[ContractSample] = Field(default_factory=list, max_length=3)

    def message(self) -> str:
        if not self.universe_count:
            return f"No {self.symbol} contracts returned for evaluation."
        if not self.eligible_count:
            return f"None of the {self.universe_count} scanned contracts met the {self.symbol} contract filters."
        noun = "contract" if self.eligible_count == 1 else "contracts"
        if self.selected_symbol is not None:
            return (f"Selected {self.selected_symbol}. {self.accepted_count} of {self.eligible_count} "
                    f"eligible {noun} passed the selection checks.")
        if not self.rejection_counts:
            return "No contract qualified."
        reason = max(self.rejection_counts, key=lambda key: (self.rejection_counts[key], key))
        descriptions = {
            "missing_quote": "had no quote", "stale_quote": "had stale quotes",
            "future_quote": "had future-dated quotes", "crossed_quote": "had bids above their asks",
            "zero_bid": "had no positive bid", "zero_bid_size": "had no bid size",
            "zero_ask_size": "had no ask size", "spread_absolute": "exceeded the absolute spread limit",
            "spread_pct": "exceeded the relative spread limit",
            "premium_cap": f"exceeded the ${self.thresholds.max_premium:.2f} premium cap",
            "cash_exhausted": "exceeded available cash including fees",
            "loss_budget": "exceeded the remaining modeled loss budget",
        }
        return (f"No contract qualified. {self.rejection_counts[reason]} of {self.eligible_count} eligible "
                f"{noun} {descriptions[reason]}.")
