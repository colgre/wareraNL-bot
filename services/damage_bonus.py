"""Estimate the damage bonus an MU's members get on a battle side.

The game computes this itself (``battle.getDamageBonuses``) but that endpoint is
closed to API keys, so it is rebuilt here from endpoints that are open.  All
parts are added up, which matches what the game shows:

* patriotic bonus: fighting for your own country (20%, federation -5, plutocracy -10)
* country order: an order from your own country on that side, whoever the side
  belongs to (5/10/15%)
* MU order: an order from the MU itself (5/10/15%)
* MU headquarters: its level, only while the upgrade is active
* alliance bonus: fighting for another member of your alliance.  It depends on
  the alliance's share of world core development (see ``_ALLIANCE_*``), plus 5
  for a federation
* defensive pact with the country you fight for, unless the alliance bonus
  already applies (the game does not show both)
* sworn enemy: the other side is your country's sworn enemy
* bunker (defender) / military base (attacker) in the region of that side:
  full for citizens of that country, half for its alliance members, else none

Not included: the maluses (region cut off from the capital, lost attacking
region, occupying your own regions), the mercenary-contract and resistance
bonuses, and the per-MU-type adjustments.  The estimate can therefore be a bit
higher than the real number; it is meant for a threshold, not for display as
fact.

The MU's own country decides whose citizen bonuses apply (``mu.country``).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field

from services.order_alerts import unwrap

logger = logging.getLogger("discord_bot")

DEFAULT_MIN_BONUS = 50.0  # percent

# Game defaults, used when the game config cannot be read.
_DEFAULTS = {
    "patrioticBonusPercent": 20,
    "enemyDamagesBonusPercent": 10,
    "countryOrderBonusPercent": 10,
    "muOrderBonusPercent": 10,
}
# Order priority -> share of the medium order bonus (5 / 10 / 15 %).
_PRIORITY = {"low": 0.5, "medium": 1.0, "high": 1.5}
# Alliance bonus by share of world core development, in force since 2026-09-01.
# Not in the game config; these come from the game's web app (battleBonus).
_ALLIANCE_PEAK = 20.0       # percent, up to the plateau
_ALLIANCE_PLATEAU = 10.0    # share of world development, percent
_ALLIANCE_SLOPE = 4.0       # lost per point of share above the plateau
_ALLIANCE_FLOOR = -20.0
# Government form -> (patriotic delta, alliance delta).
_GOVERNMENT = {
    "federation": (-5, 5),
    "plutocracy": (-10, 0),
}

_TTL_CONFIG = 3600
_TTL_SLOW = 600     # countries, alliances, diplomacy, MUs
_TTL_UPGRADE = 300  # bunkers, bases, headquarters
_TTL_ORDERS = 60


def alliance_bonus(core_development: float, world_development: float) -> float:
    """The alliance damage bonus (percent) before government adjustments."""
    share = core_development / world_development * 100
    above = max(0.0, share - _ALLIANCE_PLATEAU)
    return max(_ALLIANCE_FLOOR, round(_ALLIANCE_PEAK - _ALLIANCE_SLOPE * above, 2))


@dataclass
class BonusEstimate:
    total: float
    parts: dict[str, float] = field(default_factory=dict)

    def describe(self) -> str:
        """E.g. ``62% (MU-order 15, hoofdkwartier 20, ...)``."""
        detail = ", ".join(f"{name} {value:g}" for name, value in self.parts.items() if value)
        return f"{self.total:g}%" + (f" ({detail})" if detail else "")


class DamageBonusEstimator:
    """Reads what the estimate needs from the API and caches it briefly."""

    def __init__(self, get_client) -> None:
        """*get_client*: callable returning the API client (it appears after start-up)."""
        self._get_client = get_client
        self._cache: dict[tuple, tuple[float, object]] = {}

    # ── API access ───────────────────────────────────────────────────────────

    async def _fetch(self, key: tuple, ttl: float, procedure: str, params: dict | None):
        """Cached GET; returns None when the call fails (failures are not cached)."""
        now = time.monotonic()
        hit = self._cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        try:
            kwargs = {"params": {"input": json.dumps(params)}} if params is not None else {}
            value = unwrap(await self._get_client().get(procedure, **kwargs))
        except Exception as exc:
            logger.warning("damage_bonus: %s failed: %s", procedure, exc)
            return None
        if len(self._cache) > 2000:
            self._cache = {k: v for k, v in self._cache.items() if now - v[0] < 3600}
        self._cache[key] = (now, value)
        return value

    async def _game_config(self) -> tuple[dict, dict]:
        data = await self._fetch(("config",), _TTL_CONFIG, "/gameConfig.getGameConfig", None)
        data = data if isinstance(data, dict) else {}
        battle = {**_DEFAULTS, **(data.get("battle") or {})}
        return battle, data.get("upgradesConfig") or {}

    async def _country(self, country_id: str) -> dict:
        data = await self._fetch(
            ("country", country_id), _TTL_SLOW, "/country.getCountryById", {"countryId": country_id}
        )
        return data if isinstance(data, dict) else {}

    async def _diplomacy(self, country_id: str) -> dict:
        data = await self._fetch(
            ("diplomacy", country_id), _TTL_SLOW,
            "/countryDiplomacy.getByCountry", {"countryId": country_id},
        )
        return data if isinstance(data, dict) else {}

    async def _alliance(self, alliance_id: str | None) -> dict | None:
        """The alliance, ``{}`` without one, None when it could not be read."""
        if not alliance_id:
            return {}
        data = await self._fetch(
            ("alliance", alliance_id), _TTL_SLOW, "/alliance.getById", {"allianceId": alliance_id}
        )
        return data if isinstance(data, dict) else None

    async def _world_development(self) -> float | None:
        data = await self._fetch(("world",), _TTL_SLOW, "/gameStat.getWorldDevelopment", None)
        return float(data) if isinstance(data, (int, float)) and data > 0 else None

    async def _mu_country(self, mu_id: str) -> str | None:
        data = await self._fetch(("mu", mu_id), _TTL_SLOW, "/mu.getById", {"muId": mu_id})
        return str(data["country"]) if isinstance(data, dict) and data.get("country") else None

    async def _upgrade(self, kind: str, **entity) -> dict | None:
        data = await self._fetch(
            ("upgrade", kind, *entity.values()), _TTL_UPGRADE,
            "/upgrade.getUpgradeByTypeAndEntity", {"upgradeType": kind, **entity},
        )
        return data if isinstance(data, dict) else None

    async def _orders(self, battle_id: str, side_name: str) -> list[dict] | None:
        data = await self._fetch(
            ("orders", battle_id, side_name), _TTL_ORDERS,
            "/battleOrder.getByBattle", {"battleId": battle_id, "side": side_name},
        )
        return [o for o in data if isinstance(o, dict)] if isinstance(data, list) else None

    # ── Estimate ─────────────────────────────────────────────────────────────

    async def estimate(
        self, battle: dict, side_name: str, mu_id: str, viewer_country: str | None = None
    ) -> BonusEstimate | None:
        """The bonus members of *mu_id* get on *side_name* ("attacker"/"defender").

        *viewer_country* is the citizenship the bonus is worked out for; it
        defaults to the MU's own country.

        None when something needed could not be read, so the caller can decide
        what to do instead of acting on a number that is too low.
        """
        side = battle.get(side_name) or {}
        other = battle.get("defender" if side_name == "attacker" else "attacker") or {}
        battle_id = str(battle.get("_id") or "")
        side_country = str(side.get("country") or "")
        if not battle_id or not side_country:
            return None

        viewer = viewer_country or await self._mu_country(mu_id)
        if not viewer:
            return None
        cfg, upgrades = await self._game_config()
        home = await self._country(viewer)
        if not home:
            return None
        patriotic_delta, alliance_delta = _GOVERNMENT.get(str(home.get("govType")), (0, 0))
        own_side = viewer == side_country

        parts: dict[str, float] = {}

        # Orders: only looked up when the side lists an order from us at all.
        wants_country = viewer in (side.get("countryOrders") or [])
        wants_mu = mu_id in (side.get("muOrders") or [])
        if wants_country or wants_mu:
            orders = await self._orders(battle_id, side_name)
            if orders is None:
                return None
            for order in orders:
                if not order.get("isActive", True):
                    continue
                share = _PRIORITY.get(str(order.get("priority")), 1.0)
                if wants_country and str(order.get("country")) == viewer:
                    parts["landorder"] = cfg["countryOrderBonusPercent"] * share
                if wants_mu and str(order.get("mu")) == mu_id:
                    parts["MU-order"] = cfg["muOrderBonusPercent"] * share

        hq = await self._upgrade("headquarters", muId=mu_id)
        if hq and hq.get("status") == "active" and hq.get("level"):
            levels = (upgrades.get("headquarters") or {}).get("levels") or {}
            parts["hoofdkwartier"] = float(
                (levels.get(str(hq["level"])) or {}).get("stats", {}).get("attackBonus") or 0
            )

        if own_side:
            parts["patriottisch"] = max(0.0, cfg["patrioticBonusPercent"] + patriotic_delta)

        alliance = await self._alliance(home.get("allianceId"))
        if alliance is None:
            return None
        members = {
            str(m.get("country")): bool(m.get("suspended"))
            for m in alliance.get("memberCountries") or [] if isinstance(m, dict)
        }
        in_alliance = (
            not own_side
            and side_country in members
            and not members[side_country]
            and not members.get(viewer, True)
        )
        if in_alliance:
            world = await self._world_development()
            core = alliance.get("coreDevelopment")
            if world is None or core is None:
                return None
            parts["alliantie"] = round(alliance_bonus(float(core), world) + alliance_delta, 2)

        diplomacy = await self._diplomacy(viewer)
        if not own_side and not in_alliance:
            for pact in diplomacy.get("defensivePacts") or []:
                if isinstance(pact, dict) and str(pact.get("partner")) == side_country:
                    parts["pact"] = float(pact.get("bonusPercent") or 0)
        if diplomacy.get("swornEnemy") and str(diplomacy["swornEnemy"]) == str(other.get("country")):
            parts["aartsvijand"] = float(cfg["enemyDamagesBonusPercent"])

        # Bunker (defender) / military base (attacker): full for citizens, half for allies.
        region = side.get("region")
        factor = 1.0 if own_side else 0.5 if in_alliance else 0.0
        if region and factor:
            kind, stat, label = (
                ("bunker", "defenseBonus", "bunker")
                if side_name == "defender" else ("base", "attackBonus", "basis")
            )
            built = await self._upgrade(kind, regionId=str(region))
            if built and built.get("status") == "active" and built.get("level"):
                levels = (upgrades.get(kind) or {}).get("levels") or {}
                full = float((levels.get(str(built["level"])) or {}).get("stats", {}).get(stat) or 0)
                parts[label] = full * factor

        return BonusEstimate(round(sum(parts.values()), 2), parts)


def min_bonus(config, chosen: float | None = None) -> float:
    """The bonus (percent) an MU needs on a side to be pinged; 0 turns the check off.

    *chosen* is what the channel set up; without it the config value
    ``min_damage_bonus_percent`` applies (default 50).
    """
    if chosen is not None:
        return float(chosen)
    try:
        return float(config.get("min_damage_bonus_percent", DEFAULT_MIN_BONUS))
    except (TypeError, ValueError):
        return DEFAULT_MIN_BONUS


async def safe_estimate(
    estimator: DamageBonusEstimator, battle: dict, side_name: str, mu_id: str
) -> BonusEstimate | None:
    """``estimator.estimate`` that never raises; None when it cannot be worked out."""
    try:
        return await estimator.estimate(battle, side_name, mu_id)
    except Exception:
        logger.exception("damage_bonus: estimate failed for MU %s", mu_id)
        return None


async def bonus_ok(
    estimator: DamageBonusEstimator, needed: float, mu_id: str, battle: dict, side_name: str
) -> bool:
    """Whether *mu_id* gets enough damage bonus on *side_name* to be worth a ping.

    Errs on the side of pinging: when the bonus cannot be worked out (API
    trouble) the alert goes out as before.
    """
    if needed <= 0:
        return True
    estimate = await safe_estimate(estimator, battle, side_name, mu_id)
    if estimate is None:
        return True
    if estimate.total < needed:
        logger.debug(
            "damage_bonus: MU %s skipped on %s [%s]: %s", mu_id, battle.get("_id"), side_name, estimate.describe()
        )
        return False
    return True


def bonus_requirement(needed: float) -> str:
    """Sentence for the ``status`` text of the alerts; empty when the check is off."""
    if needed <= 0:
        return ""
    return f"\nAlleen als de MU daar minstens **{needed:g}% schadebonus** heeft."
