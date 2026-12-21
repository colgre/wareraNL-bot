"""Mercenary contract tracking DB methods.

See database/schema.sql (mercenary_contracts, mercenary_mu_agg) for the
why behind the baseline/delta design — battleRanking.getRanking only ever
gives a cumulative running total per (mu, battle, side), never a per-contract
figure, so completion has to be derived from deltas tracked over time by
rijksoverheid_web/app/services/mercenary_tracker.py.
"""

from __future__ import annotations

import json
from typing import Optional

import aiosqlite


class MercenaryContractsMixin:
    _conn: aiosqlite.Connection  # provided by DatabaseBase

    # ------------------------------------------------------------------ #
    # Discovery (new won auctions)
    # ------------------------------------------------------------------ #

    async def get_known_mercenary_contract_ids(
        self, auction_ids: list[str]
    ) -> set[str]:
        """Return the subset of *auction_ids* already stored."""
        if not auction_ids:
            return set()
        ph = ",".join("?" * len(auction_ids))
        async with self._conn.execute(
            f"SELECT auction_id FROM mercenary_contracts WHERE auction_id IN ({ph})",
            auction_ids,
        ) as cur:
            return {row[0] async for row in cur}

    async def get_earliest_mercenary_contract_seen_at(self) -> Optional[str]:
        """Earliest first_seen_at on file — used once to seed the
        "tracking since" poll_state value from already-existing data."""
        async with self._conn.execute(
            "SELECT MIN(first_seen_at) FROM mercenary_contracts"
        ) as cur:
            row = await cur.fetchone()
            return row[0] if row and row[0] else None

    async def get_last_cumulative_for_mu_battle_side(
        self, mu_id: str, battle_id: str, side: str
    ) -> Optional[float]:
        """Most recent cumulative-damage reading we have for this (mu, battle,
        side) from a PRIOR contract, used as the next contract's baseline."""
        async with self._conn.execute(
            """
            SELECT last_seen_cumulative FROM mercenary_contracts
             WHERE mu_id = ? AND battle_id = ? AND for_country_side = ?
               AND last_seen_cumulative IS NOT NULL
             ORDER BY first_seen_at DESC
             LIMIT 1
            """,
            (mu_id, battle_id, side),
        ) as cur:
            row = await cur.fetchone()
            return float(row[0]) if row and row[0] is not None else None

    async def insert_mercenary_contract(
        self,
        auction_id: str,
        mu_id: str,
        battle_id: str,
        for_country: Optional[str],
        for_country_side: str,
        minimum_damage: float,
        budget: Optional[float],
        current_per_k: Optional[float],
        professionals_only: Optional[bool],
        created_at: Optional[str],
        expires_at: Optional[str],
        bid_at: Optional[str],
        baseline_damage: float,
        now_iso: str,
    ) -> None:
        await self._conn.execute(
            """
            INSERT OR IGNORE INTO mercenary_contracts
                (auction_id, mu_id, battle_id, for_country, for_country_side,
                 minimum_damage, budget, current_per_k, professionals_only,
                 created_at, expires_at, bid_at, baseline_damage,
                 last_seen_cumulative, last_checked_at, first_seen_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                auction_id, mu_id, battle_id, for_country, for_country_side,
                minimum_damage, budget, current_per_k,
                1 if professionals_only else 0,
                created_at, expires_at, bid_at, baseline_damage,
                baseline_damage, now_iso, now_iso,
            ),
        )

    # ------------------------------------------------------------------ #
    # MU membership cache (for per-member equipment tracking)
    # ------------------------------------------------------------------ #

    async def get_cached_mu_members(
        self, mu_id: str, max_age_iso: str
    ) -> Optional[list[str]]:
        """Cached members list for *mu_id*, or None if missing/older than
        *max_age_iso* (an ISO cutoff timestamp — caller compares cached_at
        against it rather than this method doing its own clock math)."""
        async with self._conn.execute(
            "SELECT members_json, cached_at FROM mu_membership_cache WHERE mu_id = ?",
            (mu_id,),
        ) as cur:
            row = await cur.fetchone()
        if not row or row[1] < max_age_iso:
            return None
        try:
            return json.loads(row[0])
        except (ValueError, TypeError):
            return None

    async def set_cached_mu_members(
        self, mu_id: str, members: list[str], now_iso: str
    ) -> None:
        await self._conn.execute(
            """
            INSERT INTO mu_membership_cache (mu_id, members_json, cached_at)
            VALUES (?, ?, ?)
            ON CONFLICT(mu_id) DO UPDATE SET
                members_json = excluded.members_json, cached_at = excluded.cached_at
            """,
            (mu_id, json.dumps(members), now_iso),
        )
        await self._conn.commit()

    # ------------------------------------------------------------------ #
    # Per-member damage baselines + contributions
    # ------------------------------------------------------------------ #

    async def set_contract_member_baselines(
        self, auction_id: str, baselines: dict[str, float]
    ) -> None:
        for user_id, baseline in baselines.items():
            await self._conn.execute(
                """
                INSERT OR IGNORE INTO mercenary_contract_member_baselines
                    (auction_id, user_id, baseline_damage)
                VALUES (?, ?, ?)
                """,
                (auction_id, user_id, baseline),
            )
        await self._conn.commit()

    async def get_contract_member_baselines(self, auction_id: str) -> dict[str, float]:
        result: dict[str, float] = {}
        async with self._conn.execute(
            "SELECT user_id, baseline_damage FROM mercenary_contract_member_baselines WHERE auction_id = ?",
            (auction_id,),
        ) as cur:
            async for row in cur:
                result[row[0]] = float(row[1] or 0)
        return result

    async def delete_contract_member_baselines(self, auction_id: str) -> None:
        await self._conn.execute(
            "DELETE FROM mercenary_contract_member_baselines WHERE auction_id = ?",
            (auction_id,),
        )
        await self._conn.commit()

    async def get_contracts_awaiting_members(
        self, completed_since_iso: str
    ) -> list[tuple[str, str, str]]:
        """(auction_id, battle_id, side) of recently completed contracts whose
        member baselines are still there, i.e. not yet turned into member rows."""
        async with self._conn.execute(
            """
            SELECT auction_id, battle_id, for_country_side
              FROM mercenary_contracts
             WHERE completed_at >= ?
               AND auction_id IN (SELECT auction_id FROM mercenary_contract_member_baselines)
            """,
            (completed_since_iso,),
        ) as cur:
            return [(row[0], row[1], row[2]) async for row in cur]

    async def delete_expired_member_baselines(self, completed_before_iso: str) -> int:
        """Drop the baselines of contracts completed too long ago to still read
        their members' damage. Returns the number of contracts."""
        async with self._conn.execute(
            """
            SELECT DISTINCT b.auction_id
              FROM mercenary_contract_member_baselines b
              JOIN mercenary_contracts mc ON mc.auction_id = b.auction_id
             WHERE mc.completed_at < ?
            """,
            (completed_before_iso,),
        ) as cur:
            expired = [row[0] async for row in cur]
        for auction_id in expired:
            await self.delete_contract_member_baselines(auction_id)
        return len(expired)

    async def insert_contract_members(
        self, auction_id: str, rows: list[tuple[str, float, Optional[float]]], now_iso: str
    ) -> None:
        """rows: [(user_id, damage, avg_rarity_or_None), ...]"""
        for user_id, damage, avg_rarity in rows:
            await self._conn.execute(
                """
                INSERT OR REPLACE INTO mercenary_contract_members
                    (auction_id, user_id, damage, avg_rarity, recorded_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (auction_id, user_id, damage, avg_rarity, now_iso),
            )
        await self._conn.commit()

    async def get_contract_members(self, auction_id: str) -> list[dict]:
        rows: list[dict] = []
        async with self._conn.execute(
            """
            SELECT user_id, damage, avg_rarity
              FROM mercenary_contract_members
             WHERE auction_id = ?
             ORDER BY damage DESC
            """,
            (auction_id,),
        ) as cur:
            async for row in cur:
                rows.append({
                    "user_id": row[0],
                    "damage": float(row[1] or 0),
                    "avg_rarity": float(row[2]) if row[2] is not None else None,
                })
        return rows

    # ------------------------------------------------------------------ #
    # Progress tracking
    # ------------------------------------------------------------------ #

    async def get_open_mercenary_contract_battles(
        self, tracker_alive_since: str
    ) -> dict[str, set[str]]:
        """``{mu_id: {battle_id, ...}}`` of contracts not finished yet.

        A battle may have ended since: an unfinished contract stays pending until
        the tracker gives up on it days later, so the caller has to check that.
        Empty if no pending contract was seen since *tracker_alive_since*, i.e.
        the tracker is not running and these rows cannot be trusted.
        """
        found: dict[str, set[str]] = {}
        newest = ""
        async with self._conn.execute(
            """
            SELECT mu_id, battle_id, COALESCE(last_checked_at, first_seen_at)
              FROM mercenary_contracts
             WHERE completed_at IS NULL AND tracking_ended_at IS NULL
            """
        ) as cur:
            async for mu_id, battle_id, seen_at in cur:
                found.setdefault(mu_id, set()).add(battle_id)
                newest = max(newest, seen_at or "")
        return found if newest >= tracker_alive_since else {}

    async def get_open_mercenary_contracts(self, tracker_alive_since: str) -> list[dict]:
        """Contracts not finished yet, one dict each; same rules as
        :meth:`get_open_mercenary_contract_battles` (empty if the tracker is dead)."""
        found: list[dict] = []
        newest = ""
        async with self._conn.execute(
            """
            SELECT auction_id, mu_id, battle_id, baseline_damage, last_seen_cumulative,
                   first_seen_at, COALESCE(last_checked_at, first_seen_at)
              FROM mercenary_contracts
             WHERE completed_at IS NULL AND tracking_ended_at IS NULL
            """
        ) as cur:
            async for auction_id, mu_id, battle_id, baseline, seen, first_seen, checked in cur:
                found.append(
                    {
                        "auction_id": auction_id,
                        "mu_id": mu_id,
                        "battle_id": battle_id,
                        "baseline": baseline,
                        "cumulative": seen,
                        "first_seen_at": first_seen,
                    }
                )
                newest = max(newest, checked or "")
        return found if newest >= tracker_alive_since else []

    async def get_pending_battle_sides(self) -> list[tuple[str, str]]:
        """Distinct (battle_id, side) pairs with at least one contract still
        being tracked (not completed, not given up on)."""
        rows: list[tuple[str, str]] = []
        async with self._conn.execute(
            """
            SELECT DISTINCT battle_id, for_country_side
              FROM mercenary_contracts
             WHERE completed_at IS NULL AND tracking_ended_at IS NULL
            """
        ) as cur:
            async for row in cur:
                rows.append((row[0], row[1]))
        return rows

    async def get_pending_contracts_for_battle_side(
        self, battle_id: str, side: str
    ) -> list[dict]:
        rows: list[dict] = []
        async with self._conn.execute(
            """
            SELECT auction_id, mu_id, baseline_damage, minimum_damage, created_at
              FROM mercenary_contracts
             WHERE battle_id = ? AND for_country_side = ?
               AND completed_at IS NULL AND tracking_ended_at IS NULL
            """,
            (battle_id, side),
        ) as cur:
            async for row in cur:
                rows.append({
                    "auction_id": row[0],
                    "mu_id": row[1],
                    "baseline_damage": float(row[2] or 0),
                    "minimum_damage": float(row[3] or 0),
                    "created_at": row[4],
                })
        return rows

    async def update_mercenary_contract_progress(
        self, auction_id: str, last_seen_cumulative: float, now_iso: str
    ) -> None:
        await self._conn.execute(
            """
            UPDATE mercenary_contracts
               SET last_seen_cumulative = ?, last_checked_at = ?
             WHERE auction_id = ?
            """,
            (last_seen_cumulative, now_iso, auction_id),
        )

    async def complete_mercenary_contract(
        self, auction_id: str, completed_damage: float, now_iso: str
    ) -> None:
        await self._conn.execute(
            """
            UPDATE mercenary_contracts
               SET completed_damage = ?, completed_at = ?
             WHERE auction_id = ? AND completed_at IS NULL
            """,
            (completed_damage, now_iso, auction_id),
        )

    async def end_mercenary_contract_tracking(
        self, auction_id: str, now_iso: str
    ) -> None:
        """Give up on a contract that never reached minimum_damage (battle
        ended, or it's been pending too long)."""
        await self._conn.execute(
            """
            UPDATE mercenary_contracts
               SET tracking_ended_at = ?
             WHERE auction_id = ? AND completed_at IS NULL AND tracking_ended_at IS NULL
            """,
            (now_iso, auction_id),
        )

    async def commit_mercenary_contracts(self) -> None:
        await self._conn.commit()

    async def get_stale_pending_contracts(self, older_than_iso: str) -> list[str]:
        """auction_ids still pending whose created_at is older than the cutoff
        (candidates to give up tracking on)."""
        rows: list[str] = []
        async with self._conn.execute(
            """
            SELECT auction_id FROM mercenary_contracts
             WHERE completed_at IS NULL AND tracking_ended_at IS NULL
               AND created_at IS NOT NULL AND created_at < ?
            """,
            (older_than_iso,),
        ) as cur:
            async for row in cur:
                rows.append(row[0])
        return rows

    # ------------------------------------------------------------------ #
    # Retention / rollup
    # ------------------------------------------------------------------ #

    async def fold_old_mercenary_contracts(self, cutoff_iso: str) -> int:
        """Fold finalized contracts older than *cutoff_iso* into the
        mercenary_mu_agg rollup, then delete the detail rows (including
        their mercenary_contract_members rows). Returns the number of
        contract rows folded. Only finalized (completed or abandoned)
        contracts are eligible — in-progress ones are never pruned."""
        async with self._conn.execute(
            """
            SELECT mc.mu_id,
                   COUNT(*)                                            AS n,
                   COUNT(mc.completed_at)                              AS n_completed,
                   COALESCE(SUM(mc.budget), 0)                         AS money,
                   COALESCE(SUM(CASE WHEN mc.completed_at IS NOT NULL
                                      THEN mc.completed_damage ELSE 0 END), 0) AS damage,
                   COALESCE(SUM(CASE WHEN mc.completed_at IS NOT NULL
                                      THEN (julianday(mc.completed_at) - julianday(mc.created_at)) * 86400.0
                                      ELSE 0 END), 0)                  AS completion_seconds,
                   COALESCE((
                       SELECT SUM(mcm.damage * mcm.avg_rarity)
                         FROM mercenary_contract_members mcm
                         JOIN mercenary_contracts mc2 ON mc2.auction_id = mcm.auction_id
                        WHERE mc2.mu_id = mc.mu_id AND mcm.avg_rarity IS NOT NULL
                          AND (mc2.completed_at IS NOT NULL OR mc2.tracking_ended_at IS NOT NULL)
                          AND COALESCE(mc2.completed_at, mc2.tracking_ended_at) < ?
                   ), 0)                                               AS rarity_weighted,
                   COALESCE((
                       SELECT SUM(mcm.damage)
                         FROM mercenary_contract_members mcm
                         JOIN mercenary_contracts mc2 ON mc2.auction_id = mcm.auction_id
                        WHERE mc2.mu_id = mc.mu_id AND mcm.avg_rarity IS NOT NULL
                          AND (mc2.completed_at IS NOT NULL OR mc2.tracking_ended_at IS NOT NULL)
                          AND COALESCE(mc2.completed_at, mc2.tracking_ended_at) < ?
                   ), 0)                                               AS rarity_weight
              FROM mercenary_contracts mc
             WHERE (mc.completed_at IS NOT NULL OR mc.tracking_ended_at IS NOT NULL)
               AND COALESCE(mc.completed_at, mc.tracking_ended_at) < ?
             GROUP BY mc.mu_id
            """,
            (cutoff_iso, cutoff_iso, cutoff_iso),
        ) as cur:
            agg_rows = [row async for row in cur]

        for mu_id, n, n_completed, money, damage, completion_seconds, rarity_weighted, rarity_weight in agg_rows:
            await self._conn.execute(
                """
                INSERT INTO mercenary_mu_agg
                    (mu_id, contracts_count, completed_count, total_money,
                     total_damage, total_completion_seconds, total_rarity_weighted, total_rarity_weight)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mu_id) DO UPDATE SET
                    contracts_count = contracts_count + excluded.contracts_count,
                    completed_count = completed_count + excluded.completed_count,
                    total_money = total_money + excluded.total_money,
                    total_damage = total_damage + excluded.total_damage,
                    total_completion_seconds = total_completion_seconds + excluded.total_completion_seconds,
                    total_rarity_weighted = total_rarity_weighted + excluded.total_rarity_weighted,
                    total_rarity_weight = total_rarity_weight + excluded.total_rarity_weight
                """,
                (mu_id, n, n_completed, money, damage, completion_seconds, rarity_weighted, rarity_weight),
            )

        await self._conn.execute(
            """
            DELETE FROM mercenary_contract_members
             WHERE auction_id IN (
                 SELECT auction_id FROM mercenary_contracts
                  WHERE (completed_at IS NOT NULL OR tracking_ended_at IS NOT NULL)
                    AND COALESCE(completed_at, tracking_ended_at) < ?
             )
            """,
            (cutoff_iso,),
        )
        await self._conn.execute(
            """
            DELETE FROM mercenary_contracts
             WHERE (completed_at IS NOT NULL OR tracking_ended_at IS NOT NULL)
               AND COALESCE(completed_at, tracking_ended_at) < ?
            """,
            (cutoff_iso,),
        )
        await self._conn.commit()
        return sum(n for _, n, *_ in agg_rows)

    # ------------------------------------------------------------------ #
    # Page queries
    # ------------------------------------------------------------------ #

    async def get_mercenary_mu_stats(
        self, limit: int = 200, min_contracts: int = 1
    ) -> list[dict]:
        """Per-MU rollup combining live (unpruned) rows with the folded
        historical aggregate, joined against known_mus for display names.

        Returns dicts: mu_id, mu_name, avatar_url, contracts_count,
        completed_count, total_money, avg_damage, avg_completion_seconds,
        avg_rate_per_k (money / (avg_damage/1000), only when both are known),
        avg_gear_rarity (damage-weighted average equipment tier across every
        contributing member on every completed contract, 1-6, or None if no
        member/equipment data has been captured yet).
        """
        rows: list[dict] = []
        async with self._conn.execute(
            """
            WITH live AS (
                SELECT mu_id,
                       COUNT(*)                                            AS n,
                       COUNT(completed_at)                                 AS n_completed,
                       COALESCE(SUM(budget), 0)                            AS money,
                       COALESCE(SUM(CASE WHEN completed_at IS NOT NULL
                                          THEN completed_damage ELSE 0 END), 0) AS damage,
                       COALESCE(SUM(CASE WHEN completed_at IS NOT NULL
                                          THEN (julianday(completed_at) - julianday(created_at)) * 86400.0
                                          ELSE 0 END), 0)                  AS completion_seconds
                  FROM mercenary_contracts
                 WHERE completed_at IS NOT NULL OR tracking_ended_at IS NOT NULL
                 GROUP BY mu_id
            ),
            live_rarity AS (
                SELECT mc.mu_id,
                       SUM(mcm.damage * mcm.avg_rarity) AS rarity_weighted,
                       SUM(mcm.damage)                  AS rarity_weight
                  FROM mercenary_contract_members mcm
                  JOIN mercenary_contracts mc ON mc.auction_id = mcm.auction_id
                 WHERE mcm.avg_rarity IS NOT NULL
                 GROUP BY mc.mu_id
            ),
            agg AS (
                SELECT mu_id, contracts_count, completed_count, total_money,
                       total_damage, total_completion_seconds, total_rarity_weighted, total_rarity_weight
                  FROM mercenary_mu_agg
            ),
            combined AS (
                SELECT
                    COALESCE(live.mu_id, agg.mu_id, live_rarity.mu_id)                    AS mu_id,
                    COALESCE(live.n, 0) + COALESCE(agg.contracts_count, 0)                AS contracts_count,
                    COALESCE(live.n_completed, 0) + COALESCE(agg.completed_count, 0)      AS completed_count,
                    COALESCE(live.money, 0) + COALESCE(agg.total_money, 0)                AS total_money,
                    COALESCE(live.damage, 0) + COALESCE(agg.total_damage, 0)              AS total_damage,
                    COALESCE(live.completion_seconds, 0) + COALESCE(agg.total_completion_seconds, 0)
                                                                                            AS total_completion_seconds,
                    COALESCE(live_rarity.rarity_weighted, 0) + COALESCE(agg.total_rarity_weighted, 0)
                                                                                            AS total_rarity_weighted,
                    COALESCE(live_rarity.rarity_weight, 0) + COALESCE(agg.total_rarity_weight, 0)
                                                                                            AS rarity_weight
                FROM live
                FULL OUTER JOIN agg ON agg.mu_id = live.mu_id
                FULL OUTER JOIN live_rarity ON live_rarity.mu_id = COALESCE(live.mu_id, agg.mu_id)
            )
            SELECT combined.mu_id,
                   COALESCE(km.mu_name, combined.mu_id) AS mu_name,
                   km.avatar_url,
                   combined.contracts_count,
                   combined.completed_count,
                   combined.total_money,
                   combined.total_damage,
                   combined.total_completion_seconds,
                   combined.total_rarity_weighted,
                   combined.rarity_weight
              FROM combined
              LEFT JOIN known_mus km ON km.mu_id = combined.mu_id
             WHERE combined.contracts_count >= ?
             ORDER BY combined.contracts_count DESC
             LIMIT ?
            """,
            (min_contracts, limit),
        ) as cur:
            async for row in cur:
                (mu_id, mu_name, avatar_url, n, n_completed,
                 money, damage, completion_seconds,
                 total_rarity_weighted, rarity_weight) = row
                n_completed = n_completed or 0
                avg_damage = (damage / n_completed) if n_completed else None
                avg_completion_s = (completion_seconds / n_completed) if n_completed else None
                avg_rate_per_k = (
                    (money / n_completed) / (avg_damage / 1000.0)
                    if n_completed and avg_damage else None
                )
                avg_gear_rarity = (
                    total_rarity_weighted / rarity_weight
                    if rarity_weight and rarity_weight > 0 else None
                )
                rows.append({
                    "mu_id": mu_id,
                    "mu_name": mu_name,
                    "avatar_url": avatar_url,
                    "contracts_count": n or 0,
                    "completed_count": n_completed,
                    "total_money": float(money or 0),
                    "avg_damage": avg_damage,
                    "avg_completion_seconds": avg_completion_s,
                    "avg_rate_per_k": avg_rate_per_k,
                    "avg_gear_rarity": avg_gear_rarity,
                })
        return rows

    async def get_mercenary_contracts_for_mu(
        self, mu_id: str, limit: int = 100
    ) -> list[dict]:
        """Recent (unpruned) contract rows for one MU, newest first —
        including each contract's own damage-weighted average gear rarity
        from mercenary_contract_members, where any was captured."""
        rows: list[dict] = []
        async with self._conn.execute(
            """
            SELECT mc.auction_id, mc.battle_id, mc.for_country, mc.for_country_side,
                   mc.minimum_damage, mc.budget, mc.current_per_k, mc.created_at,
                   mc.baseline_damage, mc.last_seen_cumulative, mc.completed_damage,
                   mc.completed_at, mc.tracking_ended_at,
                   (SELECT SUM(damage * avg_rarity) FROM mercenary_contract_members
                     WHERE auction_id = mc.auction_id AND avg_rarity IS NOT NULL)
                     / NULLIF((SELECT SUM(damage) FROM mercenary_contract_members
                                WHERE auction_id = mc.auction_id AND avg_rarity IS NOT NULL), 0)
                     AS avg_gear_rarity
              FROM mercenary_contracts mc
             WHERE mc.mu_id = ?
             ORDER BY mc.created_at DESC
             LIMIT ?
            """,
            (mu_id, limit),
        ) as cur:
            async for row in cur:
                rows.append({
                    "auction_id": row[0],
                    "battle_id": row[1],
                    "for_country": row[2],
                    "for_country_side": row[3],
                    "minimum_damage": float(row[4] or 0),
                    "budget": float(row[5]) if row[5] is not None else None,
                    "current_per_k": float(row[6]) if row[6] is not None else None,
                    "created_at": row[7],
                    "baseline_damage": float(row[8] or 0),
                    "last_seen_cumulative": float(row[9]) if row[9] is not None else None,
                    "completed_damage": float(row[10]) if row[10] is not None else None,
                    "completed_at": row[11],
                    "tracking_ended_at": row[12],
                    "avg_gear_rarity": float(row[13]) if row[13] is not None else None,
                })
        return rows

    # ------------------------------------------------------------------ #
    # Country view: contract money per paying country / MU country, and
    # treasury transfers between countries
    # ------------------------------------------------------------------ #

    async def get_mercenary_country_flows(self, since_iso: Optional[str]) -> list[dict]:
        """Completed contracts since *since_iso* (None = all on file), summed per
        (paying country, MU): the MU's own country comes from known_mus."""
        sql = (
            "SELECT mc.for_country, mc.mu_id, k.mu_name, k.country_id, k.avatar_url,"
            "       COUNT(*), COALESCE(SUM(mc.budget), 0), COALESCE(SUM(mc.completed_damage), 0)"
            "  FROM mercenary_contracts mc"
            "  LEFT JOIN known_mus k ON k.mu_id = mc.mu_id"
            " WHERE mc.completed_at IS NOT NULL"
        )
        params: tuple = ()
        if since_iso:
            sql += " AND mc.completed_at >= ?"
            params = (since_iso,)
        sql += " GROUP BY mc.for_country, mc.mu_id"
        rows: list[dict] = []
        async with self._conn.execute(sql, params) as cur:
            async for r in cur:
                rows.append({
                    "payer": r[0], "mu_id": r[1], "mu_name": r[2] or r[1], "mu_country": r[3],
                    "avatar_url": r[4], "contracts": r[5], "money": float(r[6]), "damage": float(r[7]),
                })
        return rows

    async def insert_country_transfers(
        self, rows: list[tuple[str, str, str, float, str]]
    ) -> int:
        """rows: (event_id, from_country, to_country, money, created_at). Returns new rows."""
        before = self._conn.total_changes
        await self._conn.executemany(
            "INSERT OR IGNORE INTO country_money_transfers"
            " (event_id, from_country, to_country, money, created_at) VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        await self._conn.commit()
        return self._conn.total_changes - before

    async def get_latest_country_transfer_at(self) -> Optional[str]:
        async with self._conn.execute("SELECT MAX(created_at) FROM country_money_transfers") as cur:
            row = await cur.fetchone()
        return row[0] if row and row[0] else None

    async def get_country_transfer_totals(self, since_iso: Optional[str]) -> tuple[list[dict], Optional[str]]:
        """Transfers since *since_iso* summed per (from, to), plus the oldest transfer on file."""
        sql = ("SELECT from_country, to_country, COUNT(*), SUM(money) FROM country_money_transfers")
        params: tuple = ()
        if since_iso:
            sql += " WHERE created_at >= ?"
            params = (since_iso,)
        sql += " GROUP BY from_country, to_country"
        rows: list[dict] = []
        async with self._conn.execute(sql, params) as cur:
            async for r in cur:
                rows.append({"from": r[0], "to": r[1], "transfers": r[2], "money": float(r[3] or 0)})
        async with self._conn.execute("SELECT MIN(created_at) FROM country_money_transfers") as cur:
            row = await cur.fetchone()
        return rows, (row[0] if row and row[0] else None)

    # ------------------------------------------------------------------ #
    # Bounty per battle and country (see bounty_battles in schema.sql)
    # ------------------------------------------------------------------ #

    async def get_bounty_battle_states(self, battle_ids: list[str]) -> dict[str, int]:
        """battle_id -> final flag for the battles already stored."""
        states: dict[str, int] = {}
        for i in range(0, len(battle_ids), 500):
            chunk = battle_ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            async with self._conn.execute(
                f"SELECT battle_id, final FROM bounty_battles WHERE battle_id IN ({marks})", chunk
            ) as cur:
                async for bid, final in cur:
                    states[bid] = final
        return states

    async def get_completed_contract_money(self, battle_id: str) -> dict[tuple[str, str], float]:
        """(side, MU country) -> budget of the completed contracts in this battle."""
        out: dict[tuple[str, str], float] = {}
        async with self._conn.execute(
            "SELECT mc.for_country_side, k.country_id, COALESCE(SUM(mc.budget), 0)"
            "  FROM mercenary_contracts mc LEFT JOIN known_mus k ON k.mu_id = mc.mu_id"
            " WHERE mc.battle_id = ? AND mc.completed_at IS NOT NULL"
            " GROUP BY mc.for_country_side, k.country_id",
            (battle_id,),
        ) as cur:
            async for side, country, money in cur:
                if country:
                    out[(side, country)] = float(money)
        return out

    async def save_battle_country_money(
        self, battle_id: str, battle_at: str, attacker_country: Optional[str],
        defender_country: Optional[str], final: bool, rows: list[tuple[str, str, float]],
        mu_rows: Optional[list[tuple[str, str, float]]] = None,
    ) -> None:
        """rows: (side, country_id, money).  Replaces the stored figures of a
        battle.  contract_money never goes down: contract rows are pruned after a
        while, and a refresh must not turn their money back into bounty."""
        contract = await self.get_completed_contract_money(battle_id)
        old: dict[tuple[str, str], float] = {}
        async with self._conn.execute(
            "SELECT side, country_id, contract_money FROM battle_country_money WHERE battle_id = ?",
            (battle_id,),
        ) as cur:
            async for side, country, cm in cur:
                old[(side, country)] = float(cm)
        await self._conn.execute("DELETE FROM battle_country_money WHERE battle_id = ?", (battle_id,))
        await self._conn.executemany(
            "INSERT INTO battle_country_money (battle_id, side, country_id, money, contract_money)"
            " VALUES (?, ?, ?, ?, ?)",
            [
                (battle_id, side, country, money,
                 min(money, max(contract.get((side, country), 0.0), old.get((side, country), 0.0))))
                for side, country, money in rows
            ],
        )
        if mu_rows is not None:
            by_mu: dict[tuple[str, str], float] = {}
            async with self._conn.execute(
                "SELECT for_country_side, mu_id, COALESCE(SUM(budget), 0) FROM mercenary_contracts"
                " WHERE battle_id = ? AND completed_at IS NOT NULL GROUP BY for_country_side, mu_id",
                (battle_id,),
            ) as cur:
                async for side, mu_id, money in cur:
                    by_mu[(side, mu_id)] = float(money)
            old_mu: dict[tuple[str, str], float] = {}
            async with self._conn.execute(
                "SELECT side, mu_id, contract_money FROM battle_mu_money WHERE battle_id = ?", (battle_id,)
            ) as cur:
                async for side, mu_id, cm in cur:
                    old_mu[(side, mu_id)] = float(cm)
            await self._conn.execute("DELETE FROM battle_mu_money WHERE battle_id = ?", (battle_id,))
            kept = []
            for side, mu_id, money in mu_rows:
                cm = min(money, max(by_mu.get((side, mu_id), 0.0), old_mu.get((side, mu_id), 0.0)))
                if money - cm > 0.005:
                    kept.append((battle_id, side, mu_id, money, cm))
            await self._conn.executemany(
                "INSERT INTO battle_mu_money (battle_id, side, mu_id, money, contract_money)"
                " VALUES (?, ?, ?, ?, ?)", kept,
            )
        await self._conn.execute(
            "INSERT INTO bounty_battles (battle_id, battle_at, attacker_country, defender_country, final)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(battle_id) DO UPDATE SET battle_at = excluded.battle_at,"
            "   attacker_country = excluded.attacker_country,"
            "   defender_country = excluded.defender_country, final = excluded.final",
            (battle_id, battle_at, attacker_country, defender_country, 1 if final else 0),
        )
        await self._conn.commit()

    async def get_country_bounty_totals(self, since_iso: Optional[str]) -> tuple[list[dict], Optional[str]]:
        """Bounty (money minus contract money) since *since_iso*, summed per
        (country whose side paid it, country whose player earned it), plus the
        oldest battle on file."""
        sql = (
            "SELECT CASE m.side WHEN 'attacker' THEN b.attacker_country ELSE b.defender_country END,"
            "       m.country_id, COUNT(DISTINCT m.battle_id), SUM(MAX(m.money - m.contract_money, 0))"
            "  FROM battle_country_money m JOIN bounty_battles b ON b.battle_id = m.battle_id"
        )
        params: tuple = ()
        if since_iso:
            sql += " WHERE b.battle_at >= ?"
            params = (since_iso,)
        sql += " GROUP BY 1, 2"
        rows: list[dict] = []
        async with self._conn.execute(sql, params) as cur:
            async for payer, earner, battles, money in cur:
                if money and money > 0:
                    rows.append({"payer": payer, "earner": earner, "battles": battles, "money": float(money)})
        async with self._conn.execute("SELECT MIN(battle_at) FROM bounty_battles") as cur:
            row = await cur.fetchone()
        return rows, (row[0] if row and row[0] else None)

    async def reset_bounty_final(self) -> None:
        """Mark every stored battle as not final so the next pass reads it again."""
        await self._conn.execute("UPDATE bounty_battles SET final = 0")
        await self._conn.commit()

    async def get_bounty_top_mus(
        self, since_iso: Optional[str], payer: str, earner: str, limit: int = 10
    ) -> list[dict]:
        """Top MUs of country *earner* by bounty in battle sides owned by *payer*."""
        sql = (
            "SELECT m.mu_id, k.mu_name, k.avatar_url, COUNT(DISTINCT m.battle_id),"
            "       SUM(m.money - m.contract_money) AS bounty"
            "  FROM battle_mu_money m"
            "  JOIN bounty_battles b ON b.battle_id = m.battle_id"
            "  JOIN known_mus k ON k.mu_id = m.mu_id"
            " WHERE k.country_id = ?"
            "   AND CASE m.side WHEN 'attacker' THEN b.attacker_country ELSE b.defender_country END = ?"
        )
        params: list = [earner, payer]
        if since_iso:
            sql += " AND b.battle_at >= ?"
            params.append(since_iso)
        sql += " GROUP BY m.mu_id ORDER BY bounty DESC LIMIT ?"
        params.append(limit)
        out: list[dict] = []
        async with self._conn.execute(sql, params) as cur:
            async for mu_id, name, avatar, battles, money in cur:
                out.append({"id": mu_id, "name": name or mu_id, "avatar_url": avatar,
                            "battles": battles, "money": float(money)})
        return out

    async def get_country_transfers_between(
        self, since_iso: Optional[str], sender: str, receiver: str, limit: int = 12
    ) -> tuple[list[dict], int, float]:
        """The latest transfers from *sender* to *receiver* since *since_iso*, plus
        how many there are and their sum."""
        where = "from_country = ? AND to_country = ?"
        params: list = [sender, receiver]
        if since_iso:
            where += " AND created_at >= ?"
            params.append(since_iso)
        async with self._conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM(money), 0) FROM country_money_transfers WHERE {where}", params
        ) as cur:
            count, total = await cur.fetchone()
        rows: list[dict] = []
        async with self._conn.execute(
            f"SELECT created_at, money FROM country_money_transfers WHERE {where}"
            " ORDER BY created_at DESC LIMIT ?", params + [limit],
        ) as cur:
            async for at, money in cur:
                rows.append({"at": at, "money": float(money)})
        return rows, count, float(total)
