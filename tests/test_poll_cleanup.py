import sys
from datetime import datetime
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import discord
from discord.ext import commands

# Import the cog without creating a MongoDB client or starting the deadline loop.
config = SimpleNamespace(is_admin=lambda: commands.check(lambda ctx: True))
with patch.dict(sys.modules, {"config": config}):
    from cogs.poll_cog import PollCog


class PollCleanupTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.polls = AsyncMock()
        config.db = {"polls": self.polls}
        self.cog = PollCog.__new__(PollCog)
        self.cog.bot = Mock()
        self.cog.bot.fetch_channel = AsyncMock()
        self.polls.find_one.return_value = {
            "guild_id": 1,
            "channel_id": 2,
            "message_id": 3,
            "anonymous": False,
        }

    async def test_deletions_are_scoped_to_the_guild_and_channel(self):
        for event in ("CHANNEL_DELETE", "THREAD_DELETE"):
            with self.subTest(event=event):
                self.polls.reset_mock()
                await self.cog.on_socket_response(
                    {"t": event, "d": {"guild_id": "1", "id": "2"}}
                )
                self.polls.delete_many.assert_awaited_once_with(
                    {"guild_id": 1, "channel_id": 2}
                )

    async def test_unrelated_events_do_not_remove_polls(self):
        await self.cog.on_socket_response({"t": "CHANNEL_DELETE", "d": {"id": "2"}})
        await self.cog.on_socket_response(
            {"t": "THREAD_UPDATE", "d": {"guild_id": "1", "id": "2"}}
        )
        await self.cog.on_socket_response({"op": 11, "d": None})
        self.polls.delete_many.assert_not_awaited()

    async def _check_second_poll_closes(self, first_poll, failure=None):
        self.polls.find = MagicMock()
        self.polls.find.return_value.__aiter__.return_value = [
            {"message_id": 9, "deadline": datetime(2020, 1, 1)},
            {"message_id": 3, "deadline": datetime(2020, 1, 1)},
        ]
        self.polls.find_one.side_effect = [first_poll, self.polls.find_one.return_value]
        channel = AsyncMock()
        self.cog.bot.get_channel.side_effect = [None, channel] if failure else [channel]
        self.cog.bot.fetch_channel.side_effect = failure
        channel.fetch_message.return_value.embeds = [discord.Embed(title="Test poll")]
        await self.cog.deadline_check()
        channel.fetch_message.assert_awaited_once_with(3)
        self.polls.delete_one.assert_awaited_once_with({"message_id": 3})

    async def test_deadline_check_continues_after_a_poll_disappears(self):
        await self._check_second_poll_closes(None)

    async def test_unavailable_channel_does_not_block_other_deadlines(self):
        first_poll = {"guild_id": 1, "channel_id": 8, "message_id": 9}
        for failure in (
            discord.Forbidden(Mock(status=403), "Missing Access"),
            discord.HTTPException(Mock(status=503), "Unavailable"),
            discord.InvalidData("Unknown channel type"),
        ):
            with self.subTest(error=type(failure).__name__):
                self.polls.reset_mock()
                with self.assertLogs(level="WARNING") as logs:
                    await self._check_second_poll_closes(first_poll, failure)
                self.assertIn("poll 9", logs.output[0])

    async def test_deleted_channel_on_cache_miss(self):
        self.cog.bot.get_channel.return_value = None
        self.cog.bot.fetch_channel.side_effect = discord.NotFound(
            Mock(status=404), "Unknown Channel"
        )
        await self.cog.do_close(3, "DEADLINE PASSED")
        self.polls.delete_one.assert_awaited_once_with({"message_id": 3})

    async def test_permission_error_does_not_remove_the_poll(self):
        self.cog.bot.get_channel.return_value = None
        self.cog.bot.fetch_channel.side_effect = discord.Forbidden(
            Mock(status=403), "Missing Access"
        )
        with self.assertRaises(discord.Forbidden):
            await self.cog.do_close(3, "MANUALLY CLOSED")
        self.polls.delete_one.assert_not_awaited()

    async def test_uncached_channel_can_still_be_used(self):
        self.cog.bot.get_channel.return_value = None
        channel = self.cog.bot.fetch_channel.return_value
        message = channel.fetch_message.return_value
        message.embeds = [discord.Embed(title="Test poll")]
        await self.cog.do_close(3, "DEADLINE PASSED")
        self.cog.bot.fetch_channel.assert_awaited_once_with(2)
        message.edit.assert_awaited_once()
        message.reply.assert_awaited_once()
        self.polls.delete_one.assert_awaited_once_with({"message_id": 3})
