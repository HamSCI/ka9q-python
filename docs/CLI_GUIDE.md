# CLI Guide

ka9q-python installs a single console script, `ka9q`, that mirrors the
operations exposed by the Textual TUI. Source:
[`ka9q/cli.py`](../ka9q/cli.py).

```
ka9q list   HOST                                Discover channels
ka9q query  HOST [--ssrc N] [--field PATH] [--json] [--watch]
ka9q set    HOST --ssrc N PARAM VALUE            Change a parameter
ka9q tui    [HOST] [--ssrc N]                    Launch the Textual TUI
ka9q listen [HOST] [-f HZ | --ssrc N] [-o DEST]  Play a stream; -f asks radiod for one
ka9q monitor [HOST] [-I GROUP]... [--play HZ]    Hear many streams at once, mixed
```

---

## Installation

The CLI is registered via `pyproject.toml`:

```toml
[project.scripts]
ka9q = "ka9q.cli:main"
```

Installing the package puts `ka9q` on your `$PATH`:

```
pip install -e .[dev]          # developer install from source
pip install ka9q-python        # from PyPI
pip install ka9q-python[tui]   # pulls textual, enables `ka9q tui`
pip install ka9q-python[listen]  # sounddevice, soxr, zeroconf: sound card, --rate, discovery without Avahi
pip install ka9q-python[opus]  # opuslib, to listen to Opus channels
```

Verify:

```
$ ka9q --help
usage: ka9q [-h] [--interface INTERFACE] {list,query,set,tui,listen,monitor} ...
```

---

## Global flags

| Flag | Purpose |
|---|---|
| `--interface ADDR` | IP address of the NIC to use for multicast join. Required on multi-homed hosts. |

---

## `ka9q list HOST`

Discovers channels by listening to `HOST`'s status multicast group
(via [`discover_channels()`](../ka9q/discovery.py)).

```
ka9q list HOST [--timeout SECONDS] [--json]
```

| Flag | Default | Purpose |
|---|---|---|
| `--timeout` | 3.0 | How long to listen for status packets. |
| `--json` | off | Emit JSON array of channels instead of a table. |

### Human-readable output

```
$ ka9q list bee3-status.local
      SSRC       Frequency  Preset    Dest
  14074000   14.074000M    usb       239.100.112.152:5004
  14095600   14.095600M    usb       239.100.112.152:5004
   7074000    7.074000M    usb       239.100.112.152:5004
```

Returns exit code `1` if no channels were heard.

### JSON output

```
$ ka9q list bee3-status.local --json
[
  {
    "ssrc": 14074000,
    "preset": "usb",
    "sample_rate": 12000,
    "frequency": 14074000.0,
    "multicast_address": "239.100.112.152",
    "port": 5004,
    ...
  },
  ...
]
```

Pipe into `jq` for scripted filtering:

```
ka9q list bee3-status.local --json | jq '.[] | select(.preset=="usb") | .ssrc'
```

---

## `ka9q query HOST`

Fetch one channel's full `ChannelStatus` (see
[`ka9q/status.py`](../ka9q/status.py)), or stream status updates
continuously.

```
ka9q query HOST [--ssrc N] [--field PATH] [--json] [--watch] [--timeout S]
```

| Flag | Purpose |
|---|---|
| `--ssrc N` | Required for one-shot polling. Optional with `--watch` (then all SSRCs are shown). |
| `--field PATH` | Dotted path — e.g. `pll.lock`, `frontend.calibrate`, `fm.peak_deviation`. Valid paths come from `ChannelStatus.field_names()`. |
| `--json` | Emit JSON (full status dict, or `{field: value}` when combined with `--field`). |
| `--watch` | Passive listener — stay up and print every status packet radiod emits. Ctrl+C to exit. |
| `--timeout` | One-shot poll timeout, default 2.0 s. |

### One-shot, human-readable

```
$ ka9q query bee3-status.local --ssrc 14074000
SSRC:         14074000
Description:  FT8 20m
Preset / Mode: usb (LINEAR_DEMOD)

[Tuning]
  Carrier:     14.074000 MHz
  First LO:    15.000000 MHz   lock=True
  Second LO:   -926.0 kHz
  Shift:       0.0 Hz
  Filter:      100.0 Hz .. 2800.0 Hz  (β=11.0)
  ...

[Frontend / GPSDO]
  Input rate:  64800000 Hz  (16 bits, real=True)
  Calibrate:   +4.200e-08  (+0.042 ppm)
  ...
```

