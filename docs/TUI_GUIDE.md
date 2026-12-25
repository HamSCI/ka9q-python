# ka9q TUI Guide

A Textual-based terminal UI for monitoring and controlling a live
`radiod` channel. Modeled on ka9q-radio's ncurses `control` program:
eight panels of channel state and one-letter keybindings that drive the
same setters as `ka9q set`.

## Install

The TUI dependency (`textual`) ships as an optional extra:

```bash
pip install -e ".[tui]"
# or, for development:
pip install -e ".[dev,tui]"
```

## Launch

```bash
# Fully interactive: pick a radiod via mDNS, then pick an SSRC
ka9q tui

# Skip the radiod picker; still prompts for SSRC
ka9q tui bee1-hf-status.local

# Skip both pickers, jump straight to the live view
ka9q tui bee1-hf-status.local --ssrc 14095000

# Pin a network interface when the host is multi-homed
ka9q tui --interface eth0
```

`ka9q list HOST` still works for non-interactive SSRC enumeration.

### Picker screens

When `host` is omitted, the TUI opens a two-step picker before the live
view:

1. **Radiod picker** — runs `discover_radiod_services()` (avahi/mDNS
   browse of `_ka9q-ctl._udp`) and lists every responding instance. Use
   the arrows to highlight one and Enter to pick. `r` rescans, `q`/Esc
   quits. If only one service answers, it auto-selects.
2. **SSRC picker** — runs `discover_channels()` against the chosen host
   and shows a sortable table of `SSRC │ Freq (MHz) │ Preset │ Rate │
   SNR │ Dest`. Enter picks the highlighted row, `a` selects "all
   SSRCs" (the listener latches onto whichever arrives first), `r`
   rescans, Esc returns to the radiod picker.

From the live view, **`M`** re-enters the picker chain to switch
radiod/SSRC without restarting the process.

## Update cadence

radiod emits per-channel status packets in two situations:

1. **On change** — when any setter modifies the channel.
2. **On poll** — in response to a status-request command.

The TUI uses both:

