"""Shared pieces of the order-aware bounty and contract alerts.

Both alerts post in a war-guild MU channel (set up with ``/bountyping`` or
``/contractping``) and ping a role members opt into with a button
(``/meldingrollen``), so nobody is pinged without asking for it.
"""

from __future__ import annotations

import json
import logging
import time

import discord

logger = logging.getLogger("discord_bot")

RATE_EPSILON = 1e-6  # float noise: 0.03 * 1000 == 30.000000000000004

# Alert kind -> name of the Discord role members get with the button.
ROLE_NAMES = {"bounty": "Bounty", "contract": "Contract"}

_STATE_KEY = "order_alert_roles:{guild_id}"


async def load_state(db, guild_id: int) -> dict:
    """Stored ids of the role-button setup: category, channel, message, roles."""
    raw = await db.get_poll_state(_STATE_KEY.format(guild_id=guild_id)) if db else None
    try:
        state = json.loads(raw) if raw else {}
    except ValueError:
        state = {}
    return state if isinstance(state, dict) else {}


async def save_state(db, guild_id: int, state: dict) -> None:
    await db.set_poll_state(_STATE_KEY.format(guild_id=guild_id), json.dumps(state))


async def alert_role(guild: discord.Guild, db, kind: str) -> discord.Role | None:
    """The role to ping for *kind* ("bounty" / "contract"), or None if not set up."""
    state = await load_state(db, guild.id)
    role_id = (state.get("roles") or {}).get(kind)
    role = guild.get_role(int(role_id)) if role_id else None
    return role or discord.utils.get(guild.roles, name=ROLE_NAMES[kind])


async def mu_for_channel(db, channel) -> tuple[str, str] | None:
    """``(mu_id, mu_name)`` of the MU whose war-guild category holds *channel*.

    The link is the ``category`` row in ``war_mu_roles`` that the war guild sync
    keeps up to date.
    """
    category_id = getattr(channel, "category_id", None)
    if not category_id or not db:
        return None
    rows = await db.get_all_war_mu_roles(str(channel.guild.id))
    return next(
        (
            (r["mu_id"], r["mu_name"] or r["mu_id"])
            for r in rows
            if r["role_type"] == "category" and r["discord_role_id"] == category_id
        ),
        None,
    )


def side_has_order(sub: dict, side: dict, nl_country_id: str) -> bool:
    """Whether a battle side carries an order from a source this channel asked for."""
    if sub["country_order"] and nl_country_id and nl_country_id in (side.get("countryOrders") or []):
        return True
    return bool(sub["mu_order"] and sub["mu_id"] in (side.get("muOrders") or []))


def describe_order_sources(country_order: bool, mu_order: bool) -> str:
    return " of ".join(
        name for name, on in (("Nederland", country_order), ("de MU", mu_order)) if on
    )


def order_names(sub: dict, side: dict, nl_country_id: str) -> list[str]:
    """Names of the order sources on *side* that this channel asked for."""
    names = []
    if sub["country_order"] and nl_country_id in (side.get("countryOrders") or []):
        names.append("Nederland")
    if sub["mu_order"] and sub["mu_id"] in (side.get("muOrders") or []):
        names.append(sub["mu_name"])
    return names


def unwrap(resp):
    """Strip the tRPC result/data envelope."""
    inner = resp.get("result", resp) if isinstance(resp, dict) else {}
    return inner.get("data", inner) if isinstance(inner, dict) else resp


class NameCache:
    """Country and region names, refreshed at most every 10 minutes."""

    def __init__(self) -> None:
        self.countries: dict[str, str] = {}
        self.regions: dict[str, str] = {}
        self._loaded_at: float | None = None

    async def refresh(self, client) -> None:
        if self._loaded_at is not None and time.monotonic() - self._loaded_at < 600:
            return
        self._loaded_at = time.monotonic()
        for procedure, target in (
            ("/country.getAllCountries", self.countries),
            ("/region.getRegionsObject", self.regions),
        ):
            try:
                data = unwrap(await client.get(procedure))
            except Exception as exc:
                logger.debug("order_alerts: %s refresh failed: %s", procedure, exc)
                continue
            entries = (
                data.items() if isinstance(data, dict)
                else ((c.get("_id"), c) for c in data if isinstance(c, dict))
                if isinstance(data, list) else []
            )
            target.clear()
            target.update({
                str(k): (v.get("name") or v.get("shortName") or str(k))
                for k, v in entries if k and isinstance(v, dict)
            })

    def country(self, country_id: str | None) -> str:
        cid = str(country_id or "")
        return self.countries.get(cid) or (cid[:8] if cid else "?")

    def region(self, region_id: str | None) -> str | None:
        return self.regions.get(str(region_id or ""))
