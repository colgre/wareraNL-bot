"""
/oliegebruik command — show hourly oil usage by active NL bunkers and bases.

Two region-scoped upgrade types share this maintenance formula: ``bunker``
(defenseBonus) and ``base`` — a military base, attackBonus — confirmed via
``gameConfig.getGameConfig().upgradesConfig`` to have byte-for-byte identical
``maintenanceCostCountryDevScale`` / ``minimumMaintenanceCost`` tables per
level as bunkers. A third candidate, ``headquarters``, turned out to be scoped
to a military unit (``mu``), not a region — passing it a ``regionId`` returns
nothing — so it's out of scope for a per-region oil report.

Oil maintenance cost formula (per structure per hour), matching the game's
own frontend (found in the live JS bundle, confirmed against Nigeria's
in-game level-4 bunker tooltip: "Rate 32% of country development, Minimum
10, Hourly maintenance 464"):

    cost = max(minimumMaintenanceCost, floor(maintenanceCostCountryDevScale * averageDevelopment))

``averageDevelopment`` comes from ``country.getCountryById`` (1452.68 →
0.32 × 1452.68 = 464.86 → 464). Earlier versions used ``currentDevelopment``
and subtracted the minimum back off, which matched the old in-game tooltip
("4% of country development, minus 1 oil") but not the current one: the game
changed the rule, so the minimum is now a plain floor, nothing is subtracted,
the result is floored rather than rounded, and the development figure is the
average, not the current one.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timezone

import discord
from discord.ext import commands
from discord.ext.commands import Context

from cogs.commands._base import CommandCogBase

logger = logging.getLogger("discord_bot")

# (scale, minimum_cost) — mirrors upgradesConfig.{bunker,base}.levels[n]
# .maintenanceCostCountryDevScale / .minimumMaintenanceCost. Both upgrade
# types share this exact table (verified live against gameConfig).
_OIL_UPGRADE_LEVELS: dict[int, tuple[float, int]] = {
    1: (0.04, 1),
    2: (0.08, 2),
    3: (0.16, 5),
    4: (0.32, 10),
    5: (0.64, 25),
}

# upgradeType (API) -> (Dutch label, emoji)
_OIL_UPGRADE_TYPES: dict[str, tuple[str, str]] = {
    "bunker": ("Bunker", "🛢️"),
    "base": ("Militaire basis", "⚔️"),
}


def _unwrap(resp) -> dict | list | None:
    if isinstance(resp, dict):
        return resp.get("result", {}).get("data", resp)
    return resp


def _oil_cost_per_hour(level: int, development: float) -> float:
    """Return the hourly oil cost for a single active structure of the given level.

    ``development`` is the country's ``averageDevelopment``; see the module
    docstring for the formula's source.
    """
    if level not in _OIL_UPGRADE_LEVELS:
        return 0.0
    scale, minimum = _OIL_UPGRADE_LEVELS[level]
    return float(max(minimum, math.floor(scale * development)))


class OliegebruikCog(CommandCogBase, name="oliegebruik"):
    """Oil usage command for NL active bunkers and military bases."""

    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(
        name="oliegebruik",
        description="Toon het huidige olieverbruik van actieve Nederlandse bunkers en militaire bases.",
    )
    async def oliegebruik(self, ctx: Context) -> None:
        if not self._client or self._client.is_available is False:
            await self._send_api_offline(ctx)
            return

        await ctx.defer()

        nl_country_id: str = self.config.get("nl_country_id", "")
        if not nl_country_id:
            await ctx.send("❌ `nl_country_id` niet geconfigureerd.", ephemeral=True)
            return

        # 1. Fetch NL country data (development)
        try:
            country_resp = await asyncio.wait_for(
                self._client.post(
                    "/country.getCountryById",
                    json={"countryId": nl_country_id},
                ),
                timeout=30.0,
            )
        except Exception as exc:
            logger.error("oliegebruik: failed to fetch country: %s", exc)
            await ctx.send("❌ Fout bij ophalen van landsdata.", ephemeral=True)
            return

        country_data = _unwrap(country_resp)
        if not isinstance(country_data, dict):
            await ctx.send("❌ Onverwacht antwoord van country API.", ephemeral=True)
            return

        development: float = float(country_data.get("averageDevelopment") or 0)
        if development <= 0:
            logger.error(
                "oliegebruik: averageDevelopment missing/zero in country payload "
                "(keys=%s)",
                sorted(country_data.keys()),
            )
            await ctx.send("❌ Ontwikkeling van Nederland kon niet worden bepaald.", ephemeral=True)
            return

        # 2. Fetch all regions and find NL-owned ones
        try:
            regions_resp = await asyncio.wait_for(
                self._client.get("/region.getRegionsObject"),
                timeout=60.0,
            )
        except Exception as exc:
            logger.error("oliegebruik: failed to fetch regions: %s", exc)
            await ctx.send("❌ Fout bij ophalen van regio's.", ephemeral=True)
            return

        regions_data = _unwrap(regions_resp)
        if not isinstance(regions_data, dict):
            await ctx.send("❌ Onverwacht antwoord van regio API.", ephemeral=True)
            return

        nl_region_ids: list[tuple[str, str]] = []  # (region_id, region_name)
        for rid, robj in regions_data.items():
            if isinstance(robj, dict) and robj.get("country") == nl_country_id:
                nl_region_ids.append((rid, robj.get("name") or rid))

        if not nl_region_ids:
            await ctx.send("Geen regio's gevonden die door Nederland worden bezit.")
            return

        # 3. Fetch bunker + base status for each NL region
        import aiohttp as _aiohttp

        async def _fetch_upgrade(
            upgrade_type: str, region_id: str, region_name: str
        ) -> dict | None:
            try:
                resp = await asyncio.wait_for(
                    self._client.post(
                        "/upgrade.getUpgradeByTypeAndEntity",
                        json={"upgradeType": upgrade_type, "regionId": region_id},
                    ),
                    timeout=30.0,
                )
                return _unwrap(resp)
            except _aiohttp.ClientResponseError as exc:
                if exc.status == 404:
                    return {}
                logger.warning(
                    "oliegebruik: %s fetch failed for %s: %s", upgrade_type, region_name, exc
                )
                return None
            except Exception as exc:
                logger.warning(
                    "oliegebruik: %s fetch failed for %s: %s", upgrade_type, region_name, exc
                )
                return None

        fetch_jobs = [
            (upgrade_type, rid, rname)
            for upgrade_type in _OIL_UPGRADE_TYPES
            for rid, rname in nl_region_ids
        ]
        results = await asyncio.gather(
            *[_fetch_upgrade(ut, rid, rname) for ut, rid, rname in fetch_jobs]
        )

        # 4. Calculate oil usage for active bunkers + bases
        # (region_name, upgrade_type, level, hourly_cost)
        active: list[tuple[str, str, int, float]] = []

        for (upgrade_type, _rid, rname), data in zip(fetch_jobs, results):
            if not isinstance(data, dict) or not data:
                continue
            status = (data.get("status") or "").lower()
            level = data.get("level") or 0
            if status == "active" and level > 0:
                cost = _oil_cost_per_hour(level, development)
                active.append((rname, upgrade_type, level, cost))

        active.sort(key=lambda t: (-t[3], t[0]))

        total_per_hour = sum(c for _, _, _, c in active)
        subtotals: dict[str, float] = {
            ut: sum(c for _, u, _, c in active if u == ut) for ut in _OIL_UPGRADE_TYPES
        }

        # 5. Build embed
        embed = discord.Embed(
            title="🛢️ Olieverbruik actieve bunkers & bases",
            colour=discord.Colour.from_str(
                self.config.get("colors", {}).get("primary", "0xffb612")
            ),
            timestamp=datetime.now(timezone.utc),
        )

        subtotal_lines = "\n".join(
            f"{emoji} {label}: `{subtotals[ut]:.1f}` olie/uur"
            for ut, (label, emoji) in _OIL_UPGRADE_TYPES.items()
        )
        embed.add_field(
            name="⏱️ Verbruik per uur",
            value=f"**`{total_per_hour:.1f}` olie totaal**\n{subtotal_lines}",
            inline=False,
        )

        if active:
            lines = [
                f"{_OIL_UPGRADE_TYPES[ut][1]} **{name}** — {_OIL_UPGRADE_TYPES[ut][0]} "
                f"(niveau {lvl}) — `{cost:.1f}` olie/uur"
                for name, ut, lvl, cost in active
            ]
            # Split into chunks to avoid field value limit
            chunks: list[list[str]] = [[]]
            for line in lines:
                current_len = sum(len(ln) + 1 for ln in chunks[-1])
                if current_len + len(line) + 1 > 1000 and chunks[-1]:
                    chunks.append([])
                chunks[-1].append(line)
            for i, chunk in enumerate(chunks):
                name_label = "📋 Actieve structuren" if i == 0 else "​"
                embed.add_field(name=name_label, value="\n".join(chunk), inline=False)
        else:
            embed.add_field(
                name="📋 Actieve structuren",
                value="_Geen actieve bunkers of bases gevonden._",
                inline=False,
            )

        # 6. Projection table
        if total_per_hour > 0:
            h12 = total_per_hour * 12
            h24 = total_per_hour * 24
            d7  = total_per_hour * 24 * 7
            embed.add_field(
                name="📊 Benodigde olie",
                value=(
                    f"**12 uur** — `{h12:.1f}` olie\n"
                    f"**24 uur** — `{h24:.1f}` olie\n"
                    f"**7 dagen** — `{d7:.1f}` olie"
                ),
                inline=False,
            )

        await ctx.send(embed=embed)


async def setup(bot) -> None:
    await bot.add_cog(OliegebruikCog(bot))
