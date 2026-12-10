"""Stand-ins for Discord objects, so commands can run against the real bot without a network.

Members, channels and servers are Mocks with a discord.py spec, so the bot's isinstance checks
accept them. The voice connection is a real VoiceClient subclass that records what it's asked to
play. Commands are run through `invoke`, which applies their checks and error handling like the
real command tree does.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Awaitable, Callable
from unittest.mock import AsyncMock, Mock

import discord
from discord import app_commands

from pymusicbot.bot import EXTENSIONS, MusicBot
from pymusicbot.config import load_config
from pymusicbot.settings import SettingsStore

BOT_ID = 1000
OWNER_ID = 1
GUILD_ID = 500
TEXT_CHANNEL_ID = 600
OTHER_TEXT_CHANNEL_ID = 601
VOICE_CHANNEL_ID = 700
OTHER_VOICE_CHANNEL_ID = 701
AFK_CHANNEL_ID = 702
DJ_ROLE_ID = 800


class FakeVoice(discord.VoiceClient):
    """A voice connection that records playback instead of sending audio.

    These are the building blocks, each matching what discord.py's VoiceClient does (checked
    against the real one in test_discord_contract.py): while `reconnecting` it stays the server's
    voice client but isn't connected, `disconnect()` cleans it up (a reconnect that fails works
    the same way), `kick()` is being disconnected by someone, `forget()` is what a replaced
    Discord session does (dropped without being cleaned up), `finish()` is a song playing to its
    end, `crash()` is the audio thread dying of an error, and `abandon()` is the audio thread
    giving up on a reconnect, and `hang()` is audio that stops coming. The incidents built
    from them are in failures.py.
    """

    _source = None

    def __init__(self, channel: Mock, guild: Mock):
        self.channel = channel
        self.fake_guild = guild
        self.after = None
        self.paused = False
        self.dead = False  # the audio thread is gone, but the player is still attached
        self.disconnected = False
        self.reconnecting = False
        self.cleaned_up = False
        self.removed = False

    @property
    def source(self):
        """Like VoiceClient.source; the player swaps it when seeking."""
        return self._source

    @source.setter
    def source(self, audio) -> None:
        self._source = audio
        if isinstance(audio, FakeAudio):
            audio.voice = self

    def sending(self) -> bool:
        """Audio is going out: connected, and a live player that isn't paused."""
        return self.is_connected() and self.is_playing() and not self.dead

    def is_connected(self) -> bool:
        return not self.disconnected and not self.reconnecting

    def is_playing(self) -> bool:
        return self.after is not None and not self.paused  # like discord.py, paused isn't playing

    def is_paused(self) -> bool:
        return self.after is not None and self.paused

    def pause(self) -> None:
        self.paused = True

    def resume(self) -> None:
        self.paused = False

    def play(self, source, *, after=None, **kwargs) -> None:
        if self.is_playing():
            raise discord.ClientException("Already playing audio.")
        self.source, self.after, self.paused, self.dead = source, after, False, False
        track = getattr(source, "track", None)
        if track is not None and track.duration and source.position >= track.duration:
            # Like FFmpeg starting past the end: nothing to play, so the song ends right away.
            asyncio.get_running_loop().call_soon(self._ran_out, source)

    def _ran_out(self, source) -> None:
        if self.source is source and self.after is not None and not self.paused:
            self.finish()

    def abandon(self) -> None:
        """What discord.py does when a reconnect outlasts its audio thread's wait: the thread
        exits, calls `after` and cleans up its audio, but the player stays attached and still
        counts as playing."""
        if self.after is None or self.dead:
            return  # no audio thread to give up
        self.dead = True
        self._end_thread(self.after, None)

    def hang(self) -> None:
        """The audio stops coming (say, FFmpeg stuck on a stream) without the song ending."""
        if self.source is not None:
            self.source.stuck = True

    def stop(self) -> None:
        """Stop the song: its audio thread ends and calls `after`, unless it already had."""
        after, dead = self.after, self.dead
        self.after, self.dead, self.paused = None, False, False
        if after and not dead:
            self._end_thread(after, None)

    def finish(self, error: Exception | None = None) -> None:
        """End the current song, as if it played to the end: its audio ran out."""
        self.crash(error)

    def crash(self, error: Exception | None) -> None:
        """The audio thread dies of an error mid-song, such as sending on a socket that a
        reconnect closed. It calls `after` with the error."""
        after, dead = self.after, self.dead
        self.after, self.dead, self.paused = None, False, False
        if after and not dead:
            self._end_thread(after, error)

    def _end_thread(self, after, error: Exception | None) -> None:
        """What discord.py's audio thread does as it exits: call `after`, then clean up the audio."""
        if after:
            after(error)
        if self.source is not None and hasattr(self.source, "cleanup"):
            self.source.cleanup()

    async def disconnect(self, *, force: bool = False) -> None:
        self.disconnected = True
        self.cleaned_up = True
        if self.fake_guild.voice_client is self:
            self.fake_guild.voice_client = None
        self.stop()

    async def kick(self) -> None:
        self.removed = True
        await self.disconnect()

    def forget(self) -> None:
        """Discord replaced the bot's session: discord.py drops the connection without cleanup."""
        self.reconnecting = True
        self.fake_guild.voice_client = None

    async def move_to(self, channel, **kwargs) -> None:
        self.channel = channel


