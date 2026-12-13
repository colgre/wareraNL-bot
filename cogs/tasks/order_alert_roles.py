"""/meldingrollen — a channel with buttons to get the Bounty / Contract alert roles.

The order-aware bounty and contract alerts (``bounty_orders.py``,
``contract_orders.py``) ping roles instead of a whole MU.  There is a role per
level (``services.order_alerts.LEVELS``, CC per 1M damage) and an alert pings
every role up to its rate, so a member chooses from which value upwards they
are pinged.  Per kind a member holds one level: a button gives that level and
takes the member's other level of the same kind away; clicking the level they
have removes it.

This command sets up the roles, a "Meldingen" category and a read-only channel
with a button per level.  Running it again reuses what exists (ids are kept in
poll_state) and refreshes the message; the bot also does that at start-up, so
the buttons of an older message keep working after an update.
"""

from __future__ import annotations

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import tasks

from cogs.tasks._base import TaskCogBase
from services.order_alerts import (
    LEVELS,
    ROLE_NAMES,
    level_roles,
    load_state,
    role_name,
    save_state,
)

logger = logging.getLogger("discord_bot")

_CATEGORY_NAME = "Meldingen"
_CHANNEL_NAME = "meldingen-rollen"
_REASON = "meldingrollen: bounty/contract meldingen"

_STYLES = {"bounty": discord.ButtonStyle.success, "contract": discord.ButtonStyle.primary}
_ICONS = {"bounty": "💰", "contract": "📜"}
_PER_ROW = 5


class _LevelButton(discord.ui.Button):
    def __init__(self, kind: str, level: int, row: int) -> None:
        super().__init__(
            label=f"{_ICONS[kind]} {ROLE_NAMES[kind]} ≥{level}",
            style=_STYLES[kind],
            custom_id=f"order_alerts:{kind}:{level}",
            row=row,
        )
        self.kind = kind
        self.level = level

    async def callback(self, interaction: discord.Interaction) -> None:
        # Acknowledge first: the lookups and the role change below can take longer
        # than the 3 seconds Discord allows, which shows "Interaction failed".
        await interaction.response.defer(ephemeral=True)
        member = interaction.user
        db = getattr(interaction.client, "_ext_db", None)
        roles = await level_roles(interaction.guild, db, self.kind) if interaction.guild else {}
        role = roles.get(self.level)
        if role is None or not isinstance(member, discord.Member):
            await interaction.followup.send(
                "❌ Deze rol bestaat niet meer. Vraag een beheerder `/meldingrollen` uit te voeren.",
                ephemeral=True,
            )
            return
        name = ROLE_NAMES[self.kind]
        try:
            if role in member.roles:
                await member.remove_roles(role, reason=_REASON)
                text = f"✅ Je krijgt geen **{name}**-meldingen meer."
            else:
                await member.add_roles(role, reason=_REASON)
                others = [r for r in roles.values() if r is not None and r != role and r in member.roles]
                if others:
                    await member.remove_roles(*others, reason=_REASON)
                text = f"✅ Je krijgt nu **{name}**-meldingen vanaf **{self.level} CC per 1M**."
        except discord.HTTPException as exc:
            logger.warning("meldingrollen: could not change %s for %s: %s", role.name, member.id, exc)
            text = "❌ Dat lukte niet, probeer het later opnieuw."
        await interaction.followup.send(text, ephemeral=True)


class OrderAlertRolesView(discord.ui.View):
    """Persistent view: the buttons keep working after a restart."""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        row = 0
        for kind, levels in LEVELS.items():
            for index, level in enumerate(levels):
                self.add_item(_LevelButton(kind, level, row + index // _PER_ROW))
            row += -(-len(levels) // _PER_ROW)  # each kind starts on its own row


def _embed() -> discord.Embed:
    def levels(kind: str) -> str:
        return ", ".join(str(level) for level in LEVELS[kind])

    return discord.Embed(
        title="🔔 Meldingen",
        description=(
            "Kies vanaf welke waarde je gepingd wilt worden, in CC per 1M schade. Je krijgt "
            "een ping bij alles vanaf je gekozen waarde. Een andere knop van hetzelfde soort "
            "vervangt je keuze; klik nog een keer op je eigen keuze om de rol kwijt te raken.\n\n"
            f"💰 **{ROLE_NAMES['bounty']}** ({levels('bounty')}): er staat een bounty op een kant van "
            "een gevecht waar Nederland of jouw MU een order heeft.\n"
            f"📜 **{ROLE_NAMES['contract']}** ({levels('contract')}): er is een contract-veiling voor "
            "een kant waar Nederland of jouw MU een order heeft. Contracten kunnen niet onder de "
            f"{LEVELS['contract'][0]} CC per 1M.\n\n"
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
        self.refresh_on_start.start()

    def cog_unload(self) -> None:
        self.refresh_on_start.cancel()

    def _visible_role(self, guild: discord.Guild) -> discord.Role | None:
        """Who may see the channel: the war guild's Nederlander role."""
        configured = (self.config.get("war_guild") or {}).get("nederlander_role_id")
        return (guild.get_role(int(configured)) if configured else None) or discord.utils.get(
            guild.roles, name="Nederlander"
        )

    @app_commands.command(
        name="meldingrollen",
        description="Maak de Bounty/Contract-rollen per niveau en het kanaal met knoppen aan (of ververs ze).",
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

        try:
            roles, category, channel = await self._setup(guild, viewer)
        except discord.HTTPException as exc:
            await interaction.followup.send(f"❌ Aanmaken mislukt: {exc}", ephemeral=True)
            return
        count = sum(len(by_level) for by_level in roles.values())
        await interaction.followup.send(
            f"✅ Klaar: {channel.mention} in **{category.name}** (zichtbaar voor {viewer.mention}).\n"
            f"{count} rollen: " + ", ".join(
                f"`{role.name}`" for by_level in roles.values() for role in by_level.values()
            ),
            ephemeral=True,
        )

    async def _setup(self, guild: discord.Guild, viewer: discord.Role):
        """Make sure roles, channel and button message exist; remember their ids."""
        state = await load_state(self._db, guild.id)
        roles = await self._ensure_roles(guild, state)
        category, channel = await self._ensure_channel(guild, state, viewer)
        message = await self._ensure_message(channel, state)
        state.update(
            category_id=category.id, channel_id=channel.id, message_id=message.id,
            level_roles={
                kind: {str(level): role.id for level, role in by_level.items()}
                for kind, by_level in roles.items()
            },
        )
        await save_state(self._db, guild.id, state)
        return roles, category, channel

    @tasks.loop(count=1)
    async def refresh_on_start(self) -> None:
        """Bring the button message of every set-up guild up to date after a restart."""
        for guild in self.bot.guilds:
            try:
                if not (await load_state(self._db, guild.id)).get("message_id"):
                    continue
                viewer = self._visible_role(guild)
                if viewer is not None:
                    await self._setup(guild, viewer)
            except Exception:
                logger.exception("meldingrollen: refresh failed for guild %s", guild.id)

    @refresh_on_start.before_loop
    async def _before_refresh(self) -> None:
        await self._wait_for_services()

    async def _ensure_roles(
        self, guild: discord.Guild, state: dict
    ) -> dict[str, dict[int, discord.Role]]:
        roles: dict[str, dict[int, discord.Role]] = {}
        for kind in LEVELS:
            existing = await level_roles(guild, self._db, kind)
            roles[kind] = {}
            for level, role in existing.items():
                roles[kind][level] = role or await guild.create_role(
                    name=role_name(kind, level), mentionable=False, reason=_REASON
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
