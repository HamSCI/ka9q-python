"""MultiStream lifecycle (3.31 contract, Task 5).

The health monitor runs one pass per _health_check(now), with host times
passed in, so drops and restores happen at chosen moments.  A restore the
monitor posts takes effect when the receive side applies it
(_apply_pending_restores; the next datagram does so too, ruling R11).  Synthetic RTP
datagrams go in through _handle_datagram with explicit arrival times.
Every sample's value is its true RTP index + 1, so a zero marks a fill and
any delivered sample can be checked against its label.
"""
import dataclasses
import logging
import struct
import threading

import numpy as np
import pytest

from ka9q.multi_stream import MultiStream
from ka9q.stream_quality import EPOCH_CHANNEL_RECREATED, GapSource
from tests.test_resequencer_accounting import M32, N, RATE, T0, _channel, _rtp, _vals
from tests.test_streams_deliver_contract import check_labels

CAP = RATE                       # one second of samples
H0 = 1_000_000.0                 # host time (time.time() domain) of packet 0
A0 = 100.0                       # arrival time (monotonic domain) of packet 0


@pytest.fixture(autouse=True)
def _quiet():
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


class Control:
    """ensure_channel stub: answers with `channels` in turn (the last one
    repeats), and can run a probe while it is "on the network"."""

    def __init__(self, *channels):
        self.channels = list(channels) or [_channel()]
        self.calls = 0
        self.probe = None

    def ensure_channel(self, **kw):
        if self.probe is not None:
            self.probe()
        ch = self.channels[min(self.calls, len(self.channels) - 1)]
        self.calls += 1
        return ch


class Rig:
    def __init__(self, *restore_channels, deliver_interval=10):
        self.got, self.dropped, self.restored = [], [], []
        self.control = Control(_channel(), *restore_channels)
        self.m = MultiStream(control=self.control, drop_timeout_sec=15.0,
                             deliver_interval_packets=deliver_interval,
                             samples_per_packet=N, resequence_buffer_size=8)
        self.m.add_channel(
            frequency_hz=1e7, preset="usb", sample_rate=RATE, encoding=4,
            on_samples=lambda s, q: self.got.append((s.copy(), q)),
            on_stream_dropped=self.dropped.append,
            on_stream_restored=self.restored.append,
        )

    def restore(self, now):
        """One monitor pass, then the receive side applies what it posted."""
        self.m._health_check(now)
        self.m._apply_pending_restores()

    def slot(self, ssrc=7):
        return self.m._slots[ssrc]

    def send(self, seq, ts, ssrc=7, payload=None):
        """One packet whose host and arrival times follow its RTP clock."""
        t = (ts - T0) / RATE
        data = (_rtp(seq, ts, _vals(seq, ts), ssrc=ssrc) if payload is None
                else payload)
        self.m._handle_datagram(data, now=H0 + t, arrival=A0 + t)

    def stop(self):
        self.m._running = True
        self.m.stop()

    def samples(self):
        return sum(len(s) for s, _ in self.got)


def _fills(got):
    return [g for _, q in got for g in q.batch_gaps
            if g.source is GapSource.NETWORK_LOSS]


def test_outage_with_the_clock_intact_stays_one_epoch():
    """30 s of silence: drop at 15 s, restore on the same SSRC, and the
    packets come back 30 s further along the same RTP line, arriving 30 s
    later.  One drop, one restore, the 30 s filled in 1 s shares, epoch 1."""
    r = Rig(deliver_interval=1)
    G = 30 * RATE
    for k in range(6):
        r.send(k, T0 + k * N)
    last = H0 + 5 * N / RATE
    r.m._health_check(last + 16.0)                # drop
    r.m._health_check(last + 17.0)                # restore, same SSRC
    assert (len(r.dropped), len(r.restored)) == (1, 1)
    lost = G // N
    for k in range(6, 12):
        r.send(k + lost, T0 + k * N + G)
    r.stop()

    check_labels(r.got)
    assert all(q.epoch == 1 for _, q in r.got)
    assert all(len(s) <= CAP for s, _ in r.got)
    fills = _fills(r.got)
    assert sum(g.duration_samples for g in fills) == G
    assert len(fills) >= 30 and all(g.duration_samples <= CAP for g in fills)
    assert not any(g.source is GapSource.STREAM_INTERRUPTION
                   for _, q in r.got for g in q.batch_gaps)
    assert r.samples() == 12 * N + G


