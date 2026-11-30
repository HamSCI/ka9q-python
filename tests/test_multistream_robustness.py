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