- A background thread runs `RadiodControl.listen_status()` and pushes
  any status packet for the focused SSRC onto an internal queue
  ([tui.py:38-62](../ka9q/tui.py#L38-L62)). This captures change-driven
  updates and anything triggered by other clients (e.g. a running
  `control` instance).
- A 1 Hz timer calls `poll_status(ssrc, timeout=0.8)` in a worker
  thread ([tui.py:412-421](../ka9q/tui.py#L412-L421)), so values
  refresh every second even when the channel is idle.
- The UI drains the queue and repaints every 200 ms
  ([tui.py:399](../ka9q/tui.py#L399)).

A one-shot `poll_status(timeout=2.0)` fires at mount to populate the
panels immediately.

## Panels

Grid layout (3×3, last cell blank):

| Panel | Source fields |
|---|---|
| **Tuning** | Carrier, first/second LO, shift, channel filter edges, frontend filter edges, Doppler |
| **Frontend / GPSDO** | Description, input sample rate, AD bits, real/complex, **`calibrate_ppm`**, **`gpsdo_reference_hz`** (10 MHz reference), `ad_over`, `samples_since_over`, LNA/MIX/IF gains, RF gain/atten/AGC |
| **Signal / Levels** | IF power (dBFS), RF level cal, input dBm, baseband power, noise density, S/N₀, S/N + bandwidth, output level |
| **Filter / FFT** | Kaiser β, blocksize, FIR length, drops, noise BW, optional Filter2 block |
| **Demod** | Mode + demod name, plus mode-specific block (FM SNR / peak dev / PL tone / de-emphasis; linear AGC / ISB / envelope / PLL; spectrum RBW / bins / window / FFT N) |
| **Options / Squelch** | Lock, SNR squelch enable, open/close thresholds, ISB, envelope, AGC, FM threshold-extend |
| **Input / Status** | GPS time, cmd count, input sample rate, samples in, ADC overrange counters, status destination + interval |
| **Output / RTP** | SSRC, output rate, channels, encoding, TTL, destination, sample count, packet counters, errors, max delay, Opus parameters when present |

A "—" means the field is absent from the latest status packet — many
fields depend on frontend/demod type (RX888 vs Airspy; linear vs FM vs
spectrum), so not every cell is populated for every channel.

### Where GPSDO and ADC governance show up

- **GPSDO discipline**: `Frontend / GPSDO` panel — `Calibrate: ±x.xxx
  ppm` is the frontend's fractional-frequency error vs. its 10 MHz
  reference, and `Ref (10M): …` is the measured reference frequency.
- **ADC overranges**: both `Frontend / GPSDO` and `Input / Status` show
  `AD over` (total clip count) and `samples_since_over` (how long ago
  the last clip occurred, in samples at the input sample rate).

## Keybindings

A letter does what the same letter does in ka9q-radio's ncurses
`control` (control.c, `process_keyboard`). Commands `control` lacks sit
on letters `control` leaves unused. Parameter keys open a single-line
prompt; toggle keys act at once.

### Tuning cursor

As in `control`, the arrow keys tune whichever item the cursor (▶ in the
Tuning panel) points at: carrier, first LO, filter low edge, filter high
edge, shift.

| Key | Action |
|---|---|
| `↑` / `↓` | Raise / lower the item by one step |
| `←` / Backspace, `→` | Step ×10, ÷10 (1 mHz to 1 GHz) |
| Tab / PgDn, Shift-Tab / PgUp | Next, previous item |
| Home | Back to the carrier |
| `l` | Lock the carrier or first LO against the arrows |

Quick presses add up: the TUI remembers what it sent and takes radiod's
values again 1.5 s after the last arrow. The filter edges cannot cross.
Two differences from `control`: the filter edges step in hertz (control
steps them 1000× coarser), and the locks, as in `control`, live only in
this client. radiod has no LOCK command handler, so before this change
`l` did nothing at all.

### Commands shared with `control`

| Key | Action | Verb / setter |
|---|---|---|
| `f` | Carrier frequency (Hz) | `frequency` |
| `p` / `m` | Preset | `preset` |
| `S` | Output sample rate (Hz) | `sample-rate` |
| `s` | Squelch open SNR (dB); also turns SNR squelch on | `squelch-open` |
| `t` | Channel lifetime (frames, ~50/s) | `lifetime` |
| `T` | AGC hang time (s) | `agc-hangtime` |
| `P` | PLL loop bandwidth (Hz) | `pll-bw` |
| `L` | AGC threshold (dB) | `agc-threshold` |
| `R` | AGC recovery rate (dB/s) | `agc-recovery` |
| `H` | Headroom (dB) | `headroom` |
| `G` | RF gain (dB) | `rf-gain` |
| `A` | RF attenuation (dB) | `rf-atten` |
| `g` | Linear gain (dB) | `gain` |
| `a` | Spectrum FFT averaging (frames) | `spectrum-avg` |
| `b` | Opus bitrate (bit/s, 0 = auto) | `opus-bitrate` |
| `x` | Toggle Opus DTX | `opus-dtx` |
| `B` | Packet buffering (blocks, 0-12) | `max-delay` |
| `C` | Spectrum crossover (Hz) | `crossover` |
| `k` / `w` | Spectrum shape parameter (β or σ) | `spectrum-shape` |
| `K` | Filter2 Kaiser β | `filter2-beta` |
| `W` | FFT window type (number or name) | `window` |
| `v` | Spectrum FFT overlap (0-1) | `spectrum-overlap` |
| `o` | Options: `mono stereo isb pll square agc`, `!` turns off | `options` |
| `O` | Aux option bit 0-63, `!` clears | `aux-option` |
| `u` | Data channel status rate | `status-interval` |
| `e` | Output encoding (S16LE, F32LE, OPUS…) | `encoding` |
| `F` | Filter2 block size (0-10) | `filter2` |
| `D` | Output destination (name/address[:port]) | `destination` |
| `r` | TUI poll period (s) | — |
| `?` / `h` | Help | — |
| `q` / Ctrl-C | Quit | — |

### TUI-only commands

| Key | Action | Verb / setter |
|---|---|---|
| `c` | CTCSS / PL tone (Hz, 0 off) | `pl-tone` |
| `d` | Demod type (linear/fm/wfm/spect) | `demod-type` |
| `i` | Toggle independent sideband | `isb` |
| `E` | Toggle envelope detection | `envelope` |
| `X` | Toggle FM threshold extension | `threshold-extend` |
| `J` | Channel filter Kaiser β | `kaiser-beta` |
| `M` | Re-pick radiod / SSRC | — |

Until 3.32.x four letters did something else: `t` set the PL tone, `x`
threshold extension, `v` envelope detection and `D` the demod type, and
`K` set the channel filter's β rather than filter2's. They now match
`control`; those commands moved to `c`, `X`, `E`, `d` and `J`.

`control`'s mouse support (click a tuning digit, a preset or an option)
has no TUI counterpart yet.

Prompt keys dispatch through `SET_VERBS` in
[cli.py:163](../ka9q/cli.py#L163), so any value accepted by `ka9q set`
is also accepted in the modal — the TUI and CLI share one vocabulary.

If a setter raises, the header line shows `ERR: …` instead of dimming
the panels, so you can see the failure without losing context.

## Under the hood

- [tui.py](../ka9q/tui.py) — app, panels, keybindings, status worker.
- [control.py `listen_status`](../ka9q/control.py) — passive receive on
  the status multicast.
- [control.py `poll_status`](../ka9q/control.py) — active poll (sends a
  command tagged with the target SSRC and waits for the matching
  status reply).
- [status.py `ChannelStatus`](../ka9q/status.py) — the typed dataclass
  every panel reads from.

## Troubleshooting

**Nothing updates / panels stay blank.** Confirm the SSRC exists:
`ka9q query HOST --ssrc N` should print a status. If `query` works but
the TUI doesn't, the status multicast may be reaching the control
socket but not the passive listener — check `--interface` on multi-homed
hosts.

**All values are "—".** The SSRC is receiving packets but they lack
populated TLVs. Usually this means the channel is in an unusual demod
state; pressing `p` and re-setting the preset forces radiod to emit a
full status.

**Key does nothing.** Parameter keys require a focused SSRC. Pass
`--ssrc` explicitly or wait for the listener to latch onto one.
