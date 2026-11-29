"""The stream-break contract, scenario by scenario (3.31, Task 6).

ka9q.testing.replay drives the real MultiStream through each scripted
scenario on a virtual clock.  For every delivery this test checks what the
library promises:

- no delivery holds more than one second of samples;
- within an epoch, delivered_rtp_start (masked to 32 bits) and
  batch_start_sample continue exactly from the previous delivery;
- every zero the library inserted sits in that delivery's batch_gaps, and
  batch_gaps names no zero that is not there;
- no fill runs longer than 60 s;
- every other sample carries the value radiod sent at its label;
- the epoch-start reasons and the drop count match the scenario, and the
  restore callback fires once per drop.
"""
import logging

import numpy as np
import pytest

from ka9q._delivery import MAX_DELIVERY_SECONDS
from ka9q.resequencer import PacketResequencer
from ka9q.testing import (SCENARIOS, Packets, RadiodRestart, ReplayResult,
                          RtpJump, Scenario, SequenceRestart, Silence,
                          expected_sample, replay)

M32 = 0xFFFFFFFF
RATE = 12_000

EXPECTED = {
    "short_loss": (("start",), 0),
    "long_fill": (("start",), 0),
    "outage_clock_intact": (("start",), 1),
    "radiod_restart_fast": (("start", "sequence_restart"), 0),
    "radiod_restart_slow": (("start", "sequence_restart"), 1),
    "channel_reaped": (("start", "channel_recreated"), 1),
    "client_restart": (("start",), 0),
    "never_starts": (("start",), 1),
    "rtp_wrap": (("start",), 0),
}


def test_scenario_keys_are_exactly_the_contract_set():
    assert set(SCENARIOS) == set(EXPECTED)


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_scenario_declares_the_expected_outcome(name):
    sc = SCENARIOS[name]
    assert sc.name == name
    assert (sc.expect_epoch_reasons, sc.expect_drops) == EXPECTED[name]


def _longest_run(mask: np.ndarray) -> int:
    if not mask.any():
        return 0
    padded = np.concatenate(([0], mask.astype(np.int8), [0]))
    edges = np.flatnonzero(np.diff(padded))
    return int((edges[1::2] - edges[0::2]).max())


def check_contract(result: ReplayResult, captured, sample_rate: int,
                   is_iq: bool):
    """Assert the per-delivery invariants; return the epoch-start reasons."""
    assert len(captured) == len(result.deliveries)
    cap = int(sample_rate * MAX_DELIVERY_SECONDS)
    max_fill = int(PacketResequencer.DEFAULT_MAX_FILL_SECONDS * sample_rate)
    reasons, epoch, prev = [], 0, None
    epoch_masks = []
    for i, ((n, q), samples) in enumerate(zip(result.deliveries, captured)):
        where = f"delivery {i} (epoch {q.epoch})"
        assert n == len(samples) == q.batch_samples_delivered, where
        assert 0 < n <= cap, where
        if q.epoch_start:
            assert q.epoch == epoch + 1, where
            epoch = q.epoch
            reasons.append(q.epoch_reason)
            if epoch_masks:
                assert _longest_run(np.concatenate(epoch_masks)) <= max_fill
            epoch_masks = []
        else:
            assert prev is not None, f"{where}: first delivery opens no epoch"
            assert q.epoch == epoch, where
            pn, pq = prev
            assert q.delivered_rtp_start == (pq.delivered_rtp_start + pn) & M32, where
        if prev is not None:
            pn, pq = prev
            assert q.batch_start_sample == pq.batch_start_sample + pn, where
        assert q.delivered_rtp_start is not None, where

        # Every inserted zero sits in batch_gaps, and only those.
        filled = np.zeros(n, dtype=bool)
        for g in q.batch_gaps:
            if not g.duration_samples:
                continue
            lo = g.position_samples - q.batch_start_sample
            hi = lo + g.duration_samples
            assert 0 <= lo < hi <= n, f"{where}: gap share {g} outside"
            filled[lo:hi] = True
        np.testing.assert_array_equal(samples == 0, filled, err_msg=where)
        epoch_masks.append(filled)

        # Every real sample sits at its label.
        labels = (q.delivered_rtp_start + np.arange(n, dtype=np.int64)) & M32
        real = ~filled
        np.testing.assert_array_equal(
            samples[real], expected_sample(labels[real], is_iq), err_msg=where)
        prev = (n, q)
    if epoch_masks:
        assert _longest_run(np.concatenate(epoch_masks)) <= max_fill
    return tuple(reasons)


