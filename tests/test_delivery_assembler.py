"""DeliveryAssembler: batching, 1 s pieces, gap shares, epochs (3.31 contract).

Every sample's value is its stream offset + 1 (a fill reads 0), so any
delivered sample can be checked against the position the quality claims.
Gap positions follow the resequencer's count: the stream offset of the
event, counting every sample emitted since the stream began.
"""
import numpy as np

from ka9q._delivery import DeliveryAssembler, MAX_DELIVERY_SECONDS
from ka9q.resequencer import ZeroRun
from ka9q.stream_quality import (
    EPOCH_GAP_TOO_LONG,
    EPOCH_SEQUENCE_RESTART,
    EPOCH_START,
    GapEvent,
    GapSource,
    StreamQuality,
)

RATE = 12_000
CAP = int(RATE * MAX_DELIVERY_SECONDS)
F32 = np.dtype(np.float32)


def ramp(start, n):
    """n samples whose values are their stream offsets + 1."""
    return np.arange(start + 1, start + n + 1, dtype=np.float32)


def fill(pos, n, packets=3):
    return GapEvent(source=GapSource.NETWORK_LOSS, position_samples=pos,
                    duration_samples=n, timestamp_utc="t",
                    packets_affected=packets)


def interruption(pos, reason, measured=None):
    return GapEvent(source=GapSource.STREAM_INTERRUPTION, position_samples=pos,
                    duration_samples=0, timestamp_utc="t", reason=reason,
                    measured_samples=measured)


class Sink:
    def __init__(self):
        self.got = []

    def __call__(self, samples, quality):
        self.got.append((samples, quality))


def check_positions(got):
    """Every delivery starts where the last one ended, and each sample
    that is not a fill carries its own stream offset + 1."""
    pos = got[0][1].batch_start_sample
    for samples, q in got:
        assert q.batch_start_sample == pos
        assert q.batch_samples_delivered == len(samples)
        idx = np.arange(pos + 1, pos + len(samples) + 1, dtype=np.float32)
        real = samples != 0
        assert np.array_equal(samples[real], idx[real])
        pos += len(samples)


def test_a_twenty_second_fill_arrives_in_one_second_pieces():
    asm = DeliveryAssembler(RATE, deliver_interval=10)
    q, sink = StreamQuality(), Sink()
    head, run = RATE // 10, RATE * 20
    pieces = [ramp(0, head), ZeroRun(run, F32), ramp(head + run, head)]
    asm.add(pieces, [fill(head, run, packets=1000)], 1000, q, sink)
    asm.flush(q, sink)
    got = sink.got

    sizes = [len(s) for s, _ in got]
    assert max(sizes) <= CAP and sum(sizes) == CAP * 20 + 2 * head
    check_positions(got)

    fills = [g for _, qq in got for g in qq.batch_gaps
             if g.source is GapSource.NETWORK_LOSS]
    assert len(fills) == 21          # 0.9 s + 19 x 1 s + 0.1 s
    assert sum(g.duration_samples for g in fills) == run
    assert fills[0].position_samples == head
    for a, b in zip(fills, fills[1:]):
        assert a.position_samples + a.duration_samples == b.position_samples
    # Each share sits inside its own delivery.
    for _, qq in got:
        for g in qq.batch_gaps:
            assert qq.batch_start_sample <= g.position_samples
            assert (g.position_samples + g.duration_samples
                    <= qq.batch_start_sample + qq.batch_samples_delivered)
    # packets_affected rides the first share only.
    assert fills[0].packets_affected == 1000
    assert all(g.packets_affected == 0 for g in fills[1:])
    # Accounting: one event, the whole fill, every sample.
    assert q.total_gap_events == 1
    assert q.total_gaps_filled == run
    assert q.total_samples_delivered == CAP * 20 + 2 * head
    assert q.total_samples_expected == q.total_samples_delivered


def test_delivered_rtp_start_is_continuous_and_wraps():
    asm = DeliveryAssembler(RATE, deliver_interval=10)
    q, sink = StreamQuality(), Sink()
    start = 2**32 - 6000
    run = 28_000
    pieces = [ramp(0, 1000), ZeroRun(run, F32), ramp(1000 + run, 1000)]
    asm.add(pieces, [fill(1000, run)], start, q, sink)
    asm.flush(q, sink)
    got = sink.got

    assert [len(s) for s, _ in got] == [CAP, CAP, 6000]
    rtps = [qq.delivered_rtp_start for _, qq in got]
    assert rtps == [start, (start + CAP) & 0xFFFFFFFF,
                    (start + 2 * CAP) & 0xFFFFFFFF]
    assert all(0 <= r <= 0xFFFFFFFF for r in rtps)
    assert rtps[1] == 6000           # wrapped inside the fill


