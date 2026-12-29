"""
Role assignment cog: role menus members pick from, and roles given on join.

Slash command (Administrator-only, and hidden from everyone else):
  /roles: a private panel that lists the server's role menus and the roles
          new members get, and holds the buttons to change both

**Role menus.** Each posted menu has one button per role. Tapping it gives the
role, tapping it again drops it, and the member gets a private reply either
way. The buttons are handled in `on_interaction` from the role id in their
custom id, so menus keep working across restarts. A new menu is shown as a
private preview first; changes to a posted one go live right away. Roles that
don't fit in one message continue in a second one.

**Reaction menus.** Menus posted before the buttons use one emote reaction per
role, and keep doing so until an admin switches them to buttons. Reacting
gives the role; removing the reaction takes it away. They are handled with the
raw events, so they need no message cache either.

**Safety rules.** Discord only lets an account assign roles strictly below
its own highest role. The bot enforces the same rule for the *invoker*
(unless they own the server) and checks its own position, so an admin
can't use the bot to hand out a role above their own. Roles carrying
moderator-level permissions (`discord.Permissions.elevated()`, e.g.
Administrator, Ban Members) are refused for auto-roles and role menus,
since either would hand them to arbitrary members. Every role is
re-checked when a member picks it.

**Membership Screening.** In servers with rules screening, a new member
joins with `pending=True`. Auto-roles are held back until they accept the
rules (detected via `on_member_update`). Bots never receive auto-roles.

Requires the privileged **Server Members** intent (enabled in Connection.py
and in the Developer Portal) — without it Discord never sends join events.

State is persisted in `data/Roles.json`:
  {"auto_roles": {"<guild_id>": [<role_id>, ...]},
   "menus": {"<message_id>": RoleMenu}}
See `_storage.py` for how it is written and read.
"""

import copy
import logging
import re
from typing import NotRequired, TypedDict

import discord
from discord import app_commands
from discord.ext import commands

from cogs._panel import PanelButton
from cogs._storage import load_json, save_json

# Optional: maps Discord's built-in emoji names (:fire:) to the emoji itself.
# Without it the bot still works; built-in emoji just have to be pasted.
try:
    import emoji as emoji_lib
except ImportError:
    emoji_lib = None

logger = logging.getLogger(__name__)


class RoleMenu(TypedDict):
    """Shape of one role menu record, keyed by its message id."""

    guild_id: int
    channel_id: int
    title: str
    description: str | None
    role_ids: list[int]
    # Keyed by str(role_id) because JSON object keys are always strings.
    # Emotes are stored as Discord renders them: "🔥" or "<:name:id>".
    # A button menu's roles may go without one.
    role_emojis: dict[str, str]
    # Missing on menus from before the buttons, which use reactions.
    buttons: NotRequired[bool]
    # The second message of a button menu, when its roles don't fit in one.
    more_id: NotRequired[int]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DATA_FILE = "Roles.json"

EMBED_COLOUR = discord.Colour(0xFDA2F5)

# Discord allows 20 distinct reactions per message. Button menus keep the same limit.
MAX_MENU_ROLES = 20
# Discord allows 40 components per message. A menu takes two per role (a row and
# its button) and three for the box, the text and the footer.
MAX_ROLES_PER_MESSAGE = 18
# The editor adds a notice and a row of up to five buttons to the menu it shows.
MAX_PREVIEW_ROLES = 15
# Discord's cap on options and on picked values in one dropdown.
MAX_PICKED_ROLES = 25
# How many menus the panel lists with a link, to stay within Discord's text limit.
MAX_LISTED_MENUS = 10

# Discord's cap on what an admin types into the pop-up is higher, but expanding
# `:emote:` shortcodes can grow the text a lot, so it's checked again when saving.
MAX_MENU_INTRO_LEN = 750
# Discord allows 4000 characters per message, and the role names and footer need room.
MAX_MENU_TEXT_LEN = 3400
# The editor shows the menu and a notice in one message, so it cuts long texts.
MAX_PREVIEW_TEXT_LEN = 2400
MAX_NOTICE_LEN = 1000
# Reaction menus are embeds, which have room for more.
MAX_EMBED_DESCRIPTION_LEN = 4096
# Discord's error texts can be long.
MAX_ERROR_LEN = 100

DEFAULT_MENU_TITLE = "Pick your roles"
BUTTON_FOOTER = "Tap to get a role. Tap again to drop it."
REACTION_FOOTER = "React to get a role. Remove your reaction to drop it."

# The custom id of a role's button. Changing it breaks the menus already posted.
_ROLE_BUTTON_PATTERN = re.compile(r"role:(\d{15,25})")

# Regional indicator letters 🇦..🇿, handed out to roles that don't have an
# emote yet when it's added to a reaction menu.
_DEFAULT_EMOJIS = [chr(0x1F1E6 + offset) for offset in range(26)]

# How long the private panel keeps responding.
PANEL_TIMEOUT_SECONDS = 900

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


def _auto_roles_text(role_ids: list[int], guild: discord.Guild) -> str:
    """What new members get, for the panel, marking the roles the bot can't give."""
    if not role_ids:
        return "New members get no roles."
    roles = [guild.get_role(role_id) for role_id in role_ids[:MAX_PICKED_ROLES]]
    can_manage = guild.me.guild_permissions.manage_roles
    names = [
        f"{role.mention if role else 'a deleted role'}"
        + ("" if can_manage and _is_usable(role) else " ⚠️")
        for role in roles
    ]
    text = "New members get " + ", ".join(names)
    if len(role_ids) > len(roles):
        text += f" and {len(role_ids) - len(roles)} more"
    if any(name.endswith("⚠️") for name in names):
        text += (
            "\n-# I can't give the ones marked ⚠️. Check that I have **Manage Roles**, that "
            "they're below my role, and that they have no moderator permissions."
        )
    return text