def role(role_id: int) -> Mock:
    r = Mock(spec=discord.Role)
    r.id, r.mention = role_id, f"<@&{role_id}>"
    return r


def member(
    member_id: int,
    *,
    voice: Mock | None = None,
    manage_guild: bool = False,
    roles: tuple[int, ...] = (),
    deafened: bool = False,
    is_bot: bool = False,
) -> Mock:
    m = Mock(spec=discord.Member)
    m.id, m.bot, m.mention = member_id, is_bot, f"<@{member_id}>"
    m.name = m.display_name = f"user{member_id}"
    m.display_avatar = SimpleNamespace(url=f"https://cdn.example/{member_id}.png")
    m.guild_permissions = SimpleNamespace(manage_guild=manage_guild)
    m.roles = [role(r) for r in roles]
    m.voice = SimpleNamespace(channel=voice, deaf=False, self_deaf=deafened) if voice is not None else None
    return m


def voice_channel(channel_id: int, guild: Mock, *, can_connect: bool = True) -> Mock:
    c = Mock(spec=discord.VoiceChannel)
    c.id, c.mention, c.guild, c.members = channel_id, f"<#{channel_id}>", guild, []
    c.name = f"voice{channel_id}"
    c.permissions_for = Mock(return_value=SimpleNamespace(connect=can_connect, speak=can_connect))

    async def connect(**kwargs):
        guild.voice_client = FakeVoice(c, guild)
        return guild.voice_client

    c.connect = AsyncMock(side_effect=connect)
    return c


def text_channel(channel_id: int) -> Mock:
    c = Mock(spec=discord.TextChannel)
    c.id, c.mention = channel_id, f"<#{channel_id}>"
    return c


class World:
    """One server with a bot, a text channel, two voice channels and an AFK channel."""

    def __init__(self, bot: MusicBot):
        self.bot = bot
        guild = self.guild = Mock(spec=discord.Guild)
        guild.id, guild.name, guild.voice_client = GUILD_ID, "Test Server", None
        guild.me = member(BOT_ID, is_bot=True)
        guild.me.color = discord.Color.default()
        self.voice = voice_channel(VOICE_CHANNEL_ID, guild)
        self.other_voice = voice_channel(OTHER_VOICE_CHANNEL_ID, guild)
        self.afk = voice_channel(AFK_CHANNEL_ID, guild)
        guild.afk_channel = self.afk
        self.channels = {c.id: c for c in (self.voice, self.other_voice, self.afk)}
        self.channels[TEXT_CHANNEL_ID] = text_channel(TEXT_CHANNEL_ID)
        self.channels[OTHER_TEXT_CHANNEL_ID] = text_channel(OTHER_TEXT_CHANNEL_ID)
        guild.get_channel = lambda channel_id: self.channels.get(channel_id)
        guild.get_role = lambda role_id: role(role_id) if role_id else None
        bot.get_guild = lambda guild_id: guild if guild_id == GUILD_ID else None
        bot.get_channel = lambda channel_id: self.channels.get(channel_id)
        bot.change_presence = AsyncMock()

    @property
    def voice_client(self) -> FakeVoice | None:
        return self.guild.voice_client

    def user(self, member_id: int = 2, *, in_voice: str | None = "voice", **kwargs) -> Mock:
        channel = {"voice": self.voice, "other": self.other_voice, "afk": self.afk, None: None}[in_voice]
        m = member(member_id, voice=channel, **kwargs)
        m.guild = self.guild
        if channel is not None:
            channel.members.append(m)
        return m

    def interaction(self, user: Mock, *, channel_id: int = TEXT_CHANNEL_ID, **namespace) -> FakeInteraction:
        return FakeInteraction(self.bot, user, self.guild, channel_id, namespace)

    async def invoke(self, path: str, user: Mock, *, channel_id: int = TEXT_CHANNEL_ID, **options) -> FakeInteraction:
        interaction = self.interaction(user, channel_id=channel_id, **options)
        await invoke(self.bot, path, interaction, **options)
        return interaction


