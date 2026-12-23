"""Persistent controls and playback panels for each server."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cogs.player import GuildState

import discord
from cogs.messages import PublicMessageError

log = logging.getLogger("musicbot")


class PlaybackInput(discord.ui.Modal):
    query = discord.ui.TextInput(
        label="Song URL or search", placeholder="Paste a song link or enter search words", max_length=1000
    )

    def __init__(self, *, karaoke: bool):
        super().__init__(title="Start karaoke" if karaoke else "Play a song")
        self.karaoke = karaoke

    async def on_submit(self, interaction: discord.Interaction):
        music = interaction.client.get_cog("Music")
        if music is None:
            return await interaction.response.send_message(
                embed=discord.Embed(description="The music service is unavailable."), ephemeral=True
            )
        feature = "karaoke" if self.karaoke else "music"
        if not await music.control_guard(interaction, feature=feature, allow_disconnected=True):
            return
        if self.karaoke:
            karaoke = interaction.client.get_cog("Karaoke")
            if karaoke is None:
                return await music.fail(interaction, "The karaoke service is unavailable.")
            await karaoke.karaoke.callback(karaoke, interaction, str(self.query).strip())
        else:
            await music.enqueue(interaction, str(self.query).strip())

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        log.error("Playback input failed", exc_info=(type(error), error, error.__traceback__))
        music = interaction.client.get_cog("Music")
        if music:
            text = str(error) if isinstance(error, PublicMessageError) else "Couldn't start playback. Check voice/webhook permissions and the bot console."
            await music.fail(interaction, text)


class PlaybackButton(discord.ui.Button):
    def __init__(self, action: str, label: str, row: int, style=discord.ButtonStyle.secondary):
        super().__init__(label=label, custom_id=f"playback:{action}", row=row, style=style)
        self.action = action

    async def callback(self, interaction: discord.Interaction):
        music = interaction.client.get_cog("Music")
        if music is None:
            return await interaction.response.send_message(
                embed=discord.Embed(description="The music service is unavailable."), ephemeral=True
            )
        await music.dispatch_control(interaction, self.action)


class PlaybackView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        for action, label, row, style in (
            ("play", "Play", 0, discord.ButtonStyle.success),
            ("karaoke", "Karaoke", 0, discord.ButtonStyle.primary),
            ("queue", "Queue", 0, discord.ButtonStyle.secondary),
            ("pause_resume", "Pause / Resume", 1, discord.ButtonStyle.secondary),
            ("skip", "Skip", 1, discord.ButtonStyle.secondary),
            ("loop", "Loop", 1, discord.ButtonStyle.secondary),
            ("shuffle", "Shuffle", 2, discord.ButtonStyle.secondary),
            ("lyrics", "Lyrics", 2, discord.ButtonStyle.secondary),
            ("leave", "Leave", 2, discord.ButtonStyle.danger),
            ("controls", "Bring controls here", 3, discord.ButtonStyle.primary),
        ):
            self.add_item(PlaybackButton(action, label, row, style))

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        log.error("Playback control failed", exc_info=(type(error), error, error.__traceback__))
        music = interaction.client.get_cog("Music")
        if music:
            text = str(error) if isinstance(error, PublicMessageError) else "Couldn't complete that playback action. Check voice/webhook permissions and the bot console."
            await music.fail(interaction, text)


def fmt_duration(seconds: int | None) -> str:
    if not seconds:
        return "live/unknown"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class PlaybackPanels:
    def __init__(self, bot):
        self.bot = bot
        self.panel_locks: dict[int, asyncio.Lock] = {}
        self.playback_view = PlaybackView()
        self.panel_file = Path(os.getenv("PLAYBACK_PANEL_FILE") or "playback_panels.json")
        try:
            self.panel_refs = json.loads(self.panel_file.read_text(encoding="utf-8")) if self.panel_file.exists() else {}
        except (OSError, ValueError):
            log.exception("Couldn't load saved playback panel references")
            self.panel_refs = {}

    async def restore_panel(self, guild, state):
        reference = self.panel_refs.get(str(guild.id))
        if state.panel is not None or not reference:
            return
        try:
            channel = self.bot.get_channel(reference["channel_id"]) or await self.bot.fetch_channel(reference["channel_id"])
            if channel.guild.id != guild.id:
                return
            _, hook = await self.bot.messages.webhook(channel)
            kwargs = {"thread": channel} if isinstance(channel, discord.Thread) else {}
            state.panel = await hook.fetch_message(reference["message_id"], **kwargs)
            if state.text_channel is None:
                state.text_channel = channel
        except (discord.HTTPException, PublicMessageError, KeyError, TypeError):
            log.info("Saved playback panel is unavailable for guild %s", guild.id)

    def remember_panel(self, guild_id, panel):
        reference = {"channel_id": panel.channel.id, "message_id": panel.id}
        if self.panel_refs.get(str(guild_id)) == reference:
            return
        references = {**self.panel_refs, str(guild_id): reference}
        self.panel_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.panel_file.parent,
                prefix=f".{self.panel_file.name}.", suffix=".tmp", delete=False,
            ) as stream:
                temporary = stream.name
                json.dump(references, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.panel_file)
            temporary = None
            self.panel_refs = references
        finally:
            if temporary is not None:
                os.unlink(temporary)

    def panel_embed(self, guild: discord.Guild, state: GuildState) -> discord.Embed:
        vc = guild.voice_client
        active = vc and (vc.is_playing() or vc.is_paused())
        status = "Disconnected" if vc is None else (
            "Paused" if vc.is_paused() else "Now playing" if active else "Idle"
        )
        lines = []
        if state.notice:
            lines.append(state.notice)
        if active and state.current:
            track = state.current
            lines.append(f"**{track.title}** [{fmt_duration(track.duration)}]\nRequested by {track.requester}")
        elif not active:
            lines.append("Use Play or Karaoke to add a song.")
        embed = discord.Embed(title=f"Playback · {status}", description="\n\n".join(lines)[:4096])
        embed.add_field(name="Loop", value="On" if state.loop else "Off")
        embed.add_field(name="Queued", value=str(len(state.queue)))
        embed.add_field(name="Lyrics", value="On" if state.current and state.current.lyrics and state.current.lyrics.enabled else "Off")
        if vc and vc.channel:
            embed.set_footer(text=f"Voice: {vc.channel.name}")
        return embed

    async def refresh_panel(self, guild: discord.Guild, state: GuildState):
        if state.panel is None:
            return
        try:
            await self.bot.messages.edit(
                state.panel, embed=self.panel_embed(guild, state), view=self.playback_view
            )
        except PublicMessageError as error:
            log.warning("Couldn't refresh playback panel: %s", error)

    async def announce(
        self, state: GuildState, text: str, first: discord.WebhookMessage | None = None, *, fresh: bool = False,
    ):
        """Post or update the server's playback panel in its current text channel."""
        channel = state.text_channel
        if channel is None:
            return
        async with self.panel_locks.setdefault(channel.guild.id, asyncio.Lock()):
            await self.restore_panel(channel.guild, state)
            await self.update_panel(state, text, first, fresh=fresh)

    async def update_panel(
        self, state: GuildState, text: str, first: discord.WebhookMessage | None, *, fresh: bool,
    ):
        channel = state.text_channel
        state.notice = text
        guild = channel.guild
        previous = state.panel
        panel = None if fresh else (previous if previous and previous.channel.id == channel.id else first)
        if panel is not None:
            try:
                await self.bot.messages.edit(
                    panel, embed=self.panel_embed(guild, state), view=self.playback_view
                )
            except PublicMessageError as error:
                log.info("Couldn't edit playback panel: %s", error)
                panel = None
        if panel is None:
            try:
                panel = await self.bot.messages.send(
                    channel, embed=self.panel_embed(guild, state), view=self.playback_view
                )
            except PublicMessageError as error:
                log.warning("Couldn't publish playback panel: %s", error)
                return
        state.panel = panel
        self.remember_panel(guild.id, panel)
        obsolete = {message.id: message for message in (previous, first)
                    if message is not None and message.id != panel.id}
        for message in obsolete.values():
            try:
                await self.bot.messages.delete(message)
            except PublicMessageError as error:
                log.warning("Couldn't remove obsolete playback message: %s", error)
