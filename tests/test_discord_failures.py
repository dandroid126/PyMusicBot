"""Every known voice failure (failures.py) at every moment of playback, held to the same rules.

Discord's voice failures have been fixed one at a time; this is what catches a fix that breaks
an earlier one. Each case sets the bot up at one moment, runs one failure, lets five minutes of
virtual time pass with the bot's timers running (check_voice every 30 seconds, a health report
every minute), then checks:

- playback resumed on the same song near the same position, in the same paused state, or on
  the next song when the last one had just ended;
- the bot was silent no longer than the failure allows (its max_silence), so a safety net that
  rescues it late, like the stall watchdog, doesn't hide a broken fix;
- the queue and the default playlist's upcoming songs are as they were;
- no errors were logged and no background work failed;
- every audio the bot made, except the one playing, was cleaned up (no leftover FFmpeg);
- health reports were down only while the bot was silent, never missed a silence long enough
  to report, and are up at the end.

A failure where someone removed the bot (REMOVED) is checked the other way: it stays out.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Callable

import pytest

from conftest import run
from failures import FAILURES, REMOVED, Failure, Failures
from fakes import GUILD_ID, VOICE_CHANNEL_ID, settle, wait_until
from pymusicbot.audio import sources as sources_module
from pymusicbot.audio.player import STALL_SECONDS
from pymusicbot.audio.track import Requester, Track
from pymusicbot.bot import MusicBot
from pymusicbot.health import GRACE_SECONDS, INTERVAL_SECONDS, HealthPush

RECOVERY_SECONDS = 300
POSITION_TOLERANCE = 1.0
# The longest a silence can go unreported: the stall must be noticed, then outlast the grace
# period, and each is only seen at the next report.
LONGEST_UNREPORTED = STALL_SECONDS + GRACE_SECONDS + 2 * INTERVAL_SECONDS


def track(name: str) -> Track:
    return Track(title=name, source=f"/music/{name}.mp3", duration=180, requester=Requester(2, "user"), local=True)


@dataclass
class Expected:
    """How playback should look once the bot has recovered."""

    title: str
    position: float
    queue: list[str]
    autoplay: list[str] = field(default_factory=list)
    paused: bool = False
    release: Callable[[], None] | None = None  # lets a held-up load finish, a second into the failure


# The moments


def hold_loading(world, title: str) -> asyncio.Event:
    """Make loading `title` wait until the returned event is set."""
    loaded = asyncio.Event()
    real = world.bot.sources.ensure_stream

    async def ensure_stream(t):
        if t.title == title:
            await loaded.wait()
        await real(t)

    world.bot.sources.ensure_stream = ensure_stream
    return loaded


async def mid_song(world, player) -> Expected:
    await player.add(track("a"))
    await player.add(track("b"))
    player.audio.position = 42.0
    return Expected("a", 42.0, queue=["b"])


async def paused(world, player) -> Expected:
    expected = await mid_song(world, player)
    player.pause()
    expected.paused = True
    return expected


async def between_songs(world, player) -> Expected:
    """The song has just ended: discord.py called `after`, and the bot hasn't handled it yet.

    Losing voice now replays the song's last moment: the bot can't tell a song that ran out from
    one cut off by the same network drop (which stops FFmpeg too). FFmpeg finds nothing left
    to play, and the next song starts.
    """
    await player.add(track("a"))
    await player.add(track("b"))
    player.audio.position = 180.0
    world.voice_client.finish()
    return Expected("b", 0.0, queue=[])


async def next_song_loading(world, player) -> Expected:
    await player.add(track("a"))
    await player.add(track("b"))
    loaded = hold_loading(world, "b")
    world.voice_client.finish()
    await settle()
    assert player.current.title == "b" and player.audio is None  # loading
    return Expected("b", 0.0, queue=[], release=loaded.set)


async def during_a_seek(world, player) -> Expected:
    await player.add(track("a"))
    await player.add(track("b"))
    player.audio.position = 42.0
    loaded = hold_loading(world, "a")
    world.clock.tasks.append(asyncio.ensure_future(player.seek(100.0)))
    await settle()
    return Expected("a", 100.0, queue=["b"], release=loaded.set)


async def radio(world, player) -> Expected:
    """The default playlist playing in the /setvc channel, with no requests queued."""
    names = ["x", "y", "z"]
    world.monkeypatch.setattr(sources_module, "probe", fake_probe)  # empty files have no duration
    for name in names:
        (world.tmp_path / "music" / f"{name}.mp3").write_bytes(b"")
    world.bot.playlists.folder.mkdir(parents=True, exist_ok=True)
    (world.bot.playlists.folder / "auto.txt").write_text("\n".join(f"{n}.mp3" for n in names), encoding="utf-8")
    world.bot.settings.update(GUILD_ID, default_playlist="auto", voice_channel_id=VOICE_CHANNEL_ID)
    await world.bot.players.autostart(world.guild)
    await wait_until(lambda: player.current is not None and len(player.autoplay) == 2)
    player.audio.position = 42.0
    return Expected(player.current.title, 42.0, queue=[], autoplay=[t.title for t in player.autoplay])


async def fake_probe(path):
    return path.stem, 180.0


MOMENTS = [mid_song, paused, between_songs, next_song_loading, during_a_seek, radio]


# Running a case


@pytest.fixture
def failing_world(make_world, clock, monkeypatch, tmp_path):
    """A world with virtual time, the bot's timers and health reports, recording what happens."""

    async def factory():
        world = await make_world()
        world.tmp_path, world.clock, world.monkeypatch = tmp_path, clock, monkeypatch
        monkeypatch.setattr(MusicBot, "guilds", property(lambda bot: [world.guild]))
        monkeypatch.setattr(world.bot, "is_ready", lambda: True)
        world.health = HealthPush(world.bot, "https://kuma.example/api/push/x")
        world.reports, world.sound = [], []  # (time, problems, status), (time, audible)
        world.loop_errors = []
        asyncio.get_running_loop().set_exception_handler(lambda loop, context: world.loop_errors.append(context))

        def report():
            world.reports.append((clock.now, world.health.problems(), world.health.status()))

        async def report_async():
            report()

        def listen(now):
            voice = world.voice_client
            audible = voice is not None and (voice.sending() or (voice.is_connected() and voice.is_paused()))
            if not world.sound or world.sound[-1][1] != audible:
                world.sound.append((now, audible))

        clock.every(30, world.bot.players.check_voice)
        clock.every(INTERVAL_SECONDS, report_async)
        clock.watch(listen)
        report()  # the health report's first look, before anything happens
        return world

    return factory


