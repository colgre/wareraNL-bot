"""Background task: fetch weekly battle damage for all NL citizens, store in DB.

Runs every hour.  Calls the global weeklyUserDamages ranking once, then
cross-references with the NL citizen IDs stored in citizen_levels.  Any
citizen that appears in the ranking gets their damage upserted.  Citizens with
no damage this week are set to 0 so they still appear (at the bottom) in the
command output.

On deployments where the standalone data-fetcher isn't running (e.g. the
production/staging droplets, which only run the Discord bot process), this
task is also the sole source of ``citizen_daily_damage`` /
``citizen_weekly_damage_history`` — the tables /dailydmg reads. It therefore
mirrors ``services/full_fetcher.py``'s ``fetch_weekly_damages`` and feeds the
same global ranking reading into ``Database.apply_weekly_damage_snapshot``,
tagging every player (not just NL ones) via ``citizen_levels``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from discord.ext import tasks

from cogs.tasks._base import TaskCogBase
from cogs.tasks.war_guild_divisions import DIVISION_MUS
from services.game_time import (
    game_day,
    game_week_start,
    in_week_rollover,
    is_day_opening,
)
from services.weekly_ranking import fetch_weekly_damage_ranking

logger = logging.getLogger("discord_bot")

# Wait this long after services are ready before the first run, so the citizen
# refresh task has time to populate citizen_levels first.
_STARTUP_DELAY_S = 180  # 3 minutes


def _entry_user_id(entry: dict) -> Optional[str]:
    """Extract the user ID from a ranking entry.

    The 'user' field is the citizen's account ID; '_id' is the ranking
    record's own ID — we prefer 'user' so we get the citizen's ID.
    """
    # Prefer the citizen reference field over the entry's own _id
    user = entry.get("user")
    if isinstance(user, str) and user:
        return user
    if isinstance(user, dict):
        for key in ("_id", "id", "userId"):
            v = user.get(key)
            if v:
                return str(v)
    for key in ("userId", "citizenId", "id", "_id"):
        v = entry.get(key)
        if v:
            return str(v)
    return None


def _entry_username(entry: dict) -> Optional[str]:
    """Extract a human-readable username from a ranking entry."""
    for key in ("username", "name", "citizenName"):
        v = entry.get(key)
        if isinstance(v, str) and v:
            return v
    user = entry.get("user")
    if isinstance(user, dict):
        for key in ("username", "name"):
            v = user.get(key)
            if isinstance(v, str) and v:
                return v
    return None


def _entry_damage(entry: dict) -> float:
    """Extract the weekly damage value from a ranking entry."""
    for key in (
        "value",
        "damage",
        "totalDamage",
        "weeklyDamage",
        "weeklyBattleDamage",
        "amount",
    ):
        v = entry.get(key)
        if isinstance(v, (int, float)):
            return float(v)
    return 0.0


class DamageTasks(TaskCogBase, name="damage_tasks"):
    def __init__(self, bot) -> None:
        self.bot = bot

    def cog_load(self) -> None:
        self.weekly_damage_refresh.start()

    def cog_unload(self) -> None:
        self.weekly_damage_refresh.cancel()

    @tasks.loop(hours=1)
    async def weekly_damage_refresh(self) -> None:
        if not self._client or not self._db:
            return
        # services/full_fetcher.py now owns weekly damage: it snapshots the
        # same ranking for every country and also writes the weekly-history and
        # derived daily-damage tables.  Only fall back to this NL-only refresh
        # when the fetcher isn't running on this deployment.
        try:
            last = await self._db.get_poll_state("weekly_damage_fetcher_last_run")
            if last:
                age_h = (
                    datetime.now(timezone.utc) - datetime.fromisoformat(last)
                ).total_seconds() / 3600
                if age_h < 3:
                    logger.debug(
                        "weekly_damage_refresh: skipping — full_fetcher ran %.1fh ago",
                        age_h,
                    )
                    return
        except Exception:
            logger.exception("weekly_damage_refresh: failed to read fetcher state")

        try:
            await self._run_damage_refresh()
        except Exception:
            logger.exception("weekly_damage_refresh: unexpected error")

    @weekly_damage_refresh.before_loop
    async def before_weekly_damage_refresh(self) -> None:
        await self._wait_for_services()
        # Give the citizen_refresh task time to populate citizen_levels.
        logger.info(
            "weekly_damage_refresh: waiting %ds before first run", _STARTUP_DELAY_S
        )
        await asyncio.sleep(_STARTUP_DELAY_S)

    async def run_damage_refresh_once(self) -> Optional[tuple[int, int]]:
        """Public entry point for manual triggers (e.g. /peil weekschade).

        Returns (updated, zeroed) counts, or None if nothing was written
        because the weekly counter has just reset.
        """
        return await self._run_damage_refresh()

    # ------------------------------------------------------------------ #

    async def _run_damage_refresh(self) -> Optional[tuple[int, int]]:
        nl_country_id = self.config.get("nl_country_id")
        if not nl_country_id:
            logger.warning("weekly_damage_refresh: nl_country_id not configured")
            return 0, 0

        logger.info("weekly_damage_refresh: starting")

        # ── 1. Fetch global weekly damage ranking ─────────────────────
        try:
            entries, complete, ranked_at = await fetch_weekly_damage_ranking(
                self._client
            )
        except Exception as exc:
            logger.warning("weekly_damage_refresh: API request failed: %s", exc)
            return 0, 0

        snap_now = datetime.now(timezone.utc)
        read_at = ranked_at or snap_now
        if in_week_rollover(read_at) or in_week_rollover(snap_now):
            logger.info("weekly_damage_refresh: skipped, weekly counter has just reset")
            return None

        logger.info(
            "weekly_damage_refresh: got %d global ranking entries", len(entries)
        )

        # Build lookup: user_id -> (damage, username) AND lowercase name -> damage
        ranking_map: dict[str, tuple[float, Optional[str]]] = {}
        ranking_by_name: dict[str, float] = {}
        for entry in entries:
            uid = _entry_user_id(entry)
            dmg = _entry_damage(entry)
            name = _entry_username(entry)
            if uid:
                ranking_map[uid] = (dmg, name)
            if name:
                ranking_by_name[name.lower()] = dmg

        logger.info(
            "weekly_damage_refresh: ranking_map has %d entries by ID, %d by name",
            len(ranking_map),
            len(ranking_by_name),
        )

        # ── 1b. Derive daily/weekly-history rows for every player ──────
        # (same as full_fetcher.fetch_weekly_damages) so /dailydmg has data
        # even when the standalone data-fetcher isn't running here.
        try:
            meta: dict[str, tuple] = {}
            async with self._db._conn.execute(
                "SELECT user_id, citizen_name, country_id, mu_id, mu_name FROM citizen_levels"
            ) as cur:
                async for row in cur:
                    meta[str(row[0])] = (row[1], row[2], row[3], row[4])

            snapshot_payload: list[dict] = []
            seen_uids: set[str] = set()
            for entry in entries:
                uid = _entry_user_id(entry)
                if not uid or uid in seen_uids:
                    continue
                seen_uids.add(uid)
                name, country_id, mu_id, mu_name = meta.get(
                    uid, (None, None, None, None)
                )
                snapshot_payload.append({
                    "user_id": uid,
                    "citizen_name": _entry_username(entry) or name,
                    "country_id": country_id,
                    "mu_id": mu_id,
                    "mu_name": mu_name,
                    "weekly_damage": _entry_damage(entry),
                })

            snap_counts = await self._db.apply_weekly_damage_snapshot(
                snapshot_payload,
                game_date=game_day(read_at),
                week_start=game_week_start(read_at),
                updated_at=snap_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                opens_day=is_day_opening(read_at),
            )
            logger.info(
                "weekly_damage_refresh: daily/weekly snapshot — %d players (day=%s, %d prior days closed)",
                snap_counts.get("weekly", 0),
                game_day(read_at),
                snap_counts.get("closed", 0),
            )
        except Exception:
            logger.exception("weekly_damage_refresh: failed to apply daily/weekly snapshot")

        # ── 2. Get citizens from DB ───────────────────────────────────
        nl_citizens = await self._db.get_nl_citizen_ids(nl_country_id)
        if not nl_citizens:
            logger.warning("weekly_damage_refresh: no NL citizens in DB")
            return 0, 0

        # Also include non-NL members of Dutch MUs (e.g. players who switched country)
        nl_ids = {uid for uid, _ in nl_citizens}
        dutch_mu_names = [name for names in DIVISION_MUS.values() for name in names]
        du_mu_citizens = await self._db.get_citizens_in_mus(dutch_mu_names)
        extra = [(uid, name, cid) for uid, name, cid in du_mu_citizens if uid not in nl_ids]
        if extra:
            logger.info(
                "weekly_damage_refresh: %d non-NL citizens in Dutch MUs added to tracking",
                len(extra),
            )

        # Merge: NL citizens stored with nl_country_id; others with their own country_id
        all_citizens: list[tuple[str, str, str]] = [
            (uid, name, nl_country_id) for uid, name in nl_citizens
        ] + extra

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        updated = 0
        zeroed = 0

        for user_id, citizen_name, country_id in all_citizens:
            # Try ID match first, then fall back to case-insensitive name match
            if user_id in ranking_map:
                dmg, api_name = ranking_map[user_id]
                resolved_name = api_name or citizen_name
            elif citizen_name and citizen_name.lower() in ranking_by_name:
                dmg = ranking_by_name[citizen_name.lower()]
                resolved_name = citizen_name
            elif not complete:
                continue    # unknown, not zero
            else:
                await self._db.upsert_weekly_damage(
                    user_id=user_id,
                    citizen_name=citizen_name,
                    country_id=country_id,
                    weekly_damage=0.0,
                    updated_at=now_str,
                )
                zeroed += 1
                continue

            await self._db.upsert_weekly_damage(
                user_id=user_id,
                citizen_name=resolved_name,
                country_id=country_id,
                weekly_damage=dmg,
                updated_at=now_str,
            )
            updated += 1

        await self._db.flush_weekly_damages()
        logger.info(
            "weekly_damage_refresh: done — %d with damage, %d at zero",
            updated,
            zeroed,
        )
        return updated, zeroed


async def setup(bot) -> None:
    """Add the DamageTasks cog to the bot."""
    await bot.add_cog(DamageTasks(bot))
