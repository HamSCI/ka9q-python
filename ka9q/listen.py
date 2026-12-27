"""
Listen to one radiod audio stream: the first step toward an audio monitor.

ka9q-radio's ``monitor`` plays every stream on a multicast group through
the sound card.  This module does the smallest useful part of that for
one stream: it finds an existing channel by SSRC (it creates nothing),
receives it with :class:`~ka9q.stream.RadiodStream`, decodes it, and
hands the audio to a sink:

* :class:`RawSink` -- raw PCM to a file or stdout, for ``aplay``/``sox``;
* :class:`WavSink` -- a WAV file;
* :class:`SoundDeviceSink` -- the sound card, through ``sounddevice``
  (PortAudio, the library ``monitor`` uses), with a playout buffer.

Audio moves as float32 frames of shape ``(n, channels)``.  Linear-mode
stereo (I/Q) arrives complex and leaves as two channels, I left and Q
right, as ``monitor`` plays it.  Opus arrives as codec frames and goes
through :class:`~ka9q.stream.OpusDecoder`.

The pieces here -- decoding to frames, the playout buffer, the sinks --
are meant to carry over to a multi-stream monitor later.
"""

from __future__ import annotations

import logging
import math
import sys
import threading
import time
import wave
from dataclasses import dataclass, field
from typing import BinaryIO, Callable, List, Optional

import numpy as np

from .types import DemodType, Encoding

logger = logging.getLogger(__name__)

# radiod's default block time; RTP packets carry one block each.
BLOCK_SEC = 0.020
OPUS_RATES = (8000, 12000, 16000, 24000, 48000)
RAW_FORMATS = ("s16le", "f32le")


# ---------------------------------------------------------------------------
# Decoding to frames
# ---------------------------------------------------------------------------

def to_frames(samples: np.ndarray, channels: int) -> np.ndarray:
    """Shape a delivery from RadiodStream as float32 frames (n, channels).

    Complex samples (linear-mode stereo, i.e. I/Q) become two channels.
    Real samples from a two-channel stream (WFM stereo) arrive interleaved
    L,R,L,R and are split; an odd trailing sample is dropped.
    """
    if np.iscomplexobj(samples):
        out = np.empty((len(samples), 2), dtype=np.float32)
        out[:, 0] = samples.real
        out[:, 1] = samples.imag
        return out
    samples = np.asarray(samples, dtype=np.float32)
    if channels == 2:
        n = len(samples) // 2
        return samples[:2 * n].reshape(n, 2)
    return samples.reshape(-1, 1)


# ---------------------------------------------------------------------------
# Playout buffer
# ---------------------------------------------------------------------------

class PlayoutBuffer:
    """A FIFO of audio frames between the network and the sound card.

    The receiver writes whatever arrives; the sound card's callback reads
    fixed-size blocks.  Reading starts only once ``target_s`` of audio
    waits, so a little network jitter never reaches the speaker.  If the
    buffer runs dry, :meth:`read` pads with silence, counts an underflow,
    and waits for ``target_s`` again before playing.  Beyond ``max_s`` the
    oldest audio goes, counted as overflow, so delay cannot grow without
    bound when the sender's clock runs a little fast.
    """

    def __init__(self, rate: int, channels: int, target_s: float = 0.1,
                 max_s: float = 1.0):
        if target_s <= 0 or max_s <= target_s:
            raise ValueError("need 0 < target_s < max_s")
        self.rate = rate
        self.channels = channels
        self.target = int(round(target_s * rate))
        self.max = int(round(max_s * rate))
        self._buf = np.zeros((self.max, channels), dtype=np.float32)
        self._start = 0
        self._count = 0
        self._primed = False
        self._lock = threading.Lock()
        self.underflows = 0
        self.overflow_frames = 0

    @property
    def queued(self) -> int:
        return self._count

    @property
    def primed(self) -> bool:
        """True once enough audio has arrived for :meth:`read` to play it."""
        return self._primed

    def write(self, frames: np.ndarray) -> None:
        frames = np.asarray(frames, dtype=np.float32).reshape(-1, self.channels)
        with self._lock:
            n = len(frames)
            if n >= self.max:
                self.overflow_frames += self._count + n - self.max
                frames = frames[-self.max:]
                n = self.max
                self._start, self._count = 0, 0
            excess = self._count + n - self.max
            if excess > 0:
                self._start = (self._start + excess) % self.max
                self._count -= excess
                self.overflow_frames += excess
            end = (self._start + self._count) % self.max
            first = min(n, self.max - end)
            self._buf[end:end + first] = frames[:first]
            self._buf[:n - first] = frames[first:]
            self._count += n
            if not self._primed and self._count >= self.target:
                self._primed = True

    def read(self, n: int) -> np.ndarray:
        out = np.zeros((n, self.channels), dtype=np.float32)
        with self._lock:
            if not self._primed:
                return out
            take = min(n, self._count)
            first = min(take, self.max - self._start)
            out[:first] = self._buf[self._start:self._start + first]
            out[first:take] = self._buf[:take - first]
            self._start = (self._start + take) % self.max
            self._count -= take
            if take < n:
                self.underflows += 1
                self._primed = False
        return out


