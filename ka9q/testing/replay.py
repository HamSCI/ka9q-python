"""Replay a Scenario through the real MultiStream on a virtual clock.

No sockets and no threads: replay() builds a MultiStream on a fake radiod
control, adds one channel, and plays the scenario's steps one packet
interval at a time.  Each packet goes in through
MultiStream._handle_datagram(data, now, arrival), exactly as the receive
loop hands it over; once per health-check interval of virtual time the
harness runs one pass of the health monitor (MultiStream._health_check)
and then applies posted restores (MultiStream._apply_pending_restores),
as the receive thread does at its timeout tick.  At the end it stops the
MultiStream the normal way, which flushes what the stream still holds.

Every sample radiod "sends" carries a value fixed by its RTP index
(expected_sample), so a test can check that each delivered sample sits at
its label, and that every zero is one the library inserted and reported.
"""
import struct
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

import numpy as np

from ..discovery import ChannelInfo
from ..multi_stream import MultiStream
from ..stream_quality import StreamQuality
from ..types import Encoding
from .scenarios import (DEFAULT_START_RTP, DEFAULT_START_SEQUENCE,
                        ChannelReaped, GapStorm, Packets, RadiodRestart,
                        Repeat, RtpJump,
                        Scenario, SequenceRestart, Silence, StartRtpNear)

_M32 = 0xFFFFFFFF

#: Virtual host time of the scenario's start.  Any value works: MultiStream
#: takes every health-check time from the `now` it is handed.  This one
#: lies ahead of the real clock, so a host-time stamp leaking into the
#: health checks would show as a false drop.
VIRTUAL_T0 = 2_000_000_000.0

_SSRC = 0x5EED0001
_FREQUENCY_HZ = 14_074_000.0


def expected_sample(rtp, is_iq: bool = False):
    """The value radiod sends at RTP index `rtp` (an int or an int array):
    (rtp & 0xFFFF) + 1 as float32, never zero; for IQ the imaginary part
    is ((rtp >> 16) & 0xFFFF) + 1."""
    rtp = np.asarray(rtp, dtype=np.int64) & _M32
    re = ((rtp & 0xFFFF) + 1).astype(np.float32)
    if not is_iq:
        return re
    im = (((rtp >> 16) & 0xFFFF) + 1).astype(np.float32)
    return (re + 1j * im).astype(np.complex64)


@dataclass
class ReplayResult:
    deliveries: List[Tuple[int, StreamQuality]] = field(default_factory=list)
    dropped: List[str] = field(default_factory=list)
    restored: int = 0


class _FakeRadiod:
    """radiod as the channel sees it, and the control that talks to it.

    `reachable` False: ensure_channel raises (radiod down, or not
    answering).  `live` False: the channel sends nothing (radiod down, or
    the channel reaped).  `muted`: radiod sends but nothing reaches the
    client (a silence)."""

    def __init__(self, sample_rate: int, preset: str):
        self.sample_rate = sample_rate
        self.preset = preset
        self.ssrc = _SSRC
        self.seq = DEFAULT_START_SEQUENCE
        self.rtp = DEFAULT_START_RTP
        self.reachable = True
        self.live = True
        self.muted = False
        self.clock_runs = True
        self.repeating = False
        self.storming = False
        self.recreate_rtp = 0

    def channel_info(self) -> ChannelInfo:
        return ChannelInfo(ssrc=self.ssrc, preset=self.preset,
                           sample_rate=self.sample_rate,
                           frequency=_FREQUENCY_HZ, snr=0.0,
                           multicast_address="239.1.2.3", port=5004,
                           encoding=int(Encoding.F32LE))

    # The one RadiodControl method MultiStream calls.
    def ensure_channel(self, **_kwargs) -> ChannelInfo:
        if not self.reachable:
            raise TimeoutError("radiod is not answering (replay)")
        if not self.live:
            # Re-create a reaped channel: a new SSRC, a fresh line.
            self.ssrc = (self.ssrc + 1) & _M32
            self.seq = 0
            self.rtp = self.recreate_rtp
            self.live = True
        return self.channel_info()

    def packet(self, samples_per_packet: int, is_iq: bool) -> bytes:
        labels = self.rtp + np.arange(samples_per_packet, dtype=np.int64)
        values = expected_sample(labels, is_iq)
        if is_iq:
            wire = np.empty(2 * samples_per_packet, dtype="<f4")
            wire[0::2] = values.real
            wire[1::2] = values.imag
        else:
            wire = values.astype("<f4")
        header = struct.pack("!BBHII", 0x80, 0, self.seq & 0xFFFF,
                             self.rtp & _M32, self.ssrc)
        return header + wire.tobytes()

    def advance(self, samples_per_packet: int) -> None:
        if self.repeating:
            return
        if self.clock_runs:
            self.seq = (self.seq + 1) & 0xFFFF
            step = 2 if self.storming else 1
            self.rtp = (self.rtp + step * samples_per_packet) & _M32


