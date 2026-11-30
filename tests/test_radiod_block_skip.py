"""radiod block skip: RTP timestamp jumps with CONTIGUOUS sequence numbers.

ka9q-radio PR #304 (skip_output in audio.c): when a channel's output
filter falls 2+ ring lengths behind, radiod skips whole blocks, advances
the RTP timestamp by the skipped frames and sets the RTP marker bit on the
next packet.  It sends no packets for the skipped time, so the sequence
numbers stay contiguous.  The rx888 input-count fix (PR #267) can produce
the same shape.

What ka9q-python must do with it:
  - forward jump, marker set or not: fill the jump with zeros at its true
    length and report it in batch_gaps as RADIOD_SKIP, so delivered
    samples keep equal to elapsed time.  No new epoch: the RTP time base
    stays continuous; only samples are missing.
  - backward jump: a genuine discontinuity, STREAM_INTERRUPTION
    (rtp_backward), a new epoch.
  - a forward jump past max_fill_seconds keeps its gap_too_long epoch.
  - a sequence gap (packets lost) stays NETWORK_LOSS.

Samples carry their true RTP index + 1, so a zero marks a fill and any
delivered sample can be checked against the RTP the stream claims for it.
"""
import logging
import struct

import numpy as np
import pytest

from ka9q.discovery import ChannelInfo
from ka9q.resequencer import PacketResequencer, RTPPacket, materialize
from ka9q.stream import RadiodStream
from ka9q.stream_quality import (EPOCH_GAP_TOO_LONG, EPOCH_RTP_BACKWARD,
                                 GapSource)

M32 = 1 << 32
RATE = 16000
N = 320                     # samples per packet (20 ms)
BLOCK = 2 * N               # a skipped radiod block, 40 ms
SKIP = 4 * BLOCK            # 0.16 s, a 4-block skip
T0 = 1000


@pytest.fixture(autouse=True)
def _quiet():
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


def _vals(ts, n=N):
    return np.arange(ts, ts + n, dtype=np.float64) + 1.0


def _pkt(seq, ts, n=N):
    return RTPPacket(sequence=seq & 0xFFFF, timestamp=ts % M32, ssrc=7,
                     samples=_vals(ts, n))


def _reseq():
    return PacketResequencer(buffer_size=8, samples_per_packet=N,
                             sample_rate=RATE)


def _run(reseq, packets):
    out, gaps = [], []
    for p in packets:
        s, g = reseq.process_packet(p)
        if s is not None:
            out.append(s)
        gaps.extend(g)
    s, g = reseq.flush()
    if len(s):
        out.append(s)
    gaps.extend(g)
    return np.concatenate(out), gaps


# ── resequencer ──

def test_forward_jump_contiguous_seq_fills_as_radiod_skip():
    # seq 0,1,2 contiguous; seq 2's RTP jumps SKIP samples forward.
    pk = [_pkt(0, T0), _pkt(1, T0 + N), _pkt(2, T0 + 2 * N + SKIP)]
    out, gaps = _run(_reseq(), pk)
    assert [(g.source, g.position_samples, g.duration_samples,
             g.packets_affected) for g in gaps] \
        == [(GapSource.RADIOD_SKIP, 2 * N, SKIP, 0)]
    # Delivered samples equal elapsed RTP time; every real sample keeps
    # its own RTP index.
    assert len(out) == 3 * N + SKIP
    real = out != 0
    assert np.array_equal(out[real] - 1,
                          np.arange(T0, T0 + len(out))[real])
    assert not out[2 * N:2 * N + SKIP].any()


def test_forward_jump_across_rtp_wrap():
    ts0 = M32 - N - 5
    pk = [_pkt(65535, ts0), _pkt(0, ts0 + N + SKIP)]
    out, gaps = _run(_reseq(), pk)
    assert [(g.source, g.duration_samples) for g in gaps] \
        == [(GapSource.RADIOD_SKIP, SKIP)]
    assert len(out) == 2 * N + SKIP


def test_sequence_gap_stays_network_loss():
    # Packet 2 lost in transit: the sequence AND RTP both jump.
    pk = [_pkt(s, T0 + s * N) for s in (0, 1, 3, 4, 5, 6, 7, 8, 9, 10)]
    out, gaps = _run(_reseq(), pk)
    assert [(g.source, g.duration_samples, g.packets_affected)
            for g in gaps] == [(GapSource.NETWORK_LOSS, N, 1)]