# ---------------------------------------------------------------------------
# Sinks
# ---------------------------------------------------------------------------

def _to_s16(frames: np.ndarray) -> bytes:
    scaled = np.rint(np.asarray(frames, dtype=np.float32) * 32768.0)
    return np.clip(scaled, -32768, 32767).astype("<i2").tobytes()


class RawSink:
    """Raw interleaved PCM to a binary stream: s16le (the default) or f32le."""

    def __init__(self, fh: BinaryIO, fmt: str = "s16le"):
        if fmt not in RAW_FORMATS:
            raise ValueError(f"format must be one of {RAW_FORMATS}, got {fmt!r}")
        self.fh = fh
        self.fmt = fmt

    def write(self, frames: np.ndarray) -> None:
        if self.fmt == "s16le":
            self.fh.write(_to_s16(frames))
        else:
            self.fh.write(np.asarray(frames, dtype="<f4").tobytes())
        self.fh.flush()

    def close(self) -> None:
        try:
            self.fh.flush()
        except (BrokenPipeError, OSError):
            pass


class WavSink:
    """16-bit PCM WAV file."""

    def __init__(self, path: str, rate: int, channels: int):
        self._w = wave.open(path, "wb")
        self._w.setnchannels(channels)
        self._w.setsampwidth(2)
        self._w.setframerate(rate)

    def write(self, frames: np.ndarray) -> None:
        self._w.writeframes(_to_s16(frames))

    def close(self) -> None:
        self._w.close()


class SoundDeviceSink:
    """The sound card, through ``sounddevice``, fed from a PlayoutBuffer."""

    def __init__(self, rate: int, channels: int, device=None,
                 target_s: float = 0.1, max_s: float = 1.0):
        try:
            import sounddevice  # type: ignore
        except ImportError as exc:  # pragma: no cover - depends on host
            raise RuntimeError(
                "sound output needs the sounddevice package and PortAudio: "
                "pip install 'ka9q-python[listen]' (or write to a file or "
                "stdout with -o)") from exc
        self.buffer = PlayoutBuffer(rate, channels, target_s, max_s)
        self._stream = sounddevice.OutputStream(
            samplerate=rate, channels=channels, dtype="float32",
            device=device, callback=self._callback,
            blocksize=int(rate * BLOCK_SEC))
        self._stream.start()

    def _callback(self, outdata, frames, _time, _status):  # pragma: no cover
        outdata[:] = self.buffer.read(frames)

    def write(self, frames: np.ndarray) -> None:
        self.buffer.write(frames)

    def close(self) -> None:  # pragma: no cover - depends on host
        self._stream.stop()
        self._stream.close()


# ---------------------------------------------------------------------------
# Resampling (optional)
# ---------------------------------------------------------------------------

class Resampler:
    """Stateful resampling through python-soxr, so block edges do not click."""

    def __init__(self, in_rate: int, out_rate: int, channels: int):
        try:
            import soxr  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "resampling needs python-soxr: pip install soxr "
                "(or leave --rate unset to keep the stream's own rate)") from exc
        self._rs = soxr.ResampleStream(in_rate, out_rate, channels,
                                       dtype="float32")

    def process(self, frames: np.ndarray) -> np.ndarray:
        return self._rs.resample_chunk(frames)


# ---------------------------------------------------------------------------
# The listener
# ---------------------------------------------------------------------------

