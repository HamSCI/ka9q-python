"""MultiStream and RadiodStream on untrusted input, and stop()'s final
flush (final review of 3.31.0)."""
import logging
import socket

import numpy as np
import pytest

from ka9q.multi_stream import MultiStream, _ChannelSlot
from ka9q.resequencer import PacketResequencer
from ka9q.stream import RadiodStream
from ka9q.stream_quality import StreamQuality
from tests.test_resequencer_accounting import N, RATE, T0, _channel, _rtp, _vals


def _multi(on_samples, deliver_interval=10):
    m = MultiStream(control=None)
    slot = _ChannelSlot(
        channel_info=_channel(),
        resequencer=PacketResequencer(buffer_size=8, samples_per_packet=N,
                                      sample_rate=RATE),
        quality=StreamQuality(), on_samples=on_samples, sample_rate=RATE,
        deliver_interval=deliver_interval, frequency_hz=1e7, preset="usb",
        encoding=4, requested_encoding=4, is_iq=False,
        on_stream_dropped=None, on_stream_restored=None)
    m._slots = {7: slot}
    return m, slot


def test_stop_flushes_under_the_slot_lock():
    """stop()'s final flush runs on the caller's thread; it must hold the
    slot's lock, as the receive thread does for every delivery."""
    owned = []
    m, slot = _multi(lambda s, q: owned.append(slot.lock._is_owned()))
    for k in range(3):
        m._handle_datagram(_rtp(k, T0 + k * N, _vals(k, T0 + k * N)),
                           now=1.0, arrival=100.0 + k * N / RATE)
    assert owned == []                  # nothing delivered yet
    m._running = True
    m.stop()
    assert owned and all(owned), owned


class _FakeSocket:
    """Hands out `packets`, then stops the stream and times out."""

    def __init__(self, packets, stop):
        self.packets = list(packets)
        self.stop = stop

    def recvfrom(self, _n):
        if not self.packets:
            self.stop()
            raise socket.timeout()
        return self.packets.pop(0), ("239.1.2.3", 5004)

    def close(self):
        pass


def _packets(n):
    return [_rtp(k, T0 + k * N, _vals(k, T0 + k * N)) for k in range(n)]


def test_multistream_receive_loop_survives_an_unexpected_exception(caplog):
    """One bad datagram must not end the receive thread for every channel;
    the error is logged once per exception type per minute."""
    caplog.set_level(logging.ERROR, logger="ka9q.multi_stream")
    m, slot = _multi(None)
    calls = []

    def boom(*_a, **_k):
        calls.append(1)
        raise ValueError("forged datagram")

    m._handle_slot_packet = boom
    m._running = True
    m._rx_stamped = False
    m._socket = _FakeSocket(_packets(5), lambda: setattr(m, "_running", False))
    m._receive_loop()
    assert len(calls) == 5
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1, [r.getMessage() for r in errors]
    assert "ValueError" in errors[0].getMessage()
    assert "SSRC 7" in errors[0].getMessage()


def test_radiodstream_receive_errors_are_rate_limited(caplog):
    caplog.set_level(logging.ERROR, logger="ka9q.stream")
    rs = RadiodStream(_channel(), samples_per_packet=N)
    calls = []

    def boom(*_a, **_k):
        calls.append(1)
        raise ValueError("forged datagram")

    rs._process_packet = boom
    rs._running = True
    rs._rx_stamped = False
    rs._socket = _FakeSocket(_packets(5),
                             lambda: setattr(rs, "_running", False))
    rs._receive_loop()
    assert len(calls) == 5
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1, [r.getMessage() for r in errors]


def test_error_rate_limiter_counts_what_it_suppressed():
    from ka9q._ratelog import ErrorRateLimiter
    lim = ErrorRateLimiter(interval=60.0)
    assert lim.check(ValueError(), now=0.0) == 0
    assert lim.check(ValueError(), now=1.0) is None
    assert lim.check(KeyError(), now=2.0) == 0          # its own type
    assert lim.check(ValueError(), now=59.0) is None
    assert lim.check(ValueError(), now=60.0) == 2


def test_unknown_ssrcs_stay_bounded_and_log_once_each(caplog):
    caplog.set_level(logging.DEBUG, logger="ka9q.multi_stream")
    m, slot = _multi(None)
    for ssrc in range(100_000, 100_000 + 5000):
        m._handle_datagram(_rtp(0, T0, _vals(0, T0), ssrc=ssrc), now=1.0,
                           arrival=1.0)
    assert len(m._unknown_ssrcs) <= 1024
    caplog.clear()
    last = 100_000 + 4999                 # still in the set
    m._handle_datagram(_rtp(1, T0, _vals(1, T0), ssrc=last), now=1.0,
                       arrival=1.0)
    assert not [r for r in caplog.records if "unknown SSRC" in r.getMessage()]


def test_pending_gap_events_stay_bounded_under_empty_payloads(caplog):
    """RadiodStream turns each empty payload into a gap event that waits
    for the next delivery; a stream of nothing but empty payloads must not
    queue them without limit."""
    caplog.set_level(logging.WARNING, logger="ka9q._delivery")
    got = []
    rs = RadiodStream(_channel(), on_samples=lambda s, q: got.append(q),
                      samples_per_packet=N, deliver_interval_packets=1)
    for k in range(5000):
        rs._process_packet(_rtp(k, T0 + k * N, []), arrival=100.0)
    assert len(rs._assembler._gaps) <= 1024
    assert [r for r in caplog.records if "gap events" in r.getMessage()]
    # Real samples still deliver, carrying what was kept.
    for k in range(5000, 5004):
        rs._process_packet(_rtp(k, T0 + k * N, _vals(k, T0 + k * N)),
                           arrival=100.0 + (k - 5000) * N / RATE)
    rs._running = True
    rs.stop()
    assert got and len(got[-1].batch_gaps) <= 1024
    assert rs._assembler.gap_events_dropped == 5000 - 1024
