"""Shared pieces of the order-aware bounty and contract alerts.

Both alerts post in a war-guild MU channel (set up with ``/bountyping`` or
``/contractping``) and ping a role members opt into with a button
(``/meldingrollen``), so nobody is pinged without asking for it.
"""

from __future__ import annotations

import json
import logging
import math
import time

import discord
from discord import app_commands

logger = logging.getLogger("discord_bot")

RATE_EPSILON = 1e-6  # float noise: 0.03 * 1000 == 30.000000000000004

# Alert kind -> start of the names of the Discord roles members get with the buttons.
ROLE_NAMES = {"bounty": "Bounty", "contract": "Contract"}

# Alert kind -> the levels (CC per 1M damage) there is a role for.  A member picks
# the level from which they want a ping; an alert pings every role up to its rate.
LEVELS = {
    "bounty": (10, 20, 30, 40, 50, 75, 100),
    "contract": (50, 60, 80, 100, 150),
}
MIN_CONTRACT_RATE = 50.0  # the game does not allow contracts under this

_STATE_KEY = "order_alert_roles:{guild_id}"

_SUGGESTED_RATES = (10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 120, 150)


def _suggest_rates(current, floor: float) -> list[app_commands.Choice[float]]:
    """Choices for a minimum rate in CC per 1M damage, none under *floor*.

    For a number option discord.py does not pass a string when the field is
    empty but ``nan``, so *current* has to be normalised before use.
    """
    empty = current is None or (isinstance(current, float) and math.isnan(current))
    text = "" if empty else str(current).strip().removesuffix(".0")
    values = [v for v in _SUGGESTED_RATES if v >= floor and str(v).startswith(text)]
    try:
        typed = float(text)
    except ValueError:
        typed = 0.0
    if typed > 0 and typed >= floor and typed <= 100000 and typed not in values:
        values.insert(0, typed)  # any other amount is allowed too
    return [app_commands.Choice(name=f"{v:g} CC per 1M", value=float(v)) for v in values][:25]


async def rate_suggestions(
    interaction: discord.Interaction, current
) -> list[app_commands.Choice[float]]:
    """Autocomplete for a minimum bounty."""
    return _suggest_rates(current, 0.0)


async def contract_rate_suggestions(
    interaction: discord.Interaction, current
) -> list[app_commands.Choice[float]]:
    """Autocomplete for a minimum contract rate (not under the floor)."""
    return _suggest_rates(current, MIN_CONTRACT_RATE)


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


def role_name(kind: str, level: int) -> str:
    return f"{ROLE_NAMES[kind]} ≥{level}"


def level_role_ids(state: dict, kind: str) -> dict[int, int]:
    """``{level: role_id}`` stored for *kind* by ``/meldingrollen``."""
    stored = (state.get("level_roles") or {}).get(kind) or {}
    out = {}
    for level, role_id in stored.items():
        try:
            out[int(level)] = int(role_id)
        except (TypeError, ValueError):
            continue
    return out


async def level_roles(guild: discord.Guild, db, kind: str) -> dict[int, discord.Role | None]:
    """The role of every level of *kind* (None where it does not exist)."""
    ids = level_role_ids(await load_state(db, guild.id), kind)
    return {
        level: (guild.get_role(ids[level]) if level in ids else None)
        or discord.utils.get(guild.roles, name=role_name(kind, level))
        for level in LEVELS[kind]
    }


async def alert_roles(guild: discord.Guild, db, kind: str, rate: float) -> list[discord.Role]:
    """The roles to ping for an alert of *rate* CC per 1M: every level up to the rate."""
    roles = await level_roles(guild, db, kind)
    return [r for level, r in roles.items() if r is not None and level <= rate + RATE_EPSILON]


def mentions(roles: list[discord.Role]) -> str | None:
    return " ".join(r.mention for r in roles) or None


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