def _channel_problem(channel: discord.TextChannel | None, actor: discord.Member) -> str | None:
    """Explain why `actor` can't post a menu in `channel`, or None if they can."""
    if channel is None:
        return "I can't see that channel. Pick another with Edit."
    if not channel.permissions_for(actor).send_messages:
        return f"You don't have permission to send messages in {channel.mention}."
    bot_perms = channel.permissions_for(channel.guild.me)
    needed = {
        "View Channel": bot_perms.view_channel,
        "Send Messages": bot_perms.send_messages,
        "Read Message History": bot_perms.read_message_history,
    }
    missing = [f"**{name}**" for name, granted in needed.items() if not granted]
    if missing:
        return f"I need {', '.join(missing)} in {channel.mention} to post a menu there."
    return None


def _refusal(error: discord.HTTPException) -> str:
    return f"Discord refused that: {str(error)[:MAX_ERROR_LEN]}."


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


def _can_show(emoji: str | None, guild: discord.Guild) -> bool:
    """False for a server emote that was deleted or is unavailable; Discord refuses those."""
    custom = _CUSTOM_EMOJI_PATTERN.fullmatch(emoji or "")
    if custom is None:
        return emoji is not None
    return any(emote.id == int(custom.group(2)) and emote.is_usable() for emote in guild.emojis)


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
    """
    The menu's roles to show, in stored order.

    A button stays while the bot can't give its role, and says so when tapped.
    Otherwise a redraw would drop it, and nothing would bring it back.
    """
    roles = [role for role in map(guild.get_role, menu["role_ids"]) if role is not None]
    return roles if menu.get("buttons") else [role for role in roles if _is_usable(role)]


def _fill_default_emojis(menu: RoleMenu) -> None:
    """Give every role without an emote the first unused default letter."""
    used = {_emoji_key(emoji) for emoji in menu["role_emojis"].values()}
    spare = (emoji for emoji in _DEFAULT_EMOJIS if _emoji_key(emoji) not in used)
    for role_id in menu["role_ids"]:
        if str(role_id) not in menu["role_emojis"]:
            menu["role_emojis"][str(role_id)] = next(spare)


def _menu_embed(menu: RoleMenu, roles: list[discord.Role]) -> discord.Embed:
    """A reaction menu as posted: title, optional intro, then one `<emote> @Role` line per role."""
    lines = []
    if menu["description"]:
        lines += [menu["description"], ""]
    for role in roles:
        emoji = menu["role_emojis"].get(str(role.id))
        lines.append(f"{emoji} {role.mention}" if emoji else role.mention)
    embed = discord.Embed(
        title=menu["title"], description="\n".join(lines) or None, colour=EMBED_COLOUR
    )
    embed.set_footer(text=REACTION_FOOTER)
    return embed


def _role_row(role: discord.Role, menu: RoleMenu, guild: discord.Guild) -> discord.ui.ActionRow:
    emote = menu["role_emojis"].get(str(role.id))
    return discord.ui.ActionRow(discord.ui.Button(
        label=role.name[:80],
        emoji=emote if _can_show(emote, guild) else None,
        custom_id=f"role:{role.id}",
    ))


def _menu_box(
    menu: RoleMenu,
    guild: discord.Guild,
    max_roles: int = MAX_ROLES_PER_MESSAGE,
    max_text: int = MAX_MENU_TEXT_LEN,
) -> discord.ui.Container:
    """The menu as members see it. Reaction menus only look like this in the editor."""
    roles = _menu_roles(menu, guild)
    text = f"## {menu['title']}"
    if not menu.get("buttons"):
        text = f"{text}\n{_menu_embed(menu, roles).description or ''}"[:max_text]
        return discord.ui.Container(
            discord.ui.TextDisplay(text),
            discord.ui.TextDisplay(f"-# {REACTION_FOOTER}"),
            accent_colour=EMBED_COLOUR,
        )
    if menu["description"]:
        text += f"\n{menu['description']}"
    text = text[:max_text]
    if any(role.colour.value for role in roles):
        # Button text is always grey, so this is where members see the colours.
        text += "\n" + " ".join(role.mention for role in roles)
    return discord.ui.Container(
        discord.ui.TextDisplay(text),
        *(_role_row(role, menu, guild) for role in roles[:max_roles]),
        discord.ui.TextDisplay(f"-# {BUTTON_FOOTER}"),
        accent_colour=EMBED_COLOUR,
    )


def _menu_views(menu: RoleMenu, guild: discord.Guild) -> list[discord.ui.LayoutView]:
    """The one or two messages of a button menu. `Roles.on_interaction` handles the buttons."""
    boxes = [_menu_box(menu, guild)]
    rest = _menu_roles(menu, guild)[MAX_ROLES_PER_MESSAGE:]
    if rest:
        boxes.append(discord.ui.Container(
            discord.ui.TextDisplay(f"-# More from {menu['title']}"),
            *(_role_row(role, menu, guild) for role in rest),
            accent_colour=EMBED_COLOUR,
        ))
    views = []
    for box in boxes:
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(box)
        views.append(view)
    return views


def _as_buttons(menu: RoleMenu) -> RoleMenu:
    """A copy of a reaction menu with buttons, which don't need the letters it started with."""
    emotes = {
        role_id: emote for role_id, emote in menu["role_emojis"].items()
        if emote not in _DEFAULT_EMOJIS
    }
    return {**copy.deepcopy(menu), "buttons": True, "role_emojis": emotes}