class AutoGain:
    """Bring quiet streams up to a listening level, like a slow AGC.

    Fleet channels often run with radiod's AGC off and fixed gain, so their
    audio sits near -100 dBFS: below the smallest step a 16-bit sample can
    hold (about -90 dBFS).  Played or written as-is, it comes out silent.
    This gain aims each block's RMS at ``target_dbfs``.  It cuts at once
    when a block would peak above ``ceiling`` (no clipping on a sudden loud
    signal) and rises at most ``rise_db_per_s`` (no pumping up on pauses).
    """

    def __init__(self, target_dbfs: float = -20.0, max_gain_db: float = 120.0,
                 rise_db_per_s: float = 6.0, ceiling: float = 0.9):
        self.target_dbfs = target_dbfs
        self.max_gain_db = max_gain_db
        self.rise_db_per_s = rise_db_per_s
        self.ceiling = ceiling
        self.gain_db: Optional[float] = None

    def gain_for(self, rms: float, peak: float, seconds: float) -> float:
        """Update and return the gain (dB) for a block with this RMS and peak."""
        if rms <= 0:
            return self.gain_db if self.gain_db is not None else 0.0
        want = min(self.target_dbfs - 20 * math.log10(rms), self.max_gain_db)
        limit = 20 * math.log10(self.ceiling / peak) if peak > 0 else want
        if self.gain_db is None:
            self.gain_db = min(want, limit)
        elif want < self.gain_db:
            self.gain_db = want
        else:
            self.gain_db = min(want, self.gain_db + self.rise_db_per_s * seconds)
        self.gain_db = min(self.gain_db, limit)
        return self.gain_db


@dataclass
class ListenStats:
    frames: int = 0
    packets: int = 0
    gap_events: int = 0
    level_dbfs: float = -math.inf    # input level, before gain
    peak_dbfs: float = -math.inf
    gain_db: float = 0.0
    started: float = field(default_factory=time.monotonic)

    def line(self, rate: int, extra: str = "") -> str:
        secs = self.frames / rate if rate else 0.0
        lvl = "  -inf" if self.level_dbfs == -math.inf else f"{self.level_dbfs:6.1f}"
        return (f"{secs:8.1f} s audio  input {lvl} dBFS  gain {self.gain_db:+6.1f} dB"
                f"  gaps {self.gap_events}{extra}")


class Listener:
    """Decode one stream's deliveries and pass frames to a sink.

    Feed it through :meth:`on_samples` (PCM channels) or
    :meth:`on_payloads` (Opus channels, ``raw_payloads`` mode).
    """

    def __init__(self, sink, channels: int, gain_db: Optional[float] = 0.0,
                 opus_decoder=None, resampler: Optional[Resampler] = None,
                 rate: int = 12000):
        """``gain_db`` None means automatic gain (:class:`AutoGain`)."""
        self.sink = sink
        self.channels = channels
        self.auto = AutoGain() if gain_db is None else None
        self.fixed_gain_db = gain_db
        self.rate = rate
        self.opus = opus_decoder
        self.resampler = resampler
        self.stats = ListenStats()
        self._lock = threading.Lock()
        # Set when the sink goes away (a reader closed the pipe): the
        # stream's thread must not keep failing, and run_listen stops.
        self.closed = threading.Event()

    def _emit(self, frames: np.ndarray) -> None:
        if len(frames) == 0:
            return
        rms = float(np.sqrt(np.mean(np.square(frames, dtype=np.float64))))
        peak = float(np.max(np.abs(frames)))
        if self.auto is not None:
            gain_db = self.auto.gain_for(rms, peak, len(frames) / self.rate)
        else:
            gain_db = self.fixed_gain_db
        if gain_db:
            frames = frames * np.float32(10.0 ** (gain_db / 20.0))
        with self._lock:
            self.stats.gain_db = gain_db
            self.stats.frames += len(frames)
            db = 20 * math.log10(rms) if rms > 0 else -math.inf
            # Smooth the level like a meter: fast enough to follow speech.
            if self.stats.level_dbfs == -math.inf or db == -math.inf:
                self.stats.level_dbfs = db
            else:
                self.stats.level_dbfs += 0.3 * (db - self.stats.level_dbfs)
            if peak > 0:
                self.stats.peak_dbfs = max(self.stats.peak_dbfs,
                                           20 * math.log10(peak))
        if self.resampler is not None:
            frames = self.resampler.process(frames)
        try:
            self.sink.write(frames)
        except (BrokenPipeError, ConnectionResetError):
            self.closed.set()

    def on_samples(self, samples, quality) -> None:
        if self.closed.is_set():
            return
        self.stats.gap_events = getattr(quality, "total_gap_events", 0)
        self._emit(to_frames(samples, self.channels))

    def on_payloads(self, payloads: List[bytes], quality) -> None:
        if self.closed.is_set():
            return
        self.stats.gap_events = getattr(quality, "total_gap_events", 0)
        for p in payloads:
            self.stats.packets += 1
            pcm = self.opus.decode(p)
            self._emit(to_frames(pcm, self.opus.channels))


