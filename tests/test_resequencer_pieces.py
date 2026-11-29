"""PacketResequencer 3.31: fills as counts (ZeroRun), a 60 s fill limit at
every rate, a reason on every STREAM_INTERRUPTION, and a plausibility check
that judges a forward gap by host arrival times (never labels a sample)."""
import logging
import tracemalloc

import numpy as np
import pytest

from ka9q import (EPOCH_GAP_TOO_LONG, EPOCH_IMPLAUSIBLE_GAP,
                  EPOCH_RTP_BACKWARD, EPOCH_SEQUENCE_RESTART)
from ka9q.resequencer import (PacketResequencer, RTPPacket, ZeroRun,
                              materialize)
from ka9q.stream_quality import GapSource

M32 = 1 << 32


@pytest.fixture(autouse=True)
def _quiet():
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


def _pkts(seq0, ts0, n, spp, arrival0, rate, dtype=np.complex64):
    """n consecutive packets from (seq0, ts0); arrival advances by the
    packet's duration (None when arrival0 is None)."""
    out = []
    for i in range(n):
        arr = None if arrival0 is None else arrival0 + i * spp / rate
        out.append(RTPPacket(sequence=(seq0 + i) & 0xFFFF,
                             timestamp=(ts0 + i * spp) % M32, ssrc=1,
                             samples=np.ones(spp, dtype=dtype),
                             arrival=arr))
    return out


def _feed(r, packets):
    pieces, gaps = [], []
    for p in packets:
        pc, g = r.process_packet_pieces(p)
        pieces.extend(pc)
        gaps.extend(g)
    while r.pending:
        pc, g = r.flush_pieces()
        pieces.extend(pc)
        gaps.extend(g)
        if not pc and not g:
            break
    return pieces, gaps


def _gapped(spp, rate, gap_s, elapsed_s=None, n=40, seq0=100, ts0=5000):
    """n packets, an RTP jump of gap_s seconds (sequence jumps to match),
    n more.  The far side arrives elapsed_s after the last pre-gap packet
    (gap_s when None; no arrival times at all when elapsed_s is False)."""
    G = int(round(gap_s * rate))
    pre = _pkts(seq0, ts0, n, spp, None if elapsed_s is False else 0.0, rate)
    last_arr = pre[-1].arrival
    if elapsed_s is None:
        elapsed_s = gap_s + spp / rate
    arr0 = None if elapsed_s is False else last_arr + elapsed_s
    skip = G // spp
    post = _pkts(seq0 + n + skip, ts0 + n * spp + G, n, spp, arr0, rate)
    return pre + post, G


def test_sixty_second_fill_at_277k_is_a_count_not_an_array():
    rate, spp = 277_200, 1386
    packets, G = _gapped(spp, rate, 60.0)
    assert G == 60 * rate
    r = PacketResequencer(samples_per_packet=spp, sample_rate=rate)
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        pieces, gaps = _feed(r, packets)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    zr = [p for p in pieces if isinstance(p, ZeroRun)]
    assert [z.n for z in zr] == [60 * rate]
    assert zr[0].dtype == np.dtype(np.complex64)
    assert gaps[0].source is GapSource.NETWORK_LOSS
    assert gaps[0].duration_samples == 60 * rate
    assert peak < 20 * 2**20, peak
    # The count still counts: cumulative covers packets and fill.
    assert r.cumulative_samples == 80 * spp + G
    assert r.stats.samples_filled == G


def test_beyond_sixty_seconds_interrupts_with_the_measured_length():
    rate, spp = 16_000, 320
    packets, G = _gapped(spp, rate, 61.0)
    r = PacketResequencer(samples_per_packet=spp, sample_rate=rate)
    pieces, gaps = _feed(r, packets)
    assert not any(isinstance(p, ZeroRun) for p in pieces)
    assert [g.source for g in gaps] == [GapSource.STREAM_INTERRUPTION]
    assert gaps[0].reason == EPOCH_GAP_TOO_LONG
    assert gaps[0].measured_samples == 61 * rate
    assert gaps[0].duration_samples == 0


def test_sixty_seconds_is_the_limit_at_every_rate():
    for rate in (12_000, 16_000, 192_000, 277_200):
        r = PacketResequencer(sample_rate=rate)
        assert r.max_fill_samples == 60 * rate
    assert PacketResequencer.DEFAULT_MAX_FILL_SECONDS == 60.0