def _switch_warning(menus: list[RoleMenu], guild: discord.Guild) -> str:
    """What an admin should know before these reaction menus get buttons."""
    text = (
        "The reactions and their counts go away, and a menu can't go back to reactions. "
        "Members keep the roles they have."
    )
    channels = {guild.get_channel_or_thread(menu["channel_id"]) for menu in menus} - {None}
    locked = sorted(
        channel.mention for channel in channels
        if not channel.permissions_for(guild.me).manage_messages
    )
    if locked:
        text += (
            f"\n⚠️ I don't have **Manage Messages** in {', '.join(locked)}. Give me that first, "
            "or members' old reactions stay on the menu and do nothing."
        )
    if any(len(_menu_roles(_as_buttons(menu), guild)) > MAX_ROLES_PER_MESSAGE for menu in menus):
        text += (
            f"\nRoles after the first {MAX_ROLES_PER_MESSAGE} go in a second message at the "
            "bottom of the channel."
        )
    return text


def _menu_link(message_id: int, menu: RoleMenu) -> str:
    return f"https://discord.com/channels/{menu['guild_id']}/{menu['channel_id']}/{message_id}"


def _menu_line(message_id: int, menu: RoleMenu, guild: discord.Guild) -> str:
    """One menu in the panel's list."""
    channel = guild.get_channel_or_thread(menu["channel_id"])
    title = discord.utils.escape_markdown(menu["title"][:80]).replace("]", "\\]")
    count = len(menu["role_ids"])
    return (
        f"[{title}]({_menu_link(message_id, menu)}) · "
        f"{channel.mention if channel else 'deleted channel'} · "
        f"{count} role{'' if count == 1 else 's'}"
        + ("" if menu.get("buttons") else " · reactions")
    )


def _menu_problem(menu: RoleMenu, guild: discord.Guild) -> str | None:
    """Explain why `menu` can't be posted like this, or None if it can."""
    roles = _menu_roles(menu, guild)
    if not roles:
        return "A menu needs at least one role I can give."
    if not menu.get("buttons"):
        length, limit = len(_menu_embed(menu, roles).description), MAX_EMBED_DESCRIPTION_LEN
    else:
        length, limit = len(f"{menu['title']}{menu['description'] or ''}") + 4, MAX_MENU_TEXT_LEN
    if length > limit:
        return (
            f"The menu's text is {length} characters long, over the limit of {limit} "
            "(each server emote counts as about 25). Shorten it with Edit."
        )
    return None


async def _report_component_error(interaction: discord.Interaction, error: Exception) -> None:
    """Log a failed button or pop-up and tell the user instead of failing silently."""
    logger.error("Unhandled error in role menu interaction", exc_info=error)
    notice = "Something went wrong with the roles. Please try again or tell an admin."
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
        if (key not in existing or not existing[key].me) and _can_show(emoji, message.guild):
            await message.add_reaction(emoji)
    for key, reaction in existing.items():
        if key in wanted:
            continue
        try:
            await message.clear_reaction(reaction.emoji)
        except discord.Forbidden:
            if reaction.me:
                await message.remove_reaction(reaction.emoji, message.guild.me)
        except discord.NotFound:
            # Already gone, for example because its emote was deleted.
            pass


# ---------------------------------------------------------------------------
# Persistence (Roles.json)
# ---------------------------------------------------------------------------

def _load_state() -> dict:
    state = load_json(DATA_FILE)
    state.setdefault("auto_roles", {})
    state.setdefault("menus", {})
    return state


def _save_state(state: dict) -> None:
    save_json(DATA_FILE, state)


# ---------------------------------------------------------------------------
# The private admin panel (/roles)
# ---------------------------------------------------------------------------

