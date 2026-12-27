"""
Audio monitor: hear every stream a radiod sends, mixed into one output.

The Python counterpart of ka9q-radio's ``monitor``.  It creates and changes
no channel, so it cannot disturb a working station.  (``ka9q listen -f`` asks a radiod for a channel;
:mod:`ka9q.monitor` is something else again, a watchdog that restores
channels.)

Two ways in:

* **By radiod** (``host``).  Every few seconds the monitor asks the radiod to
  describe its channels, with the request ka9q-radio's ``control`` uses to
  list them.  It reads each channel and touches none: radiod does not even
  extend their lifetimes.  The answers name every channel and the multicast
  group its audio goes to.  Sessions start muted, and the
  monitor joins a session's group only while something on it plays.  Muting
  therefore stops the traffic, not only the sound: watching a hundred
  channels costs no more network than their status packets.  Channels that
  radiod keeps on its own host (TTL 0) appear only there.
* **By group** (``groups``).  Join these audio groups and play whatever
  arrives, as the native ``monitor`` does.  radiod sends each channel's
  status to its audio group too, on port 5006, which supplies the frequency
  and the sample format.

One receive thread parses and decodes packets.  Each playing session keeps
a playout buffer at the mix rate; :meth:`AudioMonitor.read` sums them for
whoever pulls (the sound card's callback, or :class:`ClockedPull`).
"""

from __future__ import annotations

import logging
import math
import random
import selectors
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Tuple

import numpy as np

from ._multicast import is_foreign_status, join_multicast_all_interfaces
from .control import encode_eol, encode_int
from .listen import AutoGain, BLOCK_SEC, PlayoutBuffer, Resampler, is_opus, to_frames
from .rtp_recorder import parse_rtp_header
from .status import ChannelStatus, decode_status_packet
from .stream import OpusDecoder, _derive_is_iq, parse_rtp_samples
from .types import DemodType, Encoding, StatusType
from .utils import resolve_multicast_address

logger = logging.getLogger(__name__)

RTP_PORT = 5004
STATUS_PORT = 5006
MIX_RATE = 48000
OPUS_PT = 111            # radiod's payload type for Opus (ka9q-radio rtp.h)
OPUS_CLOCK = 48000       # RFC 7587: Opus RTP timestamps always run at 48 kHz

# A forward gap this long or shorter, with packets missing, fills with
# silence so later audio keeps its place.  A longer one starts afresh.
MAX_FILL_SEC = 0.5
# This many "late" packets in a row mean the sender restarted its count.
RESTART_RUN = 10
POLL_SEC = 3.0           # how often to ask a radiod for its channels' status
ACTIVE_SEC = 0.5         # audio this recent counts as "now"
FORGET_SEC = 120.0       # drop a session unheard and unannounced for this long
DEFAULT_LABEL_FILE = Path("/usr/local/share/ka9q-radio/id.txt")


class SessionKey(NamedTuple):
    group: str
    port: int
    source: str
    ssrc: int


class Format(NamedTuple):
    """Everything needed to turn a session's payloads into frames."""
    encoding: int
    channels: int
    rate: int
    is_iq: bool


def rtp_payload(data: bytes, header) -> bytes:
    """The payload of an RTP packet, past CSRCs and extension, less padding."""
    start = 12 + 4 * header.csrc_count
    if header.extension:
        if len(data) < start + 4:
            return b""
        start += 4 + 4 * struct.unpack_from("!H", data, start + 2)[0]
    end = len(data)
    if header.padding and end > start:
        end -= data[-1]
    return data[start:end] if end > start else b""


def load_labels(path) -> Dict[int, str]:
    """Names for frequencies, keyed by whole Hz.

    Reads ka9q-radio's ``id.txt`` (``146.970M [tone] Name``) and Phil Karn's
    web-monitor form (``146.970 MHz = Name``), in any mix.  Lines that fit
    neither are skipped.
    """
    units = {"": 1.0, "hz": 1.0, "k": 1e3, "khz": 1e3, "m": 1e6, "mhz": 1e6,
             "g": 1e9, "ghz": 1e9}

    def hertz(text: str) -> Optional[int]:
        text = text.replace(" ", "")
        digits = text.rstrip("GHKMZghkmz")
        try:
            value = float(digits) * units[text[len(digits):].lower()]
        except (ValueError, KeyError):
            return None
        return int(round(value)) if math.isfinite(value) and value > 0 else None

    labels: Dict[int, str] = {}
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        left, eq, right = line.partition("=")
        if eq and hertz(left) is not None:
            hz, name = hertz(left), right.strip()
        else:
            words = line.split()
            hz = hertz(words[0])
            rest = words[1:]
            if len(rest) > 1:
                try:                       # an optional CTCSS tone
                    float(rest[0])
                    rest = rest[1:]
                except ValueError:
                    pass
            name = " ".join(rest)
        if hz is not None and name:
            labels[hz] = name
    return labels


