"""
Role assignment cog — self-assign menus, automatic on-join roles, and a
moderator removal command.

Slash commands (all gated on Manage Roles):
  /rolemenu create — post an embed with a role select menu members use to
                     give themselves roles (admin picks the roles from a menu)
  /autorole add    — open an embed with a role menu to add on-join roles
  /autorole remove — stop giving a role on join
  /autorole list   — show the server's auto-roles (ephemeral embed)
  /role take       — remove a role from a member

**Self-assign menus.** Each posted menu is a persistent view: one Select
with the fixed custom_id `SELF_ROLE_SELECT_ID`, registered once at cog load
so menus keep working across restarts. The callback looks up the menu's
roles by message id, so the stored config — not the client-sent values —
is the source of truth. Picking a role toggles it: added if the member
lacks it, removed if they have it.

**Safety rules.** Discord only lets an account assign roles strictly below
its own highest role. The bot enforces the same rule for the *invoker*
(unless they own the server) and checks its own position, so Manage Roles
can't be used to hand out a role above the moderator. Roles carrying
moderator-level permissions (`discord.Permissions.elevated()`, e.g.
Administrator, Ban Members) are refused for auto-roles and self-assign
menus, since either would hand them to arbitrary members.

**Membership Screening.** In servers with rules screening, a new member
joins with `pending=True`. Auto-roles are held back until they accept the
rules (detected via `on_member_update`). Bots never receive auto-roles.

Requires the privileged **Server Members** intent (enabled in Connection.py
and in the Developer Portal) — without it Discord never sends join events.

State is persisted in `data/Roles.json`:
  {"auto_roles": {"<guild_id>": [<role_id>, ...]},
   "menus": {"<message_id>": {"guild_id": int, "channel_id": int,
                               "role_ids": [<role_id>, ...]}}}
Writes are atomic (write-tmp + rename) and loads tolerate corrupted files by
quarantining them and starting fresh.
"""

import json
import logging
import os
from datetime import datetime, timezone
from typing import TypedDict

import discord
from discord import app_commands
from discord.ext import commands

logger = logging.getLogger(__name__)


class RoleMenu(TypedDict):
    """Shape of one self-assign menu record, keyed by its message id."""

    guild_id: int
    channel_id: int
    role_ids: list[int]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DATA_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "data")
DATA_PATH = os.path.join(_DATA_DIR, "Roles.json")

EMBED_COLOUR = discord.Colour(0xFDA2F5)

# Fixed custom_id shared by every posted self-assign menu; the persistent view
# registered at cog load matches on it after a restart.
SELF_ROLE_SELECT_ID = "pekkabot:rolemenu"

# Discord caps a select menu at 25 options / 25 picked values.
MAX_MENU_ROLES = 25

# How long the admin-only setup menus stay usable before they're disabled.
ADMIN_MENU_TIMEOUT_SECONDS = 300

# Role mentions in replies are for display only; never ping anyone.
_NO_MENTIONS = discord.AllowedMentions.none()

_ELEVATED_PERMISSIONS = discord.Permissions.elevated()


# ---------------------------------------------------------------------------
# Generic helpers (no module-state dependencies)
# ---------------------------------------------------------------------------

