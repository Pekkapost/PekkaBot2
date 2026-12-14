"""
Role assignment cog — reaction role menus and automatic on-join roles.

Slash commands (all Administrator-only, and hidden from everyone else):
  /rolemenu create — post a reaction role menu (admin picks the roles from a menu)
  /rolemenu edit   — change an existing menu's roles, each role's reaction
                     emote, the title, or the intro text; or delete it
  /autorole add    — open an embed with a role menu to add on-join roles
  /autorole remove — stop giving a role on join
  /autorole list   — show the server's auto-roles (ephemeral embed)

**Reaction role menus.** Each posted menu is an embed with one `<emote> @Role`
line per role, and the bot reacts with every emote
so members can click them. Reacting gives the role; removing the reaction
takes it away. Reactions are handled with the raw events, so menus keep
working across restarts without any message cache. New roles get a default
letter emote (🇦, 🇧, …) until an admin picks another. Admin edits are saved
and pushed to the posted message (embed and reactions) immediately.

Menus saved by earlier versions are brought up to date once the bot
connects (`_convert_legacy_menus`) or on first edit: dropdown-era menus (no
`role_emojis`) lose the dropdown and get default emotes, and per-role
descriptions (`role_descriptions`, since removed) are dropped.

**Safety rules.** Discord only lets an account assign roles strictly below
its own highest role. The bot enforces the same rule for the *invoker*
(unless they own the server) and checks its own position, so an admin
can't use the bot to hand out a role above their own. Roles carrying
moderator-level permissions (`discord.Permissions.elevated()`, e.g.
Administrator, Ban Members) are refused for auto-roles and role menus,
since either would hand them to arbitrary members. Every role is
re-checked when a member reacts.

**Membership Screening.** In servers with rules screening, a new member
joins with `pending=True`. Auto-roles are held back until they accept the
rules (detected via `on_member_update`). Bots never receive auto-roles.

Requires the privileged **Server Members** intent (enabled in Connection.py
and in the Developer Portal) — without it Discord never sends join events.

State is persisted in `data/Roles.json`:
  {"auto_roles": {"<guild_id>": [<role_id>, ...]},
   "menus": {"<message_id>": RoleMenu}}
Writes are atomic (write-tmp + rename) and loads tolerate corrupted files by
quarantining them and starting fresh.
"""

import copy
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import TypedDict

import discord
from discord import app_commands
from discord.ext import commands

# Optional: maps Discord's built-in emoji names (:fire:) to the emoji itself.
# Without it the bot still works; built-in emoji just have to be pasted.
try:
    import emoji as emoji_lib
except ImportError:
    emoji_lib = None

logger = logging.getLogger(__name__)


class RoleMenu(TypedDict):
    """Shape of one reaction role menu record, keyed by its message id."""

    guild_id: int
    channel_id: int
    title: str
    description: str | None
    role_ids: list[int]
    # Keyed by str(role_id) because JSON object keys are always strings.
    # Emotes are stored as Discord renders them: "🔥" or "<:name:id>".
    role_emojis: dict[str, str]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DATA_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "data")
DATA_PATH = os.path.join(_DATA_DIR, "Roles.json")

EMBED_COLOUR = discord.Colour(0xFDA2F5)

# Discord allows 20 distinct reactions per message, which caps a menu's roles.
MAX_MENU_ROLES = 20
# Role pickers (auto-roles) aren't limited by reactions; 25 is Discord's
# cap on values picked in one select menu.
MAX_PICKED_ROLES = 25

# The menu embed holds the intro text plus one "<emote> <@&id>" line per
# role, which fits within Discord's 4096 embed-description limit. Expanding
# `:emote:` shortcodes in the intro can grow it past that, so edits are also
# checked against MAX_EMBED_DESCRIPTION_LEN at save time (see
# `_menu_text_problem`).
MAX_MENU_INTRO_LEN = 750
MAX_EMBED_DESCRIPTION_LEN = 4096

# Discord's caps on modal Label text and its hint line.
_LABEL_TEXT_LEN = 45
_LABEL_HINT_LEN = 100

DEFAULT_MENU_TITLE = "Pick your roles"
MENU_FOOTER = "React to get a role. Remove your reaction to drop it."

# Regional indicator letters 🇦..🇿, handed out to roles that don't have an
# emote yet so a new menu works before the admin customises it.
_DEFAULT_EMOJIS = [chr(0x1F1E6 + offset) for offset in range(26)]

# How long the admin-only setup/edit menus stay usable before they're disabled.
ADMIN_MENU_TIMEOUT_SECONDS = 300

# Role mentions in replies are for display only; never ping anyone.
_NO_MENTIONS = discord.AllowedMentions.none()

_ELEVATED_PERMISSIONS = discord.Permissions.elevated()

# Custom emoji markup as Discord renders it: <:name:id> or <a:name:id>.
_CUSTOM_EMOJI_PATTERN = re.compile(r"<a?:(\w{2,32}):(\d{15,25})>")
# Existing custom-emoji markup (group 1, left alone) or a :shortcode: (group 2).
# Built-in names can contain + and - (:+1:, :-1:).
_EMOJI_TOKEN_PATTERN = re.compile(r"(<a?:\w{2,32}:\d{15,25}>)|:([\w+-]{2,32}):")

# Unicode emoji can be written with or without this invisible "emoji style"
# selector; drop it when comparing so 🙂 and 🙂️ count as the same emote.
_VARIATION_SELECTOR = "️"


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


