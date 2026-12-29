"""
MultiStream - Shared-Socket Multi-SSRC Receiver

Receives RTP packets for multiple channels on a single UDP socket,
demultiplexes by SSRC, and delivers per-channel sample callbacks.

This solves the scalability problem where N ManagedStreams each open
their own socket on the same multicast group, causing the kernel to
copy every packet N times. MultiStream uses ONE socket and ONE
receive thread regardless of channel count.

Each channel gets its own PacketResequencer, DeliveryAssembler,
StreamQuality, and sample callback — the per-channel interface is
identical to ManagedStream/RadiodStream.

Usage:
    from ka9q import MultiStream, RadiodControl

    control = RadiodControl("radiod.local")
    multi = MultiStream(control=control)

    multi.add_channel(
        frequency_hz=14.074e6,
        preset="usb",
        sample_rate=12000,
        encoding=2,
        on_samples=my_callback,
    )
    multi.add_channel(
        frequency_hz=7.074e6,
        preset="usb",
        sample_rate=12000,
        encoding=2,
        on_samples=another_callback,
    )

    multi.start()
    # ... all channels receive via one socket ...
    multi.stop()
"""

import logging
import socket
import struct
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

import numpy as np

from ._delivery import DeliveryAssembler
from ._ratelog import ErrorRateLimiter
from ._rxstamp import MAX_DATAGRAM, enable_rx_timestamps, recv_stamped
from .discovery import ChannelInfo
from .resequencer import PacketResequencer, RTPPacket
from .rtp_recorder import RTPHeader, parse_rtp_header, rtp_to_utc
from .stream import ENCODING_SAMPLE_BYTES, SampleCallback, parse_rtp_samples
from .stream_quality import EPOCH_CHANNEL_RECREATED, StreamQuality

logger = logging.getLogger(__name__)


from ._multicast import join_multicast_all_interfaces


@dataclass(frozen=True)
class _PendingRestore:
    """What the receive thread needs to apply a restore."""

    old_ssrc: int
    channel_info: ChannelInfo
    granted_encoding: int


@dataclass
class _ChannelSlot:
    """Per-SSRC state within a MultiStream."""

    channel_info: ChannelInfo
    frequency_hz: float
    preset: str
    sample_rate: int
    encoding: int
    is_iq: bool
    resequencer: PacketResequencer
    quality: StreamQuality
    on_samples: Optional[SampleCallback]
    on_stream_dropped: Optional[Callable]
    on_stream_restored: Optional[Callable]
    deliver_interval: int = 10
    # Batches the resequencer's emissions into deliveries (see
    # ka9q._delivery).  Built on first use (delivery()), so it takes the
    # slot's deliver_interval and sample_rate as they stand then.
    assembler: Optional[DeliveryAssembler] = None
    last_packet_time: float = 0.0
    # Time of the last resequencer OUTPUT.  Packets can keep arriving while
    # nothing comes out (a wedged resequencer); raw receipt alone would
    # call that slot healthy.
    last_output_time: float = 0.0
    dropped: bool = False
    # Set by every successful restore; cleared only when a health check
    # finds the slot healthy (_confirm_restore).  While set, the outage
    # that restore answered has not ended: a further drop re-asks
    # ensure_channel quietly (no callbacks), so the lifecycle callbacks
    # fire once per outage however long it lasts.  Both flags are written
    # by the monitor thread only.
    restore_unconfirmed: bool = False
    # The current drop is such a quiet one.
    quiet_drop: bool = False
    # Resequencer emissions that carried samples (receive thread), and
    # their count at the last restore (monitor): the slot counts as
    # healthy only once output has come since that restore.
    outputs: int = 0
    outputs_at_restore: int = 0
    # Read-only mirror of quality.first_rtp_timestamp (the assembler
    # re-bases it at an interruption); None until the first packet.
    # Nothing in MultiStream decides anything from it.
    first_rtp_timestamp: Optional[int] = None
    lifetime: Optional[int] = None
    # Creation-time settings that _attempt_restore must re-send in full.
    # Same bug class as 731ce5e (lifetime/encoding): any field accepted by
    # add_channel() but missing here silently reverts on restore — and
    # agc_enable/gain also feed allocate_ssrc()'s hash, so dropping them
    # made a restore land on a *different SSRC* (audit finding F1, P0).
    agc_enable: int = 0
    gain: float = 0.0
    low_edge: Optional[float] = None
    high_edge: Optional[float] = None
    kaiser_beta: Optional[float] = None
    last_gaps: int = 0          # resequencer gaps_detected at last health check
    gap_storm_secs: float = 0.0  # how long the gap rate has stayed pathological
    # Wire-format verification of the granted encoding (see
    # _verify_slot_encoding): the encoding the caller REQUESTED, the
    # (seq, timestamp, payload_len) of the previous raw packet, and
    # confirm/mismatch streak counters.  enc_verified stops the check.
    requested_encoding: int = 0
    enc_prev: Optional[tuple] = None
    enc_confirms: int = 0
    enc_mismatches: int = 0
    enc_verified: bool = False
    # Host time from which the monitor waits for the first packet: set by
    # start(), or by add_channel() after start.  0 = not watched yet.
    watch_since: float = 0.0
    # Held for each packet's whole handling (resequencer through
    # assembler) and while a posted restore is applied, so a restore never
    # lands between a packet's resequencing and its delivery.  Both run on
    # the receive thread; re-entrant, since on_samples runs under it.
    lock: threading.RLock = field(default_factory=threading.RLock,
                                  repr=False, compare=False)
    # A restore the monitor posted (ensure_channel succeeded) for the
    # receive thread to apply; see MultiStream._apply_pending_restores.
    pending_restore: Optional["_PendingRestore"] = None

    def delivery(self) -> DeliveryAssembler:
        """The slot's DeliveryAssembler, built on first use."""
        if self.assembler is None:
            self.assembler = DeliveryAssembler(self.sample_rate,
                                               self.deliver_interval)
        return self.assembler

    def emit(self, samples: np.ndarray, quality: StreamQuality) -> None:
        """Hand one delivery to the caller's callback, if any."""
        callback = self.on_samples
        if callback is not None:
            callback(samples, quality)


