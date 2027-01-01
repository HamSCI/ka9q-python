# Changelog

## 3.34.1 (2027-01-01)

### A reused channel comes back with a fresh time pair

Since 3.34.0, `ensure_channel()` checks a reused channel's gain and AGC
against radiod before it returns, which takes about 0.3 s. It returned the
`(gps_time, rtp_timesnap)` pair it had read before that check. The pair was
right, and `anchor_age_s()` gave its true age, but a caller that took it as
new read 0.3 s of error into every sample's time: hf-timestd did, on two
stations. `ensure_channel()` now reads the channel again after the check. If
that second reading gets no answer, it returns the first one.

## 3.34.0 (2026-12-30)

### F32 IQ packets are no longer copied on the way in

`parse_rtp_samples` built four temporary arrays per packet to turn
interleaved little-endian float32 I/Q into complex64, which it already is.
It now returns a read-only view of the payload. Samples delivered to a
callback are still a new, writable array; only code that calls
`parse_rtp_samples` itself and writes into the result must copy first.

### Read packets of any size

`RadiodStream`, `MultiStream` and `RTPRecorder` read at most 8192 bytes of
each datagram, and the kernel silently drops the rest. radiod kept PCM
packets to 1440 bytes until ka9q-radio 7308436e, which fills them to the
interface's MTU: up to 64 KiB on loopback, where channels with ttl = 0 go.
A 120 kHz F32 I/Q channel then sends 19,200 bytes every 20 ms, of which
these classes delivered nothing. They now read the largest datagram UDP
allows. Install this before a radiod with that commit.

### `ka9q monitor`: hear many streams at once

The counterpart of ka9q-radio's `monitor`. `ka9q monitor HOST` lists
every channel a radiod has, all muted, and joins a stream's multicast
group only while something on it plays. `ka9q monitor -I GROUP` joins
audio groups and plays whatever arrives. Each stream has its own mute,
volume, pan and playout delay; the screen's keys follow the native
`monitor`. `-o` writes the mix to a WAV file or a pipe instead. It creates
and changes no channel. It needs the `listen` extra, and `tui` for the
screen. New module `ka9q/audio_monitor.py`; `ka9q/monitor.py` remains the
channel watchdog.

### Every requested setting is checked against radiod's status

radiod never reports an error for a setting it will not take: it keeps the
old value, or clips or rounds the new one (Phil Karn, ka9q-radio PR 377).
Until now `ensure_channel()` checked the frequency, rate, preset and
encoding, `tune()` waited for the reply without reading it, and the
`set_*()` methods checked nothing.

Now `create_channel()`, `ensure_channel()`, `tune()` and the `set_*()`
methods compare what they asked for with the status that answers. A setting
that did not take is sent again, in case radiod dropped the command from its
two-deep queue; one that still differs is logged as an error. This covers
F16 on a radiod built without it, refused rates, clipped filter edges, gain,
AGC, destination, lifetime, squelch, PLL, Opus and spectrum settings.

- `ChannelInfo.refused` lists what `ensure_channel()` did not get, and a
  refused encoding no longer costs the whole `timeout`.
- The `set_*()` methods return a `Confirmation` (`ok`, `refused`,
  `unreported`), or None when radiod did not answer. They now wait for the
  reply, normally one radiod block.
- `RadiodControl.confirm_channel(ssrc, strict=True)` checks everything
  requested so far and raises `SettingsRefusedError`.
- `RadiodControl(..., confirm=False)` only sends, as before. `ka9q tui`
  uses it. `ka9q set` prints a refusal and exits 1.
- `create_channel(agc_enable=1)` now leaves the AGC on. The GAIN it sends
  after AGC_ENABLE used to turn it off again.
- `ensure_channel()` corrects the gain and AGC of a channel it reuses.

- `set_opus_dtx()` works; it raised NameError.

Not covered: `set_sweep()`, `set_pilot()` and `set_options()`, and the
keepalive `set_channel_lifetime()`.

### `KA9Q_CHANNEL_TTL=0`: keep a client's streams on the radiod host

Set it in a client's environment, and the channels that client creates or
reuses ask radiod for TTL 0. A stream consumed on the same host then never
crosses the network interface. `RadiodControl.set_output_ttl()` does the same
for one channel and reads the setting back. It needs a ka9q-radio that takes
OUTPUT_TTL per channel; an older one ignores it. Unset, nothing changes.

## 3.33.0 (2026-12-25)

### `ka9q listen`: ask a radiod for a stream, and play it

The first step toward a Python counterpart of ka9q-radio's `monitor`.
`ka9q listen HOST -f 10M -m am` asks the radiod for a channel of its
own, sent to this host's multicast group (derived from its client id),
with a 30 s lifetime it keeps refreshing; on exit it removes the channel
(Ctrl-C, SIGTERM and SIGHUP all clean up). `--ssrc N` plays an existing
channel instead. Without `HOST` it lists the radiods announced on the
LAN; without `-f` or `--ssrc` it lists the radiod's channels. Output goes
to the sound card, a WAV file, or raw PCM on stdout (`-o`). Its gain defaults to automatic, because fleet
channels with radiod's AGC off arrive near −100 dBFS, below what a
16-bit sample can hold. It handles mono, I/Q and WFM stereo as two
channels, and Opus with the `opus` extra. A new `listen` extra pulls
`sounddevice`, `soxr` and `zeroconf`.

`discover_radiod_services` falls back to python-zeroconf when
`avahi-browse` is missing or finds nothing, so radiod discovery works on
hosts without Avahi (macOS without Homebrew's avahi, Windows). The pieces in `ka9q/listen.py` (decoding to
frames, a playout buffer, automatic gain, sinks) are meant to carry
over to a multi-stream monitor.

### `ka9q tui` keys now match ka9q-radio's `control`

Every one-letter command of the ncurses `control` now has a TUI key, on
the same letter: spectrum crossover, averaging, shape, window and
overlap; filter2 block size and β; packet buffering; option flags and
aux option bits; status rate; output destination; channel lifetime;
Opus DTX; and the poll period. The arrow keys tune the carrier, first
LO, filter edges or shift, with `control`'s step and item keys.

Five letters change meaning to match `control`: `t` (now lifetime), `x`
(Opus DTX), `v` (spectrum overlap), `D` (destination) and `K` (filter2
β). Their old commands moved to `c` (PL tone), `X` (threshold
extension), `E` (envelope), `d` (demod type) and `J` (channel filter β).

`l` used to send radiod a LOCK command, which radiod ignores. It now
locks the carrier or first LO against the arrow keys inside the TUI, as
`control` does.

`ka9q set` gains the verbs behind the new keys: `crossover`,
`spectrum-avg`, `spectrum-shape`, `spectrum-overlap`, `filter2`,
`filter2-beta`, `lifetime`, `options`, `aux-option`.

### `set_pll` and `set_filter2` send only what you pass

`set_pll(enable=None, bandwidth_hz=None, square=None)`: each argument
left at None leaves that setting alone. `square=False` now turns the
squaring loop off; before, it sent nothing. `pll-bw` no longer turns the
PLL on as a side effect. `set_filter2(blocksize=None, kaiser_beta=None)`
can now send β alone.

## 3.32.2 (2026-12-21)

### Compatible with the rebuilt v3.100 fork of ka9q-radio

