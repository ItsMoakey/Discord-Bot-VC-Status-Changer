import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import discord

from cogs import slowmode
from cogs.instagram_embed import InstagramEmbed
from vc_status_bot import Bot


class SlowmodeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = root / "guilds.json"
        self.config.write_text('{"123": true}')
        self.enterContext(patch.object(slowmode, "GUILDS_FILE", self.config))
        self.enterContext(patch.dict(os.environ, SLOWMODE_FILE=str(root / "members.json"), DEV_GUILD_ID=""))
        self.guild = NS(id=123, owner_id=1, name="Test server")
        self.mod = NS(id=2, top_role=10, guild_permissions=discord.Permissions(moderate_members=True))
        self.member = self.user(3)
        self.cog = slowmode.Slowmode({123})
        await self.cog.cog_load()

    def user(self, uid):
        return NS(id=uid, guild=self.guild, mention=f"<@{uid}>", bot=False, top_role=1, send=AsyncMock(),
                  guild_permissions=discord.Permissions.none())

    def interaction(self):
        return NS(guild=self.guild, user=self.mod, app_permissions=discord.Permissions(manage_messages=True),
                  response=NS(send_message=AsyncMock(), defer=AsyncMock()), followup=NS(send=AsyncMock()))

    def message(self, seconds, author=None, channel=10):
        return NS(guild=self.guild, author=author or self.member, channel=NS(id=channel), webhook_id=None,
                  type=discord.MessageType.default, delete=AsyncMock(), edit=AsyncMock(),
                  created_at=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds),
                  content="https://instagram.com/reel/abc/")

    async def test_commands_never_global_even_if_all_servers_disabled(self):
        for enabled in (True, False):
            if not enabled:
                self.config.write_text('{"123": false}')
            async with Bot() as bot:
                bot.tree.sync = AsyncMock()
                await slowmode.setup(bot)
                names = {c.name for c in bot.tree.get_commands(guild=discord.Object(id=123))}
                self.assertEqual(names, {"slowmode", "unslowmode"} if enabled else set())
                self.assertFalse(bot.tree.get_commands())
                self.assertFalse(bot.tree.get_commands(guild=discord.Object(id=456)))

    async def test_independent_timers_across_channels_replies_and_exact_boundary(self):
        other = self.user(4)
        await asyncio.gather(*(
            self.cog.slowmode.callback(self.cog, self.interaction(), member, seconds)
            for member, seconds in [(self.member, 30), (other, 1)]
        ))
        restarted = slowmode.Slowmode({123})
        await restarted.cog_load()
        for member in (self.member, other):
            self.assertFalse(await restarted.blocked(self.message(0, member)))
        self.assertFalse(await restarted.blocked(self.message(1, other)))
        early = self.message(29.999, channel=11)
        early.type = discord.MessageType.reply
        self.assertTrue(await restarted.blocked(early))
        early.delete.assert_awaited_once()
        self.assertFalse(await restarted.blocked(self.message(30)))
        self.assertFalse(await restarted.blocked(self.message(30, self.user(5))))
        foreign = self.message(31)
        foreign.guild = NS(id=456)
        self.assertFalse(await restarted.blocked(foreign))
        disabled = slowmode.Slowmode({456})
        await disabled.cog_load()
        self.assertFalse(await disabled.blocked(self.message(0)))
        self.assertFalse(await disabled.blocked(self.message(1)))

    async def test_changes_apply_from_last_accepted_message_and_removal_clears_timer(self):
        for seconds in (1, 21600):
            await self.cog.slowmode.callback(self.cog, self.interaction(), self.member, seconds)
            self.assertEqual(await self.cog.blocked(self.message(0)), seconds != 1)
        self.assertTrue(await self.cog.blocked(self.message(100)))
        await self.cog.unslowmode.callback(self.cog, self.interaction(), self.member)
        self.assertFalse(await self.cog.blocked(self.message(101)))
        restarted = slowmode.Slowmode({123})
        await restarted.cog_load()
        self.assertFalse(await restarted.blocked(self.message(102)))
        self.assertFalse(await restarted.blocked(self.message(103)))
        await self.cog.slowmode.callback(self.cog, self.interaction(), self.member, 21600)
        self.assertFalse(await self.cog.blocked(self.message(104)))

    async def test_early_messages_are_deleted_silently(self):
        await self.cog.set_limit(123, 3, 10)
        first = self.message(0)
        first.created_at = discord.utils.utcnow()
        await self.cog.blocked(first)
        early = self.message(1)
        early.created_at = first.created_at + timedelta(seconds=1)
        early.channel.send = AsyncMock()
        early.reply = AsyncMock()
        self.assertTrue(await self.cog.blocked(early))
        early.delete.assert_awaited_once()
        self.member.send.assert_not_awaited()
        early.channel.send.assert_not_awaited()
        early.reply.assert_not_awaited()

    async def test_owner_can_test_and_remove_only_their_own_temporary_limit(self):
        owner = self.user(self.guild.owner_id)
        owner.guild_permissions = discord.Permissions.all()
        request = self.interaction()
        request.user = owner
        await self.cog.slowmode.callback(self.cog, request, owner, 10)
        self.assertFalse(await self.cog.blocked(self.message(0, owner)))
        self.assertTrue(await self.cog.blocked(self.message(1, owner)))
        await self.cog.unslowmode.callback(self.cog, request, owner)
        self.assertFalse(await self.cog.blocked(self.message(2, owner)))
        self.assertFalse(self.cog.path.exists())

    async def test_moderator_cannot_self_remove_or_shorten_an_assigned_limit(self):
        member = self.user(self.mod.id)
        await self.cog.set_limit(123, member.id, 30)
        await self.cog.unslowmode.callback(self.cog, self.interaction(), member)
        await self.cog.slowmode.callback(self.cog, self.interaction(), member, 1)
        self.assertFalse(await self.cog.blocked(self.message(0, member)))
        self.assertTrue(await self.cog.blocked(self.message(2, member)))

    async def test_rejects_unauthorized_changes_and_invalid_limits(self):
        outsider = self.interaction()
        outsider.guild = NS(id=456)
        no_permission = self.interaction()
        no_permission.user = self.user(6)
        peer = self.user(7)
        peer.top_role = self.mod.top_role
        admin = self.user(8)
        admin.guild_permissions.administrator = True
        for request, member, seconds in (
            (outsider, self.member, 2), (no_permission, self.member, 2),
            (self.interaction(), peer, 2), (self.interaction(), admin, 2),
            (self.interaction(), self.user(self.guild.owner_id), 2),
            (self.interaction(), self.member, 0), (self.interaction(), self.member, 21601),
        ):
            await self.cog.slowmode.callback(self.cog, request, member, seconds)
            request.response.send_message.assert_awaited_once()
        self.assertFalse(self.cog.path.exists())
        await self.cog.set_limit(123, 3, 10)
        await self.cog.unslowmode.callback(self.cog, no_permission, self.member)
        self.assertFalse(await self.cog.blocked(self.message(0)))
        self.assertTrue(await self.cog.blocked(self.message(1)))

    async def test_failed_save_keeps_enforcement_and_denied_deletion_does_not_relay(self):
        await self.cog.set_limit(123, 3, 5)
        with (patch("cogs.storage.write_json", side_effect=PermissionError), self.assertLogs("slowmode")):
            await self.cog.unslowmode.callback(self.cog, self.interaction(), self.member)
        async with Bot() as bot:
            bot.process_commands = AsyncMock()
            bot.features = Mock()
            sent = asyncio.Event()
            bot.messages = NS(send=AsyncMock(side_effect=lambda *a, **kw: sent.set()))
            await bot.add_cog(self.cog, guild=discord.Object(id=123))
            await bot.add_cog(InstagramEmbed(bot))
            await bot.on_message(self.message(0))
            await asyncio.wait_for(sent.wait(), 1)
            blocked = self.message(1)
            blocked.delete.side_effect = discord.Forbidden(NS(status=403, reason="Forbidden"), "denied")
            with self.assertLogs("slowmode"):
                await bot.on_message(blocked)
            await asyncio.sleep(0)
            blocked.delete.assert_awaited_once()
            bot.messages.send.assert_awaited_once()
