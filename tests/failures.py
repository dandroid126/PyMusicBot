"""The ways Discord's voice connection has failed the bot, one method each, named after the incident
that found it.

Each method takes the bot through one failure the way discord.py goes through it, built from
FakeVoice's building blocks, and includes discord.py's own recovery where it has one (a
reconnect that succeeds). What the bot does about it is left to the bot: test_discord_failures.py
runs every failure at every moment of playback and checks the bot comes back the same way.

To add a failure: write one more method here with @failure. The matrix picks it up.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Awaitable, Callable

from fakes import BOT_ID, FakeClock, FakeVoice, World
from pymusicbot.audio.player import RECONNECT_WAIT, STALL_SECONDS

CHECK_VOICE_SECONDS = 30  # how often the bot's check_voice runs
SLACK = 5.0

RESUMES = "resumes"  # the bot carries on as before
REMOVED = "removed"  # someone made the bot leave: it stays out and forgets the queue


@dataclass(frozen=True)
class Failure:
    name: str
    incident: str
    outcome: str
    max_silence: float  # the longest the bot may go without sound, counting discord.py's own downtime
    run: Callable[[Failures], Awaitable[None]]


FAILURES: list[Failure] = []


def failure(incident: str, *, max_silence: float = 0.0, outcome: str = RESUMES):
    def register(method):
        FAILURES.append(Failure(method.__name__, incident, outcome, max_silence, method))
        return method

    return register


class Failures:
    """Runs the failures in one world. `clock` is the world's FakeClock."""

    RECONNECT_SECONDS = 2.0  # how long discord.py took to reconnect in the incidents

    def __init__(self, world: World, clock: FakeClock):
        self.world = world
        self.clock = clock
        self.voice: FakeVoice = world.voice_client

    def left_voice(self) -> None:
        """Discord's "the bot left its voice channel" event. discord.py sends it while
        reconnecting too, not only when the bot really left."""
        event = SimpleNamespace(channel=None)
        bot_member = SimpleNamespace(id=BOT_ID, guild=self.world.guild)
        handler = self.world.bot.players.on_voice_state_update(bot_member, None, event)
        self.clock.tasks.append(asyncio.ensure_future(handler))

    async def reconnect(self) -> None:
        await self.clock.advance(self.RECONNECT_SECONDS)
        self.voice.reconnecting = False

    # The catalog

    @failure("Soak test, 2026-10: a slow reconnect's 'left voice' event cleared the queue",
             max_silence=RECONNECT_SECONDS + SLACK)
    async def slow_reconnect(self) -> None:
        self.voice.reconnecting = True
        self.left_voice()
        await self.reconnect()

    @failure("DJ_Nina, 2026-10-06: the song was killed mid-reconnect and the queue wiped",
             max_silence=RECONNECT_SECONDS + SLACK)
    async def song_killed_mid_reconnect(self) -> None:
        self.voice.reconnecting = True
        self.left_voice()
        self.voice.crash(OSError("Bad file descriptor"))  # sending on the socket the reconnect closed
        await self.reconnect()

    @failure("Both bots, 2026-10-09: the network dropped and Discord replaced the session", max_silence=SLACK)
    async def session_replaced(self) -> None:
        self.voice.forget()
        # The bot reconnects to Discord with a new session, which checks voice right away.
        self.clock.tasks.append(asyncio.ensure_future(self.world.bot.players.check_voice()))

    @failure("DJ_Nina, 2026-10-30: discord.py gave up reconnecting and cleaned up, like a kick",
             max_silence=30 + CHECK_VOICE_SECONDS + SLACK)
    async def failed_reconnect_cleaned_up(self) -> None:
        self.voice.reconnecting = True
        self.left_voice()
        await self.clock.advance(30)
        await self.voice.disconnect(force=True)  # discord.py's cleanup; it ends the song too
        self.left_voice()

    @failure("No incident yet: a reconnect that neither finishes nor gives up",
             max_silence=RECONNECT_WAIT + CHECK_VOICE_SECONDS + SLACK)
    async def stuck_reconnect(self) -> None:
        self.voice.reconnecting = True
        self.left_voice()

    @failure("Someone disconnected the bot from voice", outcome=REMOVED)
    async def kicked(self) -> None:
        await self.voice.kick()
        self.left_voice()

    @failure("DJ Ai, 2026-12-09: the audio thread gave up on a reconnect, its player still attached",
             max_silence=RECONNECT_SECONDS + SLACK)
    async def audio_thread_abandoned(self) -> None:
        self.voice.reconnecting = True
        self.left_voice()
        self.voice.abandon()
        await self.reconnect()

    @failure("No incident yet: the audio stops moving but the song never ends (the stall watchdog's case)",
             max_silence=STALL_SECONDS + CHECK_VOICE_SECONDS + SLACK)
    async def audio_stalled(self) -> None:
        self.voice.hang()