def _atomic_write_json(path: str, payload: object) -> None:
    """Write JSON to <path>.tmp, then os.replace it over the real file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp_path, path)


def _assignability_problem(role: discord.Role, actor: discord.Member) -> str | None:
    """
    Explain why `actor` may not assign `role` via the bot, or None if they may.

    Checks the role itself (not @everyone, not integration-managed), the
    bot's permission and hierarchy position, and the actor's hierarchy
    position. The server owner bypasses the actor hierarchy check, matching
    Discord's own rules.
    """
    guild = role.guild
    me = guild.me
    if role.is_default():
        return "`@everyone` can't be assigned — every member already has it."
    if role.managed:
        return f"{role.mention} is managed by an integration (bot, booster, or subscription)."
    if not me.guild_permissions.manage_roles:
        return "I need the **Manage Roles** permission to assign roles."
    if role >= me.top_role:
        return (
            f"{role.mention} is at or above my highest role ({me.top_role.mention}). "
            "Move my role above it in *Server Settings → Roles*."
        )
    if actor.id != guild.owner_id and role >= actor.top_role:
        return f"{role.mention} is at or above your highest role, so you can't assign it."
    return None


def _elevation_problem(role: discord.Role) -> str | None:
    """Explain why `role` is too powerful to hand out automatically, or None."""
    if role.permissions.value & _ELEVATED_PERMISSIONS.value:
        return (
            f"{role.mention} has moderator-level permissions and can't be given "
            "automatically or self-assigned."
        )
    return None


def _split_by_problem(
    roles: list[discord.Role], actor: discord.Member
) -> tuple[list[discord.Role], list[str]]:
    """Partition picked roles into (allowed roles, rejection messages) for menus."""
    allowed: list[discord.Role] = []
    rejected: list[str] = []
    for role in roles:
        problem = _assignability_problem(role, actor) or _elevation_problem(role)
        if problem:
            rejected.append(problem)
        else:
            allowed.append(role)
    return allowed, rejected


def _mention_list(role_ids: list[int], guild: discord.Guild) -> str:
    """Render stored role ids as bullet lines, flagging deleted/unassignable ones."""
    lines = []
    for role_id in role_ids:
        role = guild.get_role(role_id)
        if role is None:
            lines.append(f"- `{role_id}` (deleted — will be skipped)")
        elif not role.is_assignable() or not guild.me.guild_permissions.manage_roles:
            lines.append(f"- {role.mention} ⚠️ I can't assign this — check my role position")
        elif _elevation_problem(role):
            lines.append(f"- {role.mention} ⚠️ has moderator permissions — will be skipped")
        else:
            lines.append(f"- {role.mention}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Persistence (Roles.json)
# ---------------------------------------------------------------------------

def _empty_state() -> dict:
    return {"auto_roles": {}, "menus": {}}


def _load_state() -> dict:
    """
    Read the persisted role config. Missing file → empty state. Corrupt
    file → quarantined to Roles.json.bad-<timestamp> and started fresh.
    """
    if not os.path.exists(DATA_PATH):
        return _empty_state()
    try:
        with open(DATA_PATH) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise json.JSONDecodeError("not an object", "", 0)
    except json.JSONDecodeError:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        bad_path = f"{DATA_PATH}.bad-{stamp}"
        try:
            os.replace(DATA_PATH, bad_path)
            logger.error(
                "Corrupted Roles.json quarantined to %s; starting with empty state", bad_path
            )
        except OSError:
            logger.exception("Could not quarantine corrupted %s", DATA_PATH)
        return _empty_state()
    data.setdefault("auto_roles", {})
    data.setdefault("menus", {})
    return data


def _save_state(state: dict) -> None:
    _atomic_write_json(DATA_PATH, state)


# ---------------------------------------------------------------------------
# Views (embed menus)
# ---------------------------------------------------------------------------

class _AdminMenuView(discord.ui.View):
    """
    Base for ephemeral, admin-only setup menus.

    Locks the menu to the invoking user and disables it on timeout so a
    stale menu can't be clicked into an error.
    """

    def __init__(self, cog: "Roles", origin: discord.Interaction):
        super().__init__(timeout=ADMIN_MENU_TIMEOUT_SECONDS)
        self.cog = cog
        self.origin = origin

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.origin.user.id

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        try:
            await self.origin.edit_original_response(view=self)
        except discord.HTTPException:
            # The ephemeral message may already be dismissed; nothing to disable.
            pass


class AutoRoleAddView(_AdminMenuView):
    """Ephemeral embed menu for picking roles to add to the server's auto-roles."""

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="Pick roles new members should receive",
        min_values=1,
        max_values=MAX_MENU_ROLES,
    )
    async def pick(self, interaction: discord.Interaction, select: discord.ui.RoleSelect) -> None:
        allowed, rejected = _split_by_problem(select.values, interaction.user)
        added = self.cog._add_auto_roles(interaction.guild_id, allowed)
        embed = self.cog._auto_roles_embed(interaction.guild)
        if added:
            embed.add_field(
                name="Just added", value="\n".join(r.mention for r in added), inline=False
            )
        already = [role for role in allowed if role not in added]
        if already:
            embed.add_field(
                name="Already auto-roles",
                value="\n".join(r.mention for r in already),
                inline=False,
            )
        if rejected:
            embed.add_field(name="Skipped", value="\n".join(rejected)[:1024], inline=False)
        await interaction.response.edit_message(embed=embed, view=self)


