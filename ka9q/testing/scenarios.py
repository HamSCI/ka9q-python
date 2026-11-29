"""Scripted stream events for the replay harness (see ka9q.testing.replay).

A Scenario lists steps on one channel's stream, in order.  Each step either
lasts a stretch of virtual time (Packets, Silence, Repeat, GapStorm,
RadiodRestart,
ChannelReaped) or changes the stream at an instant (RtpJump,
SequenceRestart, StartRtpNear).  radiod's clock keeps running unless a step
says otherwise: during a silence or an outage, sequence numbers and RTP
timestamps advance as if packets were sent.

Each scenario also states what the contract promises a client will see:
the reason of every epoch start, in order, and how many times the channel
counts as dropped.
"""
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from ..stream_quality import (EPOCH_CHANNEL_RECREATED, EPOCH_SEQUENCE_RESTART,
                              EPOCH_START)


@dataclass(frozen=True)
class Packets:
    """radiod sends a packet every packet interval for `seconds`."""
    seconds: float


@dataclass(frozen=True)
class Silence:
    """No packets reach the client for `seconds`.  With clock_runs, radiod
    keeps counting sequence and RTP, so packets resume on the same line;
    without it, they resume where they stopped."""
    seconds: float
    clock_runs: bool = True


@dataclass(frozen=True)
class Repeat:
    """For `seconds`, radiod re-sends its last packet every packet
    interval: packets keep arriving, but nothing new comes out (a wedged
    stream).  Afterwards the stream continues where it stopped."""
    seconds: float


@dataclass(frozen=True)
class GapStorm:
    """For `seconds`, every packet arrives in sequence, but each one's RTP
    starts a packet past where the last one ended: a one-packet gap before
    every packet (about 50 gaps/s at 12 kS/s and 240 samples per packet),
    the shredded stream of a wedged or stale subscription."""
    seconds: float


@dataclass(frozen=True)
class RadiodRestart:
    """radiod goes down for `down_seconds`: no packets, and ensure_channel
    fails.  It comes back with the channel from its own configuration: the
    sequence restarts at 0 and RTP at `restart_rtp` (behind the old line).
    With same_ssrc (deterministic allocation) the SSRC stays; otherwise the
    channel returns on a new SSRC."""
    down_seconds: float
    same_ssrc: bool = True
    restart_rtp: int = 0


@dataclass(frozen=True)
class RtpJump:
    """radiod's RTP jumps `seconds` forward (negative: backward) while the
    sequence continues."""
    seconds: float


@dataclass(frozen=True)
class SequenceRestart:
    """The sequence number restarts at 0; RTP continues."""


@dataclass(frozen=True)
class StartRtpNear:
    """Set radiod's RTP timestamp (and, if given, its sequence number) for
    the next packet; as the first step, where the client meets the stream."""
    value: int
    sequence: Optional[int] = None


@dataclass(frozen=True)
class ChannelReaped:
    """radiod reaps the channel: no packets, and ensure_channel fails for
    `down_seconds`.  After that ensure_channel re-creates it on a new SSRC,
    with its sequence from 0 and a fresh RTP, and packets flow once it has
    been re-created."""
    down_seconds: float
    restart_rtp: int = 0x20000000


@dataclass(frozen=True)
class Scenario:
    name: str
    steps: tuple                  # of the step objects above
    expect_epoch_reasons: tuple   # reasons of every epoch start, in order
    expect_drops: int


#: Steady stream around each event, long enough for deliveries to settle.
STEADY_S = 5.0

#: Where the old stream starts unless a scenario says otherwise: sequence
#: 20000 (ruling R3, so a restart at 0 lies far behind) and an RTP far from
#: the 32-bit wrap.
DEFAULT_START_SEQUENCE = 20000
DEFAULT_START_RTP = 0x40000000


def _scenario(name, steps, reasons, drops) -> Scenario:
    return Scenario(name=name, steps=tuple(steps),
                    expect_epoch_reasons=tuple(reasons), expect_drops=drops)


SCENARIOS: Dict[str, Scenario] = {s.name: s for s in (
    # 0.5 s of packets lost: filled in place.
    _scenario("short_loss",
              [Packets(STEADY_S), Silence(0.5), Packets(STEADY_S)],
              [EPOCH_START], 0),
    # 12 s lost, under the 15 s drop timeout: one long fill.
    _scenario("long_fill",
              [Packets(STEADY_S), Silence(12.0), Packets(STEADY_S)],
              [EPOCH_START], 0),
    # 30 s outage on an intact clock: dropped and restored once, and the
    # gap still filled at its true length within the epoch.
    _scenario("outage_clock_intact",
              [Packets(STEADY_S), Silence(30.0), Packets(STEADY_S)],
              [EPOCH_START], 1),
    # radiod back within the drop timeout, sequence and RTP restarted.
    _scenario("radiod_restart_fast",
              [Packets(STEADY_S), RadiodRestart(10.0), Packets(STEADY_S)],
              [EPOCH_START, EPOCH_SEQUENCE_RESTART], 0),
    # radiod down past the drop timeout.
    _scenario("radiod_restart_slow",
              [Packets(STEADY_S), RadiodRestart(40.0), Packets(STEADY_S)],
              [EPOCH_START, EPOCH_SEQUENCE_RESTART], 1),
    # The channel reaped for 30 s, re-created on a new SSRC.
    _scenario("channel_reaped",
              [Packets(STEADY_S), ChannelReaped(30.0), Packets(STEADY_S)],
              [EPOCH_START, EPOCH_CHANNEL_RECREATED], 1),
    # The client (re)starts in the middle of a long-running stream.
    _scenario("client_restart",
              [StartRtpNear(0x9E3779B9, sequence=51234),
               Packets(2 * STEADY_S)],
              [EPOCH_START], 0),
    # 20 s without a first packet: counted as a drop, then the stream runs.
    _scenario("never_starts",
              [Silence(20.0), Packets(STEADY_S)],
              [EPOCH_START], 1),
    # The stream starts 2 s (at 12 kS/s) before RTP wraps at 2**32.
    _scenario("rtp_wrap",
              [StartRtpNear((1 << 32) - 2 * 12_000), Packets(6.0)],
              [EPOCH_START], 0),
)}
