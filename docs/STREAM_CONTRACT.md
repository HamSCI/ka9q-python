# The stream-break contract

> **Audience:** contributor
> **Status:** current
> **Verified against:** ka9q-python 3.31.0 (branch contract-3.31) on 2026-11-30 — code
> **Canonical for:** what a sample consumer may rely on when a stream breaks

A stream breaks when packets are lost, radiod restarts, radiod reaps a
channel, or the RTP clock moves. This page states what `RadiodStream`,
`ManagedStream` and `MultiStream` promise a client in each case, and what the
client must do in return. The promise holds from 3.31.0.

## The promise

Every call to `on_samples` either continues the previous call or opens a new
epoch. The library never delivers a discontinuity inside an epoch without
reporting it.

**Continuing.** Within an epoch, `delivered_rtp_start` (masked to 32 bits) and
`batch_start_sample` continue exactly from the previous delivery. The first
sample of a delivery sits one sample after the last sample of the one before.

**Opening an epoch.** When continuity breaks, the next delivery has
`epoch_start = True` and `epoch` one higher. `epoch_reason` says why. The
first delivery of a stream opens epoch 1 with reason `start`. Epoch numbers keep
rising across a restore. Only a new `start()` begins again at epoch 1.

### The epoch fields

| Field | Meaning |
|-------|---------|
| `StreamQuality.epoch` | Counter of epochs. A delivery that does not continue the last one increments it. |
| `StreamQuality.epoch_reason` | Why the current epoch opened: one of the `EPOCH_*` constants below. |
| `StreamQuality.epoch_start` | `True` on the first delivery of a new epoch only. |
| `StreamQuality.measured_gap_samples` | Size of the break that opened the epoch, in samples, when the library measured it; else `None`. |
| `GapEvent.reason` | The same reason, on the `STREAM_INTERRUPTION` gap that marks the break. Empty on ordinary gaps. |
| `GapEvent.measured_samples` | The measured size of the break, when known. |

### The reasons

| Constant | Value | When it appears |
|----------|-------|-----------------|
| `EPOCH_START` | `start` | The first delivery of the stream. |
| `EPOCH_SEQUENCE_RESTART` | `sequence_restart` | The RTP sequence number restarted far behind the old one, as when radiod re-creates a channel from its template. The RTP timestamp restarts with it, so the library does not fill. |
| `EPOCH_RTP_BACKWARD` | `rtp_backward` | The RTP timestamp moved backward while the sequence continued. The RTP clock changed. |
| `EPOCH_GAP_TOO_LONG` | `gap_too_long` | The RTP timestamp jumped forward by more than the 60 s fill limit (or, on the legacy `process_packet` path, past the byte budget). `measured_samples` holds the jump. |
| `EPOCH_IMPLAUSIBLE_GAP` | `implausible_gap` | A forward jump over 2 s disagrees with the time that passed on the host by more than the larger of 1 s and 25 % of the gap. The RTP clock moved; packets did not go missing. `measured_samples` stays `None`, since the library does not trust the RTP length. |
| `EPOCH_CHANNEL_RECREATED` | `channel_recreated` | `MultiStream` restored a channel on a new SSRC, or with a different granted encoding, so the old RTP line does not carry over. `ManagedStream` opens it on every restore, since it replaces its stream. |

### Fills and delivery size

- **60 s fills at every rate.** The library zero-fills a gap up to 60 seconds
  at its true length, whatever the sample rate. The fill keeps the label of
  every later sample true. A longer or implausible gap fills nothing and opens
  an epoch instead.
- **No delivery over 1 s.** One call to `on_samples` never holds more than one
  second of samples (`ka9q._delivery.MAX_DELIVERY_SECONDS`). A 30 s fill
  arrives as about 30 deliveries of at most 1 s each.
- **Gap shares in `batch_gaps`.** A fill that spans several deliveries splits
  into one `GapEvent` share per delivery. Each share names the zeros in that
  delivery, with `position_samples` counted from the stream start and
  `duration_samples` set to the zeros in that delivery. Only the first share
  carries `packets_affected`. Every zero the library inserted sits in some
  share, and no share names a zero that is not there.
- **Zeros from radiod.** A block that radiod dropped and zero-filled appears
  as a `RADIOD_BLOCK_DROP` gap in the same way.