The renderer lives in `_render_status_text()` in
[`ka9q/cli.py`](../ka9q/cli.py) and adapts to demod type (extra
sections for FM, Linear/PLL, Spectrum).

### Single field

```
$ ka9q query bee3-status.local --ssrc 14074000 --field frontend.calibrate
4.2e-08

$ ka9q query bee3-status.local --ssrc 14074000 --field pll.lock
True

$ ka9q query bee3-status.local --ssrc 14074000 --field snr
18.3
```

Missing or unset fields print an empty line.

### JSON mode

Full status as JSON (via `ChannelStatus.to_dict()`):

```
ka9q query bee3-status.local --ssrc 14074000 --json
```

Single field as JSON:

```
$ ka9q query bee3-status.local --ssrc 14074000 --field snr --json
{"snr": 18.3}
```

### `--watch` live mode

Radiod multicasts a status packet periodically (every 1–2 s). `--watch`
prints each one as it arrives, without re-polling:

```
ka9q query bee3-status.local --ssrc 14074000 --watch
```

Omit `--ssrc` to watch every channel on the host:

```
ka9q query bee3-status.local --watch
```

Combine with `--field` and a shell loop for crude scripting:

```
ka9q query bee3-status.local --ssrc 14074000 --watch --field snr
```

Exit with Ctrl+C.

---

## `ka9q set HOST --ssrc N PARAM VALUE`

Send a setter command. Every verb maps to a `RadiodControl` method —
see the `SET_VERBS` table in [`ka9q/cli.py`](../ka9q/cli.py) for the
authoritative mapping.

```
ka9q set HOST --ssrc N PARAM VALUE
```

### Common verbs

| Verb | Setter | Example |
|---|---|---|
| `frequency` | `set_frequency` | `ka9q set HOST --ssrc N frequency 14.076e6` |
| `preset` / `mode` | `set_preset` | `ka9q set HOST --ssrc N preset usb` |
| `sample-rate` | `set_sample_rate` | `ka9q set HOST --ssrc N sample-rate 24000` |
| `gain` | `set_gain` | `ka9q set HOST --ssrc N gain 12` |
| `agc` | `set_agc` | `ka9q set HOST --ssrc N agc on` |
| `low-edge` / `high-edge` | `set_filter` | `ka9q set HOST --ssrc N low-edge 300` |
| `kaiser-beta` | `set_kaiser_beta` | `ka9q set HOST --ssrc N kaiser-beta 11` |
| `shift` | `set_shift_frequency` | `ka9q set HOST --ssrc N shift -700` |
| `squelch-open` / `squelch-close` | `set_squelch` | `ka9q set HOST --ssrc N squelch-open 8` |
| `pll` / `pll-bw` / `pll-square` | `set_pll` (`pll-bw` leaves the PLL on or off as it was) | `ka9q set HOST --ssrc N pll on` |
| `isb` / `envelope` | `set_independent_sideband` / `set_envelope_detection` | |
| `channels` | `set_output_channels` | `ka9q set HOST --ssrc N channels 2` |
| `encoding` | `set_output_encoding` | `ka9q set HOST --ssrc N encoding S16BE` |
| `demod-type` | `set_demod_type` | `ka9q set HOST --ssrc N demod-type LINEAR` |
| `pl-tone` / `threshold-extend` | FM tweaks | |
| `lock` | `set_lock` (radiod ignores it: no LOCK handler) | |
| `description` | `set_description` | `ka9q set HOST --ssrc N description 'FT8 20m'` |
| `first-lo` | `set_first_lo` | |
| `status-interval` / `max-delay` | — | |
| `opus-bitrate` / `opus-dtx` / `opus-application` / `opus-bandwidth` / `opus-fec` | Opus stream tuning | |
| `window` | `set_spectrum` (window type) | |
| `destination` | `set_destination` | `ka9q set HOST --ssrc N destination 239.100.112.152:5004` |
| `crossover` / `spectrum-avg` / `spectrum-shape` / `spectrum-overlap` | `set_spectrum` | `ka9q set HOST --ssrc N spectrum-overlap 0.5` |
| `filter2` / `filter2-beta` | `set_filter2` (block size, β; each alone) | `ka9q set HOST --ssrc N filter2 4` |
| `lifetime` | `set_channel_lifetime` (frames, ~50/s) | `ka9q set HOST --ssrc N lifetime 3000` |
| `options` | as `control`'s `o`: `mono stereo isb pll square agc`, `!` turns off | `ka9q set HOST --ssrc N options '!agc'` |
| `aux-option` | `set_options`, one bit 0-63, `!` clears | `ka9q set HOST --ssrc N aux-option 5` |

