"""Read the complete ``weeklyUserDamages`` ranking.

Since the 2026-11 update ``ranking.getRanking`` only returns the top 100, so
everything that needs every player pages ``ranking.getRankingPage`` instead.
Used by the data-fetcher sweep and by the Discord bot's fallback refresh.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from services.api_client import APIClient

_PAGE_SIZE = 50        # ranking.getRankingPage caps ``limit`` at 50
_MAX_PAGES = 2000      # 100k players; safety net against a looping cursor


def _value(entry: dict) -> float:
    v = entry.get("value")
    return float(v) if isinstance(v, (int, float)) else 0.0


def _parse_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def fetch_weekly_damage_ranking(
    client: APIClient,
) -> tuple[list[dict], bool, datetime | None]:
    """Page through the ranking until the damage reaches zero.

    Returns ``(entries, complete, ranked_at)``.  *complete* is False if paging
    was cut short by the page cap, in which case absent players must not be
    zeroed.  *ranked_at* is when the game computed the ranking (it does so once
    an hour), or None if it did not say.

    Raises if any page is not a ranking page, so a half-read ranking is never
    mistaken for a complete one.
    """
    entries: list[dict] = []
    cursor: str | None = None
    complete = False
    ranked_at: datetime | None = None
    for _ in range(_MAX_PAGES):
        params: dict = {"rankingType": "weeklyUserDamages", "limit": _PAGE_SIZE}
        if cursor:
            params["cursor"] = cursor
        resp = await client.get(
            "/ranking.getRankingPage", params={"input": json.dumps(params)}
        )
        data = (resp.get("result") or {}).get("data") if isinstance(resp, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise RuntimeError("ranking.getRankingPage returned an unexpected response")
        if ranked_at is None:
            ranked_at = _parse_ts((data.get("ranking") or {}).get("updatedAt"))
        page = [e for e in data["items"] if isinstance(e, dict)]
        entries.extend(page)
        cursor = data.get("nextCursor")
        if not page or not cursor or _value(page[-1]) <= 0:
            complete = True
            break
    return [e for e in entries if _value(e) > 0], complete, ranked_at
