"""War readiness details of one player: pill state and the /paraatheid card fields."""

from __future__ import annotations

from datetime import datetime
from typing import Any

# Comedown length, for payloads that only give the end of the buff.
DEBUFF_SECONDS = 15.5 * 3600

_SLOTS = (
    ("weapon", "Wapen"),
    ("helmet", "Helm"),
    ("chest", "Borst"),
    ("pants", "Broek"),
    ("boots", "Laarzen"),
    ("gloves", "Handschoenen"),
)
# code -> (name, tier)
_WEAPONS = {
    "knife": ("mes", 1),
    "gun": ("pistool", 2),
    "rifle": ("geweer", 3),
    "sniper": ("sniper", 4),
    "tank": ("tank", 5),
    "jet": ("straaljager", 6),
}
_AMMO = {
    "lightAmmo": ("lichte munitie", 2),
    "ammo": ("munitie", 3),
    "heavyAmmo": ("zware munitie", 4),
}
# The game's tier colours; white stands in for grey, which has no circle emoji.
_TIER_ICONS = {1: "⚪", 2: "🟢", 3: "🔵", 4: "🟣", 5: "🟡", 6: "🔴"}


def _ts(iso: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def pill_state(buffs: Any, now_ts: float) -> tuple[str, float | None]:
    """("buff" | "debuff" | "none", end timestamp) from a user's ``buffs``.

    The API reports an active pill as ``buffCodes``/``buffEndAt`` and the
    comedown as ``debuffCodes``/``debuffEndAt``.
    """
    buffs = buffs if isinstance(buffs, dict) else {}
    debuff_end = _ts(buffs.get("debuffEndAt"))
    if debuff_end and debuff_end > now_ts:
        return "debuff", debuff_end
    buff_end = _ts(buffs.get("buffEndAt"))
    if buff_end:
        if buff_end > now_ts:
            return "buff", buff_end
        if buff_end + DEBUFF_SECONDS > now_ts:
            return "debuff", buff_end + DEBUFF_SECONDS
    return "none", None


def _num(value: float) -> str:
    return f"{round(float(value), 1):g}"


def _bar(skills: dict, key: str) -> str:
    entry = skills.get(key) or {}
    cur, total = entry.get("currentBarValue"), entry.get("total")
    if cur is None or total is None:
        return "?"
    text = f"**{_num(cur)}**/{_num(total)}"
    if entry.get("hourlyBarRegen"):
        text += f" · +{_num(entry['hourlyBarRegen'])}/u"
    return text


def _attack(skills: dict) -> str:
    attack = skills.get("attack") or {}
    if attack.get("total") is None:
        return "?"
    parts = [
        f"{label} {sign}{_num(attack[key])}%"
        for key, label, sign in (
            ("ammoPercent", "munitie", "+"),
            ("militaryRankPercent", "rang", "+"),
            ("buffsPercent", "pil", "+"),
            ("debuffsPercent", "debuff", "−"),
        )
        if attack.get(key)
    ]
    return f"**{_num(attack['total'])}**" + (f"\n{' · '.join(parts)}" if parts else "")


def _combat_skills(skills: dict) -> str:
    def value(key: str) -> str:
        entry = skills.get(key) or {}
        total = entry.get("totalAfterSoftCap", entry.get("total"))
        return "?" if total is None else f"{_num(total)}%"

    return (
        f"Precisie {value('precision')} · Crit {value('criticalChance')} · "
        f"Critschade {value('criticalDamages')}\n"
        f"Armor {value('armor')} · Ontwijken {value('dodge')}"
    )


def _equipment(equipment: dict) -> str:
    """One line per slot; the circle is the tier, ⚠️ marks a nearly broken item."""
    lines = []
    for slot, label in _SLOTS:
        item = equipment.get(slot)
        if not isinstance(item, dict):
            lines.append(f"➖ {label}: niets")
            continue
        # Armour codes end in their tier ("helmet5"); weapon codes are names.
        code = str(item.get("code") or "?")
        if code[-1].isdigit():
            name, tier = f"tier {code[-1]}", int(code[-1])
        else:
            name, tier = _WEAPONS.get(code, (code, None))
        line = f"{_TIER_ICONS.get(tier, '❔')} {label}: {name}"
        state, maximum = item.get("state"), item.get("maxState")
        if state is not None and maximum:
            pct = state / maximum * 100
            line += f" — {pct:.0f}%" + (" ⚠️" if pct <= 10 else "")
        lines.append(line)
    ammo = equipment.get("ammo")
    if ammo:
        name, tier = _AMMO.get(ammo, (ammo, None))
        lines.append(f"{_TIER_ICONS.get(tier, '❔')} Munitie: {name}")
    else:
        lines.append("➖ Munitie: niets")
    return "\n".join(lines)


def card_fields(user: dict, equipment: dict | None) -> list[tuple[str, str, bool]]:
    """(name, value, inline) embed fields for a player's own readiness card.

    *user* is a ``user.getUserById`` payload, *equipment* an
    ``inventory.fetchCurrentEquipment`` one (None when it could not be fetched).
    """
    skills = user.get("skills") or {}
    fields = [
        ("❤️ Health", _bar(skills, "health"), True),
        ("🍞 Hunger", _bar(skills, "hunger"), True),
        ("⚔️ Aanval", _attack(skills), True),
        ("🎯 Gevechtsskills", _combat_skills(skills), False),
    ]
    if equipment is not None:
        fields.append(("🛡️ Uitrusting (resterende staat)", _equipment(equipment), False))
    weekly = (user.get("rankings") or {}).get("weeklyUserDamages") or {}
    if weekly.get("value") is not None:
        text = f"**{weekly['value']:,.0f}**".replace(",", ".")
        if weekly.get("rank"):
            text += f" (rang #{weekly['rank']})"
        fields.append(("📈 Schade deze week", text, False))
    return fields
