"""
Kernel receive times for RTP datagrams.

The resequencer judges whether a long forward RTP gap is plausible by
comparing it with the time that passed between the packets either side of
it (RTPPacket.arrival).  A user-space clock read after recv() measures when
the reader got round to the packet, not when it arrived: a reader stall
queues the pre-gap packets in the socket buffer, and recv() then returns
them within milliseconds of the post-gap packets, so a real gap looks
implausible and opens a needless epoch.  The kernel stamps each datagram as
it arrives (SO_TIMESTAMPNS); this module asks for that stamp and returns it
in the time.monotonic() domain.  Where the option is unavailable, arrival
falls back to time.monotonic() at read.

Arrival only judges a gap; it never labels a sample.
"""

import platform
import socket
import struct
import sys
import time
from typing import Optional, Tuple

# The socket module does not export SO_TIMESTAMPNS.  Its Linux value is 35
# (SO_TIMESTAMPNS_OLD, asm-generic) on the architectures listed; alpha,
# parisc and sparc number it differently, so they fall back.
_SO_TIMESTAMPNS = getattr(socket, "SO_TIMESTAMPNS", 35)
_SCM_TIMESTAMPNS = _SO_TIMESTAMPNS
_GENERIC_ARCH = ("x86_64", "i386", "i486", "i586", "i686", "aarch64",
                 "arm", "riscv", "ppc", "s390", "loongarch")
# struct timespec: (time_t tv_sec, long tv_nsec), native.
_TIMESPEC_FORMATS = {16: "=qq", 8: "=ii"}
_ANCBUF = socket.CMSG_SPACE(16) if hasattr(socket, "CMSG_SPACE") else 0

# The largest UDP datagram there can be.  radiod fills a packet up to the
# interface's MTU, which on loopback (channels with ttl = 0) is 64 KiB, and
# the kernel silently cuts a datagram to the size of the read: read less
# than this and a high-rate channel arrives damaged or not at all.
MAX_DATAGRAM = 65535


def enable_rx_timestamps(sock: socket.socket) -> bool:
    """Ask the kernel to stamp every datagram this socket receives.
    Returns True when the option took; then read with recv_stamped(...,
    True)."""
    if not sys.platform.startswith("linux") or not _ANCBUF:
        return False
    if not platform.machine().lower().startswith(_GENERIC_ARCH):
        return False
    try:
        sock.setsockopt(socket.SOL_SOCKET, _SO_TIMESTAMPNS, 1)
    except OSError:
        return False
    return True


def _kernel_arrival(ancdata) -> Optional[float]:
    """The SCM_TIMESTAMPNS stamp in ancdata, moved into the
    time.monotonic() domain; None when absent."""
    for level, kind, payload in ancdata:
        if level != socket.SOL_SOCKET or kind != _SCM_TIMESTAMPNS:
            continue
        fmt = _TIMESPEC_FORMATS.get(len(payload))
        if fmt is None:
            return None
        sec, nsec = struct.unpack(fmt, payload)
        # The stamp reads CLOCK_REALTIME.  Converting with the offset
        # between the two clocks now keeps differences between stamps
        # correct across a host clock step, except for a datagram that
        # was already queued when the step happened.
        return sec + nsec * 1e-9 - (time.time() - time.monotonic())
    return None


def recv_stamped(sock: socket.socket, bufsize: int,
                 stamped: bool) -> Tuple[bytes, float]:
    """One datagram and its arrival time (time.monotonic() seconds).

    With `stamped` (enable_rx_timestamps succeeded) the arrival is the
    kernel's receive time; otherwise, or when a datagram carries no stamp,
    it is time.monotonic() at read.  Raises what recv/recvmsg raise
    (socket.timeout, OSError)."""
    if stamped:
        data, ancdata, _flags, _addr = sock.recvmsg(bufsize, _ANCBUF)
        arrival = _kernel_arrival(ancdata)
        if arrival is None:
            arrival = time.monotonic()
        return data, arrival
    data, _addr = sock.recvfrom(bufsize)
    return data, time.monotonic()
