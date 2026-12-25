<div align="center">
<table>
<tr valign="top">
<td>

<h1 align="center">⋆.ೃ࿔🌸*:･ $\color{#fda2f5}{\textbf{PekkaBot2}}$ *🌸࿔.ೃ⋆</h1>

<h4 align="center">🌸 A Personal Discord Bot 🌸</h4>

</td>
<td width="170">
<img src="assets/PetMe.png" width="150" alt="PekkaBot2 avatar">
</td>
</tr>
</table>
</div>

## 🎀 $\color{#fda2f5}{\textbf{Layout}}$

```
PekkaBot2/
├── Connection.py        # entry point — run this
├── src/
│   └── cogs/            # feature modules (auto-loaded on startup)
├── config/              # token, deps, docs
└── data/                # runtime state (gitignored)
```

## 🎀 $\color{#fda2f5}{\textbf{Tech Stack}}$

| Dependency | Version | Purpose |
|---|---|---|
| [discord.py](https://github.com/Rapptz/discord.py) | 2.7+ | Discord API wrapper |
| [emoji](https://github.com/carpedm20/emoji) | 2.14+ | Optional. Converts built-in emoji names like `:fire:` in role menus |
| Python | 3.11+ | Runtime |

The entry point is [`Connection.py`](Connection.py) at the repo root; library code lives under [`src/`](src/).

## 🎀 $\color{#fda2f5}{\textbf{Setup}}$

### **1. Install dependencies**

```bash
pip install -r config/requirements.txt
```

### **2. BotConstants.py**

`config/BotConstants.py` is gitignored. Create it locally with at minimum:

```python
TOKEN = "YOUR_BOT_TOKEN"
INVITE_URL = "YOUR_INVITE_URL"


def get_token():
    return TOKEN


def get_invite_url():
    return INVITE_URL
```

`TOKEN` is your bot's secret. Copy it from your application's *Bot → Token* tab. Never commit it.

`INVITE_URL` is what `/invite` posts. Generate it from your application's *OAuth2 → URL Generator* tab.

### **3. Discord Developer Portal**

In the [Discord Developer Portal](https://discord.com/developers/applications), under **Bot → Privileged Gateway Intents**:
- **Server Members Intent** — turn **on**. Auto-roles need it to see members joining; without it the bot refuses to start.
- **Message Content Intent** — leave **off** for the current slash-only setup. Only enable it later if you add prefix commands that need to read message text.

For role assignment, the bot needs the **Manage Roles** permission, plus **Send Messages**, **Embed Links**, **Add Reactions**, and **Read Message History** in channels where it posts role menus. **Manage Messages** is optional; with it, the bot also clears reactions that no longer belong to a role (include these when generating `INVITE_URL`). Its own role must sit **above** every role it hands out in *Server Settings → Roles*.

### **4. Run**

From the repo root:

```bash
python Connection.py
```

The bot logs to `output.log` in the launch directory. The file is overwritten on each launch. If a command or menu fails, the bot replies with a short ephemeral error, and the full traceback goes to `output.log`.

## 🎀 $\color{#fda2f5}{\textbf{Architecture}}$

| Module | Description |
|---|---|
| [Connection.py](Connection.py) | Bot entry point at the repo root. |
| [config/BotConstants.py](config/BotConstants.py) | Holds the Discord token and exposes `get_token()` / `get_invite_url()`. |
| [src/cogs/Reminders.py](src/cogs/Reminders.py) | `/reminder` slash command group for recurring weekly reminders. **Currently disabled** (see `DISABLED_COGS`). |
| [src/cogs/Invite.py](src/cogs/Invite.py) | `/invite` slash command that returns the bot's OAuth2 invite link. |
| [src/cogs/Roles.py](src/cogs/Roles.py) | `/rolemenu` and `/autorole` command groups, the reaction role menus and their editor, the reaction listeners, and the on-join listener that applies auto-roles. |
| [src/cogs/Quiz.py](src/cogs/Quiz.py) | `/quiz` command group for admins, the answer buttons under each posted question, and `/scorecard` for everyone. |
| [data/](data/) | Auto-created at runtime. Holds `Reminders.json` (reminder schedules), `UserTimezones.json` (per-user default timezones), `Roles.json` (per-server auto-roles and posted role menus), and `Quiz.json` (posted quiz questions and members' answers). |

## 🎀 $\color{#fda2f5}{\textbf{Adding a new cog}}$

Every `.py` file under `src/cogs/` is auto-loaded on startup by [`Connection`](Connection.py). To add a new feature, drop a file in that directory with this skeleton:

```python
import discord
from discord import app_commands
from discord.ext import commands


class MyCog(commands.Cog):
    def __init__(self, client):
        self.client = client

    @app_commands.command(name="hello", description="Say hi.")
    async def hello(self, interaction: discord.Interaction):
        await interaction.response.send_message("Hi!", ephemeral=True)


async def setup(client):
    await client.add_cog(MyCog(client))
```

Restart the bot and the new commands appear after the next slash-command sync. Discord can take up to an hour to globally propagate brand-new slash commands the first time. Files starting with `_` (e.g. `__init__.py`, `_helpers.py`) are skipped, so you can keep cog-internal support modules alongside the cogs.

To turn a cog off without deleting it, add its file name (without `.py`) to `DISABLED_COGS` in [`Connection.py`](Connection.py). Its commands disappear on the next sync and its background tasks stop; its saved data in `data/` is left untouched. Remove the name to turn it back on.

## 🎀 $\color{#fda2f5}{\textbf{Commands}}$

Every active slash command except `/scorecard` is **Administrator-only**: members without Administrator don't see the commands at all, and they can't be used in DMs. The bot also checks Administrator itself when a command runs, so changing a command's permissions in *Server Settings → Integrations* won't let non-admins use it. Members only react to the public role menus and tap the quiz buttons the commands post.

### **Reminders (Manage Messages Permission)**

> **Currently disabled.** `Reminders` is listed in `DISABLED_COGS` in [`Connection.py`](Connection.py), so these commands aren't registered and scheduled reminders don't fire. Saved reminders in `data/Reminders.json` are kept. Remove it from `DISABLED_COGS` to re-enable.

Five subcommands of the `/reminder` slash group. Permissions can be re-bound in *Server Settings → Integrations → [Your Bot] → reminder*.

| Command | Description |
|---|---|
| `/reminder add [channel] [weekdays] [time] [lead_minutes] [message]` | Schedule a recurring reminder. `weekdays` accepts a day, comma-separated list, or preset (`everyday`/`weekdays`/`weekends`). `time` is `HH:MM` 24-hour. `lead_minutes` is the lead time before the event the embedded timestamp points to. |
| `/reminder list` | Ephemeral list of every reminder with its `#id`. |
| `/reminder test [id]` | Fires a reminder immediately. Does not affect its schedule. |
| `/reminder remove [id]` | Deletes a reminder. |
| `/reminder timezone [tz]` | Set your default timezone for new `/reminder add` calls (shorthand like `PST` or a full IANA name). Existing reminders keep the timezone they were created with. |

Times use your stored timezone (default `America/Los_Angeles`). `/add` rejects channels you can't post in, and rejects `@everyone`/`@here`/`@role` mentions unless you have **Mention Everyone** there.

**Sample output**

When a reminder fires, the bot posts:

```
Event starts <t:UNIX:R>
```

where `UNIX` is the event's Unix timestamp. Discord renders that token in each viewer's local timezone as a relative phrase:

> Event starts **in 2 hours**

### **Roles (Administrator)**

Reaction role menus via `/rolemenu` and automatic on-join roles via `/autorole`.

| Command | Description |
|---|---|
| `/rolemenu create [channel] [title] [intro]` | Opens a menu where you pick up to 20 roles, then posts an embed in `channel` with one line per role and a reaction for each. Members react to get a role and remove their reaction to drop it. Each role starts with a letter emote (🇦, 🇧, …), and the editor opens right after so you can pick your own emotes. `title` defaults to *Pick your roles*; `intro` is optional text shown above the roles. |
| `/rolemenu edit [menu]` | Pick a menu from the suggestions to open its editor: change which roles it offers, change a role's emote, edit the title and intro text, or delete the menu. Changes, including the reactions, go live immediately. |
| `/autorole add` | Opens an embed showing the current auto-roles with a menu to pick more. New members get these roles when they join. |
| `/autorole remove [role]` | Stop giving this role on join. Members who already have it keep it. |
| `/autorole list` | Ephemeral embed of this server's auto-roles, flagging any the bot can't currently assign. |

You can only configure roles below your own highest role (the server owner is exempt), and never `@everyone` or integration-managed roles (bot, booster, subscription). Roles with moderator-level permissions (Administrator, Ban Members, Manage Roles, …) can't be auto-roles or offered in a role menu.

**Sample output**

After setting emotes, a menu looks like:

> **Pick your roles**
> Choose the colour you want to show up as.
>
> 🔴 **@Red**
> 🔵 **@Blue**
> 📣 **@Announcements**
>
> *React to get a role. Remove your reaction to drop it.*
> 🔴 3  🔵 5  📣 12

To change a role's emote, choose **Change a role's emote** in the editor. The popup has a dropdown of this server's emotes, so you don't need to remember names, and a box for any of Discord's built-in emoji: type its name like `:fire:` or paste it like 🔥. Each emote can be used for only one role per menu, and Discord checks it's a real emoji before it's saved. The intro text can include emotes by name the same way (`:pepehappy:`, `:fire:`). If a server emote and a built-in emoji share a name, the server emote wins.

Menus posted by earlier versions of the bot update automatically when the bot starts. Dropdown menus switch to reactions with letter emotes, and any per-role descriptions are removed.

### **Quiz (Administrator, plus `/scorecard` for everyone)**

| Command | Description |
|---|---|
| `/quiz post [channel] [starts] [ends]` | `starts` is when the question appears: leave it empty for now, type a time, or pick **After the last question ends**. `ends` is when it closes: the next 12am Pacific after it starts by default, a time you type, or `off`. Opens a pop-up with two boxes, one for the question with its options and one for the answer. You get a private preview, then **Post** (or **Schedule**) or **Edit**. |
| `/quiz cancel [question]` | Drops a scheduled question before it's posted, and shows you its text. |
| `/quiz reveal [question]` | Closes the question, marks the right option, and replies to it with the answer and your explanation. |
| `/quiz endtime [time] [question]` | Sets when questions close and reveal their answer on their own. Leave `question` empty to set it for every active question. `time` is Pacific time, like `12/26 12am`, `2026-12-26 00:00` or `9:30pm` (the next one); `off` removes it. The posted questions show the end time. |
| `/quiz results [question]` | Leave `question` empty to privately list every scheduled, active and finished question, with answer counts and everyone's score on the finished ones. Pick a question to see who chose which option. |
| `/quiz clear [question]` | Takes one question, or all of them if left empty, off the `/quiz results` list and its scores. Nothing is deleted: answers and `/scorecard` are unaffected. An active question can still be answered, and is listed again when you reveal it. |
| `/scorecard` | For every member. Privately shows their own score and picks. Unrevealed questions show only what they picked, not whether it's right. |

Paste the question with one option per line, lettered from A (2 to 10 options). The number is optional and becomes the title:

```
7. Meteofly has raised its Defense Level by 4. What happens when you land a crit?
A) The crit is weakened like any hit
B) The crit resets its Defense Level
C) The crit ignores the raised Defense
```

The answer starts with the right letter, and anything after it is shown as the explanation:

```
7. C) The crit ignores the raised Defense. A crit did 2.7 times the damage of a normal hit.
```

Members tap a letter under the question. Only they see the confirmation, it doesn't say whether they're right, and they can change their pick until the reveal. Nothing posted publicly says what anyone picked; only admins can see that, through `/quiz results`.

All answers are kept in `data/Quiz.json`. To cancel a question, delete its message before revealing it. Revealed questions keep counting even if their message is deleted.

### **Invite (Administrator)**

| Command | Description |
|---|---|
| `/invite` | Posts the bot's OAuth2 invite link in the channel so it can be added to another server. The link itself lives in `INVITE_URL` inside [config/BotConstants.py](config/BotConstants.py). |

## 🎀 $\color{#fda2f5}{\textbf{Limitations}}$

- Slash-command updates take up to ~1 hour to globally propagate the first time. Set `SYNC_GUILD_ID` in [`Connection.py`](Connection.py) to your home guild's id for instant per-guild syncs while iterating.
- The scheduler matches reminders at minute granularity; if the bot is offline through a scheduled minute, a startup catch-up pass will fire any reminder that was due in the last 10 minutes (`CATCHUP_WINDOW_MINUTES`). Outages longer than that drop the missed fire.
- DST behavior depends on the chosen timezone. UTC has no DST. A DST zone (e.g. `America/Los_Angeles`) will skip a reminder scheduled inside the spring-forward gap and rely on `last_fired` to prevent double-fire on fall-back.
- `last_fired` is keyed by ISO date in the reminder's stored timezone. Changing your `/reminder timezone` *after* a reminder fires today won't affect the dedup, but new reminders use the new zone going forward.
- Reminder text containing `@everyone`/`@here`/`@role` is rejected unless the creator has **Mention Everyone** in the target channel. Bots can't bypass the creator's own permissions for these mentions.
- Reminder data is global across every server the bot is in — the bot doesn't yet partition state per-guild. Auto-roles, by contrast, are stored per server.
- Role menus offer at most 20 roles each (`MAX_MENU_ROLES`, Discord's limit on different reactions per message). Older dropdown menus with more than 20 roles keep their first 20 when converted. Intro text is capped at 750 typed characters (`MAX_MENU_INTRO_LEN`). A server emote is stored as about 25 characters, so an emote-heavy intro can still exceed Discord's 4096-character embed limit; such edits are rejected with a message and nothing changes.
- Reaction changes happen silently: the bot can't reply to a reaction, so if a role can't be given (for example it was moved above the bot's role), nothing happens for the member and the reason is logged to `output.log`.
- Removing a reaction always removes the role, even if the member got that role some other way.
- Built-in emoji names like `:fire:` are converted by the optional `emoji` package. If it isn't installed, the bot logs a warning at startup and built-in emoji have to be pasted instead. Its names mostly match Discord's, but a few differ, and skin-tone variants like `:thumbsup_tone2:` aren't recognised; paste those directly.
- The emote dropdown lists up to 25 of this server's emotes, alphabetically. With more than that, type the emote's name (`:name:`) in the box instead.
- The `/rolemenu create`, `/rolemenu edit`, and `/autorole add` menus stop responding after 5 minutes (`ADMIN_MENU_TIMEOUT_SECONDS`); run the command again.
- If the bot is offline when a quiz question should end or start, it catches up once it's back online. If an automatic reveal or post fails, it retries every 10 minutes (`RETRY_SECONDS`).
- **After the last question ends** is turned into a fixed time when you pick it. If you later change that question's end time or reveal it early, the scheduled question still appears at the original time.
- A quiz question deleted while the bot is offline still shows as open until an admin tries to reveal it, because the bot never hears about the deletion.
- Auto-roles apply only to members who join *after* the role is added; existing members aren't backfilled. Bot accounts never receive auto-roles.
- In servers with Membership Screening (rules acceptance), auto-roles are held until the new member accepts the rules.
- If an auto-role or menu role is later moved above the bot's role or given moderator permissions, it's skipped (auto-roles log to `output.log`; `/autorole list` flags it). Deleted roles are removed from auto-roles and menus automatically; a posted menu keeps showing a deleted role's line and reaction until it's next edited.

## 🎀 $\color{#fda2f5}{\textbf{Authors}}$

- **@Pekkapost** — Bot Creator

Forked from the original [Narmaya Bot](https://github.com/Pekkapost/Narmaya-Bot) framework.
