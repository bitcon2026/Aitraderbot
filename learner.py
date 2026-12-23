"""Conservative outcome model for sizing simulated trades."""
from dataclasses import dataclass
from statistics import mean

MIN_TRAIN = 40
MIN_VALIDATION = 20
WINDOW = 240
SCHEMA = """
CREATE TABLE IF NOT EXISTS learning_trades (
    id INTEGER PRIMARY KEY, ticker TEXT NOT NULL UNIQUE, setup TEXT NOT NULL,
    opened INTEGER NOT NULL, basis INTEGER NOT NULL, reduced INTEGER NOT NULL,
    closed INTEGER, pnl INTEGER
);
CREATE INDEX IF NOT EXISTS learning_closed ON learning_trades(closed);
"""


@dataclass(frozen=True)
class Model:
    samples: int
    flagged: frozenset = frozenset()
    validation_count: int = 0
    improvement: float = 0.0

    @property
    def active(self):
        return bool(self.flagged)


def fit(rows):
    """Learn expected net returns by setup and check later full-size outcomes."""
    if len(rows) < MIN_TRAIN + MIN_VALIDATION:
        return Model(len(rows))
    holdout = rows[-MIN_VALIDATION:]
    # Outcomes that had not settled when the holdout began are unavailable to training.
    first_entry = holdout[0]["opened"]
    training = [row for row in rows[:-MIN_VALIDATION] if row["closed"] < first_entry]
    if len(training) < MIN_TRAIN:
        return Model(len(rows))
    by_setup = {}
    for row in training:
        by_setup.setdefault(row["setup"], []).append(row["pnl"] / row["basis"])
    prior = mean(row["pnl"] / row["basis"] for row in training)
    weak = frozenset(setup for setup, returns in by_setup.items()
                     if len(returns) >= 8 and
                     (sum(returns) + 8 * prior) / (len(returns) + 8) < min(-.025, prior - .01))
    if not weak:
        return Model(len(rows), validation_count=len(holdout))
    savings = [-.5 * row["pnl"] / row["basis"] if row["setup"] in weak else 0
               for row in holdout]
    half = len(savings) // 2
    lift = mean(savings)
    if (sum(row["setup"] in weak for row in holdout) < 5 or lift < .005
            or mean(savings[:half]) <= 0 or mean(savings[half:]) <= 0):
        return Model(len(rows), validation_count=len(holdout), improvement=lift)
    return Model(len(rows), weak, len(holdout), lift)


def load(db):
    rows = list(db.execute(
        "SELECT setup,opened,closed,basis,pnl FROM learning_trades "
        "WHERE reduced=0 AND closed IS NOT NULL ORDER BY opened DESC,id DESC LIMIT ?",
        (WINDOW,)))
    return fit(rows[::-1])


def setup_key(asset, ticker, side, reason, width):
    tenor = "15m" if ticker.startswith(f"KX{asset}15M-") else "directional"
    liquidity = "tight" if width <= .04 else "wide"
    return f"{tenor}/{reason}/{side}/{liquidity}"


def reduced_size(db, model, setup):
    if setup not in model.flagged:
        return False
    previous = db.execute(
        "SELECT reduced FROM learning_trades WHERE setup=? ORDER BY id DESC LIMIT 1",
        (setup,)).fetchone()
    # Alternate reduced and baseline-sized entries within flagged setups so
    # the model continues to see outcomes at the original position size.
    return previous is None or not previous["reduced"]
