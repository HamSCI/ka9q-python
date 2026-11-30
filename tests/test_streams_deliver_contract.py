"""Both streams deliver through one DeliveryAssembler (3.31 contract).

Synthetic RTP datagrams go in through each stream's per-datagram entry
point (MultiStream._handle_datagram, RadiodStream._process_packet), with
arrival times passed explicitly, the way the Task 6 harness drives them.
Every sample's value is its true (unwrapped) RTP index + 1, so a zero marks
a fill and any delivered sample can be checked against its label.
"""
import dataclasses
import logging
import socket
import time

import numpy as np
import pytest

from ka9q._delivery import DeliveryAssembler
from ka9q._rxstamp import enable_rx_timestamps, recv_stamped
from ka9q.multi_stream import MultiStream, _ChannelSlot
from ka9q.resequencer import PacketResequencer
from ka9q.stream import RadiodStream
from ka9q.stream_quality import (
    EPOCH_RTP_BACKWARD,
    EPOCH_START,
    GapSource,
    StreamQuality,
)
from tests.test_resequencer_accounting import (
    M32,
    N,
    RATE,
    T0,
    _channel,
    _rtp,
    _vals,
)

CAP = RATE                       # one second of samples


@pytest.fixture(autouse=True)
def _quiet():
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


# ── drivers: one per stream, same packets in, (samples, quality) out ──

class MultiDriver:
    def __init__(self, deliver_interval=10):
        self.got = []
        self.m = MultiStream(control=None)
        self.slot = _ChannelSlot(
            channel_info=_channel(),
            resequencer=PacketResequencer(buffer_size=8, samples_per_packet=N,
                                          sample_rate=RATE),
            quality=StreamQuality(),
            on_samples=lambda s, q: self.got.append((s.copy(), q)),
            sample_rate=RATE, deliver_interval=deliver_interval,
            frequency_hz=0.0, preset="usb", encoding=4, requested_encoding=4,
            is_iq=False, on_stream_dropped=None, on_stream_restored=None,
        )
        self.m._slots = {7: self.slot}

    def send(self, seq, ts, arrival):
        self.m._handle_datagram(_rtp(seq, ts, _vals(seq, ts)), now=1.0,
                                arrival=arrival)

    def stop(self):
        self.m._running = True
        self.m.stop()

    @property
    def quality(self):
        return self.slot.quality

    @property
    def first_rtp(self):
        return self.slot.first_rtp_timestamp


class RadiodDriver:
    def __init__(self, deliver_interval=10):
        self.got = []
        self.rs = RadiodStream(
            _channel(), on_samples=lambda s, q: self.got.append((s.copy(), q)),
            samples_per_packet=N, resequence_buffer_size=8,
            deliver_interval_packets=deliver_interval)
        self.rs._running = True                 # lets stop() flush

    def send(self, seq, ts, arrival):
        self.rs._process_packet(_rtp(seq, ts, _vals(seq, ts)), arrival=arrival)

    def stop(self):
        self.rs.stop()

    @property
    def quality(self):
        return self.rs.quality

    @property
    def first_rtp(self):
        return self.rs._first_rtp_timestamp


DRIVERS = [pytest.param(MultiDriver, id="multistream"),
           pytest.param(RadiodDriver, id="radiodstream")]


def feed(driver, timestamps):
    """Send one packet per RTP timestamp, in sequence order, with an
    arrival time that matches the RTP clock (a plausible stream)."""
    for seq, ts in enumerate(timestamps):
        driver.send(seq, ts, arrival=100.0 + (ts - T0) / RATE)


def check_labels(got):
    """Each delivery's label and positions continue the last one's, and
    each real sample carries its own RTP + 1."""
    pos = got[0][1].batch_start_sample
    for s, q in got:
        assert q.batch_start_sample == pos
        first = (q.first_rtp_timestamp + q.total_samples_delivered - len(s)) % M32
        assert first == q.delivered_rtp_start
        nz = np.flatnonzero(s != 0)
        assert np.all((first + nz) % M32 == (s[nz].astype(np.int64) - 1) % M32)
        pos += len(s)