class RoleMenuSetupView(_AdminMenuView):
    """Ephemeral embed menu for picking which roles a new self-assign menu offers."""

    def __init__(
        self,
        cog: "Roles",
        origin: discord.Interaction,
        channel: discord.TextChannel,
        panel_embed: discord.Embed,
    ):
        super().__init__(cog, origin)
        self.channel = channel
        self.panel_embed = panel_embed

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="Pick roles members can give themselves",
        min_values=1,
        max_values=MAX_MENU_ROLES,
    )
    async def pick(self, interaction: discord.Interaction, select: discord.ui.RoleSelect) -> None:
        allowed, rejected = _split_by_problem(select.values, interaction.user)
        skipped_note = ("\n\n**Skipped:**\n" + "\n".join(rejected)) if rejected else ""
        if not allowed:
            await interaction.response.edit_message(
                content="None of those roles can be offered. Pick others." + skipped_note,
                view=self,
                allowed_mentions=_NO_MENTIONS,
            )
            return
        allowed.sort(key=lambda role: role.position, reverse=True)
        try:
            message = await self.channel.send(
                embed=self.panel_embed, view=SelfRoleMenuView(self.cog, allowed)
            )
        except discord.HTTPException as e:
            await interaction.response.edit_message(
                content=f"Failed to post the menu in {self.channel.mention}: {e}.", view=self
            )
            return
        self.cog._register_menu(message, allowed)
        self.stop()
        await interaction.response.edit_message(
            content=(
                f"Posted a role menu in {self.channel.mention} offering "
                f"{', '.join(r.mention for r in allowed)}. Delete that message to retire it."
                + skipped_note
            ),
            embed=None,
            view=None,
            allowed_mentions=_NO_MENTIONS,
        )


class SelfRoleMenuView(discord.ui.View):
    """
    Persistent public view attached to every posted self-assign menu.

    Built with options when posting or refreshing a menu; built empty at cog
    load purely so discord.py can route clicks on menus posted before a
    restart (it matches on `SELF_ROLE_SELECT_ID`, not on the options).
    """

    def __init__(self, cog: "Roles", roles: list[discord.Role] | None = None):
        super().__init__(timeout=None)
        self.cog = cog
        roles = roles or []
        self.select = discord.ui.Select(
            custom_id=SELF_ROLE_SELECT_ID,
            placeholder="Pick a role to add or remove it",
            min_values=1,
            max_values=max(len(roles), 1),
            options=[discord.SelectOption(label=role.name, value=str(role.id)) for role in roles],
        )
        self.select.callback = self._on_select
        self.add_item(self.select)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        await self.cog._toggle_self_roles(interaction)


# ---------------------------------------------------------------------------
# Cog
# ---------------------------------------------------------------------------

