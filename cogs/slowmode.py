"""Moderator-assigned message cooldowns in explicitly enabled servers."""

import asyncio
import logging
import os
from datetime import datetime
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from cogs import storage

log = logging.getLogger("slowmode")
GUILDS_FILE = Path(__file__).resolve().parent.parent / "slowmode_guilds.json"
MAX_SECONDS = 21600


class Slowmode(commands.Cog):
    def __init__(self, guild_ids: set[int]):
        self.guild_ids = guild_ids
        self.path = Path(os.getenv("SLOWMODE_FILE") or "slowmode.json")
        self.limits: dict[int, dict[int, int]] = {}
        self.last_sent: dict[tuple[int, int], datetime] = {}
        self.debug_limits: dict[tuple[int, int], int] = {}
        self.lock = asyncio.Lock()

    async def cog_load(self):
        data = await storage.read_json(self.path) or {}
        for guild, members in data.items():
            if not guild.isdecimal() or not isinstance(members, dict):
                raise ValueError("Invalid slowmode server settings")
            if any(not member.isdecimal() or type(seconds) is not int or not 1 <= seconds <= MAX_SECONDS
                   for member, seconds in members.items()):
                raise ValueError("Invalid slowmode member or cooldown")
            self.limits[int(guild)] = {int(member): seconds for member, seconds in members.items()}

    async def set_limit(self, guild_id: int, member_id: int, seconds: int | None) -> bool:
        async with self.lock:
            members = self.limits.get(guild_id, {}).copy()
            if seconds is None:
                if members.pop(member_id, None) is None:
                    return False
            else:
                members[member_id] = seconds
            updated = {**self.limits, guild_id: members}
            await storage.write_json(self.path, updated)
            self.limits = updated
            self.debug_limits.pop((guild_id, member_id), None)
            if seconds is None:
                self.last_sent.pop((guild_id, member_id), None)
            return True

    async def configure(self, interaction: discord.Interaction, member: discord.Member, seconds: int | None):
        guild = interaction.guild
        actor = interaction.user
        if guild is None or guild.id not in self.guild_ids:
            text = "Selective slowmode isn't enabled in this server."
        elif not actor.guild_permissions.moderate_members:
            text = "You need Timeout Members to manage slowmode."
        elif member.guild.id != guild.id or member.bot:
            text = "Choose a member of this server, not a bot."
        elif seconds is not None and not 1 <= seconds <= MAX_SECONDS:
            text = f"Choose a cooldown between 1 and {MAX_SECONDS} seconds."
        elif member.id == actor.id:
            key = guild.id, member.id
            if member.id in self.limits.get(guild.id, {}):
                text = "You can't change a moderator-assigned cooldown on yourself."
            elif seconds is None:
                self.debug_limits.pop(key, None)
                self.last_sent.pop(key, None)
                text = "Self-test slowmode is off."
            else:
                self.debug_limits[key] = seconds
                text = f"Self-test: one message every {seconds}s until `/unslowmode` or restart."
                if not interaction.app_permissions.manage_messages:
                    text += " I need Manage Messages to enforce it in this channel."
        elif member.id == guild.owner_id or (actor.id != guild.owner_id and actor.top_role <= member.top_role):
            text = "You can't manage slowmode for the owner or someone at or above your role."
        elif seconds is not None and member.guild_permissions.administrator:
            text = "Administrators can't be placed in slowmode."
        else:
            await interaction.response.defer(ephemeral=True)
            try:
                changed = await self.set_limit(guild.id, member.id, seconds)
            except OSError:
                log.exception("Could not save slowmode settings for guild %s", guild.id)
                text = "Couldn't save slowmode settings. Nothing changed."
            else:
                if not changed:
                    text = f"{member.mention} isn't in slowmode."
                elif seconds is None:
                    text = f"Removed slowmode for {member.mention}."
                else:
                    text = f"{member.mention} can now send one message every {seconds}s across this server."
                    if not interaction.app_permissions.manage_messages:
                        text += " I need Manage Messages to enforce it in this channel."
            return await interaction.followup.send(text, ephemeral=True)
        await interaction.response.send_message(text, ephemeral=True)

    @app_commands.command(description="Set a member's message cooldown across this server")
    @app_commands.guild_only()
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(name="Member to slow down", timeinseconds="Seconds between messages (1 to 21600)")
    async def slowmode(self, interaction: discord.Interaction, name: discord.Member,
                       timeinseconds: app_commands.Range[int, 1, MAX_SECONDS]):
        await self.configure(interaction, name, timeinseconds)

    @app_commands.command(description="Remove a member's server-wide message cooldown")
    @app_commands.guild_only()
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(name="Member to remove from slowmode")
    async def unslowmode(self, interaction: discord.Interaction, name: discord.Member):
        await self.configure(interaction, name, None)

    async def blocked(self, message: discord.Message) -> bool:
        guild = message.guild
        if guild is None or guild.id not in self.guild_ids:
            return False
        author = message.author
        key = guild.id, author.id
        seconds = self.debug_limits.get(key)
        if seconds is None:
            members = self.limits.get(guild.id)
            if not members or author.id not in members or author.id == guild.owner_id:
                return False
            if isinstance(author, discord.Member) and author.guild_permissions.administrator:
                return False
            seconds = members[author.id]
        if (author.bot or message.webhook_id is not None
                or message.type not in (discord.MessageType.default, discord.MessageType.reply)):
            return False

        # Record accepted messages before any await. Rejected messages never extend the wait.
        previous = self.last_sent.get(key)
        if previous is None or (message.created_at - previous).total_seconds() >= seconds:
            self.last_sent[key] = message.created_at
            return False
        try:
            await message.delete()
        except discord.NotFound:
            pass  # Already deleted by the sender or another moderator.
        except discord.HTTPException as error:
            log.warning("Slowmode deletion failed guild=%s channel=%s status=%s", guild.id, message.channel.id, error.status)
        return True


async def setup(bot: commands.Bot):
    config = await storage.read_json(GUILDS_FILE) or {}
    if any(not key.isdecimal() or int(key) <= 0 or not isinstance(value, bool) for key, value in config.items()):
        raise ValueError("Expected server IDs mapped to true or false in slowmode_guilds.json")
    enabled = {int(key) for key, value in config.items() if value}
    # discord.py treats guilds=[] as global registration.
    if enabled:
        await bot.add_cog(Slowmode(enabled), guilds=[discord.Object(id=key) for key in enabled])
    for key in config:
        if key == os.getenv("DEV_GUILD_ID"):
            continue  # setup_hook syncs this guild after copying the global commands.
        try:
            # Sync disabled entries too, to remove previously published commands.
            await bot.tree.sync(guild=discord.Object(id=int(key)))
        except (discord.Forbidden, discord.NotFound):
            log.warning("Cannot sync slowmode in guild %s. Check the bot's membership and command scope.", key)