class Session:
    """One stream: what radiod says about it, and its audio while it plays."""

    def __init__(self, key: SessionKey, mix_rate: int = MIX_RATE,
                 playout_s: float = 0.1, gain_db: Optional[float] = None,
                 muted: bool = False):
        self.key = key
        self.mix_rate = mix_rate
        self.muted = muted
        self.playout_s = playout_s
        self.volume_db = 0.0             # the operator's own adjustment
        self.pan = 0.0                   # -1 left .. +1 right
        self.fixed_gain_db = gain_db     # None: automatic
        self.status: Optional[ChannelStatus] = None
        self.label = ""
        self.format: Optional[Format] = None
        self.error = ""                  # why this one cannot play
        self.chosen = False              # play_filter has picked it once

        self.packets = 0
        self.lost = 0
        self.late = 0
        self.active_s = 0.0              # audio received while playing
        self.last_audio = 0.0            # monotonic time of the last RTP packet
        self.last_status = 0.0
        self.created = time.monotonic()
        self.level_dbfs = -math.inf
        self.gain_db = 0.0

        self.buffer: Optional[PlayoutBuffer] = None
        self._seq: Optional[int] = None
        self._next_ts = 0
        self._late_run = 0
        self._auto = AutoGain()
        self._opus: Optional[OpusDecoder] = None
        self._resampler: Optional[Resampler] = None

    # -- what to show ------------------------------------------------------

    @property
    def frequency(self) -> Optional[float]:
        return self.status.frequency if self.status else None

    @property
    def active(self) -> bool:
        return time.monotonic() - self.last_audio < ACTIVE_SEC

    @property
    def queued_s(self) -> float:
        buffer = self.buffer
        return buffer.queued / self.mix_rate if buffer is not None else 0.0

    # -- status ------------------------------------------------------------

    def on_status(self, st: ChannelStatus, now: float) -> None:
        if st.frequency is None and self.status is not None:
            st.frequency = self.status.frequency
        self.status = st
        self.last_status = now
        demod = st.demod_type
        if demod in (int(DemodType.SPECT_DEMOD), int(DemodType.SPECT2_DEMOD)):
            self._refuse("spectrum, not audio")
            return
        if st.output_encoding == int(Encoding.AX25):
            self._refuse("AX.25 frames, not audio")
            return
        if st.output_encoding is None or not st.output_samprate:
            return
        channels = st.output_channels or 1
        self._set_format(Format(int(st.output_encoding), channels,
                                int(st.output_samprate),
                                _derive_is_iq(demod, channels, st.preset)))

    def _refuse(self, why: str) -> None:
        self.error = why
        self.format = None

    def _set_format(self, fmt: Format) -> None:
        if fmt == self.format:
            return
        self.error = ""
        self.format = fmt
        self._opus = self._resampler = None
        self.restart()

    # -- control -----------------------------------------------------------

    def set_muted(self, muted: bool) -> None:
        if muted != self.muted:
            self.muted = muted
            self.restart()

    def set_playout(self, seconds: float) -> None:
        self.playout_s = min(max(seconds, 0.02), 0.9)
        self.restart()

    def restart(self) -> None:
        """Forget queued audio and the packet count; the next packet starts afresh."""
        self.buffer = None
        self._seq = None
        self._late_run = 0

    # -- audio in ----------------------------------------------------------

    def on_packet(self, header, payload: bytes, now: float) -> None:
        self.packets += 1
        self.last_audio = now
        if self.muted or self.error or not payload:
            self._seq = None
            return
        if self.format is None:
            if header.payload_type != OPUS_PT:
                return                    # wait for status to name the format
            self._set_format(Format(int(Encoding.OPUS), 2, OPUS_CLOCK, False))
        fmt = self.format

        # Another thread may mute or restart this session at any moment, so
        # work on local copies of what restart() clears.
        fill, seq = 0, self._seq
        if seq is not None:
            ahead = (header.sequence - seq) & 0xFFFF
            if ahead == 0 or ahead >= 0x8000:
                self.late += 1
                self._late_run += 1
                if self._late_run < RESTART_RUN:
                    return
                self.restart()
            else:
                self.lost += ahead - 1
                clock = OPUS_CLOCK if is_opus(fmt.encoding) else fmt.rate
                gap = ((header.timestamp - self._next_ts + 0x80000000)
                       & 0xFFFFFFFF) - 0x80000000
                if gap:
                    if ahead > 1 and 0 < gap <= MAX_FILL_SEC * clock:
                        fill = int(round(gap * self.mix_rate / clock))
                    else:
                        # The squelch closed, or the count jumped.  What still
                        # waits in the buffer belongs before the pause.
                        self._after_pause()
        self._late_run = 0

        try:
            frames = self._decode(payload)
        except RuntimeError as exc:       # a missing package: say so once
            self._refuse(str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - one bad packet, not the monitor
            logger.debug("SSRC %s: undecodable packet: %s", header.ssrc, exc)
            return
        if frames is None or not len(frames):
            return
        rate = OPUS_CLOCK if is_opus(fmt.encoding) else fmt.rate
        self._seq = header.sequence
        self._next_ts = (header.timestamp + len(frames)) & 0xFFFFFFFF
        self.active_s += len(frames) / rate

        out = self._condition(frames, rate)
        buffer = self.buffer
        if buffer is None:
            buffer = self.buffer = PlayoutBuffer(self.mix_rate, 2, self.playout_s,
                                                 max(1.0, self.playout_s + 0.5))
        if fill:
            buffer.write(np.zeros((fill, 2), dtype=np.float32))
        buffer.write(out)

    def _after_pause(self) -> None:
        buffer = self.buffer
        if buffer is not None and not buffer.primed:
            self.buffer = None            # a scrap too short ever to have played
        self._resampler = None

    def _decode(self, payload: bytes) -> Optional[np.ndarray]:
        fmt = self.format
        if is_opus(fmt.encoding):
            if self._opus is None:
                # An Opus decoder makes any stream 48 kHz stereo.
                self._opus = OpusDecoder(OPUS_CLOCK, 2)
            return to_frames(self._opus.decode(payload), 2)
        samples = parse_rtp_samples(payload, fmt.encoding, fmt.is_iq)
        return None if samples is None else to_frames(samples, fmt.channels)

    def _condition(self, frames: np.ndarray, rate: int) -> np.ndarray:
        """Level, resample and widen to stereo."""
        rms = math.sqrt(float(np.mean(np.square(frames, dtype=np.float64))))
        if not math.isfinite(rms):
            frames, rms = np.zeros_like(frames), 0.0
        db = 20 * math.log10(rms) if rms > 0 else -math.inf
        if math.isinf(self.level_dbfs) or math.isinf(db):
            self.level_dbfs = db
        else:
            self.level_dbfs += 0.3 * (db - self.level_dbfs)
        if self.fixed_gain_db is None:
            self.gain_db = self._auto.gain_for(
                rms, float(np.max(np.abs(frames))), len(frames) / rate)
        else:
            self.gain_db = self.fixed_gain_db
        frames = frames * np.float32(10.0 ** (self.gain_db / 20.0))
        if rate != self.mix_rate:
            if self._resampler is None:
                self._resampler = Resampler(rate, self.mix_rate, frames.shape[1])
            frames = self._resampler.process(frames)
        return np.repeat(frames, 2, axis=1) if frames.shape[1] == 1 else frames

    # -- audio out ---------------------------------------------------------

    def read(self, n: int) -> Optional[np.ndarray]:
        """``n`` stereo frames with volume and pan applied, or None if silent."""
        buffer = self.buffer
        if buffer is None or self.muted:
            return None
        out = buffer.read(n)
        volume = 10.0 ** (self.volume_db / 20.0)
        out *= np.array([volume * min(1.0, 1.0 - self.pan),
                         volume * min(1.0, 1.0 + self.pan)], dtype=np.float32)
        return out


def open_group_socket(group: str, port: int, interface: Optional[str] = None,
                      rcvbuf: int = 8 * 1024 * 1024) -> socket.socket:
    """A receive socket for one multicast group and port.

    Bound to the group address, so the kernel delivers that group and no
    other this host has joined.  SO_REUSEADDR only: SO_REUSEPORT would share
    each packet out among the listeners instead of copying it to all.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        except OSError:
            pass
        try:
            sock.bind((group, port))
        except OSError:
            # This system will not bind to a group (Windows); hear every group.
            sock.bind(("", port))
            if not join_multicast_all_interfaces(sock, group):
                raise OSError(f"cannot join {group}") from None
            sock.setblocking(False)
            return sock
        # The chosen interface, and loopback for a radiod on this host that
        # keeps its streams at home (TTL 0).
        joined = 0
        for address in (interface or "0.0.0.0", "127.0.0.1"):
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                                socket.inet_aton(group) + socket.inet_aton(address))
                joined += 1
            except OSError as exc:
                logger.debug("join %s on %s: %s", group, address, exc)
        if not joined:
            raise OSError(f"cannot join {group} on {interface or 'any interface'}")
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


def poll_all_packet(tag: int) -> bytes:
    """The request for every channel's status, as control.c sends it.

    radiod answers it by scheduling a status packet from each running
    channel (radio_status.c, SSRC 0xffffffff); no channel's settings or
    lifetime change.
    """
    packet = bytearray([1])                # a command, not a status
    encode_int(packet, StatusType.COMMAND_TAG, tag)
    encode_int(packet, StatusType.OUTPUT_SSRC, 0xFFFFFFFF)
    encode_eol(packet)
    return bytes(packet)


class AudioMonitor:
    """Receives the streams, keeps the sessions, and mixes them.

    Give ``host`` (a radiod's status name) or ``groups`` (audio groups, each
    ``address`` or ``address:port``), or both.
    """

    def __init__(self, host: Optional[str] = None, groups: Iterable[str] = (), *,
                 interface: Optional[str] = None, mix_rate: int = MIX_RATE,
                 playout_s: float = 0.1, gain_db: Optional[float] = None,
                 start_muted: Optional[bool] = None,
                 labels: Optional[Dict[int, str]] = None):
        if not host and not groups:
            raise ValueError("give a radiod or at least one audio group")
        self.host = host
        self.interface = interface
        self.mix_rate = mix_rate
        self.playout_s = playout_s
        self.gain_db = gain_db
        self.start_muted = bool(host) if start_muted is None else start_muted
        self.labels = labels or {}
        self.master_db = 0.0
        self.clipped = 0
        self.sessions: Dict[SessionKey, Session] = {}
        self.play_filter: Optional[Callable[[Session], bool]] = None

        self._status_group = resolve_multicast_address(host) if host else None
        self._fixed = [self._parse_group(g) for g in groups]
        self._lock = threading.RLock()    # sessions and joined groups
        self._selector = selectors.DefaultSelector()
        self._audio: Dict[Tuple[str, int], socket.socket] = {}
        self._status_socks: List[socket.socket] = []
        self._poll_sock: Optional[socket.socket] = None
        self._running = False
        self._thread: Optional[threading.Thread] = None

    @staticmethod
    def _parse_group(text: str) -> Tuple[str, int]:
        name, colon, port = text.rpartition(":")
        if not colon:
            name, port = text, str(RTP_PORT)
        if not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError(f"bad group {text!r}: expected ADDRESS or ADDRESS:PORT")
        address = resolve_multicast_address(name)
        try:
            multicast = 224 <= socket.inet_aton(address)[0] <= 239
        except OSError:
            multicast = False
        if not multicast:
            raise ValueError(f"{text!r} is not a multicast group")
        return address, int(port)

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._running:
            return
        try:
            for group in ([self._status_group] if self._status_group else []) \
                    + sorted({g for g, _ in self._fixed}):
                sock = open_group_socket(group, STATUS_PORT, self.interface)
                self._status_socks.append(sock)
                self._selector.register(sock, selectors.EVENT_READ, ("status", group))
            for group, port in self._fixed:
                self._join(group, port)
            if self._status_group:
                self._poll_sock = self._open_poll_socket()
        except BaseException:
            self._close_sockets()
            raise
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="ka9q-audio-monitor")
        self._thread.start()

    def _open_poll_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        if self.interface:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                            socket.inet_aton(self.interface))
        return sock

    def _poll(self) -> None:
        try:
            self._poll_sock.sendto(poll_all_packet(random.getrandbits(31) + 1),
                                   (self._status_group, STATUS_PORT))
        except OSError as exc:            # the link is down; the next poll may do
            logger.debug("status request failed: %s", exc)

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._close_sockets()

    def _close_sockets(self) -> None:
        with self._lock:
            for sock in self._status_socks + list(self._audio.values()):
                try:
                    self._selector.unregister(sock)
                except (KeyError, ValueError):
                    pass
                sock.close()
            self._status_socks.clear()
            if self._poll_sock is not None:
                self._poll_sock.close()
                self._poll_sock = None
            self._audio.clear()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
        return False

    # -- groups ------------------------------------------------------------

    @property
    def joined(self) -> List[Tuple[str, int]]:
        with self._lock:
            return sorted(self._audio)

    def _join(self, group: str, port: int) -> None:
        with self._lock:
            if (group, port) in self._audio:
                return
            sock = open_group_socket(group, port, self.interface)
            self._audio[group, port] = sock
            self._selector.register(sock, selectors.EVENT_READ, ("audio", (group, port)))

    def _update_joins(self) -> None:
        """Join the groups that carry a playing session; leave the rest."""
        with self._lock:
            wanted = {(s.key.group, s.key.port) for s in self.sessions.values()
                      if not s.muted and not s.error} | set(self._fixed)
            for where in set(self._audio) - wanted:
                sock = self._audio.pop(where)
                self._selector.unregister(sock)
                sock.close()
            for where in wanted - set(self._audio):
                try:
                    self._join(*where)
                except OSError as exc:
                    logger.warning("cannot receive %s:%d: %s", *where, exc)

    # -- receiving ---------------------------------------------------------

    def _run(self) -> None:
        tidy = time.monotonic()
        next_poll = tidy
        while self._running:
            if self._poll_sock is not None and time.monotonic() >= next_poll:
                # Vary the interval, as control does, so that several
                # monitors do not all ask at once.
                next_poll = time.monotonic() + POLL_SEC * random.uniform(0.9, 1.1)
                self._poll()
            # Closing a socket in _update_joins can race with select; both
            # the stale event and the closed socket are harmless here.
            try:
                events = self._selector.select(timeout=0.2)
            except (OSError, ValueError):
                continue
            for key, _ in events:
                self._drain(key.fileobj, *key.data)
            now = time.monotonic()
            if now - tidy > 1.0:
                tidy = now
                self._forget(now)

    def _drain(self, sock, kind, where, limit: int = 256) -> None:
        for _ in range(limit):
            try:
                data, addr = sock.recvfrom(65536)
            except (BlockingIOError, InterruptedError):
                return
            except (OSError, ValueError):
                return                    # closed under us, or the link went away
            now = time.monotonic()
            try:
                if kind == "status":
                    self.on_status(data, addr[0], where, now)
                else:
                    self.on_audio(data, addr[0], where, now)
            except Exception:  # noqa: BLE001 - a bad packet must not end the thread
                logger.exception("packet from %s", addr[0])

    def on_status(self, data: bytes, source: str, group: str, now: float) -> None:
        if not data or data[0] != 0:
            return                        # a command to radiod, not its status
        st = decode_status_packet(data)
        if st is None or not st.ssrc:
            return
        dest = st.output_data_dest_socket or {}
        address, port = dest.get("address"), dest.get("port") or RTP_PORT
        if not address or address == "0.0.0.0":
            return
        by_host = group == self._status_group
        if by_host:
            own = (st.status_dest_socket or {}).get("address")
            if is_foreign_status(own, self._status_group):
                return
        elif (address, port) not in self._fixed:
            return
        session = self._session(SessionKey(address, port, source, st.ssrc), now)
        before = session.error
        session.on_status(st, now)
        hz = session.frequency
        session.label = self.labels.get(int(round(hz)), "") if hz else ""
        if self.play_filter is not None and session.muted and not session.error \
                and not session.chosen and self.play_filter(session):
            session.chosen = True         # once: a later mute stays muted
            self.mute(session, False)
        elif session.error != before:
            self._update_joins()

    def on_audio(self, data: bytes, source: str, where: Tuple[str, int],
                 now: float) -> None:
        header = parse_rtp_header(data)
        if header is None or header.version != 2 or not header.ssrc:
            return
        key = SessionKey(*where, source, header.ssrc)
        session = self.sessions.get(key)
        if session is None:
            if where not in self._fixed:
                return                    # wait for its status to introduce it
            session = self._session(key, now)
        session.on_packet(header, rtp_payload(data, header), now)

    def _session(self, key: SessionKey, now: float) -> Session:
        with self._lock:
            session = self.sessions.get(key)
            if session is None:
                session = Session(key, self.mix_rate, self.playout_s,
                                  self.gain_db, self.start_muted)
                # Copy, so that readers may walk the old one without a lock.
                self.sessions = {**self.sessions, key: session}
                if not session.muted:
                    self._update_joins()
            return session

    def _forget(self, now: float) -> None:
        for s in list(self.sessions.values()):
            if now - max(s.last_status, s.last_audio, s.created) > FORGET_SEC:
                self.delete(s)

    # -- control -----------------------------------------------------------

    def mute(self, session: Session, muted: bool = True) -> None:
        session.set_muted(muted)
        self._update_joins()

    def mute_all(self, muted: bool = True) -> None:
        for s in self.sessions.values():
            s.set_muted(muted)
        self._update_joins()

    def delete(self, session: Session) -> None:
        """Forget a session.  It comes back if radiod still sends it."""
        with self._lock:
            self.sessions = {k: s for k, s in self.sessions.items() if s is not session}
            self._update_joins()

    # -- mixing ------------------------------------------------------------

    def read(self, n: int) -> np.ndarray:
        """The next ``n`` stereo frames of the mix, within -1..+1."""
        mix = np.zeros((n, 2), dtype=np.float32)
        for session in self.sessions.values():
            part = session.read(n)
            if part is not None:
                mix += part
        if self.master_db:
            mix *= np.float32(10.0 ** (self.master_db / 20.0))
        over = int(np.count_nonzero(np.abs(mix) > 1.0))
        if over:
            self.clipped += over
            np.clip(mix, -1.0, 1.0, out=mix)
        return mix


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------

class DevicePull:
    """The sound card pulls the mix through PortAudio's callback."""

    def __init__(self, monitor: AudioMonitor, device=None):
        try:
            import sounddevice  # type: ignore
        except (ImportError, OSError) as exc:   # OSError: no PortAudio library
            raise RuntimeError(
                "sound output needs the sounddevice package and PortAudio: "
                "pip install 'ka9q-python[listen]' (or write to a file or "
                "stdout with -o)") from exc

        def callback(outdata, frames, _time, _status):  # pragma: no cover
            outdata[:] = monitor.read(frames)
        try:
            self._stream = sounddevice.OutputStream(
                samplerate=monitor.mix_rate, channels=2, dtype="float32",
                device=device, callback=callback,
                blocksize=int(monitor.mix_rate * BLOCK_SEC))
            self._stream.start()
        except sounddevice.PortAudioError as exc:
            raise RuntimeError(f"cannot open the sound card: {exc}") from exc
        self.closed = threading.Event()

    def close(self) -> None:
        self._stream.stop()
        self._stream.close()


class ClockedPull:
    """Pulls the mix in real time and hands it to a file or pipe sink."""

    def __init__(self, monitor: AudioMonitor, sink):
        self._monitor, self._sink = monitor, sink
        self._stop = threading.Event()
        self.closed = threading.Event()   # the reader went away
        self.frames = 0
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="ka9q-monitor-output")
        self._thread.start()

    def _run(self) -> None:
        n = int(self._monitor.mix_rate * BLOCK_SEC)
        due = time.monotonic()
        while not self._stop.is_set():
            try:
                self._sink.write(self._monitor.read(n))
            except (OSError, ValueError):
                self.closed.set()
                return
            self.frames += n
            due += BLOCK_SEC
            wait = due - time.monotonic()
            if wait < -1.0:               # suspended, or a stalled reader
                due = time.monotonic()
            elif wait > 0:
                self._stop.wait(wait)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._sink.close()


