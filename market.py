"""Read-only Kalshi prediction market data."""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from threading import Lock
from time import monotonic, sleep, time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

SERIES = {
    asset: (f"KX{asset}15M", f"KX{asset}D")
    for asset in ("BTC", "ETH", "SOL", "XRP", "DOGE")
}
SERIES["AVAX"] = ("KXAVAXD",)
INDEX_SERIES = {
    "SPX": ("KXINX15M", "KXINXU", "KXINXAB"),
    "NDX": ("KXNDQ15M", "NASDAQ100I"),
}
ASSET_SERIES = SERIES | INDEX_SERIES
MAX_WATCH = 3
BASE = "https://external-api.kalshi.com/trade-api/v2"
ONE = Decimal(1)
SLIPPAGE = Decimal(".01")
ACTIVE = {"active", "open"}
TICKER = re.compile(r"[A-Z0-9_.-]{1,140}")


@dataclass(frozen=True)
class Book:
    # Each side is a tuple of (dollar bid, available whole contracts).
    yes: tuple
    no: tuple
    received: float

    def bids(self, side):
        return self.yes if side == "yes" else self.no

    def asks(self, side):
        return tuple((ONE - price, size) for price, size in
                     self.bids("no" if side == "yes" else "yes"))

    def fill(self, side, action, quantity):
        levels = self.asks(side) if action == "buy" else self.bids(side)
        count = 0
        value = Decimal(0)
        for price, size in levels:
            price = price + SLIPPAGE if action == "buy" else price - SLIPPAGE
            if not 0 < price < 1:
                break
            taken = min(size, quantity - count)
            value += taken * price
            count += taken
            if count == quantity:
                break
        return count, value


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


class Kalshi:
    def __init__(self):
        self.rate_lock = Lock()
        self.next_request = 0.0
        self.backoff_until = 0.0
        self.fees = {}
        self.discovery = {}

    def get(self, endpoint, **query):
        url = BASE + endpoint
        if query:
            url += "?" + urlencode(query)
        request = Request(url, headers={"User-Agent": "ONYX-PaperTrader/1.0"}, method="GET")
        with self.rate_lock:
            if monotonic() < self.backoff_until:
                raise RuntimeError("Kalshi request cooldown")
            sleep(max(0, self.next_request - monotonic()))
            self.next_request = monotonic() + 0.8
        try:
            with urlopen(request, timeout=7) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code == 429:
                try:
                    delay = max(30, min(300, int(exc.headers.get("Retry-After", "30"))))
                except ValueError:
                    delay = 30
                with self.rate_lock:
                    self.backoff_until = monotonic() + delay
            raise

    def market(self, ticker):
        if not TICKER.fullmatch(ticker):
            raise ValueError("Invalid market ticker")
        return self.get("/markets/" + ticker)["market"]

    def book(self, ticker):
        if not TICKER.fullmatch(ticker):
            raise ValueError("Invalid market ticker")
        data = self.get("/markets/" + ticker + "/orderbook", depth=10)["orderbook_fp"]

        def bids(side):
            levels = [(Decimal(price), int(Decimal(size)))
                      for price, size in data.get(side + "_dollars") or []]
            return tuple(sorted(((price, size) for price, size in levels
                                 if 0 < price < 1 and size > 0), reverse=True))

        return Book(bids("yes"), bids("no"), time())

    def fee_multiplier(self, series):
        item = self.get("/series/" + series)["series"]
        if item["fee_type"] not in {"quadratic", "quadratic_with_maker_fees"}:
            raise ValueError("Unsupported fee schedule")
        multiplier = Decimal(str(item["fee_multiplier"]))
        if not multiplier.is_finite() or multiplier < 0:
            raise ValueError("Invalid fee multiplier")
        return multiplier

    def discover(self, series, now):
        candidates = []
        cursor = None
        for _ in range(4):
            params = dict(series_ticker=series, status="open", limit=200,
                          min_close_ts=int(now + 180), max_close_ts=int(now + 36 * 3600))
            if cursor:
                params["cursor"] = cursor
            response = self.get("/markets", **params)
            for item in response["markets"]:
                if item["status"] not in ACTIVE or item.get("market_type") != "binary":
                    continue
                close = timestamp(item["close_time"])
                if now + 180 <= close <= now + 36 * 3600:
                    bid = Decimal(item.get("yes_bid_dollars") or "0")
                    ask = Decimal(item.get("yes_ask_dollars") or "0")
                    if Decimal(".10") <= bid < ask <= Decimal(".90") and ask - bid <= Decimal(".08"):
                        candidates.append((close, ask - bid, abs((ask + bid) / 2 - Decimal(".5")),
                                           item["ticker"], item))
            cursor = response.get("cursor")
            if not cursor:
                break
        # Start with the nearest expiry and favor tighter, more central strikes.
        return [item[-1] for item in sorted(candidates, key=lambda row: row[:4])[:4]]

    def cached_fee(self, series, now):
        expiry, multiplier = self.fees.get(series, (0, None))
        if now >= expiry:
            multiplier = self.fee_multiplier(series)
            self.fees[series] = now + 3600, multiplier
        return multiplier

    def watchlist(self, series, now):
        expiry, markets = self.discovery.get(series, (0, []))
        if now >= expiry:
            markets = self.discover(series, now)
            self.discovery[series] = now + (45 if markets else 75), markets
        return [item for item in markets if timestamp(item["close_time"]) - now >= 180]

    def observe(self, asset, opened, now, *, max_watch=MAX_WATCH):
        if opened:
            item = self.market(opened)
            if item.get("result") or item["status"] not in ACTIVE or timestamp(item["close_time"]) <= time():
                return [(item, None, Decimal(0))], []
            series = opened.split("-", 1)[0]
            return [(item, self.book(opened), self.cached_fee(series, now))], []

        observations, errors = [], []
        for series in ASSET_SERIES[asset]:
            try:
                items = self.watchlist(series, now)
                if not items:
                    continue
                multiplier = self.cached_fee(series, now)
            except (OSError, ValueError, KeyError, RuntimeError) as exc:
                errors.append(exc)
                continue
            for item in items[:max_watch - len(observations)]:
                try:
                    observations.append((item, self.book(item["ticker"]), multiplier))
                except (OSError, ValueError, KeyError, RuntimeError) as exc:
                    errors.append(exc)
                    break
            if len(observations) >= max_watch:
                break
        return observations, errors

    def collect(self, opened):
        now = time()
        with ThreadPoolExecutor(max_workers=len(SERIES)) as pool:
            requests = {asset: pool.submit(self.observe, asset, opened.get(asset), now)
                        for asset in SERIES}
            results = {}
            for asset, request in requests.items():
                try:
                    results[asset] = request.result()
                except Exception as exc:
                    results[asset] = [], [exc]
        return results


def spread(book):
    return ONE - book.yes[0][0] - book.no[0][0]