def _is_usable(role: discord.Role | None) -> bool:
    """True if the bot can hand `role` out right now (exists, below the bot, not elevated)."""
    return role is not None and role.is_assignable() and _elevation_problem(role) is None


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


def _sorted_by_position(roles: list[discord.Role]) -> list[discord.Role]:
    """Highest role first, matching the order Discord shows in the member list."""
    return sorted(roles, key=lambda role: role.position, reverse=True)


# ---- emotes ----

def _builtin_emoji(name: str) -> str | None:
    """Discord's built-in emoji for a shortcode name (`fire` → 🔥), or None."""
    if emoji_lib is None:
        return None
    shortcode = f":{name}:"
    converted = emoji_lib.emojize(shortcode, language="alias")
    return converted if converted != shortcode else None


def _expand_emoji(text: str, guild: discord.Guild) -> str:
    """
    Turn `:name:` into this server's emote of that name, or a built-in emoji.

    Modals don't convert shortcodes the way the chat box does, so without
    this an admin typing `:pepehappy:` or `:fire:` gets the literal text.
    Server emotes win (exact case, then case-insensitive), then built-in
    emoji via the optional `emoji` package. Unknown names and emotes the bot
    can't use are left as typed. Existing `<:name:id>` markup and pasted
    Unicode emoji pass through unchanged.
    """
    usable = [emote for emote in guild.emojis if emote.is_usable()]

    def replace(match: re.Match) -> str:
        if match.group(1):
            return match.group(1)
        name = match.group(2)
        emote = discord.utils.get(usable, name=name) or next(
            (emote for emote in usable if emote.name.lower() == name.lower()), None
        )
        if emote:
            return str(emote)
        return _builtin_emoji(name) or match.group(0)

    return _EMOJI_TOKEN_PATTERN.sub(replace, text)


def _collapse_emoji(text: str | None) -> str | None:
    """Inverse of `_expand_emoji` for pre-filling modals: `<:name:id>` → `:name:`."""
    return _CUSTOM_EMOJI_PATTERN.sub(r":\1:", text) if text else text


def _emoji_key(emoji: str | discord.PartialEmoji | discord.Emoji) -> str:
    """Identity for comparing emotes: a custom emote's id, or the normalised Unicode."""
    if isinstance(emoji, str):
        emoji = discord.PartialEmoji.from_str(emoji)
    if emoji.id:
        return str(emoji.id)
    return emoji.name.replace(_VARIATION_SELECTOR, "")


def _parse_emote(raw: str, guild: discord.Guild) -> tuple[str | None, str | None]:
    """
    Turn admin input into a single reaction emote: (emote, None) or (None, problem).

    Accepts one pasted Unicode emoji, this server's emote by `:name:`, or
    `<:name:id>` markup for one of this server's emotes. Discord itself has
    the final say on Unicode — the caller test-reacts before saving.
    """
    text = _expand_emoji(raw.strip(), guild)
    if not text:
        return None, "Enter an emote."
    custom = _CUSTOM_EMOJI_PATTERN.fullmatch(text)
    if custom:
        if int(custom.group(2)) not in {emote.id for emote in guild.emojis if emote.is_usable()}:
            return None, f"{text} isn't an emote from this server that I can use."
        return text, None
    is_keycap = "⃣" in text
    looks_like_text = any(
        char.isascii() and (char.isalpha() or char.isspace() or char in ":<>")
        or (char.isascii() and char.isdigit() and not is_keycap)
        for char in text
    )
    if looks_like_text or len(text) > 16:
        return None, (
            f"`{raw.strip()}` isn't a single emote. "
            + (
                "Type an emoji's name (like `:fire:`), paste one (like 🔥), or "
                if emoji_lib is not None
                else "Paste a standard emoji (like 🔥) or "
            )
            + "type one of this server's emotes by name (like `:pepehappy:`)."
        )
    return text, None


# ---- menus ----

def _menu_roles(menu: RoleMenu, guild: discord.Guild) -> list[discord.Role]:
    """The menu's roles the bot can currently hand out, in stored order."""
    return [role for role in map(guild.get_role, menu["role_ids"]) if _is_usable(role)]


def _needs_upgrade(menu: dict) -> bool:
    """True for menus saved by earlier versions (dropdown-era or with role descriptions)."""
    return "role_emojis" not in menu or "role_descriptions" in menu


def _fill_default_emojis(menu: RoleMenu) -> None:
    """Give every role without an emote the first unused default letter."""
    used = {_emoji_key(emoji) for emoji in menu["role_emojis"].values()}
    spare = (emoji for emoji in _DEFAULT_EMOJIS if _emoji_key(emoji) not in used)
    for role_id in menu["role_ids"]:
        if str(role_id) not in menu["role_emojis"]:
            menu["role_emojis"][str(role_id)] = next(spare)


def _menu_embed(menu: RoleMenu, roles: list[discord.Role]) -> discord.Embed:
    """The public embed: title, optional intro, then one `<emote> @Role` line per role."""
    lines = []
    if menu["description"]:
        lines += [menu["description"], ""]
    for role in roles:
        emoji = menu["role_emojis"].get(str(role.id))
        lines.append(f"{emoji} {role.mention}" if emoji else role.mention)
    embed = discord.Embed(
        title=menu["title"], description="\n".join(lines) or None, colour=EMBED_COLOUR
    )
    embed.set_footer(text=MENU_FOOTER)
    return embed


