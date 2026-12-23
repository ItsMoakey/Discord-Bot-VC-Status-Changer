import asyncio
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import discord

from cogs.features import FeatureStore
from cogs.music_controls import PlaybackPanels
from cogs.vc_status import StatusStore, VCStatus


class StorageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.vc_path = root / "vc_emojis.json"
        self.legacy_path = root / "join_sound_settings.json"
        self.enterContext(patch.dict(os.environ, {
            "FEATURE_SETTINGS_FILE": str(root / "settings" / "features.json"),
            "JOIN_SOUND_SETTINGS_FILE": str(self.legacy_path),
        }))
        self.enterContext(patch("cogs.vc_status.DATA_FILE", self.vc_path))

    async def status_cog(self):
        cog = VCStatus(NS(features=NS(enabled=lambda *_: True)))
        await cog.cog_load()
        cog.update_channel_status = AsyncMock(return_value=True)
        return cog

    async def test_manager_edits_and_deletes_legacy_emoji_only_in_their_guild(self):
        self.vc_path.write_text('{"7": "<:legacy:1>"}', encoding="utf-8")
        cog = await self.status_cog()
        member = NS(id=7, mention="<@7>", voice=None)
        guild = NS(id=1, get_member=lambda uid: member if uid == 7 else None)
        channel = NS(guild=guild, members=[member])
        other = NS(guild=NS(id=2), members=[member])
        interaction = NS(guild=guild, user=NS(id=8), permissions=NS(manage_channels=True),
                         response=NS(send_message=AsyncMock()))
        self.assertEqual(cog.pick_status_for(channel), "<:legacy:1>")
        await cog.vcadd.callback(cog, interaction, member, "<:local:2>")
        self.assertEqual(cog.pick_status_for(channel), "<:local:2>")
        self.assertEqual(cog.pick_status_for(other), "<:legacy:1>")
        await cog.vcdelete.callback(cog, interaction, member)

        cog = await self.status_cog()
        self.assertEqual(cog.pick_status_for(channel), "")
        self.assertEqual(cog.pick_status_for(other), "<:legacy:1>")
        await cog.vclist.callback(cog, interaction)
        self.assertNotIn(member.mention, interaction.response.send_message.await_args.args[0])
        await cog.store.set_emoji(1, 7, "<:legacy:1>")
        self.assertEqual(cog.pick_status_for(channel), "<:legacy:1>")

    async def test_concurrent_guild_edits_and_pause_survive_restart(self):
        cog = await self.status_cog()
        channel = Mock(spec=discord.VoiceChannel, id=11, members=[NS(id=7)])
        manager = NS(id=8, voice=NS(channel=channel))
        channel.guild = NS(id=1, get_member=lambda _: manager, voice_channels=[channel])
        interaction = NS(guild=channel.guild, user=manager, permissions=NS(manage_channels=True),
                         response=NS(send_message=AsyncMock()))
        await asyncio.gather(
            cog.store.set_emoji(1, 7, "<:first:1>"),
            cog.store.set_emoji(2, 7, "<:second:2>"),
            cog.vctoggle.callback(cog, interaction),
        )
        cog = await self.status_cog()
        self.assertEqual(cog.pick_status_for(channel), "<:first:1>")
        self.assertEqual(cog.store.emojis(2)["7"], "<:second:2>")
        self.assertFalse(cog.store.paused(2, channel.id))
        await cog.refresh_channel(channel)
        await cog.on_feature_toggle(channel.guild, "vc_status", False)
        cog.update_channel_status.assert_not_awaited()
        await cog.vctoggle.callback(cog, interaction)
        cog = await self.status_cog()
        await cog.refresh_channel(channel)
        cog.update_channel_status.assert_awaited_once_with(channel, "<:first:1>")

    async def test_stage_channels_are_never_updated_on_moves_or_feature_changes(self):
        cog = await self.status_cog()
        stage = Mock(spec=discord.StageChannel, id=10, members=[])
        voice = Mock(spec=discord.VoiceChannel, id=11, members=[])
        guild = NS(id=1, voice_channels=[voice], stage_channels=[stage])
        stage.guild = voice.guild = guild
        await cog.on_voice_state_update(NS(guild=guild), NS(channel=voice), NS(channel=stage))
        cog.update_channel_status.assert_awaited_once_with(voice, "")
        cog.update_channel_status.reset_mock()
        await cog.on_feature_toggle(guild, "vc_status", False)
        cog.update_channel_status.assert_awaited_once_with(voice, "")

    async def test_failed_replacement_keeps_old_snapshots_and_legacy_file(self):
        legacy = '{"7": "<:legacy:1>"}'
        self.vc_path.write_text(legacy, encoding="utf-8")
        status = await StatusStore.load(self.vc_path)
        features = await FeatureStore.load()
        with patch("cogs.storage.os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                await status.set_emoji(1, 7, None)
            with self.assertRaises(PermissionError):
                await status.toggle_pause(1, 11)
            with self.assertRaises(PermissionError):
                await features.set_enabled(1, "music", False)
        self.assertFalse(status.paused(1, 11))
        self.assertEqual(status.emojis(1)["7"], "<:legacy:1>")
        self.assertEqual(self.vc_path.read_text(encoding="utf-8"), legacy)
        self.assertTrue(features.enabled(1, "music"))
        self.assertTrue((await FeatureStore.load()).enabled(1, "music"))
        self.assertEqual(list(self.vc_path.parent.rglob("*.tmp")), [])

    async def test_feature_toggles_serialize_with_other_guilds_after_migration(self):
        self.legacy_path.write_text('{"1": false}', encoding="utf-8")
        features = await FeatureStore.load()
        self.assertFalse(features.enabled(1, "join_sound"))
        self.legacy_path.write_text('{"1": true}', encoding="utf-8")
        await asyncio.gather(
            features.set_enabled(1, "join_sound", None),
            features.set_enabled(2, "music", False),
            features.set_enabled(1, "join_sound", None),
        )
        restarted = await FeatureStore.load()
        self.assertFalse(restarted.enabled(1, "join_sound"))
        self.assertTrue(restarted.enabled(2, "join_sound"))
        self.assertFalse(restarted.enabled(2, "music"))

    async def test_panel_references_survive_parallel_updates_and_server_removal(self):
        panels = PlaybackPanels(None)
        panels.panel_file = self.vc_path.parent / "panels.json"
        await asyncio.gather(*(panels.remember_panel(i, NS(id=i * 100, channel=NS(id=i * 10))) for i in (1, 2)))
        restarted = PlaybackPanels(None)
        restarted.panel_file = panels.panel_file
        await restarted.load()
        self.assertEqual(restarted.panel_refs["1"]["message_id"], 100)
        await restarted.remember_panel(1, None)
        await panels.load()
        self.assertEqual(panels.panel_refs, {"2": {"message_id": 200, "channel_id": 20}})

    async def test_cancellation_cannot_release_lock_during_file_replacement(self):
        features = await FeatureStore.load()
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        replace = os.replace

        def blocked_replace(source, target):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(3):
                raise TimeoutError("File replacement wasn't released")
            replace(source, target)

        with patch("cogs.storage.os.replace", blocked_replace):
            first = asyncio.create_task(features.set_enabled(1, "music", False))
            try:
                await asyncio.wait_for(started.wait(), 2)
                first.cancel()
                await asyncio.sleep(0)
                first.cancel()
                second = asyncio.create_task(features.set_enabled(2, "music", False))
                await asyncio.sleep(0)
                self.assertFalse(first.done())
                self.assertTrue(features.enabled(1, "music"))
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await first
            await second
        restarted = await FeatureStore.load()
        for guild_id in (1, 2):
            self.assertFalse(features.enabled(guild_id, "music"))
            self.assertFalse(restarted.enabled(guild_id, "music"))
