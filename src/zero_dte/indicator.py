# SPDX-License-Identifier: MPL-2.0
# Calculation port of Bias Dashboard (Mark), by sylvarocks.
# https://www.tradingview.com/script/bQVXgA2S-Bias-Dashboard-Mark/
# Source supplied by the user. This file remains available under MPL-2.0.
"""Incremental Pine-compatible LIVE calculations; never use unconfirmed future pivots."""

from __future__ import annotations

import math
from collections import deque
from datetime import timedelta
from zoneinfo import ZoneInfo

from .models import Bar, Bias, Settings

ET = ZoneInfo("America/New_York")


class BiasIndicator:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.bars: deque[Bar] = deque(maxlen=201)
        self.vwaps: deque[float] = deque(maxlen=11)
        self.ema: dict[int, float] = {}
        self.tr_seed: list[float] = []
        self.atr: float | None = None
        self.pv = 0.0
        self.vol = 0.0
        self.session: str | None = None
        self.highs: list[float] = []
        self.lows: list[float] = []
        self.seen = 0
        self.session_vwap_samples = 0

    def dump(self) -> dict:
        return {
            "bars": [b.model_dump(mode="json") for b in self.bars],
            "vwaps": list(self.vwaps), "ema": self.ema, "tr_seed": self.tr_seed,
            "atr": self.atr, "pv": self.pv, "vol": self.vol, "session": self.session,
            "highs": self.highs, "lows": self.lows, "seen": self.seen,
            "session_vwap_samples": self.session_vwap_samples,
        }

    @classmethod
    def restore(cls, settings: Settings, data: dict) -> BiasIndicator:
        result = cls(settings)
        result.bars.extend(Bar.model_validate(b) for b in data.get("bars", []))
        result.vwaps.extend(data.get("vwaps", []))
        result.ema = {int(k): v for k, v in data.get("ema", {}).items()}
        for key in ("tr_seed", "atr", "pv", "vol", "session", "highs", "lows", "seen", "session_vwap_samples"):
            if key in data:
                setattr(result, key, data[key])
        return result

    def update(self, bar: Bar) -> Bias:
        if bar.interpolated:
            raise ValueError("Interpolated bars cannot drive the indicator")
        if self.bars and bar.timestamp <= self.bars[-1].timestamp:
            raise ValueError("Bars must be strictly increasing")
        previous_close = self.bars[-1].close if self.bars else None
        tr = bar.high - bar.low
        if previous_close is not None:
            tr = max(tr, abs(bar.high - previous_close), abs(bar.low - previous_close))
        if self.atr is None:
            self.tr_seed.append(tr)
            if len(self.tr_seed) == 14:
                self.atr = sum(self.tr_seed) / 14
                self.tr_seed.clear()
        else:
            self.atr = (self.atr * 13 + tr) / 14
        for period in (9, 20, 50):
            old = self.ema.get(period, bar.close)
            self.ema[period] = old + 2 / (period + 1) * (bar.close - old)

        # Extended-hours equity sessions start at 04:00 ET. Rolling indicators do not reset.
        local = bar.timestamp.astimezone(ET)
        boundary = 4 if self.settings.extended_hours else 9.5
        session = (local - timedelta(hours=boundary)).date().isoformat()
        if session != self.session:
            self.session, self.pv, self.vol = session, 0, 0
            self.session_vwap_samples = 0
        self.pv += (bar.high + bar.low + bar.close) / 3 * bar.volume
        self.vol += bar.volume
        vwap = self.pv / self.vol if self.vol else None
        if vwap is not None:
            self.vwaps.append(vwap)
            self.session_vwap_samples += 1
        self.bars.append(bar)
        self.seen += 1
        bars = list(self.bars)
        if len(bars) >= 11:
            window = bars[-11:]
            center = window[5]
            # Pine chooses the rightmost extreme on a plateau.
            if all(center.high >= b.high for b in window[:5]) and all(
                center.high > b.high for b in window[6:]
            ):
                self.highs = (self.highs + [center.high])[-2:]
            if all(center.low <= b.low for b in window[:5]) and all(
                center.low < b.low for b in window[6:]
            ):
                self.lows = (self.lows + [center.low])[-2:]
        return self.current_bias()

    def current_bias(self) -> Bias:
        """Read the latest completed-bar calculation without advancing indicator state."""
        if not self.bars:
            return Bias()
        bars = list(self.bars)
        bar = bars[-1]
        vwap = self.pv / self.vol if self.vol else None
        slope = None
        if vwap is not None:
            if len(self.vwaps) >= 11:
                slope = vwap - self.vwaps[-11]
            elif len(self.vwaps) >= 6:
                slope = vwap - self.vwaps[-6]
        long = short = False
        if len(self.highs) == len(self.lows) == 2:
            long = self.highs[1] > self.highs[0] and self.lows[1] > self.lows[0]
            short = self.highs[1] < self.highs[0] and self.lows[1] < self.lows[0]

        n = self.settings.lookback
        ratio = 0.0
        span = None
        if len(bars) >= n:
            closes = [b.close for b in bars[-n:]]
            mean_x = (n - 1) / 2
            # ta.linreg(close, n, 0) - ta.linreg(close, n, n-1): whole fitted span.
            slope_lr = sum((i - mean_x) * c for i, c in enumerate(closes)) / sum(
                (i - mean_x) ** 2 for i in range(n)
            )
            span = slope_lr * (n - 1)
            ratio = abs(span) / self.atr if self.atr else 0
        trend = 2 if ratio >= 0.4 and (long or short) else (
            1 if 0.15 <= ratio < 0.4 and (long or short) else 0
        )
        recent = bars[-self.settings.momentum_bars:]
        body = sum(abs(b.close - b.open) / (b.high - b.low) if b.high > b.low else 0
                   for b in recent) / self.settings.momentum_bars
        average_volume = sum(b.volume for b in bars[-20:]) / 20 if len(bars) >= 20 else 0
        vol_ratio = bar.volume / average_volume if average_volume > 0 else 1
        level = 2 if body >= 0.55 and vol_ratio >= 1.1 else (
            1 if body >= 0.4 and vol_ratio >= 0.85 else 0
        )
        threshold = math.floor(self.settings.momentum_bars * 0.6 + 0.5)
        bull = level if sum(b.close > b.open for b in recent) >= threshold else 0
        bear = level if sum(b.close < b.open for b in recent) >= threshold else 0
        e9, e20, e50 = (self.ema[p] for p in (9, 20, 50))
        ema_vote = 1 if e9 > e20 > e50 else -1 if e9 < e20 < e50 else 0
        vw_long = vw_short = 0
        label = "At VWAP"
        if vwap is not None:
            rising, falling = slope is not None and slope > 0, slope is not None and slope < 0
            vw_long = 1 if bar.close > vwap and rising else (
                -1 if bar.close < vwap or falling else 0
            )
            vw_short = 1 if bar.close < vwap and falling else (
                -1 if bar.close > vwap or rising else 0
            )
            if bar.close != vwap and slope is not None and slope != 0:
                label = ("Above" if bar.close > vwap else "Below") + " · " + (
                    "Rising" if slope > 0 else "Falling"
                )
        base_long = trend + bull if long else 0
        base_short = trend + bear if short else 0
        final_long = max(0, min(4, base_long + max(-1, min(1, vw_long + ema_vote))))
        final_short = max(0, min(4, base_short + max(-1, min(1, vw_short - ema_vote))))
        direction = "long" if final_long > final_short and final_long > 0 else (
            "short" if final_short > final_long and final_short > 0 else "flat"
        )
        return Bias(
            session_vwap_samples=self.session_vwap_samples,
            direction=direction, conviction=max(final_long, final_short) if direction != "flat" else 0,
            trend_level=trend, momentum_long=bull, momentum_short=bear,
            vwap=vwap, vwap_slope=slope, ema9=e9, ema20=e20, ema50=e50,
            strength_ratio=ratio, regression_span=span,
            structure_direction="long" if long else "short" if short else "flat",
            last_pivot_high=self.highs[-1] if self.highs else None,
            last_pivot_low=self.lows[-1] if self.lows else None,
            ema_stack="Bull 9>20>50" if ema_vote == 1 else (
                "Bear 9<20<50" if ema_vote == -1 else "Mixed"
            ), vwap_label=label,
            momentum_label="Strong Long" if bull == 2 else "Moderate Long" if bull == 1 else (
                "Strong Short" if bear == 2 else "Moderate Short" if bear == 1 else "Weak / Mixed"
            ), ready=self.seen >= max(n, 50) and self.atr is not None and vwap is not None,
        )