# ---------------------------------------------------------------------------
# Finding the channel
# ---------------------------------------------------------------------------

class ListenError(Exception):
    pass


def describe_channel(channel, status) -> dict:
    """What listen needs to know about a channel, from discovery + status."""
    encoding = getattr(status, "output_encoding", None)
    if encoding is None:
        encoding = channel.encoding
    channels = getattr(status, "output_channels", None) or channel.output_channels or 1
    demod = getattr(status, "demod_type", None)
    if demod is None:
        demod = channel.demod_type
    rate = getattr(status, "output_samprate", None) or channel.sample_rate
    return {"encoding": int(encoding or 0), "channels": int(channels),
            "demod_type": demod, "rate": int(rate)}


def check_listenable(info: dict) -> None:
    if info["demod_type"] in (int(DemodType.SPECT_DEMOD), int(DemodType.SPECT2_DEMOD)):
        raise ListenError("that SSRC is a spectrum channel; it carries no audio")
    if info["encoding"] == int(Encoding.AX25):
        raise ListenError("that SSRC carries AX.25 frames, not audio")


def is_opus(encoding: int) -> bool:
    return encoding in (int(Encoding.OPUS), int(Encoding.OPUS_VOIP))


# ---------------------------------------------------------------------------
# Running it
# ---------------------------------------------------------------------------

def open_sink(output: Optional[str], rate: int, channels: int, fmt: str = "s16le",
              device=None, playout_s: float = 0.1, stdout=None):
    """Pick a sink from ``-o``: None = sound card, '-' = raw to stdout,
    a path ending .wav = WAV file, any other path = raw PCM file."""
    if output is None:
        return SoundDeviceSink(rate, channels, device=device, target_s=playout_s)
    if output == "-":
        return RawSink(stdout if stdout is not None else sys.stdout.buffer, fmt)
    if output.lower().endswith(".wav"):
        return WavSink(output, rate, channels)
    return RawSink(open(output, "wb"), fmt)


def player_hint(output: Optional[str], fmt: str, rate: int, channels: int) -> str:
    """A command line that plays what listen writes to stdout."""
    if output != "-":
        return ""
    aplay_fmt = "S16_LE" if fmt == "s16le" else "FLOAT_LE"
    return f"play with: ... | aplay -q -f {aplay_fmt} -r {rate} -c {channels}"


# A requested channel's lifetime, in radiod frames (~50 a second): 30 s.
# listen refreshes it every KEEPALIVE_S, so the channel outlives a slow
# network but disappears on its own within 30 s if listen dies.
LIFETIME_FRAMES = 1500
KEEPALIVE_S = 10.0
# Lifetime set just before removing a channel: about one second.
REAP_FRAMES = 50


def _read_choice(prompt: str, n: int, tty_path: str = "/dev/tty") -> int:
    """Ask for a number 1..n on the terminal, even when stdout is a pipe."""
    try:
        tin = open(tty_path, "r")
        tout = open(tty_path, "a")
    except OSError as exc:
        raise ListenError("no terminal to choose on; give HOST and --ssrc or "
                          "--frequency") from exc
    with tin, tout:
        while True:
            tout.write(prompt)
            tout.flush()
            line = tin.readline()
            if not line:
                raise ListenError("no choice made")
            line = line.strip()
            if line.isdigit() and 1 <= int(line) <= n:
                return int(line) - 1


