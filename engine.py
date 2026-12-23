"""Persistent paper portfolio and market-price strategy."""
import logging
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from statistics import mean, pstdev
from time import time

import learner
from market import ACTIVE, SERIES, spread, timestamp

UNIT = 10_000  # integer centicents per dollar
START = 1_000 * UNIT
RISK = 0.02
DAILY_STOP = 0.03
DRAWDOWN_STOP = 0.08
MAX_POSITIONS = 3
MAX_BOOK_AGE = 30
SCHEMA = """
CREATE TABLE IF NOT EXISTS account (
    id INTEGER PRIMARY KEY CHECK(id=1), cash INTEGER NOT NULL,
    peak INTEGER NOT NULL, day TEXT NOT NULL, day_open INTEGER NOT NULL,
    halted INTEGER NOT NULL DEFAULT 0, day_halt INTEGER NOT NULL DEFAULT 0,
    started INTEGER NOT NULL, heartbeat INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS positions (
    asset TEXT PRIMARY KEY, ticker TEXT UNIQUE NOT NULL, side TEXT NOT NULL,
    qty INTEGER NOT NULL, basis INTEGER NOT NULL, entry REAL NOT NULL,
    high REAL NOT NULL, mark INTEGER NOT NULL, mark_at INTEGER NOT NULL,
    target_left INTEGER NOT NULL, realized INTEGER NOT NULL DEFAULT 0,
    opened INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, asset TEXT NOT NULL,
    ticker TEXT NOT NULL, side TEXT NOT NULL, action TEXT NOT NULL,
    qty INTEGER NOT NULL, price REAL NOT NULL, fee INTEGER NOT NULL,
    pnl INTEGER, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS closed (
    id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, asset TEXT NOT NULL, pnl INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshots (
    ts INTEGER PRIMARY KEY, cash INTEGER NOT NULL, equity INTEGER NOT NULL, stale INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS watch (
    asset TEXT PRIMARY KEY, ticker TEXT, status TEXT NOT NULL, seen INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS trades_time ON trades(ts);
CREATE INDEX IF NOT EXISTS trades_market ON trades(ticker,action);
CREATE INDEX IF NOT EXISTS closed_time ON closed(ts);
"""


def money(value):
    return int((value * UNIT).to_integral_value())


def fee(quantity, value, multiplier):
    if not quantity:
        return 0
    average = value / quantity
    raw = Decimal(".07") * multiplier * quantity * average * (1 - average)
    return int((raw * UNIT).to_integral_value(rounding=ROUND_CEILING))


def signal(prices):
    """Switch between momentum and mean reversion using recent quote behavior."""
    if len(prices) < 8:
        return None
    recent = prices[-8:]
    change = recent[-1] - recent[0]
    path = sum(abs(end - start) for start, end in zip(recent, recent[1:]))
    if path == 0:
        return None
    efficiency = abs(change) / path
    if efficiency >= .60:
        if abs(change) >= .055:
            return ("yes" if change > 0 else "no"), "Momentum"
        return None
    reference = recent[:-2]
    deviation = recent[-2] - mean(reference)
    rebound = recent[-1] - recent[-2]
    if abs(deviation) >= max(.06, 1.8 * pstdev(reference)) and abs(rebound) >= .015:
        if deviation * rebound < 0:
            return ("yes" if deviation < 0 else "no"), "Mean reversion"
    return None


class Store:
    def __init__(self, path):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA + learner.SCHEMA)
            now = int(time())
            day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
            db.execute("INSERT OR IGNORE INTO account(id,cash,peak,day,day_open,started)"
                       " VALUES(1,?,?,?,?,?)", (START, START, day, START, now))

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def transaction(self):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def equity(db):
        return db.execute("SELECT cash+(SELECT COALESCE(SUM(mark),0) FROM positions)"
                          " AS equity FROM account").fetchone()["equity"]


