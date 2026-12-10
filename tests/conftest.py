import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class FakeVoiceClient:
    """Fake discord.VoiceClient mô phỏng play/pause/resume/stop và after() callback."""

    def __init__(self, channel=None):
        self.channel = channel
        self._connected = True
        self._playing = False
        self._paused = False
        self.source = None
        self._after = None
        self.played_sources = []
        self.stop_calls = 0
        self.disconnect_calls = 0

    def is_connected(self):
        return self._connected

    def is_playing(self):
        return self._playing and not self._paused

    def is_paused(self):
        return self._paused

    def play(self, source, after=None):
        self.source = source
        self._after = after
        self._playing = True
        self._paused = False
        self.played_sources.append(source)

    def pause(self):
        if self._playing:
            self._paused = True

    def resume(self):
        if self._paused:
            self._paused = False

    def stop(self):
        self.stop_calls += 1
        was_active = self._playing or self._paused
        self._playing = False
        self._paused = False
        cb = self._after
        self._after = None
        if was_active and cb:
            cb(None)

    def finish_natural(self, err=None):
        """Simulate a song reaching its natural end (or erroring out)."""
        self._playing = False
        self._paused = False
        cb = self._after
        self._after = None
        if cb:
            cb(err)

    async def move_to(self, channel):
        self.channel = channel

    async def disconnect(self, force=False):
        self.disconnect_calls += 1
        self._connected = False
        self._playing = False
        self._paused = False


def make_fake_member(user_id: int, name: str = "User", voice_channel=None, bot: bool = False, admin: bool = False):
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.display_name = name
    member.mention = f"<@{user_id}>"
    member.bot = bot
    member.__str__ = lambda self=member: name
    if voice_channel is not None:
        vs = MagicMock()
        vs.channel = voice_channel
        member.voice = vs
    else:
        member.voice = None
    perms = MagicMock()
    perms.view_channel = True
    perms.connect = True
    perms.speak = True
    perms.move_members = admin
    perms.manage_channels = admin
    perms.administrator = admin
    member._perms = perms
    return member


def make_fake_channel(channel_id: int, name: str = "music-chat"):
    ch = MagicMock(spec=discord.TextChannel)
    ch.id = channel_id
    ch.name = name
    ch.sent_messages = []

    async def _send(*args, **kwargs):
        msg = MagicMock(spec=discord.Message)
        msg.id = len(ch.sent_messages) + 1
        msg.embeds = [kwargs.get("embed")] if kwargs.get("embed") else []
        msg.view = kwargs.get("view")
        msg.edit = AsyncMock()
        ch.sent_messages.append(msg)
        return msg

    ch.send = AsyncMock(side_effect=_send)
    return ch


def make_fake_voice_channel(vc_id: int, name: str = "Music VC", members=None, user_limit: int = 0):
    vch = MagicMock(spec=discord.VoiceChannel)
    vch.id = vc_id
    vch.name = name
    vch.members = list(members or [])
    vch.user_limit = user_limit

    def _perms_for(m):
        if hasattr(m, "_perms"):
            return m._perms
        p = MagicMock()
        p.view_channel = True
        p.connect = True
        p.speak = True
        p.move_members = True
        p.manage_channels = False
        p.administrator = False
        return p

    vch.permissions_for = MagicMock(side_effect=_perms_for)
    return vch


def make_fake_guild(guild_id: int, name: str = "Guild"):
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.name = name
    guild.me = make_fake_member(999999, "MusicBot", bot=True, admin=True)
    guild.voice_client = None
    return guild