@pytest.mark.parametrize("is_iq", [False, True], ids=["real", "iq"])
@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_scenario_keeps_the_contract(name, is_iq, caplog):
    caplog.set_level(logging.WARNING, logger="ka9q._delivery")
    sc = SCENARIOS[name]
    captured, dropped, restored = [], [], []
    result = replay(sc, is_iq=is_iq,
                    on_samples=lambda s, q: captured.append(s.copy()),
                    on_stream_dropped=dropped.append,
                    on_stream_restored=restored.append)

    assert result.deliveries, "the scenario delivered nothing"
    reasons = check_contract(result, captured, RATE, is_iq)
    assert reasons == sc.expect_epoch_reasons
    assert len(result.dropped) == sc.expect_drops
    # The caller's callbacks see what the result records.
    assert dropped == result.dropped
    assert len(restored) == result.restored
    # Lifecycle callbacks fire once per outage.
    assert result.restored == sc.expect_drops
    # The assembler never had to drop or misplace a gap.
    assert not [r for r in caplog.records if r.name == "ka9q._delivery"]


def test_replay_without_callbacks_still_records():
    result = replay(SCENARIOS["short_loss"])
    assert result.deliveries
    assert sum(n for n, _ in result.deliveries) > 0
    gaps = [g for _, q in result.deliveries for g in q.batch_gaps]
    assert sum(g.duration_samples for g in gaps) == RATE // 2   # the 0.5 s loss


def test_long_fill_arrives_in_one_second_pieces():
    result = replay(SCENARIOS["long_fill"])
    filled = sum(g.duration_samples for _, q in result.deliveries
                 for g in q.batch_gaps)
    assert filled == 12 * RATE
    assert max(n for n, _ in result.deliveries) == RATE


def test_outage_with_the_clock_intact_reports_its_length():
    result = replay(SCENARIOS["outage_clock_intact"])
    filled = sum(g.duration_samples for _, q in result.deliveries
                 for g in q.batch_gaps)
    assert filled == 30 * RATE


# Steps no named scenario uses, composed the way a client would compose its
# own: the same contract holds.
CUSTOM = {
    "rtp_jump_short": ((Packets(5), RtpJump(0.5), Packets(5)),
                       ("start",), 0),
    "rtp_jump_long": ((Packets(5), RtpJump(5), Packets(5)),
                      ("start", "implausible_gap"), 0),
    "rtp_backward": ((Packets(5), RtpJump(-1), Packets(5)),
                     ("start", "rtp_backward"), 0),
    "sequence_restart": ((Packets(5), SequenceRestart(), Packets(5)),
                         ("start", "sequence_restart"), 0),
    "clock_stopped": ((Packets(5), Silence(5, clock_runs=False), Packets(5)),
                      ("start",), 0),
    "restart_new_ssrc": ((Packets(5), RadiodRestart(10, same_ssrc=False),
                          Packets(15)),
                         ("start", "channel_recreated"), 1),
}


@pytest.mark.parametrize("name", sorted(CUSTOM))
def test_custom_scenario_keeps_the_contract(name):
    steps, reasons, drops = CUSTOM[name]
    captured = []
    result = replay(Scenario(name, steps, reasons, drops),
                    on_samples=lambda s, q: captured.append(s.copy()))
    assert check_contract(result, captured, RATE, False) == reasons
    assert len(result.dropped) == drops
