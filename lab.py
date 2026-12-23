"""Isolated forward paper experiments behind the main portfolio."""
import logging
from collections import deque
from pathlib import Path
from time import time

from engine import Store, Trader, signal

EXPERIMENTS = {
    "hybrid": ("Hybrid benchmark", None),
    "momentum": ("Momentum only", "Momentum"),
    "reversal": ("Mean reversion only", "Mean reversion"),
}
MAX_EXTRA_MARKS = 2


def entry_rule(regime):
    def evaluate(prices):
        candidate = signal(prices)
        if candidate and (regime is None or candidate[1] == regime):
            return candidate
        return None

    return evaluate


def lab_path(main_path, name):
    return Path(main_path).parent / "strategy-lab" / f"{name}.sqlite"


class StrategyLab:
    def __init__(self, primary):
        self.primary = primary
        self.feed = primary.feed
        self.experiments = [
            Trader(Store(lab_path(primary.store.path, name)), self.feed,
                   entry_rule=entry_rule(regime), learning=False)
            for name, (_, regime) in EXPERIMENTS.items()
        ]
        self.pending = deque()

    def tick(self):
        primary_open = self.primary.open_markets()
        shared = self.feed.collect(primary_open)
        self.primary.record_cycle(shared, int(time()))
        self.run_experiments(shared, primary_open)

    def run_experiments(self, shared, primary_open):
        positions = [trader.open_markets() for trader in self.experiments]
        observed = {row[0]["ticker"] for rows, _ in shared.values() for row in rows}
        missing = {(asset, ticker) for portfolio in positions for asset, ticker in portfolio.items()
                   if ticker not in observed}
        self.pending = deque(pair for pair in self.pending if pair in missing)
        queued = set(self.pending)
        self.pending.extend(sorted(missing - queued))
        extra = {}
        for _ in range(min(MAX_EXTRA_MARKS, len(self.pending))):
            asset, ticker = self.pending.popleft()
            try:
                rows, errors = self.feed.observe(asset, ticker, time())
                extra[ticker] = rows, errors
            except (OSError, ValueError, KeyError, RuntimeError) as exc:
                extra[ticker] = [], [exc]
                if getattr(exc, "code", None) == 429 or str(exc) == "Kalshi request cooldown":
                    break
        now = int(time())
        for trader, portfolio in zip(self.experiments, positions):
            data = {}
            for asset, (rows, errors) in shared.items():
                own = portfolio.get(asset)
                if own:
                    matches = [row for row in rows if row[0]["ticker"] == own]
                    data[asset] = (matches, errors) if matches else extra.get(own, ([], []))
                elif asset not in primary_open:
                    data[asset] = rows, errors
            try:
                trader.record_cycle(data, now)
            except Exception:
                logging.exception("Strategy experiment failed: %s", trader.store.path.stem)
