"""Discord commands for music and the shared karaoke queue."""

import asyncio
import logging
import os
import random
import sys
from collections import deque
from itertools import islice

if sys.platform == "linux":
    import resource

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.audio import MAX_PLAYLIST, UNAVAILABLE_TITLES, extract_info, extract_playlist, is_playlist_url, validate_query
from cogs.messages import PublicMessageError
from cogs.music_controls import PlaybackInput, fmt_duration
from cogs.player import STARTUP_SECONDS, Player, Skipped, Track
from cogs.song_search import SongSearch, suggest_songs

log = logging.getLogger("musicbot")
MAX_QUEUE_SIZE = max(1, int(os.getenv("MAX_QUEUE_SIZE") or 100))
REQUEST_COOLDOWN = max(0, int(os.getenv("REQUEST_COOLDOWN") or 3))


class Music(Player, commands.Cog):
    def __init__(self, bot: commands.Bot):
        super().__init__(bot)
        self.songs = SongSearch()

    async def cog_load(self):
        await self.panels.load()
        self.bot.add_view(self.panels.playback_view)
        self.maintenance.start()

    async def admit_request(self, interaction):
        guild = interaction.guild
        state = self.states.get(guild.id)
        if state and len(state.queue) + state.pending_requests >= MAX_QUEUE_SIZE:
            await self.fail(interaction, f"The queue is full ({MAX_QUEUE_SIZE} songs). Try again later.")
            return False
        if REQUEST_COOLDOWN:
            key = guild.id, interaction.user.id
            if key in self.cooldowns:
                await self.fail(interaction, f"Wait {REQUEST_COOLDOWN} seconds between song requests.")
                return False
            self.cooldowns[key] = asyncio.get_running_loop().call_later(
                REQUEST_COOLDOWN, self.cooldowns.pop, key, None
            )
        return True

    async def control_guard(
        self, interaction: discord.Interaction, *, feature: str | None = None,
        mutation: bool = True, allow_disconnected: bool = False, skipping: bool = False,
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
            state = self.states.get(guild.id)
            if allow_disconnected:
                return True
            if skipping and state:
                channel = state.joining or (state.karaoke_request and state.karaoke_request[0])
                if channel == voice.channel:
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
        if not await self.control_guard(interaction, mutation=action not in {"queue", "controls"}, skipping=action == "skip"):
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
                await self.panels.remember_panel(interaction.guild.id, panel)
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
        try:
            enabled = await self.bot.features.set_enabled(guild_id, "join_sound", enabled)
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
        query = query.strip()
        try:
            validate_query(query)
        except ValueError:
            return await self.fail(interaction, "Enter a song name or a public HTTP or HTTPS link.")
        if not await self.admit_request(interaction):
            return
        state = self.state(interaction.guild)
        async with self.preparing_track(interaction.guild), state.request_lock:
            if self.states.get(interaction.guild.id) is not state:
                return await self.fail(interaction, "Playback was stopped.")
            if not await self.control_guard(interaction, feature="music", allow_disconnected=True):
                return
            await self._enqueue_query(interaction, query)

    async def _enqueue_query(self, interaction: discord.Interaction, query: str):
        guild = interaction.guild
        channel = interaction.user.voice.channel
        state = self.state(guild)
        playlist = is_playlist_url(query)
        waiting = bool(state.current or state.queue)
        started = asyncio.get_running_loop().time()
        if waiting and not playlist:
            # Don't fetch expiring URLs until the track reaches the player.
            title, duration = self.songs.recent.get(query, (query, None))
            track = Track(title, query, duration, interaction.user.display_name)
            return await self.enqueue_tracks(interaction, [track], f"Queued: **{title}**")
        try:
            work = asyncio.gather(
                self.join_voice(guild, channel),
                self.lookup_media(extract_playlist if playlist else extract_info, query),
                return_exceptions=True,
            )
            if waiting:
                voice, info = await asyncio.wait_for(work, STARTUP_SECONDS)
            else:
                state.joining = channel
                try:
                    voice, info = await state.load(work, started)
                finally:
                    state.joining = None
            if isinstance(voice, BaseException):
                raise voice
            if isinstance(info, BaseException):
                raise info
        except Skipped:
            return await self.fail(interaction, "Loading stopped.")
        except PublicMessageError:
            raise
        except Exception as error:
            log.warning("Lookup failed guild=%s elapsed=%.2fs error=%s", guild.id,
                        asyncio.get_running_loop().time() - started, type(error).__name__)
            text = "Playback took too long to start." if isinstance(error, TimeoutError) else "Couldn't load that song or playlist."
            return await self.fail(interaction, text)
        if playlist:
            return await self.enqueue_playlist(interaction, *info, started=None if waiting else started)
        track = Track(
            requested_at=started,
            title=info.get("title", "Unknown"),
            webpage_url=info.get("webpage_url") or info.get("url"),
            duration=info.get("duration"),
            requester=interaction.user.display_name,
        )
        await self.enqueue_tracks(
            interaction, [track], f"Queued: **{track.title}**", ready_stream=(track, info)
        )

    @app_commands.command(name="play", description="Play a song from a URL or search term")
    @app_commands.describe(query="Type to find a song, or paste a song or playlist link")
    @app_commands.autocomplete(query=suggest_songs)
    @app_commands.guild_only()
    async def play(self, interaction: discord.Interaction, query: str):
        await self.enqueue(interaction, query)

    async def enqueue_tracks(
        self, interaction: discord.Interaction, tracks: list[Track], header: str,
        ready_stream: tuple[Track, dict] | None = None,
    ):
        if not await self.control_guard(interaction, feature="music"):
            return
        if len(self.state(interaction.guild).queue) + len(tracks) > MAX_QUEUE_SIZE:
            return await self.fail(interaction, f"Not enough room. The queue holds {MAX_QUEUE_SIZE} songs.")
        vc = interaction.guild.voice_client
        state = self.state(interaction.guild)
        loading = not (vc.is_playing() or vc.is_paused() or state.current)
        reply = self.bot.messages.reply(interaction, header + "\nLoading..." if loading else header)
        if loading:
            started = tracks[0].requested_at or asyncio.get_running_loop().time()
            try:
                first = await state.load(reply, started)
            except Skipped:
                return await self.fail(interaction, "Loading stopped.")
            except TimeoutError:
                log.warning("Playback announcement timed out guild=%s", interaction.guild.id)
                return await self.fail(interaction, "Playback took too long to start.")
        else:
            first = await reply
        if first is None:
            return
        if not await self.control_guard(interaction, feature="music"):
            return
        await self.add_tracks(interaction, tracks, first, ready_stream, header if loading else "")

    async def add_tracks(self, interaction, tracks, first, ready_stream=None, loading_header=""):
        state = self.state(interaction.guild)
        # Another request can fill the queue while the webhook is in flight.
        if len(state.queue) + len(tracks) > MAX_QUEUE_SIZE:
            await self.bot.messages.edit(first, "The queue filled up. Nothing was added.")
            return False
        state.text_channel = interaction.channel
        if tracks[0].karaoke:
            tracks[0].karaoke.enqueued = True
        state.queue.extend(tracks)
        vc = interaction.guild.voice_client
        if state.current or vc.is_playing() or vc.is_paused():
            tracks[0].requested_at = None
            if loading_header:
                try:
                    await self.bot.messages.edit(first, loading_header)
                except PublicMessageError as error:
                    await self.fail(interaction, str(error))
            await self.panels.refresh_panel(interaction.guild, state)
        else:
            await self.play_next(interaction.guild, first, ready_stream=ready_stream)
        return True

    async def enqueue_prepared(
        self, interaction: discord.Interaction, track: Track,
    ) -> bool:
        if not await self.control_guard(interaction, feature="karaoke", allow_disconnected=True):
            return False
        voice = interaction.user.voice
        track.requested_at = asyncio.get_running_loop().time()
        try:
            async with asyncio.timeout(STARTUP_SECONDS):
                vc = await self.join_voice(interaction.guild, voice.channel)
        except TimeoutError:
            await self.fail(interaction, "Voice connection timed out.")
            return False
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
        state = self.state(interaction.guild)
        async with state.request_lock:
            if not await self.control_guard(interaction, feature="karaoke"):
                return False
            return await self.add_tracks(interaction, [track], first)

    async def enqueue_playlist(self, interaction, title, entries, *, started):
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

        tracks[0].requested_at = started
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
        if not await self.control_guard(interaction, skipping=True):
            return
        guild = interaction.guild
        state = self.states.get(guild.id)
        vc = guild.voice_client
        if not state or not (state.current or state.loading or state.karaoke_request):
            return await self.fail(interaction, "Nothing is playing.")
        state.loop = False
        if state.current:
            state.current.skipped = True
        if state.loading:
            state.loading.cancel()
        elif not state.current and state.karaoke_request:
            state.karaoke_request[1].cancel()
        elif vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
        await self.bot.messages.reply(interaction, "Skipped.", ephemeral=True)
        await self.panels.refresh_panel(guild, state)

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

    @tasks.loop(minutes=5)
    async def maintenance(self):
        self.bot.messages.expire_webhooks()
        for gid, state in list(self.states.items()):
            guild = self.bot.get_guild(gid)
            if not (state.current or state.queue or state.pending_requests or state.idle_task
                    or (guild and guild.voice_client) or gid in self.panels.panel_locks):
                del self.states[gid]
        times = os.times()
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024 if sys.platform == "linux" else "n/a"
        log.info("Resources voice=%d queued=%d pending=%d webhooks=%d peak_rss_mib=%s cpu_seconds=%.1f",
                 len(self.bot.voice_clients), sum(len(s.queue) for s in self.states.values()),
                 sum(s.pending_requests for s in self.states.values()), len(self.bot.messages.webhooks), rss,
                 times.user + times.system + times.children_user + times.children_system)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild):
        state = self.states.pop(guild.id, None)
        if state:
            await self.clear_tracks(state, "Server removed")
        for channel in guild.channels:
            self.bot.messages.webhooks.pop(channel.id, None)
        await self.panels.remember_panel(guild.id, None)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        self.bot.messages.webhooks.pop(channel.id, None)
        guild_id = channel.guild.id
        if self.panels.panel_refs.get(str(guild_id), {}).get("channel_id") == channel.id:
            await self.panels.remember_panel(guild_id, None)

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
        self.maintenance.cancel()
        self.songs.close()
        for timer in self.cooldowns.values():
            timer.cancel()
        self.cooldowns.clear()
        for guild_id in list(self.states):
            guild = self.bot.get_guild(guild_id)
            if guild:
                await self.disconnect(guild, "Bot shutting down")
            else:
                await self.clear_tracks(self.states.pop(guild_id), "Bot shutting down")
        self.panels.playback_view.stop()


async def setup(bot: commands.Bot):
    await bot.add_cog(Music(bot))