Full list: `ka9q set --help` shows the current vocabulary.

### Value coercion

- Booleans accept `1/0`, `true/false`, `yes/no`, `on/off`, `y/n`, `t/f`
  (case-insensitive).
- `encoding`, `demod-type`, `window` accept either the integer protocol
  value or the symbolic name (e.g. `S16BE`, `LINEAR`, `KAISER`).
- `destination` accepts `addr:port`; port defaults to 5004 if omitted.

Unknown verbs produce a sorted list of known verbs on stderr and exit
code 2.

---

## `ka9q tui [HOST]`

Launch the Textual TUI
([`ka9q/tui.py`](../ka9q/tui.py)). Requires `textual` — install via
`pip install ka9q-python[tui]`.

```
ka9q tui                         # omit host → mDNS picker
ka9q tui HOST                    # go straight to SSRC picker
ka9q tui HOST --ssrc N           # go straight to panels for SSRC N
```

If `HOST` or `--ssrc` are omitted, the TUI shows interactive picker
screens (`RadiodPickerScreen`, `SsrcPickerScreen`) populated via the
same `discover_radiod_services()` / `discover_channels()` used by
`ka9q list`. New in v3.9.

Full TUI reference: [TUI_GUIDE.md](TUI_GUIDE.md).

---

## `ka9q listen [HOST]`

Play one radiod stream: the first step toward a Python counterpart of
ka9q-radio's `monitor` ([`ka9q/listen.py`](../ka9q/listen.py)). It runs
on any computer on the LAN where radiods run, and does what ka9q-python
exists for: it sees the radiods announce themselves, then asks one to
send it the stream it wants.

```
ka9q listen                                   # choose a radiod, then a channel
ka9q listen HOST                              # choose from HOST's channels
ka9q listen HOST -f 10M -m am                 # ask HOST for a channel of our own
ka9q listen HOST --ssrc N                     # play a channel that already exists
ka9q listen HOST -f 7.074M -o capture.wav     # to a WAV file instead of the speakers
ka9q listen HOST --ssrc N -o - | aplay -q -f S16_LE -r 12000 -c 1
```

**A channel of our own** (`-f`). listen asks the radiod for a channel at
that frequency, with `-m` (default `usb`) and `--samprate` (default
12000), radiod's AGC on. radiod sends it to a multicast group that
ka9q-python derives from this host's client id, so this machine receives
that stream and nothing else radiod sends. The channel carries a 30 s
lifetime that listen refreshes every 10 s. On exit (Ctrl-C, a plain
kill, or a dropped ssh session) listen removes it, and radiod drops it
within about a second. If listen dies outright, radiod drops the channel
when its lifetime runs out.

**Choosing.** Without `HOST`, listen lists the radiods announced on the
network: through `avahi-browse` where it exists (Linux, or Homebrew on
macOS), otherwise through the `zeroconf` package (in the `listen`
extra). Without `-f` or `--ssrc`, it lists the radiod's channels by
frequency. It asks on the terminal, so the choice works with `-o -` too.

| Flag | Meaning |
|---|---|
| `-f HZ` | ask for a channel here: `10000000`, `10M`, `10000k` |
| `-m MODE`, `--samprate HZ` | mode and rate of that channel (default `usb`, 12000) |
| `--ssrc N` | play this existing channel instead |
| `-o DEST` | `-` raw PCM on stdout; `FILE.wav` a WAV file; any other path raw PCM. Default: the sound card (needs the `listen` extra) |
| `--format` | raw PCM format, `s16le` (default) or `f32le` |
| `--gain DB\|auto` | fixed gain, or `auto` (default) |
| `--rate HZ` | resample to this rate (needs `soxr`) |
| `--seconds S` | stop after S seconds (default: until Ctrl-C) |
| `--device`, `--playout S` | sound device, and the sound card's playout buffer (default 0.1 s) |
| `-q` | no status line |

With `-o -`, listen prints the matching `aplay` line on stderr. Once a
second it prints the stream's input level, the gain it applies, and the
gaps it has filled.

**Why the gain defaults to auto.** Fleet channels often run with
radiod's AGC off and a fixed gain, so their audio arrives near
−100 dBFS. That level sits below the smallest step a 16-bit sample can
hold (about −90 dBFS), and the audio would play or save as silence.
`auto` aims at −20 dBFS. It cuts at once when a block would clip and
rises at most 6 dB a second.

