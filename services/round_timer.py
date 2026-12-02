"""Estimate when a battle round ends.

The API has no "round ends at" field. ``battle.getLiveBattleData`` only gives
the current ground points of both sides, their damage, the points the next tick
is worth (``actualTickPoints``) and the time of the next tick (``nextTickAt``).
The rules the estimate rests on:

* A tick happens every 2 minutes. The side with the most damage wins the tick
  and gains terrain (ground points).
* The points a tick is worth depend on the terrain already won in the round,
  counting both sides together: <100 → +1, 100-199 → +2, ... 500-599 → +6.
  (Checked against ``actualTickPoints`` of all 28 battles that were active on
  2026-11-27: the sum of both sides matched every time, the larger side alone
  did not.)
* A side wins the round at 300 points.

So the estimate is: the side with the most damage right now keeps winning the
ticks until it reaches 300. It is a projection, not a promise: when the other
side takes over the damage lead the round takes longer (or ends earlier if that
side is the one close to 300).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

WIN_POINTS = 300
TICK_SECONDS = 120
_MAX_TICK_POINTS = 6   # the table ends at "500-599: +6"


def tick_points(total_points: int) -> int:
    """Points one tick is worth, given the terrain both sides have won so far."""
    return min(_MAX_TICK_POINTS, 1 + max(0, int(total_points)) // 100)


@dataclass(frozen=True)
class RoundEstimate:
    seconds_left: float          # until the tick that decides the round
    ends_at: datetime            # UTC
    leader: str                  # "attacker" or "defender": the side expected to win it
    ticks: int                   # ticks still needed, counting the next one


def parse_time(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def estimate_round_end(
    attacker_points: int, defender_points: int,
    attacker_damage: float, defender_damage: float,
    next_tick_at: Optional[datetime], now: Optional[datetime] = None,
) -> Optional[RoundEstimate]:
    """Projected end of the round, or None when it can't be told.

    None when nobody has the damage lead (both zero / exactly equal), when the
    time of the next tick is unknown, or when a side already has 300 points.
    """
    if next_tick_at is None:
        return None
    if attacker_points >= WIN_POINTS or defender_points >= WIN_POINTS:
        return None
    if attacker_damage == defender_damage:
        return None
    now = now or datetime.now(timezone.utc)

    # A stale nextTickAt (cached data, clock drift) is rolled forward in whole ticks.
    if next_tick_at < now:
        behind = (now - next_tick_at).total_seconds()
        next_tick_at += timedelta(seconds=TICK_SECONDS * (int(behind // TICK_SECONDS) + 1))

    leader = "attacker" if attacker_damage > defender_damage else "defender"
    att, dfn = int(attacker_points), int(defender_points)
    ticks = 0
    while att < WIN_POINTS and dfn < WIN_POINTS:
        gain = tick_points(att + dfn)
        ticks += 1
        if leader == "attacker":
            att += gain
        else:
            dfn += gain
        if ticks > 1000:   # cannot happen (every tick is worth >= 1), but never loop forever
            return None
    ends_at = next_tick_at + timedelta(seconds=TICK_SECONDS * (ticks - 1))
    return RoundEstimate(
        seconds_left=max(0.0, (ends_at - now).total_seconds()),
        ends_at=ends_at, leader=leader, ticks=ticks,
    )


def estimate_from_live(live: dict, now: Optional[datetime] = None) -> Optional[RoundEstimate]:
    """Estimate from the ``round`` part of a ``battle.getLiveBattleData`` answer."""
    if not isinstance(live, dict) or not live.get("isActive", True):
        return None
    return estimate_round_end(
        int(live.get("attackerPoints") or 0), int(live.get("defenderPoints") or 0),
        float(live.get("attackerDamages") or 0), float(live.get("defenderDamages") or 0),
        parse_time(live.get("nextTickAt")), now,
    )


def format_remaining(seconds: float) -> str:
    minutes = int(round(seconds / 60))
    if minutes < 1:
        return "less than a minute"
    if minutes < 60:
        return f"about {minutes} min"
    h, m = divmod(minutes, 60)
    return f"about {h} h {m:02d} min"
