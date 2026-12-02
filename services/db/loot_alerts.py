"""DB methods for the loot page's "ping me before this round ends" alerts."""

from __future__ import annotations

import time

import aiosqlite

# A sent alert stays visible (as "sent") this long, then it is pruned.
_SENT_KEEP_S = 6 * 3600
# An unsent alert for a round that is long over is dropped after this long.
_STALE_S = 3 * 24 * 3600


class LootAlertsMixin:
    _conn: aiosqlite.Connection  # provided by DatabaseBase

    async def add_loot_alert(
        self, discord_user_id: str, battle_id: str, round_id: str, title: str, note: str,
    ) -> None:
        """Subscribe (or re-arm) a user for one round of one battle."""
        await self._conn.execute(
            """
            INSERT INTO loot_round_alerts
                (discord_user_id, battle_id, round_id, title, note, created_at, notified_at)
            VALUES (?, ?, ?, ?, ?, ?, NULL)
            ON CONFLICT(discord_user_id, round_id) DO UPDATE SET
                title = excluded.title, note = excluded.note,
                created_at = excluded.created_at, notified_at = NULL
            """,
            (discord_user_id, battle_id, round_id, title, note, int(time.time())),
        )
        await self._conn.commit()

    async def remove_loot_alert(self, discord_user_id: str, round_id: str) -> bool:
        cur = await self._conn.execute(
            "DELETE FROM loot_round_alerts WHERE discord_user_id = ? AND round_id = ?",
            (discord_user_id, round_id),
        )
        await self._conn.commit()
        return cur.rowcount > 0

    async def get_user_loot_alerts(self, discord_user_id: str) -> list[dict]:
        """The user's alerts that are still pending or were sent recently."""
        rows: list[dict] = []
        async with self._conn.execute(
            "SELECT battle_id, round_id, notified_at FROM loot_round_alerts "
            "WHERE discord_user_id = ?",
            (discord_user_id,),
        ) as cur:
            async for r in cur:
                rows.append({"battle_id": r[0], "round_id": r[1], "notified_at": r[2]})
        return rows

    async def get_pending_loot_alerts(self) -> list[dict]:
        """Every alert that has not been sent yet."""
        rows: list[dict] = []
        async with self._conn.execute(
            "SELECT discord_user_id, battle_id, round_id, title, note, created_at "
            "FROM loot_round_alerts WHERE notified_at IS NULL"
        ) as cur:
            async for r in cur:
                rows.append({
                    "discord_user_id": r[0], "battle_id": r[1], "round_id": r[2],
                    "title": r[3], "note": r[4], "created_at": r[5],
                })
        return rows

    async def mark_loot_alert_sent(self, discord_user_id: str, round_id: str) -> None:
        await self._conn.execute(
            "UPDATE loot_round_alerts SET notified_at = ? WHERE discord_user_id = ? AND round_id = ?",
            (int(time.time()), discord_user_id, round_id),
        )
        await self._conn.commit()

    async def delete_loot_alerts_for_round(self, round_id: str) -> None:
        """Drop the unsent alerts of a round that ended before the DM could go out."""
        await self._conn.execute(
            "DELETE FROM loot_round_alerts WHERE round_id = ? AND notified_at IS NULL", (round_id,)
        )
        await self._conn.commit()

    async def prune_loot_alerts(self) -> None:
        now = int(time.time())
        await self._conn.execute(
            "DELETE FROM loot_round_alerts WHERE (notified_at IS NOT NULL AND notified_at < ?) "
            "OR (notified_at IS NULL AND created_at < ?)",
            (now - _SENT_KEEP_S, now - _STALE_S),
        )
        await self._conn.commit()
