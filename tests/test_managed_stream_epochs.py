"""ManagedStream carries epoch numbers across a restore (ruling R15).

ManagedStream replaces its RadiodStream after a drop.  The new stream must
continue the epoch count, and its first delivery must open epoch
`channel_recreated`, as the stream-break contract promises.  No socket and
no receive thread: RadiodStream's receive loop is stubbed out and packets
go in through _process_packet.
"""
import logging
from unittest.mock import MagicMock

import pytest

from ka9q.managed_stream import ManagedStream
from ka9q.stream import RadiodStream
from ka9q.stream_quality import EPOCH_CHANNEL_RECREATED, EPOCH_START
from tests.test_resequencer_accounting import N, RATE, T0, _channel, _rtp, _vals


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch):
    monkeypatch.setattr(RadiodStream, "_receive_loop", lambda self: None)
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


def _feed(stream, seq0, ts0, packets):
    for k in range(packets):
        stream._process_packet(_rtp(seq0 + k, ts0 + k * N,
                                    _vals(seq0 + k, ts0 + k * N)),
                               arrival=100.0 + k * N / RATE)


def test_managed_stream_continues_epochs_across_a_restore():
    control = MagicMock()
    control.ensure_channel.return_value = _channel()
    got = []
    ms = ManagedStream(control, frequency_hz=1e7, preset="usb",
                       sample_rate=RATE, samples_per_packet=N,
                       deliver_interval_packets=2,
                       on_samples=lambda s, q: got.append(q))
    ms._running = True
    ms._channel = control.ensure_channel()
    ms._start_stream()
    _feed(ms._stream, 0, T0, 6)
    ms._handle_stream_drop("test drop")
    before = [q.epoch for q in got]
    assert before and set(before) == {1}
    assert got[0].epoch_start and got[0].epoch_reason == EPOCH_START

    ms._attempt_restore()
    n_old = len(got)
    _feed(ms._stream, 5000, T0 + 10_000_000, 6)
    ms._running = False
    ms._stop_stream()

    after = got[n_old:]
    assert after, "the restored stream delivered nothing"
    assert after[0].epoch == 2
    assert after[0].epoch_start
    assert after[0].epoch_reason == EPOCH_CHANNEL_RECREATED
    assert all(q.epoch == 2 for q in after)
    assert not any(q.epoch_start for q in after[1:])
    # Its anchor names its own first sample.
    assert after[0].first_rtp_timestamp == T0 + 10_000_000
    assert after[0].delivered_rtp_start == T0 + 10_000_000


def test_a_fresh_start_opens_epoch_one():
    """stop() then start() again begins a new stream: epoch 1, `start`."""
    control = MagicMock()
    control.ensure_channel.return_value = _channel()
    got = []
    ms = ManagedStream(control, frequency_hz=1e7, preset="usb",
                       sample_rate=RATE, samples_per_packet=N,
                       deliver_interval_packets=2,
                       on_samples=lambda s, q: got.append(q))
    ms.start()
    _feed(ms._stream, 0, T0, 4)
    ms.stop()
    n_old = len(got)
    ms.start()
    _feed(ms._stream, 0, T0, 4)
    ms.stop()
    assert got[0].epoch == 1
    assert got[n_old].epoch == 1 and got[n_old].epoch_reason == EPOCH_START
