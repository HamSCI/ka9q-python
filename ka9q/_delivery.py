"""
DeliveryAssembler: turns resequencer emissions into deliveries.

RadiodStream and MultiStream both feed it the resequencer's pieces (sample
arrays and ZeroRun fill counts) and its gap events.  It batches them, cuts
deliveries of at most max_delivery_seconds, splits each zero fill across
the deliveries it spans, marks continuity epochs, and keeps the delivery
counters on the stream's StreamQuality.

Gap positions: a GapEvent's position_samples counts every sample emitted
since the stream began.  The assembler counts the same way (delivered plus
buffered), so it reads the resequencer's positions directly while one
resequencer feeds it from the stream's first sample.  A fresh resequencer
counts from 0 again: the stream calls resequencer_replaced() when it builds
one, and the assembler offsets that resequencer's positions by the samples
it had taken before.
"""

import dataclasses
import logging
from typing import Callable, List, Optional

import numpy as np

from .resequencer import ZeroRun
from .stream_quality import EPOCH_START, GapEvent, GapSource, StreamQuality

logger = logging.getLogger(__name__)

MAX_DELIVERY_SECONDS = 1.0

#: Gap events an assembler holds for its next delivery, at most.  A stream
#: of nothing but empty payloads yields an event per packet and no
#: delivery; past this the oldest events that carry no zeros get dropped.
MAX_PENDING_GAP_EVENTS = 1024

_RTP_MASK = 0xFFFFFFFF

Emit = Callable[[np.ndarray, StreamQuality], None]


def _length(piece) -> int:
    return piece.n if isinstance(piece, ZeroRun) else len(piece)


class _PendingGap:
    """A gap event waiting for delivery; an event that carries zeros keeps
    its undelivered part in (pos, remaining)."""
    __slots__ = ("event", "pos", "remaining", "first_share")

    def __init__(self, event: GapEvent, pos: int):
        self.event = event
        self.pos = pos
        self.remaining = event.duration_samples
        self.first_share = True

    @property
    def splits(self) -> bool:
        """True for every event that carries zeros (a NETWORK_LOSS fill, a
        RADIOD_BLOCK_DROP): it splits into per-delivery shares, so none of
        its zeros spill past the delivery that holds them."""
        return self.event.duration_samples > 0