def test_a_new_ssrc_on_restore_opens_channel_recreated():
    new = dataclasses.replace(_channel(), ssrc=8)
    r = Rig(new, deliver_interval=1)
    for k in range(6):
        r.send(k, T0 + k * N)
    old_reseq = r.slot().resequencer
    r.m._handle_drop(7, r.slot(), "test")
    r.restore(H0 + 2.0)
    assert list(r.m._slots) == [8]
    assert r.slot(8).resequencer is not old_reseq
    before = len(r.got)
    T1 = T0 + 123_457
    for k in range(6):
        r.send(k, T1 + k * N, ssrc=8)
    r.stop()

    after = r.got[before:]
    assert after and after[0][1].epoch == 2
    assert after[0][1].epoch_reason == EPOCH_CHANNEL_RECREATED
    assert after[0][1].epoch_start
    assert all(q.epoch == 2 for _, q in after)
    assert all(q.epoch == 1 for _, q in r.got[:before])
    # Totals continue across the restore, and labels hold on both sides.
    assert r.slot(8).quality.total_samples_delivered == r.samples()
    check_labels(r.got[:before])
    check_labels(after)


def _s16_packet(seq, ts, ssrc=7):
    hdr = struct.pack("!BBHII", 0x80, 0, seq & 0xFFFF, ts % M32, ssrc)
    return hdr + np.full(N, 1000, dtype="<i2").tobytes()


def test_a_changed_encoding_on_restore_opens_channel_recreated():
    """Review Focus 3: same SSRC, but radiod grants S16 where the slot
    parsed F32.  The old resequencer must not continue."""
    s16 = dataclasses.replace(_channel(), encoding=1)
    r = Rig(s16, deliver_interval=1)
    for k in range(6):
        r.send(k, T0 + k * N)
    old_reseq = r.slot().resequencer
    r.m._handle_drop(7, r.slot(), "test")
    r.restore(H0 + 2.0)
    slot = r.slot()
    assert slot.encoding == 1
    assert slot.resequencer is not old_reseq
    before = len(r.got)
    for k in range(6, 12):
        ts = T0 + k * N
        r.send(k, ts, payload=_s16_packet(k, ts))
    r.stop()

    after = r.got[before:]
    assert after
    assert after[0][1].epoch == 2
    assert after[0][1].epoch_reason == EPOCH_CHANNEL_RECREATED
    assert all(np.allclose(s, 1000 / 32768) for s, _ in after)
    assert slot.quality.total_samples_delivered == r.samples()
    # The anchor re-bases onto the new line: labels continue from it.
    assert after[0][1].delivered_rtp_start == T0 + 6 * N
    pos = after[0][1].batch_start_sample
    for s, q in after:
        assert q.batch_start_sample == pos
        assert ((q.first_rtp_timestamp + q.total_samples_delivered - len(s))
                % M32 == q.delivered_rtp_start)
        pos += len(s)


def test_a_channel_that_never_starts_drops_once():
    r = Rig(dataclasses.replace(_channel(), ssrc=9, frequency=1.1e7))
    r.m._running = True                     # add_channel after start()
    r.m.add_channel(frequency_hz=1.1e7, preset="usb", sample_rate=RATE,
                    encoding=4, on_stream_dropped=r.dropped.append,
                    on_stream_restored=r.restored.append)
    r.m._running = False
    r.m._slots.pop(7)                       # keep only the new channel
    slot = r.slot(9)
    assert slot.watch_since > 0
    t0 = slot.watch_since
    r.m._health_check(t0 + 10.0)
    assert r.dropped == []
    r.m._health_check(t0 + 16.0)
    assert len(r.dropped) == 1 and r.dropped[0].startswith("No first packet for")
    r.m._health_check(t0 + 17.0)            # restores like any other
    assert len(r.restored) == 1
    for dt in (18.0, 20.0, 25.0, 31.0):
        r.m._health_check(t0 + dt)
    assert len(r.dropped) == 1
    assert len(r.restored) == 1


def test_the_pending_batch_is_delivered_not_discarded_on_restore():
    r = Rig(deliver_interval=100)
    for k in range(6):
        r.send(k, T0 + k * N)
    assert r.got == []                      # all of it still pending
    pending = r.slot().delivery()._buffered
    assert pending > 0
    r.m._handle_drop(7, r.slot(), "test")
    seen_at_restore = []
    r.slot().on_stream_restored = lambda ci: seen_at_restore.append(r.samples())
    r.m._health_check(H0 + 2.0)
    # restored fires on ensure_channel success; the batch goes out when the
    # receive side applies the restore, not on the monitor thread.
    assert seen_at_restore == [0]
    assert r.got == []
    r.m._apply_pending_restores()
    assert r.samples() == pending
    assert r.got[0][1].epoch == 1
    check_labels(r.got)


