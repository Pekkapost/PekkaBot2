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

For role assignment, the bot needs the **Manage Roles** permission, plus **View Channel**, **Send Messages** and **Read Message History** in channels where it posts role menus. Older menus that still use reactions also need **Embed Links** and **Add Reactions**. **Manage Messages** is optional; with it, the bot also clears reactions that no longer belong to a role, and everyone's reactions when a menu switches to buttons (include these when generating `INVITE_URL`). Its own role must sit **above** every role it hands out in *Server Settings → Roles*.

### **4. Run**

From the repo root:

```bash
python Connection.py
```

The bot logs to `output.log` in the launch directory. Every line has a time, and restarts add to the file. At 1 MB it is renamed to `output.log.1`, and the three newest old files are kept. If a command or menu fails, the bot replies with a short ephemeral error, and the full traceback goes to `output.log`.

## 🎀 $\color{#fda2f5}{\textbf{Architecture}}$

| Module | Description |
|---|---|
| [Connection.py](Connection.py) | Bot entry point at the repo root. |
| [config/BotConstants.py](config/BotConstants.py) | Holds the Discord token and exposes `get_token()` / `get_invite_url()`. |
| [src/cogs/Invite.py](src/cogs/Invite.py) | `/invite` slash command that returns the bot's OAuth2 invite link. |
| [src/cogs/Roles.py](src/cogs/Roles.py) | `/roles` panel for admins, the role menus and the listeners for their buttons and reactions, and the on-join listener that applies auto-roles. |
| [src/cogs/Quiz.py](src/cogs/Quiz.py) | `/quiz` panel for admins, the answer buttons under each posted question, and `/scorecard` for everyone. |
| [data/](data/) | Auto-created at runtime. Holds `Roles.json` (per-server auto-roles and posted role menus) and `Quiz.json` (posted quiz questions and members' answers). |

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

Every active slash command except `/scorecard` is **Administrator-only**: members without Administrator don't see the commands at all, and they can't be used in DMs. The bot also checks Administrator itself when a command runs, so changing a command's permissions in *Server Settings → Integrations* won't let non-admins use it. The one exception is `QUIZ_ADMIN_IDS`, described under **Quiz** below. Members only use the public role menus and the quiz buttons the commands post.

### **Roles (Administrator)**

Role menus members pick from, and roles every new member gets.

| Command | Description |
|---|---|
| `/roles` | Opens a private panel with the server's role menus and the roles new members get. Everything else is a button on it, listed below. |

| Button on the panel | What it does |
|---|---|
| **New Menu** | Asks for a title, optional text, up to 20 roles and a channel, then shows a private preview. Nothing is posted until **Post**; **Change Emotes** and **Edit** change the preview, and **Discard** drops it. |
| *Pick a menu to change it* | Opens a posted menu with **Change Emotes**, **Edit** (title, text and roles) and **Delete Menu**. Changes go live right away. |
| **Switch To Buttons**, **Switch All To Buttons** | Only for menus from before the buttons, which use reactions. Turns one menu, or all of them, into buttons in place, after a question. The reactions and their counts go away, and a menu can't go back. Letter emotes from when the menu was made are dropped. |
| **Change Auto-Roles** | Sets which roles new members get. Members who are already here don't change. The panel marks any role the bot can't give right now. |

You can only configure roles below your own highest role (the server owner is exempt), and never `@everyone` or integration-managed roles (bot, booster, subscription). Roles with moderator-level permissions (Administrator, Ban Members, Manage Roles, …) can't be auto-roles or offered in a role menu.

**Sample output**

A menu has one button per line, each with the role's emote and name:

> **Pick your roles**
> Choose the colour you want to show up as.
>
> `🔴 Red`
> `🔵 Blue`
> `📣 Announcements`
>
> *Tap to get a role. Tap again to drop it.*

If any role has a colour, a line above the buttons names the roles in their colours, because Discord always shows button text in grey.

Every tap gets a private reply, like *You now have @Red. Tap it again to drop it.*, also when the bot can't give the role. Menus that still use reactions keep working as before: reacting gives the role, and removing the reaction drops it.

**Change Emotes** has a dropdown of this server's emotes, so you don't need to remember names, and a box for any of Discord's built-in emoji: type its name like `:fire:` or paste it like 🔥. Roles on buttons can also go without an emote. In a menu with reactions, every role needs its own. Discord checks it's a real emoji before it's saved. The intro text can include emotes by name the same way (`:pepehappy:`, `:fire:`). If a server emote and a built-in emoji share a name, the server emote wins.

### **Quiz (Administrator, plus `/scorecard` for everyone)**

| Command | Description |
|---|---|
| `/quiz` | Opens a private panel with everyone's score and every open, scheduled and finished question. Everything else about the quiz is a button on it, listed below. |
| `/scorecard` | For every member. Privately shows their own score and picks. Unrevealed questions show only what they picked, not whether it's right. |

| Button on the panel | What it does |
|---|---|
| **New question** | Opens a form for the channel, the question with its options, the answer, and when it starts and ends. Left empty, it starts now and ends at the next 12am Pacific. Type `after last` as the start to queue it behind the last question, or `off` as the end to close it by hand. You get a private preview, then **Post** (or **Schedule**), **Edit** or **Discard**. |
| **Set end times** | Sets when every open question closes and reveals its answer on its own. Times are Pacific, like `12/26 12am`, `2026-12-26 00:00` or `9:30pm` (the next one); `off` removes it. The posted questions show the end time. |
| **DM scores** | For when the quiz is over. Tells you how many members would get a DM, and after you click **Send DMs**, privately sends everyone who answered their score, plus each finished question with their answer and the right one. Questions that aren't revealed yet are left out, and you're warned if there are any. Cleared questions count. Running it again sends new DMs to everyone. |
| **Clear finished** | Takes the finished questions off the panel and its scores. Nothing is deleted: answers, `/scorecard` and the DMs are unaffected. |
| *Pick a question* | Shows who chose which option. An open question can be revealed right away or get another end time, and a scheduled one can be cancelled. |

To let someone without Administrator use `/quiz`, add their Discord user id to `config/BotConstants.py` as `QUIZ_ADMIN_IDS = {123456789012345678}` and restart the bot. Discord still hides `/quiz` from them until you also add them under *Server Settings → Integrations → [Your Bot] → /quiz*.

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

Members tap a letter under the question. Only they see the confirmation, it doesn't say whether they're right, and they can change their pick until the reveal. Nothing posted publicly says what anyone picked; only admins can see that, through `/quiz`. The score DMs hold only the member's own answers.

All answers are kept in `data/Quiz.json`. To cancel a question, delete its message before revealing it. Revealed questions keep counting even if their message is deleted.

### **Invite (Administrator)**

| Command | Description |
|---|---|
| `/invite` | Posts the bot's OAuth2 invite link in the channel so it can be added to another server. The link itself lives in `INVITE_URL` inside [config/BotConstants.py](config/BotConstants.py). |

## 🎀 $\color{#fda2f5}{\textbf{Limitations}}$

- Slash-command updates take up to ~1 hour to globally propagate the first time. Set `SYNC_GUILD_ID` in [`Connection.py`](Connection.py) to your home guild's id for instant per-guild syncs while iterating.
- A role menu holds up to 20 roles (`MAX_MENU_ROLES`). Discord limits how much fits in one message, so roles after the first 18 (`MAX_ROLES_PER_MESSAGE`) go in a second message. For a menu that switches from reactions, that message lands at the bottom of the channel. The private preview shows the first 15 roles (`MAX_PREVIEW_ROLES`).
- Without **Manage Messages** in a channel, a menu that switches to buttons there keeps members' old reactions, which do nothing. The bot says so before the switch.
- A button stays on its menu while the bot can't give its role, for example because the role was moved above the bot's. Tapping it then says so.
- Menu text is capped at 750 typed characters (`MAX_MENU_INTRO_LEN`). A server emote is stored as about 25 characters, so an emote-heavy text can still be too long; such edits are rejected with a message and nothing changes.
- Menus that still use reactions are silent: the bot can't reply to a reaction, so if a role can't be given (for example it was moved above the bot's role), nothing happens for the member and the reason is logged to `output.log`.
- Removing a reaction always removes the role, even if the member got that role some other way.
- Built-in emoji names like `:fire:` are converted by the optional `emoji` package. If it isn't installed, the bot logs a warning at startup and built-in emoji have to be pasted instead. Its names mostly match Discord's, but a few differ, and skin-tone variants like `:thumbsup_tone2:` aren't recognised; paste those directly.
- The emote dropdown lists up to 25 of this server's emotes, alphabetically. With more than that, type the emote's name (`:name:`) in the box instead.
- The `/roles` panel lists links to the 10 newest menus, and its dropdown holds the 25 newest.
- If the bot is offline when a quiz question should end or start, it catches up once it's back online. If an automatic reveal or post fails, it retries every 10 minutes (`RETRY_SECONDS`).
- Starting a question `after last` is turned into a fixed time when you submit the form. If you later change that question's end time or reveal it early, the scheduled question still appears at the original time.
- **DM scores** can't reach members who turned off DMs from the server or left it. It lists them for you afterwards. The DMs go out about one per second (`DM_PAUSE_SECONDS`), because Discord can block bots that open many at once.
- The `/quiz` and `/roles` panels and their previews stop responding after 15 minutes without a click (`PANEL_TIMEOUT_SECONDS`); run the command again.
- A quiz question deleted while the bot is offline still shows as open until an admin tries to reveal it, because the bot never hears about the deletion.
- Auto-roles apply only to members who join *after* the role is added; existing members aren't backfilled. Bot accounts never receive auto-roles.
- In servers with Membership Screening (rules acceptance), auto-roles are held until the new member accepts the rules.
- If an auto-role or menu role is later moved above the bot's role or given moderator permissions, it's skipped (auto-roles log to `output.log`; `/roles` marks it). Deleted roles are removed from auto-roles and menus automatically; a menu with reactions keeps showing a deleted role's line until it's next edited.

## 🎀 $\color{#fda2f5}{\textbf{Authors}}$

- **@Pekkapost** — Bot Creator

Forked from the original [Narmaya Bot](https://github.com/Pekkapost/Narmaya-Bot) framework.
