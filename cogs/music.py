"""Discord commands for music and the shared karaoke queue."""

import asyncio
import logging
import random
from collections import deque
from itertools import islice

import discord
from discord import app_commands
from discord.ext import commands

from cogs.audio import MAX_PLAYLIST, UNAVAILABLE_TITLES, extract_info, extract_playlist, is_playlist_url
from cogs.messages import PublicMessageError
from cogs.music_controls import PlaybackInput, fmt_duration
from cogs.player import Player, Track

log = logging.getLogger("musicbot")


class Music(Player, commands.Cog):
    async def cog_load(self):
        self.bot.add_view(self.panels.playback_view)

    async def control_guard(
        self, interaction: discord.Interaction, *, feature: str | None = None,
        mutation: bool = True, allow_disconnected: bool = False,
    ) -> bool:
        guild = interaction.guild
        if guild is None:
            await self.fail(interaction, "Playback controls are only available in a server.")
            return False
        enabled = self.bot.features.enabled
        allowed = enabled(guild.id, feature) if feature else (
            enabled(guild.id, "music") or enabled(guild.id, "karaoke")
        )
        if not allowed:
            await self.fail(interaction, f"{feature.capitalize() if feature else 'Music and karaoke'} is disabled. A member with Manage Server can enable it with `/toggle`.")
            return False
        if not mutation:
            return True
        voice = getattr(interaction.user, "voice", None)
        vc = guild.voice_client
        if not voice or not voice.channel:
            await self.fail(interaction, "Join my voice channel before changing playback.")
            return False
        if vc is None:
            if allow_disconnected:
                return True
            await self.fail(interaction, "I'm not in a voice channel. Use Play or Karaoke to start.")
            return False
        if vc.channel != voice.channel:
            await self.fail(interaction, "You must be in my voice channel to change playback.")
            return False
        return True

    async def defer(self, interaction: discord.Interaction):
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)

    async def dispatch_control(self, interaction: discord.Interaction, action: str):
        if action in {"play", "karaoke"}:
            feature = "music" if action == "play" else "karaoke"
            if await self.control_guard(interaction, feature=feature, allow_disconnected=True):
                await interaction.response.send_modal(PlaybackInput(karaoke=action == "karaoke"))
            return
        if not await self.control_guard(interaction, mutation=action not in {"queue", "controls"}):
            return
        await self.defer(interaction)
        if action == "lyrics":
            return await self.toggle_lyrics(interaction)
        if action == "pause_resume":
            vc = interaction.guild.voice_client
            action = "resume" if vc and vc.is_paused() else "pause"
        command = getattr(self, action)
        await command.callback(self, interaction)

    async def toggle_lyrics(self, interaction: discord.Interaction):
        guild = interaction.guild
        async with self.play_locks.setdefault(guild.id, asyncio.Lock()):
            state = self.state(guild)
            track = state.current
            if track is None or track.lyrics is None:
                return await self.fail(interaction, "Nothing is playing.")
            await track.lyrics.set_enabled(not track.lyrics.enabled)
            await self.panels.refresh_panel(guild, state)
            await self.bot.messages.reply(
                interaction, f"Lyrics are now **{'on' if track.lyrics.enabled else 'off'}**.",
                ephemeral=True,
            )

    async def fail(self, interaction: discord.Interaction, text: str):
        """Errors never become public, including after an interaction expires."""
        try:
            await self.bot.messages.reply(interaction, text, ephemeral=True)
        except discord.HTTPException:
            log.warning("Couldn't deliver a private playback response: %s", text, exc_info=True)

    async def cog_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        original = getattr(error, "original", error)
        if isinstance(original, PublicMessageError):
            return await self.fail(interaction, str(original))
        log.error("Music command failed", exc_info=(type(original), original, original.__traceback__))
        await self.fail(interaction, "Couldn't complete playback. Check the bot's voice/webhook permissions and console.")

    # ---------- commands ----------
    @app_commands.command(name="controls", description="Post a fresh playback dashboard")
    @app_commands.guild_only()
    async def controls(self, interaction: discord.Interaction):
        if not await self.control_guard(interaction, mutation=False):
            return
        await self.defer(interaction)
        async with self.panels.panel_locks.setdefault(interaction.guild.id, asyncio.Lock()):
            state = self.state(interaction.guild)
            await self.panels.restore_panel(interaction.guild, state)
            previous = state.panel
            source = getattr(interaction, "message", None)
            source_is_panel = source is not None and any(
                (getattr(component, "custom_id", None) or "").startswith("playback:")
                for row in source.components for component in getattr(row, "children", [])
            )
            panel = await self.bot.messages.reply(
                interaction, embed=self.panels.panel_embed(interaction.guild, state), view=self.panels.playback_view
            )
            if panel is not None:
                state.text_channel = interaction.channel
                state.panel = panel
                self.panels.remember_panel(interaction.guild.id, panel)
                obsolete = {message.id: message for message in (
                    previous, source if source_is_panel else None
                ) if message is not None and message.id != panel.id}
                for message in obsolete.values():
                    try:
                        await self.bot.messages.delete(message)
                    except PublicMessageError as error:
                        await self.fail(interaction, str(error))

    @app_commands.command(name="joinsound", description="Toggle the arrival sound for this server")
    @app_commands.describe(enabled="Turn it on or off; omit to toggle")
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.guild_only()
    async def joinsound(self, interaction: discord.Interaction, enabled: bool | None = None):
        if not interaction.permissions.manage_channels:
            return await self.fail(interaction, "You need Manage Channels to change the join sound.")
        guild_id = interaction.guild.id
        if enabled is None:
            enabled = not self.bot.features.enabled(guild_id, "join_sound")
        try:
            self.bot.features.set_enabled(guild_id, "join_sound", enabled)
        except OSError:
            log.exception("Couldn't save join sound settings")
            return await self.fail(interaction, "Couldn't save the setting; nothing changed. Check the console.")
        text = f"Join sound is now **{'on' if enabled else 'off'}** for this server."
        if enabled and not self.join_sound_file.is_file():
            text += f" Add your audio file at `{self.join_sound_file}` before the next join."
        await self.bot.messages.reply(interaction, text, ephemeral=True)

    async def enqueue(self, interaction: discord.Interaction, query: str):
        if not await self.control_guard(interaction, feature="music", allow_disconnected=True):
            return
        await self.defer(interaction)
        if not await self.control_guard(interaction, feature="music", allow_disconnected=True):
            return
        async with self.preparing_track(interaction.guild):
            await self._enqueue_query(interaction, query)

    async def _enqueue_query(self, interaction: discord.Interaction, query: str):
        guild = interaction.guild
        channel = interaction.user.voice.channel
        if is_playlist_url(query):
            await self.join_voice(guild, channel)
            return await self.enqueue_playlist(interaction, query)

        state = self.state(guild)
        # Don't fetch expiring URLs for songs waiting behind another track.
        if state.current or state.queue:
            await self.join_voice(guild, channel)
            track = Track(query, query, None, interaction.user.display_name)
            return await self.enqueue_tracks(interaction, [track], f"Queued: **{query}**")

        voice_result, info = await asyncio.gather(
            self.join_voice(guild, channel),
            self.lookup_media(extract_info, query),
            return_exceptions=True,
        )
        if isinstance(voice_result, BaseException):
            raise voice_result
        if isinstance(info, BaseException):
            log.warning("Lookup failed for %r: %s", query, info)
            return await self.fail(interaction, "Couldn't find anything for that.")
        if not await self.control_guard(interaction, feature="music"):
            return

        track = Track(
            title=info.get("title", "Unknown"),
            webpage_url=info.get("webpage_url") or info.get("url"),
            duration=info.get("duration"),
            requester=interaction.user.display_name,
        )
        await self.enqueue_tracks(
            interaction, [track], f"Queued: **{track.title}**", ready_stream=(track, info)
        )

    @app_commands.command(name="play", description="Play a song from a URL or search term")
    @app_commands.describe(query="Song link, playlist link, or search words")
    @app_commands.guild_only()
    async def play(self, interaction: discord.Interaction, query: str):
        await self.enqueue(interaction, query)

    async def enqueue_tracks(
        self, interaction: discord.Interaction, tracks: list[Track], header: str,
        ready_stream: tuple[Track, dict] | None = None,
    ):
        if not await self.control_guard(interaction, feature="music"):
            return
        vc = interaction.guild.voice_client
        loading = not (vc.is_playing() or vc.is_paused())
        first = await self.bot.messages.reply(interaction, header + "\nLoading..." if loading else header)
        if first is None:
            return
        if not await self.control_guard(interaction, feature="music"):
            return
        await self.add_tracks(interaction, tracks, first, ready_stream, header if loading else "")

    async def add_tracks(self, interaction, tracks, first, ready_stream=None, loading_header=""):
        state = self.state(interaction.guild)
        state.text_channel = interaction.channel
        state.queue.extend(tracks)
        vc = interaction.guild.voice_client
        if vc.is_playing() or vc.is_paused():
            if loading_header:
                try:
                    await self.bot.messages.edit(first, loading_header)
                except PublicMessageError as error:
                    await self.fail(interaction, str(error))
            await self.panels.refresh_panel(interaction.guild, state)
        else:
            await self.play_next(interaction.guild, first, ready_stream=ready_stream)

    async def enqueue_prepared(
        self, interaction: discord.Interaction, track: Track,
    ) -> bool:
        if not await self.control_guard(interaction, feature="karaoke", allow_disconnected=True):
            return False
        voice = interaction.user.voice
        vc = await self.join_voice(interaction.guild, voice.channel)
        if not await self.control_guard(interaction, feature="karaoke"):
            return False
        try:
            first = await self.bot.messages.send(
                interaction.channel,
                f"{'Queued' if vc.is_playing() or vc.is_paused() else 'Loading'} karaoke: **{track.title}**",
            )
        except PublicMessageError as error:
            await self.fail(interaction, str(error))
            return False
        if not await self.control_guard(interaction, feature="karaoke"):
            return False
        track.karaoke.enqueued = True
        await self.add_tracks(interaction, [track], first)
        return True

    async def enqueue_playlist(self, interaction: discord.Interaction, url: str):
        try:
            title, entries = await self.lookup_media(extract_playlist, url)
        except Exception as e:
            log.warning("Playlist lookup failed for %r: %s", url, e)
            return await self.fail(interaction, "Couldn't read that playlist. Is it a public playlist link?")

        tracks = []
        for e in entries:
            link = e.get("webpage_url") or e.get("url")
            if not link or e.get("title") in UNAVAILABLE_TITLES:
                continue  # skip private/deleted/unplayable entries
            tracks.append(
                Track(
                    title=e.get("title") or "Unknown",
                    webpage_url=link,
                    duration=e.get("duration"),
                    requester=interaction.user.display_name,
                )
            )
        if not tracks:
            return await self.fail(interaction, "Couldn't find any playable songs in that playlist.")
        if not await self.control_guard(interaction, feature="music"):
            return

        header = f"Queued **{len(tracks)}** songs from **{title}**."
        if len(entries) >= MAX_PLAYLIST:
            header += f" (Limited to the first {MAX_PLAYLIST}.)"
        await self.enqueue_tracks(interaction, tracks, header)

    @app_commands.command(name="move", description="Move a song already in the queue (default: to position 1, next up)")
    @app_commands.describe(position="Current position of the song in /queue", to="New position (default 1 = plays next)")
    @app_commands.guild_only()
    async def move(
        self,
        interaction: discord.Interaction,
        position: app_commands.Range[int, 1],
        to: app_commands.Range[int, 1] = 1,
    ):
        if not await self.control_guard(interaction):
            return
        await self.defer(interaction)
        state = self.state(interaction.guild)
        items = list(state.queue)
        if not items:
            return await self.fail(interaction, "The queue is empty.")
        if position > len(items):
            return await self.fail(interaction, f"There's no song at position {position} (queue has {len(items)}).")
        to = min(to, len(items))
        track = items.pop(position - 1)
        items.insert(to - 1, track)
        state.queue = deque(items)
        where = "next up" if to == 1 else f"position {to}"
        await self.bot.messages.reply(interaction, f"Moved **{track.title}** to {where}.")
        await self.panels.refresh_panel(interaction.guild, state)

    @app_commands.command(name="skip", description="Skip the current song")
    @app_commands.guild_only()
    async def skip(self, interaction: discord.Interaction):
        if not await self.control_guard(interaction):
            return
        await self.defer(interaction)
        vc = interaction.guild.voice_client
        if vc and (vc.is_playing() or vc.is_paused()):
            state = self.state(interaction.guild)
            state.loop = False  # otherwise loop would replay the skipped track
            vc.stop()
            await self.bot.messages.reply(interaction, "Skipped.", ephemeral=True)
            await self.panels.refresh_panel(interaction.guild, state)
        else:
            await self.fail(interaction, "Nothing is playing.")

    @app_commands.command(name="pause", description="Pause playback")
    @app_commands.guild_only()
    async def pause(self, interaction: discord.Interaction):
        if not await self.control_guard(interaction):
            return
        await self.defer(interaction)
        vc = interaction.guild.voice_client
        if vc and vc.is_playing():
            vc.pause()
            await self.bot.messages.reply(interaction, "Paused.", ephemeral=True)
            await self.panels.refresh_panel(interaction.guild, self.state(interaction.guild))
        else:
            await self.fail(interaction, "Nothing is playing.")

    @app_commands.command(name="resume", description="Resume playback")
    @app_commands.guild_only()
    async def resume(self, interaction: discord.Interaction):
        if not await self.control_guard(interaction):
            return
        await self.defer(interaction)
        vc = interaction.guild.voice_client
        if vc and vc.is_paused():
            vc.resume()
            await self.bot.messages.reply(interaction, "Resumed.", ephemeral=True)
            await self.panels.refresh_panel(interaction.guild, self.state(interaction.guild))
        else:
            await self.fail(interaction, "Nothing is paused.")

    @app_commands.command(name="leave", description="Disconnect from voice")
    @app_commands.guild_only()
    async def leave(self, interaction: discord.Interaction):
        if not await self.control_guard(interaction):
            return
        await self.defer(interaction)
        await self.disconnect(interaction.guild)
        await self.bot.messages.reply(interaction, "Disconnected from voice.")

    @app_commands.command(name="queue", description="Show the queue")
    @app_commands.guild_only()
    async def queue(self, interaction: discord.Interaction):
        if not await self.control_guard(interaction, mutation=False):
            return
        state = self.state(interaction.guild)
        if not state.current and not state.queue:
            return await self.fail(interaction, "The queue is empty.")
        lines = []
        if state.current:
            lines.append(f"**Now:** {state.current.title} [{fmt_duration(state.current.duration)}]")
        for i, t in enumerate(islice(state.queue, 10), 1):
            lines.append(f"{i}. {t.title} [{fmt_duration(t.duration)}]")
        if len(state.queue) > 10:
            lines.append(f"...and {len(state.queue) - 10} more")
        await self.bot.messages.reply(interaction, "\n".join(lines), ephemeral=True)

    @app_commands.command(name="nowplaying", description="Show the current song")
    @app_commands.guild_only()
    async def nowplaying(self, interaction: discord.Interaction):
        if not await self.control_guard(interaction, mutation=False):
            return
        t = self.state(interaction.guild).current
        if not t:
            return await self.fail(interaction, "Nothing is playing.")
        await self.bot.messages.reply(
            interaction, f"**{t.title}** [{fmt_duration(t.duration)}]\n{t.webpage_url}", ephemeral=True
        )

    @app_commands.command(name="loop", description="Toggle looping the current song")
    @app_commands.guild_only()
    async def loop(self, interaction: discord.Interaction):
        if not await self.control_guard(interaction):
            return
        await self.defer(interaction)
        state = self.state(interaction.guild)
        state.loop = not state.loop
        await self.bot.messages.reply(interaction, f"Loop is now {'on' if state.loop else 'off'}.")
        await self.panels.refresh_panel(interaction.guild, state)

    @app_commands.command(name="shuffle", description="Shuffle the queue")
    @app_commands.guild_only()
    async def shuffle(self, interaction: discord.Interaction):
        if not await self.control_guard(interaction):
            return
        await self.defer(interaction)
        state = self.state(interaction.guild)
        items = list(state.queue)
        random.shuffle(items)
        state.queue = deque(items)
        await self.bot.messages.reply(interaction, "Queue shuffled.")
        await self.panels.refresh_panel(interaction.guild, state)

    # ---------- housekeeping ----------

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        """Leave when everyone else has left the channel."""
        if self.bot.user and member.id == self.bot.user.id and before.channel and not after.channel:
            state = self.states.pop(member.guild.id, None)
            if state:
                await self.clear_tracks(state, "Disconnected")
                state.notice = "Disconnected"
                await self.panels.refresh_panel(member.guild, state)
            return
        vc = member.guild.voice_client
        if vc is None or vc.channel is None or before.channel == after.channel:
            return
        bot_moved = self.bot.user and member.id == self.bot.user.id and after.channel == vc.channel
        if not bot_moved and (member.bot or before.channel != vc.channel):
            return
        if not any(not m.bot for m in vc.channel.members):
            await self.disconnect(member.guild, "Everyone left")

    async def cog_unload(self):
        for guild_id in list(self.states):
            guild = self.bot.get_guild(guild_id)
            if guild:
                await self.disconnect(guild, "Bot shutting down")
            else:
                await self.clear_tracks(self.states.pop(guild_id), "Bot shutting down")
        self.panels.playback_view.stop()


async def setup(bot: commands.Bot):
    await bot.add_cog(Music(bot))
