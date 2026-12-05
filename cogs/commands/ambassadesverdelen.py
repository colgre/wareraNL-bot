"""/ambassadesverdelen — spread the embassy channels over five categories.

Without ``uitvoeren`` it only shows what would happen.  With it, the missing
categories are created (copying the permissions of the last existing one),
their ids are stored, and every embassy channel is moved to the category for its
first letter.  Channels keep their own permissions.  Running it again is safe:
it only moves channels that are in the wrong place.
"""

from __future__ import annotations

import asyncio
import logging
import re

import discord
from discord import app_commands

from cogs.commands._base import CommandCogBase
from services.embassy_categories import (
    CATEGORY_LIMIT,
    TARGET_CATEGORY_COUNT,
    bucket_index,
    bucket_label,
    category_ids,
    store_category_ids,
)

logger = logging.getLogger("discord_bot")

_REASON = "ambassadesverdelen: ambassadekanalen herverdelen"
_SUFFIXES = ("-embassy", "-ambassade")


def _new_category_name(first_name: str, number: int) -> str:
    base = re.sub(r"\s*\d+$", "", first_name)
    return f"{base} {number}"


def _plan_moves(categories: list) -> list[tuple[object, int]]:
    """``(channel, target index)`` for every embassy channel that must move.

    *categories* may be shorter than the target count; the missing ones are
    still to be created.
    """
    moves: list[tuple[object, int]] = []
    for index, category in enumerate(categories):
        for channel in category.text_channels:
            if not channel.name.endswith(_SUFFIXES):
                continue
            target = bucket_index(channel.name, TARGET_CATEGORY_COUNT)
            if target != index:
                moves.append((channel, target))
    return moves


def _final_counts(categories: list, moves: list[tuple[object, int]]) -> list[int]:
    counts = [len(c.channels) for c in categories]
    counts += [0] * (TARGET_CATEGORY_COUNT - len(counts))
    index_by_id = {c.id: i for i, c in enumerate(categories)}
    for channel, target in moves:
        counts[index_by_id[channel.category_id]] -= 1
        counts[target] += 1
    return counts


async def _apply_moves(
    categories: list, moves: list[tuple[object, int]]
) -> tuple[int, list[str]]:
    """Move channels, never pushing a category over the limit.

    A destination can be full until other channels have left it, so keep making
    passes while something still moves.  Returns ``(moved, failed names)``.
    """
    counts = [len(c.channels) for c in categories]
    index_by_id = {c.id: i for i, c in enumerate(categories)}
    pending = list(moves)
    moved, failed = 0, []
    progress = True
    while pending and progress:
        progress = False
        for item in list(pending):
            channel, target = item
            if counts[target] >= CATEGORY_LIMIT:
                continue
            source = index_by_id[channel.category_id]
            pending.remove(item)
            progress = True
            try:
                await channel.edit(
                    category=categories[target], sync_permissions=False, reason=_REASON
                )
            except discord.HTTPException as exc:
                logger.warning("ambassadesverdelen: could not move %s: %s", channel.name, exc)
                failed.append(channel.name)
                continue
            counts[source] -= 1
            counts[target] += 1
            moved += 1
    failed.extend(channel.name for channel, _ in pending)
    return moved, failed


class AmbassadesVerdelenCog(CommandCogBase, name="ambassadesverdelen"):
    """Redistribute the embassy channels over more categories."""

    def __init__(self, bot) -> None:
        self.bot = bot
        self._lock = asyncio.Lock()

    @app_commands.command(
        name="ambassadesverdelen",
        description="Verdeel de ambassadekanalen over vijf categorieën (zonder uitvoeren: alleen voorbeeld).",
    )
    @app_commands.describe(uitvoeren="Echt verplaatsen. Standaard alleen een voorbeeld.")
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def ambassadesverdelen(
        self, interaction: discord.Interaction, uitvoeren: bool = False
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        if guild is None or self._db is None:
            await interaction.followup.send("❌ Nu niet beschikbaar.", ephemeral=True)
            return
        if self._lock.locked():
            await interaction.followup.send("⏳ Er loopt al een verdeling.", ephemeral=True)
            return

        async with self._lock:
            ids = await category_ids(self._db, self.config, guild.id)
            categories = [
                c for i in ids if isinstance(c := guild.get_channel(i), discord.CategoryChannel)
            ]
            if not categories or len(categories) != len(ids) or len(ids) > TARGET_CATEGORY_COUNT:
                await interaction.followup.send(
                    f"❌ Verwacht 1 tot {TARGET_CATEGORY_COUNT} bestaande ambassadecategorieën, "
                    f"gevonden: {len(categories)} van {len(ids)}. Controleer de config.",
                    ephemeral=True,
                )
                return

            names = [c.name for c in categories] + [
                _new_category_name(categories[0].name, n)
                for n in range(len(categories) + 1, TARGET_CATEGORY_COUNT + 1)
            ]
            moves = _plan_moves(categories)
            counts = _final_counts(categories, moves)
            layout = "\n".join(
                f"• **{name}**{' (nieuw)' if i >= len(categories) else ''}: "
                f"{bucket_label(i, TARGET_CATEGORY_COUNT)}, nu {len(categories[i].channels) if i < len(categories) else 0} "
                f"→ {counts[i]} kanalen"
                for i, name in enumerate(names)
            )

            if max(counts) > CATEGORY_LIMIT:
                await interaction.followup.send(
                    f"❌ Een categorie zou boven de {CATEGORY_LIMIT} kanalen uitkomen:\n{layout}",
                    ephemeral=True,
                )
                return
            if not uitvoeren:
                await interaction.followup.send(
                    f"**Voorbeeld** — {len(moves)} kanalen worden verplaatst:\n{layout}\n\n"
                    "Voer uit met `/ambassadesverdelen uitvoeren:True`.",
                    ephemeral=True,
                )
                return

            try:
                while len(categories) < TARGET_CATEGORY_COUNT:
                    previous = categories[-1]
                    new = await guild.create_category(
                        name=names[len(categories)],
                        overwrites=previous.overwrites,
                        position=previous.position + 1,
                        reason=_REASON,
                    )
                    categories.append(new)
                    # Stored right away so a failed run reuses it next time.
                    await store_category_ids(self._db, guild.id, [c.id for c in categories])
            except discord.HTTPException as exc:
                await interaction.followup.send(
                    f"❌ Kon geen categorie aanmaken: {exc}", ephemeral=True
                )
                return
            # Also covers the case where all five already existed.
            await store_category_ids(self._db, guild.id, [c.id for c in categories])

            moved, failed = await _apply_moves(categories, moves)

        message = f"✅ {moved} kanalen verplaatst.\n{layout}"
        if failed:
            message += (
                f"\n⚠️ Niet verplaatst ({len(failed)}): {', '.join(failed)[:800]}. "
                "Voer het commando opnieuw uit."
            )
        try:
            await interaction.followup.send(message[:2000], ephemeral=True)
        except discord.HTTPException:
            logger.info("ambassadesverdelen: %s", message)


async def setup(bot) -> None:
    await bot.add_cog(AmbassadesVerdelenCog(bot))