def pick_radiod(err, choose=_read_choice) -> str:
    """List the radiods announced on the LAN and return the chosen status name."""
    from .discovery import discover_radiod_services
    services = [s for s in discover_radiod_services(timeout=6.0) if s.get("hostname")]
    if not services:
        raise ListenError("no radiod announced itself on this network "
                          "(give its status name, e.g. ac0g-b1-a-status.local)")
    for i, svc in enumerate(services, 1):
        print(f"{i:3d}  {svc['hostname']:<36} {svc['name']}", file=err)
    return services[choose("radiod number: ", len(services))]["hostname"]


def pick_channel(channels_map: dict, err, choose=_read_choice) -> int:
    """List a radiod's channels, by frequency, and return the chosen SSRC."""
    rows = sorted(channels_map.values(), key=lambda c: c.frequency)
    if not rows:
        raise ListenError("that radiod announced no channels")
    for i, c in enumerate(rows, 1):
        print(f"{i:3d}  {c.frequency / 1e6:12.6f} MHz  {c.preset:<6} "
              f"{c.sample_rate:>7} Hz  SSRC {c.ssrc}", file=err)
    return rows[choose("channel number: ", len(rows))].ssrc


def client_id() -> str:
    """This listener's identity, from which ka9q-python derives the
    multicast group radiod sends its channels to: one group per host, so
    a requested stream reaches this machine without the rest of radiod's
    traffic."""
    import socket
    return f"ka9q-listen@{socket.gethostname()}"


class _Keepalive:
    """Refreshes a requested channel's lifetime until stopped."""

    def __init__(self, control, ssrc: int, every_s: float = KEEPALIVE_S):
        self._control, self._ssrc, self._every = control, ssrc, every_s
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="ka9q-listen-keepalive")

    def start(self):
        self._thread.start()

    def _run(self):
        while not self._stop.wait(self._every):
            try:
                self._control.set_channel_lifetime(self._ssrc, LIFETIME_FRAMES)
            except Exception as exc:  # noqa: BLE001 - keep trying
                logger.warning("lifetime refresh for SSRC %s failed: %s",
                               self._ssrc, exc)

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=2.0)


def run_listen(host: Optional[str], ssrc: Optional[int] = None, *,
               frequency: Optional[float] = None, preset: str = "usb",
               sample_rate: int = 12000,
               output: Optional[str] = None,
               fmt: str = "s16le", rate: Optional[int] = None,
               gain_db: Optional[float] = None, seconds: Optional[float] = None,
               device=None, playout_s: float = 0.1, quiet: bool = False,
               interface: Optional[str] = None, err=None,
               choose=_read_choice) -> int:
    """``ka9q listen``: play one stream until Ctrl-C or ``seconds``.

    With ``frequency``, ask the radiod for a channel of our own (``preset``,
    ``sample_rate``, radiod's AGC on), sent to this host's own multicast
    group with a lifetime that a keepalive refreshes; remove it on exit.
    With ``ssrc``, play a channel that already exists.  With neither, list
    the radiod's channels and ask.  Without ``host``, list the radiods
    announced on the LAN and ask.
    """
    from .control import RadiodControl
    from .discovery import discover_channels

    err = err if err is not None else sys.stderr

    def say(msg: str) -> None:
        if not quiet:
            print(msg, file=err, flush=True)

    if host is None:
        host = pick_radiod(err, choose)

    control = RadiodControl(host, interface=interface, client_id=client_id())
    keepalive = None
    owned_ssrc = None
    try:
        if frequency is not None:
            channel = control.ensure_channel(
                frequency_hz=frequency, preset=preset, sample_rate=sample_rate,
                agc_enable=1, encoding=int(Encoding.F32LE),
                lifetime=LIFETIME_FRAMES)
            ssrc = owned_ssrc = channel.ssrc
            keepalive = _Keepalive(control, ssrc)
            keepalive.start()
            say(f"radiod made SSRC {ssrc} for us, to {channel.multicast_address}; "
                f"removed when listen ends")
        else:
            channels_map = discover_channels(host, listen_duration=2.0,
                                             interface=interface)
            if ssrc is None:
                ssrc = pick_channel(channels_map, err, choose)
            channel = channels_map.get(ssrc)
            if channel is None:
                known = ", ".join(str(s) for s in sorted(channels_map)[:12]) or "none"
                raise ListenError(f"no channel with SSRC {ssrc} on {host} (found: {known})")

        status = None
        try:
            status = control.poll_status(ssrc, timeout=2.0)
        except Exception as exc:  # noqa: BLE001 - discovery alone may do
            logger.warning("status poll for SSRC %s failed (%s); using discovery",
                           ssrc, exc)
        return _play(host, ssrc, channel, status, output=output, fmt=fmt,
                     rate=rate, gain_db=gain_db, seconds=seconds, device=device,
                     playout_s=playout_s, quiet=quiet, err=err, say=say)
    finally:
        if keepalive is not None:
            keepalive.stop()
        if owned_ssrc is not None:
            try:
                # remove_channel tunes the channel to 0 Hz; radiod reaps it
                # when its lifetime runs out, and every command reloads that
                # timer.  Cut the lifetime to ~1 s first, so the 0 Hz channel
                # goes in about a second instead of lingering for 30.
                control.set_channel_lifetime(owned_ssrc, REAP_FRAMES)
                control.remove_channel(owned_ssrc)
            except Exception as exc:  # noqa: BLE001 - lifetime will reap it
                logger.warning("could not remove SSRC %s (%s); radiod drops it "
                               "within 30 s", owned_ssrc, exc)
        control.close()