def _menu_text_problem(menu: RoleMenu, guild: discord.Guild) -> str | None:
    """Explain why `menu` won't fit in one embed, or None if it does."""
    length = len(_menu_embed(menu, _menu_roles(menu, guild)).description or "")
    if length <= MAX_EMBED_DESCRIPTION_LEN:
        return None
    return (
        f"That would make the menu {length} characters long, over Discord's "
        f"{MAX_EMBED_DESCRIPTION_LEN} limit (each custom emote counts as about 25). "
        "Shorten the intro text. Nothing changed."
    )


async def _report_component_error(
    interaction: discord.Interaction, error: Exception, detailed: bool
) -> None:
    """
    Log a failed menu interaction and tell the user instead of "This interaction failed".

    `detailed` includes the exception summary; only use it for admin-only menus.
    """
    logger.error("Unhandled error in role menu interaction", exc_info=error)
    notice = (
        f"Something went wrong: `{type(error).__name__}: {error}`"[:1900]
        + "\nFull details are in `output.log`."
        if detailed
        else "Something went wrong with this role menu — please tell an admin."
    )
    try:
        if interaction.response.is_done():
            await interaction.followup.send(notice, ephemeral=True)
        else:
            await interaction.response.send_message(notice, ephemeral=True)
    except discord.HTTPException:
        logger.exception("Could not report a role menu error to the user")


async def _sync_reactions(
    message: discord.Message, menu: RoleMenu, roles: list[discord.Role]
) -> None:
    """
    Make the bot's reactions on `message` match the menu's emotes.

    Adds any missing emote and clears reactions that no longer belong to a
    role (falling back to removing just the bot's own when it lacks Manage
    Messages). Raises discord.HTTPException on failure.
    """
    wanted: dict[str, str] = {}
    for role in roles:
        emoji = menu["role_emojis"].get(str(role.id))
        if emoji:
            wanted[_emoji_key(emoji)] = emoji
    existing = {_emoji_key(reaction.emoji): reaction for reaction in message.reactions}
    for key, emoji in wanted.items():
        if key not in existing or not existing[key].me:
            await message.add_reaction(emoji)
    for key, reaction in existing.items():
        if key in wanted:
            continue
        try:
            await message.clear_reaction(reaction.emoji)
        except discord.Forbidden:
            if reaction.me:
                await message.remove_reaction(reaction.emoji, message.guild.me)


# ---------------------------------------------------------------------------
# Persistence (Roles.json)
# ---------------------------------------------------------------------------

def _empty_state() -> dict:
    return {"auto_roles": {}, "menus": {}}


def _load_state() -> dict:
    """
    Read the persisted role config. Missing file → empty state. Corrupt
    file → quarantined to Roles.json.bad-<timestamp> and started fresh.

    Old menu fields are deliberately left as-is: a missing `role_emojis` or a
    leftover `role_descriptions` marks a menu that `Roles._upgrade_menu`
    still needs to update on Discord, not just on disk.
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
# Views and modals (admin-only)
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

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await _report_component_error(interaction, error, detailed=True)


class AutoRoleAddView(_AdminMenuView):
    """Ephemeral embed menu for picking roles to add to the server's auto-roles."""

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="Pick roles new members should receive",
        min_values=1,
        max_values=MAX_PICKED_ROLES,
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
    """
    Ephemeral embed menu for picking which roles a new reaction menu offers.

    Picking posts the menu (with default letter emotes), then swaps this
    message to the editor so the admin can set emotes and descriptions.
    """

    def __init__(
        self,
        cog: "Roles",
        origin: discord.Interaction,
        channel: discord.TextChannel,
        title: str,
        description: str | None,
    ):
        super().__init__(cog, origin)
        self.channel = channel
        self.title = title
        self.description = description

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="Pick roles members can give themselves",
        min_values=1,
        max_values=MAX_MENU_ROLES,
    )
    async def pick(self, interaction: discord.Interaction, select: discord.ui.RoleSelect) -> None:
        allowed, rejected = _split_by_problem(select.values, interaction.user)
        skipped_note = ("**Skipped:**\n" + "\n".join(rejected)) if rejected else ""
        if not allowed:
            await interaction.response.edit_message(
                content="None of those roles can be offered. Pick others.\n\n" + skipped_note,
                view=self,
                allowed_mentions=_NO_MENTIONS,
            )
            return
        allowed = _sorted_by_position(allowed)
        menu: RoleMenu = {
            "guild_id": interaction.guild_id,
            "channel_id": self.channel.id,
            "title": self.title,
            "description": self.description,
            "role_ids": [role.id for role in allowed],
            "role_emojis": {},
        }
        _fill_default_emojis(menu)
        problem = _menu_text_problem(menu, interaction.guild)
        if problem:
            await interaction.response.edit_message(content=problem, view=self)
            return
        # Adding one reaction per role can take several seconds.
        await interaction.response.defer()
        try:
            message = await self.channel.send(embed=_menu_embed(menu, allowed))
        except discord.HTTPException as e:
            await interaction.edit_original_response(
                content=f"Failed to post the menu in {self.channel.mention}: {e}.", view=self
            )
            return
        self.cog._register_menu(message.id, menu)
        self.stop()
        try:
            await _sync_reactions(message, menu, allowed)
            reaction_note = ""
        except discord.HTTPException as e:
            reaction_note = f"Couldn't add every reaction: {e}."
        note = (
            f"Posted in {self.channel.mention} with letter emotes. Use **Change a role's "
            "emote** below to pick your own."
        )
        await RoleMenuEditorView.show(
            self.cog,
            interaction,
            self.origin,
            message.id,
            "\n\n".join(filter(None, [note, reaction_note, skipped_note])),
        )