def test_backward_rtp_interrupts_as_rtp_backward():
    rate, spp = 16_000, 320
    pre = _pkts(0, 10 * rate, 10, spp, 0.0, rate)
    post = _pkts(10, 10 * rate + 10 * spp - 5 * rate, 10, spp, 0.2, rate)
    r = PacketResequencer(buffer_size=8, samples_per_packet=spp,
                          sample_rate=rate)
    pieces, gaps = _feed(r, pre + post)
    assert [g.source for g in gaps] == [GapSource.STREAM_INTERRUPTION]
    assert gaps[0].reason == EPOCH_RTP_BACKWARD
    assert not any(isinstance(p, ZeroRun) for p in pieces)


def test_sequence_restart_interrupts_as_sequence_restart():
    rate, spp = 16_000, 320
    old = _pkts(20000, 123_456, 10, spp, 0.0, rate)
    new = _pkts(0, 9_999_999, 10, spp, 1.0, rate)
    r = PacketResequencer(buffer_size=8, samples_per_packet=spp,
                          sample_rate=rate)
    pieces, gaps = _feed(r, old + new)
    assert [g.source for g in gaps] == [GapSource.STREAM_INTERRUPTION]
    assert gaps[0].reason == EPOCH_SEQUENCE_RESTART


def test_implausible_gap_interrupts():
    rate, spp = 16_000, 320
    packets, G = _gapped(spp, rate, 30.0, elapsed_s=5.0)
    r = PacketResequencer(samples_per_packet=spp, sample_rate=rate)
    pieces, gaps = _feed(r, packets)
    assert not any(isinstance(p, ZeroRun) for p in pieces)
    assert [g.source for g in gaps] == [GapSource.STREAM_INTERRUPTION]
    assert gaps[0].reason == EPOCH_IMPLAUSIBLE_GAP
    assert gaps[0].measured_samples is None
    assert gaps[0].duration_samples == 0
    assert r.stats.samples_filled == 0
    assert r.cumulative_samples == 80 * spp


def test_plausible_gap_fills():
    rate, spp = 16_000, 320
    packets, G = _gapped(spp, rate, 30.0, elapsed_s=30.2)
    r = PacketResequencer(samples_per_packet=spp, sample_rate=rate)
    pieces, gaps = _feed(r, packets)
    assert [g.source for g in gaps] == [GapSource.NETWORK_LOSS]
    assert gaps[0].duration_samples == 30 * rate
    assert [p.n for p in pieces if isinstance(p, ZeroRun)] == [30 * rate]


def test_gap_without_arrival_times_fills():
    rate, spp = 16_000, 320
    packets, G = _gapped(spp, rate, 30.0, elapsed_s=False)
    r = PacketResequencer(samples_per_packet=spp, sample_rate=rate)
    pieces, gaps = _feed(r, packets)
    assert [g.source for g in gaps] == [GapSource.NETWORK_LOSS]
    assert gaps[0].duration_samples == 30 * rate


def test_short_gap_skips_the_plausibility_check():
    rate, spp = 16_000, 320
    packets, G = _gapped(spp, rate, 0.5, elapsed_s=0.0)
    r = PacketResequencer(samples_per_packet=spp, sample_rate=rate)
    pieces, gaps = _feed(r, packets)
    assert [g.source for g in gaps] == [GapSource.NETWORK_LOSS]
    assert gaps[0].duration_samples == G


def test_fill_keeps_the_chunk_label_and_positions():
    """last_chunk_rtp_start names the first sample of the emission, fill
    included; the ZeroRun sits exactly at its event's position."""
    rate, spp = 16_000, 320
    packets, G = _gapped(spp, rate, 10.0, n=10)
    r = PacketResequencer(buffer_size=8, samples_per_packet=spp,
                          sample_rate=rate)
    expect_ts = None
    pos = 0
    for p in packets:
        before_ts = r.next_expected_ts
        pc, g = r.process_packet_pieces(p)
        if pc:
            assert r.last_chunk_rtp_start == before_ts & 0xFFFFFFFF
            for ev in g:
                if ev.source is GapSource.NETWORK_LOSS:
                    off = pos
                    for piece in pc:
                        if isinstance(piece, ZeroRun):
                            assert off == ev.position_samples
                            assert piece.n == ev.duration_samples
                            expect_ts = True
                        off += piece.n if isinstance(piece, ZeroRun) \
                            else len(piece)
            pos += sum(x.n if isinstance(x, ZeroRun) else len(x) for x in pc)
    assert expect_ts