class FakeMessage:
    def __init__(self, record: dict):
        self.record = record
        self.guild = SimpleNamespace(id=GUILD_ID)
        self.edits: list[dict] = []

    async def edit(self, **kwargs) -> None:
        self.edits.append(kwargs)


class FakeResponse:
    def __init__(self, interaction: FakeInteraction):
        self.interaction = interaction
        self.done = False
        self.deferred = False

    def is_done(self) -> bool:
        return self.done

    async def send_message(self, content=None, **kwargs) -> None:
        assert not self.done, "responded twice"
        self.done = True
        self.interaction.sent.append({"content": content, **kwargs})

    async def defer(self, **kwargs) -> None:
        assert not self.done, "responded twice"
        self.done = self.deferred = True

    async def edit_message(self, **kwargs) -> None:
        self.done = True
        self.interaction.sent.append({"edit": True, **kwargs})


class FakeFollowup:
    def __init__(self, interaction: FakeInteraction):
        self.interaction = interaction

    async def send(self, content=None, **kwargs) -> FakeMessage:
        record = {"content": content, **kwargs}
        self.interaction.sent.append(record)
        return FakeMessage(record)


class FakeInteraction:
    def __init__(self, bot: MusicBot, user: Mock, guild: Mock, channel_id: int, namespace: dict):
        self.client = bot
        self.user = user
        self.guild = guild
        self.guild_id = guild.id
        self.channel_id = channel_id
        self.namespace = SimpleNamespace(**{k: str(v) if not isinstance(v, str) else v for k, v in namespace.items()})
        self.command = None
        self.type = discord.InteractionType.application_command
        self.data = {}
        self.sent: list[dict] = []
        self.response = FakeResponse(self)
        self.followup = FakeFollowup(self)

    async def original_response(self) -> FakeMessage:
        return FakeMessage(self.sent[0] if self.sent else {})

    async def edit_original_response(self, **kwargs) -> None:
        self.sent.append({"edit": True, **kwargs})

    @property
    def texts(self) -> list[str]:
        """Every message content sent or edited, in order."""
        return [r["content"] for r in self.sent if r.get("content")]

    @property
    def last(self) -> str:
        return self.texts[-1] if self.texts else ""

    @property
    def ephemeral(self) -> bool:
        return bool(self.sent and self.sent[-1].get("ephemeral"))


def find_command(bot: MusicBot, path: str) -> app_commands.Command:
    name, _, sub = path.partition(" ")
    command = bot.tree.get_command(name)
    return command.get_command(sub) if sub else command


async def invoke(bot: MusicBot, path: str, interaction: FakeInteraction, **options) -> None:
    """Run a slash command: its checks, then its callback, with the bot's error handling."""
    command = find_command(bot, path)
    interaction.command = command
    if not await bot.tree.interaction_check(interaction):
        return
    try:
        if not await command._check_can_run(interaction):
            raise app_commands.CheckFailure()
        await command.callback(command.binding, interaction, **options)
    except app_commands.AppCommandError as error:
        await bot.on_app_command_error(interaction, error)


async def make_bot(tmp_path: Path, config_toml: str = "") -> MusicBot:
    """The real bot with every command group loaded, reading config and data from tmp_path."""
    music = tmp_path / "music"
    music.mkdir(exist_ok=True)
    if "[files]" not in config_toml:
        config_toml += f'\n[files]\nmusic_folders = ["{music.as_posix()}"]\n'
    (tmp_path / "config.toml").write_text(config_toml, encoding="utf-8")
    env = {
        "DISCORD_TOKEN": "token",
        "PYMUSICBOT_CONFIG": str(tmp_path / "config.toml"),
        "PYMUSICBOT_DATA": str(tmp_path / "data"),
    }
    if "owner_id" not in config_toml:  # OWNER_ID would replace the owners a test configures
        env["OWNER_ID"] = str(OWNER_ID)
    config = load_config(env)
    bot = MusicBot(config, SettingsStore.load(config.data_dir))
    bot._connection.user = SimpleNamespace(id=BOT_ID, name="PyMusicBot")
    for extension in EXTENSIONS:
        await bot.load_extension(extension)
    return bot


