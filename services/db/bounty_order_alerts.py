"""BountyOrderAlertsMixin — channels pinged when a bounty lands on a side with our order."""

from __future__ import annotations

from datetime import datetime, timezone


_DDL = (
    """CREATE TABLE IF NOT EXISTS bounty_order_subs (
    channel_id    TEXT PRIMARY KEY,
    guild_id      TEXT NOT NULL,
    mu_id         TEXT NOT NULL,
    mu_name       TEXT NOT NULL,
    country_order INTEGER NOT NULL DEFAULT 0,
    mu_order      INTEGER NOT NULL DEFAULT 0,
    min_per_1m    REAL NOT NULL,
    min_bonus     REAL,
    created_by    TEXT,
    created_at    TEXT NOT NULL
);""",
    """CREATE TABLE IF NOT EXISTS bounty_order_posts (
    channel_id  TEXT NOT NULL,
    battle_id   TEXT NOT NULL,
    side        TEXT NOT NULL,
    rate_per_1m REAL NOT NULL,
    message_id  TEXT,
    PRIMARY KEY (channel_id, battle_id, side)
);""",
)


class BountyOrderAlertsMixin:
    """Mixin for the bounty_order_subs and bounty_order_posts tables."""

    async def ensure_bounty_order_tables(self) -> None:
        """Create the tables if they are missing (same DDL as database/schema.sql).

        The first deploy of this feature left ``bounty_order_subs`` missing from
        the shared database although the schema version had been bumped, so the
        cog does not rely on the one-off schema pass alone.
        """
        for ddl in _DDL:
            await self._conn.execute(ddl)
        # min_bonus came later; NULL means the default threshold.
        async with self._conn.execute("PRAGMA table_info(bounty_order_subs)") as cur:
            columns = {row[1] for row in await cur.fetchall()}
        if "min_bonus" not in columns:
            await self._conn.execute("ALTER TABLE bounty_order_subs ADD COLUMN min_bonus REAL")
        await self._conn.commit()

    async def upsert_bounty_order_sub(
        self,
        channel_id: str,
        guild_id: str,
        mu_id: str,
        mu_name: str,
        country_order: bool,
        mu_order: bool,
        min_per_1m: float,
        created_by: str | None,
        min_bonus: float | None = None,
    ) -> None:
        await self._conn.execute(
            """
            INSERT INTO bounty_order_subs
                (channel_id, guild_id, mu_id, mu_name, country_order, mu_order,
                 min_per_1m, min_bonus, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET
                guild_id      = excluded.guild_id,
                mu_id         = excluded.mu_id,
                mu_name       = excluded.mu_name,
                country_order = excluded.country_order,
                mu_order      = excluded.mu_order,
                min_per_1m    = excluded.min_per_1m,
                min_bonus     = excluded.min_bonus,
                created_by    = excluded.created_by
            """,
            (
                channel_id, guild_id, mu_id, mu_name, int(country_order), int(mu_order),
                min_per_1m, min_bonus, created_by, datetime.now(timezone.utc).isoformat(),
            ),
        )
        await self._conn.commit()

    async def get_bounty_order_subs(self, channel_id: str | None = None) -> list[dict]:
        sql = (
            "SELECT channel_id, guild_id, mu_id, mu_name, country_order, mu_order, min_per_1m,"
            " min_bonus"
            " FROM bounty_order_subs"
        )
        args: tuple = ()
        if channel_id is not None:
            sql += " WHERE channel_id = ?"
            args = (channel_id,)
        rows: list[dict] = []
        async with self._conn.execute(sql, args) as cur:
            async for r in cur:
                rows.append({
                    "channel_id": r[0], "guild_id": r[1], "mu_id": r[2], "mu_name": r[3],
                    "country_order": bool(r[4]), "mu_order": bool(r[5]), "min_per_1m": float(r[6]),
                    "min_bonus": None if r[7] is None else float(r[7]),
                })
        return rows

    async def delete_bounty_order_sub(self, channel_id: str) -> bool:
        cur = await self._conn.execute(
            "DELETE FROM bounty_order_subs WHERE channel_id = ?", (channel_id,)
        )
        await self._conn.commit()
        return (cur.rowcount or 0) > 0

    async def get_bounty_order_posts(
        self, channel_id: str
    ) -> dict[tuple[str, str], tuple[float, str | None]]:
        """``{(battle_id, side): (rate_per_1m, message_id)}`` for one channel."""
        posts: dict[tuple[str, str], tuple[float, str | None]] = {}
        async with self._conn.execute(
            "SELECT battle_id, side, rate_per_1m, message_id FROM bounty_order_posts"
            " WHERE channel_id = ?",
            (channel_id,),
        ) as cur:
            async for r in cur:
                posts[(r[0], r[1])] = (float(r[2]), r[3])
        return posts

    async def set_bounty_order_post(
        self, channel_id: str, battle_id: str, side: str, rate_per_1m: float,
        message_id: str | None,
    ) -> None:
        await self._conn.execute(
            """
            INSERT INTO bounty_order_posts (channel_id, battle_id, side, rate_per_1m, message_id)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(channel_id, battle_id, side) DO UPDATE SET
                rate_per_1m = excluded.rate_per_1m,
                message_id  = excluded.message_id
            """,
            (channel_id, battle_id, side, rate_per_1m, message_id),
        )
        await self._conn.commit()

    async def delete_bounty_order_posts(
        self, channel_id: str, battle_id: str | None = None, side: str | None = None
    ) -> None:
        sql, args = "DELETE FROM bounty_order_posts WHERE channel_id = ?", [channel_id]
        if battle_id is not None and side is not None:
            sql += " AND battle_id = ? AND side = ?"
            args += [battle_id, side]
        await self._conn.execute(sql, args)
        await self._conn.commit()
