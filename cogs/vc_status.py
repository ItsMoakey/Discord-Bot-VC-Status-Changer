import asyncio
import logging
import os
import re
from collections import ChainMap
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from cogs import storage

log = logging.getLogger("vcstatus")

# stored in the working directory (next to vc_status_bot.py), same as the original script
DATA_FILE = Path(os.getenv("VC_EMOJI_FILE") or "vc_emojis.json")
DEFAULT_EMOJI = ""
EMPTY_STATUS = ""

CUSTOM_EMOJI_PATTERN = re.compile(r"<a?:[A-Za-z0-9_]+:\d+>")


def _validate_emojis(emojis: dict, *, allow_deleted: bool = False) -> None:
    if not isinstance(emojis, dict) or any(
        not uid.isdecimal() or not (isinstance(value, str) or (allow_deleted and value is None))
        for uid, value in emojis.items()
    ):
        raise ValueError("Invalid VC emoji assignments")


class StatusStore:
    """Legacy assignments are read-only defaults. A guild can hide one with null."""

    def __init__(self, path: Path, legacy: dict[str, str], guilds: dict):
        self.path = path
        self._legacy = legacy
        self._guilds = guilds
        self._lock = asyncio.Lock()

    @classmethod
    async def load(cls, path: Path):
        data = await storage.read_json(path) or {}
        if "guilds" not in data:
            # A flat file is upgraded on its first successful edit.
            _validate_emojis(data)
            return cls(path, data, {})
        if set(data) != {"legacy", "guilds"} or not isinstance(data["guilds"], dict):
            raise ValueError("Invalid VC status settings")
        _validate_emojis(data["legacy"])
        for guild_id, guild in data["guilds"].items():
            if not guild_id.isdecimal() or not isinstance(guild, dict):
                raise ValueError("Invalid VC guild settings")
            _validate_emojis(guild.get("emojis", {}), allow_deleted=True)
            paused = guild.get("paused", [])
            if not isinstance(paused, list) or any(type(cid) is not int for cid in paused):
                raise ValueError("Invalid paused voice channels")
        return cls(path, data["legacy"], data["guilds"])

    def emojis(self, guild_id: int) -> ChainMap[str, str | None]:
        guild = self._guilds.get(str(guild_id), {})
        return ChainMap(guild.get("emojis", {}), self._legacy)

    def paused(self, guild_id: int, channel_id: int) -> bool:
        return channel_id in self._guilds.get(str(guild_id), {}).get("paused", ())

    async def _save_guild(self, key: str, **changes) -> None:
        guild = {**self._guilds.get(key, {}), **changes}
        guilds = {**self._guilds, key: guild}
        await storage.write_json(self.path, {"legacy": self._legacy, "guilds": guilds})
        self._guilds = guilds

    async def set_emoji(self, guild_id: int, user_id: int, emoji: str | None) -> str | None:
        key, uid = str(guild_id), str(user_id)
        async with self._lock:
            overrides = self._guilds.get(key, {}).get("emojis", {})
            default = self._legacy.get(uid)
            previous = overrides.get(uid, default)
            if previous != emoji:
                updated = overrides.copy()
                if emoji == default:
                    del updated[uid]
                else:
                    updated[uid] = emoji
                await self._save_guild(key, emojis=updated)
            return previous

    async def toggle_pause(self, guild_id: int, channel_id: int) -> bool:
        key = str(guild_id)
        async with self._lock:
            paused = list(self._guilds.get(key, {}).get("paused", ()))
            if channel_id in paused:
                paused.remove(channel_id)
            else:
                paused.append(channel_id)
            await self._save_guild(key, paused=paused)
            return channel_id in paused


def readable_emoji(emoji: str) -> str:
    match = re.search(r":([A-Za-z0-9_]+):", emoji)
    return f":{match.group(1)}:" if match else emoji


def looks_like_emoji(text: str) -> bool:
    text = text.strip()
    if CUSTOM_EMOJI_PATTERN.fullmatch(text):
        return True
    return not text.isascii()


def has_manage_channels(interaction: discord.Interaction) -> bool:
    return bool(interaction.guild and interaction.permissions.manage_channels)


