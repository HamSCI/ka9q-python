"""MultiStream restore must re-send every creation-time setting (audit F1, P0).

_attempt_restore() used to call ensure_channel() with only 5 of the 10
identity/config fields captured at add_channel(); agc_enable/gain also feed
allocate_ssrc()'s hash, so a restore of a channel created with non-default
gain/AGC computed a *different SSRC* than the one being restored.  Asserted
at the RadiodControl.ensure_channel boundary, mirroring
tests/test_lifetime.py::TestMultiStreamLifetime.
"""
from unittest.mock import MagicMock

from ka9q.discovery import ChannelInfo
from ka9q.multi_stream import MultiStream

ADD_KWARGS = dict(
    frequency_hz=14_074_000.0,
    preset="usb",
    sample_rate=12000,
    encoding=4,          # F32LE requested
    agc_enable=1,
    gain=-10.0,
    low_edge=-250.0,
    high_edge=+250.0,
    kaiser_beta=11.0,
    lifetime=6000,
)


def _make_multi(ssrc=12345, granted_encoding=4):
    control = MagicMock()
    control.ensure_channel.return_value = ChannelInfo(
        ssrc=ssrc,
        preset="usb",
        sample_rate=12000,
        frequency=14_074_000.0,
        snr=0.0,
        multicast_address="239.1.2.3",
        port=5004,
        encoding=granted_encoding,
    )
    return MultiStream(control=control), control


def test_slot_stores_all_creation_settings():
    multi, _ = _make_multi()
    multi.add_channel(**ADD_KWARGS)
    slot = multi._slots[12345]
    assert slot.agc_enable == 1
    assert slot.gain == -10.0
    assert slot.low_edge == -250.0
    assert slot.high_edge == +250.0
    assert slot.kaiser_beta == 11.0
    assert slot.requested_encoding == 4
    assert slot.lifetime == 6000


def test_restore_resends_every_field_creation_sent():
    multi, control = _make_multi()
    multi.add_channel(**ADD_KWARGS)
    add_call = dict(control.ensure_channel.call_args.kwargs)
    add_call.pop("timeout")            # restore has no ACK-wait override
    slot = multi._slots[12345]
    slot.dropped = True
    control.ensure_channel.reset_mock()

    multi._attempt_restore(12345, slot)

    restore_call = dict(control.ensure_channel.call_args.kwargs)
    assert restore_call == add_call, (
        "restore must re-send exactly what add_channel sent "
        f"(symmetric difference of keys: {set(add_call) ^ set(restore_call)})"
    )


def test_restore_resends_requested_not_granted_encoding():
    # radiod downgraded F32(4) -> S16(1) at creation; the restore must
    # re-request 4 (what creation requested) so allocate_ssrc() computes
    # the same SSRC it computed at creation.
    multi, control = _make_multi(granted_encoding=1)
    multi.add_channel(**ADD_KWARGS)
    slot = multi._slots[12345]
    assert slot.encoding == 1              # granted encoding drives parsing
    slot.dropped = True
    control.ensure_channel.reset_mock()

    multi._attempt_restore(12345, slot)

    assert control.ensure_channel.call_args.kwargs["encoding"] == 4
    # and the slot keeps decoding with the (re-)granted wire encoding
    assert slot.encoding == 1


def _run_monitor_ticks(multi, ticks, monkeypatch):
    """Run the health monitor for ``ticks`` checks, with no real sleeping."""
    import ka9q.multi_stream as ms
    calls = {"n": 0}

    def fake_sleep(_s):
        calls["n"] += 1
        if calls["n"] > ticks + 1:          # the 10 s start-up sleep, then one per tick
            multi._running = False

    monkeypatch.setattr(ms.time, "sleep", fake_sleep)
    multi._running = True
    multi._health_monitor_loop()


def test_restore_restarts_the_silence_clock(monkeypatch):
    """A restore must not be undone by the silence it just ended.

    _attempt_restore() left last_packet_time at the last packet before the
    outage, so the very next check saw more than drop_timeout_sec of silence
    and dropped the channel again: during an outage longer than 15 s every
    client was reset, and radiod re-asked, once a second.
    """
    import time as _time
    multi, _ = _make_multi()
    dropped, restored = [], []
    multi.add_channel(**ADD_KWARGS,
                      on_stream_dropped=dropped.append,
                      on_stream_restored=restored.append)
    slot = multi._slots[12345]
    slot.last_packet_time = _time.time() - 60.0     # a minute of silence

    _run_monitor_ticks(multi, 3, monkeypatch)       # drop, restore, then one more check

    assert len(dropped) == 1, dropped
    assert len(restored) == 1
    assert not multi._slots[12345].dropped


def test_quiet_re_ask_fires_restored_when_the_encoding_changed():
    """R14: a quiet re-ask within one outage fires on_stream_restored when
    radiod grants a different encoding (and stays silent when nothing
    changed)."""
    multi, control = _make_multi(granted_encoding=4)
    restored = []
    multi.add_channel(**ADD_KWARGS, on_stream_restored=restored.append)
    slot = multi._slots[12345]
    # The outage's first restore has happened; a further drop is quiet.
    slot.restore_unconfirmed = True
    multi._handle_drop(12345, slot, "No packets")
    multi._attempt_restore(12345, slot, now=1.0)
    assert restored == []                       # nothing changed
    assert slot.pending_restore is None

    control.ensure_channel.return_value = ChannelInfo(
        ssrc=12345, preset="usb", sample_rate=12000,
        frequency=14_074_000.0, snr=0.0, multicast_address="239.1.2.3",
        port=5004, encoding=1)
    multi._handle_drop(12345, slot, "No packets")
    multi._attempt_restore(12345, slot, now=2.0)
    assert [ci.encoding for ci in restored] == [1]
    assert slot.pending_restore is not None


def test_set_channel_lifetime_accepts_the_ssrc_of_a_posted_restore():
    """on_stream_restored fires before the receive thread re-keys the slot;
    a client that refreshes the new SSRC from inside the callback must
    reach the slot all the same."""
    multi, control = _make_multi(ssrc=12345)
    seen = []

    def on_restored(ci):
        multi.set_channel_lifetime(ci.ssrc, 9000)
        seen.append(ci.ssrc)

    multi.add_channel(**ADD_KWARGS, on_stream_restored=on_restored)
    slot = multi._slots[12345]
    control.ensure_channel.return_value = ChannelInfo(
        ssrc=777, preset="usb", sample_rate=12000, frequency=14_074_000.0,
        snr=0.0, multicast_address="239.1.2.3", port=5004, encoding=4)
    slot.dropped = True
    multi._attempt_restore(12345, slot, now=1.0)

    assert seen == [777]
    assert 777 not in multi._slots              # not re-keyed yet
    control.set_channel_lifetime.assert_called_with(777, 9000)
    assert slot.lifetime == 9000
