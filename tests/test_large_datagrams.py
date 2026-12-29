"""Every RTP receive loop must read a whole datagram, whatever its size.

radiod fills packets to the interface's MTU, 64 KiB on loopback, and the
kernel silently cuts a datagram to the size of the read.
"""
import socket
import struct

import pytest

from ka9q.multi_stream import MultiStream
from ka9q.rtp_recorder import RTPRecorder
from ka9q.stream import RadiodStream
from tests.test_resequencer_accounting import _channel

SIZES = (1452, 8192, 8193, 19212, 65487)     # the last is radiod's largest


@pytest.fixture
def pair():
    # Unix datagrams, because macOS caps a UDP send at 9216 bytes.
    rx, tx = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    tx.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 18)
    rx.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 18)
    rx.settimeout(2.0)
    yield rx, tx
    rx.close()
    tx.close()


def _packet(size):
    header = struct.pack("!BBHII", 0x80, 96, 1, 0, _channel().ssrc)
    return header + bytes(i % 251 for i in range(size - 12))


@pytest.mark.parametrize("size", SIZES)
def test_radiod_stream(pair, size):
    rx, tx = pair
    s = RadiodStream(_channel())
    s._socket, s._running, got = rx, True, []

    def take(data, arrival=None):
        got.append(data)
        s._running = False
    s._process_packet = take
    tx.send(_packet(size))
    s._receive_loop()
    assert got == [_packet(size)]


@pytest.mark.parametrize("size", SIZES)
def test_multi_stream(pair, size):
    rx, tx = pair
    m = MultiStream(control=None)
    m._socket, m._running, got = rx, True, []

    def take(data, now=None, arrival=None):
        got.append(data)
        m._running = False
    m._handle_datagram = take
    tx.send(_packet(size))
    m._receive_loop()
    assert got == [_packet(size)]


@pytest.mark.parametrize("size", SIZES)
def test_rtp_recorder(pair, size):
    rx, tx = pair
    got = []

    def take(header, payload, wallclock):
        got.append(payload)
        r.running = False
    r = RTPRecorder(_channel(), on_packet=take, pass_all_packets=True)
    r.socket, r.running = rx, True
    tx.send(_packet(size))
    r._receive_loop()
    assert got == [_packet(size)[12:]]
