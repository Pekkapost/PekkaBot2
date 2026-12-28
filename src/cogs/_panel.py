"""Shared by the cogs that show a private panel."""

from collections.abc import Awaitable, Callable

import discord


class PanelButton(discord.ui.Button):
    """A button that runs `action` when it's clicked."""

    def __init__(
        self,
        label: str,
        action: Callable[[discord.Interaction], Awaitable[None]],
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        disabled: bool = False,
    ):
        super().__init__(label=label, style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.action(interaction)