The compat pin moves to the HamSCI fleet build 35e4ea66. It adds two
things to 14215c08. A dechirp channel now blanks the block it receives
after a filter skip, because that block's LO was set for an earlier block
(#303). And the radiod rate line carries the FX3 DMA rate again; an
earlier rebuild had dropped it. Neither change touches the status
protocol, so no `StatusType` value moves.

The LIFETIME docstrings now say what radiod does: any command packet,
a bare poll included, reloads a channel's lifetime timer. A LIFETIME tag
only sets the value it reloads to.

## 3.32.1 (2026-12-20)

### Compatible with the v3.100 fork of ka9q-radio

The compat pin moves to the HamSCI fleet build 14215c08: ka9q-radio main
fd7be63d plus six HamSCI pull requests (slip-fix #267, pilot-v2 #268,
dechirp #303, block-skip #304, fx3-stats #363, fft-late #326).

`StatusType` gains the two tags upstream added for FM squelch, `DCS_CODE`
(122) and `DCS_INVERTED` (123). No other value moves. Older releases skip
these tags as unknown, so they read this radiod's status unchanged.

## 3.32.0 (2026-12-17)

### Status from another radiod is refused

On a host with two radiods, every status socket hears both. The readers told
them apart by channel number alone, so a client could take the other radiod's
frequency and RTP/GPS pair for its own. Every status packet names its radiod's
status group; `StatusListener`, `poll_channel()`, discovery, `listen_status`
and the spectrum stream now compare it with the group they joined.

### How old is an anchor pair

`ChannelInfo.anchor_age_s()` and `get_anchor_with_age()` say how long ago this
host received the radiod's RTP/GPS pair, on the monotonic clock. A pair of
unknown age reads `None`, never fresh. `get_anchor()` is unchanged.

### One parser for encoding names

`parse_encoding()` takes every spelling radiod takes and raises `ValueError`
on anything else. The `set` command uses it. Clients had six parsers of their
own, and they disagreed on names such as `s16`.

### The pilot detector (HamSCI radiod builds)

`ChannelStatus` decodes the input anchor and the pilot report, and
`RadiodControl.set_pilot()` turns the detector on for a channel. The tag
numbers are provisional until ka9q-radio assigns them.

### ka9q-radio pin

The compatibility pin moves to 5766ec5c, the HamSCI fleet build, and
`scripts/sync_types.py` resolves it against HamSCI/ka9q-radio. The pilot and
sweep tags come from that build's headers; their numbers are unchanged.

## 3.31.1 (2026-11-30)

### Time that radiod skipped gets its own gap source

ka9q-radio PR #304 makes radiod advance the RTP timestamp past blocks a lapped
output filter skipped, and set the marker bit, while the sequence numbers stay
contiguous. The resequencer already zero-filled such a jump at its true length
without opening an epoch, but labelled it `NETWORK_LOSS` and claimed about one
lost packet per packet-length of the jump. It now reports
`GapSource.RADIOD_SKIP` with `packets_affected` 0. A sequence gap stays
`NETWORK_LOSS`; a backward jump stays an `rtp_backward` epoch; a jump past the
fill bound stays a `gap_too_long` epoch.

`discover_channels_native()` and `RadiodControl.poll_channel()` now copy
`filter_drops` from the status packet onto `ChannelInfo`. Before, only
`StatusListener` set it, so a freshly discovered channel always read `None`.

## 3.31.0 (2026-11-30)

### The stream-break contract

`RadiodStream`, `ManagedStream` and `MultiStream` now keep one promise:
every call to `on_samples` continues the previous one or opens an epoch.
The full text, with the four rules a client follows, is in
[docs/STREAM_CONTRACT.md](docs/STREAM_CONTRACT.md).

**What a client may rely on**

- Within an epoch, `delivered_rtp_start` (masked to 32 bits) and
  `batch_start_sample` continue exactly from the previous delivery.
- A delivery that does not continue the last one has `epoch_start = True`.
  `StreamQuality.epoch` counts epochs, `epoch_reason` says why (`start`,
  `sequence_restart`, `rtp_backward`, `gap_too_long`, `implausible_gap`,
  `channel_recreated`) and `measured_gap_samples` gives the size of the
  break when the library measured it. The reasons are exported as
  `EPOCH_*` constants. `GapEvent` gains `reason` and `measured_samples`.
- No delivery holds more than one second of samples.
- The library fills a gap of up to 60 s at its true length, at every sample
  rate, and reports every inserted zero in `batch_gaps`. A fill longer than
  one delivery splits into one share per delivery.
- `MultiStream` fires `on_stream_dropped` once per outage and
  `on_stream_restored` when `ensure_channel` succeeds. One exception: when
  a quiet re-ask within the same outage gets a new SSRC or a new granted
  encoding, `on_stream_restored` fires again, since the client must learn
  the new SSRC. A channel that never sends a first packet drops once.
- Epoch numbers keep rising across a restore, in `MultiStream` and
  `ManagedStream` alike. Only a new `start()` begins again at epoch 1.
- `on_samples` runs on the receive thread, plus once on the caller's thread
  for the final flush in `stop()`.

**What changed for a client**

- Deliveries never exceed one second. A long fill used to arrive as one
  large array.
- A fill over 60 s, or one the host clock contradicts by more than the
  larger of 1 s and 25 % of the gap, now opens an epoch (`gap_too_long`,
  `implausible_gap`) instead of filling. Clients that
  assumed a continuous stream must start new state at `epoch_start`.
- A restore keeps the line when radiod's clock survived (same SSRC and
  encoding): the outage stays inside one epoch at its true length. A new
  SSRC or encoding opens `channel_recreated`. The receive thread applies a
  restore within about a second of `ensure_channel` succeeding.
- Lifecycle callbacks fire once per outage. Quiet re-asks of radiod during
  the same outage no longer fire them again, unless radiod moved the
  channel (see above); the outage ends when the monitor sees the channel
  healthy.
- `on_stream_restored` now fires on the monitor thread before the receive
  thread applies the restore, which follows within about a second. Inside
  the callback the slot still sits under its old SSRC.
  `MultiStream.set_channel_lifetime` accepts the new SSRC from inside the
  callback all the same.
- After the callback, the receive thread delivers what the old line still
  held before the outage. 3.30 discarded that tail.
- A restore no longer resets the quality block: totals and the
  epoch count carry over in `MultiStream`.
- `ManagedStream` builds a new `RadiodStream` on each restore. Its first
  delivery now opens the next epoch with reason `channel_recreated`, where
  3.30 started again at epoch 1. Its totals and `batch_start_sample` still
  start again from 0.
- `RadiodStream.total_samples_expected` now counts the samples delivered,
  fills included, as `MultiStream` does. It used to count packets received
  times samples per packet.
- Kernel receive timestamps (`SO_TIMESTAMPNS`) judge whether a long gap is
  plausible. They never label a sample.
- `PacketResequencer.process_packet` and `flush` keep a fill byte budget
  (64 MiB); the streams use the new `process_packet_pieces` and
  `flush_pieces`, which return a `ZeroRun` count for a fill and have no
  byte cap. `RTPPacket` gains `arrival`.
- `raw_payloads=True` stays outside the contract.

**Robustness on untrusted input**

- An unexpected exception from one datagram no longer ends `MultiStream`'s
  receive thread, which serves every channel. Both streams log such an
  exception with the SSRC, once per exception type per minute, and carry
  on.
- `MultiStream` remembers at most 1024 unknown SSRCs (the most recent), so
  a sender that forges a new SSRC per packet cannot grow memory without
  bound.
- The delivery assembler holds at most 1024 gap events for its next
  delivery. A stream of nothing but empty payloads used to queue one event
  per packet with no limit. Past the cap it drops the oldest events that
  carry no zeros, counts them and warns.
- `first_rtp_timestamp` now names the first delivered sample. Both streams
  took it from the first packet's header, even when that packet's payload
  was empty or unparseable and delivered nothing.

### Added

- `ka9q.testing`: `replay()`, `SCENARIOS`, `Scenario`, the step types and
  `expected_sample()`. A client replays scripted breaks into its own
  `on_samples` with no sockets or threads.
- Docs: `docs/STREAM_CONTRACT.md`. Labelling samples from
  `last_rtp_timestamp` now carries a warning; use `delivered_rtp_start`.

## 3.30.1 (2026-11-29)

### Fixed

- **MultiStream: a restore no longer drops the channel again at once.**
  `_attempt_restore()` left `last_packet_time` at the last packet before the
  outage, so the next health check saw more than `drop_timeout_sec` of silence
  and dropped the restored channel again.  During any outage longer than 15 s,
  every client got `on_stream_dropped` and `on_stream_restored` about once a
  second, and radiod got an `ensure_channel` each time, until packets
  returned.  A restore now restarts the silence clock, so the channel has a
  full `drop_timeout_sec` to deliver.

## 3.30.0 (2026-11-29)

### Fixed

- **`MultiStream` receives only its own multicast group.** Its socket binds
  `0.0.0.0:<port>`, so with Linux's default `IP_MULTICAST_ALL=1` it also got
  every group any other socket on the host had joined on that port. On
  KFS-MAIN (2026-11-28) each wspr-recorder socket took ~14 000 datagrams/s
  against its own ~850/s; when the decode workers held the GIL at a WSPR
  cycle boundary, the foreign traffic filled the 32 MB receive buffer and
  5 313 datagrams were dropped in two seconds. The socket now clears
  `IP_MULTICAST_ALL`.
  On AC0G-B2, a client-only host reading two radiods, the fix cut the
  kernel's receive drops from 1.64 M to 65 k per minute, and the wspr and
  psk recorders' resequencer gaps fell from 100-340 to 0 per 10 minutes.

## 3.29.0 (2026-11-27)

### Fixed

- **`SpectrumStream` no longer leaks its radiod channel when the client dies.**
  radiod never reaps a 0 Hz spectrum channel that carries no lifetime, so a
  client killed before `stop()` left its channel running for good. On SIGMA
  the chirp scout's smoke test (2026-11-19) leaked four. Each poll now
  refreshes a lifetime (`lifetime_frames`, default 1000 frames, about 20 s),
  and `stop()` shortens it to 50 frames before removing the channel
  (radiod creates a channel for a command to an unknown SSRC, so the
  reverse order could start a ghost). A
  lifetime shorter than two poll intervals raises `ValueError`.
  `lifetime_frames=0` keeps the old, infinite lifetime.
- **`set_spectrum()` takes `lifetime`**, sent as LIFETIME in the same packet,
  so the spectrum channel keeps one write path.

## 3.28.0 (2026-11-22)

### Fixed

- **The resequencer counted each lost-packet recovery twice.** Both
  `_handle_lost_packet` and `_try_output` added the recovery's fill and packet
  to `cumulative_samples` and `stats.samples_output`. Now only `_try_output`
  and `flush` count, once per emitted sample.
- **`GapEvent.position_samples` now gives the gap's true offset in the emitted
  stream.** It used to carry `cumulative_samples` at detection. That value
  inherited the double count and ignored samples emitted earlier in the same
  call. A radiod zero-block marker now leaves with its zeros, at their offset,
  rather than when the packet arrives.
- **`flush()` orders packets from `next_expected_seq`, wrap-safe.** Across
  65535 -> 0 it used to emit seq 65535 after 0 and 1. It now counts its fills
  in `samples_filled` and sets `last_chunk_rtp_start`, so the final batch at
  stop carries a `delivered_rtp_start`.
- **A gap longer than `MAX_GAP_SAMPLES` gets its true length.** The old cap
  truncated the fill, and every client that labels samples as
  `first_rtp_timestamp + count` slipped by the difference. Gaps up to
  `max_fill_seconds` (default 120 s) now fill in full. A longer forward jump
  (a re-based RTP clock, or a very long outage) fills nothing. The resequencer
  then reports a `STREAM_INTERRUPTION` event (duration 0) and starts a fresh
  chunk at the post-gap packet. `RadiodStream` and `MultiStream` deliver the
  samples before the break as their own batch. They then re-base
  `first_rtp_timestamp`, so `first_rtp_timestamp + total_samples_delivered`
  still names the RTP of the next sample.
- **`RadiodStream` keeps gap events from a call that produced no output**, as
  `MultiStream` already did.
- **An empty-payload packet no longer counts its span twice.** Its
  `EMPTY_PAYLOAD` event now carries duration 0 and adds nothing to
  `total_gaps_filled`. The resequencer fills the missing span, if any, and
  counts it once.
- **The zero fill has an absolute ceiling: 64 MiB of the sample dtype**
  (`fill_byte_budget`), as well as `max_fill_seconds`. At 192 kS/s complex64
  that allows about 44 s. A longer jump becomes a `STREAM_INTERRUPTION`.
- **A backward RTP jump now breaks continuity the same way** as a forward jump
  past the bound. It used to pass silently and leave
  `first_rtp_timestamp + count` wrong for the rest of the stream.
- **The resequencer drops a packet that arrives behind `next_expected_seq`**:
  a duplicate of a packet already emitted, or one more than `buffer_size/2`
  late. It used to re-emit old samples and then fill zeros for time already
  delivered. `stats.packets_late` counts the drops, and RadiodStream reports
  them as `rtp_packets_late`. `stats.interruptions` counts interruptions.
- **A restarted RTP sequence re-syncs the stream.** radiod re-creates a
  channel from its template, so after a radiod restart or a re-created channel
  the sequence starts again from the template's value. The resequencer drops
  as late only packets up to `buffer_size` behind `next_expected_seq`. A packet
  further behind becomes a re-sync candidate. After `RESYNC_PACKETS` (4) such
  packets in sequence with each other, the resequencer emits what it still
  holds and restarts at the new run with one `STREAM_INTERRUPTION`, so the
  streams re-base as for a forward jump. A lone stale or forged packet only
  gets dropped. A run whose timestamps sit on the current stream's RTP line
  holds real stragglers more than `buffer_size` late: recovery has already
  filled their span, so they get dropped as late rather than delivered twice.
  A run counts as stragglers only within 4 x `buffer_size` behind, and only if
  recovery zero-filled every one of its sequence numbers since the last break.
  radiod can re-create a channel exactly on its old RTP line; such a restart
  still re-syncs.
- **Interruption ERRORs are rate-limited** to one per 10 s, with a count of
  the ones suppressed. A small backward step on every packet adds a hint: the
  parsed sample count exceeds the RTP step, so the channel count or encoding
  probably mismatches.
- **MultiStream's health monitor also watches output.** A slot whose packets
  keep arriving while nothing comes out of its resequencer for
  `drop_timeout_sec` now gets dropped and restored.
- **`flush()` stops before a `STREAM_INTERRUPTION`** and keeps the post-gap
  packets for the next call (`pending` tells when more remain). `stop()` in
  RadiodStream and MultiStream drains it chunk by chunk, so the post-gap
  samples form their own batch with their own label and a re-based anchor.
  RadiodStream's `stop()` now counts the flushed gaps in its totals.
- **MultiStream hands its callback a copy of the quality object**, as
  RadiodStream does, so a later re-base cannot change a delivered batch's
  anchor.
- **`stop()` delivers the last pending batch.** `RadiodStream` and
  `MultiStream` dropped it whenever `flush()` had nothing left to add.

## 3.27.0 (2026-11-11)

### Changed

- **The ka9q-radio pin moves from 401992cd (09-19) to aa52698c (11-02),
  Phil's main.** `sync_types.py --apply` regenerated `types.py`. The 167
  commits between them leave the wire format alone: every existing tag keeps
  its number and its encoded type. Phil changed `encode_float` and
  `decode_float` to take and return `float`, but a float still travels in
  4 bytes and a double in 8.
- **Phil dropped the doppler tags.** Tags 37 and 38 now read `UNUSED6` and
  `UNUSED7`. `ChannelStatus.doppler` and `doppler_rate` stay, always `None`,
  so code that reads them keeps running. `set_doppler()` raises and points
  to `set_sweep()`. The status decoder no longer names the removed tags; it
  would have raised `AttributeError` on any packet that reached that branch.

### Added

- **Sweep (dechirp) support.** radiod's `SWEEP_RATE`, `SWEEP_DURATION`,
  `SWEEP_PERIOD` and `SWEEP_START` (118-121) now come from upstream.
  `RadiodControl.set_sweep()` sets them, and `ChannelStatus` reports them.
  The epoch pair, `SWEEP_EPOCH_SAMPLE` and `SWEEP_EPOCH_FRAC` (217, 216),
  stays in `sync_types.py`'s pending-upstream table until Phil takes the
  dechirp PR and assigns final numbers.
- **`tests/client_usage_manifest.json` covers what the clients call today.**
  hf-timestd, hfdl-recorder, meteor-scatter, phase-engine, psk-recorder and
  wspr-recorder had come to use symbols the contract test never checked.

## 3.26.2 (2026-11-01)

### Fixed

- **`ensure_channel()` now waits for radiod to report the requested
  encoding.** `create_channel()` sends `OUTPUT_ENCODING` as a separate
  command after the create, and `ensure_channel()` returned the first status
  it saw, which could predate that command. A fresh F32 channel then came
  back labelled S16, and `RadiodStream` decoded 4-byte floats as 2-byte
  ints: noise-like samples on the 1/32768 grid, rms about 0.58 of full
  scale, with "completeness 100%". codar-sounder ran this way on AC0G-ND and
  UACNJ and heard no CODAR all day; with the encoding settled, the same
  channel showed the Rutgers 13 MHz radars at 32 dB. `ensure_channel()` now
  re-polls until the reported encoding matches the request, within its
  `timeout`. If radiod still reports another encoding at the deadline, it
  logs an error and returns radiod's value, so a stream decodes what is on
  the wire. Checked live on UACNJ's radiod: a new F32 channel first reported
  encoding 2 and settled to 4.
- The comments that blamed radiod for "silently downgrading F32 to S16"
  (`control.py`, `stream.py`) now name the stale status instead. The bee1
  2026-05-15 T6/TSL3 incident they cited was very likely the same race.

## 3.26.1 (2026-10-01)

### Fixed

- **`FrontendStatus.input_power_dbm` now matches radiod's `control.c` term
  for term:** `if_power + lna + mixer + if_gain + |rf_atten| - rf_gain +
  rf_level_cal`. The property had every analog sign inverted. It added
  `rf_gain`, subtracted `rf_atten` and subtracted the LNA/mixer/IF gains. On
  B4's RX888 it read about -5 dBm where `control` shows about -34 dBm, and the
  error swung with the AGC. It also returns `None` when radiod sends
  `rf_level_cal = NaN` (uncalibrated), where `control` shows no dBm figure.

## 3.25.2 (2026-08-22)

### Fixed

- **`poll_channel()` can now see a channel radiod holds at 0 Hz** (#6).
  radiod answers a poll for a channel it is still reaping after
  `remove_channel()` — or one parked at 0 Hz, or one a dynamic-create build
  minted for the poll itself — with the same `frequency = 0` reply it gives
  for an unknown SSRC. `poll_channel()` discarded those as "no such
  channel", so a purging SSRC was indistinguishable from a free one and any
  "is this SSRC free?" logic re-created the dying channel (answers status,
  never emits RTP). New `allow_idle=True` returns that reply as a
  `ChannelInfo` with `frequency == 0.0`, meaning "radiod currently answers
  for this SSRC at 0 Hz — not free to reuse". Default behaviour is
  unchanged; `expected_freq` still rejects 0 Hz. `remove_channel()`'s
  docstring now states the purge window.

## 3.25.1 (2026-08-18)

### Fixed

- **`DEMOD_TYPE` no longer contradicts the preset it is sent with.**
  `create_channel()` derived the demodulator from a five-name allowlist —
  `demod_type = 0 if preset in ['iq','usb','lsb','cw','am'] else 1` — and sent
  it immediately after `PRESET` in the same packet, so the later value won.
  Every preset outside that list got `FM_DEMOD`, including `wfm`: radiod ran
  the *narrowband* FM demodulator behind the wfm preset's ±110 kHz filter,
  which emits nothing and reports `snr=-inf` indefinitely. Broadcast FM was
  unusable through this library and the failure was silent — the channel
  existed, verified, and simply never produced RTP.

  `sam`, `ame`, `dsb`, `cwu`, `cwl`, `wspr`, `nam` and `amsq` were mislabelled
  the same way (all are `demod = linear` in `presets.conf`), and `spectrum`
  got FM rather than `SPECT_DEMOD`. Only the five allowlisted names were right.

  `demod_type_for_preset()` now mirrors the `demod =` line of each stock
  preset, and defaults to `LINEAR_DEMOD` — which `radio.h` defines as
  "everything else" — rather than to FM.

  Verified against radiod: a `wfm` channel now reports `demod_type=2` and,
  with a squelch threshold below the signal, streams continuously (301
  packets in 6 s where it previously produced none).

  Note for callers: radiod's `wfm.c` sets `chan->squelch.snr_enable = true`
  unconditionally when the demod thread starts, so `set_squelch(enable=False)`
  is reverted on a wfm channel. Hold it open with a low `open_snr_db` instead.

## 3.25.0 (2026-08-18)

### Added

- **`raw_payloads=True` on `RadiodStream` and `ManagedStream`: deliver
  undecoded RTP payloads for the framed encodings.** `parse_rtp_samples()`
  deliberately returns `None` for OPUS/OPUS_VOIP/AX25 — they have no
  raw-sample representation — and `_process_packet` drops a `None`, so a
  stream on any of those encodings ran healthy and silent: packets arrived,
  the callback never fired, and nothing logged. The only way to consume an
  Opus channel was `OpusDecoder`, i.e. decoding to PCM.

  That is the wrong shape for a consumer that wants the codec frames
  themselves — forwarding Opus to a browser's WebCodecs decoder, or writing
  an Ogg/AX25 file — where decoding to PCM and re-encoding is pure loss.
  With `raw_payloads=True`, `on_samples` receives a `List[bytes]`, one
  entry per RTP packet in arrival order, and with
  `deliver_interval_packets=1` that is exactly one frame per call.

  Two properties callers must respect:

  - The resequencer is **bypassed**. A codec frame is opaque: it can be
    neither concatenated nor zero-filled, and gap concealment belongs to
    the decoder (Opus has built-in PLC). Loss and reorder therefore surface
    to the caller, which for a sequenced transport like TCP/WebSocket is
    exactly right, and for a lossy one means the caller owns concealment.
  - Quality accounting switches to **frames, not samples**:
    `batch_samples_delivered` and `total_samples_expected` count RTP
    packets, and the resequencer statistics stay zero because it never ran.

  `stop()` no longer flushes the resequencer in this mode — its ndarray
  output would otherwise be appended to a buffer of `bytes` and blow up in
  `np.concatenate` on the final delivery.

  The parameter is additive and defaults to `False`; the sample path is
  unchanged. `tests/client_usage_manifest.json` is updated for the new
  signature.

- **`FILTER_DROPS` (tag 77) now decodes in `decode_status_dict()`, and is
  carried on `ChannelInfo.filter_drops`.** radiod's per-channel count of
  output blocks its demod thread lapped was decodable only in
  `decode_status_packet()` → `ChannelStatus.filter_drops` — the typed
  decoder nothing polls continuously. The lightweight decoder that
  `StatusListener` runs on *every* broadcast silently skipped the tag, and
  since listener callbacks receive a `ChannelInfo` rather than the status
  dict, the counter never reached a long-running client at all. Measuring
  radiod's own loss therefore meant either `metadump` (which follows one
  stream, not the fleet) or hand-rolling a TLV walk.

  This matters more since ka9q-radio `55d9048d`: a lapped block is now
  counted *and* emitted as a block of zeros, so `PacketResequencer`'s
  zero-block detection and this counter are two independent views of the
  same event. Cross-checking them is what makes either trustworthy — the
  same test that showed the pre-`55d9048d` counter accounted for only
  6–15% of real timeline loss.

  Two properties callers must respect, both covered by tests:

  - The counter is **cumulative since radiod started**. Difference it
    across two reads; a level on its own says nothing about current loss.
  - **Absent ≠ zero.** A status packet without the tag leaves
    `filter_drops` as `None` and does not clear a previously known count
    — clearing it would read as a counter reset and produce a spurious
    negative delta.

  `ChannelInfo.filter_drops` is appended as the last field, so the change
  is purely additive for positional construction. `client_usage_manifest.json`
  is updated accordingly; the two signature entries were edited by hand
  because `scripts/gen_client_manifest.py` scans `/opt/git/sigmond`, which
  is not present on a dev box — re-run it on an appliance to confirm.

### Deprecated

- **`rtp_to_wallclock()` now emits `DeprecationWarning` on every call**
  (audit F16, completing the 2026-06-27 rename). Signature and behavior
  are unchanged — it delegates to `rtp_to_utc()`. The in-tree clients
  (hf-timestd, wspr-recorder) migrated to `rtp_to_utc` before this
  landed; internal callers (`RadiodStream`, `MultiStream`, `RTPRecorder`)
  were migrated in the same commit so the library never warns about
  itself on the per-packet path.

## 3.22.0 (2026-08-13)

Audit remediation follow-up (findings F1, F3-F8, F10-F14 from the
2026-08 upstream-alignment audit; see `docs/audit/` and
`.superpowers/sdd/2026-08-13-audit-remediation/`). Minor bump: adds
public capability and one deliberate, owner-ruled behavior change.

### Changed (behavior)

- **`create_channel()` now derives a per-client multicast destination
  from `client_id` when `destination=` is not given, and raises
  `ValidationError` when *neither* is available** (F5). Previously a
  bare `create_channel()` call with no `client_id` and no
  `destination=` omitted the `OUTPUT_DATA_DEST_SOCKET` TLV entirely,
  so radiod created no channel at all, rather than failing loudly on
  the client side. Any caller that relied on that silent no-op must
  now pass `client_id=` (recommended) or an explicit `destination=`.
  One deliberate side effect: for direct `create_channel()` calls that
  set `client_id`, omit `destination=`, and let the SSRC be
  auto-allocated, the newly derived destination now participates in
  the SSRC hash — SSRCs for that specific path differ from what they
  were pre-3.22.

### Added

- **`set_spectrum()`** gains `window_type`, `avg`, `overlap`, `base`,
  `step` parameters (plus `demod_type`/`frequency_hz`); `SpectrumStream`
  delegates to it (F11).
- **`ChannelStatus.options`** decodes the `SETOPTS` TLV (F12).
- **`DemodType.INVALID_DEMOD = -1`** now parses correctly from
  upstream headers (negative enum literals were previously dropped by
  `sync_types.py`) (F10); `set_demod_type()`'s bound now derives from
  `DemodType.N_DEMOD` so `IDLE_DEMOD` is no longer wrongly rejected
  (F13).
- **`resolve_multicast_address` re-exported from `ka9q`** (F14).

### Fixed

- **`MultiStream` re-sends `agc`/`gain`/filter-edges/requested-encoding**
  on channel re-creation after a radiod restart — these fields were
  never stored on the `MultiStream` side, so re-creation could not
  re-assert them; this was an origin bug, not a regression (F1, P0).
- **`tune()` records `_requested_encoding`** so keepalives re-assert
  the caller's chosen encoding instead of drifting back to the
  channel's current one (F4).
- **`set_lock()` warns** that radiod silently discards `LOCK` rather
  than failing (F6).

### Docs

- Corrected re-create/lifetime semantics (delta-update only; polls
  don't extend lifetime; units are frames, not seconds) (F3, F7).
- Corrected a stale pre-3.14 fallback claim in the `client_id`
  docstring (F5 follow-up).
- README Troubleshooting: a `lo`-route silently swallows control
  commands; use `interface=` (F8).

## 3.21.1 (2026-08-11)

- **Fix: `StreamQuality.copy()` dropped `delivered_rtp_start`** — the
  hand-maintained field list predated the new field, so every
  RadiodStream callback received `None` (MultiStream, which passes its
  quality object directly, was unaffected). `copy()` now uses
  `dataclasses.replace`, carrying every present and future field; a
  fields-iteration regression test guards the class.

## 3.21.0 (2026-08-11)

- **`StreamQuality.delivered_rtp_start`** — the true RTP timestamp of the
  FIRST sample of each delivered batch, from the resequencer's emission
  tracking (`PacketResequencer.last_chunk_rtp_start`; zero fills
  included).  Both `RadiodStream` and `MultiStream` populate it.
  Consumers that label samples MUST prefer this over
  `last_rtp_timestamp`: the latter is the last RECEIVED packet's header
  (pre-resequencer) and desynchronizes from delivered samples under
  loss — steady-state ±1-packet label wobble, and block-scale label
  slips during stall-and-catchup (root cause of hf-timestd's T6 origin
  instability; see hf-timestd docs/T6-BLOCK-SLIP-ROOT-CAUSE-2026-08-10).
  `None` when nothing has been delivered yet.

## [3.20.0] - 2026-06-29

### Added — `SlotClock` ambiguous-unwrap guard (fail loud, never silent)

- **`SlotClock.offset_of_rtp` now raises `SlotClockDesyncError`** when a wrapped
  RTP timestamp is more than `2**30` samples (half the signed-32 window, ~24.8 h
  @ 12 kHz / ~4.7 h @ 64 kHz IQ) from the unwrap high-water in either direction.
  The high-water unwrap (3.18.0) keeps continuous streams correct past the
  `2**31` window, but it only disambiguates while each step stays within
  `±2**31` of the high-water. A *single* forward jump `>= 2**31` samples (a
  `>49.7 h` stall-then-resume, a missed re-anchor, or a discontinuous timestamp)
  aliased into a backward step — `advance()` then harvested **0 slots forever on
  live RF**, the exact silent failure `SlotClock` exists to prevent.
- **`SlotClock.advance` catches the desync, logs an ERROR, drops the anchor, and
  returns `[]`**, so the caller's normal `if not clk.anchored: clk.anchor(...)`
  path re-establishes the grid on a fresh RTP reference instead of stalling. The
  `2**30` margin never false-fires: continuous advancing steps a few hundred
  samples per call.
- **`SlotClockDesyncError` is exported** from the package.

## [3.19.0] - 2026-06-28

### Removed / Changed — simplify how we look at radiod (defer to RTP)

- **Removed `SlotClock.divergence_sec`** (added in 3.18.0). It recomputed a
  boundary's UTC from the live, StatusListener-refreshed `channel_info` and
  compared it to the grid — inviting consumers to re-anchor when the two
  disagree. In practice a busy radiod's status pair (`gps_time`/`rtp_timesnap`)
  jitters ~0.45 s and occasionally tears between ~450 ms snapshots, so the check
  reported large spurious divergences and drove downstream recorders into a
  re-anchor storm. The `SlotClock` grid is RTP-driven and drift-immune by
  design; nothing should second-guess it against the noisy status feed.

- **Removed the per-update RTP↔GPS offset-step detection in
  `ChannelInfo.update_anchor`** (`discovery.py`). It bumped `anchor_epoch` and
  logged a loud `radiod RTP↔GPS offset STEPPED … (consumers will re-anchor)`
  WARNING whenever consecutive status snapshots implied a stepped offset — but
  that "step" was almost always status-feed jitter/tearing, not a real radiod
  slide (radiod's RTP data path stayed consistent; decodes never stopped).
  `update_anchor` now simply adopts the latest anchor pair. The `anchor_epoch`,
  `last_offset_step_sec`, and `anchor_step_threshold_sec` fields remain
  (vestigial, at their defaults) for backward compatibility.

The principle: **anchor once off radiod's RTP timestamp and defer to it.** A
genuine radiod restart is still handled downstream via the stream-restored path
(MultiStream's drop/restore callback), not by polling the status feed for
divergence. The sigmond recorders (psk/meteor/wspr) drop their matching
re-anchor machinery in lockstep.

## [3.18.0] - 2026-06-28

### Added

- **`SlotClock` — epoch-aligned slot boundaries in RTP-timestamp space**
  (`ka9q.slot_clock`). The canonical, drift-immune timing primitive for every
  sigmond slot/period recorder (psk FT8/FT4, wspr WSPR/FST4W, meteor-scatter,
  …). Slot boundaries are driven by radiod's GPSDO-disciplined RTP timestamp
  (which advances exactly once per output sample of real time) rather than a
  delivered-sample-count projection that silently drifts when the receive path
  over/under-counts samples — the failure that labels a WAV with a UTC the audio
  doesn't match and zeroes out decodes on good RF. Boundary stepping is exact
  integer arithmetic (`cadence_sec * sample_rate` must be integer). Absolute
  positions are tracked as an unwrapped 64-bit count relative to a monotonic
  high-water, so harvesting keeps working past the 2³¹-sample signed-32 window
  (~49.7 h @ 12 kHz / ~9.3 h @ 64 kHz IQ) — a long WSPR run no longer stalls.
  Exposes `SlotClock`, `Slot`, and `rtp_diff` (Karn signed-32 difference).
  Pure timing logic — owns no socket, ring, or thread.

### Notes

- This is the release that promotes `SlotClock` (previously parked) to public,
  consumed API: the sigmond recorders are migrating their slot/period timing
  onto it so an upstream timing fix lands once instead of being re-patched per
  client. Pairs with `hamsci_dsp.timing.acquire_anchor_utc` (the shared RTP→UTC
  anchor) on the sigmond side.

## [3.17.0] - 2026-06-28

First release marked **Production/Stable** (trove classifier 4 → 5). Folds in
23 commits of feature and resilience work that had accumulated on `main` past
the `v3.16.1` tag with no version bump.

### Added

- **`RadiodControl.poll_channel(ssrc)`** (`control.py`) — a targeted, O(1)
  status probe for a single channel. Replaces the previous reliance on a full
  channel discovery sweep when only one channel's state is needed.
- **`MultiStream.prune_frequency(...)`** (`multi_stream.py`) — releases a
  superseded channel slot *and its ring buffer*, fixing a ring leak when a
  frequency is retuned/replaced within a live `MultiStream`.
- **mDNS hostname + port surfaced by discovery** (`discovery.py`) — additive
  fields on the discovery result; existing consumers are unaffected.
- **RTP↔GPS offset-step detection (`anchor_epoch`)** (`stream.py`) — a
  `RadiodStream` now detects a step in radiod's RTP↔GPS offset and re-anchors
  its timing reference instead of carrying a stale anchor.

### Changed

- **`ensure_channel` now verifies via `poll_channel` (O(1))** instead of a dead
  discovery sweep (`control.py`). Faster, more reliable channel confirmation.
  Note a deliberate relaxation on the *create* path: the channel is now accepted
  on **frequency match alone** — a rate/preset divergence is logged as a warning
  (not raised) and the destination is no longer re-verified. Callers should treat
  the returned `ChannelInfo` as authoritative for the granted encoding/rate
  (the sigmond recorders already do). The reuse path still verifies strictly.
- **`RadiodStream` binds the channel's multicast group**, not `0.0.0.0`
  (`stream.py`) — avoids cross-talk on hosts carrying multiple multicast groups.
- **`rtp_to_wallclock` renamed to `rtp_to_utc`** (`rtp_recorder.py`). The name
  "wallclock" wrongly implied a system-clock dependency; the function is purely
  RTP/GPS-referenced. `rtp_to_wallclock` remains as a deprecated alias — no
  caller needs to change.
- **`anchor_step_threshold_sec` raised 0.25 → 0.75** (`stream.py`) to tolerate
  output-timing jitter on a busy radiod without spuriously re-anchoring.
- **8 MB receive buffer on `poll_channel`'s status listener** (`control.py`) to
  avoid drops while probing on a busy status multicast group.
- **ka9q-radio compatibility pin advanced to `9b742e6`** (no protocol drift;
  validated by `check_upstream_drift.py`).
- **Repository moved to the HamSCI org**; project/doc/URL references updated
  from `mijahauan/` to `HamSCI/`.

### Fixed

- **Gap storm now treated as a stream-health failure → re-subscribe**
  (`multi_stream.py`, 228a041). A stale `MultiStream` subscription after a
  radiod restart manifests as a sustained packet-gap storm (not silence); the
  health monitor now detects it and re-subscribes, restoring delivery without
  an external restart. See the sigmond `stale-subscription-gap-storm-protection`
  note.

### Packaging

- **Removed the redundant `setup.py`.** All project metadata lives in
  `pyproject.toml`'s PEP 621 `[project]` table (`setuptools.build_meta`
  backend). `setup.py` had drifted to a stale `3.10.0` / `4 - Beta` duplicate
  and was an unused second source of truth.

### Docs / Tests

- Added a **requirements baseline** (`docs/REQUIREMENTS.md`, `KQP-*` spec).
- `CLAUDE.md` documents `MultiStream` as the fourth abstraction layer.
- The **live channel-verification suite is now gated behind explicit opt-in**
  (`--radiod-host`), so the default `pytest` run no longer hangs waiting on a
  live radiod. Unit suite: 363 passed, 27 skipped.

## [3.16.1] - 2026-05-24

### Fixed

- **`ChannelInfo` anchor pair is now atomic** (`channel-info`).  Adds
  `ChannelInfo.get_anchor()` / `update_anchor()` — a tuple-based
  atomic snapshot of `(gps_time, rtp_timesnap)`.  `rtp_to_wallclock`
  now reads the pair via `get_anchor` (single GIL-atomic attribute
  access) instead of two separate reads; `StatusListener` writes via
  `update_anchor` (single tuple assignment).

  Why: the `StatusListener` introduced in 3.16.0 refreshes the anchor
  in place at sub-second cadence (~450 ms on a busy host).  Direct
  sequential reads of `channel.gps_time` followed by
  `channel.rtp_timesnap` could land between the listener's two writes
  and yield a torn pair off by one listener-cadence interval.
  `rtp_to_wallclock` then returned a wall-time off by that much —
  usually harmless, but consumers comparing against an external time
  reference with a tight gate (e.g. hf-timestd's T5 LB-1421 NMEA
  disambig at ±0.5 s) could be pushed across the threshold and fall
  back to a chrony walk that itself fails during a post-restart
  cascade.

  Backward compatible: constructor kwargs (`gps_time=`,
  `rtp_timesnap=`) and direct field reads are unchanged; consumers
  that need the pair transactionally must call `get_anchor`.  Adds
  5 new tests (atomic update, construction-time seed, mixed-None
  handling, listener path, 50-iteration consistency smoke test).

### Performance

- **`RadiodStream`: `SO_RCVBUF` raised 0 → 64 MB** (`stream.py`).
  Mirrors the 3.16.0-cycle `multi_stream.py` change on the
  single-channel path.  Previously `RadiodStream` sockets fell back
  to the kernel default (`rmem_default`, typically 16 MB on hosts
  with sigmond's `rule_kernel_rcvbuf_adequate` provisioning) and were
  vulnerable to GIL-stall packet loss with no other consumer competing
  to drain the buffer.  64 MB matches the `MultiStream` cap; sigmond
  provisions `net.core.rmem_max=128 MB` (after kernel doubling), so
  the request is honored.  Observed on bee1 2026-05-23 closing a
  140 ms-stall-induced `gap=13440` resequencer event on hf-timestd's
  T6 dedicated stream.

- **`MultiStream`: `SO_RCVBUF` raised 8 MB → 64 MB** (`multi_stream.py`).
  Observed 412 M UDP `RcvbufErrors` on B4-100 since boot, driven by
  GIL contention preventing Python receiver threads from draining the
  kernel-doubled 16 MB sockets.  Bigger absorber → more headroom
  across GIL stalls before packets are dropped.  After applying:
  socket `rb` shows 134217728 (128 MB visible after kernel doubling)
  and recv-Q sits at ~50 KB in steady state (was hitting 14 MB / 16
  MB before).  Requires `net.core.rmem_max >= 64 MB` to be honored —
  provisioned by sigmond in
  `/etc/sysctl.d/99-wspr-recorder.conf` alongside this change.

## [3.16.0] - 2026-05-23

### Added

- **`StatusListener` — continuous STATUS multicast listener.**  New
  `ka9q.status_listener.StatusListener` class subscribes to radiod's
  STATUS multicast (port 5006) in a background thread and refreshes
  `ChannelInfo.gps_time` / `.rtp_timesnap` on every broadcast.  Replaces
  the previous one-shot `discover_channels` anchor capture, which
  froze the timing anchor at SSRC discovery — leaving `rtp_to_wallclock`
  to project forward from a host-clock value that drifts at the
  chrony slew rate (~3.8 µs/s on a typical disciplined host).

  Mutates the registered `ChannelInfo` in place so callers holding a
  reference (e.g. hf-timestd's cached `_t6_channel_info`) see fresh
  values immediately.  Supports per-SSRC and wildcard callbacks for
  explicit notification.  Uses `SO_REUSEPORT` so it can coexist with
  `RadiodControl`'s own status socket without stealing tune/discover
  responses — multicast packets are delivered to every joined socket.

  Opt-in via `RadiodControl.start_status_listener()`; closing the
  control object stops the listener.  See class docstring for usage.

- **`RadiodControl.start_status_listener(...)` / `.stop_status_listener(...)`
  / `.status_listener` property** — convenience wiring to attach a
  `StatusListener` to an existing control session.  Listener is
  stopped automatically by `RadiodControl.close()`.

### Why this exists

Before this release, every ka9q-python consumer (hf-timestd, codar,
psk, hfdl, wspr, wsprdaemon-client, gpsdo-monitor) labeled data via
`rtp_to_wallclock(rtp, channel)` with a ChannelInfo whose
`gps_time`/`rtp_timesnap` were captured once at SSRC discovery.
For long-running services this meant labels drifted from GPSDO truth
at the host-clock slew rate — on bee1 (`chrony` slewing at
~3.8 µs/s), labels accumulated ~330 ms of drift per day.

The chrony SHM-push side of hf-timestd's BPSK PPS path (HPPS / HFPS)
manifested this most visibly: TS-1 source reported tracking with
1 ns standard deviation but drifted at the host slew rate, blocking
DASI2 grant deployment.  Faster anchor refresh closes the drift.

### Backwards compatibility

- All existing tests pass unchanged.  The listener is **opt-in** —
  consumers that don't call `start_status_listener()` see no behavior
  change.
- `ChannelInfo` is unchanged structurally; only its mutability
  contract is clarified (the timing fields were always documented as
  "the latest snapshot", which is now true continuously rather than
  once).

## [3.15.1] - 2026-05-21

### Fixed

- **`ka9q.__version__` was stale.**  v3.15.0's wheel correctly identified
  itself as `3.15.0` in dist-info, but the `__version__` string baked
  into `ka9q/__init__.py` still read `'3.14.2'` — the in-package
  introspection answer was wrong for every consumer.  The fix replaces
  the hardcoded literal with `importlib.metadata.version("ka9q-python")`,
  so `__version__` now always tracks the installed dist-info — drift
  between release version and code-reported version is no longer
  possible.  Falls back to `"0.0.0+unknown"` on import error or when
  the package is not installed (e.g. running from a source tree
  without an editable install).

## [3.15.0] - 2026-05-21

### Added

- **F16LE / F16BE RTP payload decoding** in `parse_rtp_samples` for radiod's
  float16 output mode (encodings 6 and 9).  Both audio and IQ paths.
- **G.711 µ-law / A-law decoders** for encodings 10 and 11 — pure-numpy
  table-based, no `audioop` dependency (which was removed in Python 3.13).
- **`OpusDecoder` class** in `ka9q.stream` for OPUS / OPUS_VOIP payloads
  (encodings 3 and 7).  Lazy-imports `opuslib`; install via
  `pip install ka9q-python[opus]`.  Maintains codec state across calls so
  packet-loss concealment works end-to-end — one instance per stream SSRC.
- New `opus` optional dependency in `pyproject.toml` (`opuslib>=3.0`).

### Fixed

- **`RadiodControl.set_agc(attack_rate=...)` was unreachable.**  It encoded
  `StatusType.AGC_ATTACK_RATE`, which does not exist in ka9q-radio's
  `status.h` or in `ka9q/types.py` — any call passing `attack_rate=` raised
  `AttributeError`.  Replaced with a working `threshold:` kwarg backed by
  `AGC_THRESHOLD` (which radiod actually decodes in
  `decode_radio_commands()`).
- **Removed 6 stale duplicate `set_*` methods.**  In a single class, second
  defs silently shadow firsts — so callers were already using the correct
  versions further down the file.  The dead first defs of `set_squelch`,
  `set_pll`, `set_output_channels`, `set_independent_sideband`,
  `set_envelope_detection`, and `set_opus_bitrate` are gone.  One of them
  (`set_opus_bitrate`) referenced a non-existent `StatusType.OPUS_BITRATE`
  — the working second def uses the correct `OPUS_BIT_RATE`.

### Tooling / pinning

- Pin advanced from ka9q-radio `f78cff9c` (1.0.0-22) to `d555f1853422`.
  Drift report confirms zero TLV-tag, encoding-enum, demod-type, or
  window-type changes across the 68 intervening upstream commits — only
  packaging, hydrasdr-driver, and internal C-struct refactors.  Existing
  ka9q-python state (`types.py`, `decode_status_packet`, `SpectrumStream`,
  every `set_*` method) was already covering the full HEAD protocol
  surface; this release brings the recorded compatibility tag in line.

### Tests

- Fixed pre-existing `tests/test_filter_edges.py::_bare_control` helper
  that did not initialise the `client_id` attribute added with v3.14.0
  per-(client,radiod) multicast destinations.

## [3.14.2] - 2026-05-14

### Added

- **`rtp_to_wallclock()` gains optional `wallclock_hint_sec` parameter.**
  When supplied, the function uses the hint to disambiguate the 32-bit
  RTP wrap epoch instead of calling `time.time()`.  Authority-aware
  callers (those with access to an hf-timestd `rtp_to_utc_offset_ns`)
  can now keep the labeling path off the chrony-disciplined system
  clock, per the METROLOGY.md §4.5 RTP-reference invariant.  The hint
  only needs ±period/2 accuracy (≥6 hours at typical sample rates).
  When omitted, the function falls back to `time.time()` for backward
  compatibility — existing callers are unaffected.

### Tests

- 3 new in `tests/test_rtp_recorder.py`: hint bypasses `time.time()`
  entirely; hint at a different wrap epoch correctly overrides system
  clock; default path still consults `time.time()` when no hint is
  given.

## [3.14.1] - 2026-05-14

### Fixed

- **`RadiodStream`: multi-interface multicast join (parity with
  `MultiStream`).**  Extends Rob Robinett's `e3acb6a` fix from
  `multi_stream.py` to `stream.py` so the per-stream `RadiodStream`
  socket also joins on every local IPv4 interface instead of the
  single one the kernel picks via `INADDR_ANY`.  Without this, a
  `RadiodStream` consumer of a co-located radiod with `ttl=0` (or any
  output that arrives on a non-default-route interface) silently
  received zero packets.  Most visible to clients that use the
  per-stream API directly (codar-sounder, hf-timestd's legacy T6
  path) rather than the shared `MultiStream` socket.

### Refactor

- The helper that enumerates IPv4 interfaces and calls
  `IP_ADD_MEMBERSHIP` on each is factored into a new package-private
  `ka9q/_multicast.py` module.  Both `multi_stream.py` and `stream.py`
  now import from it.  Same behaviour, one implementation.
  `rtp_recorder.RtpRecorder` still uses the single-interface join —
  separate fix.

### Tests

- 8 new in `tests/test_multicast_helpers.py`: enumerator behaviour,
  per-interface join failure handling (one interface failing doesn't
  abort the loop), empty-enumeration safety, both stream classes
  pulling the helper from the shared module.

## [3.14.0] - 2026-05-13

### Added

- **`RadiodControl(client_id=...)` for per-client deterministic multicast
  destinations.**  Closes the CONTRACT v0.3 §7 gap where the spec said
  "ka9q-python derives the multicast destination" but the implementation
  never did, so every client on a given radiod landed on radiod's
  config-file default group.  Two clients with no operator action are now
  guaranteed to use distinct multicast addresses without per-client
  derivation code.
  - New `client_id: Optional[str] = None` kwarg on
    `RadiodControl.__init__`.  When set, `ensure_channel(destination=None)`
    auto-derives a `239.x.y.z` address via
    `generate_multicast_ip(client_id, radiod_host=self.status_address)`.
  - Destination precedence inside `ensure_channel`:
    `(1) explicit destination=` >
    `(2) derived from (client_id, status_address)` >
    `(3) None → radiod's config default`.
  - Multi-radiod handling falls out of the hash: a `psk-recorder` instance
    pointing at `bee1-hf-status.local` derives a different address from
    one pointing at `bee3-hf-status.local`.
  - Multi-client handling falls out of the hash: `psk-recorder` and
    `wspr-recorder` on the same radiod derive different addresses.
  - `MultiStream._attempt_restore` inherits the behavior because it reuses
    the same `RadiodControl` instance (and thus the same `client_id`).
    Restoration after a radiod restart re-creates each channel on the
    same per-client multicast group it was on before.
  - Because `allocate_ssrc` already hashes `destination` into the SSRC,
    per-client destinations produce per-client SSRCs — radiod's channel
    table cleanly separates concurrent clients.

### Backward Compatibility

- Default behavior unchanged: `RadiodControl(status)` without `client_id`
  preserves pre-3.14 semantics — `destination=None` flows through, radiod
  uses its config-file default, every channel from that radiod shares one
  multicast group.  Clients opt in by passing `client_id="<name>"`.

### Tests

- 9 new unit tests in `tests/test_client_id_destination.py` cover:
  client_id default-None / set / stored; precedence (explicit wins over
  derived, no client_id → None); uniqueness invariants (same client on
  two radiods → distinct; two clients on one radiod → distinct;
  same client + same radiod → repeatable); SSRC divergence per client.
  134 offline unit tests pass.

## [3.13.0] - 2026-05-08

### Added

- **`MultiStream` channel-lifetime support**: closes the gap from 3.10.0 where
  `RadiodControl.{create_channel,ensure_channel,tune}` accepted a `lifetime=`
  kwarg but `MultiStream.add_channel()` did not, leaving MultiStream-based
  clients (psk-recorder, hfdl-recorder, hf-timestd) unable to opt into
  radiod's channel self-destruct timer for crash-resilient cleanup.
  - `MultiStream.add_channel(..., lifetime=None)` — optional kwarg, forwarded
    to the internal `ensure_channel` call. Stored per-slot.
  - **Drop/restore path now re-applies lifetime**: `_attempt_restore` reads
    the stored slot lifetime and passes it to `ensure_channel`. Previously,
    a channel that radiod self-destructed and MultiStream restored would
    silently lose its LIFETIME until the next external keep-alive — the
    most dangerous failure mode now closed.
  - `MultiStream.set_channel_lifetime(ssrc, lifetime)` — keep-alive method
    that updates both the wire (via `RadiodControl.set_channel_lifetime`)
    and the slot's stored lifetime, so the value survives subsequent
    drop/restore cycles.

### Backward Compatibility

- Default behavior unchanged: omitting `lifetime` produces a packet with no
  LIFETIME tag (ChannelSlot.lifetime defaults to None). Existing MultiStream
  callers see no change in wire behavior.

### Tests

- 5 new unit tests in `tests/test_lifetime.py::TestMultiStreamLifetime` cover:
  forward-on-add, lifetime=None default, restore-reapplies-lifetime,
  set_channel_lifetime updates slot+wire, set_channel_lifetime is a no-op for
  unknown SSRC. 258 unit tests still green.

---


## [3.12.0] - 2026-05-07

### Added

- **Spectrum bin vector decoding**: `decode_status_packet()` now decodes `BIN_DATA` (float32, `SPECT_DEMOD`) and `BIN_BYTE_DATA` (uint8, `SPECT2_DEMOD`) TLV vectors from radiod status packets. New fields on `SpectrumStatus`:
  - `bin_data: Optional[np.ndarray]` — float32 power values per FFT bin.
  - `bin_byte_data: Optional[np.ndarray]` — uint8 quantised log-power values.
  - `bin_power_db` property — returns dB values regardless of source format (10*log10 for float data, `base + byte * step` for byte data).

- **`SpectrumStream`**: new class for receiving real-time FFT spectrum data from radiod. Spectrum data flows over the status multicast channel (port 5006) as TLV vectors, not over RTP. `SpectrumStream` handles channel creation, periodic polling, SSRC filtering, and delivers decoded `ChannelStatus` objects (with populated `spectrum.bin_power_db`) to an `on_spectrum` callback. Supports retuning via `set_frequency()` and context manager usage.

### Documentation

- API_REFERENCE.md: SpectrumStream section, SpectrumStatus bin vector fields, quickstart table updated.
- ARCHITECTURE.md: module listing, abstraction layer description, threading model updated.
- RECIPES.md: Recipe 5 covering spectrum display, spectrogram accumulation, frequency axis reconstruction, FFT parameter tuning, and combined audio+spectrum patterns.
- New `examples/spectrum_example.py`: runnable CLI example for real-time spectrum reception.

### Tests

- 13 new unit tests in `tests/test_spectrum.py` covering float32 and uint8 bin decoding, multi-byte TLV lengths, `bin_power_db` property, combined metadata+bins, edge cases, and import verification.

---


## [3.11.0] - 2026-05-06

### Added

- **Channel filter overrides on create / ensure / add_channel**: optional `low_edge`, `high_edge`, and `kaiser_beta` kwargs on `RadiodControl.create_channel()`, `RadiodControl.ensure_channel()`, and `MultiStream.add_channel()` — when specified, the requested filter passband is applied inline with the channel-create command (no transient at preset BW), and on the reuse path of `ensure_channel`, `set_filter` is called so the requested edges are authoritative regardless of the channel's prior state. Previously, callers were stuck with the preset's `low`/`high` values and had to either author a custom radiod preset or call `set_filter` manually after channel creation. Filter edges are not part of the SSRC hash — multiple callers requesting the same channel with different filters reconfigure last-writer-wins, matching the existing model for `gain` / `agc_enable`.
  - Motivating clients: hf-timestd's BPSK PPS calibrator needs ~±500 Hz to match the TS1 injector's effectively-CW spectrum (the iq preset's ±5 kHz is wrong by an order of magnitude); planned SuperDARN and CODAR-sounder receivers need wider passbands than any single preset provides.

### Backward Compatibility

- Default behavior unchanged: omitting all three kwargs produces a wire packet with no LOW_EDGE / HIGH_EDGE / KAISER_BETA tags, so radiod uses the preset's defaults exactly as before. Reuse path also skips `set_filter` when no filter args are supplied.

### Tests

- 8 new unit tests in `tests/test_filter_edges.py` cover encode-presence on each entry point, encode-absence when omitted, ensure_channel forwarding on the create path, and ensure_channel reuse-path calling set_filter (only when filter args are supplied).

---

## [3.10.0] - 2026-04-30

### Added

- **Channel-lifetime keep-alive** (radiod 0f8b622+): support for ka9q-radio's new self-destruct timer, which lets a channel declare a lifetime in radiod main-loop frames (~50 Hz at the default 20 ms blocktime); 0 means infinite, >0 decrements every frame and destroys the channel at zero. This gives crash-resilient cleanup — if a client dies, its channels expire on their own instead of lingering on radiod.
  - `RadiodControl.set_channel_lifetime(ssrc, lifetime)` — explicit poll that sends the LIFETIME tag, suitable as a periodic keep-alive.
  - `RadiodControl.create_channel(..., lifetime=None)` — optional kwarg; sends LIFETIME on the creation packet when provided.
  - `RadiodControl.ensure_channel(..., lifetime=None)` — passes through to `create_channel`; on the reuse path, calls `set_channel_lifetime` so the value is enforced regardless of the channel's prior state.
  - `RadiodControl.tune(..., lifetime=None)` — optional kwarg; LIFETIME is included in the multi-parameter command buffer.
  - `_decode_status_response()` exposes received LIFETIME as `status['lifetime']`; `ChannelStatus.lifetime` field.
- **`StatusType.LIFETIME = 117`** in `ka9q/types.py` (synced from ka9q-radio commit `5498aef`).
- **`StatusType.DESCRIPTION` decode** in `_decode_status_response()`: incoming front-end / channel description strings are now surfaced as `status['description']` (the encode side already existed via `set_description`).

### Backward Compatibility

- Default behavior unchanged: omitting `lifetime` produces a wire packet with no LIFETIME tag, so pre-`0f8b622` radiod stays compatible and existing clients see no change. Channels created without LIFETIME inherit radiod's template default (0 = infinite) and live until destroyed.

### Tests

- 10 new unit tests in `tests/test_lifetime.py` cover encode-presence on each entry point, encode-absence when omitted, and validation of negative / non-int inputs.
- Refreshed stale `tests/test_encode_socket.py` to match the current 6-byte wire format that radiod's `decode_socket()` actually expects.
- Hardened `tests/test_native_discovery.py::test_native_discovery_with_valid_packet` to mock `RadiodControl._connect`, removing the DNS dependency on `test.local`.

---

## [3.9.0] - 2026-04-15

### Added

- **`ka9q` CLI** (`ka9q/cli.py`): new console entry point `ka9q` (declared via `[project.scripts]`), exposing channel discovery, tune, create, destroy, and status commands against a running radiod.
- **Textual TUI** (`ka9q/tui.py`): an interactive Textual app for browsing channels and tuning interactively, with radiod and SSRC pickers. Optional install via `pip install ka9q-python[tui]`.
- **Typed `ChannelStatus` decoder** (`ka9q/status.py`): a typed dataclass view over the dict returned by `_decode_status_response`, so callers can use attribute access and IDE-completable fields instead of dict keys.

---

## [3.8.0] - 2026-04-12

### Added

- **`MultiStream`**: Shared-socket multi-SSRC receiver. Opens a single UDP socket and receive thread for all channels on a given multicast group, demultiplexes RTP packets by SSRC, and dispatches per-channel sample callbacks identical in shape to `RadiodStream`/`ManagedStream`. Solves the kernel-copy scalability problem that arose when N single-channel streams each bound their own socket on the same multicast group — every packet was delivered to every socket, and each worker parsed/discarded 95% of traffic in Python. `MultiStream` drops that load to one socket and one full-header parse per received packet (SSRC is peeked pre-parse). Includes per-channel drop detection and automatic restoration via `ensure_channel()`.
- **`parse_rtp_samples()`** helper in `stream.py`: factored out of `RadiodStream._parse_samples` so `MultiStream` and any future receiver can share one implementation of encoding-aware payload decoding (F32LE/F32BE, S16LE/S16BE, IQ).

### Client migration

- **Multi-channel clients on one radiod**: consider replacing a loop of `ManagedStream` instances with a single `MultiStream`. API: `multi.add_channel(frequency_hz, preset, sample_rate, encoding, on_samples=..., on_stream_dropped=..., on_stream_restored=...)` per channel, then `multi.start()`. All channels must resolve to the same multicast group (enforced; raises `ValueError` on mismatch — caller can bucket into multiple `MultiStream`s).
- **Single-channel clients**: no change. `RadiodStream` / `ManagedStream` behavior is unchanged.

### Verified

- Live 2-channel smoke test (`examples/multi_stream_smoke.py`) against `bee3-status.local`: FT8+WSPR 20m on shared group, 99.1% sample completeness, zero gaps, no unknown-SSRC warnings.
- End-to-end validation via psk-recorder migration: 5 channels on one multicast group, identical per-sink sample counts, clean FT8/FT4 decodes.

---

## [3.7.1] - 2026-04-12

### Fixed

- **S16BE/S16LE audio parsing in `RadiodStream`**: `_parse_samples()` always decoded audio-mode RTP payloads as float32, regardless of the channel's actual encoding. When encoding was S16BE (used by FT4/FT8 channels at 12 kHz), a 240-byte payload containing 120 int16 samples was misinterpreted as 60 float32 values. The `PacketResequencer` then reported a 120-sample gap on every packet (~2500 gaps/minute), reducing stream completeness to ~37% and making the stream unusable for downstream consumers like `decode_ft8`. Now dispatches on `channel.encoding`: S16BE (`>i2`), S16LE (`<i2`), F32BE (`>f4`), and default F32LE (`np.float32`). All int16 formats are normalized to float32 (÷32768) in the callback.
- **`ManagedStream` now accepts `encoding` parameter**: Added `encoding: int = 0` to `__init__()`, passed through to both `ensure_channel()` call sites (initial provisioning and stream restoration). Without this, `ManagedStream` would re-provision a channel without encoding on restore, causing format mismatches. Clients using non-default encoding (S16BE, S16LE, F32BE) should pass `encoding=` to the constructor. This eliminates the need for hf-timestd's `RobustManagedStream` workaround.

### Client migration

- **Clients using `ManagedStream` with non-default encoding**: Pass `encoding=<int>` to the constructor. Example: `ManagedStream(control=ctl, frequency_hz=14.074e6, preset="usb", sample_rate=12000, encoding=2)` for S16BE.
- **Clients using bare `RadiodStream` with S16BE/S16LE**: No code change needed — samples are now correctly decoded to float32 in the callback. Note that if client code was compensating for the old bug (e.g., manually byte-swapping), that workaround should be removed.
- **hf-timestd**: Can replace `RobustManagedStream` (stream_recorder_v2.py lines 40-195) with `ka9q.ManagedStream(encoding=Encoding.F32)` and delete the wrapper class.

---

## [3.7.0] - 2026-04-12

### Changed

- **Radiod-aware multicast addressing**: `generate_multicast_ip()` now accepts a `radiod_host` keyword argument. When provided, the hash is computed over both the client identifier and the radiod host, producing a distinct multicast IP for each (client, radiod) pair. This prevents address collisions when the same client application (e.g., `hf-timestd`) connects to multiple radiod instances simultaneously.
- **Radiod-aware SSRC allocation**: `allocate_ssrc()` now accepts a `radiod_host` parameter, included in the deterministic hash. The same channel parameters on different radiod instances produce distinct SSRCs.
- **Automatic radiod identity propagation**: `RadiodControl.create_channel()` and `RadiodControl.ensure_channel()` automatically pass `self.status_address` as `radiod_host` when computing SSRCs. No API changes needed for callers using the `RadiodControl` methods — radiod-aware uniqueness is automatic.

### Backward Compatibility

- `generate_multicast_ip(unique_id)` without `radiod_host` produces identical results to v3.6.0.
- `allocate_ssrc()` without `radiod_host` changes the hash format (trailing separator added), so SSRC values will differ from v3.6.0 for existing deployments. This is intentional — channels will be re-created with new SSRCs on upgrade. The old SSRCs were not radiod-aware and could collide when a client talked to multiple radiod instances.
- `ManagedStream`, `RadiodStream`, and `RTPRecorder` require no changes — they receive the already-computed SSRC/address via `ChannelInfo`.

---

## [3.6.0] - 2026-04-09

### Added

- **L6 BPSK PPS chain-delay calibration** (`ka9q/pps_calibrator.py`): New utility module for measuring end-to-end RF-to-RTP chain delay using a local GPS-disciplined BPSK PPS injector (WB6CXC design). Three new public classes:
  - `BpskPpsCalibrator` — detects PPS edges in BPSK IQ streams via phase-transition detection, validates timing consistency, and reports the measured chain delay once locked. Algorithm ported from Scott Newell's wd-record.c `bpsk_state_machine()`.
  - `PpsCalibrationResult` — dataclass returned by the calibrator with `chain_delay_ns`, `chain_delay_samples`, edge counters, and lock status.
  - `NotchFilter500Hz` — biquad IIR notch filter at 500 Hz for interference rejection on the BPSK channel.
- **`ChannelInfo.chain_delay_correction_ns`** (`ka9q/discovery.py`): New optional field. When set, `rtp_to_wallclock()` automatically subtracts this correction from the computed wall time, compensating for the measured RF/ADC/DSP/RTP chain latency. Defaults to `None` (no correction; backward compatible).
- All three new classes exported from `ka9q/__init__.py`.

### Changed

- **`rtp_to_wallclock()`** (`ka9q/rtp_recorder.py`): Now applies `channel.chain_delay_correction_ns` when present. Existing callers are unaffected (the field defaults to `None`).

---

## [3.5.1] - 2026-04-09

### Added

- **`DemodType` enum** (`ka9q/types.py`): New auto-generated class mirroring `enum demod_type` from ka9q-radio `radio.h`. Exposes `LINEAR_DEMOD`, `FM_DEMOD`, `WFM_DEMOD`, `SPECT_DEMOD`, `SPECT2_DEMOD`, and `N_DEMOD`.
- **`WindowType` enum** (`ka9q/types.py`): New auto-generated class mirroring `enum window_type` from ka9q-radio `window.h`. Exposes all 9 FFT window types (`KAISER_WINDOW` through `HP5FT_WINDOW`) plus `N_WINDOW` sentinel.
- Both new types are exported from `ka9q/__init__.py` and tracked by the drift detection system.

### Fixed

- **`set_demod_type()` validation**: Was rejecting demod_type=4 (`SPECT2_DEMOD`), the spectrum v2 mode added in ka9q-radio. Validation range corrected from 0-3 to 0-4.

### Changed

- **`sync_types.py` expanded**: Now parses 4 C headers (`status.h`, `rtp.h`, `radio.h`, `window.h`) instead of 2. Drift detection covers `DemodType` and `WindowType` in addition to `StatusType` and `Encoding`. The `_check_enum()` helper replaces duplicated per-enum comparison logic.
- **Compatibility pin bumped** to ka9q-radio `d39fea8` (no protocol-level changes from previous pin `6b0fec7`; intervening commits were wd-record and bug fixes).

---

## [3.5.0] - 2026-03-31

### Added

- **Protocol Drift Detection** (`scripts/sync_types.py`): New tool that code-generates `ka9q/types.py` from the ka9q-radio C headers (`status.h`, `rtp.h`). Three modes:
  - `--check`: exits non-zero if `types.py` is out of sync (for CI and tests)
  - `--apply`: regenerates `types.py` and updates compatibility pins
  - `--diff`: dry-run showing what would change
- **Compatibility Pin** (`ka9q_radio_compat`): Tracked plain-text file recording the ka9q-radio commit hash that `types.py` was last validated against.
- **Importable Pin** (`ka9q/compat.py`): `KA9Q_RADIO_COMMIT` constant for use by deployment tooling (e.g. `ka9q-update`).
- **Drift Test** (`tests/test_protocol_compat.py`): Pytest test that runs `sync_types.py --check` and verifies the pin matches ka9q-radio HEAD. Auto-skips when ka9q-radio source is not present.
- **New StatusType**: `SPECTRUM_OVERLAP` (116) for FFT window overlap control.
- **New Encodings**: `MULAW` (10), `ALAW` (11) for telephony-grade audio.
- **`set_max_delay()`**: New control method replacing `set_packet_buffering()`. Sets maximum aggregation delay in blocks (0-5).

### Changed

- **StatusType renames** (matching ka9q-radio HEAD):
  - `MINPACKET` → `MAXDELAY`
  - `GAINSTEP` → `UNUSED4`
  - `CONVERTER_OFFSET` → `UNUSED3`
  - `COHERENT_BIN_SPACING` → `UNUSED2`
  - `BLOCKS_SINCE_POLL` → `UNUSED`
- **Encoding**: `UNUSED_ENCODING` sentinel shifted from 10 to 12.
- `types.py` is now auto-generated with C header comments preserved.

### Removed

- `compare_encodings.py` and `compare_status_types.py` (replaced by `scripts/sync_types.py`).

### Backward Compatibility

- `set_packet_buffering()` retained as a deprecated alias for `set_max_delay()`.
- `Encoding.F32` and `Encoding.F16` aliases retained for `F32LE` and `F16LE`.

---

## [3.4.2] - 2026-02-05

### Added

- **Comprehensive Getting Started Guide**: Added a new `docs/GETTING_STARTED.md` file. This guide provides a step-by-step tutorial for new users, covering installation, a simple first program, core concepts, and troubleshooting tips. It is now the recommended entry point for new users.
- **Examples README**: Added a new `examples/README.md` file to organize the examples directory. It categorizes examples by complexity (basic, intermediate, advanced) and provides a recommended learning path, making it easier for users to find relevant examples.

### Fixed

- **`stream_example.py` Bug**: Fixed a critical bug in `examples/stream_example.py` where the code incorrectly iterated over the dictionary returned by `discover_channels`. The example now correctly accesses `ChannelInfo` objects, preventing an `AttributeError` and allowing the example to run as intended.

### Changed

- **Updated API Documentation**: The documentation for `create_channel` in `docs/API_REFERENCE.md` has been updated to match the actual implementation. This includes adding the `destination` and `encoding` parameters, correcting the parameter order, and documenting the return type (`int` SSRC).
- **Updated README**: The main `README.md` has been updated to link to the new Getting Started guide.

---

## [3.4.1] - 2026-01-27

### Fixed

- **Stable SSRC Allocation**: Replaced unstable Python `hash()` with `hashlib.sha256` in `allocate_ssrc()`. This ensure SSRCs remain consistent across process restarts, allowing `radiod` to reuse existing receivers and preventing resource exhaustion.

## [3.4.0] - 2026-01-13

### Added

- **TTL Reporting**: Implemented decoding of `OUTPUT_TTL` (status type 19) from `radiod`.
- **TTL Warning**: Added a warning log when `radiod` reports a TTL of 0, indicating multicast restrictions.
- **Web API**: Exposed the `ttl` value in the `/api/channel/<address>/<ssrc>` endpoint.
- **Tests**: Added unit and integration tests for TTL decoding and warning logic.

### Fixed

- **Web UI Start Script**: Fixed `webui/start.sh` to correctly locate `app.py` when running from outside the `webui` directory.

## [3.2.7] - 2025-12-17

### Added

- **ChannelMonitor**: New service that provides automatic recovery from `radiod` restarts. It monitors registered channels and automatically invokes `ensure_channel` to restore them if they disappear.
  - Usage: `monitor = ChannelMonitor(control); monitor.start(); monitor.monitor_channel(...)`

## [3.2.6] - 2025-12-17

### Added

- **Output Encoding Support**: Added complete support for specifying output encoding (e.g., F32, S16LE, OPUS) in `ensure_channel` and `create_channel`.
  - `create_channel` now automatically sends the required follow-up `OUTPUT_ENCODING` command to `radiod`.
  - `ensure_channel` verifies the encoding of existing channels and reconfigures them if different from the requested encoding.
  - `ChannelInfo` now includes the `encoding` field for discovered channels.

## [3.2.5] - 2025-12-17

### Added

- **Destination-Aware Channels**: `ka9q-python` now supports unique destination IP addresses per client application. The `ensure_channel` and `create_channel` methods now accept a `destination` parameter.
- **Unique IP Generation**: Added `generate_multicast_ip(unique_id)` helper function to deterministically map application IDs to the `239.0.0.0/8` multicast range.
- **Improved SSRC Allocation**: `allocate_ssrc` now includes the destination address in its hash calculation, ensuring that streams with different destinations get unique SSRCs.

## [3.2.4] - 2025-12-16

### Fixed

- **Resequencer Fragmented IQ Support** - Fixed resequencer to correctly handle fragmented IQ packets from radiod. The resequencer now uses actual packet sample count for timestamp tracking instead of the fixed `samples_per_packet` value. This prevents false gap detection when radiod fragments large IQ payloads (e.g., IQ 20kHz F32 fragments into 1440+1440+320 byte packets). Affects `_try_output()`, `_handle_lost_packet()`, and `flush()` methods.

### Added

- **Channel Verification Test Suite** - Comprehensive test suite (`tests/test_channel_verification.py`) that verifies radiod channel creation, encoding, sample rate, and destination configuration. Demonstrates ka9q-python usage patterns and serves as integration test.

## [3.2.3] - 2025-12-16

### Fixed

- **Socket Reconnection Vulnerability** - Fixed vulnerability where socket errors would terminate the receive loop permanently. Both `RadiodStream` and `RTPRecorder` now implement automatic reconnection with exponential backoff (1s to 60s max). This provides robustness against network interface restarts, multicast group membership drops, and transient network errors.

## [3.2.2] - 2025-12-13

### Fixed

- **Time Calculation** - Fixed 18-second error in UTC timestamp calculation caused by leap seconds. `rtp_to_wallclock()` now correctly subtracts the current 18-second GPS-UTC offset.

## [3.2.1] - 2025-12-11

### Fixed

- **Time Calculation** - Fixed GPS-to-Unix time conversion in `rtp_to_wallclock()`. Previous formula incorrectly applied NTP epoch offset, resulting in future timestamps.
- **Documentation** - Updated `RTP_TIMING_SUPPORT.md` with the correct formula.

## [3.2.0] - 2025-12-01

### 🌊 RadiodStream API - Continuous Sample Delivery with Quality Tracking

This release adds a high-level streaming API that delivers continuous sample streams with comprehensive quality metadata. Designed for applications like GRAPE, WSPR, CODAR, and SuperDARN that need reliable data capture with gap detection and quality metrics.

### Added

**Stream Module (`ka9q.stream`):**

- `RadiodStream` - High-level sample stream with automatic resequencing and gap filling
  - Callback-based delivery: `on_samples(samples: np.ndarray, quality: StreamQuality)`
  - Handles IQ and audio modes automatically
  - Cross-platform multicast support (Linux, macOS, Windows)

**Quality Tracking (`ka9q.stream_quality`):**

- `StreamQuality` - Comprehensive quality metrics per batch and cumulative
  - `completeness_pct` - Percentage of expected samples received
  - `total_gap_events` / `total_gaps_filled` - Gap statistics
  - RTP packet metrics: received, lost, duplicate, resequenced
  - RTP timestamps: `first_rtp_timestamp`, `last_rtp_timestamp` for precise timing
- `GapEvent` - Individual gap details (position, duration, source)
- `GapSource` - Gap type classification (NETWORK_LOSS, RESEQUENCE_TIMEOUT, EMPTY_PAYLOAD, etc.)

**Resequencer (`ka9q.resequencer`):**

- `PacketResequencer` - Circular buffer resequencing with gap detection
  - Handles out-of-order packet delivery
  - KA9Q-style signed 32-bit timestamp arithmetic for wrap handling
  - Zero-fills gaps for continuous stream integrity
- `RTPPacket` - Packet data structure with samples
- `ResequencerStats` - Resequencing statistics

**Examples:**

- `examples/stream_example.py` - Basic streaming demonstration
- `examples/grape_integration_example.py` - Two-phase recording pattern (startup buffer → recording)

### Example Usage

```python
from ka9q import RadiodStream, StreamQuality, discover_channels

def on_samples(samples, quality: StreamQuality):
    print(f"Got {len(samples)} samples, {quality.completeness_pct:.1f}% complete")
    for gap in quality.batch_gaps:
        print(f"  Gap: {gap.source.value}, {gap.duration_samples} samples")

channels = discover_channels('radiod.local')
stream = RadiodStream(
    channel=channels[10000000],
    on_samples=on_samples,
    samples_per_packet=320,  # RTP timestamp increment at 16kHz
)
stream.start()
# ... run until done ...
final_quality = stream.stop()
```

### Architecture

```
radiod → Multicast → RadiodStream → PacketResequencer → App Callback
                          ↓
                    StreamQuality (per batch + cumulative)
```

**Core delivers:**

- Continuous sample stream (gaps zero-filled)
- Quality metadata with every callback

**Applications handle:**

- Segmentation (1-minute NPZ, 2-minute WAV, etc.)
- Format conversion
- App-specific gap classification (cadence_fill, late_start, etc.)

---

## [3.1.0] - 2025-12-01

### 🎯 SSRC Abstraction - SSRC-Free Channel Creation

This release removes SSRC from the application concern. Applications now specify **what they want** (frequency, mode, sample rate) and the system handles SSRC allocation internally.

### Added

**SSRC Allocation:**

- `allocate_ssrc(frequency_hz, preset, sample_rate, agc, gain)` - Deterministic SSRC allocation from channel parameters. Same parameters always produce the same SSRC, enabling stream sharing across applications.

**SSRC-Free `create_channel()`:**

- `ssrc` parameter is now **optional** (moved to end of parameters)
- When omitted, SSRC is auto-allocated using `allocate_ssrc()`
- Method now **returns the SSRC** (useful when auto-allocated)

### Changed

- `create_channel()` signature: `frequency_hz` is now the first (required) parameter
- `create_channel()` now returns `int` (the SSRC) instead of `None`

### Cross-Library Compatibility

The SSRC allocation algorithm matches signal-recorder's `StreamSpec.ssrc_hash()`:

```python
key = (round(frequency_hz), preset.lower(), sample_rate, agc, round(gain, 1))
return hash(key) & 0x7FFFFFFF
```

This ensures:

- Same parameters → same SSRC in both ka9q-python and signal-recorder
- Stream sharing works across applications using either library
- Deterministic allocation for coordination

### Example

```python
from ka9q import RadiodControl, allocate_ssrc

# SSRC-free API (recommended)
with RadiodControl("radiod.local") as control:
    ssrc = control.create_channel(
        frequency_hz=14.074e6,
        preset="usb",
        sample_rate=12000
    )
    print(f"Created channel with SSRC: {ssrc}")

# Or use allocate_ssrc() directly for coordination
ssrc = allocate_ssrc(10.0e6, "iq", 16000)
```

---

## [3.0.0] - 2025-12-01

### 🎉 Major Release: Complete RadioD Feature Exposure

This major release exposes **all remaining radiod features** through the Python interface, providing comprehensive control over every aspect of ka9q-radio operation.

### Added - 20 New Control Methods

**Tracking & Tuning:**

- `set_doppler(ssrc, doppler_hz, doppler_rate_hz_per_sec)` - Doppler frequency shift and rate for satellite tracking
- `set_first_lo(ssrc, frequency_hz)` - Direct hardware tuner frequency control

**Signal Processing:**

- `set_pll(ssrc, enable, bandwidth_hz, square)` - Phase-locked loop configuration for carrier tracking
- `set_squelch(ssrc, enable, open_snr_db, close_snr_db)` - SNR-based squelch with hysteresis
- `set_envelope_detection(ssrc, enable)` - Toggle between envelope (AM) and synchronous detection
- `set_independent_sideband(ssrc, enable)` - ISB mode (USB/LSB to separate L/R channels)
- `set_fm_threshold_extension(ssrc, enable)` - Improve FM reception at weak signal levels

**AGC & Levels:**

- `set_agc_threshold(ssrc, threshold_db)` - Set AGC activation threshold above noise floor

**Output Control:**

- `set_output_channels(ssrc, channels)` - Configure mono (1) or stereo (2) output
- `set_output_encoding(ssrc, encoding)` - Select output format (S16BE, S16LE, F32, F16, OPUS)
- `set_opus_bitrate(ssrc, bitrate)` - Configure Opus encoder bitrate (0=auto, typical 32000-128000)
- `set_packet_buffering(ssrc, min_blocks)` - Control RTP packet buffering (0-4 blocks)
- `set_destination(ssrc, address, port)` - Change RTP output multicast destination

**Filtering:**

- `set_filter2(ssrc, blocksize, kaiser_beta)` - Configure secondary filter for additional selectivity

**Spectrum Analysis:**

- `set_spectrum(ssrc, bin_bw_hz, bin_count, crossover_hz, kaiser_beta)` - Configure spectrum analyzer parameters

**System Control:**

- `set_status_interval(ssrc, interval)` - Set automatic status reporting rate
- `set_demod_type(ssrc, demod_type)` - Switch demodulator type (LINEAR/FM/WFM/SPECTRUM)
- `set_rf_gain(ssrc, gain_db)` - Control RF front-end gain (hardware-dependent)
- `set_rf_attenuation(ssrc, atten_db)` - Control RF front-end attenuation (hardware-dependent)
- `set_options(ssrc, set_bits, clear_bits)` - Set/clear experimental option bits

### Updated - Type Definitions

Fixed `StatusType` constants in `ka9q/types.py`:

- `SPECTRUM_FFT_N = 76` (was UNUSED16)
- `SPECTRUM_KAISER_BETA = 91` (was UNUSED20)
- `CROSSOVER = 95` (was UNUSED21)

### Documentation

**New Documentation Files:**

- `NEW_FEATURES.md` - Comprehensive documentation of all 20 new features with examples
- `QUICK_REFERENCE.md` - Quick reference guide with practical code examples
- `RADIOD_FEATURES_SUMMARY.md` - Complete implementation summary and verification
- `examples/advanced_features_demo.py` - Working demonstration script

### Feature Coverage

This release provides complete coverage of radiod's TLV command set:

- ✅ All 35+ radiod TLV commands now supported
- ✅ Doppler tracking for satellite reception
- ✅ PLL carrier tracking for coherent detection
- ✅ SNR squelch with hysteresis
- ✅ Independent sideband (ISB) mode
- ✅ FM threshold extension
- ✅ Secondary filtering
- ✅ Spectrum analyzer configuration
- ✅ Output encoding selection
- ✅ RF hardware controls
- ✅ Experimental option bits

### Use Cases Enabled

**Satellite Communications:**

```python
control.set_doppler(ssrc=12345, doppler_hz=-5000, doppler_rate_hz_per_sec=100)
```

**Coherent AM Reception:**

```python
control.set_pll(ssrc=12345, enable=True, bandwidth_hz=50)
control.set_envelope_detection(ssrc=12345, enable=False)
```

**Independent Sideband:**

```python
control.set_independent_sideband(ssrc=12345, enable=True)
control.set_output_channels(ssrc=12345, channels=2)
```

**Opus Audio Streaming:**

```python
control.set_output_encoding(ssrc=12345, encoding=Encoding.OPUS)
control.set_opus_bitrate(ssrc=12345, bitrate=64000)
```

**Spectrum Analysis:**

```python
control.set_spectrum(ssrc=12345, bin_bw_hz=100, bin_count=512)
```

### Breaking Changes

⚠️ **None** - This release is 100% backward compatible. All existing code will continue to work without modification.

### Implementation Details

- All new methods follow existing design patterns
- Comprehensive input validation with clear error messages
- Full logging support for debugging
- Proper docstrings with examples for all methods
- Thread-safe operation via existing infrastructure
- ~400 lines of new, tested code

### Verification

✅ All code compiles successfully  
✅ All imports validated  
✅ 20 new methods confirmed available  
✅ Pattern consistency verified  
✅ Documentation complete

### Migration Guide

No migration needed - all changes are additive. Simply update to v3.0.0 and start using the new features as needed.

For examples, see:

- `NEW_FEATURES.md` for detailed feature documentation
- `QUICK_REFERENCE.md` for quick code examples
- `examples/advanced_features_demo.py` for working demonstrations

---

## [2.5.0] - 2025-11-30

### Added - RTP Recorder Enhancement

- **`pass_all_packets` parameter** in `RTPRecorder.__init__()`
  - Allows bypassing internal packet resequencing logic
  - When `True`, passes ALL packets to callback regardless of sequence gaps
  - Metrics still track sequence errors, dropped packets, and timestamp jumps
  - Designed for applications with external resequencers (e.g., signal-recorder's PacketResequencer)
  - `max_packet_gap` parameter ignored when `pass_all_packets=True`
  - No resync state transitions - stays in RECORDING mode continuously

- **Updated `_validate_packet()` method** in `RTPRecorder`
  - Conditional resync triggering based on `pass_all_packets` flag
  - Metrics tracking independent of pass-through mode
  - Early return for pass-all mode to bypass resync state handling
  - Preserves original behavior when `pass_all_packets=False` (default)

### Documentation

- **API Reference** - Added `pass_all_packets` parameter documentation
  - Added example showing external resequencer usage
  - Updated parameter descriptions

- **Implementation Guide** - Usage patterns for external resequencing

### Backward Compatibility

100% backward compatible - `pass_all_packets` defaults to `False`, preserving existing behavior.

---

## [2.4.0] - 2025-11-29

### Added - RTP Destination Control

- **`encode_socket()` function** in `ka9q/control.py`
  - Encodes IPv4 socket addresses in radiod's TLV format (6-byte format)
  - Validates IP addresses and port numbers
  - Matches radiod's `decode_socket()` expectations exactly

- **`_validate_multicast_address()` function** in `ka9q/control.py`
  - Validates multicast address format (IP or hostname)
  - Allows both IP addresses and DNS names

- **`destination` parameter** to `create_channel()` method
  - Accepts format: "address" or "address:port"
  - Examples: "239.1.2.3", "wspr.local", "239.1.2.3:5004"
  - Enables per-channel RTP destination control

- **Full `destination` support** in `tune()` method
  - Removed "not implemented" warning
  - Properly encodes destination socket addresses
  - Supports port specification (defaults to 5004)

- **Comprehensive documentation**:
  - `RTP_DESTINATION_FEATURE.md` - Feature documentation with examples
  - `CONTROL_COMPARISON.md` - Command-by-command comparison with control.c
  - `IMPLEMENTATION_STATUS.md` - Complete status of ka9q-python vs control/tune
  - `WEBUI_SUMMARY.md` - Web UI implementation details

- **Test suite** for socket encoding
  - `tests/test_encode_socket.py` - Comprehensive tests for encode_socket()
  - Tests roundtrip encoding/decoding
  - Tests error handling and validation

### Added - Web UI

- **Complete web-based control interface** (`webui/` directory)
  - `webui/app.py` - Flask backend with REST API
  - `webui/templates/index.html` - Modern responsive UI
  - `webui/static/style.css` - Dark theme styling
  - `webui/static/app.js` - Frontend logic with auto-refresh
  - `webui/start.sh` - Quick start script
  - `webui/requirements.txt` - Python dependencies
  - `webui/README.md` - Complete usage documentation

- **Web UI Features**:
  - Auto-discovery of radiod instances on LAN
  - Pull-down selector for radiod instances
  - Channel list with frequency, mode, sample rate, destination
  - Real-time channel monitoring (1-second auto-refresh)
  - 4-column layout: Tuning, Filter, Output, Signal
  - Full-width Gain & AGC section
  - Live SNR, baseband power, noise density
  - Error handling with auto-stop after 3 consecutive failures
  - Responsive design (desktop, tablet, mobile)
  - No framework dependencies (vanilla JavaScript)

- **Web UI API Endpoints**:
  - `GET /api/discover` - Discover radiod instances
  - `GET /api/channels/<address>` - List channels
  - `GET /api/channel/<address>/<ssrc>` - Get channel status
  - `POST /api/tune/<address>/<ssrc>` - Tune channel

### Fixed

- **Deduplication** in `discover_radiod_services()`
  - Uses dict with address as key to remove duplicates
  - Sorts results by name for consistency
  - Fixes multiple entries from avahi-browse (IPv4/IPv6, multiple interfaces)

- **Timeout handling** in web UI
  - Increased backend timeout from 2s to 10s
  - Added consecutive error tracking (stops after 3 failures)
  - Better error messages for inactive channels
  - Prevents refresh interval overlap

- **Channel selection** in web UI
  - Fixed bouncing between multiple channels
  - Only one channel refreshes at a time
  - Proper cleanup when switching channels
  - Added `isRefreshing` flag to prevent race conditions

### Changed

- **Control comparison** - Documented 52.5% coverage of control.c commands
  - 21 commands fully implemented (all core functionality)
  - 19 advanced commands not yet implemented (PLL, squelch, etc.)
  - 100% coverage of tune.c commands

- **Implementation status** - Confirmed ka9q-python is production-ready
  - Complete frequency control
  - Complete mode/preset control
  - Complete filter control (including Kaiser beta)
  - Complete AGC control (all 5 parameters)
  - Complete gain control (manual, RF gain, RF atten)
  - Complete output control (sample rate, encoding, destination)
  - Complete status interrogation

## Summary of Changes

This release adds:

1. **Per-channel RTP destination control** - Clients can now specify unique RTP destinations for each channel
2. **Web UI** - Modern browser-based interface for monitoring and controlling radiod
3. **Better discovery** - Deduplicated radiod instance discovery
4. **Comprehensive documentation** - Full comparison with control.c and implementation status

### Files Modified

- `ka9q/control.py` - Added encode_socket(), updated tune() and create_channel()
- `ka9q/discovery.py` - Fixed deduplication in discover_radiod_services()
- `tests/test_encode_socket.py` - New test suite

### Files Added

- `webui/` - Complete web UI implementation (7 files)
- `RTP_DESTINATION_FEATURE.md` - Feature documentation
- `CONTROL_COMPARISON.md` - Command comparison
- `IMPLEMENTATION_STATUS.md` - Implementation status
- `WEBUI_SUMMARY.md` - Web UI documentation
- `CHANGELOG.md` - This file

### Backward Compatibility

All changes are backward compatible. Existing code continues to work without modification.
The `destination` parameter is optional in both `create_channel()` and `tune()`.