def test_process_packet_still_returns_one_array():
    rate, spp = 16_000, 320
    packets, G = _gapped(spp, rate, 3.0)
    for p in packets:
        p.samples = np.arange(spp, dtype=np.float32) + 1.0
    a = PacketResequencer(samples_per_packet=spp, sample_rate=rate)
    b = PacketResequencer(samples_per_packet=spp, sample_rate=rate)
    for p in packets:
        s, ga = a.process_packet(p)
        pc, gb = b.process_packet_pieces(p)
        m = materialize(pc)
        if s is None:
            assert m is None
        else:
            assert isinstance(s, np.ndarray)
            np.testing.assert_array_equal(s, m)
            assert s.dtype == m.dtype
        assert [(x.source, x.position_samples, x.duration_samples)
                for x in ga] == [(x.source, x.position_samples,
                                  x.duration_samples) for x in gb]
        assert a.last_chunk_rtp_start == b.last_chunk_rtp_start
    s, _ = a.flush()
    pc, _ = b.flush_pieces()
    np.testing.assert_array_equal(s, materialize(pc))
    s, _ = a.flush()
    assert isinstance(s, np.ndarray) and len(s) == 0


def test_materialize():
    assert materialize([]) is None
    out = materialize([np.ones(2, np.complex64),
                       ZeroRun(3, np.dtype(np.complex64)),
                       np.ones(1, np.complex64)])
    np.testing.assert_array_equal(out, [1, 1, 0, 0, 0, 1])
    assert out.dtype == np.complex64


def _feed_legacy(r, packets):
    arrays, gaps = [], []
    for p in packets:
        s, g = r.process_packet(p)
        if s is not None:
            arrays.append(s)
        gaps.extend(g)
    while r.pending:
        s, g = r.flush()
        if len(s):
            arrays.append(s)
        gaps.extend(g)
        if not len(s) and not g:
            break
    return arrays, gaps


def test_legacy_path_caps_a_fill_at_the_byte_budget():
    """process_packet materialises fills, so it keeps fill_byte_budget: a
    60 s gap at 277.2 kS/s complex64 (133 MB of zeros) interrupts there,
    allocating nothing; the pieces API on the same feed fills it."""
    rate, spp = 277_200, 1386
    packets, G = _gapped(spp, rate, 60.0)
    assert G * 8 > PacketResequencer.DEFAULT_FILL_BYTE_BUDGET
    r = PacketResequencer(samples_per_packet=spp, sample_rate=rate)
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        arrays, gaps = _feed_legacy(r, packets)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 20 * 2**20, peak
    assert [g.source for g in gaps] == [GapSource.STREAM_INTERRUPTION]
    assert gaps[0].reason == EPOCH_GAP_TOO_LONG
    assert gaps[0].measured_samples == G
    assert gaps[0].duration_samples == 0
    assert sum(len(a) for a in arrays) == 80 * spp
    assert r.stats.samples_filled == 0

    p = PacketResequencer(samples_per_packet=spp, sample_rate=rate)
    pieces, pgaps = _feed(p, packets)
    assert [z.n for z in pieces if isinstance(z, ZeroRun)] == [G]
    assert [g.source for g in pgaps] == [GapSource.NETWORK_LOSS]


def test_legacy_path_fills_a_gap_under_the_byte_budget():
    rate, spp = 277_200, 1386
    packets, G = _gapped(spp, rate, 10.0)
    assert G * 8 < PacketResequencer.DEFAULT_FILL_BYTE_BUDGET
    r = PacketResequencer(samples_per_packet=spp, sample_rate=rate)
    arrays, gaps = _feed_legacy(r, packets)
    assert [g.source for g in gaps] == [GapSource.NETWORK_LOSS]
    assert gaps[0].duration_samples == G
    assert sum(len(a) for a in arrays) == 80 * spp + G
