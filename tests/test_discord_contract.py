"""discord.py's voice behaviour that the bot and its test fakes rely on, checked on the real thing.

failures.py builds the known voice failures from FakeVoice's building blocks. Each test here runs
the same steps on discord.py's real VoiceClient and AudioPlayer (with the network stubbed out:
packets are collected, and "connected" is a switch) and on FakeVoice, and checks both behave the
same. A discord.py upgrade that changes one of these behaviours fails here, which means the fake,
and maybe the bot, need changing too.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from conftest import run
from fakes import GUILD_ID, VOICE_CHANNEL_ID, FakeVoice
from pymusicbot.audio import player as player_module

OPUS_FRAME = b"\xf8\xff\xfe"  # 20 ms of Opus silence
WAIT_SECONDS = 1.0  # discord.py's wait for a reconnect (its voice timeout), shortened


class Song(discord.AudioSource):
    """Already-encoded audio that plays until `end()`, recording its cleanup."""

    def __init__(self):
        self.ended = False
        self.cleaned_up = False

    def is_opus(self) -> bool:
        return True

    def read(self) -> bytes:
        return b"" if self.ended else OPUS_FRAME

    def end(self) -> None:
        self.ended = True

    def cleanup(self) -> None:
        self.cleaned_up = True


class StubConnection:
    """Stands in for discord.py's VoiceConnectionState: a switch for "connected", and the
    voice websocket's speaking calls swallowed."""

    def __init__(self):
        self.connected = threading.Event()
        self.connected.set()
        self.timeout = WAIT_SECONDS
        self.ws = SimpleNamespace(speak=AsyncMock())

    def is_connected(self) -> bool:
        return self.connected.is_set()

    def wait(self, timeout: float | None) -> None:
        self.connected.wait(timeout)


class RealVoice:
    """discord.py's VoiceClient and AudioPlayer, playing on their own thread."""

    def __init__(self):
        client = Mock(loop=asyncio.get_running_loop())
        channel = Mock(id=VOICE_CHANNEL_ID, **{"_get_voice_client_key.return_value": (GUILD_ID, "guild_id")})
        self.voice = discord.VoiceClient(client, channel)
        self.connection = StubConnection()
        self.voice._connection = self.connection
        self.voice.send_audio_packet = self._send
        self.packets = 0
        self.send_error: Exception | None = None

    def _send(self, data: bytes, *, encode: bool = True) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.packets += 1

    def drop(self) -> None:
        self.connection.connected.clear()

    def restore(self) -> None:
        self.connection.connected.set()

    async def outlast_the_wait(self) -> None:
        await asyncio.sleep(WAIT_SECONDS * 1.5)

    def crash(self, error: Exception) -> None:
        self.send_error = error

    async def sending(self) -> bool:
        before = self.packets
        await asyncio.sleep(0.1)
        return self.packets > before

    async def settle(self) -> None:
        await asyncio.sleep(0.2)  # the thread sends a frame every 20 ms

    def close(self) -> None:
        self.restore()
        self.voice.stop()