class RoleMenuEditorView(_AdminMenuView):
    """
    Ephemeral editor for one posted menu.

    Every change is saved and pushed to the posted message immediately, then
    the editor re-renders itself (a fresh view, so select defaults and the
    per-role options always reflect the saved state).
    """

    def __init__(
        self, cog: "Roles", origin: discord.Interaction, message_id: int, guild: discord.Guild
    ):
        super().__init__(cog, origin)
        self.message_id = message_id
        self.confirm_delete = False
        menu = cog.state["menus"][str(message_id)]
        current = [role for role in map(guild.get_role, menu["role_ids"]) if role is not None]

        self.roles_select = discord.ui.RoleSelect(
            placeholder="Change which roles the menu offers",
            min_values=1,
            max_values=MAX_MENU_ROLES,
            default_values=current,
            row=0,
        )
        self.roles_select.callback = self._on_roles
        self.add_item(self.roles_select)

        self.line_select = discord.ui.Select(
            placeholder="Change a role's emote",
            options=[
                discord.SelectOption(
                    label=role.name,
                    value=str(role.id),
                    emoji=menu["role_emojis"].get(str(role.id)),
                )
                for role in current
            ] or [discord.SelectOption(label="No roles", value="0")],
            disabled=not current,
            row=1,
        )
        self.line_select.callback = self._on_line
        self.add_item(self.line_select)

        text_button = discord.ui.Button(label="Edit title & text", row=2)
        text_button.callback = self._on_text
        self.add_item(text_button)

        self.delete_button = discord.ui.Button(
            label="Delete menu", style=discord.ButtonStyle.danger, row=2
        )
        self.delete_button.callback = self._on_delete
        self.add_item(self.delete_button)

    @property
    def menu(self) -> RoleMenu:
        return self.cog.state["menus"][str(self.message_id)]

    @classmethod
    async def show(
        cls,
        cog: "Roles",
        interaction: discord.Interaction,
        origin: discord.Interaction,
        message_id: int,
        note: str = "",
    ) -> None:
        """Render the editor into the message `interaction` belongs to (or a new one)."""
        guild = interaction.guild
        menu = cog.state["menus"][str(message_id)]
        channel = guild.get_channel_or_thread(menu["channel_id"])
        jump = f"https://discord.com/channels/{guild.id}/{menu['channel_id']}/{message_id}"
        header = discord.Embed(
            title="Editing role menu",
            description=(
                f"[Posted menu]({jump}) in {channel.mention if channel else 'a deleted channel'}. "
                "Changes go live immediately. Preview:"
            ),
            colour=EMBED_COLOUR,
        )
        if note:
            header.add_field(name="Last change", value=note[:1024], inline=False)
        kwargs = dict(
            content=None,
            embeds=[header, _menu_embed(menu, _menu_roles(menu, guild))],
            view=cls(cog, origin, message_id, guild),
            allowed_mentions=_NO_MENTIONS,
        )
        if interaction.response.is_done():
            await interaction.edit_original_response(**kwargs)
        elif interaction.message is not None:
            await interaction.response.edit_message(**kwargs)
        else:
            del kwargs["content"]
            await interaction.response.send_message(ephemeral=True, **kwargs)

    async def apply(
        self, interaction: discord.Interaction, note: str, updated: RoleMenu
    ) -> None:
        """
        Commit `updated` (an edited copy of the menu), push it, and re-render the editor.

        Rejects the change, leaving saved state untouched, if the result
        wouldn't fit in one embed.
        """
        problem = _menu_text_problem(updated, interaction.guild)
        if problem:
            self.stop()
            await RoleMenuEditorView.show(
                self.cog, interaction, self.origin, self.message_id, problem
            )
            return
        if not interaction.response.is_done():
            # Pushing may add several reactions, which can take a few seconds.
            await interaction.response.defer()
        self.cog.state["menus"][str(self.message_id)] = updated
        _save_state(self.cog.state)
        problem = await self.cog._push_menu_update(interaction.guild, self.message_id)
        self.stop()
        if problem and str(self.message_id) not in self.cog.state["menus"]:
            # The posted message is gone, so the menu was retired; nothing to edit.
            await interaction.edit_original_response(
                content=problem, embeds=[], view=None, allowed_mentions=_NO_MENTIONS
            )
            return
        await RoleMenuEditorView.show(
            self.cog,
            interaction,
            self.origin,
            self.message_id,
            "\n".join(filter(None, [note, problem])),
        )

    async def _on_roles(self, interaction: discord.Interaction) -> None:
        """Replace the menu's role set; only newly added roles are re-validated."""
        menu = copy.deepcopy(self.menu)
        current_ids = set(menu["role_ids"])
        picked = self.roles_select.values
        new_roles = [role for role in picked if role.id not in current_ids]
        allowed_new, rejected = _split_by_problem(new_roles, interaction.user)
        final = _sorted_by_position(
            [role for role in picked if role.id in current_ids] + allowed_new
        )
        if not final:
            await RoleMenuEditorView.show(
                self.cog, interaction, self.origin, self.message_id,
                "A menu needs at least one role. Nothing changed.\n" + "\n".join(rejected),
            )
            self.stop()
            return
        final_ids = [role.id for role in final]
        removed = current_ids - set(final_ids)
        menu["role_ids"] = final_ids
        for role_id in removed:
            menu["role_emojis"].pop(str(role_id), None)
        _fill_default_emojis(menu)
        lines = []
        if allowed_new:
            lines.append("Added " + ", ".join(r.mention for r in allowed_new) + ".")
        if removed:
            lines.append(f"Removed {len(removed)} role(s).")
        lines += rejected
        await self.apply(interaction, "\n".join(lines) or "No changes.", menu)

    async def _on_line(self, interaction: discord.Interaction) -> None:
        role = interaction.guild.get_role(int(self.line_select.values[0]))
        if role is None:
            await RoleMenuEditorView.show(
                self.cog, interaction, self.origin, self.message_id, "That role was deleted."
            )
            self.stop()
            return
        await interaction.response.send_modal(RoleEmoteModal(self, role, interaction.guild))

    async def _on_text(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(MenuTextModal(self))

    async def _on_delete(self, interaction: discord.Interaction) -> None:
        """First click arms the button; second click deletes the posted menu."""
        if not self.confirm_delete:
            self.confirm_delete = True
            self.delete_button.label = "Click again to delete"
            await interaction.response.edit_message(view=self)
            return
        menu = self.menu
        channel = interaction.guild.get_channel_or_thread(menu["channel_id"])
        if channel is not None:
            try:
                await channel.get_partial_message(self.message_id).delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as e:
                await interaction.response.edit_message(
                    content=f"Couldn't delete the menu message: {e}.", view=self
                )
                return
        self.cog._forget_menus({self.message_id})
        self.stop()
        await interaction.response.edit_message(
            content="Role menu deleted.", embeds=[], view=None
        )


class _AdminModal(discord.ui.Modal):
    """Base for editor modals: report failures to the admin instead of failing silently."""

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await _report_component_error(interaction, error, detailed=True)


class RoleEmoteModal(_AdminModal, title="Change reaction emote"):
    """
    Modal for one role's reaction emote.

    Offers a dropdown of this server's emotes (no need to remember names)
    plus a box for a pasted standard emoji. Servers without usable emotes
    just get the box.
    """

    def __init__(self, editor: RoleMenuEditorView, role: discord.Role, guild: discord.Guild):
        super().__init__(timeout=ADMIN_MENU_TIMEOUT_SECONDS)
        self.editor = editor
        self.role = role
        self.current = editor.menu["role_emojis"].get(str(role.id))
        current_custom = _CUSTOM_EMOJI_PATTERN.fullmatch(self.current or "")

        emotes = sorted(
            (emote for emote in guild.emojis if emote.is_usable()),
            key=lambda emote: emote.name.lower(),
        )
        shown = emotes[:MAX_PICKED_ROLES]
        if current_custom and all(str(emote) != self.current for emote in shown):
            # Keep the role's current emote visible even past the first 25.
            selected = [emote for emote in emotes if str(emote) == self.current]
            shown = (selected + shown)[:MAX_PICKED_ROLES]

        self.picker: discord.ui.Select | None = None
        if shown:
            self.picker = discord.ui.Select(
                placeholder="Choose a server emote",
                min_values=0,
                max_values=1,
                required=False,
                options=[
                    discord.SelectOption(
                        label=emote.name,
                        value=str(emote),
                        emoji=str(emote),
                        default=str(emote) == self.current,
                    )
                    for emote in shown
                ],
            )
            more = (
                f" Showing {len(shown)} of {len(emotes)}; type :name: below for others."
                if len(emotes) > len(shown)
                else ""
            )
            self.add_item(discord.ui.Label(
                text=f"Server emote for @{role.name}"[:_LABEL_TEXT_LEN],
                description=("Pick one of this server's emotes." + more)[:_LABEL_HINT_LEN],
                component=self.picker,
            ))

        self.typed = discord.ui.TextInput(
            placeholder=":fire:" if emoji_lib is not None else "🔥",
            default=None if current_custom else self.current,
            required=self.picker is None,
            max_length=64,
        )
        how = (
            "Type a name like :fire: or paste an emoji like 🔥."
            if emoji_lib is not None
            else "Paste an emoji like 🔥 (Win + . opens the picker on PC)."
        )
        if self.picker is not None:
            label_text = "…or any Discord emoji"
            hint = f"{how} Leave empty to use the one above."
        else:
            label_text = f"Emote for @{role.name}"
            hint = how
        self.add_item(discord.ui.Label(
            text=label_text[:_LABEL_TEXT_LEN],
            description=hint[:_LABEL_HINT_LEN],
            component=self.typed,
        ))

    def _chosen(self) -> str | None:
        """
        The emote the admin meant: an edited text box wins, then the dropdown.

        The box is pre-filled with the current standard emoji, so it only
        counts as a choice when changed or when nothing was picked above.
        """
        typed = self.typed.value.strip()
        picked = self.picker.values[0] if self.picker is not None and self.picker.values else None
        if typed and typed != _collapse_emoji(self.current):
            return typed
        return picked or typed or None

    async def on_submit(self, interaction: discord.Interaction) -> None:
        editor = self.editor
        if str(editor.message_id) not in editor.cog.state["menus"]:
            await interaction.response.send_message("That menu was deleted.", ephemeral=True)
            return
        guild = interaction.guild
        menu = copy.deepcopy(editor.menu)
        role_key = str(self.role.id)
        chosen = self._chosen()
        if chosen is None:
            emote, problem = None, "Choose a server emote or paste an emoji."
        else:
            emote, problem = _parse_emote(chosen, guild)
        if emote is not None and emote == self.current:
            editor.stop()
            await RoleMenuEditorView.show(
                editor.cog, interaction, editor.origin, editor.message_id,
                f"{self.role.mention} already uses {emote}. Nothing changed.",
            )
            return
        if emote is not None:
            clash = next(
                (
                    guild.get_role(int(other_id))
                    for other_id, other in menu["role_emojis"].items()
                    if other_id != role_key and _emoji_key(other) == _emoji_key(emote)
                ),
                None,
            )
            if clash is not None:
                problem = f"{emote} is already used for {clash.mention}. Pick a different emote."
            else:
                problem = await editor.cog._try_reaction(
                    guild, editor.message_id, emote, interaction
                )
        if problem:
            editor.stop()
            await RoleMenuEditorView.show(
                editor.cog, interaction, editor.origin, editor.message_id, problem
            )
            return
        menu["role_emojis"][role_key] = emote
        await editor.apply(interaction, f"{self.role.mention} now uses {emote}.", menu)


class MenuTextModal(_AdminModal, title="Edit role menu"):
    """Modal for a menu's embed title and intro text."""

    def __init__(self, editor: RoleMenuEditorView):
        super().__init__(timeout=ADMIN_MENU_TIMEOUT_SECONDS)
        self.editor = editor
        self.title_input = discord.ui.TextInput(
            default=editor.menu["title"], placeholder=DEFAULT_MENU_TITLE, max_length=256
        )
        self.intro_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=_collapse_emoji(editor.menu["description"]),
            placeholder="React below to pick your roles!",
            required=False,
            max_length=MAX_MENU_INTRO_LEN,
        )
        self.add_item(discord.ui.Label(
            text="Title",
            description="The bold heading at the top of the menu.",
            component=self.title_input,
        ))
        self.add_item(discord.ui.Label(
            text="Intro text (optional)",
            description="Shown above the roles. Server emotes like :pepehappy: work.",
            component=self.intro_input,
        ))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if str(self.editor.message_id) not in self.editor.cog.state["menus"]:
            await interaction.response.send_message("That menu was deleted.", ephemeral=True)
            return
        menu = copy.deepcopy(self.editor.menu)
        menu["title"] = self.title_input.value.strip() or DEFAULT_MENU_TITLE
        menu["description"] = (
            _expand_emoji(self.intro_input.value.strip(), interaction.guild) or None
        )
        await self.editor.apply(interaction, "Updated the title and intro text.", menu)