def test_packets_between_drop_and_restore_are_delivered_once():
    """Review Focus 5: the receive loop ignores slot.dropped, so packets
    keep coming between the drop and the restore.  Every sample arrives
    exactly once, in order, in one epoch."""
    r = Rig(deliver_interval=3)
    for k in range(10):
        r.send(k, T0 + k * N)
    r.m._handle_drop(7, r.slot(), "test")
    for k in range(10, 20):
        r.send(k, T0 + k * N)
    r.m._health_check(H0 + 20 * N / RATE + 1.0)
    assert len(r.restored) == 1
    for k in range(20, 30):
        r.send(k, T0 + k * N)
    r.stop()

    got = np.concatenate([s for s, _ in r.got])
    assert np.array_equal(got, np.arange(T0, T0 + 30 * N) + 1.0)
    assert all(q.epoch == 1 for _, q in r.got)
    check_labels(r.got)


# ── R10: the restore's swap is atomic with the receive path ──

def _held_elsewhere(lock):
    """True when another thread holds `lock`."""
    out = []

    def probe():
        got = lock.acquire(blocking=False)
        if got:
            lock.release()
        out.append(got)

    t = threading.Thread(target=probe)
    t.start()
    t.join()
    return not out[0]


def test_restore_holds_no_lock_over_ensure_channel_or_callbacks():
    r = Rig(deliver_interval=100)
    for k in range(6):
        r.send(k, T0 + k * N)
    slot = r.slot()
    held = {}
    r.control.probe = lambda: held.setdefault("ensure", _held_elsewhere(slot.lock))
    slot.on_stream_restored = lambda ci: held.setdefault(
        "restored", _held_elsewhere(slot.lock))
    r.m._handle_drop(7, slot, "test")
    r.m._health_check(H0 + 2.0)
    assert held == {"ensure": False, "restored": False}


def test_applying_a_restore_waits_for_the_slot_lock():
    """While a packet holds the slot's lock, the apply waits before it
    flushes and swaps."""
    new = dataclasses.replace(_channel(), ssrc=8)
    r = Rig(new, deliver_interval=100)
    for k in range(6):
        r.send(k, T0 + k * N)
    slot = r.slot()
    old = slot.resequencer
    r.m._handle_drop(7, slot, "test")
    r.m._health_check(H0 + 2.0)                 # posts the restore
    assert slot.resequencer is old and r.got == []
    slot.lock.acquire()
    t = threading.Thread(target=r.m._apply_pending_restores)
    t.start()
    t.join(0.2)
    try:
        assert t.is_alive()
        assert slot.resequencer is old and r.got == []
    finally:
        slot.lock.release()
    t.join(5.0)
    assert slot.resequencer is not old and r.got


# ── R11: on_samples runs only on the receive side ──

def test_on_samples_never_runs_on_the_monitor_thread():
    """The monitor posts the restore and fires on_stream_restored; the
    flush, the swap and every on_samples call happen on the thread that
    applies it (the receive thread)."""
    new = dataclasses.replace(_channel(), ssrc=8)
    r = Rig(new, deliver_interval=100)
    threads, restored_on = [], []
    r.slot().on_samples = lambda s, q: (
        threads.append(threading.current_thread().name),
        r.got.append((s.copy(), q)))
    r.slot().on_stream_restored = lambda ci: restored_on.append(
        threading.current_thread().name)
    for k in range(6):
        r.send(k, T0 + k * N)
    r.m._handle_drop(7, r.slot(), "test")

    monitor = threading.Thread(target=r.m._health_check, args=(H0 + 2.0,),
                               name="MultiStream-Health")
    monitor.start()
    monitor.join(5.0)
    assert restored_on == ["MultiStream-Health"]
    assert threads == [] and r.got == []

    def receive():
        r.m._apply_pending_restores()
        T1 = T0 + 123_457
        for k in range(150):
            r.send(k, T1 + k * N, ssrc=8)       # a packet on the new SSRC

    rx = threading.Thread(target=receive, name="MultiStream-Recv")
    rx.start()
    rx.join(5.0)
    assert threads and set(threads) == {"MultiStream-Recv"}
    assert r.got[-1][1].epoch_reason == EPOCH_CHANNEL_RECREATED


def test_a_packet_on_the_new_ssrc_applies_the_posted_restore():
    """Before the apply, the slot sits under its old SSRC; the first
    datagram on the new SSRC applies the restore and finds the slot."""
    new = dataclasses.replace(_channel(), ssrc=8)
    r = Rig(new, deliver_interval=1)
    for k in range(6):
        r.send(k, T0 + k * N)
    r.m._handle_drop(7, r.slot(), "test")
    r.m._health_check(H0 + 2.0)
    assert list(r.m._slots) == [7]              # posted, not applied
    T1 = T0 + 123_457
    for k in range(6):
        r.send(k, T1 + k * N, ssrc=8)
    assert list(r.m._slots) == [8]
    assert r.slot(8).quality.rtp_packets_received == 12
    assert 8 not in r.m._unknown_ssrcs
    assert r.got[-1][1].epoch == 2
