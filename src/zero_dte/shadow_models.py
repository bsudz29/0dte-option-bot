from __future__ import annotations

import hashlib
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, ConfigDict, Field, field_validator

from .models import Model, Settings, Symbol
from .rules import session_close
from .timing import RANKING_WINDOW_SECONDS


class FrozenSettings(Settings):
    model_config = ConfigDict(frozen=True)
    enabled_symbols: tuple[Symbol, ...] = Field(default=("SPY",), min_length=1, max_length=3)


class _FrozenPayload(dict):
    """Read-only JSON object, including nested arrays and objects, with normal JSON serialization."""

    def _readonly(self, *_args, **_kwargs):
        raise TypeError("Shadow observation payload is immutable")

    __setitem__ = __delitem__ = clear = pop = popitem = __ior__ = _readonly

    def setdefault(self, key, default=None):
        self._readonly()

    def update(self, *args, **kwargs):
        self._readonly()

    def __deepcopy__(self, _memo):
        return self


def _freeze(value):
    if isinstance(value, dict):
        return _FrozenPayload({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def implementation_hash() -> str:
    root = Path(__file__).parent
    digest = hashlib.sha256()
    names = {"engine.py", "indicator.py", "rules.py", "models.py", "broker.py", "backtest.py",
             "timing.py", "market.py", "feed_recovery.py", "shadow.py", "shadow_models.py", "shadow_runtime.py", "shadow_live.py", "shadow_capture.py"}
    for name in sorted(names):
        digest.update(name.encode())
        digest.update((root / name).read_bytes())
    return digest.hexdigest()


class ShadowProtocol(Model):
    model_config = ConfigDict(frozen=True)
    schema_version: Literal[1] = 1
    id: str = Field(min_length=1, max_length=100)
    created_at: AwareDatetime
    baseline: FrozenSettings
    starting_equity: float = Field(gt=0)
    session_dates: tuple[str, ...] = Field(min_length=20, max_length=20)
    latency_ms: Literal[250] = 250
    slippage: Literal[0] = 0
    ranking_window_seconds: float = Field(default=RANKING_WINDOW_SECONDS, strict=True)

    @field_validator("ranking_window_seconds")
    @classmethod
    def ranking_window(cls, value: float) -> float:
        if value not in (.75, 10.0):
            raise ValueError("Unsupported ranking window")
        return value
    implementation_hash: str = Field(default_factory=implementation_hash, pattern=r"^[a-f0-9]{64}$")

    @field_validator("baseline", mode="before")
    @classmethod
    def snapshot_settings(cls, value):
        return value.model_dump(mode="json") if isinstance(value, Settings) else value

    @field_validator("baseline")
    @classmethod
    def frozen_comparison(cls, settings: FrozenSettings) -> FrozenSettings:
        if (settings.trailing_distance_pct != 5 or settings.max_premium != 60
                or settings.daily_loss_limit != 20 or settings.initial_stop_pct != 15
                or settings.break_even_activation_pct is not None):
            raise ValueError("Expected the registered five-percent baseline and risk limits")
        return settings

    @field_validator("session_dates")
    @classmethod
    def scheduled_sessions(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        dates = [date.fromisoformat(value) for value in values]
        if sorted(set(dates)) != dates or any(session_close(day) is None for day in dates):
            raise ValueError("Provide 20 ordered, distinct exchange sessions")
        return tuple(day.isoformat() for day in dates)


class ShadowPacket(Model):
    model_config = ConfigDict(frozen=True)
    schema_version: Literal[1] = 1
    run_id: str
    sequence: int = Field(ge=1)
    observed_at: AwareDatetime
    elapsed: float = Field(ge=0)
    kind: Literal["bars", "contracts", "quotes", "tick", "gap", "control"]
    payload: dict = Field(default_factory=dict)

    @field_validator("payload")
    @classmethod
    def immutable_payload(cls, value):
        return _freeze(value)
