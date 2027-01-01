"""Every requested setting is checked against radiod's status.

FakeRadiod answers like ka9q-radio's radio_status.c: a command it cannot obey
keeps the old value and is never reported as an error.
"""
import logging
import socket
import struct
from unittest.mock import MagicMock, patch

import pytest

from ka9q.confirm import compare, requested, tag_and_ssrc, tlvs
from ka9q.control import (
    RadiodControl, encode_double, encode_eol, encode_float, encode_int,
    encode_socket, encode_string)
from ka9q.exceptions import SettingsRefusedError
from ka9q.types import CMD, Encoding, StatusType as T

SSRC = 4242


def _i(b):
    return int.from_bytes(b, "big")


def _f(b):
    return (struct.unpack(">d", b.rjust(8, b"\0")) if len(b) > 4
            else struct.unpack(">f", b.rjust(4, b"\0")))[0]


class FakeRadiod:
    """One channel, one two-way 'network'."""

    def __init__(self, float16=True, frontend_rate=64_800_000, drop=0, silent=False):
        self.float16, self.frontend_rate = float16, frontend_rate
        self.drop, self.silent = drop, silent      # drop: lose that many settings commands
        self.ch = dict(freq=0.0, preset="am", rate=12000, enc=Encoding.S16BE, agc=True,
                       gain=50.0, low=-5000.0, high=5000.0, headroom=-15.0, demod=0,
                       dest=("239.0.0.1", 5004), life=0, channels=1)
        self.replies, self.commands = [], []

    def sendto(self, pkt, addr):
        cmd = tlvs(pkt)
        self.commands.append(cmd)
        d = dict(cmd)
        if self.drop and len(cmd) > 2:
            self.drop -= 1
            return len(pkt)
        c = self.ch
        for t, v in cmd:
            if t == T.PRESET:
                c.update(preset=v.decode(), enc=Encoding.S16BE, low=-5000.0, high=5000.0)
        for t, v in cmd:
            if t == T.RADIO_FREQUENCY:
                c["freq"] = abs(_f(v))
            elif t == T.OUTPUT_SAMPRATE and 0 < _i(v) <= self.frontend_rate:
                c["rate"] = _i(v)
            elif t == T.OUTPUT_ENCODING:
                if _i(v) not in (Encoding.F16LE, Encoding.F16BE) or self.float16:
                    c["enc"] = _i(v)
            elif t == T.AGC_ENABLE:
                c["agc"] = bool(_i(v))
            elif t == T.GAIN:
                c["gain"], c["agc"] = _f(v), False
            elif t == T.HEADROOM:
                c["headroom"] = -abs(_f(v))
            elif t in (T.LOW_EDGE, T.HIGH_EDGE):
                half = c["rate"] / 2
                c["low" if t == T.LOW_EDGE else "high"] = max(-half, min(half, _f(v)))
            elif t == T.DEMOD_TYPE:
                c["demod"] = _i(v)
            elif t == T.LIFETIME:
                c["life"] = _i(v)
            elif t == T.OUTPUT_CHANNELS and _i(v) in (1, 2):
                c["channels"] = _i(v)
            elif t == T.OUTPUT_DATA_DEST_SOCKET:
                c["dest"] = (socket.inet_ntoa(v[:4]), _i(v[4:]))
        if c["low"] > c["high"]:
            c["low"], c["high"] = c["high"], c["low"]
        if not self.silent:
            self.replies.append(self.status(_i(d[T.COMMAND_TAG])))
        return len(pkt)

    def status(self, tag):
        c, b = self.ch, bytearray([0])
        encode_int(b, T.COMMAND_TAG, tag)
        encode_int(b, T.OUTPUT_SSRC, SSRC)
        encode_string(b, T.PRESET, c["preset"])
        encode_int(b, T.DEMOD_TYPE, c["demod"])
        encode_double(b, T.RADIO_FREQUENCY, c["freq"])
        encode_int(b, T.OUTPUT_SAMPRATE, c["rate"])
        encode_int(b, T.OUTPUT_ENCODING, c["enc"])
        encode_int(b, T.OUTPUT_CHANNELS, c["channels"])
        encode_int(b, T.AGC_ENABLE, c["agc"])
        encode_float(b, T.GAIN, c["gain"])
        encode_float(b, T.HEADROOM, c["headroom"])
        encode_float(b, T.LOW_EDGE, c["low"])
        encode_float(b, T.HIGH_EDGE, c["high"])
        encode_int(b, T.LIFETIME, max(c["life"] - 3, 0))       # it counts down
        encode_socket(b, T.OUTPUT_DATA_DEST_SOCKET, *c["dest"])
        encode_eol(b)
        return bytes(b)

    # the status socket
    def recv(self, n):
        if self.replies:
            return self.replies.pop(0)
        raise socket.timeout

    def recvfrom(self, n):
        return self.recv(n), ("10.0.0.1", 5006)

    def close(self):
        pass