def test_first_delivery_opens_epoch_one_start():
    asm = DeliveryAssembler(RATE, deliver_interval=2)
    q, sink = StreamQuality(), Sink()
    for k in range(4):
        asm.add([ramp(k * 240, 240)], [], 5000 + k * 240, q, sink)
    got = sink.got

    assert len(got) == 2
    first, second = got[0][1], got[1][1]
    assert (first.epoch, first.epoch_reason, first.epoch_start) == \
        (1, EPOCH_START, True)
    assert first.measured_gap_samples is None
    assert (second.epoch, second.epoch_reason, second.epoch_start) == \
        (1, EPOCH_START, False)
    assert second.delivered_rtp_start == 5000 + 480
    check_positions(got)


def test_interruption_opens_a_new_epoch_at_its_position():
    # Review Focus 1: an interruption and a long fill in one emission.
    asm = DeliveryAssembler(RATE, deliver_interval=10)
    q, sink = StreamQuality(), Sink()
    pre = RATE // 2
    asm.add([ramp(0, pre)], [], 100, q, sink)
    assert sink.got == []

    measured = RATE * 90
    lead, run, tail = 2400, RATE * 3 // 2, 2400
    post_rtp = 77_000_000
    pieces = [ramp(pre, lead), ZeroRun(run, F32),
              ramp(pre + lead + run, tail)]
    gaps = [interruption(pre, EPOCH_GAP_TOO_LONG, measured),
            fill(pre + lead, run)]
    asm.add(pieces, gaps, post_rtp, q, sink)
    asm.flush(q, sink)
    got = sink.got

    # The old epoch ends exactly at the interruption.
    assert len(got[0][0]) == pre
    assert got[0][1].epoch == 1 and got[0][1].batch_gaps == []
    # The new epoch opens on the post-break sample, labelled by its RTP.
    opener = got[1][1]
    assert (opener.epoch, opener.epoch_start, opener.epoch_reason) == \
        (2, True, EPOCH_GAP_TOO_LONG)
    assert opener.batch_start_sample == pre
    assert opener.delivered_rtp_start == post_rtp
    assert opener.batch_samples_delivered == CAP
    breaks = [g for g in opener.batch_gaps
              if g.source is GapSource.STREAM_INTERRUPTION]
    assert len(breaks) == 1 and breaks[0].position_samples == pre
    # The fill's shares sit at their true positions and tile the fill.
    fills = [g for _, qq in got for g in qq.batch_gaps
             if g.source is GapSource.NETWORK_LOSS]
    assert [(g.position_samples, g.duration_samples) for g in fills] == [
        (pre + lead, CAP - lead), (pre + CAP, run - (CAP - lead))]
    assert all(qq.epoch == 2 and not qq.epoch_start for _, qq in got[2:])
    check_positions(got)
    # Re-based: first_rtp_timestamp + total_samples_delivered names the
    # next sample's RTP across the break.
    assert q.first_rtp_timestamp == (post_rtp - pre) & 0xFFFFFFFF
    assert ((q.first_rtp_timestamp + q.total_samples_delivered)
            & 0xFFFFFFFF) == (post_rtp + lead + run + tail) & 0xFFFFFFFF


def test_measured_length_rides_the_epoch_start_only():
    asm = DeliveryAssembler(RATE, deliver_interval=1)
    q, sink = StreamQuality(), Sink()
    asm.add([ramp(0, 240)], [], 0, q, sink)
    asm.add([ramp(240, 240)], [interruption(240, EPOCH_GAP_TOO_LONG, 999_999)],
            50_000, q, sink)
    asm.add([ramp(480, 240)], [], 50_240, q, sink)
    got = [qq for _, qq in sink.got]

    assert [g.epoch for g in got] == [1, 2, 2]
    assert [g.epoch_start for g in got] == [True, True, False]
    assert [g.measured_gap_samples for g in got] == [None, 999_999, None]
    assert got[2].epoch_reason == EPOCH_GAP_TOO_LONG


