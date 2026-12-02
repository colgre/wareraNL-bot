"""DB methods for the weekly-league snapshots (see schema.sql: league_snapshots)."""

from __future__ import annotations

import time
from typing import Optional

import aiosqlite

_KEEP_S = 70 * 24 * 3600


class LeagueSnapshotsMixin:
    _conn: aiosqlite.Connection  # provided by DatabaseBase

    async def save_league_snapshot(
        self, user_id: str, mu_id: Optional[str],
        personal: Optional[dict], mu: Optional[dict],
    ) -> None:
        """Store (overwrite) this week's standing of a player and of their unit.

        ``personal``: {yearWeek, rank, points}; ``mu``: {yearWeek, rank, points, share}.
        Either may be None. The player is also marked as tracked.
        """
        now = int(time.time())
        rows: list[tuple] = []
        if personal and personal.get("yearWeek") and personal.get("rank") is not None:
            rows.append(("personal", str(personal["yearWeek"]), user_id,
                         int(personal["rank"]), personal.get("points"), None, now))
        if mu and mu_id and mu.get("yearWeek") and mu.get("rank") is not None:
            rows.append(("mu", str(mu["yearWeek"]), mu_id, int(mu["rank"]), mu.get("points"), None, now))
            if mu.get("share") is not None:
                rows.append(("mushare", str(mu["yearWeek"]), user_id, None, None, float(mu["share"]), now))
        for r in rows:
            await self._conn.execute(
                """
                INSERT INTO league_snapshots (kind, year_week, subject_id, rank, points, share, captured_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(kind, year_week, subject_id) DO UPDATE SET
                    rank = excluded.rank, points = excluded.points,
                    share = excluded.share, captured_at = excluded.captured_at
                """, r)
        await self._conn.execute(
            """
            INSERT INTO league_tracked (user_id, mu_id, last_seen) VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET mu_id = excluded.mu_id, last_seen = excluded.last_seen
            """, (user_id, mu_id, now))
        await self._conn.commit()

    async def get_league_snapshot(self, year_week: str, user_id: str, mu_id: Optional[str]) -> dict:
        """{"personal": {rank, points}|None, "mu": {rank, points, share}|None} of one past week."""
        out: dict = {"personal": None, "mu": None}
        async with self._conn.execute(
            "SELECT rank, points FROM league_snapshots WHERE kind='personal' AND year_week=? AND subject_id=?",
            (year_week, user_id),
        ) as cur:
            row = await cur.fetchone()
        if row:
            out["personal"] = {"rank": row[0], "points": row[1]}
        if mu_id:
            async with self._conn.execute(
                "SELECT rank, points FROM league_snapshots WHERE kind='mu' AND year_week=? AND subject_id=?",
                (year_week, mu_id),
            ) as cur:
                row = await cur.fetchone()
            if row:
                share = None
                async with self._conn.execute(
                    "SELECT share FROM league_snapshots WHERE kind='mushare' AND year_week=? AND subject_id=?",
                    (year_week, user_id),
                ) as cur:
                    srow = await cur.fetchone()
                if srow:
                    share = srow[0]
                out["mu"] = {"rank": row[0], "points": row[1], "share": share}
        return out

    async def get_tracked_league_players(self, seen_after_ts: int) -> list[tuple[str, Optional[str]]]:
        rows: list[tuple[str, Optional[str]]] = []
        async with self._conn.execute(
            "SELECT user_id, mu_id FROM league_tracked WHERE last_seen >= ?", (seen_after_ts,)
        ) as cur:
            async for r in cur:
                rows.append((r[0], r[1]))
        return rows

    async def prune_league_snapshots(self) -> None:
        cutoff = int(time.time()) - _KEEP_S
        await self._conn.execute("DELETE FROM league_snapshots WHERE captured_at < ?", (cutoff,))
        await self._conn.execute("DELETE FROM league_tracked WHERE last_seen < ?", (cutoff,))
        await self._conn.commit()