def replay(scenario: Scenario, *, on_samples: Optional[Callable] = None,
           on_stream_dropped: Optional[Callable] = None,
           on_stream_restored: Optional[Callable] = None,
           sample_rate: int = 12_000, samples_per_packet: int = 240,
           is_iq: bool = False) -> ReplayResult:
    """Play `scenario` through a real MultiStream and return what it
    delivered and signalled.  The callbacks get exactly what a live
    MultiStream would hand them; ReplayResult records the same."""
    result = ReplayResult()

    def _on_samples(samples, quality):
        result.deliveries.append((len(samples), quality.copy()))
        if on_samples is not None:
            on_samples(samples, quality)

    def _on_dropped(reason):
        result.dropped.append(reason)
        if on_stream_dropped is not None:
            on_stream_dropped(reason)

    def _on_restored(channel_info):
        result.restored += 1
        if on_stream_restored is not None:
            on_stream_restored(channel_info)

    radiod = _FakeRadiod(sample_rate, "iq" if is_iq else "usb")
    multi = MultiStream(control=radiod, samples_per_packet=samples_per_packet)
    multi.add_channel(frequency_hz=_FREQUENCY_HZ, preset=radiod.preset,
                      sample_rate=sample_rate, encoding=int(Encoding.F32LE),
                      on_samples=_on_samples, on_stream_dropped=_on_dropped,
                      on_stream_restored=_on_restored)
    # What start() does: the monitor waits for a first packet from now.
    for slot in list(multi._slots.values()):
        slot.watch_since = VIRTUAL_T0

    dt = samples_per_packet / sample_rate
    check_interval = multi._check_interval()
    clock = {"tick": 0, "checks": 1}

    def now() -> float:
        return VIRTUAL_T0 + clock["tick"] * dt

    def run(seconds: float) -> None:
        for _ in range(int(round(seconds / dt))):
            t = now()
            while VIRTUAL_T0 + clock["checks"] * check_interval <= t + 1e-9:
                multi._health_check(VIRTUAL_T0
                                    + clock["checks"] * check_interval)
                multi._apply_pending_restores()
                clock["checks"] += 1
            if radiod.live and not radiod.muted:
                multi._handle_datagram(
                    radiod.packet(samples_per_packet, is_iq),
                    now=t, arrival=t)
            radiod.advance(samples_per_packet)
            clock["tick"] += 1

    for step in scenario.steps:
        if isinstance(step, Packets):
            run(step.seconds)
        elif isinstance(step, Silence):
            radiod.muted, radiod.clock_runs = True, step.clock_runs
            run(step.seconds)
            radiod.muted, radiod.clock_runs = False, True
        elif isinstance(step, Repeat):
            # Step back to the last packet sent, and send it again.
            radiod.seq = (radiod.seq - 1) & 0xFFFF
            radiod.rtp = (radiod.rtp - samples_per_packet) & _M32
            radiod.repeating = True
            run(step.seconds)
            radiod.repeating = False
            radiod.advance(samples_per_packet)
        elif isinstance(step, GapStorm):
            radiod.storming = True
            run(step.seconds)
            radiod.storming = False
        elif isinstance(step, RadiodRestart):
            radiod.reachable = radiod.live = False
            run(step.down_seconds)
            radiod.reachable = radiod.live = True
            radiod.seq, radiod.rtp = 0, step.restart_rtp & _M32
            if not step.same_ssrc:
                radiod.ssrc = (radiod.ssrc + 1) & _M32
        elif isinstance(step, ChannelReaped):
            radiod.reachable = radiod.live = False
            radiod.recreate_rtp = step.restart_rtp & _M32
            run(step.down_seconds)
            radiod.reachable = True      # live again once re-created
        elif isinstance(step, RtpJump):
            radiod.rtp = (radiod.rtp
                          + int(round(step.seconds * sample_rate))) & _M32
        elif isinstance(step, SequenceRestart):
            radiod.seq = 0
        elif isinstance(step, StartRtpNear):
            radiod.rtp = step.value & _M32
            if step.sequence is not None:
                radiod.seq = step.sequence & 0xFFFF
        else:
            raise TypeError(f"unknown scenario step {step!r}")

    # Stop the normal way: it applies a posted restore and flushes.
    multi._running = True
    multi.stop()
    return result