- **Time that radiod skipped.** When the RTP timestamp jumps forward while the
  sequence number stays contiguous, radiod skipped the time itself (a lapped
  output filter since ka9q-radio PR #304, which also sets the RTP marker bit).
  The library fills the jump with zeros at its true length and reports it as a
  `RADIOD_SKIP` gap with `packets_affected` 0. The epoch continues: the RTP
  time base stays unbroken. A jump past the fill bound opens a `gap_too_long`
  epoch instead, and a backward jump an `rtp_backward` epoch.

### Restore semantics (`MultiStream`)

`MultiStream` drops a channel when it goes silent, stops producing output, or
shows a sustained gap storm. It then calls `ensure_channel` on each
health check (about once a second) until radiod answers.

- **A restore keeps the line when radiod's clock survived.** When
  `ensure_channel` returns the same SSRC and the same encoding, the stream
  keeps its resequencer, its quality block and its epoch. Packets that return
  later fill or interrupt by the ordinary rules, so an outage under 60 s stays
  inside one epoch and keeps its true length. The epoch does not change on a
  restore alone.
- **A new SSRC or encoding opens `channel_recreated`.** The library builds a
  fresh resequencer. Epoch numbers and totals continue.
- **Callbacks fire once per outage.** `on_stream_dropped(reason)` fires when
  the library first drops the channel. `on_stream_restored(channel_info)`
  fires when `ensure_channel` succeeds. If the channel stays unhealthy, the
  monitor asks radiod again quietly, with no further callbacks, until it sees
  the channel healthy: packets and output within `drop_timeout_sec`, and
  output since the restore. That ends the outage. A later silence starts a
  new one with a new pair of callbacks.
- **One exception: a quiet re-ask that moves the channel.** When radiod
  answers a quiet re-ask with a new SSRC or a new granted encoding,
  `on_stream_restored` fires again with the new `channel_info`. The callback
  then carries news. A client that keeps the channel alive with
  `set_channel_lifetime` learns the new SSRC only here; without it, the
  client would refresh the old SSRC and radiod would reap the new channel.
  `on_stream_dropped` still fires once.
- **`on_stream_restored` fires on `ensure_channel` success, not on the first
  packet.** The monitor thread fires it, before the receive thread applies
  the restore. Inside the callback the slot still sits under its old SSRC;
  `MultiStream.set_channel_lifetime` accepts the new SSRC all the same. The
  receive thread applies the swap (a new SSRC, a new resequencer) within
  about a second. It first delivers what the old line still holds, then
  swaps.
- **A channel that never starts counts as a drop.** If no first packet
  arrives within `drop_timeout_sec` of `start()`, the library drops the
  channel once and then tries to restore it.

### Restore semantics (`ManagedStream`)

`ManagedStream` drops its stream after `drop_timeout_sec` without a
delivery. On a restore it builds a new `RadiodStream`. The new stream
continues the epoch count, and its first delivery opens the next epoch with
reason `channel_recreated`. Its totals (`total_samples_delivered` and the
rest) and `batch_start_sample` start again from 0. `ManagedStream` fires
`on_stream_dropped` and `on_stream_restored` once per drop.

### Threads

`on_samples` runs on the receive thread, plus once on the caller's thread
for the final flush in `stop()`. In `MultiStream` that one thread serves
every channel, so a callback that blocks stalls every stream and lets
the kernel socket buffer overflow. Hand the work to a queue and return.
`on_stream_dropped` and `on_stream_restored` run on the monitor thread.

### Time

The library stamps each datagram with the kernel's receive time
(`SO_TIMESTAMPNS`), or falls back to the monotonic clock at read time. It
uses that stamp to judge whether a long RTP gap is plausible. It never uses a
host time to label a sample. Labels come from RTP alone.

### Outside the contract

- **The legacy `PacketResequencer.process_packet` and `flush`** materialise
  every fill, so they keep a fill byte budget
  (`DEFAULT_FILL_BYTE_BUDGET`, 64 MiB): a gap whose zeros would exceed it
  opens an epoch with `gap_too_long`. `process_packet_pieces` and
  `flush_pieces` report a fill as a `ZeroRun` count, keep the 60 s limit and
  have no byte cap. The streams use the pieces form. `materialize(pieces)`
  turns a piece list into one array.
- **`raw_payloads=True`** (`RadiodStream` and `ManagedStream`) delivers
  undecoded RTP payloads and bypasses the resequencer and the assembler. It
  offers no epochs, no fills and no delivery limit.

## Four rules for a client

1. **Keep state per epoch.** When `quality.epoch_start` is `True`, discard
   anything that assumed the last sample leads into this one: filter state,
   phase, a running sample index, a half-filled file. Start a new segment.
2. **Read `batch_gaps` and flag the zeros.** The zeros inside a delivery are
   not data. Each `GapEvent` with `duration_samples > 0` names a run of them
   (`position_samples - batch_start_sample` is its offset in the delivery).
   Mark them in the output, or exclude them from the measurement.
3. **Never size anything from one delivery.** A delivery holds at most one
   second, and an arbitrary slice of it. A fill spans many deliveries. Count
   samples by `quality.sample_rate`, not by `len(samples)` of one call, and
   expect a restore or a gap to change the call rate for a while.
4. **Never block the receive thread.** Copy the samples and queue them. A
   slow `on_samples` loses packets for every channel on the group.

**Labelling.** Label a sample from `delivered_rtp_start + index`, masked to 32
bits. Do not use `last_rtp_timestamp`. It names the last packet *received*,
not the last sample delivered, and it drifts from the delivered samples under
loss and during a fill.

## Testing a client with `ka9q.testing`

`ka9q.testing.replay(scenario, on_samples=...)` plays a scripted scenario
through the real `MultiStream` on a virtual clock. It opens no socket and no
thread, and it runs in milliseconds. Each delivery reaches the client's
`on_samples` as it would live. `replay` also takes `on_stream_dropped` and
`on_stream_restored`, plus `sample_rate`, `samples_per_packet` and `is_iq`.
It returns a `ReplayResult` with `deliveries` (a list of `(length, quality)`),
`dropped` (the reasons) and `restored` (a count).

Every sample radiod "sends" has a value fixed by its RTP index.
`expected_sample(rtp, is_iq=False)` returns it, so a test can check that each
sample the client holds sits at its label and that every zero is flagged.

This example replays all scenarios into a client and checks that the client
labels every sample truly, flags every zero, and sees the epoch reasons the
scenario promises:

```python
import numpy as np
from ka9q.testing import SCENARIOS, expected_sample, replay

M32 = 0xFFFFFFFF


class Recorder:
    """A client that keeps its state per epoch and flags the zeros."""

    def __init__(self):
        self.epoch = None
        self.written = 0           # samples written in this epoch
        self.bad = 0               # samples whose label or value is wrong

    def on_samples(self, samples, quality):
        if quality.epoch != self.epoch:             # rule 1: new epoch,
            self.epoch, self.written = quality.epoch, 0   # new state
        flagged = np.zeros(len(samples), dtype=bool)
        for gap in quality.batch_gaps:              # rule 2: flag the zeros
            lo = gap.position_samples - quality.batch_start_sample
            flagged[lo:lo + gap.duration_samples] = True
        labels = (quality.delivered_rtp_start + np.arange(len(samples))) & M32
        want = expected_sample(labels)
        self.bad += int(np.count_nonzero(~flagged & (samples != want)))
        self.bad += int(np.count_nonzero(flagged & (samples != 0)))
        self.written += len(samples)


for name, scenario in SCENARIOS.items():
    client = Recorder()
    result = replay(scenario, on_samples=client.on_samples)
    reasons = tuple(q.epoch_reason for _, q in result.deliveries
                    if q.epoch_start)
    assert client.bad == 0, name
    assert reasons == scenario.expect_epoch_reasons, name
    print(f"{name:22s} epochs={client.epoch} reasons={reasons}")
```

The library logs warnings while a scenario runs (gaps, drops, failed
restores). Set `logging.disable(logging.WARNING)` in a test to quiet them.

### The scenarios

`SCENARIOS` maps a name to a `Scenario`. Each scenario carries
`expect_epoch_reasons` (the reason of every epoch start, in order) and
`expect_drops` (how often the channel counts as dropped). Every scenario runs
at 12 kS/s and 240 samples per packet unless the call says otherwise.

| Name | What happens | What it exercises |
|------|--------------|-------------------|
| `short_loss` | 0.5 s of packets lost | A fill in place; no epoch, no drop. |
| `long_fill` | 12 s lost, under the 15 s drop timeout | A long fill split over deliveries of at most 1 s each. |
| `outage_clock_intact` | 30 s of silence while radiod's clock runs | One drop, one restore, and the 30 s gap filled at its true length inside one epoch. |
| `radiod_restart_fast` | radiod down 10 s, back with sequence and RTP restarted | Epoch `sequence_restart`; no drop. |
| `radiod_restart_slow` | radiod down 40 s | One drop; a restore on the same SSRC keeps the line; then epoch `sequence_restart` when packets return. |
| `channel_reaped` | radiod reaps the channel for 30 s, then re-creates it on a new SSRC | One drop; epoch `channel_recreated`. |
| `client_restart` | The client joins mid-stream, at an arbitrary RTP and sequence | Epoch 1 opens at an unaligned RTP; labels stay true. |
| `never_starts` | No first packet for 20 s, then the stream runs | One drop for a channel that never started. |
| `rtp_wrap` | The stream starts 2 s before RTP wraps at 2**32 | Labels and continuity across the 32-bit wrap. |

`RadiodRestart` and `ChannelReaped` differ in one way a test can see. After a
`RadiodRestart`, packets resume without a call to `ensure_channel`: radiod
comes back with the channel from its own configuration. After `ChannelReaped`,
packets resume only after `ensure_channel` re-creates the channel, so a
client that never restores gets no data.

### Writing your own scenario

A `Scenario(name, steps, expect_epoch_reasons, expect_drops)` takes a tuple of
steps. Steps that last a stretch of virtual time: `Packets(seconds)`,
`Silence(seconds, clock_runs=True)`, `Repeat(seconds)` (radiod re-sends its
last packet, so packets arrive and nothing new comes out),
`GapStorm(seconds)` (a one-packet gap before every packet),
`RadiodRestart(down_seconds, same_ssrc=True, restart_rtp=0)` and
`ChannelReaped(down_seconds, restart_rtp=...)`. Steps that change the stream
at an instant: `RtpJump(seconds)`, `SequenceRestart()` and
`StartRtpNear(value, sequence=None)`.

## See also

- [MULTI_STREAM.md](MULTI_STREAM.md): the shared-socket receiver and its
  drop and restore lifecycle.
- [API_REFERENCE.md](API_REFERENCE.md): `StreamQuality`, `GapEvent`,
  `PacketResequencer`.
- [`tests/test_stream_contract.py`](../tests/test_stream_contract.py): the
  contract test; `check_contract` states each invariant as an assertion.