def audible_at(world, when: float) -> bool:
    return [audible for t, audible in world.sound if t <= when][-1]


def last_audible_before(world, when: float) -> float:
    """When the bot was last heard at or before `when`."""
    heard = None
    for start, audible in world.sound:
        if start > when:
            break
        if audible:
            heard = when  # still audible until the next change
        elif heard is not None:
            heard = start
    return heard if heard is not None else world.sound[0][0]


def check_resumed(world, player, expected: Expected) -> None:
    voice = world.voice_client
    assert voice is not None and voice.is_connected() and voice.channel is world.voice
    assert player.current is not None, "nothing is playing"
    assert (player.current.title, player.paused) == (expected.title, expected.paused)
    assert abs(player.position - expected.position) <= POSITION_TOLERANCE, f"at {player.position}s"
    assert voice.source is player.audio, "the player's audio isn't what the voice connection plays"
    assert voice.is_paused() if expected.paused else voice.sending()
    assert [t.title for t in player.queue] == expected.queue
    assert [t.title for t in player.autoplay] == expected.autoplay


def check_removed(world, player) -> None:
    assert world.voice_client is None
    assert player.current is None and not player.queue and not player.autoplay
    assert player.stopped_on_purpose and player.wanted_channel_id is None


def longest_silence(world) -> float:
    longest, silent_since = 0.0, None
    for when, audible in world.sound + [(world.clock.now, True)]:
        if not audible and silent_since is None:
            silent_since = when
        elif audible and silent_since is not None:
            longest, silent_since = max(longest, when - silent_since), None
    return longest


def check_health(world, failure: Failure) -> None:
    for when, problems, _ in world.reports:
        if problems:
            assert not audible_at(world, when), f"reported down at {when} while playing: {problems}"
        elif failure.outcome != REMOVED:
            silent_for = when - last_audible_before(world, when)
            assert silent_for <= LONGEST_UNREPORTED, f"silent for {silent_for}s at {when}, reported up"
    _, problems, status = world.reports[-1]
    assert problems == []
    expected = "Disconnected by someone" if failure.outcome == REMOVED else "Playing in Test Server"
    assert expected in status


def check_clean(world, player, caplog) -> None:
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not errors, [r.getMessage() for r in errors]
    assert not world.clock.errors()
    assert not world.loop_errors, [c.get("message") for c in world.loop_errors]
    leftover = [a for a in getattr(world.bot, "made_audio", []) if a is not player.audio and not a.cleaned_up]
    assert not leftover, f"{len(leftover)} audio not cleaned up: {[a.track.title for a in leftover]}"


# Known gaps: (failure, moment) -> why it fails today. Strict, so a fix that makes one pass
# fails the run until it's taken off this list.
KNOWN_GAPS: dict[tuple[str, str], str] = {}


@pytest.mark.parametrize("moment", MOMENTS, ids=lambda m: m.__name__)
@pytest.mark.parametrize("failure", FAILURES, ids=lambda f: f.name)
def test_the_bot_comes_back_the_same(failure, moment, failing_world, caplog, request):
    gap = KNOWN_GAPS.get((failure.name, moment.__name__))
    if gap:
        request.applymarker(pytest.mark.xfail(reason=gap, strict=True))

    async def scenario():
        world = await failing_world()
        player = world.bot.players.get(GUILD_ID)
        await player.connect(world.voice)
        expected = await moment(world, player)
        if expected.release:
            world.clock.call_later(1.0, expected.release)  # mid-reconnect for the slow ones
        await failure.run(Failures(world, world.clock))
        await world.clock.advance(RECOVERY_SECONDS)
        await settle()
        if failure.outcome == REMOVED:
            check_removed(world, player)
        else:
            check_resumed(world, player, expected)
            silence = longest_silence(world)
            assert silence <= failure.max_silence, f"silent for {silence}s, allowed {failure.max_silence}s"
        check_health(world, failure)
        check_clean(world, player, caplog)

    run(scenario())


def test_every_failure_names_its_incident():
    assert len({f.name for f in FAILURES}) == len(FAILURES)
    assert all(f.incident for f in FAILURES)
