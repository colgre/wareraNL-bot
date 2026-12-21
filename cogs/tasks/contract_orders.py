"""/contractping — ping an MU channel when a contract auction targets a side with our order.

Run ``/contractping instellen`` in a channel inside a war-guild MU category.  The
bot then watches the active mercenary contract auctions and posts here (pinging
the "Contract" role, which members get with a button, see
``cogs/tasks/order_alert_roles.py``) when an auction with a rate of at least
``min_contract`` CC per 1M damage is created for a battle side where the country
(Nederland) and/or the MU has an order, depending on what was chosen.

The rate is the same unit as the bounty alerts: an auction's ``currentPerK``
(CC per 1k damage) times 1000 is CC per 1M.  An auction is announced once,
edited when its rate or payout changes (no second ping), and removed
(un-pinging first) once it is no longer active or has expired.

Nothing new is announced to an MU that still has a contract to finish.  That
comes from the ``mercenary_contracts`` table, filled by the website's tracker
(``rijksoverheid_web/app/services/mercenary_tracker.py``); without the tracker
every auction is announced.  A contract on which the MU has dealt no damage for
``_IDLE_RELEASE_MINUTES`` no longer counts (the game gives no way to see that a
contract was cancelled).  An auction skipped this way is still announced if
it is open when the MU's contract is done.  The same goes for a side where the MU
gets less damage bonus than the channel asked for (``min_schadebonus``, default 50, see
``services/damage_bonus.py``).
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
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
    MIN_CONTRACT_RATE,
    alert_roles,
    contract_rate_suggestions,
    describe_order_sources,
    mentions,
    mu_for_channel,
    order_names,
    side_has_order,
    unwrap,
)

logger = logging.getLogger("discord_bot")

_REPOST_RATE_STEP = 1.0      # edit the message when the rate moved by this much (CC / 1M)
_PAGE_LIMIT = 50
_MAX_PAGES = 10
_MAX_BATTLE_LOOKUPS = 20     # battle.getById calls per poll for auctions on unlisted battles
_TRACKER_ALIVE_MINUTES = 30  # older contract data than this is not used
_IDLE_RELEASE_MINUTES = 20   # no damage on an open contract for this long: the MU is free again


def auction_rate_per_1m(auction: dict) -> float:
    """CC per 1M damage that an auction currently pays."""
    per_k = float(auction.get("currentPerK") or auction.get("initialPerK") or 0)
    return round(per_k * 1000, 4)


def auction_expiry(auction: dict) -> float | None:
    raw = auction.get("expiresAt")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def wanted_contracts(
    sub: dict, auctions: list[dict], battles: dict[str, dict], nl_country_id: str, now_ts: float
) -> tuple[dict[str, tuple[dict, float, dict, dict]], set[str]]:
    """Auctions that qualify for *sub*, and auctions whose battle is unknown.

    Returns ``({auction_id: (auction, rate_per_1m, battle, side)}, unresolved)``.
    ``unresolved`` are active auctions whose battle could not be looked up; the
    caller must leave their existing messages alone.
    """
    wanted: dict[str, tuple[dict, float, dict, dict]] = {}
    unresolved: set[str] = set()
    for auction in auctions:
        auction_id = str(auction.get("_id") or "")
        if not auction_id or auction.get("status") != "active":
            continue
        expires = auction_expiry(auction)
        if expires is not None and expires <= now_ts:
            continue
        battle = battles.get(str(auction.get("battle") or ""))
        if battle is None:
            unresolved.add(auction_id)
            continue
        side = battle.get(str(auction.get("forCountrySide") or "")) or {}
        rate = auction_rate_per_1m(auction)
        if rate < max(sub["min_per_1m"], MIN_CONTRACT_RATE) - RATE_EPSILON:
            continue
        if side_has_order(sub, side, nl_country_id):
            wanted[auction_id] = (auction, rate, battle, side)
    return wanted, unresolved


def busy_contracts(
    contracts: list[dict],
    progress: dict[str, tuple[float, float]],
    now_ts: float,
    idle_seconds: float,
) -> tuple[dict[str, set[str]], list[tuple[str, float, float]]]:
    """``({mu_id: {battle_id}}, progress rows to save)`` for the open contracts.

    A contract only keeps its MU busy while the MU's damage on it still grows;
    a contract that was taken or last progressed more than *idle_seconds* ago
    (a cancelled one never progresses) is left out.  *progress* is what was
    stored on earlier polls.  A contract met for the first time counts as idle
    since it was first seen when its damage has not moved off the baseline,
    and as active now otherwise.
    """
    busy: dict[str, set[str]] = {}
    rows: list[tuple[str, float, float]] = []
    for c in contracts:
        cumulative = float(c["cumulative"] if c["cumulative"] is not None else c["baseline"] or 0)
        known = progress.get(c["auction_id"])
        if known is None:
            changed_at = now_ts
            if cumulative <= float(c["baseline"] or 0):
                try:
                    seen = datetime.fromisoformat(str(c["first_seen_at"]).replace("Z", "+00:00"))
                    changed_at = seen.timestamp()
                except ValueError:
                    pass
        elif cumulative > known[0] + 0.5:
            changed_at = now_ts
        else:
            changed_at = known[1]
        if known is None or cumulative != known[0] or changed_at != known[1]:
            rows.append((c["auction_id"], cumulative, changed_at))
        if now_ts - changed_at < idle_seconds:
            busy.setdefault(c["mu_id"], set()).add(c["battle_id"])
    return busy, rows


class ContractOrderAlerts(TaskCogBase, name="contract_order_alerts"):
    """Order-aware contract pings per MU channel."""

    contractping = app_commands.Group(
        name="contractping",
        description="Ping dit MU-kanaal bij een contract-veiling voor een kant met een order.",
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

    @contractping.command(
        name="instellen",
        description="Meld in dit kanaal contract-veilingen voor een kant waar jullie land en/of MU een order heeft.",
    )
    @app_commands.describe(
        land_order="Melden als Nederland een order op die kant heeft",
        mu_order="Melden als jullie MU een order op die kant heeft",
        min_schadebonus="Minimale schadebonus van de MU in % (standaard 50, 0 = altijd melden)",
        min_contract="Minimale contractvergoeding in CC per 1M schade (minimaal 50)",
    )
    @app_commands.autocomplete(min_contract=contract_rate_suggestions)
    async def instellen(
        self,
        interaction: discord.Interaction,
        land_order: bool,
        mu_order: bool,
        min_contract: app_commands.Range[float, MIN_CONTRACT_RATE, 100000.0],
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

        await self._db.upsert_contract_order_sub(
            str(interaction.channel_id), str(interaction.guild_id), mu_id, mu_name,
            land_order, mu_order, float(min_contract), str(interaction.user.id),
            min_bonus=min_schadebonus,
        )
        roles = await alert_roles(interaction.guild, self._db, "contract", float(min_contract))
        await interaction.followup.send(
            f"✅ Ingesteld voor **{mu_name}**.\n{self._describe(land_order, mu_order, min_contract, min_schadebonus)}\n"
            + (
                "Ik ping de Contract-rollen tot en met de hoogte van het contract; leden kiezen zelf "
                "vanaf welke waarde met de knoppen in het meldingen-kanaal."
                if roles
                else "⚠️ De Contract-rollen bestaan nog niet, dus ik meld zonder ping. "
                "Een beheerder maakt ze aan met `/meldingrollen`."
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @contractping.command(name="status", description="Toon de contractmelding van dit kanaal.")
    async def status(self, interaction: discord.Interaction) -> None:
        subs = await self._db.get_contract_order_subs(str(interaction.channel_id)) if self._db else []
        if not subs:
            await interaction.response.send_message(
                "Er staat hier geen contractmelding aan. Zet hem aan met `/contractping instellen`.",
                ephemeral=True,
            )
            return
        s = subs[0]
        await interaction.response.send_message(
            f"**{s['mu_name']}**\n{self._describe(s['country_order'], s['mu_order'], s['min_per_1m'], s['min_bonus'])}",
            ephemeral=True,
        )

    @contractping.command(name="stoppen", description="Zet de contractmelding van dit kanaal uit.")
    async def stoppen(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if not self._db or not await self._db.delete_contract_order_sub(str(interaction.channel_id)):
            await interaction.followup.send("Er stond hier geen contractmelding aan.", ephemeral=True)
            return
        await self._clear_posts(interaction.channel)
        await interaction.followup.send("✅ Contractmelding uitgezet.", ephemeral=True)

    def _describe(
        self, country_order: bool, mu_order: bool, min_contract: float, needed_bonus: float | None
    ) -> str:
        return (
            f"Melding bij een contract van minimaal **{max(min_contract, MIN_CONTRACT_RATE):g} CC per 1M** voor een kant "
            f"waar {describe_order_sources(country_order, mu_order)} een order heeft.\n"
            f"Geen nieuwe meldingen zolang de MU zelf nog een contract moet afmaken (een contract "
            f"zonder schade in de laatste {_IDLE_RELEASE_MINUTES} minuten telt niet mee)."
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
            logger.exception("contract_orders: poll failed")

    @poll.before_loop
    async def _before_poll(self) -> None:
        await self._wait_for_services()

    async def _fetch_auctions(self) -> list[dict] | None:
        """All active auctions, or None if any page failed (so nothing is removed)."""
        auctions: list[dict] = []
        seen: set[str] = set()
        cursor = None
        for page in range(1, _MAX_PAGES + 1):
            body = {"status": "active", "limit": _PAGE_LIMIT, "page": page}
            if cursor:
                body["cursor"] = cursor  # the API hands out a nextCursor; page may be ignored
            try:
                resp = await self._client.post(
                    "/mercenaryContractAuction.getPaginatedAuctions", json=body
                )
            except Exception as exc:
                logger.warning("contract_orders: failed to fetch auctions: %s", exc)
                return None
            data = unwrap(resp)
            items = (
                data if isinstance(data, list)
                else (data.get("auctions") or data.get("items") or data.get("docs") or [])
                if isinstance(data, dict) else []
            )
            if not isinstance(items, list):
                return None
            fresh = [a for a in items if isinstance(a, dict) and str(a.get("_id")) not in seen]
            seen.update(str(a.get("_id")) for a in fresh)
            auctions.extend(fresh)
            cursor = data.get("nextCursor") if isinstance(data, dict) else None
            # A short page is the last one; no new ids means the API ignored page/cursor.
            if len(items) < _PAGE_LIMIT or not fresh:
                break
        return auctions

    async def _fetch_battles(
        self, auctions: list[dict]
    ) -> tuple[dict[str, dict], set[str]] | None:
        """Battles the auctions are for (the active list, plus lookups for the
        rest), and the ids of the active ones."""
        try:
            resp = await self._client.get(
                "/battle.getBattles",
                params={"input": json.dumps({"isActive": True, "limit": 100})},
            )
        except Exception as exc:
            logger.warning("contract_orders: failed to fetch battles: %s", exc)
            return None
        data = unwrap(resp)
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list):
            return None
        battles = {str(b["_id"]): b for b in items if isinstance(b, dict) and b.get("_id")}
        active_ids = set(battles)

        lookups = 0
        for auction in auctions:
            battle_id = str(auction.get("battle") or "")
            if not battle_id or battle_id in battles or lookups >= _MAX_BATTLE_LOOKUPS:
                continue
            lookups += 1
            try:
                got = unwrap(await self._client.post("/battle.getById", json={"battleId": battle_id}))
            except Exception as exc:
                logger.debug("contract_orders: battle %s lookup failed: %s", battle_id, exc)
                continue
            if isinstance(got, dict) and got:
                battles[battle_id] = got
        return battles, active_ids

    async def _busy_mus(self, active_battle_ids: set[str]) -> set[str]:
        """MUs with an unfinished contract on a battle that is still going."""
        since = datetime.now(timezone.utc) - timedelta(minutes=_TRACKER_ALIVE_MINUTES)
        try:
            contracts = await self._db.get_open_mercenary_contracts(
                since.strftime("%Y-%m-%dT%H:%M:%S")
            )
            open_contracts, rows = busy_contracts(
                contracts,
                await self._db.get_contract_progress(),
                time.time(),
                _IDLE_RELEASE_MINUTES * 60,
            )
            await self._db.save_contract_progress(rows)
        except Exception:
            logger.exception("contract_orders: could not read running contracts")
            return set()  # rather one ping too many than none at all
        return {mu for mu, battles in open_contracts.items() if battles & active_battle_ids}

    async def _run_poll(self) -> None:
        # Here rather than in before_loop: an error there (the database is often
        # locked right after start-up) would end the loop for good, unlogged.
        if not self._tables_ready:
            await self._db.ensure_contract_order_tables()
            self._tables_ready = True
        subs = await self._db.get_contract_order_subs()
        if not subs:
            return
        auctions = await self._fetch_auctions()
        if auctions is None:
            return  # keep existing messages; an API error must not clear them
        fetched = await self._fetch_battles(auctions)
        if fetched is None:
            return
        battles, active_battle_ids = fetched
        busy = await self._busy_mus(active_battle_ids)

        nl_country_id = str(self.config.get("nl_country_id") or "")
        now_ts = time.time()
        for sub in subs:
            try:
                await self._sync_channel(
                    sub, auctions, battles, nl_country_id, now_ts, busy=sub["mu_id"] in busy
                )
            except Exception:
                logger.exception("contract_orders: sync failed for channel %s", sub["channel_id"])

    async def _sync_channel(
        self, sub: dict, auctions: list[dict], battles: dict[str, dict],
        nl_country_id: str, now_ts: float, busy: bool = False,
    ) -> None:
        channel = self.bot.get_channel(int(sub["channel_id"]))
        if channel is None:
            return
        wanted, unresolved = wanted_contracts(sub, auctions, battles, nl_country_id, now_ts)
        posts = await self._db.get_contract_order_posts(sub["channel_id"])

        # Remove what is no longer relevant (expired, won, rate dropped, ...).
        for auction_id, (_rate, _payout, message_id) in posts.items():
            if auction_id not in wanted and auction_id not in unresolved:
                await self._remove_post(channel, sub["channel_id"], auction_id, message_id)

        for auction_id, (auction, rate, battle, side) in wanted.items():
            payout = float(auction.get("currentPayout") or auction.get("budget") or 0)
            previous = posts.get(auction_id)
            if previous is None:
                # Neither case is stored, so the contract is announced once the
                # MU is free / the bonus is high enough.
                if not busy and await bonus_ok(
                    self._bonus, min_bonus(self.config, sub["min_bonus"]), sub["mu_id"], battle,
                    str(auction.get("forCountrySide") or ""),
                ):
                    await self._announce(
                        channel, sub, auction_id, auction, rate, payout, battle, side
                    )
                continue
            prev_rate, prev_payout, message_id = previous
            changed = (
                abs(prev_rate - rate) >= _REPOST_RATE_STEP
                or abs(prev_payout - payout) >= max(1.0, prev_payout * 0.01)
            )
            if message_id is not None and changed:
                await self._update(
                    channel, sub, auction_id, auction, rate, payout, battle, side, message_id
                )

    # ── Messages ─────────────────────────────────────────────────────────────

    async def _build(
        self, channel, sub: dict, auction: dict, rate: float, payout: float, battle: dict, side: dict
    ) -> tuple[discord.Embed, str | None]:
        await self._names.refresh(self._client)
        att, dfn = battle.get("attacker") or {}, battle.get("defender") or {}
        side_key = str(auction.get("forCountrySide") or "")

        cname = lambda s: self._names.country(s.get("country"))  # noqa: E731
        region = self._names.region(dfn.get("region") or att.get("region") or battle.get("region"))
        orders = order_names(sub, side, str(self.config.get("nl_country_id") or ""))
        placer = self._names.country(auction.get("country"))
        lines = []
        if region:
            lines.append(f"**Regio:** {region}")
        lines.append(
            f"**Onze kant:** {cname(side)} "
            f"({'aanvaller' if side_key == 'attacker' else 'verdediger'})"
        )
        lines.append(f"**Order van:** {', '.join(orders)}")
        lines.append(f"**Geplaatst door:** {placer}")
        lines.append(f"**Vergoeding:** {rate:g} CC per 1M schade")
        if payout > 0:
            lines.append(f"**Budget:** {payout:,.0f} CC")
        estimate = await safe_estimate(self._bonus, battle, side_key, sub["mu_id"])
        if estimate is not None:
            lines.append(f"**Schadebonus MU:** ±{estimate.describe()}")
        if auction.get("minimumDamage"):
            lines.append(f"**Minimum schade:** {int(auction['minimumDamage']):,}")
        if auction.get("professionalsOnly"):
            lines.append("⚠️ **Alleen professionele MU's**")
        expires = auction_expiry(auction)
        if expires:
            lines.append(f"**Verloopt:** <t:{int(expires)}:R>")

        battle_id = str(auction.get("battle") or "")
        embed = discord.Embed(
            title=f"📜 Contract op onze kant: {cname(dfn)} vs {cname(att)}",
            description="\n".join(lines),
            url=_BATTLE_URL.format(battle_id=battle_id) if battle_id else None,
            colour=discord.Colour(0xE67E22),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text="WarEra — order-melding")

        roles = await alert_roles(channel.guild, self._db, "contract", rate)
        return embed, mentions(roles)

    async def _announce(
        self, channel, sub, auction_id, auction, rate, payout, battle, side
    ) -> None:
        embed, mention = await self._build(channel, sub, auction, rate, payout, battle, side)
        try:
            msg = await channel.send(
                content=mention,
                embed=embed,
                allowed_mentions=discord.AllowedMentions(roles=True, everyone=False, users=False),
            )
        except discord.HTTPException as exc:
            logger.warning("contract_orders: send failed in %s: %s", channel.id, exc)
            return  # not stored, so the next poll tries again
        await self._db.set_contract_order_post(
            sub["channel_id"], auction_id, rate, payout, str(msg.id)
        )
        logger.info("contract_orders: announced auction %s in %s", auction_id, channel.id)

    async def _update(
        self, channel, sub, auction_id, auction, rate, payout, battle, side, message_id: str
    ) -> None:
        embed, _mention = await self._build(channel, sub, auction, rate, payout, battle, side)
        try:
            # content is left out: editing it would not ping again anyway
            await channel.get_partial_message(int(message_id)).edit(embed=embed)
            new_id: str | None = message_id
        except discord.NotFound:
            new_id = None  # deleted by hand: stay quiet about this auction
        except discord.HTTPException as exc:
            logger.warning("contract_orders: edit failed in %s: %s", channel.id, exc)
            return
        await self._db.set_contract_order_post(sub["channel_id"], auction_id, rate, payout, new_id)

    async def _remove_post(
        self, channel, channel_id: str, auction_id: str, message_id: str | None
    ) -> None:
        if message_id:
            try:
                await _unping_and_delete(channel.get_partial_message(int(message_id)))
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                logger.warning("contract_orders: delete failed in %s: %s", channel.id, exc)
                return  # keep the row; try again next poll
        await self._db.delete_contract_order_posts(channel_id, auction_id)

    async def _clear_posts(self, channel) -> None:
        posts = await self._db.get_contract_order_posts(str(channel.id))
        for auction_id, (_rate, _payout, message_id) in posts.items():
            await self._remove_post(channel, str(channel.id), auction_id, message_id)


async def setup(bot) -> None:
    await bot.add_cog(ContractOrderAlerts(bot))
