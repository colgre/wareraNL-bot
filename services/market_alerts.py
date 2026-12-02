"""Order-book anomaly detection for the item market (pure logic, no I/O).

Used by ``cogs/tasks/market_alerts.py``, which fetches the order books
(``tradingOrder.getTopOrders``) and sends the results as a DM.

Four kinds of anomaly are detected per item, all relative to a *reference
price*:

``cheap_ask``  sell orders listed well below the reference  → buy chance
``rich_bid``   buy orders posted well above the reference   → sell chance
``crash``      the best buy order has collapsed             → a dump is sweeping the book
``pump``       the best sell order has spiked               → someone is buying everything up

The reference price is the median of our own recent mid prices (robust against
a short dump, unlike the game's 24h average which a dump drags down for a
day); until enough samples exist it falls back to ``itemTrading.getPrices``.
"""

from __future__ import annotations

import statistics
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Deque, Optional

CHEAP_ASK = "cheap_ask"
RICH_BID = "rich_bid"
CRASH = "crash"
PUMP = "pump"


@dataclass(frozen=True)
class Order:
    user: str
    quantity: float
    price: float


@dataclass(frozen=True)
class AlertConfig:
    min_dev_pct: float = 10.0   # cheap_ask / rich_bid: minimum deviation from reference
    min_profit: float = 25.0    # cheap_ask / rich_bid: minimum total potential profit (coins)
    crash_pct: float = 25.0     # crash / pump: minimum deviation of the best order
    cooldown_min: float = 30.0  # don't repeat the same alert within this time...
    escalate_pct: float = 10.0  # ...unless the deviation grew by this many points
    max_per_cycle: int = 8      # cap on alerts per scan (most severe first)


@dataclass
class Alert:
    item: str
    kind: str
    reference: float
    best_price: float
    deviation_pct: float          # always positive: how far the best order is from reference
    profit: float = 0.0           # 0 for crash / pump
    orders: list[Order] = field(default_factory=list)

    @property
    def key(self) -> tuple[str, str]:
        return (self.item, self.kind)


class ReferenceTracker:
    """Rolling median of mid prices per item (in-memory)."""

    def __init__(self, window_s: float = 6 * 3600, min_samples: int = 30) -> None:
        self._window_s = window_s
        self._min_samples = min_samples
        self._samples: dict[str, Deque[tuple[float, float]]] = defaultdict(deque)

    def add(self, item: str, mid: float, now: float) -> None:
        if mid <= 0:
            return
        q = self._samples[item]
        q.append((now, mid))
        cutoff = now - self._window_s
        while q and q[0][0] < cutoff:
            q.popleft()

    def reference(self, item: str, fallback: Optional[float] = None) -> Optional[float]:
        q = self._samples.get(item)
        if q and len(q) >= self._min_samples:
            return statistics.median(p for _, p in q)
        return fallback if fallback and fallback > 0 else None


def parse_orders(raw: object) -> list[Order]:
    out: list[Order] = []
    if not isinstance(raw, list):
        return out
    for o in raw:
        if not isinstance(o, dict):
            continue
        try:
            price = float(o["price"])
            qty = float(o["quantity"])
        except (KeyError, TypeError, ValueError):
            continue
        if price <= 0 or qty <= 0:
            continue
        out.append(Order(user=str(o.get("user") or ""), quantity=qty, price=price))
    return out


def mid_price(bids: list[Order], asks: list[Order]) -> Optional[float]:
    """Mid of best bid / best ask; None unless both sides exist."""
    if not bids or not asks:
        return None
    return (max(o.price for o in bids) + min(o.price for o in asks)) / 2


def evaluate(
    item: str,
    reference: float,
    bids: list[Order],
    asks: list[Order],
    cfg: AlertConfig,
) -> list[Alert]:
    """Return the anomalies currently visible in one item's order book."""
    alerts: list[Alert] = []
    if reference <= 0:
        return alerts
    bids = sorted(bids, key=lambda o: -o.price)
    asks = sorted(asks, key=lambda o: o.price)
    dev = cfg.min_dev_pct / 100.0
    crash = cfg.crash_pct / 100.0

    cheap = [o for o in asks if o.price <= reference * (1 - dev)]
    if cheap:
        profit = sum(o.quantity * (reference - o.price) for o in cheap)
        if profit >= cfg.min_profit:
            alerts.append(Alert(
                item, CHEAP_ASK, reference, cheap[0].price,
                (reference - cheap[0].price) / reference * 100, profit, cheap[:5],
            ))

    rich = [o for o in bids if o.price >= reference * (1 + dev)]
    if rich:
        profit = sum(o.quantity * (o.price - reference) for o in rich)
        if profit >= cfg.min_profit:
            alerts.append(Alert(
                item, RICH_BID, reference, rich[0].price,
                (rich[0].price - reference) / reference * 100, profit, rich[:5],
            ))

    # crash / pump only make sense when the opposite side still has orders,
    # otherwise a permanently one-sided thin book would alert forever.
    if bids and asks:
        best_bid = bids[0].price
        best_ask = asks[0].price
        if best_bid <= reference * (1 - crash):
            alerts.append(Alert(
                item, CRASH, reference, best_bid,
                (reference - best_bid) / reference * 100, 0.0, bids[:5],
            ))
        if best_ask >= reference * (1 + crash):
            alerts.append(Alert(
                item, PUMP, reference, best_ask,
                (best_ask - reference) / reference * 100, 0.0, asks[:5],
            ))
    return alerts


class AlertThrottle:
    """Suppress repeats: same (item, kind) at most once per cooldown unless it got clearly worse."""

    def __init__(self, cfg: AlertConfig) -> None:
        self._cfg = cfg
        self._last: dict[tuple[str, str], tuple[float, float, float]] = {}

    def allow(self, alert: Alert, now: float) -> bool:
        prev = self._last.get(alert.key)
        if prev is not None:
            ts, prev_dev, prev_profit = prev
            cooled = now - ts >= self._cfg.cooldown_min * 60
            worse = (
                alert.deviation_pct >= prev_dev + self._cfg.escalate_pct
                or (prev_profit > 0 and alert.profit >= 2 * prev_profit)
            )
            if not (cooled or worse):
                return False
        self._last[alert.key] = (now, alert.deviation_pct, alert.profit)
        return True

    def forget_older_than(self, now: float, max_age_s: float = 24 * 3600) -> None:
        for k in [k for k, v in self._last.items() if now - v[0] > max_age_s]:
            del self._last[k]


def severity(alert: Alert) -> float:
    """Sort key: biggest opportunity first (profit when known, else deviation)."""
    return alert.profit if alert.profit > 0 else alert.deviation_pct