**Channels.** Mono audio plays as one channel. A linear-mode stereo
channel (I/Q) plays as two, I left and Q right, as `monitor` plays it;
so does WFM stereo. Opus channels need the `opus` extra. Spectrum and
AX.25 channels carry no audio, and listen refuses them.

**Where it runs.** Each radiod's config sets the multicast TTL for all
its streams; a client cannot change it. At TTL 1 or more the streams
reach other machines on the LAN. At TTL 0 they never leave the radiod's
host, so there listen has to run on that host, with `-o` to a file or a
pipe (over ssh, for instance). Prefer a wired connection: Wi-Fi often
loses multicast, and a radiod group shared by many channels can crowd
the air. A channel requested with `-f` comes on its own group and avoids
the second problem.

Exit status: 0 when audio arrived, 1 when none did, 2 for an unknown
SSRC, a refused channel, or a missing extra.

---

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | No channels discovered (for `list`) |
| 2 | Bad arguments (unknown verb, missing required `--ssrc`, TUI extras missing) |

---

## See also

- [RECIPES.md](RECIPES.md) — task-oriented patterns
- [TUI_GUIDE.md](TUI_GUIDE.md) — interactive panel view
- [API_REFERENCE.md](API_REFERENCE.md) — programmatic equivalents

---

## `ka9q monitor [HOST]`

Hear many streams at once, each with its own mute, volume and pan: the
counterpart of ka9q-radio's `monitor`
([`ka9q/audio_monitor.py`](../ka9q/audio_monitor.py)). It creates and
changes no channel. To have a radiod make you a new channel, use
`ka9q listen -f`.

```bash
ka9q monitor HOST                             # every channel HOST has, all muted
ka9q monitor HOST --play 10M --play 14.074M   # start with these two playing
ka9q monitor -I 239.153.29.6                  # play whatever this audio group carries
ka9q monitor HOST --play 10M -o wwv.wav --seconds 60    # no screen, to a file
ka9q monitor HOST --all -o - | aplay -q -f S16_LE -r 48000 -c 2
```

It needs the `listen` extra, and `tui` for the screen:
`pip install 'ka9q-python[listen,tui]'`. Opus streams need `opus`.

**By radiod** (`HOST`). Every few seconds the monitor asks the radiod to
describe its channels, as ka9q-radio's `control` does to list them. The
list starts muted, and the monitor joins a stream's multicast group only
while something on that group plays. For instance, muting the last
playing stream in a group stops that group's traffic to your computer.
Streams that share a group arrive together.

**By group** (`-I`, repeatable). The monitor joins these audio groups and
plays everything that arrives, as the native `monitor` does. It sends
nothing. `--muted` starts them silent.

### Keys

| Key | Action |
|---|---|
| up, down, home, end | choose a stream |
| space, enter | play or mute it |
| `m` / `u`, `M` / `U` | mute / play this one, or all |
| `-` / `+` | volume, 1 dB |
| left, right | pan |
| shift+left, shift+right | playout delay, 10 ms |
| `r` / `R` | restart this buffer, or all |
| `d` | forget the stream (it returns if radiod still sends it) |
| `A` | new streams start muted, on or off |
| `s` / `S`, `t` / `T`, `f` | sort by latest audio, most audio (capital: keep sorting), frequency |
| `h`, `Q` | help, quit |

The letters match the native `monitor` wherever both have the command,
except that `q` also quits.

### Options

| Option | Meaning |
|---|---|
| `--play HZ`, `--ssrc N` | play only these; repeatable |
| `--all` | play every stream |
| `--labels FILE` | names for frequencies: ka9q-radio's `id.txt` lines (`146.970M Name`) or `131.550 MHz = Name`. Default: `/usr/local/share/ka9q-radio/id.txt`, if present |
| `--gain DB\|auto` | `auto` (the default) brings each stream to about -20 dBFS |
| `--playout S` | playout buffer per stream; default 0.1 |
| `--rate HZ` | output rate; default 48000 |
| `-o DEST`, `--format` | as for `listen`, always two channels; no screen |
| `-q` | no screen; play to the sound card |

### Limits

- A radiod that keeps its streams on its own host (TTL 0) can be heard
  only there.
- Wide I/Q streams play as they are, I left and Q right, which sounds
  like noise. Fifty-six streams at once, some 277 kHz wide, took about
  one core of a desktop PC.
- Not here yet: the native `monitor`'s CTCSS notch, voting, and repeater
  database.
- For a web browser, see Phil Karn's
  [web-monitor](https://github.com/ka9q/web-monitor), which carries Opus
  streams over WebRTC.