class PanelView(discord.ui.LayoutView):
    """What every screen of the private panel shares: moving around, access and errors."""

    def __init__(self, cog: "Roles"):
        super().__init__(timeout=PANEL_TIMEOUT_SECONDS)
        self.cog = cog

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Refuse someone who lost access while their panel was open."""
        if interaction.permissions.administrator:
            return True
        await interaction.response.send_message("You can't manage roles anymore.", ephemeral=True)
        return False

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await _report_component_error(interaction, error)

    async def _show(self, interaction: discord.Interaction, view: "PanelView") -> None:
        """Replace this screen with `view`."""
        if interaction.response.is_done():
            await interaction.edit_original_response(view=view, allowed_mentions=_NO_MENTIONS)
        else:
            await interaction.response.edit_message(view=view, allowed_mentions=_NO_MENTIONS)

    async def _back(self, interaction: discord.Interaction, notice: str = "") -> None:
        await self._show(interaction, OverviewView(self.cog, interaction.guild, notice))


class MenuSelect(discord.ui.Select):
    """The dropdown that opens one of the server's role menus."""

    def __init__(self, menus: list[tuple[int, RoleMenu]], guild: discord.Guild):
        super().__init__(
            placeholder="Pick a menu to change it",
            options=[
                discord.SelectOption(
                    label=menu["title"][:100],
                    description=f"#{channel.name if channel else 'deleted-channel'}"[:100],
                    value=str(message_id),
                )
                for message_id, menu in menus
                for channel in [guild.get_channel_or_thread(menu["channel_id"])]
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        message_id = int(self.values[0])
        menu = view.cog.state["menus"].get(str(message_id))
        if menu is None:
            await view._back(interaction, "That menu was deleted.")
            return
        await view._show(
            interaction, MenuEditorView(view.cog, interaction.guild, menu, message_id)
        )


class OverviewView(PanelView):
    """The first screen: the server's role menus, and what new members get."""

    def __init__(self, cog: "Roles", guild: discord.Guild, notice: str = ""):
        super().__init__(cog)
        menus = cog._guild_menus(guild.id)
        lines = [
            _menu_line(message_id, menu, guild)
            for message_id, menu in menus[:MAX_LISTED_MENUS]
        ]
        if len(menus) > MAX_LISTED_MENUS:
            lines.append(f"-# And {len(menus) - MAX_LISTED_MENUS} older ones.")
        if notice:
            self.add_item(discord.ui.TextDisplay(notice[:MAX_NOTICE_LEN]))
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("## Role menus\n" + ("\n".join(lines) or "None yet.")),
            discord.ui.Separator(),
            discord.ui.TextDisplay(_auto_roles_text(cog._auto_roles(guild.id), guild)),
            accent_colour=EMBED_COLOUR,
        ))
        if menus:
            # shortcut: a dropdown holds 25, so older menus need paging once a server has more.
            self.add_item(discord.ui.ActionRow(MenuSelect(menus[:MAX_PICKED_ROLES], guild)))
        buttons = [
            PanelButton("New Menu", self._new_menu, discord.ButtonStyle.success),
            PanelButton("Change Auto-Roles", self._change_auto_roles),
        ]
        if cog._reaction_menus(guild.id):
            buttons.append(PanelButton("Switch All To Buttons", self._ask_switch_all))
        self.add_item(discord.ui.ActionRow(*buttons))

    async def _new_menu(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(MenuModal(self, interaction.guild))

    async def _change_auto_roles(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(AutoRolesModal(self, interaction.guild))

    async def _ask_switch_all(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, SwitchAllView(self.cog, interaction.guild))


class SwitchAllView(PanelView):
    """The question before every reaction menu gets buttons, because that can't be undone."""

    def __init__(self, cog: "Roles", guild: discord.Guild):
        super().__init__(cog)
        menus = [menu for _, menu in cog._reaction_menus(guild.id)]
        what = "1 menu" if len(menus) == 1 else f"{len(menus)} menus"
        self.add_item(discord.ui.TextDisplay(
            f"Switch {what} to buttons? {_switch_warning(menus, guild)}"[:MAX_NOTICE_LEN]
        ))
        self.add_item(discord.ui.ActionRow(
            PanelButton("Switch All To Buttons", self._switch_all, discord.ButtonStyle.success),
            PanelButton("Keep Reactions", self._back),
        ))

    async def _switch_all(self, interaction: discord.Interaction) -> None:
        # Stop first so a double click can't switch the menus twice.
        if self.is_finished():
            await interaction.response.defer()
            return
        self.stop()
        waiting = PanelView(self.cog)
        waiting.add_item(discord.ui.TextDisplay("Switching the menus. This can take a minute."))
        await self._show(interaction, waiting)
        guild = interaction.guild
        switched, problems = 0, []
        for message_id, _ in self.cog._reaction_menus(guild.id):
            # Read again each time, because each menu can take several seconds.
            menu = self.cog.state["menus"].get(str(message_id))
            if menu is None or menu.get("buttons"):
                continue
            updated = _as_buttons(menu)
            problem = _menu_problem(updated, guild) or await self.cog._push_menu(
                guild, message_id, updated
            )
            now = self.cog.state["menus"].get(str(message_id))
            if now is None:
                problem = "Its message was deleted, so I removed the menu."
            elif now.get("buttons"):
                switched += 1
            if problem:
                title = discord.utils.escape_markdown(menu["title"][:80])
                problems.append(f"**{title}:** {problem}")
        done = "1 menu uses" if switched == 1 else f"{switched} menus use"
        await self._back(interaction, "\n".join([f"{done} buttons now.", *problems]))


class MenuEditorView(PanelView):
    """
    One role menu: a preview, and the buttons to change it.

    Without a `message_id` it's a draft that nobody else sees until **Post**.
    Changes to a posted menu go live right away. `confirming` shows a question
    in place of the buttons, for the two steps that can't be taken back.
    """

    def __init__(
        self,
        cog: "Roles",
        guild: discord.Guild,
        menu: RoleMenu,
        message_id: int | None = None,
        notice: str = "",
        confirming: str | None = None,
    ):
        super().__init__(cog)
        self.message_id = message_id
        self.menu = menu
        channel = guild.get_channel_or_thread(menu["channel_id"])
        where = channel.mention if channel else "a deleted channel"
        if confirming == "delete":
            notice = "Delete this menu? Members keep the roles they have."
            buttons = [
                PanelButton("Delete Menu", self._delete, discord.ButtonStyle.danger),
                PanelButton("Keep It", self._reload),
            ]
        elif confirming == "switch":
            notice = f"Switch this menu to buttons? {_switch_warning([menu], guild)}"
            buttons = [
                PanelButton("Switch To Buttons", self._switch, discord.ButtonStyle.success),
                PanelButton("Keep Reactions", self._reload),
            ]
        elif message_id is None:
            notice = f"Preview for {where}. Nobody else sees it yet.\n{notice}"
            buttons = [
                PanelButton("Post", self._post, discord.ButtonStyle.success),
                PanelButton("Change Emotes", self._change_emotes),
                PanelButton("Edit", self._edit),
                PanelButton("Discard", self._discard),
            ]
        else:
            notice = (
                f"[This menu]({_menu_link(message_id, menu)}) is live in {where}. "
                f"Changes show there right away.\n{notice}"
            )
            buttons = [
                PanelButton("Change Emotes", self._change_emotes),
                PanelButton("Edit", self._edit),
                PanelButton("Delete Menu", self._ask_delete, discord.ButtonStyle.danger),
                PanelButton("Back", self._back),
            ]
            if not menu.get("buttons"):
                buttons.insert(2, PanelButton("Switch To Buttons", self._ask_switch))
        count = len(_menu_roles(menu, guild))
        if menu.get("buttons") and count > MAX_PREVIEW_ROLES:
            notice = (
                f"{notice.strip()}\n-# This preview shows the first {MAX_PREVIEW_ROLES} "
                f"of {count} roles."
            )
        self.add_item(discord.ui.TextDisplay(notice.strip()[:MAX_NOTICE_LEN]))
        self.add_item(_menu_box(menu, guild, MAX_PREVIEW_ROLES, MAX_PREVIEW_TEXT_LEN))
        self.add_item(discord.ui.ActionRow(*buttons))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        return await self.is_current(interaction)

    async def is_current(self, interaction: discord.Interaction) -> bool:
        """Pick up changes made elsewhere, or go back if the menu was deleted meanwhile."""
        if self.message_id is None:
            return True
        menu = self.cog.state["menus"].get(str(self.message_id))
        if menu is None:
            await self._back(interaction, "That menu was deleted.")
            return False
        self.menu = menu
        return True

    async def _reload(
        self,
        interaction: discord.Interaction,
        notice: str = "",
        menu: RoleMenu | None = None,
        confirming: str | None = None,
    ) -> None:
        await self._show(interaction, MenuEditorView(
            self.cog, interaction.guild, menu or self.menu, self.message_id, notice, confirming
        ))

    async def apply(self, interaction: discord.Interaction, notice: str, updated: RoleMenu) -> None:
        """Keep `updated`, an edited copy of the menu, or explain why it can't be used."""
        problem = _menu_problem(updated, interaction.guild)
        if problem:
            await self._reload(interaction, f"{problem} Nothing changed.")
            return
        if not interaction.response.is_done():
            # Updating a posted menu can take a few seconds.
            await interaction.response.defer()
        if self.message_id is not None:
            problem = await self.cog._push_menu(interaction.guild, self.message_id, updated)
            if await self.is_current(interaction):
                await self._reload(interaction, problem or notice)
            return
        try:
            await self._reload(interaction, notice, updated)
        except discord.HTTPException as e:
            if e.status != 400:
                raise
            # Discord is the only reliable judge of whether text is a real emoji.
            await self._reload(interaction, f"{_refusal(e)} Nothing changed.")

    async def _post(self, interaction: discord.Interaction) -> None:
        # Stop first so a double click can't post the menu twice.
        if self.is_finished():
            await interaction.response.defer()
            return
        self.stop()
        guild = interaction.guild
        channel = guild.get_channel(self.menu["channel_id"])
        problem = _channel_problem(channel, interaction.user) or _menu_problem(self.menu, guild)
        if problem:
            await self._reload(interaction, problem)
            return
        await interaction.response.defer()
        try:
            await self.cog._post_menu(channel, self.menu)
        except discord.HTTPException as e:
            await self._reload(interaction, f"{_refusal(e)} The menu wasn't posted.")
            return
        await self._back(interaction, f"Posted in {channel.mention}.")

    async def _discard(self, interaction: discord.Interaction) -> None:
        await self._back(interaction, "Discarded the draft.")

    async def _edit(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(MenuModal(self, interaction.guild, self.menu))

    async def _change_emotes(self, interaction: discord.Interaction) -> None:
        if not _menu_roles(self.menu, interaction.guild):
            await self._reload(interaction, "This menu has no roles yet. Add some with Edit.")
            return
        await interaction.response.send_modal(EmoteModal(self, interaction.guild))

    async def _ask_switch(self, interaction: discord.Interaction) -> None:
        # Checked first, so nobody confirms a switch that can't happen.
        problem = _menu_problem(_as_buttons(self.menu), interaction.guild)
        await self._reload(interaction, problem or "", confirming=None if problem else "switch")

    async def _switch(self, interaction: discord.Interaction) -> None:
        await self.apply(interaction, "This menu uses buttons now.", _as_buttons(self.menu))

    async def _ask_delete(self, interaction: discord.Interaction) -> None:
        await self._reload(interaction, confirming="delete")

    async def _delete(self, interaction: discord.Interaction) -> None:
        channel = interaction.guild.get_channel_or_thread(self.menu["channel_id"])
        if channel is not None:
            try:
                await self.cog._delete_message(channel, self.menu.get("more_id"))
                await self.cog._delete_message(channel, self.message_id)
            except discord.HTTPException as e:
                await self._reload(interaction, f"{_refusal(e)} The menu wasn't deleted.")
                return
        self.cog._forget_menus({self.message_id})
        await self._back(interaction, "Deleted the menu. Members keep the roles they have.")


class _PanelModal(discord.ui.Modal):
    """Base for the panel's pop-ups: same access check and error report as its screens."""

    def __init__(self, panel: PanelView):
        super().__init__(timeout=PANEL_TIMEOUT_SECONDS)
        self.panel = panel

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.panel.interaction_check(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await _report_component_error(interaction, error)


class MenuModal(_PanelModal, title="Role menu"):
    """The pop-up for a menu's title, text and roles, and for the channel of a new one."""

    def __init__(self, panel: PanelView, guild: discord.Guild, menu: RoleMenu | None = None):
        super().__init__(panel)
        self.menu = menu
        is_posted = menu is not None and panel.message_id is not None
        self.title_input = discord.ui.TextInput(
            default=menu["title"] if menu else DEFAULT_MENU_TITLE, max_length=256
        )
        self.intro_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=_collapse_emoji(menu["description"]) if menu else None,
            required=False,
            max_length=MAX_MENU_INTRO_LEN,
        )
        self.roles_input = discord.ui.RoleSelect(
            placeholder="Pick roles members can give themselves",
            max_values=MAX_MENU_ROLES,
            default_values=(
                [role for role in map(guild.get_role, menu["role_ids"]) if role] if menu else []
            ),
            required=True,
        )
        self.channel_input: discord.ui.ChannelSelect | None = None
        self.add_item(discord.ui.Label(text="Title", component=self.title_input))
        self.add_item(discord.ui.Label(
            text="Text (optional)",
            description="Shown above the roles. Server emotes like :pepehappy: work.",
            component=self.intro_input,
        ))
        self.add_item(discord.ui.Label(text="Roles", component=self.roles_input))
        if not is_posted:
            channel = guild.get_channel(menu["channel_id"]) if menu else None
            self.channel_input = discord.ui.ChannelSelect(
                channel_types=[discord.ChannelType.text, discord.ChannelType.news],
                default_values=[channel] if channel else [],
                required=True,
            )
            self.add_item(discord.ui.Label(text="Channel", component=self.channel_input))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if self.menu is None:
            menu: RoleMenu = {
                "guild_id": guild.id, "channel_id": 0, "title": "", "description": None,
                "role_ids": [], "role_emojis": {}, "buttons": True,
            }
        else:
            menu = copy.deepcopy(self.panel.menu)
        menu["title"] = self.title_input.value.strip() or DEFAULT_MENU_TITLE
        menu["description"] = _expand_emoji(self.intro_input.value.strip(), guild) or None

        # Only newly added roles are checked, so an edit can't fail on the others.
        picked = self.roles_input.values
        allowed, rejected = _split_by_problem(
            [role for role in picked if role.id not in menu["role_ids"]], interaction.user
        )
        kept = [role for role in picked if role.id in menu["role_ids"]]
        menu["role_ids"] = [role.id for role in _sorted_by_position(kept + allowed)]
        menu["role_emojis"] = {
            role_id: emote for role_id, emote in menu["role_emojis"].items()
            if int(role_id) in menu["role_ids"]
        }
        if not menu.get("buttons"):
            _fill_default_emojis(menu)
        notice = "**Skipped:**\n" + "\n".join(rejected) if rejected else ""

        if self.channel_input is not None:
            channel = self.channel_input.values[0].resolve()
            menu["channel_id"] = self.channel_input.values[0].id
            problem = _channel_problem(channel, interaction.user) or _menu_problem(menu, guild)
            # Shown even with a problem, so nothing typed is lost. Post checks again.
            await self.panel._show(interaction, MenuEditorView(
                self.panel.cog, guild, menu, notice="\n".join(filter(None, [problem, notice]))
            ))
            return
        await self.panel.apply(interaction, notice or "Saved.", menu)


class EmoteModal(_PanelModal, title="Change an emote"):
    """The pop-up that sets the emote of one role in a menu."""

    def __init__(self, panel: MenuEditorView, guild: discord.Guild):
        super().__init__(panel)
        by_reaction = not panel.menu.get("buttons")
        self.role_input = discord.ui.Select(
            placeholder="Pick a role",
            options=[
                discord.SelectOption(
                    label=role.name,
                    value=str(role.id),
                    emoji=emote if _can_show(emote, guild) else None,
                )
                for role in _menu_roles(panel.menu, guild)
                for emote in [panel.menu["role_emojis"].get(str(role.id))]
            ],
            required=True,
        )
        self.add_item(discord.ui.Label(text="Role", component=self.role_input))

        emotes = sorted(
            (emote for emote in guild.emojis if emote.is_usable()),
            key=lambda emote: emote.name.lower(),
        )
        shown = emotes[:MAX_PICKED_ROLES]
        self.picker: discord.ui.Select | None = None
        if shown:
            self.picker = discord.ui.Select(
                placeholder="Choose a server emote",
                min_values=0,
                required=False,
                options=[
                    discord.SelectOption(label=emote.name, value=str(emote), emoji=str(emote))
                    for emote in shown
                ],
            )
            self.add_item(discord.ui.Label(
                text="Server emote",
                description=(
                    f"Showing {len(shown)} of {len(emotes)}. Type :name: below for the others."
                    if len(emotes) > len(shown) else None
                ),
                component=self.picker,
            ))
        self.typed = discord.ui.TextInput(
            placeholder=":fire:" if emoji_lib is not None else "🔥", required=False, max_length=64
        )
        self.add_item(discord.ui.Label(
            text="Or any other emoji",
            description=(
                ("Type a name like :fire: or paste one. " if emoji_lib is not None
                 else "Paste one like 🔥. ")
                + ("" if by_reaction else "Leave everything empty for no emote.")
            ),
            component=self.typed,
        ))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        editor = self.panel
        menu = copy.deepcopy(editor.menu)
        role_key = self.role_input.values[0]
        role = guild.get_role(int(role_key))
        if role is None or role.id not in menu["role_ids"]:
            await editor._reload(interaction, "That role isn't in this menu anymore.")
            return
        picked = self.picker.values if self.picker is not None else []
        chosen = self.typed.value.strip() or (picked[0] if picked else "")
        if not chosen and menu.get("buttons"):
            menu["role_emojis"].pop(role_key, None)
            await editor.apply(interaction, f"{role.mention} has no emote now.", menu)
            return
        emote, problem = _parse_emote(chosen, guild)
        if emote is not None and not menu.get("buttons"):
            problem = self._clash(emote, role_key, guild) or await editor.cog._try_reaction(
                guild, editor.message_id, emote, interaction
            )
        if problem:
            await editor._reload(interaction, problem)
            return
        menu["role_emojis"][role_key] = emote
        await editor.apply(interaction, f"{role.mention} now uses {emote}.", menu)

    def _clash(self, emote: str, role_key: str, guild: discord.Guild) -> str | None:
        """Two roles can't share a reaction, because the reaction decides the role."""
        for other_id, other in self.panel.menu["role_emojis"].items():
            if other_id != role_key and _emoji_key(other) == _emoji_key(emote):
                return f"{emote} is already used for <@&{other_id}>. Pick a different emote."
        return None


class AutoRolesModal(_PanelModal, title="Roles for new members"):
    """The pop-up that sets which roles every new member gets."""

    def __init__(self, panel: PanelView, guild: discord.Guild):
        super().__init__(panel)
        saved = panel.cog._auto_roles(guild.id)
        self.shown = [role for role in map(guild.get_role, saved) if role][:MAX_PICKED_ROLES]
        self.roles_input = discord.ui.RoleSelect(
            placeholder="Pick roles",
            min_values=0,
            max_values=MAX_PICKED_ROLES,
            default_values=self.shown,
            required=False,
        )
        self.add_item(discord.ui.Label(
            text="New members get",
            description="Members who are already here don't change.",
            component=self.roles_input,
        ))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cog = self.panel.cog
        saved = cog._auto_roles(interaction.guild_id)
        picked = {role.id: role for role in self.roles_input.values}
        shown = {role.id for role in self.shown}
        # Keep what didn't fit in the dropdown, but not deleted roles.
        role_ids = [
            role_id for role_id in saved
            if role_id in picked
            or (role_id not in shown and interaction.guild.get_role(role_id) is not None)
        ]
        allowed, rejected = _split_by_problem(
            [role for role_id, role in picked.items() if role_id not in saved], interaction.user
        )
        cog._set_auto_roles(interaction.guild_id, role_ids + [role.id for role in allowed])
        lines = ["Saved."] + (["**Skipped:**", *rejected] if rejected else [])
        await self.panel._back(interaction, "\n".join(lines))


# ---------------------------------------------------------------------------
# Cog
# ---------------------------------------------------------------------------

class Roles(commands.Cog):
    """Cog for role menus and on-join auto-roles."""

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
        Hard-gate /roles on Administrator.

        default_permissions hides the command from non-admins, but server
        owners can override that in Server Settings → Integrations; this is
        the server-side enforcement. The panel's buttons and pop-ups check
        separately, and anyone may use a posted menu.
        """
        if interaction.permissions.administrator:
            return True
        await interaction.response.send_message(
            "You need the **Administrator** permission to use role commands.",
            ephemeral=True,
        )
        return False

    # -----------------------------------------------------------------------
    # Admin command (/roles)
    # -----------------------------------------------------------------------

    @app_commands.command(name="roles", description="Set up role menus and roles for new members.")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def roles(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            view=OverviewView(self, interaction.guild),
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
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Answer the role buttons on every posted menu, however old."""
        if interaction.type is not discord.InteractionType.component:
            return
        match = _ROLE_BUTTON_PATTERN.fullmatch(interaction.data["custom_id"])
        if match is None:
            return
        try:
            # Changing a role can take longer than the 3 seconds Discord waits.
            await interaction.response.defer(ephemeral=True, thinking=True)
            await interaction.edit_original_response(
                content=await self._toggle_role(interaction, int(match.group(1))),
                allowed_mentions=_NO_MENTIONS,
            )
        except discord.HTTPException as error:
            await _report_component_error(interaction, error)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        await self._handle_reaction(payload, adding=True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        await self._handle_reaction(payload, adding=False)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        # Reaction menus keep showing the deleted role's line and reaction until
        # the next edit; reacting with it does nothing.
        self._forget_auto_role(role.guild.id, role.id)
        changed = []
        for message_id, menu in self._guild_menus(role.guild.id):
            if role.id in menu["role_ids"]:
                menu["role_ids"].remove(role.id)
                menu["role_emojis"].pop(str(role.id), None)
                changed.append(message_id)
        if changed:
            _save_state(self.state)
        await self._redraw_buttons(role.guild, changed)

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role) -> None:
        # A button shows the name as text, unlike a mention. The first colour adds a line.
        if before.name != after.name or before.colour != after.colour:
            await self._redraw_buttons(after.guild, [
                message_id for message_id, menu in self._guild_menus(after.guild.id)
                if after.id in menu["role_ids"]
            ])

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

    def _auto_roles(self, guild_id: int) -> list[int]:
        return self.state["auto_roles"].get(str(guild_id), [])

    def _set_auto_roles(self, guild_id: int, role_ids: list[int]) -> None:
        if role_ids:
            self.state["auto_roles"][str(guild_id)] = role_ids
        else:
            self.state["auto_roles"].pop(str(guild_id), None)
        _save_state(self.state)

    def _forget_auto_role(self, guild_id: int, role_id: int) -> None:
        role_ids = self._auto_roles(guild_id)
        if role_id in role_ids:
            self._set_auto_roles(guild_id, [other for other in role_ids if other != role_id])

    async def _apply_auto_roles(self, member: discord.Member) -> None:
        """
        Give `member` every configured auto-role the bot can currently assign.

        Roles that were deleted, moved above the bot, or given elevated
        permissions are skipped with a warning rather than failing the batch.
        """
        guild = member.guild
        roles = []
        for role_id in self._auto_roles(guild.id):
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

    def _guild_menus(self, guild_id: int) -> list[tuple[int, RoleMenu]]:
        """This server's menus with their (first) message ids, newest first."""
        return sorted(
            (
                (int(message_id), menu) for message_id, menu in self.state["menus"].items()
                if menu["guild_id"] == guild_id
            ),
            key=lambda entry: entry[0],
            reverse=True,
        )

    def _reaction_menus(self, guild_id: int) -> list[tuple[int, RoleMenu]]:
        return [entry for entry in self._guild_menus(guild_id) if not entry[1].get("buttons")]

    def _find_menu(self, message_id: int) -> RoleMenu | None:
        """The menu that a message belongs to, whether it's the first or the second one."""
        menus = self.state["menus"]
        return menus.get(str(message_id)) or next(
            (menu for menu in menus.values() if menu.get("more_id") == message_id), None
        )

    def _register_menu(self, message_id: int, menu: RoleMenu) -> None:
        self.state["menus"][str(message_id)] = menu
        _save_state(self.state)

    def _forget_menus(self, message_ids: set[int]) -> None:
        """Drop deleted messages. A lost second message is posted again with the next change."""
        menus = self.state["menus"]
        removed = [mid for mid in map(str, message_ids) if menus.pop(mid, None)]
        cut_short = [menu for menu in menus.values() if menu.get("more_id") in message_ids]
        for menu in cut_short:
            del menu["more_id"]
        if removed or cut_short:
            _save_state(self.state)

    async def _toggle_role(self, interaction: discord.Interaction, role_id: int) -> str:
        """
        Give the member the role whose button they tapped, or take it away.

        Returns the private reply. Every role is re-validated at this moment.
        """
        menu = self._find_menu(interaction.message.id)
        if interaction.message.flags.ephemeral:
            return "This is only a preview. Its buttons work in the posted menu."
        if menu is None:
            return "This menu isn't in use anymore. Please tell an admin."
        if role_id not in menu["role_ids"]:
            return "That role isn't in this menu anymore."
        role = interaction.guild.get_role(role_id)
        if not _is_usable(role):
            logger.warning(
                "Refusing unusable menu role %s in guild %s", role_id, interaction.guild_id
            )
            return "I can't give that role right now. Please tell an admin."
        member = interaction.user
        dropping = role in member.roles
        try:
            if dropping:
                await member.remove_roles(role, reason="Role menu")
            else:
                await member.add_roles(role, reason="Role menu")
        except discord.HTTPException:
            logger.exception(
                "Menu role %s failed for member %s in guild %s",
                role_id, member.id, interaction.guild_id,
            )
            return "I couldn't change that role. Please try again or tell an admin."
        if dropping:
            return f"You dropped {role.mention}. Tap it again to get it back."
        return f"You now have {role.mention}. Tap it again to drop it."

    async def _handle_reaction(
        self, payload: discord.RawReactionActionEvent, adding: bool
    ) -> None:
        """
        Give or take the role mapped to a reaction on a reaction menu.

        Uses raw events so reactions on messages posted before a restart (and
        never cached) still work. Every role is re-validated at reaction
        time. Failures are logged; there's no way to reply to a reaction.
        """
        if payload.guild_id is None or payload.user_id == self.client.user.id:
            return
        menu = self.state["menus"].get(str(payload.message_id))
        if menu is None or menu.get("buttons"):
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

    async def _delete_message(
        self, channel: discord.abc.Messageable, message_id: int | None
    ) -> None:
        if message_id is not None:
            try:
                await channel.get_partial_message(message_id).delete()
            except discord.NotFound:
                pass

    async def _post_menu(self, channel: discord.TextChannel, menu: RoleMenu) -> None:
        """Post and save a new button menu. Raises discord.HTTPException, leaving nothing behind."""
        first, *rest = _menu_views(menu, channel.guild)
        message = await channel.send(view=first, allowed_mentions=_NO_MENTIONS)
        try:
            for view in rest:
                menu["more_id"] = (
                    await channel.send(view=view, allowed_mentions=_NO_MENTIONS)
                ).id
        except discord.HTTPException:
            await self._delete_message(channel, message.id)
            raise
        self._register_menu(message.id, menu)

    async def _show_rest(
        self, channel: discord.abc.Messageable, message_id: int | None, view: discord.ui.LayoutView
    ) -> int:
        """Show the roles that don't fit in the first message; returns that message's id."""
        if message_id is not None:
            try:
                await channel.get_partial_message(message_id).edit(
                    view=view, allowed_mentions=_NO_MENTIONS
                )
                return message_id
            except discord.NotFound:
                pass
        return (await channel.send(view=view, allowed_mentions=_NO_MENTIONS)).id

    async def _push_menu(
        self, guild: discord.Guild, message_id: int, menu: RoleMenu
    ) -> str | None:
        """
        Show `menu` in its posted messages and save it.

        Returns a problem for the admin on failure. Nothing is saved when
        Discord refuses the change, and a menu whose message is gone is forgotten.
        """
        channel = guild.get_channel_or_thread(menu["channel_id"])
        if channel is None:
            self._forget_menus({message_id})
            return None
        menu = {**menu}
        roles = _menu_roles(menu, guild)
        more_id = menu.pop("more_id", None)
        rest = []
        if menu.get("buttons"):
            first, *rest = _menu_views(menu, guild)
            # Clears the embed too, for a menu that is switching from reactions.
            content = {"embed": None, "view": first}
        else:
            content = {"embed": _menu_embed(menu, roles)}
        try:
            # The second message goes first, so no role is missing if Discord refuses it.
            for view in rest:
                menu["more_id"] = await self._show_rest(channel, more_id, view)
            message = await channel.get_partial_message(message_id).edit(
                **content, allowed_mentions=_NO_MENTIONS
            )
        except discord.HTTPException as e:
            if isinstance(e, discord.NotFound):
                await self._tidy_up(channel, menu.get("more_id") or more_id)
                self._forget_menus({message_id})
                return None
            if menu.get("more_id") != more_id:
                await self._tidy_up(channel, menu.get("more_id"))
            return f"{_refusal(e)} Nothing changed."
        self._register_menu(message_id, menu)
        if more_id != menu.get("more_id"):
            await self._tidy_up(channel, more_id)
        try:
            await _sync_reactions(message, menu, [] if menu.get("buttons") else roles)
        except discord.HTTPException as e:
            return f"Saved, but I couldn't update every reaction. {_refusal(e)}"
        return None

    async def _tidy_up(self, channel: discord.abc.Messageable, message_id: int | None) -> None:
        """Delete a second message that isn't needed. Its buttons do nothing if this fails."""
        try:
            await self._delete_message(channel, message_id)
        except discord.HTTPException:
            logger.exception("Couldn't delete the leftover role menu message %s", message_id)

    async def _redraw_buttons(self, guild: discord.Guild, message_ids: list[int]) -> None:
        """Update posted button menus after a role changed in the server settings."""
        for message_id in message_ids:
            menu = self.state["menus"].get(str(message_id))
            if menu is not None and menu.get("buttons"):
                problem = await self._push_menu(guild, message_id, menu)
                if problem:
                    logger.warning("Couldn't redraw role menu %s: %s", message_id, problem)


async def setup(client):
    # discord.py extension entry point — called by `bot.load_extension`.
    await client.add_cog(Roles(client))
