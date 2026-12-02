"""Background task: DM people shortly before a battle round ends.

The website's loot page lets a (whitelisted) visitor press 🔔 on a battle. That
writes a row to ``loot_round_alerts`` (see ``services/db/loot_alerts.py``). This
task checks the pending rows every ``LOOT_ALERT_INTERVAL_S`` seconds: for each
battle it reads ``battle.getLiveBattleData`` and projects when the running round
ends (``services/round_timer.py``). Once that is ``LOOT_ALERT_LEAD_MIN`` minutes
(default 10) away or closer, the user gets one DM and the row is marked sent.

An alert belongs to the round that was running when it was created. If that
round has ended by the time the projection would have fired, the alert is
dropped without a DM.

Env (optional):
    LOOT_ALERT_INTERVAL_S   check interval, default 30
    LOOT_ALERT_LEAD_MIN     how long before the end to DM, default 10
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone

import discord
from discord.ext import tasks

from cogs.tasks._base import TaskCogBase
from services.round_timer import estimate_from_live, format_remaining

logger = logging.getLogger("discord_bot")

_FETCH_TIMEOUT_S = 15.0
_MAX_PARALLEL = 5


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _unwrap(resp):
    if isinstance(resp, dict):
        return resp.get("result", {}).get("data", resp)
    return resp


def build_embed(alert: dict, seconds_left: float, ends_at: datetime, colour: discord.Colour) -> discord.Embed:
    ts = int(ends_at.timestamp())
    lines = [
        f"**{alert['title'] or 'Battle'}**",
        f"The round ends {format_remaining(seconds_left)} from now (projected <t:{ts}:t>, <t:{ts}:R>).",
    ]
    if alert.get("note"):
        lines.append(alert["note"])
    lines.append(f"[Open the battle](https://app.warera.io/battle/{alert['battle_id']})")
    embed = discord.Embed(title="⏰ Round almost over", description="\n".join(lines), colour=colour)
    embed.set_footer(text="An estimate: it assumes the side with the most damage keeps winning ticks.")
    return embed


class LootAlertsTask(TaskCogBase, name="loot_alerts"):
    def __init__(self, bot) -> None:
        self.bot = bot
        self._lead_s = _env_float("LOOT_ALERT_LEAD_MIN", 10.0) * 60
        self._interval = max(10.0, _env_float("LOOT_ALERT_INTERVAL_S", 30.0))
        self._dm_blocked: set[str] = set()
        self._last_prune = 0.0
        self.scan.change_interval(seconds=self._interval)
        self.scan.start()

    def cog_unload(self) -> None:
        self.scan.cancel()

    @tasks.loop(seconds=30)
    async def scan(self) -> None:
        # Never let one bad cycle kill the loop (discord.py stops a loop on an unhandled error).
        try:
            await self._scan_once()
        except Exception:
            logger.exception("[loot_alerts] scan failed")

    @scan.before_loop
    async def _before(self) -> None:
        await self._wait_for_services()

    async def _live_round(self, battle_id: str):
        """``(battle_is_active, round_dict)`` from battle.getLiveBattleData, or None on failure."""
        try:
            raw = await asyncio.wait_for(
                self._client.get("/battle.getLiveBattleData",
                                 params={"input": json.dumps({"battleId": battle_id})}),
                timeout=_FETCH_TIMEOUT_S,
            )
        except Exception as exc:
            logger.debug("[loot_alerts] live data failed for %s: %s", battle_id, exc)
            return None
        data = _unwrap(raw)
        if not isinstance(data, dict):
            return None
        battle = data.get("battle") or {}
        return bool(battle.get("isActive")), (data.get("round") or {})

    async def _scan_once(self) -> None:
        db, client = self._db, self._client
        if db is None or client is None:
            return
        now_ts = asyncio.get_running_loop().time()
        if now_ts - self._last_prune > 3600:
            self._last_prune = now_ts
            await db.prune_loot_alerts()

        pending = await db.get_pending_loot_alerts()
        if not pending:
            return
        by_battle: dict[str, list[dict]] = {}
        for a in pending:
            by_battle.setdefault(a["battle_id"], []).append(a)

        sem = asyncio.Semaphore(_MAX_PARALLEL)

        async def handle(battle_id: str, alerts: list[dict]) -> None:
            async with sem:
                live = await self._live_round(battle_id)
            if live is None:
                return                      # API hiccup: try again next cycle
            active, rnd = live
            running_id = str(rnd.get("roundId") or "")
            for alert in alerts:
                if not active or not rnd.get("isActive") or running_id != alert["round_id"]:
                    # The round the user cared about is over: nothing left to warn about.
                    await db.delete_loot_alerts_for_round(alert["round_id"])
                    logger.info("[loot_alerts] round %s ended before the DM, alert dropped", alert["round_id"])
                    continue
                est = estimate_from_live(rnd)
                if est is None or est.seconds_left > self._lead_s:
                    continue
                await self._send(alert, est.seconds_left, est.ends_at)

        await asyncio.gather(*(handle(b, al) for b, al in by_battle.items()))

    async def _send(self, alert: dict, seconds_left: float, ends_at: datetime) -> None:
        uid = alert["discord_user_id"]
        embed = build_embed(alert, seconds_left, ends_at, self._embed_colour("warning"))
        try:
            user = await self.bot.fetch_user(int(uid))
            await user.send(embed=embed)
            logger.info("[loot_alerts] DM sent to %s for battle %s", uid, alert["battle_id"])
        except (discord.Forbidden, discord.NotFound):
            if uid not in self._dm_blocked:
                logger.warning("[loot_alerts] cannot DM user %s (DMs closed, no server shared with the bot, or unknown user)", uid)
                self._dm_blocked.add(uid)
        except (discord.HTTPException, ValueError) as exc:
            logger.error("[loot_alerts] DM to %s failed: %s", uid, exc)
            return                           # transient: keep the alert, retry next cycle
        # Sent, or impossible to send: either way do not try again.
        await self._db.mark_loot_alert_sent(uid, alert["round_id"])


async def setup(bot) -> None:
    await bot.add_cog(LootAlertsTask(bot))