class VCStatus(commands.Cog):
    """Voice channel status emojis."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.store: StatusStore
        self._session: aiohttp.ClientSession | None = None

    async def cog_load(self):
        self.store = await StatusStore.load(DATA_FILE)

    async def cog_unload(self):
        if self._session and not self._session.closed:
            await self._session.close()

    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    # ---------- status logic ----------

    def pick_status_for(self, channel: discord.VoiceChannel) -> str:
        # every member counts, including bots: give the bot an emoji with /vcadd and it shows up too
        members = channel.members
        if not members:
            return EMPTY_STATUS
        assignments = self.store.emojis(channel.guild.id)
        emojis = (assignments.get(str(member.id)) for member in members)
        return " ".join(filter(None, emojis)) or DEFAULT_EMOJI

    async def update_channel_status(self, channel: discord.VoiceChannel, status: str) -> bool:
        url = f"https://discord.com/api/v10/channels/{channel.id}/voice-status"
        headers = {
            "Authorization": f"Bot {self.bot.http.token}",
            "Content-Type": "application/json",
        }
        async with self.session().put(url, json={"status": status}, headers=headers) as resp:
            ok = resp.status in (200, 204)
            label = readable_emoji(status) if status else "(cleared)"
            if ok:
                log.info("#%s -> %s", channel.name, label)
            else:
                log.warning("#%s -> failed (%s): %s", channel.name, resp.status, await resp.text())
            return ok

    async def refresh_channel(self, channel: discord.VoiceChannel | discord.StageChannel):
        if not isinstance(channel, discord.VoiceChannel):
            return True
        if not self.bot.features.enabled(channel.guild.id, "vc_status"):
            return True
        if self.store.paused(channel.guild.id, channel.id):
            return True
        return await self.update_channel_status(channel, self.pick_status_for(channel))

    async def on_feature_toggle(self, guild: discord.Guild, feature: str, enabled: bool):
        if feature != "vc_status":
            return
        failed = False
        for channel in guild.voice_channels:
            if self.store.paused(guild.id, channel.id):
                continue
            try:
                if enabled:
                    ok = await self.refresh_channel(channel)
                else:
                    ok = await self.update_channel_status(channel, EMPTY_STATUS)
                failed = not ok or failed
            except Exception:
                failed = True
                log.exception("Could not update status for channel %s after feature toggle", channel.id)
        if failed:
            raise RuntimeError("Some voice channel statuses could not be updated")

    # ---------- listeners ----------

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if not self.bot.features.enabled(member.guild.id, "vc_status"):
            return
        to_refresh = set()
        if before.channel and before.channel != after.channel:
            to_refresh.add(before.channel)
        if after.channel and after.channel != before.channel:
            to_refresh.add(after.channel)
        for ch in to_refresh:
            await self.refresh_channel(ch)

    # ---------- commands ----------

    @app_commands.command(name="vcadd", description="Give yourself (or someone else) a VC emoji.")
    @app_commands.describe(user="Who to assign the emoji to", emoji="A server emoji or unicode emoji")
    @app_commands.guild_only()
    async def vcadd(self, interaction: discord.Interaction, user: discord.Member, emoji: str):
        if user.id != interaction.user.id and not has_manage_channels(interaction):
            return await interaction.response.send_message(
                "You can only set your own emoji. Setting others' requires **Manage Channels**.",
                ephemeral=True,
            )

        emoji = emoji.strip()
        if not looks_like_emoji(emoji):
            return await interaction.response.send_message("Thats not an emoji 💀", ephemeral=True)

        try:
            await self.store.set_emoji(interaction.guild.id, user.id, emoji)
        except OSError:
            log.exception("Could not save emoji for guild %s", interaction.guild.id)
            return await interaction.response.send_message(
                "Couldn't save the emoji. Nothing changed.", ephemeral=True,
            )

        if user.voice and user.voice.channel:
            await self.refresh_channel(user.voice.channel)
        await interaction.response.send_message(
            f"{user.mention} → {emoji}", ephemeral=True
        )

    @app_commands.command(name="vcdelete", description="Remove your (or someone else's) VC emoji.")
    @app_commands.describe(user="Who to remove")
    @app_commands.guild_only()
    async def vcdelete(self, interaction: discord.Interaction, user: discord.Member):
        if user.id != interaction.user.id and not has_manage_channels(interaction):
            return await interaction.response.send_message(
                "You can only remove your own emoji. Removing others' requires **Manage Channels**.",
                ephemeral=True,
            )

        try:
            removed = await self.store.set_emoji(interaction.guild.id, user.id, None)
        except OSError:
            log.exception("Could not delete emoji for guild %s", interaction.guild.id)
            return await interaction.response.send_message(
                "Couldn't delete the emoji. Nothing changed.", ephemeral=True,
            )
        if removed is None:
            return await interaction.response.send_message(
                f"{user.mention} doesn't have an emoji assigned.", ephemeral=True
            )

        if user.voice and user.voice.channel:
            await self.refresh_channel(user.voice.channel)

        await interaction.response.send_message(
            f"Removed {removed} from {user.mention}.",
            ephemeral=True,
        )

    @app_commands.command(
        name="vclist",
        description="See VC emoji assignments. Shows your current channel if you're in one, otherwise the whole server.",
    )
    @app_commands.guild_only()
    async def vclist(self, interaction: discord.Interaction):
        assignments = self.store.emojis(interaction.guild.id)
        if not assignments:
            return await interaction.response.send_message(
                "No emojis set. Use `/vcadd` to add one.", ephemeral=True
            )

        member = interaction.guild.get_member(interaction.user.id)
        vc = member.voice.channel if member and member.voice else None

        if vc:
            lines = [
                f"{emoji}  {m.mention}" for m in vc.members
                if (emoji := assignments.get(str(m.id)))
            ]
            if not lines:
                return await interaction.response.send_message(
                    f"Nobody in #{vc.name} has an emoji assigned yet.", ephemeral=True
                )
            header = f"**Emojis in #{vc.name}:**"
        else:
            header = "**VC emoji assignments:**"
            lines = []
            for uid, emoji in assignments.items():
                if emoji and (member := interaction.guild.get_member(int(uid))):
                    lines.append(f"{emoji}  {member.mention}")
            if not lines:
                return await interaction.response.send_message(
                    "No assignments for anyone currently in this server.", ephemeral=True
                )

        await interaction.response.send_message(header + "\n" + "\n".join(lines), ephemeral=True)

    @app_commands.command(name="vcstatus", description="Manually refresh a voice channel's status.")
    @app_commands.describe(channel="The voice channel to refresh")
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.guild_only()
    async def vcstatus(self, interaction: discord.Interaction, channel: discord.VoiceChannel):
        if not has_manage_channels(interaction):
            return await interaction.response.send_message(
                "You need Manage Channels to refresh a voice channel's status.", ephemeral=True,
            )
        status = self.pick_status_for(channel)
        if await self.update_channel_status(channel, status):
            label = readable_emoji(status) if status else "(cleared)"
            await interaction.response.send_message(
                f"**{channel.name}**: {label}", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                f"Couldn't update **{channel.name}**.", ephemeral=True
            )

    @app_commands.command(name="vctoggle", description="Pause or resume the bot for the VC you're currently in.")
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.guild_only()
    async def vctoggle(self, interaction: discord.Interaction):
        if not has_manage_channels(interaction):
            return await interaction.response.send_message(
                "You need Manage Channels to pause or resume voice channel statuses.", ephemeral=True,
            )
        member = interaction.guild.get_member(interaction.user.id)
        if not member or not member.voice or not isinstance(member.voice.channel, discord.VoiceChannel):
            return await interaction.response.send_message(
                "You need to be in a regular voice channel to use this.", ephemeral=True
            )

        channel = member.voice.channel
        try:
            paused = await self.store.toggle_pause(interaction.guild.id, channel.id)
        except OSError:
            log.exception("Could not toggle status updates for channel %s", channel.id)
            return await interaction.response.send_message(
                "Couldn't save the channel setting. Nothing changed.", ephemeral=True,
            )
        msg = f"{'Paused' if paused else 'Resumed'} **#{channel.name}**."
        await interaction.response.send_message(msg, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(VCStatus(bot))