class Roles(commands.Cog):
    """Cog for self-assign role menus, on-join auto-roles, and /role take."""

    def __init__(self, client):
        self.client = client
        self.state = _load_state()

    async def cog_load(self):
        # Route clicks on menus posted before this process started.
        self.client.add_view(SelfRoleMenuView(self))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """
        Hard-gate every slash command in this cog on Manage Roles.

        The groups' default_permissions is only a Discord-side hint that
        admins can override in Server Settings → Integrations; this is the
        server-side enforcement. It does not apply to the public role menus,
        which are component interactions handled by SelfRoleMenuView.
        """
        if interaction.permissions.manage_roles:
            return True
        await interaction.response.send_message(
            "You need the **Manage Roles** permission to use role commands.",
            ephemeral=True,
        )
        return False

    # -----------------------------------------------------------------------
    # Self-assign menus (/rolemenu)
    # -----------------------------------------------------------------------

    rolemenu_group = app_commands.Group(
        name="rolemenu",
        description="Post menus that let members pick their own roles.",
        default_permissions=discord.Permissions(manage_roles=True),
        guild_only=True,
    )

    @rolemenu_group.command(name="create", description="Post a self-assign role menu.")
    @app_commands.describe(
        channel="Where to post the menu",
        title="Embed title shown above the menu",
        description="Embed text shown above the menu",
    )
    async def rolemenu_create(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        title: app_commands.Range[str, 1, 256] = "Pick your roles",
        description: app_commands.Range[str, 1, 2000] | None = None,
    ) -> None:
        """Check channel access, then open the admin menu for choosing the roles."""
        if not channel.permissions_for(interaction.user).send_messages:
            await interaction.response.send_message(
                f"You don't have permission to send messages in {channel.mention}.",
                ephemeral=True,
            )
            return
        bot_perms = channel.permissions_for(interaction.guild.me)
        if not (bot_perms.view_channel and bot_perms.send_messages and bot_perms.embed_links):
            await interaction.response.send_message(
                f"I need **View Channel**, **Send Messages**, and **Embed Links** in "
                f"{channel.mention} to post a menu there.",
                ephemeral=True,
            )
            return
        panel_embed = discord.Embed(title=title, description=description, colour=EMBED_COLOUR)
        panel_embed.set_footer(text="Pick a role to add it; pick it again to remove it.")
        setup_embed = discord.Embed(
            title="New role menu",
            description=(
                f"Choose up to {MAX_MENU_ROLES} roles members in {channel.mention} can give "
                "themselves. The menu is posted as soon as you pick."
            ),
            colour=EMBED_COLOUR,
        )
        await interaction.response.send_message(
            embeds=[setup_embed, panel_embed],
            view=RoleMenuSetupView(self, interaction, channel, panel_embed),
            ephemeral=True,
        )

    # -----------------------------------------------------------------------
    # Automatic assignment config (/autorole)
    # -----------------------------------------------------------------------

    autorole_group = app_commands.Group(
        name="autorole",
        description="Configure roles given automatically to new members.",
        default_permissions=discord.Permissions(manage_roles=True),
        guild_only=True,
    )

    @autorole_group.command(name="add", description="Pick roles every new member receives.")
    async def autorole_add(self, interaction: discord.Interaction) -> None:
        """Open the admin embed menu; validation happens when roles are picked."""
        await interaction.response.send_message(
            embed=self._auto_roles_embed(interaction.guild),
            view=AutoRoleAddView(self, interaction),
            ephemeral=True,
            allowed_mentions=_NO_MENTIONS,
        )

    @autorole_group.command(name="remove", description="Stop giving this role to new members.")
    @app_commands.describe(role="The auto-role to remove")
    async def autorole_remove(self, interaction: discord.Interaction, role: discord.Role) -> None:
        """Drop `role` from this guild's auto-role list. Members who have it keep it."""
        if role.id not in self.state["auto_roles"].get(str(interaction.guild_id), []):
            await interaction.response.send_message(
                f"{role.mention} is not an auto-role.",
                ephemeral=True,
                allowed_mentions=_NO_MENTIONS,
            )
            return
        self._forget_role(interaction.guild_id, role.id)
        await interaction.response.send_message(
            f"New members will no longer receive {role.mention}. "
            "Members who already have it keep it.",
            ephemeral=True,
            allowed_mentions=_NO_MENTIONS,
        )

    @autorole_group.command(name="list", description="Show roles given to new members.")
    async def autorole_list(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            embed=self._auto_roles_embed(interaction.guild),
            ephemeral=True,
            allowed_mentions=_NO_MENTIONS,
        )

    # -----------------------------------------------------------------------
    # Moderator removal (/role)
    # -----------------------------------------------------------------------

    role_group = app_commands.Group(
        name="role",
        description="Moderate members' roles.",
        default_permissions=discord.Permissions(manage_roles=True),
        guild_only=True,
    )

    @role_group.command(name="take", description="Remove a role from a member.")
    @app_commands.describe(member="Who loses the role", role="The role to remove")
    async def take(
        self, interaction: discord.Interaction, member: discord.Member, role: discord.Role
    ) -> None:
        """Validate hierarchy, then remove `role` from `member`."""
        problem = _assignability_problem(role, interaction.user)
        if problem:
            await interaction.response.send_message(
                problem, ephemeral=True, allowed_mentions=_NO_MENTIONS
            )
            return
        if role not in member.roles:
            await interaction.response.send_message(
                f"{member.mention} doesn't have {role.mention}.",
                ephemeral=True,
                allowed_mentions=_NO_MENTIONS,
            )
            return
        reason = f"/role take by {interaction.user} ({interaction.user.id})"
        try:
            await member.remove_roles(role, reason=reason)
        except discord.HTTPException as e:
            await interaction.response.send_message(f"Failed to remove role: {e}.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"Removed {role.mention} from {member.mention}.",
            ephemeral=True,
            allowed_mentions=_NO_MENTIONS,
        )

    # -----------------------------------------------------------------------
    # Event listeners
    # -----------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        # Members held by Membership Screening get their roles in
        # on_member_update once they accept the rules.
        if member.bot or member.pending:
            return
        await self._apply_auto_roles(member)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if before.pending and not after.pending and not after.bot:
            await self._apply_auto_roles(after)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        self._forget_role(role.guild.id, role.id)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        self._forget_menus({payload.message_id})

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        self._forget_menus(payload.message_ids)

    # -----------------------------------------------------------------------
    # Private helpers
    # -----------------------------------------------------------------------

    def _auto_roles_embed(self, guild: discord.Guild) -> discord.Embed:
        """Embed describing the guild's current auto-roles."""
        role_ids = self.state["auto_roles"].get(str(guild.id), [])
        embed = discord.Embed(
            title="Auto-roles",
            description="New members receive these roles when they join.",
            colour=EMBED_COLOUR,
        )
        embed.add_field(
            name="Current",
            value=_mention_list(role_ids, guild)[:1024] if role_ids else "None yet.",
            inline=False,
        )
        return embed

    def _add_auto_roles(self, guild_id: int, roles: list[discord.Role]) -> list[discord.Role]:
        """Append validated roles to the guild's auto-roles; return the newly added ones."""
        role_ids = self.state["auto_roles"].setdefault(str(guild_id), [])
        added = [role for role in roles if role.id not in role_ids]
        if added:
            role_ids.extend(role.id for role in added)
            _save_state(self.state)
        elif not role_ids:
            # Don't leave an empty list behind from setdefault.
            del self.state["auto_roles"][str(guild_id)]
        return added

    def _register_menu(self, message: discord.Message, roles: list[discord.Role]) -> None:
        self.state["menus"][str(message.id)] = {
            "guild_id": message.guild.id,
            "channel_id": message.channel.id,
            "role_ids": [role.id for role in roles],
        }
        _save_state(self.state)

    def _forget_role(self, guild_id: int, role_id: int) -> None:
        """Remove a role from the guild's auto-roles and every role menu in that guild."""
        changed = False
        key = str(guild_id)
        auto = self.state["auto_roles"].get(key, [])
        if role_id in auto:
            auto.remove(role_id)
            if not auto:
                del self.state["auto_roles"][key]
            changed = True
        for menu in self.state["menus"].values():
            if menu["guild_id"] == guild_id and role_id in menu["role_ids"]:
                menu["role_ids"].remove(role_id)
                changed = True
        if changed:
            _save_state(self.state)

    def _forget_menus(self, message_ids: set[int]) -> None:
        removed = [mid for mid in map(str, message_ids) if self.state["menus"].pop(mid, None)]
        if removed:
            _save_state(self.state)

    async def _toggle_self_roles(self, interaction: discord.Interaction) -> None:
        """
        Toggle each picked menu role on the clicking member.

        Re-validates every role at click time (it may have been deleted,
        moved above the bot, or given elevated permissions since the menu
        was posted). The panel is re-rendered from the stored config, which
        both clears the member's pick and drops options for deleted roles.
        """
        menu: RoleMenu | None = self.state["menus"].get(str(interaction.message.id))
        if menu is None:
            await interaction.response.send_message(
                "This role menu is no longer active.", ephemeral=True
            )
            return
        guild = interaction.guild
        member = interaction.user
        picked = {int(value) for value in interaction.data.get("values", [])}
        live_roles = [
            role for role in map(guild.get_role, menu["role_ids"])
            if role is not None and role.is_assignable() and _elevation_problem(role) is None
        ]
        to_add, to_remove = [], []
        for role in live_roles:
            if role.id in picked:
                (to_remove if role in member.roles else to_add).append(role)
        unavailable = len(picked) - len(to_add) - len(to_remove)

        lines = []
        try:
            if to_add:
                await member.add_roles(*to_add, reason="Self-assign role menu")
                lines.append("Added " + ", ".join(r.mention for r in to_add) + ".")
            if to_remove:
                await member.remove_roles(*to_remove, reason="Self-assign role menu")
                lines.append("Removed " + ", ".join(r.mention for r in to_remove) + ".")
        except discord.HTTPException:
            logger.exception("Self-assign failed for member %s in guild %s", member.id, guild.id)
            lines.append("Something went wrong updating your roles — ask a moderator.")
        if unavailable:
            lines.append("Some picks aren't available right now and were skipped.")

        await interaction.response.edit_message(
            view=SelfRoleMenuView(self, live_roles) if live_roles else None
        )
        await interaction.followup.send(
            "\n".join(lines) or "No changes.", ephemeral=True, allowed_mentions=_NO_MENTIONS
        )

    async def _apply_auto_roles(self, member: discord.Member) -> None:
        """
        Give `member` every configured auto-role the bot can currently assign.

        Roles that were deleted, moved above the bot, or given elevated
        permissions are skipped with a warning rather than failing the batch.
        """
        guild = member.guild
        roles = []
        for role_id in self.state["auto_roles"].get(str(guild.id), []):
            role = guild.get_role(role_id)
            if role is None or not role.is_assignable() or _elevation_problem(role):
                logger.warning("Skipping unassignable auto-role %s in guild %s", role_id, guild.id)
                continue
            if role not in member.roles:
                roles.append(role)
        if not roles:
            return
        try:
            await member.add_roles(*roles, reason="Auto-role on join")
        except discord.HTTPException:
            logger.exception(
                "Failed to apply auto-roles to member %s in guild %s", member.id, guild.id
            )


async def setup(client):
    # discord.py extension entry point — called by `bot.load_extension`.
    await client.add_cog(Roles(client))
