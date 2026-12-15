"""/bountyping — ping an MU channel when a bounty lands on a side with our order.

Run ``/bountyping instellen`` in a channel inside a war-guild MU category.  The
bot then watches every active battle and posts here (pinging the "Bounty" role,
which members get with a button, see ``cogs/tasks/order_alert_roles.py``) when a
bounty of at least ``min_bounty`` CC per 1M damage is set on a side where the
country (Nederland) and/or the MU has an order, depending on what was chosen.  Which MU the channel belongs to comes from the category link
the war guild already keeps (``war_mu_roles``, role_type "category").

Like the main bounty alerts (``cogs/tasks/bounty.py``) it announces a bounty
once, edits the message when the rate changes (no second ping), and removes it
(un-pinging first) when the bounty runs out or the battle ends.  It does not
announce new bounties whose pool is under 100 CC, nor on a side where the MU gets
less damage bonus than the channel asked for (``min_schadebonus``, default 50, see
``services/damage_bonus.py``).

Battle sides carry ``countryOrders`` / ``muOrders`` (id lists) and
``moneyPer1kDamages`` / ``moneyPool`` / ``moneyPoolTotal`` / ``bountyEffectiveAt``.
A side keeps its rate after the pool is spent, so a bounty only counts while
there is pool left (or it has not started yet).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import discord
from discord import app_commands
from discord.ext import tasks

from cogs.tasks._base import TaskCogBase
from cogs.tasks.bounty import _BATTLE_URL, _unping_and_delete
from services.damage_bonus import (
    DamageBonusEstimator,
    bonus_ok,
    bonus_requirement,
    min_bonus,
    safe_estimate,
)
from services.order_alerts import (
    RATE_EPSILON,
    NameCache,
    alert_roles,
    describe_order_sources,
    mentions,
    mu_for_channel,
    order_names,
    rate_suggestions,
    side_has_order,
    unwrap,
)

logger = logging.getLogger("discord_bot")

_MIN_NEW_POOL = 100.0        # CC; new bounties with a smaller pool are ignored
_REPOST_RATE_STEP = 1.0      # edit the message when the rate moved by this much (CC / 1M)
_SIDES = (("atk", "attacker"), ("dfn", "defender"))
_SIDE_NAMES = dict(_SIDES)


@dataclass(frozen=True)
class SideBounty:
    rate_per_1m: float
    pool: float
    pending_until: float | None  # unix ts when it becomes payable, if not yet


def parse_side_bounty(side: dict, now_ts: float) -> SideBounty | None:
    """The live bounty on a battle side, or None.

    ``moneyPer1kDamages`` stays on a side after its pool is spent, so a rate
    alone is not a bounty: it needs pool left, or a start time still ahead.
    """
    rate = float(side.get("moneyPer1kDamages") or 0) * 1000
    if rate <= 0:
        return None
    pool = float(side.get("moneyPool") or 0)
    total = float(side.get("moneyPoolTotal") or 0)

    pending_until: float | None = None
    eff = side.get("bountyEffectiveAt")
    if isinstance(eff, str):
        try:
            ts = datetime.fromisoformat(eff.replace("Z", "+00:00")).timestamp()
            if ts > now_ts:
                pending_until = ts
        except ValueError:
            pass

    if pending_until is not None:
        pool = max(pool, total)  # not paying out yet, so the pool may still read 0
    if pool <= 0:
        return None
    return SideBounty(round(rate, 4), pool, pending_until)


def wanted_alerts(
    sub: dict, battles: list[dict], nl_country_id: str, now_ts: float
) -> dict[tuple[str, str], tuple[dict, SideBounty, dict]]:
    """``{(battle_id, side_key): (battle, bounty, side)}`` that qualify for *sub*.

    Includes bounties below the new-alert pool minimum; the caller applies that
    only to alerts that were not announced yet.
    """
    wanted: dict[tuple[str, str], tuple[dict, SideBounty, dict]] = {}
    for battle in battles:
        battle_id = str(battle.get("_id") or "")
        if not battle_id:
            continue
        for key, name in _SIDES:
            side = battle.get(name) or {}
            bounty = parse_side_bounty(side, now_ts)
            if bounty is None or bounty.rate_per_1m < sub["min_per_1m"] - RATE_EPSILON:
                continue
            if side_has_order(sub, side, nl_country_id):
                wanted[(battle_id, key)] = (battle, bounty, side)
    return wanted


class BountyOrderAlerts(TaskCogBase, name="bounty_order_alerts"):
    """Order-aware bounty pings per MU channel."""

    bountyping = app_commands.Group(
        name="bountyping",
        description="Ping dit MU-kanaal bij een bounty op een kant waar een order op staat.",
        guild_only=True,
    )

    _tables_ready = False

    def __init__(self, bot) -> None:
        self.bot = bot
        self._names = NameCache()
        self._bonus = DamageBonusEstimator(lambda: self._client)

    def cog_load(self) -> None:
        self.poll.start()

    def cog_unload(self) -> None:
        self.poll.cancel()

    # ── Commands ─────────────────────────────────────────────────────────────

    @bountyping.command(
        name="instellen",
        description="Meld in dit kanaal bounties op een kant waar jullie land en/of MU een order heeft.",
    )
    @app_commands.describe(
        land_order="Melden als Nederland een order op die kant heeft",
        mu_order="Melden als jullie MU een order op die kant heeft",
        min_schadebonus="Minimale schadebonus van de MU in % (standaard 50, 0 = altijd melden)",
        min_bounty="Minimale bounty in CC per 1M schade (bijv. 50)",
    )
    @app_commands.autocomplete(min_bounty=rate_suggestions)
    async def instellen(
        self,
        interaction: discord.Interaction,
        land_order: bool,
        mu_order: bool,
        min_bounty: app_commands.Range[float, 0.01, 100000.0],
        min_schadebonus: Optional[app_commands.Range[float, 0.0, 300.0]] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if not (land_order or mu_order):
            await interaction.followup.send(
                "❌ Kies minstens één van `land_order` of `mu_order`.", ephemeral=True
            )
            return
        mu = await mu_for_channel(self._db, interaction.channel)
        if mu is None:
            await interaction.followup.send(
                "❌ Dit kanaal staat niet in een MU-categorie. Gebruik het commando in een "
                "kanaal van je eigen MU.",
                ephemeral=True,
            )
            return
        mu_id, mu_name = mu

        await self._db.upsert_bounty_order_sub(
            str(interaction.channel_id), str(interaction.guild_id), mu_id, mu_name,
            land_order, mu_order, float(min_bounty), str(interaction.user.id),
            min_bonus=min_schadebonus,
        )
        roles = await alert_roles(interaction.guild, self._db, "bounty", float(min_bounty))
        await interaction.followup.send(
            f"✅ Ingesteld voor **{mu_name}**.\n{self._describe(land_order, mu_order, min_bounty, min_schadebonus)}\n"
            + (
                "Ik ping de Bounty-rollen tot en met de hoogte van de bounty; leden kiezen zelf "
                "vanaf welke waarde met de knoppen in het meldingen-kanaal."
                if roles
                else "⚠️ De Bounty-rollen bestaan nog niet, dus ik meld zonder ping. "
                "Een beheerder maakt ze aan met `/meldingrollen`."
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @bountyping.command(name="status", description="Toon de bountymelding van dit kanaal.")
    async def status(self, interaction: discord.Interaction) -> None:
        subs = await self._db.get_bounty_order_subs(str(interaction.channel_id)) if self._db else []
        if not subs:
            await interaction.response.send_message(
                "Er staat hier geen bountymelding aan. Zet hem aan met `/bountyping instellen`.",
                ephemeral=True,
            )
            return
        s = subs[0]
        await interaction.response.send_message(
            f"**{s['mu_name']}**\n{self._describe(s['country_order'], s['mu_order'], s['min_per_1m'], s['min_bonus'])}",
            ephemeral=True,
        )

    @bountyping.command(name="stoppen", description="Zet de bountymelding van dit kanaal uit.")
    async def stoppen(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if not self._db or not await self._db.delete_bounty_order_sub(str(interaction.channel_id)):
            await interaction.followup.send("Er stond hier geen bountymelding aan.", ephemeral=True)
            return
        await self._clear_posts(interaction.channel)
        await interaction.followup.send("✅ Bountymelding uitgezet.", ephemeral=True)

    def _describe(
        self, country_order: bool, mu_order: bool, min_bounty: float, needed_bonus: float | None
    ) -> str:
        return (
            f"Melding bij een bounty van minimaal **{min_bounty:g} CC per 1M** op een kant "
            f"waar {describe_order_sources(country_order, mu_order)} een order heeft."
            f"{bonus_requirement(min_bonus(self.config, needed_bonus))}"
        )

    # ── Poll loop ────────────────────────────────────────────────────────────

    @tasks.loop(minutes=1)
    async def poll(self) -> None:
        if not self._client or not self._db:
            return
        try:
            await self._run_poll()
        except Exception:
            logger.exception("bounty_orders: poll failed")

    @poll.before_loop
    async def _before_poll(self) -> None:
        await self._wait_for_services()

    async def _run_poll(self) -> None:
        # Here rather than in before_loop: an error there (the database is often
        # locked right after start-up) would end the loop for good, unlogged.
        if not self._tables_ready:
            await self._db.ensure_bounty_order_tables()
            self._tables_ready = True
        subs = await self._db.get_bounty_order_subs()
        if not subs:
            return
        try:
            resp = await self._client.get(
                "/battle.getBattles",
                params={"input": json.dumps({"isActive": True, "limit": 100})},
            )
        except Exception as exc:
            logger.warning("bounty_orders: failed to fetch battles: %s", exc)
            return  # keep existing messages; an API error must not clear them
        data = unwrap(resp)
        battles = data.get("items") if isinstance(data, dict) else data
        if not isinstance(battles, list):
            return
        battles = [b for b in battles if isinstance(b, dict)]

        nl_country_id = str(self.config.get("nl_country_id") or "")
        now_ts = time.time()
        for sub in subs:
            try:
                await self._sync_channel(sub, battles, nl_country_id, now_ts)
            except Exception:
                logger.exception("bounty_orders: sync failed for channel %s", sub["channel_id"])

    async def _sync_channel(
        self, sub: dict, battles: list[dict], nl_country_id: str, now_ts: float
    ) -> None:
        channel = self.bot.get_channel(int(sub["channel_id"]))
        if channel is None:
            return
        wanted = wanted_alerts(sub, battles, nl_country_id, now_ts)
        posts = await self._db.get_bounty_order_posts(sub["channel_id"])

        # Remove what is no longer relevant (bounty spent/withdrawn, battle over, ...).
        for key, (_rate, message_id) in posts.items():
            if key not in wanted:
                await self._remove_post(channel, sub["channel_id"], key, message_id)

        for key, (battle, bounty, side) in wanted.items():
            previous = posts.get(key)
            if previous is None:
                if bounty.pool < _MIN_NEW_POOL:
                    continue
                if not await bonus_ok(self._bonus, min_bonus(self.config, sub["min_bonus"]), sub["mu_id"], battle, _SIDE_NAMES[key[1]]):
                    continue  # not stored, so it is announced if the bonus rises later
                await self._announce(channel, sub, key, battle, bounty, side)
            elif previous[1] is not None and abs(previous[0] - bounty.rate_per_1m) >= _REPOST_RATE_STEP:
                await self._update(channel, sub, key, battle, bounty, side, previous[1])

    # ── Messages ─────────────────────────────────────────────────────────────

    async def _build(
        self, channel, sub: dict, key: tuple[str, str], battle: dict, bounty: SideBounty, side: dict
    ) -> tuple[discord.Embed, str | None]:
        await self._names.refresh(self._client)
        battle_id, side_key = key
        att, dfn = battle.get("attacker") or {}, battle.get("defender") or {}

        cname = lambda s: self._names.country(s.get("country"))  # noqa: E731
        region = self._names.region(dfn.get("region") or att.get("region") or battle.get("region"))
        orders = order_names(sub, side, str(self.config.get("nl_country_id") or ""))
        lines = []
        if region:
            lines.append(f"**Regio:** {region}")
        lines.append(f"**Onze kant:** {cname(side)} ({'aanvaller' if side_key == 'atk' else 'verdediger'})")
        lines.append(f"**Order van:** {', '.join(orders)}")
        lines.append(f"**Beloning:** {bounty.rate_per_1m:g} CC per 1M schade")
        lines.append(f"**Pool:** {bounty.pool:,.0f} CC")
        estimate = await safe_estimate(self._bonus, battle, _SIDE_NAMES[side_key], sub["mu_id"])
        if estimate is not None:
            lines.append(f"**Schadebonus MU:** ±{estimate.describe()}")
        pending = bounty.pending_until is not None
        if pending:
            lines.append(f"**Actief over:** <t:{int(bounty.pending_until)}:R>")

        embed = discord.Embed(
            title=f"{'⏳ Aankomende bounty' if pending else '💰 Bounty'} op onze kant: {cname(dfn)} vs {cname(att)}",
            description="\n".join(lines),
            url=_BATTLE_URL.format(battle_id=battle_id),
            colour=discord.Colour.orange() if pending else discord.Colour.gold(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text="WarEra — order-melding")

        roles = await alert_roles(channel.guild, self._db, "bounty", bounty.rate_per_1m)
        return embed, mentions(roles)

    async def _announce(self, channel, sub, key, battle, bounty, side) -> None:
        embed, mention = await self._build(channel, sub, key, battle, bounty, side)
        try:
            msg = await channel.send(
                content=mention,
                embed=embed,
                allowed_mentions=discord.AllowedMentions(roles=True, everyone=False, users=False),
            )
        except discord.HTTPException as exc:
            logger.warning("bounty_orders: send failed in %s: %s", channel.id, exc)
            return  # not stored, so the next poll tries again
        await self._db.set_bounty_order_post(
            sub["channel_id"], key[0], key[1], bounty.rate_per_1m, str(msg.id)
        )
        logger.info("bounty_orders: announced %s [%s] in %s", key[0], key[1], channel.id)

    async def _update(self, channel, sub, key, battle, bounty, side, message_id: str) -> None:
        embed, mention = await self._build(channel, sub, key, battle, bounty, side)
        try:
            # content is left out: editing it would not ping again anyway
            await channel.get_partial_message(int(message_id)).edit(embed=embed)
            new_id: str | None = message_id
        except discord.NotFound:
            new_id = None  # deleted by hand: stay quiet about this bounty
        except discord.HTTPException as exc:
            logger.warning("bounty_orders: edit failed in %s: %s", channel.id, exc)
            return
        await self._db.set_bounty_order_post(
            sub["channel_id"], key[0], key[1], bounty.rate_per_1m, new_id
        )

    async def _remove_post(self, channel, channel_id: str, key, message_id: str | None) -> None:
        if message_id:
            try:
                await _unping_and_delete(channel.get_partial_message(int(message_id)))
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                logger.warning("bounty_orders: delete failed in %s: %s", channel.id, exc)
                return  # keep the row; try again next poll
        await self._db.delete_bounty_order_posts(channel_id, key[0], key[1])

    async def _clear_posts(self, channel) -> None:
        posts = await self._db.get_bounty_order_posts(str(channel.id))
        for key, (_rate, message_id) in posts.items():
            await self._remove_post(channel, str(channel.id), key, message_id)


async def setup(bot) -> None:
    await bot.add_cog(BountyOrderAlerts(bot))