class FakeAudio(SimpleNamespace):
    """Audio that moves while it's being sent: each look at `frames` sees more, unless a test
    set `stuck` or the voice connection playing it isn't sending (reconnecting, paused, dead)."""

    stuck = False
    cleaned_up = False
    voice: FakeVoice | None = None  # set when a FakeVoice plays it
    _frames = 0

    @property
    def frames(self) -> int:
        voice = self.voice
        if not self.stuck and (voice is None or (voice.source is self and voice.sending())):
            self._frames += 1
        return self._frames

    def cleanup(self) -> None:
        self.cleaned_up = True


def fake_audio(player, track, position):
    """Replaces GuildPlayer._make_audio: no FFmpeg, just what the player needs. Every audio made
    is kept in `bot.made_audio`, to check none is left behind uncleaned."""
    audio = FakeAudio(position=position, volume=player.volume / 100, track=track)
    player.bot.__dict__.setdefault("made_audio", []).append(audio)
    return audio


async def settle() -> None:
    """Let callbacks scheduled from the fake voice connection run."""
    for _ in range(10):
        await asyncio.sleep(0)


async def wait_until(condition, timeout: float = 5.0) -> None:
    """Wait for background work (e.g. autoplay loading, which runs ffprobe) to reach a state."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() > deadline:
            raise AssertionError("timed out waiting for the condition")
        await asyncio.sleep(0.01)


class FakeClock:
    """Virtual time for the bot's waiting, so minutes pass in an instant.

    The `clock` fixture gives the player and health modules this clock in place of `time` and
    `asyncio.sleep`, in those modules only: asyncio's own clock keeps running, so real timeouts
    still work. Sleeps there wait until `advance()` moves time past them. `every()` adds work
    that the bot runs on a timer, such as check_voice every 30 seconds, and `watch()` adds a
    callback that sees the state after each step.
    """

    def __init__(self, start: float = 1000.0):
        self.now = start
        self._sleepers: list[tuple[float, int, asyncio.Future]] = []
        self._order = itertools.count()
        self._timers: list[list] = []  # [next run, interval, job]
        self._watchers: list[Callable[[float], None]] = []
        self.tasks: list[asyncio.Task] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float, result=None):
        future = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (self.now + max(seconds, 0), next(self._order), future))
        await future
        return result

    def every(self, seconds: float, job: Callable[[], Awaitable[None]], *, first: float | None = None) -> None:
        self._timers.append([self.now + (seconds if first is None else first), seconds, job])

    def call_later(self, seconds: float, callback: Callable[[], None]) -> None:
        async def later():
            await self.sleep(seconds)
            callback()

        self.tasks.append(asyncio.ensure_future(later()))

    def watch(self, callback: Callable[[float], None]) -> None:
        self._watchers.append(callback)

    def errors(self) -> list[BaseException]:
        """Exceptions raised by the timed work."""
        return [t.exception() for t in self.tasks if t.done() and not t.cancelled() and t.exception()]

    async def advance(self, seconds: float) -> None:
        """Move time forward, waking each sleep and running each timer when its time comes."""
        end = self.now + seconds
        while True:
            await settle()
            for callback in self._watchers:
                callback(self.now)
            due = [self._sleepers[0][0]] if self._sleepers else []
            due += [timer[0] for timer in self._timers]
            if not due or min(due) > end:
                break
            next_time = min(due)
            self.now = max(self.now, next_time)
            while self._sleepers and self._sleepers[0][0] <= self.now:
                _, _, future = heapq.heappop(self._sleepers)
                if not future.done():
                    future.set_result(None)
            for timer in self._timers:
                if timer[0] <= self.now:
                    timer[0] += timer[1]
                    self.tasks.append(asyncio.create_task(timer[2]()))
        self.now = end

    def install(self, monkeypatch, *modules: ModuleType) -> None:
        """Give these modules this clock as their `time.monotonic` and `asyncio.sleep`."""
        clock = self

        class AsyncioWithClock:
            sleep = staticmethod(clock.sleep)

            def __getattr__(self, name):
                return getattr(asyncio, name)

        for module in modules:
            if hasattr(module, "time"):
                monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=clock.monotonic))
            if hasattr(module, "asyncio"):
                monkeypatch.setattr(module, "asyncio", AsyncioWithClock())
