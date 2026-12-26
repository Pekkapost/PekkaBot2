"""
Discord bot entry point.

Lives at the repo root so the bot can be launched directly with
`python Connection.py`.

Responsibilities:
- Build the Bot client with the right intents and presence.
- Auto-load every cog module found in `src/cogs/`.
- Sync the application command tree with Discord on startup.
"""

import os
import sys

# Anchor every path on the directory this file lives in (repo root) rather than the process CWD.
ROOT = os.path.dirname(os.path.realpath(__file__))
SRC = os.path.join(ROOT, "src")
CONFIG = os.path.join(ROOT, "config")
sys.path.insert(0, SRC)
sys.path.insert(0, CONFIG)

# Hidden function that contains the bot secret token.
from BotConstants import get_token

import asyncio
import logging
from logging.handlers import RotatingFileHandler

import discord
from discord.ext import commands
from discord.ext.commands import Bot, CommandNotFound

SYNC_GUILD_ID: int | None = None

# Cog modules (file names under src/cogs/, without .py) that are kept in the
# repo but not loaded. Their slash commands disappear on the next sync, and
# any background tasks they own don't run. Remove a name to re-enable it.
DISABLED_COGS: set[str] = set()

# Bot logs go to output.log in the launch directory. Restarts add to it; when
# it reaches 1 MB it becomes output.log.1, and the three newest old ones are kept.
logger = logging.getLogger(__name__)
logging.basicConfig(
    handlers=[
        RotatingFileHandler("output.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    ],
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)


class MyClient(Bot):
    """Bot subclass with custom lifecycle hooks and a global command-error filter."""

    async def on_ready(self):
        # Fires every time the gateway connection is (re)established.
        print(f"We have logged in as {self.user}")

    async def setup_hook(self) -> None:
        # Runs once before the bot starts receiving events.
        self.tree.error(self.on_app_command_error)
        if SYNC_GUILD_ID is not None:
            guild = discord.Object(id=SYNC_GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: discord.app_commands.AppCommandError
    ) -> None:
        """
        Log a failed slash command and tell the invoker what broke.

        Without a reply Discord only shows "The application did not respond",
        which hides the cause. Admins also get the exception summary, which
        saves a trip to output.log; members only hear that it failed.
        """
        # Cog interaction_checks have already replied with a permission message.
        if isinstance(error, discord.app_commands.CheckFailure):
            return
        cause = getattr(error, "original", error)
        name = interaction.command.qualified_name if interaction.command else "unknown"
        logger.error("Unhandled error in /%s", name, exc_info=cause)
        notice = (
            f"Something went wrong running `/{name}`: `{type(cause).__name__}: {cause}`"[:1900]
            + "\nFull details are in `output.log`."
            if interaction.permissions.administrator
            else f"Something went wrong running `/{name}`. Please tell an admin."
        )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(notice, ephemeral=True)
            else:
                await interaction.response.send_message(notice, ephemeral=True)
        except discord.HTTPException:
            # Usually the 3-second response window already expired.
            logger.exception("Could not report the error for /%s to the user", name)

    async def on_command_error(self, ctx, error):
        # Ignore CommandNotFound errors raised when a user tries to invoke a
        # command that doesn't exist (e.g. random @mention text the bot
        # picked up via commands.when_mentioned).
        if isinstance(error, CommandNotFound):
            return
        logger.exception("Unhandled command error", exc_info=error)
        raise error

    async def init_cogs(self):
        # Discover and load every .py file under src/cogs/ as an extension.
        # Files starting with `_` (e.g. __init__.py, _helpers.py) and names in
        # DISABLED_COGS are skipped. Failures are logged (with traceback) but
        # don't block other cogs.
        cogs_dir = os.path.join(SRC, "cogs")
        for file in os.listdir(cogs_dir):
            if file.endswith(".py") and not file.startswith("_"):
                name = file[:-3]
                if name in DISABLED_COGS:
                    logger.info("Skipping disabled cog %s", name)
                    continue
                try:
                    await self.load_extension(f"cogs.{name}")
                except Exception:
                    logger.exception("Failed to load cog %s", name)


async def main():
    # Custom presence: "Listening to Pekka Bot".
    listening = discord.Activity(type=discord.ActivityType.listening, name="Pekka Bot")
    # Server Members is a privileged intent: required for join events (auto-roles)
    # and must also be switched on in the Developer Portal.
    intents = discord.Intents.default()
    intents.members = True
    # We currently do not use prefix commands, but we need to set a non-empty
    # prefix to initialize the Bot. when_mentioned makes the dispatcher only
    # look at @mentions, which is inert with no prefix commands registered.
    client = MyClient(
        command_prefix=commands.when_mentioned,
        intents=intents,
        case_insensitive=True,
        activity=listening,
        status=discord.Status.online,
    )
    # `async with client` guarantees a clean shutdown of the gateway connection.
    async with client:
        await client.init_cogs()
        try:
            await client.start(get_token())
        except discord.LoginFailure:
            print(
                "Discord rejected the token. Check `TOKEN` in "
                "config/BotConstants.py — copy a fresh value from "
                "your application's Bot → Token tab."
            )
            return
        except discord.PrivilegedIntentsRequired:
            print(
                "Discord refused the Server Members intent. Enable it under "
                "your application's Bot → Privileged Gateway Intents tab."
            )
            return

asyncio.run(main())