def control(radiod, **kw):
    with patch("ka9q.control.RadiodControl._connect"):
        c = RadiodControl("radiod.local", confirm=True, **kw)
    c.socket, c.dest_addr = radiod, ("239.9.9.9", 5006)
    c._setup_status_listener = lambda: radiod
    c._drain_status_socket = lambda s: 0
    c._CONFIRM_TIMEOUT_S = 0.05
    return c


CREATE = dict(frequency_hz=10e6, preset="iq", sample_rate=12000, ssrc=SSRC,
              destination="239.1.2.3", gain=0.0)


def test_everything_honored():
    c = control(FakeRadiod())
    c.create_channel(**CREATE, encoding=Encoding.F16LE, low_edge=-5500, high_edge=5500,
                     lifetime=1500)
    conf = c.confirm_channel(SSRC, strict=True)
    assert conf.ok and not conf.unreported


def test_refused_f16_is_reported(caplog):
    c = control(FakeRadiod(float16=False))
    with caplog.at_level(logging.ERROR):
        c.create_channel(**CREATE, encoding=Encoding.F16LE)
    assert "OUTPUT_ENCODING" in caplog.text and "F16LE" in caplog.text
    with pytest.raises(SettingsRefusedError) as e:
        c.confirm_channel(SSRC, strict=True)
    [r] = e.value.confirmation.refused
    assert (r.name, r.requested, r.reported) == (
        "OUTPUT_ENCODING", f"F16LE({Encoding.F16LE})", f"S16BE({Encoding.S16BE})")


def test_refused_rate_and_clipped_filter():
    c = control(FakeRadiod(frontend_rate=20000))
    c.create_channel(**{**CREATE, "sample_rate": 24000}, low_edge=-9000, high_edge=9000)
    got = {r.name: r.reported for r in c.confirm_channel(SSRC).refused}
    assert got == {"OUTPUT_SAMPRATE": 12000, "LOW_EDGE": -6000, "HIGH_EDGE": 6000}


def test_a_dropped_command_is_sent_again():
    # radiod queues two commands per channel and drops the rest
    r = FakeRadiod()
    c = control(r)
    c.create_channel(**CREATE, encoding=Encoding.F32LE)
    r.ch["enc"] = Encoding.S16BE                      # as if the encoding command was lost
    assert c.confirm_channel(SSRC).ok
    assert r.ch["enc"] == Encoding.F32LE


def test_a_setter_checks_its_own_setting():
    r = FakeRadiod(float16=False)
    c = control(r)
    assert c.set_filter(SSRC, low_edge=-1000, high_edge=2000).ok
    conf = c.set_output_encoding(SSRC, Encoding.F16LE)
    assert [x.name for x in conf.refused] == ["OUTPUT_ENCODING"]
    assert c.set_agc(SSRC, True, headroom=10).ok      # radiod makes that -10


def test_a_setting_radiod_does_not_report_is_not_called_refused():
    conf = control(FakeRadiod()).set_opus_dtx(SSRC, True)
    assert conf.ok and conf.unreported == ["OPUS_DTX"]


def test_a_setter_survives_a_lost_command():
    r = FakeRadiod(drop=1)
    c = control(r)
    c._CONFIRM_TIMEOUT_S = 1.0
    assert c.set_frequency(SSRC, 7e6).ok
    assert r.ch["freq"] == 7e6


def test_agc_asked_for_with_a_gain_ends_up_on():
    # create_channel sends AGC_ENABLE, then GAIN, and GAIN turns the AGC off
    r = FakeRadiod()
    control(r).create_channel(**CREATE, agc_enable=1)
    assert r.ch["agc"] is True


def test_silence_warns_and_does_not_raise(caplog):
    c = control(FakeRadiod(silent=True))
    assert c.set_gain(SSRC, 3.0) is None
    assert "not confirmed" in caplog.text
    with pytest.raises(TimeoutError):
        c.confirm_channel(SSRC)


def test_confirm_off_only_sends():
    r = FakeRadiod()
    c = control(r)
    c.CONFIRM = False
    c.set_gain(SSRC, 3.0)
    assert len(r.commands) == 1