def check_long_fill(driver):
    G = 20 * RATE
    feed(driver, [T0 + k * N + (G if k >= 5 else 0) for k in range(12)])
    driver.stop()
    got = driver.got

    sizes = [len(s) for s, _ in got]
    assert max(sizes) <= CAP
    assert sum(sizes) == 12 * N + G
    check_labels(got)
    shares = [(g, q, len(s)) for s, q in got for g in q.batch_gaps]
    # Sequence contiguous, RTP jumps: time radiod skipped (RADIOD_SKIP).
    assert all(g.source is GapSource.RADIOD_SKIP for g, _, _ in shares)
    assert sum(g.duration_samples for g, _, _ in shares) == G
    for g, q, n in shares:              # each share sits inside its delivery
        assert q.batch_start_sample <= g.position_samples
        assert g.position_samples + g.duration_samples <= q.batch_start_sample + n
    assert driver.quality.total_gaps_filled == G
    assert driver.quality.total_gap_events == 1
    assert driver.quality.total_samples_expected \
        == driver.quality.total_samples_delivered


def test_multistream_long_fill_never_exceeds_one_second_per_delivery():
    check_long_fill(MultiDriver())


def test_radiodstream_long_fill_never_exceeds_one_second_per_delivery():
    check_long_fill(RadiodDriver())


@pytest.mark.parametrize("make", DRIVERS)
def test_both_streams_open_epoch_one_on_the_first_delivery(make):
    d = make(deliver_interval=2)
    feed(d, [T0 + k * N for k in range(8)])
    d.stop()
    epochs = [(q.epoch, q.epoch_start, q.epoch_reason) for _, q in d.got]
    assert epochs[0] == (1, True, EPOCH_START)
    assert all(e == (1, False, EPOCH_START) for e in epochs[1:])
    assert len(epochs) > 1


@pytest.mark.parametrize("make", DRIVERS)
def test_both_streams_report_a_backward_jump_as_epoch_rtp_backward(make):
    d = make(deliver_interval=3)
    B = 10 * 60 * RATE
    stamps = [T0 + B + k * N - (B if k >= 5 else 0) for k in range(16)]
    for seq, ts in enumerate(stamps):
        d.send(seq, ts, arrival=100.0 + seq * N / RATE)
    d.stop()
    check_labels(d.got)
    opens = [q for _, q in d.got if q.epoch_start]
    assert [(q.epoch, q.epoch_reason) for q in opens] \
        == [(1, EPOCH_START), (2, EPOCH_RTP_BACKWARD)]
    # The new epoch opens exactly at the break: the old epoch ends after
    # five packets and the new one starts with the post-jump RTP.
    assert opens[1].batch_start_sample == 5 * N
    assert opens[1].delivered_rtp_start == stamps[5] % M32
    # R1: the stream's own anchor mirrors the assembler's re-base.
    assert d.first_rtp == d.quality.first_rtp_timestamp
    assert d.quality.first_rtp_timestamp == (stamps[5] - 5 * N) % M32


@pytest.mark.parametrize("make", DRIVERS)
def test_a_user_space_arrival_burst_makes_a_long_gap_implausible(make):
    """Arrival feeds the plausibility check: a 20 s RTP jump between packets
    read within a millisecond interrupts instead of filling."""
    d = make()
    G = 20 * RATE
    for seq in range(12):
        ts = T0 + seq * N + (G if seq >= 5 else 0)
        d.send(seq, ts, arrival=100.0 + seq * 1e-4)
    d.stop()
    events = [g for _, q in d.got for g in q.batch_gaps]
    assert [g.source for g in events] == [GapSource.STREAM_INTERRUPTION]
    assert d.quality.total_gaps_filled == 0


def test_multistream_handle_datagram_stamps_last_packet_time():
    d = MultiDriver()
    d.m._handle_datagram(_rtp(0, T0, _vals(0, T0)), now=1234.5, arrival=1.0)
    assert d.slot.last_packet_time == 1234.5
    assert d.slot.quality.rtp_packets_received == 1
    assert d.slot.first_rtp_timestamp == T0