class MultiStream:
    """Shared-socket multi-SSRC receiver with per-channel callbacks.

    All channels MUST resolve to the same multicast group (enforced
    on add_channel). One receive thread drains the socket and
    dispatches by SSRC; one health-monitor thread detects drops and
    restores channels via ensure_channel().
    """

    #: How many unknown SSRCs MultiStream remembers (to log each once).
    MAX_UNKNOWN_SSRCS = 1024

    def __init__(
        self,
        control,
        drop_timeout_sec: float = 15.0,
        restore_interval_sec: float = 5.0,
        deliver_interval_packets: int = 10,
        samples_per_packet: int = 320,
        resequence_buffer_size: int = 64,
        gap_storm_rate_per_sec: float = 25.0,
        gap_storm_window_sec: Optional[float] = None,
    ):
        self._control = control
        self._drop_timeout_sec = drop_timeout_sec
        self._restore_interval_sec = restore_interval_sec
        self._deliver_interval = deliver_interval_packets
        self._samples_per_packet = samples_per_packet
        self._resequence_buffer_size = resequence_buffer_size
        # A gap *storm* — packets still arriving but the resequencer logging
        # gaps at a high sustained rate — is a wedged/stale subscription that
        # silence-based drop detection misses (the stream looks "healthy" while
        # delivering shredded audio).  Maintaining a healthy RTP stream is this
        # library's job, so treat a sustained storm like a drop and
        # re-subscribe.  Defaults: ≥25 gaps/s sustained for drop_timeout_sec.
        self._gap_storm_rate = gap_storm_rate_per_sec
        self._gap_storm_window = (
            gap_storm_window_sec if gap_storm_window_sec is not None
            else drop_timeout_sec
        )

        self._slots: Dict[int, _ChannelSlot] = {}
        self._multicast_address: Optional[str] = None
        self._port: Optional[int] = None

        self._socket: Optional[socket.socket] = None
        self._rx_stamped = False   # SO_TIMESTAMPNS took on the socket
        self._running = False
        self._receive_thread: Optional[threading.Thread] = None
        self._monitor_thread: Optional[threading.Thread] = None
        # SSRCs seen on the group that no slot owns, logged once each.
        # Bounded (most recent MAX_UNKNOWN_SSRCS): a sender that forges a
        # new SSRC per packet must not grow it without limit.
        self._unknown_ssrcs: "OrderedDict[int, None]" = OrderedDict()
        self._error_limiter = ErrorRateLimiter()
        # Set by the monitor after it posts a restore to a slot; the
        # receive thread applies every posted restore when it sees it.
        self._restore_posted = False

    def add_channel(
        self,
        frequency_hz: float,
        preset: str = "usb",
        sample_rate: int = 12000,
        encoding: int = 0,
        agc_enable: int = 0,
        gain: float = 0.0,
        on_samples: Optional[SampleCallback] = None,
        on_stream_dropped: Optional[Callable] = None,
        on_stream_restored: Optional[Callable] = None,
        low_edge: Optional[float] = None,
        high_edge: Optional[float] = None,
        kaiser_beta: Optional[float] = None,
        lifetime: Optional[int] = None,
        timeout: float = 5.0,
    ) -> ChannelInfo:
        """Provision a channel and register it for reception.

        Must be called before start(). All channels must resolve to the
        same multicast address (enforced).

        Filter parameters (low_edge, high_edge, kaiser_beta) override the
        preset's default passband. None = use preset defaults. See
        RadiodControl.ensure_channel for the full semantics.

        ``lifetime`` opts the channel into radiod's self-destruct timer
        (radiod commit 0f8b622+, see RadiodControl.set_channel_lifetime).
        The value is stored per-slot so the drop/restore path re-applies
        it: a channel that radiod self-destructs and we then restore
        won't silently lose its lifetime. The caller is still
        responsible for periodic keep-alive via
        ``set_channel_lifetime()`` (or by calling
        RadiodControl.set_channel_lifetime directly on the SSRC).

        ``timeout`` is forwarded to ``ensure_channel`` and bounds the
        wait for radiod's status-message ACK confirming the channel
        was created.  The default 5 s is fine for an idle radiod, but
        when many producers register channels in quick succession
        (e.g. a multi-client deployment restarting) radiod can stall
        long enough that 5 s isn't enough — observed on bee1 2026-05-08
        as the T6 BPSK PPS channel timing out and crashing
        timestd-core-recorder, which in turn left TSL3 SHM stale.
        Callers in latency-sensitive setups should pass a longer
        value (10-30 s) so a brief radiod-busy window doesn't fail
        the whole channel registration.

        Because add_channel has no ``destination=`` parameter, the
        RadiodControl this MultiStream wraps MUST be constructed with
        ``client_id=`` so a per-client destination is derived (the
        supported model); otherwise ensure_channel raises ValidationError
        (audit finding F5 — an omitted destination used to silently
        create nothing).

        Returns the ChannelInfo from ensure_channel().
        """
        channel_info = self._control.ensure_channel(
            frequency_hz=frequency_hz,
            preset=preset,
            sample_rate=sample_rate,
            agc_enable=agc_enable,
            gain=gain,
            encoding=encoding,
            low_edge=low_edge,
            high_edge=high_edge,
            kaiser_beta=kaiser_beta,
            lifetime=lifetime,
            timeout=timeout,
        )

        addr = channel_info.multicast_address
        port = channel_info.port
        if self._multicast_address is None:
            self._multicast_address = addr
            self._port = port
        elif addr != self._multicast_address or port != self._port:
            raise ValueError(
                f"Channel {frequency_hz/1e6:.3f} MHz resolved to "
                f"{addr}:{port}, but MultiStream is bound to "
                f"{self._multicast_address}:{self._port}. "
                f"All channels must share one multicast group."
            )

        ssrc = channel_info.ssrc
        is_iq = preset.lower() in ("iq", "spectrum")

        # Use the encoding radiod actually granted (channel_info.encoding)
        # rather than the encoding we requested. radiod silently downgrades
        # F32 → S16 for some IQ-channel configurations; storing the requested
        # value caused parse_rtp_samples to decode upstream bytes with the
        # wrong dtype and produce NaN-poisoned garbage. The granted encoding
        # is authoritative. Fall back to the caller's value if channel_info
        # doesn't carry an encoding (or carries 0 = "none/default").
        granted_encoding = getattr(channel_info, 'encoding', 0) or encoding

        slot = _ChannelSlot(
            channel_info=channel_info,
            frequency_hz=frequency_hz,
            preset=preset,
            sample_rate=sample_rate,
            encoding=granted_encoding,
            requested_encoding=encoding,
            is_iq=is_iq,
            resequencer=PacketResequencer(
                buffer_size=self._resequence_buffer_size,
                samples_per_packet=self._samples_per_packet,
                sample_rate=sample_rate,
            ),
            quality=StreamQuality(),
            on_samples=on_samples,
            on_stream_dropped=on_stream_dropped,
            on_stream_restored=on_stream_restored,
            deliver_interval=self._deliver_interval,
            lifetime=lifetime,
            agc_enable=agc_enable,
            gain=gain,
            low_edge=low_edge,
            high_edge=high_edge,
            kaiser_beta=kaiser_beta,
        )
        if getattr(self, "_running", False):
            slot.watch_since = time.time()
        self._slots[ssrc] = slot

        logger.info(
            f"MultiStream: added {frequency_hz/1e6:.3f} MHz "
            f"SSRC={ssrc} on {addr}:{port}"
        )
        return channel_info

    def prune_frequency(
        self, frequency_hz: float, keep_ssrc: Optional[int] = None
    ) -> List[int]:
        """Release every slot on ``frequency_hz`` except ``keep_ssrc``.

        A client that re-provisions a band (``add_channel`` again after the
        old channel went stale) gets a fresh SSRC and a fresh per-channel
        callback (which, for wspr-recorder, transitively holds a multi-MB
        decoder ring buffer).  The superseded slot for that frequency would
        otherwise linger in ``_slots`` forever, holding its ``on_samples``
        closure — and thus the old ring — alive.  Over a flaky radiod that
        re-provisions continuously this leaks ~GB/hour.  Call this right
        after the replacement ``add_channel`` to drop the old slot(s).

        Matching is by frequency, not SSRC, so it also catches a slot the
        health monitor autonomously re-keyed (``_attempt_restore``) to an
        SSRC the caller never recorded.  Returns the removed SSRCs.

        Thread-safety: ``_slots`` is mutated only by atomic ``pop`` over a
        ``list()`` snapshot; the receive thread reads via atomic ``get`` and
        the health monitor iterates its own ``list()`` snapshot, so this is
        safe to call from any thread without a lock.  Heavy references on a
        removed slot are also nulled so the ring is freed even if the monitor
        had snapshotted the slot and resurrects an (empty) entry for it.
        """
        removed: List[int] = []
        for ssrc, slot in list(self._slots.items()):
            if ssrc == keep_ssrc:
                continue
            if abs(slot.frequency_hz - frequency_hz) > 1.0:
                continue
            self._slots.pop(ssrc, None)
            slot.on_samples = None
            slot.on_stream_dropped = None
            slot.on_stream_restored = None
            slot.assembler = None      # frees any buffered samples
            removed.append(ssrc)
        if removed:
            logger.info(
                f"MultiStream: pruned {len(removed)} superseded slot(s) "
                f"on {frequency_hz/1e6:.3f} MHz (SSRCs={removed}, "
                f"kept={keep_ssrc})"
            )
        return removed

    def start(self) -> None:
        """Open the shared socket and start receive + health threads."""
        if self._running:
            return
        if not self._slots:
            raise RuntimeError("No channels added — call add_channel() first")

        self._running = True
        self._socket = self._create_socket()
        now = time.time()
        for slot in list(self._slots.values()):
            if slot.watch_since == 0.0:
                slot.watch_since = now

        self._receive_thread = threading.Thread(
            target=self._receive_loop, daemon=True, name="MultiStream-Recv",
        )
        self._receive_thread.start()

        self._monitor_thread = threading.Thread(
            target=self._health_monitor_loop, daemon=True,
            name="MultiStream-Health",
        )
        self._monitor_thread.start()

        logger.info(
            f"MultiStream started: {len(self._slots)} channels on "
            f"{self._multicast_address}:{self._port}"
        )

    def set_channel_lifetime(self, ssrc: int, lifetime: int) -> None:
        """Refresh the LIFETIME tag on one channel and update slot state.

        Suitable as a periodic keep-alive: callers should invoke this on
        every active SSRC at a cadence shorter than the lifetime so the
        radiod self-destruct counter never reaches zero. The new value
        is also stored in the slot, so a subsequent drop/restore will
        re-apply this value rather than the original ``add_channel``
        argument.

        ``ssrc`` may also name a restore the monitor has posted but the
        receive thread has not applied yet: on_stream_restored fires
        before the slot moves to its new SSRC, so a client that refreshes
        the new SSRC from inside that callback still reaches the slot.

        No-op if ``ssrc`` is not in this MultiStream.
        """
        slot = self._slots.get(ssrc)
        if slot is None:
            slot = next(
                (s for s in list(self._slots.values())
                 if s.pending_restore is not None
                 and s.pending_restore.channel_info.ssrc == ssrc),
                None)
        if slot is None:
            return
        self._control.set_channel_lifetime(ssrc, lifetime)
        slot.lifetime = lifetime

    def stop(self) -> None:
        """Stop threads and close socket."""
        if not self._running:
            return
        self._running = False

        if self._receive_thread:
            self._receive_thread.join(timeout=5.0)
            self._receive_thread = None

        if self._monitor_thread:
            self._monitor_thread.join(timeout=5.0)
            self._monitor_thread = None

        # A restore posted but never applied (receive thread gone).
        self._apply_pending_restores()

        # Flush all resequencers.  This final flush runs on_samples once
        # more, on the caller's thread; it holds the slot's lock, as the
        # receive thread does for every delivery, in case that thread
        # outlived its join timeout.
        for ssrc, slot in list(self._slots.items()):
            try:
                with slot.lock:
                    # flush_pieces() stops before a STREAM_INTERRUPTION;
                    # each further call returns the next chunk, routed
                    # like live output.
                    for _ in range(len(slot.resequencer.buffer) + 1):
                        pieces, final_gaps = slot.resequencer.flush_pieces()
                        self._route_output(slot, pieces, final_gaps)
                        if not slot.resequencer.pending:
                            break
                    # Deliver the pending batch even when flush added
                    # nothing.
                    self._deliver(slot)
            except Exception:
                logger.exception("MultiStream: final flush failed for "
                                 "SSRC %d", ssrc)

        if self._socket:
            try:
                self._socket.close()
            except Exception:
                pass
            self._socket = None

        logger.info("MultiStream stopped")

    # ── socket ──

    def _create_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass

        # Large receive buffer for multi-channel throughput.
        # Bumped from 8 MB → 64 MB on 2026-05-23 after observing 412M
        # UDP RcvbufErrors on B4-100 with sustained GIL stalls.  Kernel
        # doubles for bookkeeping → 128 MB visible in ``ss -m``.  Honored
        # only if ``net.core.rmem_max >= 64 MB``; sigmond provisions
        # 128 MB in /etc/sysctl.d/99-wspr-recorder.conf.
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024 * 1024)
        except OSError:
            pass

        sock.bind(("0.0.0.0", self._port))

        # Receive only the group this socket joins.  Bound to 0.0.0.0, a
        # socket otherwise gets (Linux default IP_MULTICAST_ALL=1) every
        # datagram for this port whose group ANY socket on the host joined.
        # On KFS-MAIN (2026-11-28) that was ~14 000 datagrams/s against
        # wspr-recorder's own ~850/s; while the decode workers held the GIL
        # at a cycle boundary the foreign traffic overflowed the 32 MB
        # buffer.  The socket module may not export IP_MULTICAST_ALL; its
        # Linux value is 49.
        if sys.platform.startswith("linux"):
            try:
                sock.setsockopt(
                    socket.IPPROTO_IP,
                    getattr(socket, "IP_MULTICAST_ALL", 49), 0,
                )
            except OSError:
                logger.warning(
                    "MultiStream: could not clear IP_MULTICAST_ALL; this "
                    "socket also receives other groups on port %d",
                    self._port,
                )

        # Join the multicast group on EVERY local IPv4 interface, not
        # via INADDR_ANY (which lets the kernel pick a single interface
        # — typically the default route — and silently misses radiod
        # outputs on other paths, e.g. TTL=0 loopback packets from a
        # co-located radiod).  Helper lives in ka9q._multicast so
        # stream.RadiodStream uses identical logic.
        joined = join_multicast_all_interfaces(
            sock, self._multicast_address,
        )
        if not joined:
            logger.warning(
                "MultiStream: no interface accepted the multicast "
                "join for %s — recvfrom() will return nothing",
                self._multicast_address,
            )
        else:
            logger.debug(
                "MultiStream: joined %s on interfaces: %s",
                self._multicast_address, ", ".join(joined),
            )
        sock.settimeout(1.0)
        # Kernel receive times feed the resequencer's gap plausibility
        # check (see ka9q._rxstamp).
        self._rx_stamped = enable_rx_timestamps(sock)
        return sock

    # ── receive loop (hot path) ──

    def _receive_loop(self) -> None:
        while self._running:
            try:
                data, arrival = recv_stamped(self._socket, MAX_DATAGRAM,
                                             self._rx_stamped)
            except socket.timeout:
                self._apply_pending_restores()
                continue
            except OSError:
                if self._running:
                    logger.error("MultiStream socket error", exc_info=True)
                break
            try:
                self._handle_datagram(data, arrival=arrival)
            except Exception as exc:
                # One bad datagram must not end the thread that serves
                # every channel.
                self._log_datagram_error(data, exc)

    def _log_datagram_error(self, data: bytes, exc: Exception) -> None:
        """Log an unexpected exception from one datagram's handling, at
        most once per exception type per minute."""
        suppressed = self._error_limiter.check(exc)
        if suppressed is None:
            return
        ssrc = (struct.unpack_from("!I", data, 8)[0]
                if len(data) >= 12 else None)
        logger.error(
            "MultiStream: handling a datagram (SSRC %s) raised %s: %s; "
            "continuing (%d more of this type suppressed in the last "
            "minute)", ssrc, type(exc).__name__, exc, suppressed,
            exc_info=exc)

    def _handle_datagram(self, data: bytes, now: Optional[float] = None,
                         arrival: Optional[float] = None) -> None:
        """Route one received datagram to its slot.

        `now` (default time.time()) stamps the slot's last_packet_time for
        the health monitor; `arrival` (default time.monotonic()) is the
        datagram's receive time, which only judges whether an RTP gap is
        plausible and never labels a sample.
        """
        if len(data) < 12:
            return
        # Before the SSRC lookup, so a packet on a restored channel's new
        # SSRC finds its re-keyed slot.
        if self._restore_posted:
            self._apply_pending_restores()

        # Fast SSRC peek before full header parse
        ssrc = struct.unpack_from("!I", data, 8)[0]
        slot = self._slots.get(ssrc)
        if slot is None:
            unknown = self._unknown_ssrcs
            if ssrc in unknown:
                unknown.move_to_end(ssrc)
            else:
                unknown[ssrc] = None
                if len(unknown) > self.MAX_UNKNOWN_SSRCS:
                    unknown.popitem(last=False)
                logger.debug(f"MultiStream: unknown SSRC {ssrc}")
            return

        # Full header parse
        header = parse_rtp_header(data)
        if header is None:
            return

        with slot.lock:
            self._handle_slot_packet(slot, data, header, now, arrival)

    def _handle_slot_packet(self, slot: _ChannelSlot, data: bytes,
                            header: RTPHeader, now: Optional[float],
                            arrival: Optional[float]) -> None:
        """One packet's handling, from accounting through delivery; the
        caller holds slot.lock."""
        slot.last_packet_time = time.time() if now is None else now
        # The first packet arms the output timer too, so a slot whose
        # packets arrive but never come out still trips it.
        if slot.last_output_time == 0.0:
            slot.last_output_time = slot.last_packet_time
        # The first-packet test reads the quality itself, not the
        # slot.first_rtp_timestamp mirror (whose 0 default could not mark
        # "unset" on the quality either).  This header anchor holds only
        # until the first samples: the assembler re-anchors on the first
        # delivered chunk, in case this packet's payload is empty or
        # unparseable.
        quality = slot.quality
        if quality.rtp_packets_received == 0:
            quality.first_rtp_timestamp = header.timestamp
            slot.first_rtp_timestamp = header.timestamp
        quality.rtp_packets_received += 1
        quality.last_rtp_timestamp = header.timestamp

        # Extract payload
        header_len = 12 + (4 * header.csrc_count)
        payload = data[header_len:]
        if not payload:
            return

        # Cross-check the granted encoding against the wire before
        # trusting it (B4 2026-07-24: stale ChannelInfo grant during a
        # channel-creation burst froze S16 while radiod streamed F32).
        if not slot.enc_verified and not header.padding:
            self._verify_slot_encoding(slot, header, len(payload))

        # Parse samples
        samples = parse_rtp_samples(payload, slot.encoding, slot.is_iq)
        if samples is None:
            return

        # Wallclock
        wallclock = rtp_to_utc(header.timestamp, slot.channel_info)

        # Resequencer
        packet = RTPPacket(
            sequence=header.sequence,
            timestamp=header.timestamp,
            ssrc=header.ssrc,
            samples=samples,
            wallclock=wallclock,
            arrival=time.monotonic() if arrival is None else arrival,
        )
        pieces, gaps = slot.resequencer.process_packet_pieces(packet)
        self._route_output(slot, pieces, gaps)

    def _route_output(self, slot: _ChannelSlot, output, gaps) -> None:
        """Hand one resequencer emission to the slot's DeliveryAssembler.

        `output` is a list of pieces (process_packet_pieces/flush_pieces);
        a legacy array (process_packet/flush) or None is accepted too.
        The assembler batches, splits at an interruption, re-bases
        quality.first_rtp_timestamp and keeps gap events even from a call
        with no samples.
        """
        if output is None:
            pieces = []
        elif isinstance(output, np.ndarray):
            pieces = [output] if len(output) else []
        else:
            pieces = output
        if pieces:
            slot.outputs += 1
            # The packet's own host time (the `now` it was handled at), so
            # the output timer runs on the same clock as the health check.
            slot.last_output_time = slot.last_packet_time or time.time()
        slot.delivery().add(pieces, gaps, slot.resequencer.last_chunk_rtp_start,
                            slot.quality, slot.emit)
        slot.first_rtp_timestamp = slot.quality.first_rtp_timestamp

    # ── encoding verification ──

    def _verify_slot_encoding(
        self, slot: _ChannelSlot, header: RTPHeader, payload_len: int
    ) -> None:
        """Cross-check slot.encoding against the actual wire format.

        The encoding radiod GRANTS (cached from ensure_channel's
        ChannelInfo) can be stale: during a channel-creation burst the
        status snapshot may be taken before radiod applies the encoding
        command (B4 reboot 2026-07-24 — every WSPR channel streamed F32
        but the grant said S16, so each 4-byte float was decoded as two
        int16s: 2x the samples, garbage audio, and a slot clock running
        2x real time).  The wire itself is unambiguous: for consecutive
        packets, payload bytes divided by RTP timestamp ticks gives
        bytes per frame.

        After 3 consecutive packet pairs agreeing with slot.encoding the
        slot is marked verified and the check stops.  If 3 consecutive
        pairs instead match the encoding the caller REQUESTED, the slot
        is corrected to it — loudly, since earlier packets were parsed
        wrong.  A stable width matching neither is alarmed once and left
        alone (we have no better candidate than the grant).
        """
        prev = slot.enc_prev
        slot.enc_prev = (header.sequence, header.timestamp, payload_len)
        if prev is None:
            return
        prev_seq, prev_ts, prev_len = prev
        if ((prev_seq + 1) & 0xFFFF) != header.sequence:
            return  # reorder/loss — need adjacent packets to count ticks
        ts_delta = (header.timestamp - prev_ts) & 0xFFFFFFFF
        if not 0 < ts_delta <= 1 << 20:
            return
        if prev_len % ts_delta:
            return  # non-integral bytes/frame: framed codec or oddball
        per_frame = prev_len // ts_delta
        components = 2 if slot.is_iq else 1

        expected = ENCODING_SAMPLE_BYTES.get(slot.encoding)
        if expected is not None and per_frame == expected * components:
            slot.enc_mismatches = 0
            slot.enc_confirms += 1
            if slot.enc_confirms >= 3:
                slot.enc_verified = True
            return

        slot.enc_confirms = 0
        slot.enc_mismatches += 1
        if slot.enc_mismatches < 3:
            return

        requested = slot.requested_encoding
        req_bytes = ENCODING_SAMPLE_BYTES.get(requested)
        freq_mhz = slot.frequency_hz / 1e6
        if (
            requested != slot.encoding
            and req_bytes is not None
            and per_frame == req_bytes * components
        ):
            logger.error(
                f"ENCODING MISMATCH ssrc={slot.channel_info.ssrc} "
                f"({freq_mhz:.3f} MHz): granted encoding "
                f"{slot.encoding} implies {expected} B/sample but wire "
                f"carries {per_frame} B/frame — matches the REQUESTED "
                f"encoding {requested}; correcting.  Samples parsed "
                f"before this point were garbage (stale ChannelInfo "
                f"grant during channel setup?)"
            )
            slot.encoding = requested
        else:
            logger.error(
                f"ENCODING MISMATCH ssrc={slot.channel_info.ssrc} "
                f"({freq_mhz:.3f} MHz): wire carries {per_frame} B/frame "
                f"but granted encoding {slot.encoding} implies "
                f"{expected} B/sample x {components} and requested "
                f"encoding {requested} does not match either — leaving "
                f"grant in place; decoded audio is suspect"
            )
        slot.enc_verified = True

    # ── delivery ──

    @staticmethod
    def _deliver(slot: _ChannelSlot) -> None:
        """Deliver everything the slot's assembler holds (stop, restore).
        Counters (including total_samples_expected, which keeps
        completeness_pct honest) are the assembler's."""
        slot.delivery().flush(slot.quality, slot.emit)

    # ── health monitor ──

    def _check_interval(self) -> float:
        return min(1.0, self._drop_timeout_sec / 4)

    def _health_monitor_loop(self) -> None:
        time.sleep(10.0)
        check_interval = self._check_interval()

        while self._running:
            time.sleep(check_interval)
            if not self._running:
                break
            self._health_check(time.time())

    def _health_check(self, now: float) -> None:
        """One pass of the health monitor at host time `now`: drop a
        silent, wedged or never-started slot once, and try to restore each
        dropped one."""
        check_interval = self._check_interval()
        timeout = self._drop_timeout_sec
        for ssrc, slot in list(self._slots.items()):
            if slot.dropped:
                self._attempt_restore(ssrc, slot, now)
            elif slot.last_packet_time > 0:
                silence = now - slot.last_packet_time
                if silence > timeout:
                    self._handle_drop(
                        ssrc, slot,
                        f"No packets for {silence:.1f}s "
                        f"(timeout: {timeout}s)",
                    )
                elif (slot.last_output_time > 0 and
                      now - slot.last_output_time > timeout):
                    self._handle_drop(
                        ssrc, slot,
                        f"packets arriving but no output for "
                        f"{now - slot.last_output_time:.1f}s "
                        f"(timeout: {timeout}s)",
                    )
                elif self._gap_storm(slot, check_interval):
                    self._handle_drop(
                        ssrc, slot,
                        f"gap storm: ≥{self._gap_storm_rate:.0f} gaps/s "
                        f"sustained {self._gap_storm_window:.0f}s — "
                        f"wedged/stale subscription",
                    )
                elif slot.restore_unconfirmed:
                    self._confirm_restore(slot, now)
            elif slot.watch_since > 0 and now - slot.watch_since > timeout:
                self._handle_drop(
                    ssrc, slot,
                    f"No first packet for {now - slot.watch_since:.1f}s "
                    f"(timeout: {timeout}s)",
                )

    def _gap_storm(self, slot: _ChannelSlot, interval: float) -> bool:
        """True once the resequencer gap rate has stayed pathological for the
        configured window.  Packets are still arriving (silence-drop misses
        this), but the stream is delivering shredded audio — a stale/wedged
        subscription that a re-subscribe fixes.
        """
        gaps = slot.resequencer.stats.gaps_detected
        delta = max(0, gaps - slot.last_gaps)   # max(0,…) survives a restore reset
        slot.last_gaps = gaps
        if interval > 0 and (delta / interval) >= self._gap_storm_rate:
            slot.gap_storm_secs += interval
        else:
            slot.gap_storm_secs = 0.0
        if slot.gap_storm_secs >= self._gap_storm_window:
            slot.gap_storm_secs = 0.0           # _handle_drop → _attempt_restore follows
            return True
        return False

    def _confirm_restore(self, slot: _ChannelSlot, now: float) -> None:
        """End the outage a restore answered, once this health check finds
        the slot healthy: packets and output within drop_timeout_sec, output
        since the restore, and no gap storm building."""
        timeout = self._drop_timeout_sec
        if (now - slot.last_packet_time <= timeout
                and slot.last_output_time > 0
                and now - slot.last_output_time <= timeout
                and slot.outputs > slot.outputs_at_restore
                and slot.gap_storm_secs == 0.0):
            slot.restore_unconfirmed = False
            slot.quiet_drop = False
            logger.debug(
                f"MultiStream: {slot.frequency_hz/1e6:.3f} MHz healthy "
                f"again; outage over")

    def _handle_drop(self, ssrc: int, slot: _ChannelSlot, reason: str) -> None:
        if slot.restore_unconfirmed:
            # The health check has not seen the slot healthy since its
            # restore (silence, a wedge or a gap storm): the same outage
            # goes on.  Re-ask radiod, but tell nobody again.
            logger.info(
                f"MultiStream: {slot.frequency_hz/1e6:.3f} MHz not healthy "
                f"since its restore ({reason}); re-asking quietly"
            )
            slot.quiet_drop = True
            slot.dropped = True
            return
        logger.warning(
            f"MultiStream: {slot.frequency_hz/1e6:.3f} MHz dropped — {reason}"
        )
        slot.quiet_drop = False
        slot.dropped = True
        if slot.on_stream_dropped:
            try:
                slot.on_stream_dropped(reason)
            except Exception:
                logger.exception("Error in on_stream_dropped callback")

    def _attempt_restore(self, ssrc: int, slot: _ChannelSlot,
                         now: Optional[float] = None) -> None:
        """Re-provision a dropped slot's channel (monitor thread).

        ensure_channel runs here, outside any lock (it waits on radiod).
        On success the monitor posts the restore to the slot, restarts its
        silence clock and fires on_stream_restored; the receive thread
        applies the posted restore (_apply_pending_restores), so on_samples
        only ever runs on the receive thread.
        """
        if now is None:
            now = time.time()
        try:
            channel_info = self._control.ensure_channel(
                frequency_hz=slot.frequency_hz,
                preset=slot.preset,
                sample_rate=slot.sample_rate,
                agc_enable=slot.agc_enable,
                gain=slot.gain,
                encoding=slot.requested_encoding,
                low_edge=slot.low_edge,
                high_edge=slot.high_edge,
                kaiser_beta=slot.kaiser_beta,
                lifetime=slot.lifetime,
            )
        except Exception as e:
            logger.warning(
                f"MultiStream: restore failed for "
                f"{slot.frequency_hz/1e6:.3f} MHz: {e}"
            )
            return

        # The granted wire encoding is the authority for parsing (same rule
        # as add_channel(); parsing with a stale dtype NaN-poisons samples).
        granted = (getattr(channel_info, 'encoding', 0)
                   or slot.requested_encoding)
        # Restart the silence clock: left at the last packet before the
        # outage, it made the next health check drop the channel again,
        # once a second until packets returned.  The restored channel gets
        # a full drop_timeout_sec to deliver.
        slot.last_packet_time = now
        slot.last_output_time = 0.0
        slot.gap_storm_secs = 0.0
        slot.dropped = False
        slot.restore_unconfirmed = True
        slot.outputs_at_restore = slot.outputs
        if slot.quiet_drop:
            # A re-ask within one outage.  Nothing changed: no restore and
            # no callback.  radiod moved the channel (a new SSRC or a new
            # granted encoding): post the recreated restore and fire
            # on_stream_restored again, the one exception to "once per
            # outage" (ruling R14).  The callback carries news: a client
            # that refreshes the channel's lifetime learns the new SSRC
            # only here, and radiod would reap a channel nobody refreshes.
            slot.quiet_drop = False
            changed = (channel_info.ssrc != ssrc
                       or granted != slot.encoding)
            logger.info(
                f"MultiStream: {slot.frequency_hz/1e6:.3f} MHz re-asked "
                f"quietly (SSRC={channel_info.ssrc}, "
                f"{'changed: restore posted' if changed else 'unchanged'})"
            )
            if not changed:
                return
        # One assignment publishes the restore; then raise the flag.
        slot.pending_restore = _PendingRestore(ssrc, channel_info, granted)
        self._restore_posted = True

        logger.info(
            f"MultiStream: {slot.frequency_hz/1e6:.3f} MHz restored "
            f"(SSRC={channel_info.ssrc})"
        )
        callback = slot.on_stream_restored
        if callback:
            try:
                callback(channel_info)
            except Exception:
                logger.exception("Error in on_stream_restored callback")

    def _apply_pending_restores(self) -> None:
        """Apply every restore the monitor posted (receive thread; also
        stop(), and a harness that drives MultiStream without threads).

        Under the slot's lock: deliver the pending batch (the assembler
        only; the resequencer keeps its buffered packets, ruling R2), then
        pick the line:
        - same SSRC and same granted encoding: radiod's channel, and its
          RTP clock, survived; resequencer, quality and assembler stay, so
          returning packets fill or interrupt by the resequencer's rules
          and an outage stays one epoch;
        - otherwise a fresh resequencer, and the next delivery opens epoch
          `channel_recreated`; quality and assembler stay, so epoch
          numbers and totals continue.
        """
        # Clear first: a restore posted during the scan raises it again.
        self._restore_posted = False
        for slot in list(self._slots.values()):
            if slot.pending_restore is not None:
                self._apply_restore(slot)

    def _apply_restore(self, slot: _ChannelSlot) -> None:
        with slot.lock:
            pr = slot.pending_restore
            if pr is None:
                return
            slot.pending_restore = None
            new_ssrc = pr.channel_info.ssrc
            same_line = (new_ssrc == pr.old_ssrc
                         and pr.granted_encoding == slot.encoding)
            assembler = slot.delivery()
            assembler.flush(slot.quality, slot.emit)
            if not same_line:
                slot.resequencer = PacketResequencer(
                    buffer_size=self._resequence_buffer_size,
                    samples_per_packet=self._samples_per_packet,
                    sample_rate=slot.sample_rate,
                )
                # The fresh resequencer counts positions from 0 (R5).
                assembler.resequencer_replaced()
                assembler.new_epoch(EPOCH_CHANNEL_RECREATED)
                # A new wire format: verify it afresh.
                slot.enc_prev = None
                slot.enc_confirms = 0
                slot.enc_mismatches = 0
                slot.enc_verified = False
            if new_ssrc != pr.old_ssrc:
                if self._slots.get(pr.old_ssrc) is slot:
                    del self._slots[pr.old_ssrc]
                self._slots[new_ssrc] = slot
            slot.channel_info = pr.channel_info
            slot.encoding = pr.granted_encoding
            slot.last_gaps = slot.resequencer.stats.gaps_detected
        logger.debug(
            "MultiStream: %.3f MHz restore applied (SSRC=%d, %s)",
            slot.frequency_hz / 1e6, new_ssrc,
            "same line" if same_line else EPOCH_CHANNEL_RECREATED)