class Fake:
    """FakeVoice, with each step done by the building block that stands for it."""

    def __init__(self):
        guild = Mock()
        self.voice = FakeVoice(Mock(id=VOICE_CHANNEL_ID), guild)
        guild.voice_client = self.voice

    def drop(self) -> None:
        self.voice.reconnecting = True

    def restore(self) -> None:
        self.voice.reconnecting = False

    async def outlast_the_wait(self) -> None:
        self.voice.abandon()

    def crash(self, error: Exception) -> None:
        self.voice.crash(error)

    async def sending(self) -> bool:
        return self.voice.sending()

    async def settle(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.fixture(params=["discord.py", "FakeVoice"])
def kind(request):
    return request.param


def scenario_with(kind, steps):
    """Run `steps(voice, song, ends)` on a fresh voice connection already playing `song`."""

    async def scenario():
        voice = RealVoice() if kind == "discord.py" else Fake()
        song, ends = Song(), []
        voice.voice.play(song, after=ends.append)
        try:
            await voice.settle()
            await steps(voice, song, ends)
        finally:
            voice.close()

    run(scenario())


async def song_ends(voice, song) -> None:
    """The song's audio runs out."""
    if isinstance(voice, Fake):
        voice.voice.finish()
    else:
        song.end()
    await voice.settle()


# The audio thread


def test_a_reconnect_that_outlasts_the_wait_leaves_a_dead_player_attached(kind):
    """DJ Ai, 2026-12-09: the thread gave up, called `after`, and play() then refused for good."""

    async def steps(voice, song, ends):
        voice.drop()
        await voice.outlast_the_wait()
        voice.restore()
        await voice.settle()
        assert ends == [None] and song.cleaned_up
        assert voice.voice.is_playing()  # still, though nothing is playing
        assert not await voice.sending()
        with pytest.raises(discord.ClientException, match="Already playing audio"):
            voice.voice.play(Song(), after=ends.append)
        voice.voice.stop()  # what the bot does about it
        await voice.settle()
        assert not voice.voice.is_playing() and ends == [None]  # `after` isn't called again
        voice.voice.play(Song(), after=ends.append)
        await voice.settle()
        assert await voice.sending()

    scenario_with(kind, steps)


def test_a_reconnect_within_the_wait_carries_on_with_the_song(kind):
    async def steps(voice, song, ends):
        voice.drop()
        await voice.settle()
        assert not await voice.sending()
        voice.restore()
        await voice.settle()
        assert await voice.sending()
        assert ends == [] and voice.voice.is_playing() and not song.cleaned_up

    scenario_with(kind, steps)


def test_a_song_that_plays_to_its_end(kind):
    async def steps(voice, song, ends):
        await song_ends(voice, song)
        assert ends == [None] and song.cleaned_up
        assert not voice.voice.is_playing()
        voice.voice.play(Song(), after=ends.append)  # nothing left to refuse

    scenario_with(kind, steps)


def test_an_error_in_the_audio_thread_ends_the_song_with_that_error(kind):
    """How a song is killed mid-reconnect (DJ_Nina, 2026-10-06): sending on a closed socket."""

    async def steps(voice, song, ends):
        error = OSError("Bad file descriptor")
        voice.crash(error)
        await voice.settle()
        assert ends == [error] and song.cleaned_up
        assert not voice.voice.is_playing()

    scenario_with(kind, steps)


def test_stopping_ends_the_song_once(kind):
    async def steps(voice, song, ends):
        voice.voice.stop()
        await voice.settle()
        assert ends == [None] and song.cleaned_up
        assert not voice.voice.is_playing()

    scenario_with(kind, steps)


def test_paused_isnt_playing(kind):
    """So play() doesn't refuse while paused, which is why the bot also stops a paused leftover."""

    async def steps(voice, song, ends):
        voice.voice.pause()
        await voice.settle()
        assert voice.voice.is_paused() and not voice.voice.is_playing()
        assert not await voice.sending()
        voice.voice.resume()
        await voice.settle()
        assert voice.voice.is_playing() and await voice.sending()

    scenario_with(kind, steps)


# The connection


def test_a_new_discord_session_drops_voice_clients_without_cleaning_them_up():
    """What FakeVoice.forget() stands for (both bots, 2026-10-09). A new session's READY clears
    the client's state, voice clients included, without disconnecting them."""
    state = discord.state.ConnectionState.__new__(discord.state.ConnectionState)
    state.max_messages = None
    voice = Mock()
    state._voice_clients = {GUILD_ID: voice}
    state.clear(views=False)
    assert state._get_voice_client(GUILD_ID) is None
    voice.disconnect.assert_not_called()
    voice.cleanup.assert_not_called()


class ClosedVoiceSocket:
    """The voice websocket: dropped with 1006, and once closed by discord.py, with 1000."""

    def __init__(self):
        self.close_code = 1006
        self.seq_ack = -1
        self.secret_key = None

    async def poll_event(self):
        raise discord.ConnectionClosed(self, shard_id=None, code=self.close_code)

    async def close(self):
        self.close_code = 1000


def real_voice_client(monkeypatch):
    """A PlayerVoiceClient on discord.py's real connection code, with the gateway faked."""
    client = Mock(loop=asyncio.get_running_loop())
    channel = Mock(id=VOICE_CHANNEL_ID, **{"_get_voice_client_key.return_value": (GUILD_ID, "guild_id")})
    voice = player_module.PlayerVoiceClient(client, channel)
    voice._connection.timeout = 0.01
    voice._connection.ws = ClosedVoiceSocket()

    async def change_voice_state(*, channel, **kwargs):
        if channel is None:  # Discord confirms a moment after the bot asks to leave
            asyncio.get_running_loop().call_later(
                0.001, lambda: asyncio.ensure_future(voice.on_voice_state_update({"channel_id": None}))
            )

    channel.guild.change_voice_state = change_voice_state
    monkeypatch.setattr("discord.voice_state.ExponentialBackoff", lambda: SimpleNamespace(delay=lambda: 0))
    return voice


def test_discord_py_cleaning_up_after_a_failed_reconnect_isnt_being_removed(monkeypatch):
    """What a FakeVoice disconnect() without kick() stands for (DJ_Nina, 2026-10-30)."""

    async def scenario():
        voice = real_voice_client(monkeypatch)
        await asyncio.wait_for(voice._connection._poll_voice_ws(True), timeout=5)
        await asyncio.sleep(0.01)
        assert voice.cleaned_up and not voice.removed

    run(scenario())


def test_discord_py_reporting_an_unexpected_leave_is_being_removed(monkeypatch):
    """What FakeVoice.kick() stands for."""

    async def scenario():
        voice = real_voice_client(monkeypatch)
        await voice.on_voice_state_update({"channel_id": None})
        await asyncio.sleep(0.01)
        assert voice.cleaned_up and voice.removed

    run(scenario())