def test_backward_jump_contiguous_seq_is_rtp_backward_interruption():
    pk = [_pkt(0, T0 + 10 * N), _pkt(1, T0 + 11 * N), _pkt(2, T0 + 5 * N)]
    reseq = _reseq()
    out, gaps = _run(reseq, pk)
    assert [(g.source, g.reason, g.duration_samples) for g in gaps] \
        == [(GapSource.STREAM_INTERRUPTION, EPOCH_RTP_BACKWARD, 0)]
    assert len(out) == 3 * N            # nothing filled
    assert reseq.last_chunk_rtp_start == T0 + 5 * N


def test_forward_jump_past_fill_bound_keeps_gap_too_long():
    reseq = PacketResequencer(buffer_size=8, samples_per_packet=N,
                              sample_rate=RATE, max_fill_seconds=1.0)
    big = 2 * RATE
    pk = [_pkt(0, T0), _pkt(1, T0 + N), _pkt(2, T0 + 2 * N + big)]
    out, gaps = _run(reseq, pk)
    assert [(g.source, g.reason, g.measured_samples) for g in gaps] \
        == [(GapSource.STREAM_INTERRUPTION, EPOCH_GAP_TOO_LONG, big)]
    assert len(out) == 3 * N


# ── RadiodStream, from raw RTP bytes (marker bit on and off) ──

def _channel():
    return ChannelInfo(ssrc=7, preset="usb", sample_rate=RATE, frequency=1e7,
                       snr=0.0, multicast_address="239.1.2.3", port=5004,
                       encoding=4)


def _rtp(seq, ts, marker=False):
    hdr = struct.pack("!BBHII", 0x80, 0x80 if marker else 0,
                      seq & 0xFFFF, ts % M32, 7)
    return hdr + _vals(ts).astype("<f4").tobytes()


def _stream(batches):
    rs = RadiodStream(_channel(),
                      on_samples=lambda s, q: batches.append((s.copy(), q)),
                      samples_per_packet=N, resequence_buffer_size=8,
                      deliver_interval_packets=1)
    rs._first_rtp_timestamp = None      # start() sets it; no socket here
    rs._running = True                  # lets stop() flush
    return rs


def _feed(packets):
    batches = []
    rs = _stream(batches)
    for data in packets:
        rs._process_packet(data)
    rs.stop()
    return batches


@pytest.mark.parametrize("marker", [True, False])
def test_stream_forward_skip_is_a_gap_not_an_epoch(marker):
    pk = [_rtp(s, T0 + s * N) for s in range(4)]
    pk += [_rtp(4 + s, T0 + (4 + s) * N + SKIP, marker=(marker and s == 0))
           for s in range(4)]
    batches = _feed(pk)
    stream = np.concatenate([s for s, _ in batches])
    q = batches[-1][1]
    gaps = [g for _, b in batches for g in b.batch_gaps]
    assert [(g.source, g.position_samples, g.duration_samples)
            for g in gaps] == [(GapSource.RADIOD_SKIP, 4 * N, SKIP)]
    assert len(stream) == 8 * N + SKIP
    assert q.total_samples_delivered == 8 * N + SKIP
    assert q.total_gaps_filled == SKIP
    assert q.epoch == 1                          # no new epoch
    assert q.first_rtp_timestamp == T0
    # first_rtp_timestamp + index names every real sample's RTP.
    real = stream != 0
    assert np.array_equal(stream[real] - 1,
                          (T0 + np.arange(len(stream)))[real])


@pytest.mark.parametrize("marker", [True, False])
def test_stream_backward_jump_opens_rtp_backward_epoch(marker):
    pk = [_rtp(s, T0 + 100 * N + s * N) for s in range(4)]
    pk += [_rtp(4 + s, T0 + s * N, marker=(marker and s == 0))
           for s in range(4)]
    batches = _feed(pk)
    q = batches[-1][1]
    gaps = [g for _, b in batches for g in b.batch_gaps]
    assert [(g.source, g.reason) for g in gaps] \
        == [(GapSource.STREAM_INTERRUPTION, EPOCH_RTP_BACKWARD)]
    assert q.epoch == 2
    assert q.epoch_reason == EPOCH_RTP_BACKWARD
    assert q.total_samples_delivered == 8 * N
    # The new epoch's time base is the post-jump packet's RTP.
    post = [b for _, b in batches if b.epoch == 2][0]
    assert post.delivered_rtp_start == T0
