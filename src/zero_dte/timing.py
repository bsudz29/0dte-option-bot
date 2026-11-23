"""Shared live/replay admission timing. Monetary risk settings are separate."""
BAR_POLL_INTERVAL_SECONDS = 10.0
RANKING_WINDOW_SECONDS = 10.0
MAX_SETUP_AGE_SECONDS = 30.0


def bar_poll_bucket(timestamp: float) -> int:
    return int(timestamp // BAR_POLL_INTERVAL_SECONDS)