# ---------------------------------------------------------------------------
# Cog
# ---------------------------------------------------------------------------

class Roles(commands.Cog):
    """Cog for reaction role menus and on-join auto-roles."""

    def __init__(self, client):
        self.client = client
        self.state = _load_state()
        if emoji_lib is None:
            logger.warning(
                "The emoji package isn't installed; built-in emoji typed as :name: won't be "
                "converted in role menus. Run: pip install -r config/requirements.txt"
            )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """
        Hard-gate every slash command in this cog on Administrator.

        The groups' default_permissions hides the commands from non-admins,
        but server owners can override that in Server Settings → Integrations;
        this is the server-side enforcement. It does not apply to autocomplete,
        which checks separately, or to reactions on the public menus.
        """
        if interaction.permissions.administrator:
            return True
        await interaction.response.send_message(
            "You need the **Administrator** permission to use role commands.",
            ephemeral=True,
        )
        return False

    # -----------------------------------------------------------------------
    # Reaction role menus (/rolemenu)
    # -----------------------------------------------------------------------

    rolemenu_group = app_commands.Group(
        name="rolemenu",
        description="Post reaction menus that let members pick their own roles.",
        default_permissions=discord.Permissions(administrator=True),
        guild_only=True,
    )

    @rolemenu_group.command(name="create", description="Post a reaction role menu.")
    @app_commands.describe(
        channel="Channel to post the menu in",
        title=f"Bold heading at the top (default: {DEFAULT_MENU_TITLE})",
        intro="Optional text above the roles. Server emotes like :pepehappy: work.",
    )
    async def rolemenu_create(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        title: app_commands.Range[str, 1, 256] = DEFAULT_MENU_TITLE,
        intro: app_commands.Range[str, 1, MAX_MENU_INTRO_LEN] | None = None,
    ) -> None:
        """Check channel access, then open the admin menu for choosing the roles."""
        if not channel.permissions_for(interaction.user).send_messages:
            await interaction.response.send_message(
                f"You don't have permission to send messages in {channel.mention}.",
                ephemeral=True,
            )
            return
        bot_perms = channel.permissions_for(interaction.guild.me)
        needed = {
            "View Channel": bot_perms.view_channel,
            "Send Messages": bot_perms.send_messages,
            "Embed Links": bot_perms.embed_links,
            "Add Reactions": bot_perms.add_reactions,
            "Read Message History": bot_perms.read_message_history,
        }
        missing = [name for name, granted in needed.items() if not granted]
        if missing:
            await interaction.response.send_message(
                f"I need {', '.join(f'**{name}**' for name in missing)} in "
                f"{channel.mention} to post a reaction menu there.",
                ephemeral=True,
            )
            return
        setup_embed = discord.Embed(
            title="New role menu",
            description=(
                f"Choose up to {MAX_MENU_ROLES} roles members in {channel.mention} can give "
                "themselves by reacting. The menu is posted as soon as you pick, with letter "
                "emotes you can change right after."
            ),
            colour=EMBED_COLOUR,
        )
        await interaction.response.send_message(
            embed=setup_embed,
            view=RoleMenuSetupView(
                self,
                interaction,
                channel,
                title,
                _expand_emoji(intro, interaction.guild) if intro else None,
            ),
            ephemeral=True,
        )

    @rolemenu_group.command(name="edit", description="Edit or delete a role menu.")
    @app_commands.describe(menu="The role menu to edit")
    async def rolemenu_edit(self, interaction: discord.Interaction, menu: str) -> None:
        """Open the editor for a menu chosen via autocomplete (value = message id)."""
        record = self.state["menus"].get(menu)
        if record is None or record["guild_id"] != interaction.guild_id:
            await interaction.response.send_message(
                "No role menu found — pick one from the suggestions.", ephemeral=True
            )
            return
        if _needs_upgrade(record):
            # Converting a dropdown menu adds reactions, which can take a while.
            await interaction.response.defer(ephemeral=True, thinking=True)
            note = (
                "Converted this menu from a dropdown to reactions with letter emotes."
                if "role_emojis" not in record
                else "Removed the old role descriptions from this menu."
            )
            problem = await self._upgrade_menu(interaction.guild, int(menu))
            if str(menu) not in self.state["menus"]:
                await interaction.edit_original_response(content=problem)
                return
            await RoleMenuEditorView.show(
                self, interaction, interaction, int(menu), "\n".join(filter(None, [note, problem]))
            )
            return
        await RoleMenuEditorView.show(self, interaction, interaction, int(menu))

    @rolemenu_edit.autocomplete("menu")
    async def _menu_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        # Autocomplete bypasses interaction_check, so gate it here too.
        if not interaction.permissions.administrator:
            return []
        choices = []
        for message_id, menu in self.state["menus"].items():
            if menu["guild_id"] != interaction.guild_id:
                continue
            channel = interaction.guild.get_channel_or_thread(menu["channel_id"])
            label = (
                f"{menu.get('title') or 'Role menu'} — "
                f"#{channel.name if channel else 'deleted-channel'}"
            )
            if current.lower() in label.lower():
                choices.append(app_commands.Choice(name=label[:100], value=message_id))
        return choices[:25]

    # -----------------------------------------------------------------------
    # Automatic assignment config (/autorole)
    # -----------------------------------------------------------------------

    autorole_group = app_commands.Group(
        name="autorole",
        description="Configure roles given automatically to new members.",
        default_permissions=discord.Permissions(administrator=True),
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
        self._forget_auto_role(interaction.guild_id, role.id)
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
    async def on_ready(self) -> None:
        # Fires on every reconnect; conversion skips menus already converted.
        await self._convert_legacy_menus()

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        await self._handle_reaction(payload, adding=True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        await self._handle_reaction(payload, adding=False)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        # Posted menus keep showing the deleted role's line and reaction until
        # the next edit; reacting with it does nothing.
        self._forget_auto_role(role.guild.id, role.id)
        changed = False
        for menu in self.state["menus"].values():
            if menu["guild_id"] == role.guild.id and role.id in menu["role_ids"]:
                menu["role_ids"].remove(role.id)
                menu.get("role_emojis", {}).pop(str(role.id), None)
                menu.get("role_descriptions", {}).pop(str(role.id), None)
                changed = True
        if changed:
            _save_state(self.state)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        self._forget_menus({payload.message_id})

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        self._forget_menus(payload.message_ids)

    # -----------------------------------------------------------------------
    # Private helpers — auto-roles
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

    def _forget_auto_role(self, guild_id: int, role_id: int) -> None:
        """Remove a role from the guild's auto-roles, dropping the guild key when empty."""
        key = str(guild_id)
        auto = self.state["auto_roles"].get(key, [])
        if role_id not in auto:
            return
        auto.remove(role_id)
        if not auto:
            del self.state["auto_roles"][key]
        _save_state(self.state)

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
            if not _is_usable(role):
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

    # -----------------------------------------------------------------------
    # Private helpers — role menus
    # -----------------------------------------------------------------------

    def _register_menu(self, message_id: int, menu: RoleMenu) -> None:
        self.state["menus"][str(message_id)] = menu
        _save_state(self.state)

    def _forget_menus(self, message_ids: set[int]) -> None:
        removed = [mid for mid in map(str, message_ids) if self.state["menus"].pop(mid, None)]
        if removed:
            _save_state(self.state)

    async def _handle_reaction(
        self, payload: discord.RawReactionActionEvent, adding: bool
    ) -> None:
        """
        Give or take the role mapped to a reaction on a menu.

        Uses raw events so reactions on messages posted before a restart (and
        never cached) still work. Every role is re-validated at reaction
        time. Failures are logged; there's no way to reply to a reaction.
        """
        if payload.guild_id is None or payload.user_id == self.client.user.id:
            return
        menu = self.state["menus"].get(str(payload.message_id))
        if menu is None or "role_emojis" not in menu:
            return
        key = _emoji_key(payload.emoji)
        role_id = next(
            (int(rid) for rid, emoji in menu["role_emojis"].items() if _emoji_key(emoji) == key),
            None,
        )
        if role_id is None or role_id not in menu["role_ids"]:
            return
        guild = self.client.get_guild(payload.guild_id)
        if guild is None:
            return
        role = guild.get_role(role_id)
        if not _is_usable(role):
            logger.warning(
                "Ignoring reaction for unusable menu role %s in guild %s", role_id, guild.id
            )
            return
        member = payload.member if adding else guild.get_member(payload.user_id)
        if member is None:
            try:
                member = await guild.fetch_member(payload.user_id)
            except discord.HTTPException:
                return
        if member.bot:
            return
        try:
            if adding and role not in member.roles:
                await member.add_roles(role, reason="Reaction role menu")
            elif not adding and role in member.roles:
                await member.remove_roles(role, reason="Reaction role menu")
        except discord.HTTPException:
            logger.exception(
                "Reaction role %s failed for member %s in guild %s", role_id, member.id, guild.id
            )

    async def _backfill_menu_text(self, guild: discord.Guild, message_id: int) -> str | None:
        """
        Copy title/intro from the posted embed into menus that pre-date storing them.

        Returns a user-facing problem string if the message can't be read.
        """
        menu = self.state["menus"][str(message_id)]
        if "title" in menu:
            return None
        channel = guild.get_channel_or_thread(menu["channel_id"])
        if channel is None:
            self._forget_menus({message_id})
            return "That menu's channel no longer exists, so the menu was removed."
        try:
            message = await channel.fetch_message(message_id)
        except discord.NotFound:
            self._forget_menus({message_id})
            return "That menu's message no longer exists, so the menu was removed."
        except discord.HTTPException as e:
            return f"Couldn't read the menu message: {e}."
        embed = message.embeds[0] if message.embeds else None
        menu["title"] = (embed.title if embed else None) or DEFAULT_MENU_TITLE
        menu["description"] = embed.description if embed else None
        _save_state(self.state)
        return None

    async def _upgrade_menu(self, guild: discord.Guild, message_id: int) -> str | None:
        """
        Bring a menu saved by an earlier version up to date, on disk and on Discord.

        Dropdown-era menus get default emotes and lose the dropdown; leftover
        per-role descriptions are dropped from the record and the posted
        embed. Returns a user-facing problem string, if any. A no-op for
        current menus.
        """
        menu = self.state["menus"][str(message_id)]
        if not _needs_upgrade(menu):
            return None
        dropdown_era = "role_emojis" not in menu
        dropped: list[int] = []
        if dropdown_era:
            problem = await self._backfill_menu_text(guild, message_id)
            if problem:
                return problem
            # Dropdown menus allowed 25 roles; reactions allow 20.
            dropped = menu["role_ids"][MAX_MENU_ROLES:]
            menu["role_ids"] = menu["role_ids"][:MAX_MENU_ROLES]
            menu["role_emojis"] = {}
            _fill_default_emojis(menu)
        had_descriptions = bool(menu.pop("role_descriptions", None))
        _save_state(self.state)
        if not (dropdown_era or had_descriptions):
            return None
        problem = await self._push_menu_update(guild, message_id)
        if dropped:
            problem = "\n".join(filter(None, [
                problem,
                f"Reaction menus hold at most {MAX_MENU_ROLES} roles; "
                f"{len(dropped)} role(s) were removed from this menu.",
            ]))
        return problem

    async def _convert_legacy_menus(self) -> None:
        """Update every menu saved by an earlier version; runs once the gateway is ready."""
        for message_id, menu in list(self.state["menus"].items()):
            if not _needs_upgrade(menu):
                continue
            guild = self.client.get_guild(menu["guild_id"])
            if guild is None:
                continue
            # One bad menu shouldn't stop the rest from converting.
            try:
                problem = await self._upgrade_menu(guild, int(message_id))
            except Exception:
                logger.exception("Failed to convert role menu %s", message_id)
                continue
            if problem:
                logger.warning("Converted role menu %s with issues: %s", message_id, problem)
            else:
                logger.info("Updated role menu %s to the current format", message_id)

    async def _try_reaction(
        self,
        guild: discord.Guild,
        message_id: int,
        emote: str,
        interaction: discord.Interaction,
    ) -> str | None:
        """
        Test-react with `emote` on the posted menu before saving it.

        Discord is the only reliable judge of whether a string is a valid
        emoji. Defers `interaction` first, since this is an API call.
        """
        await interaction.response.defer()
        menu = self.state["menus"][str(message_id)]
        channel = guild.get_channel_or_thread(menu["channel_id"])
        if channel is None:
            return "The menu's channel no longer exists."
        try:
            await channel.get_partial_message(message_id).add_reaction(emote)
        except discord.NotFound as e:
            # 10014 = Unknown Emoji; otherwise the message itself is gone.
            if e.code == 10014:
                return f"Discord doesn't recognise `{emote}` as an emoji. Try another."
            return "The menu message no longer exists."
        except discord.HTTPException as e:
            if e.status == 400:
                return f"Discord doesn't recognise `{emote}` as an emoji. Try another."
            return f"Couldn't react with {emote}: {e}."
        return None

    async def _push_menu_update(self, guild: discord.Guild, message_id: int) -> str | None:
        """
        Re-render the posted menu from saved state: embed, no dropdown, reactions.

        Returns a user-facing problem string on failure. If the message is
        gone, the menu is forgotten.
        """
        menu = self.state["menus"][str(message_id)]
        channel = guild.get_channel_or_thread(menu["channel_id"])
        if channel is None:
            self._forget_menus({message_id})
            return "The menu's channel no longer exists, so the menu was removed."
        roles = _menu_roles(menu, guild)
        try:
            # view=None also strips the dropdown from menus made by older versions.
            message = await channel.get_partial_message(message_id).edit(
                embed=_menu_embed(menu, roles), view=None
            )
            await _sync_reactions(message, menu, roles)
        except discord.NotFound:
            self._forget_menus({message_id})
            return "The menu message was deleted, so the menu was removed."
        except discord.HTTPException as e:
            return f"Saved, but couldn't fully update the posted menu: {e}."
        return None


async def setup(client):
    # discord.py extension entry point — called by `bot.load_extension`.
    await client.add_cog(Roles(client))
