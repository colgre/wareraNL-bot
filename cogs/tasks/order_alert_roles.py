"""/meldingrollen — a channel with buttons to get the Bounty / Contract alert roles.

The order-aware bounty and contract alerts (``bounty_orders.py``,
``contract_orders.py``) ping a role instead of a whole MU.  This command sets up
what members need to opt in: the two roles, a "Meldingen" category and a
read-only channel with a button per role that toggles it.  Running it again
reuses what exists (ids are kept in poll_state) and refreshes the message.
"""

from __future__ import annotations

import logging
from typing import Optional

import discord
from discord import app_commands

from cogs.tasks._base import TaskCogBase
from services.order_alerts import ROLE_NAMES, alert_role, load_state, save_state

logger = logging.getLogger("discord_bot")

_CATEGORY_NAME = "Meldingen"
_CHANNEL_NAME = "meldingen-rollen"
_REASON = "meldingrollen: bounty/contract meldingen"

_BUTTONS = {
    "bounty": ("💰 Bounty", discord.ButtonStyle.success),
    "contract": ("📜 Contract", discord.ButtonStyle.primary),
}


class _ToggleButton(discord.ui.Button):
    def __init__(self, kind: str) -> None:
        label, style = _BUTTONS[kind]
        super().__init__(label=label, style=style, custom_id=f"order_alerts:{kind}")
        self.kind = kind

    async def callback(self, interaction: discord.Interaction) -> None:
        # Acknowledge first: the lookups and the role change below can take longer
        # than the 3 seconds Discord allows, which shows "Interaction failed".
        await interaction.response.defer(ephemeral=True)
        member = interaction.user
        db = getattr(interaction.client, "_ext_db", None)
        role = await alert_role(interaction.guild, db, self.kind) if interaction.guild else None
        if role is None or not isinstance(member, discord.Member):
            await interaction.followup.send(
                "❌ Deze rol bestaat niet meer. Vraag een beheerder `/meldingrollen` uit te voeren.",
                ephemeral=True,
            )
            return
        try:
            if role in member.roles:
                await member.remove_roles(role, reason=_REASON)
                text = f"✅ Je krijgt geen **{role.name}**-meldingen meer."
            else:
                await member.add_roles(role, reason=_REASON)
                text = f"✅ Je krijgt nu **{role.name}**-meldingen."
        except discord.HTTPException as exc:
            logger.warning("meldingrollen: could not toggle %s for %s: %s", role.name, member.id, exc)
            text = "❌ Dat lukte niet, probeer het later opnieuw."
        await interaction.followup.send(text, ephemeral=True)


class OrderAlertRolesView(discord.ui.View):
    """Persistent view: the buttons keep working after a restart."""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        for kind in _BUTTONS:
            self.add_item(_ToggleButton(kind))


def _embed() -> discord.Embed:
    return discord.Embed(
        title="🔔 Meldingen",
        description=(
            "Kies waarvoor je gepingd wilt worden. Klik nog een keer om de rol weer kwijt te raken.\n\n"
            f"💰 **{ROLE_NAMES['bounty']}**: er staat een bounty op een kant van een gevecht "
            "waar Nederland of jouw MU een order heeft.\n"
            f"📜 **{ROLE_NAMES['contract']}**: er is een contract-veiling voor een kant waar "
            "Nederland of jouw MU een order heeft.\n\n"
            "De meldingen komen in het kanaal van je MU. Een MU commander stelt ze daar in met "
            "`/bountyping` en `/contractping`."
        ),
        colour=discord.Colour.gold(),
    )


class OrderAlertRoles(TaskCogBase, name="order_alert_roles"):
    """Sets up and serves the alert-role buttons."""

    def __init__(self, bot) -> None:
        self.bot = bot

    def cog_load(self) -> None:
        self.bot.add_view(OrderAlertRolesView())

    def _visible_role(self, guild: discord.Guild) -> discord.Role | None:
        """Who may see the channel: the war guild's Nederlander role."""
        configured = (self.config.get("war_guild") or {}).get("nederlander_role_id")
        return (guild.get_role(int(configured)) if configured else None) or discord.utils.get(
            guild.roles, name="Nederlander"
        )

    @app_commands.command(
        name="meldingrollen",
        description="Maak de Bounty/Contract-rollen en het kanaal met knoppen aan (of ververs ze).",
    )
    @app_commands.describe(zichtbaar_voor="Rol die het kanaal ziet (standaard: Nederlander)")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def meldingrollen(
        self, interaction: discord.Interaction, zichtbaar_voor: Optional[discord.Role] = None
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        viewer = zichtbaar_voor or self._visible_role(guild)
        if viewer is None:
            await interaction.followup.send(
                "❌ Ik vind de rol Nederlander niet. Geef met `zichtbaar_voor` aan wie het kanaal ziet.",
                ephemeral=True,
            )
            return

        state = await load_state(self._db, guild.id)
        try:
            roles = await self._ensure_roles(guild, state)
            category, channel = await self._ensure_channel(guild, state, viewer)
            message = await self._ensure_message(channel, state)
        except discord.HTTPException as exc:
            await interaction.followup.send(f"❌ Aanmaken mislukt: {exc}", ephemeral=True)
            return

        state.update(
            category_id=category.id, channel_id=channel.id, message_id=message.id,
            roles={kind: role.id for kind, role in roles.items()},
        )
        await save_state(self._db, guild.id, state)
        await interaction.followup.send(
            f"✅ Klaar: {channel.mention} in **{category.name}** (zichtbaar voor {viewer.mention}).\n"
            f"Rollen: {', '.join(r.mention for r in roles.values())}",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _ensure_roles(self, guild: discord.Guild, state: dict) -> dict[str, discord.Role]:
        roles: dict[str, discord.Role] = {}
        for kind, name in ROLE_NAMES.items():
            stored = (state.get("roles") or {}).get(kind)
            role = (guild.get_role(int(stored)) if stored else None) or discord.utils.get(
                guild.roles, name=name
            )
            roles[kind] = role or await guild.create_role(
                name=name, mentionable=False, reason=_REASON
            )
        return roles

    async def _ensure_channel(
        self, guild: discord.Guild, state: dict, viewer: discord.Role
    ) -> tuple[discord.CategoryChannel, discord.TextChannel]:
        hidden = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            viewer: discord.PermissionOverwrite(view_channel=True, read_message_history=True),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, manage_messages=True, embed_links=True
            ),
        }
        category = guild.get_channel(state.get("category_id") or 0)
        if not isinstance(category, discord.CategoryChannel):
            category = await guild.create_category(_CATEGORY_NAME, overwrites=hidden, reason=_REASON)

        # Nobody types in the channel; the buttons are all it is for.
        read_only = dict(hidden)
        read_only[viewer] = discord.PermissionOverwrite(
            view_channel=True, read_message_history=True, send_messages=False,
            add_reactions=False, create_public_threads=False,
        )
        channel = guild.get_channel(state.get("channel_id") or 0)
        if not isinstance(channel, discord.TextChannel):
            channel = await guild.create_text_channel(
                _CHANNEL_NAME, category=category, overwrites=read_only, reason=_REASON
            )
        return category, channel

    async def _ensure_message(self, channel: discord.TextChannel, state: dict) -> discord.Message:
        view = OrderAlertRolesView()
        if state.get("message_id"):
            try:
                message = await channel.fetch_message(int(state["message_id"]))
                return await message.edit(embed=_embed(), view=view)
            except discord.NotFound:
                pass
        return await channel.send(embed=_embed(), view=view)


async def setup(bot) -> None:
    await bot.add_cog(OrderAlertRoles(bot))