# ---------------------------------------------------------------------------
# Running it
# ---------------------------------------------------------------------------

def choose_sessions(frequencies: Iterable[float], ssrcs: Iterable[int],
                    everything: bool = False) -> Optional[Callable[[Session], bool]]:
    """Which sessions play from the start; None leaves them as they come."""
    hz = {int(round(f)) for f in frequencies}
    wanted = set(ssrcs)
    if everything:
        return lambda s: True
    if not hz and not wanted:
        return None
    return lambda s: (s.key.ssrc in wanted
                      or (s.frequency is not None and int(round(s.frequency)) in hz))


def run_monitor(host: Optional[str] = None, groups: Iterable[str] = (), *,
                frequencies: Iterable[float] = (), ssrcs: Iterable[int] = (),
                play_all: bool = False, start_muted: Optional[bool] = None,
                gain_db: Optional[float] = None, playout_s: float = 0.1,
                rate: int = MIX_RATE, device=None, output: Optional[str] = None,
                fmt: str = "s16le", quiet: bool = False,
                seconds: Optional[float] = None, labels_file: Optional[str] = None,
                interface: Optional[str] = None, err=None, choose=None) -> int:
    """``ka9q monitor``: play until the operator quits or ``seconds`` pass."""
    import sys
    from .listen import ListenError, _read_choice, open_sink, pick_radiod, player_hint

    err = err if err is not None else sys.stderr
    groups, frequencies, ssrcs = list(groups), list(frequencies), list(ssrcs)
    try:
        import soxr  # type: ignore  # noqa: F401 - fail now, not at the first packet
    except ImportError as exc:
        raise ListenError("monitor needs python-soxr: "
                          "pip install 'ka9q-python[listen]'") from exc
    if host is None and not groups:
        host = pick_radiod(err, choose or _read_choice)

    labels = {}
    if labels_file:
        try:
            labels = load_labels(labels_file)
        except OSError as exc:
            raise ListenError(f"cannot read {labels_file}: {exc.strerror}") from exc
    elif DEFAULT_LABEL_FILE.exists():
        labels = load_labels(DEFAULT_LABEL_FILE)

    chosen = choose_sessions(frequencies, ssrcs, play_all)
    if chosen is not None:
        start_muted = True                # only the chosen ones play
    screen = not quiet and output is None
    if not screen and host and chosen is None:
        raise ListenError("nothing would play: without the screen, name channels "
                          "with --play or --ssrc, or use --all")

    try:
        monitor = AudioMonitor(host, groups, interface=interface, mix_rate=rate,
                               playout_s=playout_s, gain_db=gain_db,
                               start_muted=start_muted, labels=labels)
    except ValueError as exc:
        raise ListenError(str(exc)) from exc
    monitor.play_filter = chosen

    if output is None:
        pull = DevicePull(monitor, device)
    else:
        pull = ClockedPull(monitor, open_sink(output, rate, 2, fmt))
        hint = player_hint(output, fmt, rate, 2)
        if hint and not quiet:
            print(hint, file=err)
    try:
        with monitor:
            if screen:
                from .monitor_tui import run_monitor_tui
                run_monitor_tui(monitor, seconds=seconds)
            else:
                _wait(monitor, pull, seconds, quiet, err)
    except KeyboardInterrupt:
        pass
    finally:
        pull.close()
        if pull.closed.is_set() and output == "-":
            # The reader went away; keep Python's flush at exit quiet.
            import os
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            os.close(devnull)
    played = [s for s in monitor.sessions.values() if s.active_s > 0]
    if not screen and not played:
        print("no audio arrived: is this host on the streams' multicast network?",
              file=err)
        return 1
    return 0


def _wait(monitor: AudioMonitor, pull, seconds: Optional[float], quiet: bool, err) -> None:
    end = None if seconds is None else time.monotonic() + seconds
    said = time.monotonic()
    while end is None or time.monotonic() < end:
        left = 0.5 if end is None else min(0.5, max(0.0, end - time.monotonic()))
        if pull.closed.wait(left):
            return
        if not quiet and time.monotonic() - said >= 5.0:
            said = time.monotonic()
            playing = [s for s in monitor.sessions.values() if not s.muted]
            print(f"{len(monitor.sessions)} channels, {len(playing)} playing, "
                  f"{sum(s.active for s in playing)} with audio now, "
                  f"lost {sum(s.lost for s in playing)}, clipped {monitor.clipped}",
                  file=err, flush=True)