def _play(host, ssrc, channel, status, *, output, fmt, rate, gain_db, seconds,
          device, playout_s, quiet, err, say) -> int:
    from .stream import OpusDecoder, RadiodStream

    info = describe_channel(channel, status)
    check_listenable(info)

    opus = None
    stream_rate, out_channels = info["rate"], info["channels"]
    if is_opus(info["encoding"]):
        dec_rate = stream_rate if stream_rate in OPUS_RATES else 48000
        opus = OpusDecoder(sample_rate=dec_rate, channels=out_channels)
        stream_rate = dec_rate
    # Keep the channel record in step with what status says it sends.
    channel.encoding = info["encoding"]
    channel.output_channels = info["channels"]
    channel.demod_type = info["demod_type"]

    out_rate = rate or stream_rate
    resampler = Resampler(stream_rate, out_rate, out_channels) if out_rate != stream_rate else None
    sink = open_sink(output, out_rate, out_channels, fmt, device, playout_s)
    listener = Listener(sink, out_channels, gain_db, opus_decoder=opus,
                        resampler=resampler, rate=stream_rate)

    freq = getattr(status, "frequency", None) or channel.frequency
    preset = getattr(status, "preset", None) or channel.preset
    say(f"SSRC {ssrc}: {freq / 1e6:.6f} MHz {preset}, "
        f"{stream_rate} Hz x{out_channels}, encoding {info['encoding']}"
        + (f" -> {out_rate} Hz" if resampler else ""))
    hint = player_hint(output, fmt, out_rate, out_channels)
    if hint:
        say(hint)

    stream = RadiodStream(
        channel,
        on_samples=listener.on_payloads if opus else listener.on_samples,
        samples_per_packet=max(1, int(round(info["rate"] * BLOCK_SEC))),
        deliver_interval_packets=1,
        raw_payloads=opus is not None,
    )
    tty = hasattr(err, "isatty") and err.isatty()
    stream.start()
    t0 = time.monotonic()
    try:
        while seconds is None or time.monotonic() - t0 < seconds:
            remaining = seconds - (time.monotonic() - t0) if seconds else 1.0
            if listener.closed.wait(timeout=max(0.0, min(1.0, remaining))):
                say("output closed; stopping")
                break
            if not quiet:
                extra = ""
                if isinstance(sink, SoundDeviceSink):
                    extra = f"  underflows {sink.buffer.underflows}"
                line = listener.stats.line(stream_rate, extra)
                print(("\r" + line) if tty else line, end="" if tty else "\n",
                      file=err, flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        stream.stop()
        sink.close()
        if tty and not quiet:
            print(file=err)
        if listener.closed.is_set() and output == "-":
            # Python flushes stdout again at exit; with the reader gone that
            # raises.  Point fd 1 at /dev/null so the exit stays quiet.
            import os
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            os.close(devnull)
    if listener.stats.frames == 0:
        say("no audio arrived: is this host on the stream's multicast network?")
        return 1
    return 0
