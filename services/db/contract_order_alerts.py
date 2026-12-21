"""ContractOrderAlertsMixin — channels pinged when a contract auction targets a side with our order."""

from __future__ import annotations

from datetime import datetime, timezone


_DDL = (
    """CREATE TABLE IF NOT EXISTS contract_order_subs (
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
    """CREATE TABLE IF NOT EXISTS contract_order_posts (
    channel_id  TEXT NOT NULL,
    auction_id  TEXT NOT NULL,
    rate_per_1m REAL NOT NULL,
    payout      REAL NOT NULL DEFAULT 0,
    message_id  TEXT,
    PRIMARY KEY (channel_id, auction_id)
);""",
    """CREATE TABLE IF NOT EXISTS contract_progress (
    auction_id TEXT PRIMARY KEY,
    cumulative REAL NOT NULL,
    changed_at REAL NOT NULL
);""",
)


class ContractOrderAlertsMixin:
    """Mixin for the contract_order_subs and contract_order_posts tables."""

    async def ensure_contract_order_tables(self) -> None:
        """Create the tables if missing (same DDL as database/schema.sql)."""
        for ddl in _DDL:
            await self._conn.execute(ddl)
        # min_bonus came later; NULL means the default threshold.
        async with self._conn.execute("PRAGMA table_info(contract_order_subs)") as cur:
            columns = {row[1] for row in await cur.fetchall()}
        if "min_bonus" not in columns:
            await self._conn.execute("ALTER TABLE contract_order_subs ADD COLUMN min_bonus REAL")
        await self._conn.commit()

    async def get_contract_progress(self) -> dict[str, tuple[float, float]]:
        """``{auction_id: (cumulative damage, epoch it last grew)}``."""
        async with self._conn.execute(
            "SELECT auction_id, cumulative, changed_at FROM contract_progress"
        ) as cur:
            return {row[0]: (row[1], row[2]) async for row in cur}

    async def save_contract_progress(self, rows: list[tuple[str, float, float]]) -> None:
        """Store ``(auction_id, cumulative, changed_at)`` rows and drop the
        rows of contracts that are no longer open."""
        await self._conn.executemany(
            """
            INSERT INTO contract_progress (auction_id, cumulative, changed_at)
            VALUES (?, ?, ?)
            ON CONFLICT(auction_id) DO UPDATE SET
                cumulative = excluded.cumulative, changed_at = excluded.changed_at
            """,
            rows,
        )
        await self._conn.execute(
            """
            DELETE FROM contract_progress WHERE auction_id NOT IN (
                SELECT auction_id FROM mercenary_contracts
                 WHERE completed_at IS NULL AND tracking_ended_at IS NULL)
            """
        )
        await self._conn.commit()

    async def upsert_contract_order_sub(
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
            INSERT INTO contract_order_subs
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

    async def get_contract_order_subs(self, channel_id: str | None = None) -> list[dict]:
        sql = (
            "SELECT channel_id, guild_id, mu_id, mu_name, country_order, mu_order, min_per_1m,"
            " min_bonus"
            " FROM contract_order_subs"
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

    async def delete_contract_order_sub(self, channel_id: str) -> bool:
        cur = await self._conn.execute(
            "DELETE FROM contract_order_subs WHERE channel_id = ?", (channel_id,)
        )
        await self._conn.commit()
        return (cur.rowcount or 0) > 0

    async def get_contract_order_posts(
        self, channel_id: str
    ) -> dict[str, tuple[float, float, str | None]]:
        """``{auction_id: (rate_per_1m, payout, message_id)}`` for one channel."""
        posts: dict[str, tuple[float, float, str | None]] = {}
        async with self._conn.execute(
            "SELECT auction_id, rate_per_1m, payout, message_id FROM contract_order_posts"
            " WHERE channel_id = ?",
            (channel_id,),
        ) as cur:
            async for r in cur:
                posts[r[0]] = (float(r[1]), float(r[2]), r[3])
        return posts

    async def set_contract_order_post(
        self, channel_id: str, auction_id: str, rate_per_1m: float, payout: float,
        message_id: str | None,
    ) -> None:
        await self._conn.execute(
            """
            INSERT INTO contract_order_posts (channel_id, auction_id, rate_per_1m, payout, message_id)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(channel_id, auction_id) DO UPDATE SET
                rate_per_1m = excluded.rate_per_1m,
                payout      = excluded.payout,
                message_id  = excluded.message_id
            """,
            (channel_id, auction_id, rate_per_1m, payout, message_id),
        )
        await self._conn.commit()

    async def delete_contract_order_posts(
        self, channel_id: str, auction_id: str | None = None
    ) -> None:
        sql, args = "DELETE FROM contract_order_posts WHERE channel_id = ?", [channel_id]
        if auction_id is not None:
            sql += " AND auction_id = ?"
            args.append(auction_id)
        await self._conn.execute(sql, args)
        await self._conn.commit()