def test_a_raising_emit_keeps_continuity():
    # Review Focus 4: the delivery after a raising callback continues the
    # one that raised.
    asm = DeliveryAssembler(RATE, deliver_interval=1)
    q, seen = StreamQuality(), []

    def emit(samples, quality):
        seen.append((samples, quality))
        if len(seen) == 1:
            raise RuntimeError("consumer bug")

    start = 2**32 - 100
    asm.add([ramp(0, 240)], [], start, q, emit)
    asm.add([ramp(240, 240)], [], (start + 240) & 0xFFFFFFFF, q, emit)

    assert len(seen) == 2
    a, b = seen[0][1], seen[1][1]
    assert b.batch_start_sample == a.batch_start_sample + 240
    assert b.delivered_rtp_start == (a.delivered_rtp_start + 240) & 0xFFFFFFFF
    assert b.epoch == a.epoch and not b.epoch_start
    assert q.total_samples_delivered == 480
    check_positions(seen)


def test_new_epoch_marks_only_the_next_delivery():
    asm = DeliveryAssembler(RATE, deliver_interval=1)
    q, sink = StreamQuality(), Sink()
    asm.add([ramp(0, 240)], [], 0, q, sink)
    asm.new_epoch(EPOCH_SEQUENCE_RESTART, 1234)
    asm.add([ramp(240, 240)], [], 240, q, sink)
    asm.add([ramp(480, 240)], [], 480, q, sink)
    got = [qq for _, qq in sink.got]

    assert [g.epoch for g in got] == [1, 2, 2]
    assert [g.epoch_start for g in got] == [True, True, False]
    assert [g.epoch_reason for g in got] == \
        [EPOCH_START, EPOCH_SEQUENCE_RESTART, EPOCH_SEQUENCE_RESTART]
    assert [g.measured_gap_samples for g in got] == [None, 1234, None]


def test_a_delivery_never_aliases_a_packet_buffer():
    asm = DeliveryAssembler(RATE, deliver_interval=2)
    q, sink = StreamQuality(), Sink()
    packet = ramp(0, 240)
    asm.add([packet], [], 0, q, sink)
    packet[:] = -1                     # the receive path reuses its buffer
    asm.add([ramp(240, 240)], [], 240, q, sink)
    samples = sink.got[0][0]
    assert not np.shares_memory(samples, packet)
    check_positions(sink.got)


def block_drop(pos, n):
    return GapEvent(source=GapSource.RADIOD_BLOCK_DROP, position_samples=pos,
                    duration_samples=n, timestamp_utc="t", packets_affected=2)


def test_a_block_drop_splits_into_per_delivery_shares():
    """R9(a): radiod's zero block carries zeros like a fill, so its event
    splits across the deliveries it spans; no share spills past its own."""
    asm = DeliveryAssembler(RATE, deliver_interval=10)
    q, sink = StreamQuality(), Sink()
    head, run = RATE // 2, RATE
    zeros = np.zeros(run, dtype=np.float32)
    asm.add([ramp(0, head), zeros, ramp(head + run, head)],
            [block_drop(head, run)], 0, q, sink)
    asm.flush(q, sink)
    shares = [(g, qq) for _, qq in sink.got for g in qq.batch_gaps]
    assert [(g.position_samples, g.duration_samples) for g, _ in shares] \
        == [(head, CAP - head), (CAP, run - (CAP - head))]
    assert [g.packets_affected for g, _ in shares] == [2, 0]
    for g, qq in shares:
        assert qq.batch_start_sample <= g.position_samples
        assert (g.position_samples + g.duration_samples
                <= qq.batch_start_sample + qq.batch_samples_delivered)
    assert q.total_gaps_filled == run
    assert q.total_gap_events == 1


def test_a_fill_lying_before_the_delivery_is_dropped_with_a_warning(caplog):
    """R9(b): a fill whose range lies wholly before the delivery start (a
    fresh resequencer counting from 0 without resequencer_replaced) is
    dropped, not sent as a zero-length share."""
    asm = DeliveryAssembler(RATE, deliver_interval=1)
    q, sink = StreamQuality(), Sink()
    asm.add([ramp(0, 500)], [], 0, q, sink)
    with caplog.at_level("WARNING", logger="ka9q._delivery"):
        asm.add([np.ones(100, np.float32), ZeroRun(50, F32)],
                [fill(100, 50)], 500, q, sink)
    assert sink.got[-1][1].batch_gaps == []
    assert any("before" in r.getMessage() for r in caplog.records)


def test_new_epoch_warns_when_samples_sit_buffered(caplog):
    """R9(c)."""
    asm = DeliveryAssembler(RATE, deliver_interval=10)
    q, sink = StreamQuality(), Sink()
    asm.add([ramp(0, 100)], [], 0, q, sink)
    asm.flush(q, sink)
    asm.add([ramp(100, 100)], [], 100, q, sink)
    with caplog.at_level("WARNING", logger="ka9q._delivery"):
        asm.new_epoch("x")
    assert any("buffered" in r.getMessage() for r in caplog.records)
