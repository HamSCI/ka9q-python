"""Two radiods on one host: a status names its radiod, so read that name.

A status socket is bound to 0.0.0.0:5006, so Linux hands it every group any
socket on the host joined.  It has to stay that way: radiod sends its steady
per-channel status to each channel's DATA group, and the listener joins only
the status group.  But the other radiod's status comes in too.

KFS-NW runs two radiods.  Asked about a channel number it does not serve,
one answers "0 Hz", with its own RTP/GPS pair, and 53 of the other's channel
numbers were answered that way on 2026-12-16.  The listener matched on the
number alone and took the pair.  The radiods had started 6,750 s apart, so
nine channels looked for slots 6,750 s in the future and decoded nothing.
"""

import socket
import time
from types import SimpleNamespace
from unittest import mock

from ka9q import control as control_mod
from ka9q import discovery
from ka9q.control import (RadiodControl, decode_status_dict, encode_double,
                          encode_eol, encode_int)
from ka9q.discovery import ChannelInfo
from ka9q.spectrum_stream import SpectrumStream
from ka9q.status_listener import StatusListener
from ka9q.types import StatusType

OWN, FOREIGN, DATA = "239.19.208.18", "239.3.75.61", "239.91.151.246"
SSRC = 366346810
OWN_PAIR = (1481460470161408871, 193171904)
FOREIGN_PAIR = (1481460468493715385, 112139984)


def packet(radiod, pair, frequency=14.08e6, ssrc=SSRC):
    pkt = bytearray([0])
    encode_int(pkt, StatusType.GPS_TIME, pair[0])
    if radiod is not None:
        pkt += bytes([StatusType.STATUS_DEST_SOCKET, 6]) + socket.inet_aton(radiod) + b"\x13\x8e"
    encode_int(pkt, StatusType.OUTPUT_SSRC, ssrc)
    encode_int(pkt, StatusType.OUTPUT_SAMPRATE, 12000)
    encode_int(pkt, StatusType.RTP_TIMESNAP, pair[1])
    encode_double(pkt, StatusType.RADIO_FREQUENCY, frequency)
    encode_eol(pkt)
    return bytes(pkt)


def test_the_decoder_reports_the_radiod():
    assert decode_status_dict(packet(OWN, OWN_PAIR))["status_dest"] == OWN


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("0.0.0.0", 0))
        return s.getsockname()[1]


def _listen(*packets):
    """The pair a running StatusListener holds after ``packets`` arrive."""
    port = _free_port()
    ci = ChannelInfo(ssrc=SSRC, preset="usb", sample_rate=12000, frequency=14.08e6,
                     snr=0.0, multicast_address=DATA, port=5004)
    lst = StatusListener(OWN, status_port=port)
    lst.register_channel(ci)
    lst.start()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx:
            for p in packets:
                tx.sendto(p, ("127.0.0.1", port))
            end = time.monotonic() + 3
            while lst.stats.packets_received < len(packets) and time.monotonic() < end:
                time.sleep(0.01)
            time.sleep(0.05)
        assert lst.stats.packets_received == len(packets)
    finally:
        lst.stop()
    return ci.get_anchor(), lst.stats


def test_the_listener_takes_its_own_radiods_pair():
    assert _listen(packet(OWN, OWN_PAIR))[0] == OWN_PAIR


def test_the_listener_refuses_another_radiods_pair():
    pair, stats = _listen(packet(OWN, OWN_PAIR), packet(FOREIGN, FOREIGN_PAIR, 0.0))
    assert pair == OWN_PAIR
    assert stats.foreign_packets == 1


def test_the_listener_takes_a_status_that_names_no_radiod():
    assert _listen(packet(None, OWN_PAIR))[0] == OWN_PAIR


class _Replies:
    def __init__(self, replies):
        self.replies = list(replies)

    def __getattr__(self, name):
        return lambda *a, **k: None

    def recvfrom(self, _n):
        if self.replies:
            return self.replies.pop(0), (OWN, 5006)
        time.sleep(0.01)
        raise OSError("nothing more")


def _ready(r, w, x, t=None):
    return list(r), [], []


def test_poll_channel_waits_for_its_own_radiod():
    c = RadiodControl.__new__(RadiodControl)
    c.status_address = "radio.local"
    c.metrics = SimpleNamespace(status_received=0)
    sock = _Replies([packet(FOREIGN, FOREIGN_PAIR, 0.0), packet(OWN, OWN_PAIR)])
    with mock.patch.object(control_mod, "resolve_multicast_address", return_value=OWN), \
            mock.patch.object(discovery, "_create_status_listener_socket", return_value=sock), \
            mock.patch.object(control_mod.select, "select", side_effect=_ready):
        ci = c.poll_channel(SSRC, timeout=0.3, allow_idle=True)
    assert ci.get_anchor() == OWN_PAIR


def test_discovery_lists_only_its_own_radiods_channels():
    sock = _Replies([packet(OWN, OWN_PAIR), packet(FOREIGN, FOREIGN_PAIR, 7.074e6, ssrc=99)])
    fake = SimpleNamespace(_decode_status_response=decode_status_dict, close=lambda: None)
    with mock.patch.object(discovery, "resolve_multicast_address", return_value=OWN), \
            mock.patch.object(discovery, "_create_status_listener_socket", return_value=sock), \
            mock.patch.object(control_mod, "RadiodControl", return_value=fake), \
            mock.patch("select.select", side_effect=_ready):
        got = discovery.discover_channels_native("radio.local", listen_duration=0.2)
    assert list(got) == [SSRC]


def test_listen_status_hears_only_its_own_radiod():
    c = RadiodControl.__new__(RadiodControl)
    c.status_mcast_addr = OWN
    sock, got = _Replies([packet(FOREIGN, FOREIGN_PAIR), packet(OWN, OWN_PAIR)]), []
    c._setup_status_listener = lambda: sock

    def sel(r, w, x, t=None):
        return (list(r) if sock.replies else []), [], []
    with mock.patch("select.select", side_effect=sel):
        c.listen_status(got.append, duration=0.1)
    assert [st.rtp_timesnap for st in got] == [OWN_PAIR[1]]


def test_the_spectrum_stream_takes_only_its_own_radiods_bins():
    got = []
    sock = _Replies([b"foreign", b"own"])

    def status(buf):
        dest = FOREIGN if buf == b"foreign" else OWN
        return SimpleNamespace(ssrc=SSRC, status_dest_socket={"address": dest},
                               spectrum=SimpleNamespace(bin_data=[1.0], bin_byte_data=None),
                               tag=buf)
    s = SpectrumStream.__new__(SpectrumStream)
    s._sock, s._ssrc, s._running, s._frames_received = sock, SSRC, True, 0
    s._control = SimpleNamespace(status_mcast_addr=OWN)

    def deliver(st):
        got.append(st.tag)
        s._running = False
    s._on_spectrum = deliver
    with mock.patch("ka9q.spectrum_stream.decode_status_packet", status), \
            mock.patch("ka9q.spectrum_stream.select.select", side_effect=_ready):
        s._recv_loop()
    assert got == [b"own"]