def test_a_new_preset_forgets_what_it_resets():
    c = control(FakeRadiod())
    c.create_channel(**CREATE, low_edge=-5500, high_edge=5500)
    c.set_preset(SSRC, "usb")
    assert T.LOW_EDGE not in c._requested[SSRC]
    assert T.RADIO_FREQUENCY in c._requested[SSRC]


def test_removed_channel_is_forgotten():
    c = control(FakeRadiod())
    c.create_channel(**CREATE)
    c.remove_channel(SSRC)
    assert SSRC not in c._requested


def _ensure(c, **kw):
    with patch("ka9q.control.allocate_ssrc", return_value=SSRC):
        return c.ensure_channel(frequency_hz=10e6, preset="iq", sample_rate=12000,
                                destination="239.1.2.3", timeout=1.0, **kw)


def _poll(radiod):
    from ka9q.discovery import ChannelInfo

    def poll(ssrc, **kw):
        c = radiod.ch
        if c["freq"] != 10e6:
            return None
        return ChannelInfo(ssrc=ssrc, preset=c["preset"], sample_rate=c["rate"],
                           frequency=c["freq"], snr=0.0, multicast_address=c["dest"][0],
                           port=5004, encoding=c["enc"])
    return poll


def test_ensure_channel_says_what_was_refused_without_waiting():
    r = FakeRadiod(float16=False)
    c = control(r)
    c.poll_channel = MagicMock(side_effect=_poll(r))
    info = _ensure(c, encoding=Encoding.F16LE)
    assert info.encoding == Encoding.S16BE            # what is on the wire
    assert [x.name for x in info.refused] == ["OUTPUT_ENCODING"]
    assert c.poll_channel.call_count == 2             # probe and verify, no settling


def test_ensure_channel_corrects_a_reused_channel():
    r = FakeRadiod()
    c = control(r)
    c.poll_channel = MagicMock(side_effect=_poll(r))
    assert _ensure(c, encoding=Encoding.F32LE).refused == ()
    r.ch.update(gain=20.0)                            # somebody changed it
    assert _ensure(c, encoding=Encoding.F32LE).refused == ()
    assert r.ch["gain"] == 0.0


def test_tune_reports_a_refusal():
    c = control(FakeRadiod(float16=False))
    with patch("select.select", return_value=([1], [], [])):
        st = c.tune(SSRC, frequency_hz=10e6, encoding=Encoding.F16LE)
    assert [x.name for x in st["refused"]] == ["OUTPUT_ENCODING"]


def test_reversed_edges_and_zero_values():
    cmd, st = bytearray([CMD]), bytearray([0])
    encode_double(cmd, T.LOW_EDGE, 3000.0)
    encode_double(cmd, T.HIGH_EDGE, 0.0)
    encode_int(cmd, T.AGC_ENABLE, 0)
    encode_eol(cmd)
    encode_float(st, T.LOW_EDGE, 0.0)
    encode_float(st, T.HIGH_EDGE, 3000.0)
    encode_int(st, T.AGC_ENABLE, 0)
    encode_eol(st)
    assert compare(1, requested(cmd), st).ok
    assert tag_and_ssrc(cmd) == (None, None)


def test_a_reused_channel_carries_a_time_pair_read_after_the_check():
    """The check takes about 0.3 s.  The pair read before it is that much old
    when ensure_channel() returns, and a caller that takes it as new reads
    0.3 s of error into every sample's time (AC0G-B4, 2026-12-31)."""
    r = FakeRadiod()
    c = control(r)
    order, poll = [], _poll(r)

    def timed_poll(ssrc, **kw):
        info = poll(ssrc, **kw)
        if info is not None:
            order.append("poll")
            info.update_anchor(1_000 + len(order), 2_000 + len(order))
        return info

    c.poll_channel = timed_poll
    _ensure(c)                                        # creates it
    order.clear()
    check = c._confirm_or_warn
    c._confirm_or_warn = lambda *a, **kw: (order.append("check"), check(*a, **kw))[1]
    info = _ensure(c)                                 # reuses it
    assert order == ["poll", "check", "poll"]
    assert info.get_anchor() == (1_003, 2_003)
    assert info.refused == ()


def test_a_reused_channel_survives_a_lost_second_reading():
    r = FakeRadiod()
    c = control(r)
    c.poll_channel = MagicMock(side_effect=_poll(r))
    _ensure(c)
    first = _poll(r)(SSRC)
    c.poll_channel = MagicMock(side_effect=[first, None])
    assert _ensure(c) is first                        # its pair's age stays honest
