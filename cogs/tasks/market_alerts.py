"""Background task: private market-anomaly alerts (DM to one user).

Every ``MARKET_ALERT_INTERVAL_S`` seconds the order book of every fungible item
is read (``tradingOrder.getTopOrders``) and compared with a reference price.
Anomalies — cheap sell orders, rich buy orders, a crashing best bid (a dump) or
a spiking best ask — are sent as a DM to the single Discord user in
``MARKET_ALERT_USER_ID``. Without that variable the task does nothing, so the
feature is off everywhere except where it is explicitly configured.

Detection logic lives in ``services/market_alerts.py``.

Env (all optional except the user id):
    MARKET_ALERT_USER_ID        Discord user id that receives the DMs (required)
    MARKET_ALERT_INTERVAL_S     scan interval, default 60
    MARKET_ALERT_MIN_DEV_PCT    cheap/rich order threshold vs reference, default 10
    MARKET_ALERT_MIN_PROFIT     minimum potential profit in coins, default 25
    MARKET_ALERT_CRASH_PCT      crash/pump threshold for the best order, default 25
    MARKET_ALERT_COOLDOWN_MIN   repeat-suppression window, default 30
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional

import discord
from discord.ext import tasks

from cogs.tasks._base import TaskCogBase
from services.market_alerts import (
    CHEAP_ASK,
    CRASH,
    PUMP,
    RICH_BID,
    Alert,
    AlertConfig,
    AlertThrottle,
    ReferenceTracker,
    evaluate,
    mid_price,
    parse_orders,
    severity,
)

logger = logging.getLogger("discord_bot")

_FETCH_TIMEOUT_S = 15.0
_ORDERS_PER_SIDE = 20

_TITLES = {
    CHEAP_ASK: ("🛒", "Goedkoop aanbod"),
    RICH_BID: ("💰", "Hoge koopbieding"),
    CRASH: ("📉", "Mogelijke dump"),
    PUMP: ("📈", "Prijspiek"),
}


def _unwrap(resp):
    if isinstance(resp, dict):
        return resp.get("result", {}).get("data", resp)
    return resp


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _fmt_price(p: float) -> str:
    return f"{p:.4g}"


def build_embed(alert: Alert, colour: discord.Colour) -> discord.Embed:
    emoji, label = _TITLES[alert.kind]
    ref, best = _fmt_price(alert.reference), _fmt_price(alert.best_price)

    if alert.kind == CHEAP_ASK:
        desc = (
            f"Verkooporders **{alert.deviation_pct:.0f}% onder** de referentieprijs.\n"
            f"Kopen en doorverkopen levert ongeveer **{alert.profit:,.0f}** coins op."
        )
        side = "Beste vraagprijs"
    elif alert.kind == RICH_BID:
        desc = (
            f"Koopbiedingen **{alert.deviation_pct:.0f}% boven** de referentieprijs.\n"
            f"Aan hen verkopen levert ongeveer **{alert.profit:,.0f}** coins extra op."
        )
        side = "Beste bod"
    elif alert.kind == CRASH:
        desc = (
            f"Het beste koopbod is **{alert.deviation_pct:.0f}% onder** de referentieprijs "
            "gezakt — iemand dumpt waarschijnlijk. Kijk of er onderaan het boek iets te halen valt."
        )
        side = "Beste bod"
    else:
        desc = (
            f"De beste vraagprijs staat **{alert.deviation_pct:.0f}% boven** de referentieprijs — "
            "iemand koopt het aanbod op. Misschien een moment om voorraad te verkopen."
        )
        side = "Beste vraagprijs"

    embed = discord.Embed(
        title=f"{emoji} {label}: {alert.item}",
        description=desc,
        colour=colour,
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="Referentie", value=ref, inline=True)
    embed.add_field(name=side, value=best, inline=True)
    if alert.profit > 0:
        embed.add_field(name="Potentiële winst", value=f"{alert.profit:,.0f}", inline=True)

    lines = []
    for o in alert.orders:
        who = (
            f"[{o.user[-6:]}](https://app.warera.io/user/{o.user})" if o.user else "?"
        )
        lines.append(f"`{o.quantity:,.0f} × {_fmt_price(o.price)}` — {who}")
    if lines:
        embed.add_field(name="Orders", value="\n".join(lines), inline=False)
    embed.set_footer(
        text="Schatting vóór eventuele kosten; de referentie is de mediaan van de afgelopen uren."
    )
    return embed


class MarketAlertsTask(TaskCogBase, name="market_alerts"):
    """Scan the item order books and DM anomalies to one user."""

    def __init__(self, bot) -> None:
        self.bot = bot
        self._user_id = self._read_user_id()
        self._cfg = AlertConfig(
            min_dev_pct=_env_float("MARKET_ALERT_MIN_DEV_PCT", 10.0),
            min_profit=_env_float("MARKET_ALERT_MIN_PROFIT", 25.0),
            crash_pct=_env_float("MARKET_ALERT_CRASH_PCT", 25.0),
            cooldown_min=_env_float("MARKET_ALERT_COOLDOWN_MIN", 30.0),
        )
        self._tracker = ReferenceTracker()
        self._throttle = AlertThrottle(self._cfg)
        self._dm_blocked_logged = False

    @staticmethod
    def _read_user_id() -> Optional[int]:
        raw = (os.environ.get("MARKET_ALERT_USER_ID") or "").strip()
        try:
            return int(raw) if raw else None
        except ValueError:
            logger.warning("[market_alerts] MARKET_ALERT_USER_ID is not a number; disabled")
            return None

    def cog_load(self) -> None:
        if self._user_id is None:
            logger.info("[market_alerts] MARKET_ALERT_USER_ID not set; task disabled")
            return
        interval = max(30.0, _env_float("MARKET_ALERT_INTERVAL_S", 60.0))
        self.scan.change_interval(seconds=interval)
        self.scan.start()
        logger.info("[market_alerts] enabled, scanning every %.0fs", interval)

    def cog_unload(self) -> None:
        self.scan.cancel()

    async def _fetch_book(self, code: str):
        try:
            raw = await asyncio.wait_for(
                self._client.post(
                    "/tradingOrder.getTopOrders",
                    json={"itemCode": code, "limit": _ORDERS_PER_SIDE},
                ),
                timeout=_FETCH_TIMEOUT_S,
            )
            data = _unwrap(raw)
            if not isinstance(data, dict):
                return code, None
            return code, (
                parse_orders(data.get("buyOrders")),
                parse_orders(data.get("sellOrders")),
            )
        except Exception as exc:
            logger.debug("[market_alerts] book fetch failed for %s: %s", code, exc)
            return code, None

    @tasks.loop(seconds=60)
    async def scan(self) -> None:
        # Never let one bad cycle kill the loop (discord.py stops a loop on an unhandled error).
        try:
            await self._scan_once()
        except Exception:
            logger.exception("[market_alerts] scan failed")

    async def _scan_once(self) -> None:
        client = self._client
        if client is None:
            return
        try:
            prices = _unwrap(await client.get("/itemTrading.getPrices"))
        except Exception as exc:
            logger.warning("[market_alerts] getPrices failed: %s", exc)
            return
        if not isinstance(prices, dict) or not prices:
            return

        now = time.time()
        books = await asyncio.gather(*[self._fetch_book(c) for c in prices])

        alerts: list[Alert] = []
        for code, book in books:
            if book is None:
                continue
            bids, asks = book
            fallback = prices.get(code)
            try:
                fallback = float(fallback)
            except (TypeError, ValueError):
                fallback = None
            ref = self._tracker.reference(code, fallback)
            mid = mid_price(bids, asks)
            if mid is not None:
                self._tracker.add(code, mid, now)
            if ref is None:
                continue
            alerts.extend(evaluate(code, ref, bids, asks, self._cfg))

        self._throttle.forget_older_than(now)
        fresh = [a for a in sorted(alerts, key=severity, reverse=True) if self._throttle.allow(a, now)]
        if not fresh:
            return
        if len(fresh) > self._cfg.max_per_cycle:
            logger.info("[market_alerts] %d alerts, sending the %d biggest",
                        len(fresh), self._cfg.max_per_cycle)
            fresh = fresh[: self._cfg.max_per_cycle]
        await self._send(fresh)

    async def _send(self, alerts: list[Alert]) -> None:
        colour = self._embed_colour("warning")
        embeds = [build_embed(a, colour) for a in alerts]
        try:
            user = await self.bot.fetch_user(self._user_id)
            await user.send(embeds=embeds[:10])
            logger.info("[market_alerts] sent %d alert(s): %s", len(embeds),
                        ", ".join(f"{a.item}/{a.kind}" for a in alerts))
        except discord.Forbidden:
            if not self._dm_blocked_logged:
                logger.warning("[market_alerts] cannot DM user %s (DMs closed?)", self._user_id)
                self._dm_blocked_logged = True
        except discord.HTTPException as exc:
            logger.error("[market_alerts] DM failed: %s", exc)

    @scan.before_loop
    async def _before(self) -> None:
        await self._wait_for_services()


async def setup(bot) -> None:
    await bot.add_cog(MarketAlertsTask(bot))