class DeliveryAssembler:
    """Batches one stream's resequencer emissions into deliveries.

    A delivery leaves when deliver_interval emissions (add calls that
    carried samples) have arrived, or when the buffered samples reach
    int(sample_rate * max_delivery_seconds); no delivery holds more.
    """

    def __init__(self, sample_rate: int, deliver_interval: int,
                 max_delivery_seconds: float = MAX_DELIVERY_SECONDS):
        self.sample_rate = sample_rate
        self.deliver_interval = deliver_interval
        self.max_samples = max(1, int(sample_rate * max_delivery_seconds))
        # Buffered pieces as [piece, owned]: an unowned array still belongs
        # to the caller (a packet buffer) and is copied before add returns.
        self._pieces: List[list] = []
        self._buffered = 0
        self._gaps: List[_PendingGap] = []
        self._emissions = 0
        self._pending_rtp_start: Optional[int] = None
        self._next_epoch = (EPOCH_START, None)
        self._delivered_any = False
        # Samples taken by add() in all, and the offset added to the
        # positions of the current resequencer (see resequencer_replaced).
        self._samples_in = 0
        self._pos_offset = 0
        # Set by new_epoch(), and from the start: the next add() with
        # samples re-bases quality.first_rtp_timestamp from its chunk
        # label.  The stream sets the anchor from the first packet's
        # header, but a first packet with an empty or unparseable payload
        # delivers nothing; the first delivered sample is the anchor.
        self._rebase_anchor = True
        # Gap events dropped past MAX_PENDING_GAP_EVENTS: in all, and since
        # the last warning.
        self.gap_events_dropped = 0
        self._dropped_unreported = 0

    # ── public ──

    def add(self, pieces, gaps, chunk_rtp_start: Optional[int],
            quality: StreamQuality, emit: Emit) -> None:
        """Take one resequencer emission and deliver whatever is due.

        A STREAM_INTERRUPTION opens its emission (the resequencer never
        shares an emission across a break): everything buffered before it
        leaves as its own delivery, the next delivery opens a new epoch,
        and quality.first_rtp_timestamp is re-based so that
        first_rtp_timestamp + total_samples_delivered names the RTP of the
        next sample.
        """
        n_new = sum(_length(p) for p in pieces)
        breaks = [g for g in gaps
                  if g.source is GapSource.STREAM_INTERRUPTION]
        if n_new and breaks:
            self._deliver_all(quality, emit)
            first = breaks[0]
            self.new_epoch(first.reason, first.measured_samples)
        if n_new and self._rebase_anchor:
            # The first samples since new_epoch(): a new RTP line may start
            # here (an interruption, or a channel the stream recreated).
            self._rebase_anchor = False
            if chunk_rtp_start is not None:
                quality.first_rtp_timestamp = (
                    chunk_rtp_start - quality.total_samples_delivered
                    - self._buffered
                ) & _RTP_MASK

        # Gap events are kept even from a call that carried no samples.
        base = quality.total_samples_delivered + self._buffered
        for g in gaps:
            pos = g.position_samples + self._pos_offset
            if g.source is GapSource.STREAM_INTERRUPTION and n_new:
                if pos != base:
                    logger.warning(
                        "DeliveryAssembler: interruption at sample %d does "
                        "not open its emission (sample %d); placing it at %d",
                        pos, base, base)
                pos = base
            self._gaps.append(_PendingGap(g, pos))
        if len(self._gaps) > MAX_PENDING_GAP_EVENTS:
            self._trim_gaps()

        if not n_new:
            return
        if not self._buffered:
            self._pending_rtp_start = (None if chunk_rtp_start is None
                                       else chunk_rtp_start & _RTP_MASK)
        for p in pieces:
            if _length(p):
                self._pieces.append([p, isinstance(p, ZeroRun)])
        self._buffered += n_new
        self._samples_in += n_new
        self._emissions += 1

        count_due = self._emissions >= self.deliver_interval
        while self._buffered >= self.max_samples:
            self._deliver(self.max_samples, quality, emit)
        if count_due and self._buffered:
            self._deliver(self._buffered, quality, emit)

        # What stays buffered must not alias the caller's packet buffers.
        for entry in self._pieces:
            if not entry[1]:
                entry[0] = entry[0].copy()
                entry[1] = True

    def flush(self, quality: StreamQuality, emit: Emit) -> None:
        """Deliver everything buffered, in pieces of at most the cap."""
        self._deliver_all(quality, emit)

    def new_epoch(self, reason: str,
                  measured_gap_samples: Optional[int] = None) -> None:
        """Make the next delivery open a new epoch.  Deliver (flush) what
        is buffered first: the buffered samples belong to the old epoch.
        Before the first delivery ever, the stream has not started yet, so
        epoch 1 still opens with reason `start`.  Either way the next add()
        that carries samples re-bases quality.first_rtp_timestamp from its
        chunk label, since the new epoch may run on a new RTP line."""
        if self._buffered:
            logger.warning(
                "DeliveryAssembler: new epoch (%s) with %d samples still "
                "buffered; they will open the new epoch", reason,
                self._buffered)
        self._rebase_anchor = True
        if self._delivered_any:
            self._next_epoch = (reason, measured_gap_samples)

    def continue_epochs(self, last_epoch: int, reason: str,
                        quality: StreamQuality) -> None:
        """Continue the epoch count of a stream this one replaces.  Before
        this assembler's first delivery: quality.epoch takes the old
        stream's last epoch, so the first delivery opens epoch
        last_epoch + 1 with `reason` instead of epoch 1 `start`."""
        if self._delivered_any or last_epoch <= 0:
            return
        quality.epoch = last_epoch
        self._next_epoch = (reason, None)
        self._rebase_anchor = True

    def resequencer_replaced(self) -> None:
        """The stream built a fresh resequencer, whose positions count from
        0 again.  From now on, offset its gap positions by every sample
        this assembler has taken, so they keep naming true stream
        offsets."""
        self._pos_offset = self._samples_in

    # ── internals ──

    def _trim_gaps(self) -> None:
        """Drop the oldest pending events that carry no zeros until at most
        MAX_PENDING_GAP_EVENTS remain.  An event that carries zeros stays:
        every inserted zero must be reported, and such events are bounded
        by the samples buffered with them."""
        excess = len(self._gaps) - MAX_PENDING_GAP_EVENTS
        keep = []
        for pg in self._gaps:
            if excess > 0 and not pg.splits:
                excess -= 1
                self.gap_events_dropped += 1
                self._dropped_unreported += 1
                continue
            keep.append(pg)
        self._gaps = keep
        if self._dropped_unreported == self.gap_events_dropped \
                or self._dropped_unreported >= MAX_PENDING_GAP_EVENTS:
            self._report_dropped()

    def _report_dropped(self) -> None:
        if self._dropped_unreported:
            logger.warning(
                "DeliveryAssembler: dropped %d gap events that carried no "
                "zeros (more than %d waited for a delivery); %d in all",
                self._dropped_unreported, MAX_PENDING_GAP_EVENTS,
                self.gap_events_dropped)
            self._dropped_unreported = 0

    def _deliver_all(self, quality: StreamQuality, emit: Emit) -> None:
        while self._buffered:
            self._deliver(min(self._buffered, self.max_samples),
                          quality, emit)

    def _take(self, n: int) -> np.ndarray:
        """The next n buffered samples as one new array; a ZeroRun becomes
        zeros only for the slice taken."""
        parts = []
        need = n
        while need:
            entry = self._pieces[0]
            piece = entry[0]
            k = min(need, _length(piece))
            if isinstance(piece, ZeroRun):
                parts.append(np.zeros(k, dtype=piece.dtype))
                rest = ZeroRun(piece.n - k, piece.dtype) if k < piece.n else None
            else:
                parts.append(piece[:k])
                rest = piece[k:] if k < len(piece) else None
            if rest is None:
                self._pieces.pop(0)
            else:
                entry[0] = rest
            need -= k
        self._buffered -= n
        # concatenate always returns a new array, so nothing aliases a
        # packet buffer.
        return np.concatenate(parts)

    def _shares(self, start: int, end: int):
        """This delivery's share of every pending gap, as new GapEvents,
        and the number of events delivered here for the first time."""
        shares, new_events, keep = [], 0, []
        for pg in self._gaps:
            if pg.splits:
                if pg.pos + pg.remaining <= start:
                    # Its zeros lie wholly in samples already delivered:
                    # a position from a resequencer the assembler was not
                    # told about.  A zero-length share would mislead.
                    logger.warning(
                        "DeliveryAssembler: dropping %s gap at %d (+%d), "
                        "which lies before the delivery start %d",
                        pg.event.source.value, pg.pos, pg.remaining, start)
                    continue
                take = max(0, min(pg.pos + pg.remaining, end)
                           - max(pg.pos, start))
                if take == 0 and pg.pos >= end:
                    keep.append(pg)
                    continue
                pos = max(pg.pos, start)
                shares.append(dataclasses.replace(
                    pg.event, position_samples=pos, duration_samples=take,
                    packets_affected=(pg.event.packets_affected
                                      if pg.first_share else 0)))
                new_events += pg.first_share
                pg.first_share = False
                pg.remaining -= (pos - pg.pos) + take
                pg.pos = pos + take
                if pg.remaining > 0:
                    keep.append(pg)
            elif pg.pos < end:
                shares.append(dataclasses.replace(pg.event,
                                                  position_samples=pg.pos))
                new_events += 1
            else:
                keep.append(pg)
        self._gaps = keep
        return shares, new_events

    def _deliver(self, n: int, quality: StreamQuality, emit: Emit) -> None:
        self._report_dropped()
        start = quality.total_samples_delivered
        samples = self._take(n)
        shares, new_events = self._shares(start, start + n)

        quality.batch_start_sample = start
        quality.batch_samples_delivered = n
        quality.batch_gaps = shares
        quality.delivered_rtp_start = self._pending_rtp_start
        quality.sample_rate = self.sample_rate
        quality.total_samples_delivered += n
        # Fills keep the sample count whole, so expected tracks delivered
        # and the loss is carried by total_gaps_filled.
        quality.total_samples_expected += n
        quality.total_gaps_filled += sum(g.duration_samples for g in shares)
        quality.total_gap_events += new_events

        if self._next_epoch is not None:
            quality.epoch += 1
            quality.epoch_reason, quality.measured_gap_samples = \
                self._next_epoch
            quality.epoch_start = True
            self._next_epoch = None
        else:
            quality.epoch_start = False
            quality.measured_gap_samples = None
        self._delivered_any = True

        # Advance before emitting, so a raising callback cannot break the
        # continuity of the next delivery.
        if self._pending_rtp_start is not None:
            self._pending_rtp_start = (
                self._pending_rtp_start + n) & _RTP_MASK
        self._emissions = 0

        try:
            emit(samples, quality.copy())
        except Exception:
            logger.exception("DeliveryAssembler: sample callback raised")