def test_multistream_restore_rebases_gap_positions():
    """R5: a restore onto a new SSRC builds a fresh resequencer and tells
    the assembler, so later gap shares sit at true stream offsets.  (A
    restore onto the same SSRC and encoding keeps the resequencer, Task 5.)"""
    class Control:
        def ensure_channel(self, **kw):
            return dataclasses.replace(_channel(), ssrc=8)

    d = MultiDriver(deliver_interval=1)
    d.m._control = Control()
    feed(d, [T0 + k * N for k in range(6)])
    d.m._attempt_restore(7, d.slot)
    d.m._apply_pending_restores()       # the receive side applies it (R11)
    assert d.m._slots == {8: d.slot}
    assert d.slot.resequencer.cumulative_samples == 0
    d.got.clear()
    T1 = T0 + 50_000
    for seq, ts in enumerate([T1, T1 + N, T1 + 3 * N, T1 + 4 * N]):
        d.m._handle_datagram(_rtp(seq, ts, _vals(seq, ts), ssrc=8), now=1.0,
                             arrival=200.0 + (ts - T1) / RATE)
    d.stop()
    check_labels(d.got)
    for s, q in d.got:
        for g in q.batch_gaps:
            assert q.batch_start_sample <= g.position_samples
            assert (g.position_samples + g.duration_samples
                    <= q.batch_start_sample + len(s))


def test_assembler_resequencer_replaced_offsets_new_positions():
    asm = DeliveryAssembler(RATE, deliver_interval=1)
    q, got = StreamQuality(), []
    emit = lambda s, qq: got.append((s, qq))
    asm.add([np.ones(500, np.float32)], [], 0, q, emit)
    asm.resequencer_replaced()
    # The fresh resequencer counts from 0: its fill at its own 100 is the
    # stream's 600.
    from ka9q.resequencer import ZeroRun
    from tests.test_delivery_assembler import fill
    asm.add([np.ones(100, np.float32), ZeroRun(50, np.dtype(np.float32))],
            [fill(100, 50)], 500, q, emit)
    (g,) = got[-1][1].batch_gaps
    assert (g.position_samples, g.duration_samples) == (600, 50)


# ── R4: arrival comes from the kernel receive time ──

def test_kernel_receive_time_stamps_arrival():
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        rx.bind(("127.0.0.1", 0))
        rx.settimeout(2.0)
        stamped = enable_rx_timestamps(rx)
        tx.sendto(b"x" * 20, rx.getsockname())
        time.sleep(0.2)                         # the datagram waits queued
        before_read = time.monotonic()
        data, arrival = recv_stamped(rx, 8192, stamped)
        assert data == b"x" * 20
        if stamped:
            # The kernel stamp names when the datagram arrived, not when
            # we read it, in the time.monotonic() domain.
            assert before_read - 0.5 < arrival < before_read - 0.1
        else:
            assert abs(arrival - before_read) < 0.5
    finally:
        rx.close()
        tx.close()


def test_multistream_anchors_a_quality_replaced_behind_a_stale_mirror():
    """Fix round 1: _attempt_restore (monitor thread) clears
    slot.first_rtp_timestamp and then replaces slot.quality, while the
    receive thread's _route_output may store the OLD quality's anchor back
    into the mirror in between.  The interleaving leaves a fresh quality
    behind a non-None mirror; the next packet must still anchor the fresh
    quality, because the first-packet test reads the quality itself."""
    d = MultiDriver(deliver_interval=1)
    feed(d, [T0 + k * N for k in range(3)])
    assert d.slot.first_rtp_timestamp == T0
    # The race's outcome: restore swapped the quality, the stale store won.
    d.slot.quality = StreamQuality()
    d.slot.assembler = None
    assert d.slot.first_rtp_timestamp == T0
    T1 = T0 + 77_000
    d.send(0, T1, arrival=500.0)
    assert d.slot.quality.first_rtp_timestamp == T1
    d.send(1, T1 + N, arrival=500.0 + N / RATE)
    assert d.slot.first_rtp_timestamp == T1
    check_labels(d.got[-1:])


@pytest.mark.parametrize("make", DRIVERS)
@pytest.mark.parametrize("first", [b"", b"\x01\x02\x03"],
                         ids=["empty", "unparseable"])
def test_first_rtp_timestamp_names_the_first_delivered_sample(make, first):
    """Final review: a first packet whose payload is empty or unparseable
    delivers nothing, so it must not anchor first_rtp_timestamp:
    first_rtp_timestamp + total_samples_delivered names the next sample."""
    d = make(deliver_interval=1)
    bogus = _rtp(0, T0 - 50_000, [])[:12] + first
    if isinstance(d, MultiDriver):
        d.m._handle_datagram(bogus, now=1.0, arrival=99.0)
    else:
        d.rs._process_packet(bogus, arrival=99.0)
    feed(d, [T0 + k * N for k in range(1, 6)])
    d.stop()
    assert d.got
    assert d.quality.first_rtp_timestamp == T0 + N
    assert d.first_rtp == T0 + N
    check_labels(d.got)