class Trader:
    def __init__(self, store, feed, *, entry_rule=signal, learning=True, assets=SERIES):
        self.store = store
        self.feed = feed
        self.entry_rule = entry_rule
        self.learning = learning
        self.assets = tuple(assets)
        self.history = {}

    def open_markets(self):
        with closing(self.store.connect()) as db:
            return {row["asset"]: row["ticker"] for row in db.execute("SELECT * FROM positions")}

    def record_cycle(self, observations, now):
        with self.store.transaction() as db:
            self.apply(db, observations, now)

    def tick(self):
        observations = self.feed.collect(self.open_markets())
        self.record_cycle(observations, int(time()))

    def apply(self, db, observations, now):
        positions = {row["asset"]: row for row in db.execute("SELECT * FROM positions")}
        candidates = []
        for asset in self.assets:
            if asset not in observations:
                continue
            rows, errors = observations[asset]
            position = positions.get(asset)
            ticker = position["ticker"] if position else None
            status = "Feed unavailable" if errors else "No eligible market"
            for error in errors:
                logging.warning("%s feed: %s", asset, error)
            for index, (item, book, multiplier) in enumerate(rows):
                result = self.observe(db, asset, item, book, multiplier, position, candidates, now)
                if index == 0 or result == "Signal ready" and status != "Signal ready":
                    ticker, status = item["ticker"], result
            if len(rows) > 1:
                status = f"{status} · {len(rows)} contracts"
            db.execute("INSERT INTO watch VALUES(?,?,?,?) ON CONFLICT(asset) DO UPDATE SET"
                       " ticker=excluded.ticker,status=excluded.status,seen=excluded.seen",
                       (asset, ticker, status, now))
        self.history = {ticker: history for ticker, history in self.history.items()
                        if now - history[0] <= 120}
        blocked, stale = self.risk(db, now)
        if candidates and not blocked and not stale:
            model = learner.load(db) if self.learning else None
            for candidate in candidates:
                self.enter(db, *candidate, self.store.equity(db), now, model)
            self.risk(db, now)
        cash = db.execute("SELECT cash FROM account").fetchone()["cash"]
        db.execute("UPDATE account SET heartbeat=?", (now,))
        db.execute("INSERT OR REPLACE INTO snapshots VALUES(?,?,?,?)",
                   (now // 300 * 300, cash, self.store.equity(db), stale))
        db.execute("DELETE FROM snapshots WHERE ts < ?", (now - 91 * 86400,))

    def observe(self, db, asset, item, book, multiplier, position, candidates, now):
        ticker = item["ticker"]
        close = timestamp(item["close_time"])
        result = item.get("result")
        if position and position["ticker"] == ticker:
            if result in {"yes", "no"} and item["status"] in {"finalized", "settled"}:
                payout = position["qty"] * UNIT if position["side"] == result else 0
                self.exit(db, position, position["qty"], payout, 0, "Settlement", now)
                return "Settled"
            if result:
                return "Awaiting final result" if result in {"yes", "no"} else "Manual settlement review"
        if book is None or close <= now or item["status"] not in ACTIVE:
            self.history.pop(ticker, None)
            return "Awaiting settlement" if position else "Market closed"
        if not 0 <= now - int(book.received) <= MAX_BOOK_AGE:
            return "Quote delayed"
        if position:
            self.manage(db, position, book, multiplier, close, now)
            return "Monitoring position" if book.bids(position["side"]) else "No exit liquidity"
        if not book.yes or not book.no or not 0 < spread(book) <= Decimal(".08"):
            self.history.pop(ticker, None)
            return "Spread or liquidity filter"
        midpoint = float((book.yes[0][0] + 1 - book.no[0][0]) / 2)
        last_quote, prices = self.history.get(ticker, (0, []))
        if now - last_quote > 120:
            prices = []
        prices = (prices + [midpoint])[-12:]
        self.history[ticker] = now, prices
        setup = self.entry_rule(prices)
        if setup and close - now >= 180:
            candidates.append((asset, ticker, book, multiplier, *setup))
        return "Signal ready" if setup else "Watching" if len(prices) >= 8 else "Gathering quotes"

    def risk(self, db, now):
        account = db.execute("SELECT * FROM account").fetchone()
        equity = self.store.equity(db)
        stale = db.execute("SELECT COUNT(*) FROM positions WHERE mark_at < ?",
                           (now - 90,)).fetchone()[0]
        day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        peak, day_open = account["peak"], account["day_open"]
        halted, day_halt = account["halted"], account["day_halt"]
        if not stale:
            peak = max(peak, equity)
            if day != account["day"]:
                previous = db.execute("SELECT equity FROM snapshots WHERE stale=0"
                                      " ORDER BY ts DESC LIMIT 1").fetchone()
                day_open = previous["equity"] if previous else START
                day_halt = 0
            day_halt = day_halt or equity <= day_open * (1 - DAILY_STOP)
            halted = halted or equity <= peak * (1 - DRAWDOWN_STOP)
            db.execute("UPDATE account SET peak=?,day=?,day_open=?,halted=?,day_halt=?",
                       (peak, day, day_open, int(halted), int(day_halt)))
        return halted or day_halt, stale

    def enter(self, db, asset, ticker, book, multiplier, side, reason, equity, now, model=None):
        cash = db.execute("SELECT cash FROM account").fetchone()["cash"]
        if db.execute("SELECT 1 FROM positions WHERE asset=?", (asset,)).fetchone():
            return
        if db.execute("SELECT COUNT(*) FROM positions").fetchone()[0] >= MAX_POSITIONS:
            return
        if db.execute("SELECT 1 FROM trades WHERE ticker=? AND action='Buy'", (ticker,)).fetchone():
            return
        setup = learner.setup_key(asset, ticker, side, reason, float(spread(book)))
        reduced = model is not None and learner.reduced_size(db, model, setup)
        budget = min(int(equity * RISK * (.5 if reduced else 1)), cash)
        asks = book.asks(side)
        if not asks or not Decimal(".12") <= asks[0][0] <= Decimal(".80"):
            return
        quantity = min(100, asks[0][1], budget // money(asks[0][0] + Decimal(".01")))
        while quantity >= 2:
            filled, value = book.fill(side, "buy", quantity)
            cost_fee = fee(filled, value, multiplier)
            cost = money(value) + cost_fee
            if filled == quantity and cost <= budget:
                price = float(value / filled)
                mark_qty, mark_value = book.fill(side, "sell", filled)
                mark = money(mark_value) - fee(mark_qty, mark_value, multiplier)
                db.execute("UPDATE account SET cash=cash-?", (cost,))
                db.execute("INSERT INTO positions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                           (asset, ticker, side, filled, cost, price, price, mark, now,
                            filled // 2, 0, now))
                if self.learning:
                    db.execute(
                        "INSERT INTO learning_trades(ticker,setup,opened,basis,reduced) VALUES(?,?,?,?,?)",
                        (ticker, setup, now, cost, int(reduced)))
                self.trade(db, now, asset, ticker, side, "Buy", filled, price, cost_fee, None,
                           reason + (" · Reduced by model" if reduced else ""))
                return
            quantity -= 1

    def manage(self, db, position, book, multiplier, close, now):
        side, quantity = position["side"], position["qty"]
        bid = book.bids(side)
        if not bid:
            db.execute("UPDATE positions SET mark=0,mark_at=? WHERE asset=?",
                       (now, position["asset"]))
            return
        best = float(bid[0][0])
        high = max(position["high"], best)
        entry = position["entry"]
        mark_qty, mark_value = book.fill(side, "sell", quantity)
        mark = money(mark_value) - fee(mark_qty, mark_value, multiplier)
        db.execute("UPDATE positions SET high=?,mark=?,mark_at=? WHERE asset=?",
                   (high, mark, now, position["asset"]))
        target = position["target_left"]
        if best <= entry - .10:
            reason = "Stop"
        elif high >= entry + .08 and best <= high - .06:
            reason = "Trailing exit"
        elif close - now <= 60:
            reason = "Expiry exit"
        elif target and best >= entry + .11:
            reason, quantity = "Partial profit", target
        else:
            return
        filled, value = book.fill(side, "sell", quantity)
        if filled:
            self.exit(db, position, filled, money(value), fee(filled, value, multiplier), reason, now)
            # Mark only remaining liquidity after the simulated exit.
            rest_qty, rest_value = book.fill(side, "sell", position["qty"])
            remaining_value = rest_value - value
            net = money(remaining_value) - fee(rest_qty - filled, remaining_value, multiplier)
            db.execute("UPDATE positions SET mark=? WHERE asset=?", (net, position["asset"]))

    def exit(self, db, position, filled, gross, fees, reason, now):
        quantity = position["qty"]
        remaining = quantity - filled
        cost = position["basis"] * filled // quantity
        pnl = gross - fees - cost
        realized = position["realized"] + pnl
        db.execute("UPDATE account SET cash=cash+?", (gross - fees,))
        asset = position["asset"]
        self.trade(db, now, asset, position["ticker"], position["side"],
                   "Settle" if reason == "Settlement" else "Sell",
                   filled, gross / (UNIT * filled), fees, pnl, reason)
        if remaining:
            target_left = min(remaining, position["target_left"])
            if reason == "Partial profit":
                target_left = max(0, position["target_left"] - filled)
            db.execute("UPDATE positions SET qty=?,basis=basis-?,realized=?,target_left=?"
                       " WHERE asset=?", (remaining, cost, realized, target_left, asset))
        else:
            db.execute("DELETE FROM positions WHERE asset=?", (asset,))
            db.execute("INSERT INTO closed(ts,asset,pnl) VALUES(?,?,?)", (now, asset, realized))
            db.execute("UPDATE learning_trades SET closed=?,pnl=? WHERE ticker=?",
                       (now, realized, position["ticker"]))

    @staticmethod
    def trade(db, now, asset, ticker, side, action, qty, price, fees, pnl, reason):
        db.execute("INSERT INTO trades(ts,asset,ticker,side,action,qty,price,fee,pnl,reason)"
                   " VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (now, asset, ticker, side, action, qty, price, fees, pnl, reason))
