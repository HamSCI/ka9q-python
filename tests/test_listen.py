"""ka9q listen: decoding to frames, the playout buffer, sinks, and the CLI.

No radiod and no sound card: the pieces are tested alone, and run_listen
runs against fake discovery, control and stream objects.
"""

import io
import math
import wave
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from ka9q import listen as L
from ka9q.cli import build_parser
from ka9q.discovery import ChannelInfo
from ka9q.status import ChannelStatus
from ka9q.types import DemodType, Encoding

SSRC = 7074


# --- to_frames -------------------------------------------------------------

def test_mono_real_becomes_one_column():
    f = L.to_frames(np.arange(4, dtype=np.float32), 1)
    assert f.shape == (4, 1)


def test_complex_iq_becomes_i_left_q_right():
    f = L.to_frames(np.array([1 + 2j, 3 + 4j], dtype=np.complex64), 2)
    assert f.tolist() == [[1, 2], [3, 4]]


def test_interleaved_stereo_splits_and_drops_odd_tail():
    f = L.to_frames(np.array([1, 2, 3, 4, 5], dtype=np.float32), 2)
    assert f.tolist() == [[1, 2], [3, 4]]


# --- PlayoutBuffer ---------------------------------------------------------

def test_buffer_stays_silent_until_target_then_plays_in_order():
    b = L.PlayoutBuffer(rate=100, channels=1, target_s=0.1, max_s=1.0)  # 10 frames
    b.write(np.arange(1, 6, dtype=np.float32))
    assert not b.read(5).any()            # not primed yet; nothing consumed
    b.write(np.arange(6, 11, dtype=np.float32))
    assert b.read(4)[:, 0].tolist() == [1, 2, 3, 4]
    assert b.queued == 6


def test_buffer_underflow_pads_counts_and_reprimes():
    b = L.PlayoutBuffer(rate=100, channels=1, target_s=0.05, max_s=1.0)  # 5 frames
    b.write(np.ones(5, dtype=np.float32))
    out = b.read(8)
    assert out[:5, 0].tolist() == [1] * 5 and not out[5:].any()
    assert b.underflows == 1
    b.write(np.ones(2, dtype=np.float32))
    assert not b.read(2).any()            # waits for target again


def test_buffer_drops_oldest_beyond_max():
    b = L.PlayoutBuffer(rate=10, channels=1, target_s=0.1, max_s=0.5)  # max 5
    b.write(np.arange(1, 9, dtype=np.float32))
    assert b.overflow_frames == 3
    assert b.read(5)[:, 0].tolist() == [4, 5, 6, 7, 8]


def test_buffer_wraps_around_its_ring():
    b = L.PlayoutBuffer(rate=10, channels=2, target_s=0.1, max_s=0.6)  # max 6
    # Ten write/read rounds of 3 frames walk the start index round the
    # 6-frame ring five times; every read must return exactly what went in.
    for value in range(1, 11):
        b.write(np.full((3, 2), value, dtype=np.float32))
        assert (b.read(3) == value).all()
    assert b.overflow_frames == 0 and b.underflows == 0


# --- sinks -----------------------------------------------------------------

def test_raw_sink_s16le_clips_and_scales():
    fh = io.BytesIO()
    L.RawSink(fh, "s16le").write(np.array([[0.5], [-1.0], [2.0]], dtype=np.float32))
    assert np.frombuffer(fh.getvalue(), "<i2").tolist() == [16384, -32768, 32767]


def test_raw_sink_f32le_passes_floats():
    fh = io.BytesIO()
    L.RawSink(fh, "f32le").write(np.array([[0.25, -0.25]], dtype=np.float32))
    assert np.frombuffer(fh.getvalue(), "<f4").tolist() == [0.25, -0.25]


def test_raw_sink_rejects_unknown_format():
    with pytest.raises(ValueError):
        L.RawSink(io.BytesIO(), "s24le")


def test_wav_sink_writes_a_readable_file(tmp_path):
    p = tmp_path / "x.wav"
    s = L.WavSink(str(p), 12000, 2)
    s.write(np.zeros((240, 2), dtype=np.float32))
    s.close()
    with wave.open(str(p)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getnframes()) == (12000, 2, 240)


def test_open_sink_picks_by_destination(tmp_path):
    assert isinstance(L.open_sink("-", 12000, 1, stdout=io.BytesIO()), L.RawSink)
    assert isinstance(L.open_sink(str(tmp_path / "a.WAV"), 12000, 1), L.WavSink)
    assert isinstance(L.open_sink(str(tmp_path / "a.pcm"), 12000, 1), L.RawSink)


def test_player_hint_matches_the_format():
    assert "S16_LE -r 12000 -c 1" in L.player_hint("-", "s16le", 12000, 1)
    assert "FLOAT_LE" in L.player_hint("-", "f32le", 48000, 2)
    assert L.player_hint("x.wav", "s16le", 12000, 1) == ""


# --- Listener --------------------------------------------------------------

class _Collect:
    def __init__(self):
        self.frames = []

    def write(self, f):
        self.frames.append(np.array(f))

    def close(self):
        pass


def test_listener_applies_fixed_gain_and_reports_input_level():
    sink = _Collect()
    lis = L.Listener(sink, channels=1, gain_db=6.0206)
    lis.on_samples(np.full(240, 0.25, dtype=np.float32),
                   SimpleNamespace(total_gap_events=2))
    assert np.allclose(sink.frames[0], 0.5, atol=1e-4)
    assert lis.stats.frames == 240
    assert lis.stats.gap_events == 2
    assert abs(lis.stats.level_dbfs - 20 * math.log10(0.25)) < 0.01   # before gain
    assert abs(lis.stats.gain_db - 6.0206) < 1e-6


def test_auto_gain_lifts_a_fleet_level_stream_to_listening_level():
    # -98 dBFS noise, as the 160 m channel on AC0G-ND delivered it.
    rng = np.random.default_rng(1)
    sink = _Collect()
    lis = L.Listener(sink, channels=1, gain_db=None, rate=12000)
    for _ in range(50):
        block = (rng.standard_normal(240) * 10 ** (-98 / 20)).astype(np.float32)
        lis.on_samples(block, SimpleNamespace(total_gap_events=0))
    out = np.concatenate(sink.frames)[-2400:]
    level = 20 * math.log10(np.sqrt(np.mean(out.astype(np.float64) ** 2)))
    assert -26 < level < -14
    assert np.max(np.abs(out)) <= 1.0


def test_auto_gain_cuts_at_once_on_a_loud_block_and_rises_slowly():
    ag = L.AutoGain(target_dbfs=-20, rise_db_per_s=6, ceiling=0.9)
    assert abs(ag.gain_for(rms=1e-4, peak=3e-4, seconds=0.02) - 60) < 1e-9
    # A block 40 dB louder: gain drops in one step, and its peak stays under the ceiling.
    g = ag.gain_for(rms=1e-2, peak=0.5, seconds=0.02)
    assert g <= 20 * math.log10(0.9 / 0.5) + 1e-9
    # Quiet again: gain climbs by at most 6 dB/s.
    g2 = ag.gain_for(rms=1e-4, peak=3e-4, seconds=1.0)
    assert abs(g2 - (g + 6)) < 1e-9


def test_cli_gain_defaults_to_auto_and_takes_numbers():
    assert build_parser().parse_args(["listen", "h", "--ssrc", "1"]).gain is None
    assert build_parser().parse_args(["listen", "h", "--ssrc", "1", "--gain", "auto"]).gain is None
    assert build_parser().parse_args(["listen", "h", "--ssrc", "1", "--gain", "12"]).gain == 12.0


def test_listener_decodes_opus_payloads_through_the_decoder():
    dec = MagicMock()
    dec.channels = 1
    dec.decode.return_value = np.zeros(240, dtype=np.float32)
    sink = _Collect()
    lis = L.Listener(sink, channels=1, opus_decoder=dec)
    lis.on_payloads([b"a", b"b"], SimpleNamespace(total_gap_events=0))
    assert dec.decode.call_count == 2
    assert lis.stats.packets == 2 and lis.stats.frames == 480


# --- channel checks --------------------------------------------------------

def _channel(**kw):
    base = dict(ssrc=SSRC, preset="usb", sample_rate=12000, frequency=14.074e6,
                snr=0.0, multicast_address="239.1.2.3", port=5004,
                encoding=int(Encoding.F32LE))
    base.update(kw)
    return ChannelInfo(**base)


def test_status_overrides_discovery():
    st = ChannelStatus(ssrc=SSRC)
    st.output_encoding, st.output_channels, st.output_samprate = int(Encoding.OPUS), 2, 48000
    info = L.describe_channel(_channel(), st)
    assert info == {"encoding": int(Encoding.OPUS), "channels": 2,
                    "demod_type": None, "rate": 48000}


def test_spectrum_and_ax25_channels_are_refused():
    with pytest.raises(L.ListenError):
        L.check_listenable({"demod_type": int(DemodType.SPECT_DEMOD), "encoding": 4})
    with pytest.raises(L.ListenError):
        L.check_listenable({"demod_type": None, "encoding": int(Encoding.AX25)})


# --- run_listen end to end, faked ------------------------------------------

class _FakeStream:
    """Stands in for RadiodStream: delivers three packets at start()."""
    made = []

    def __init__(self, channel, on_samples, samples_per_packet,
                 deliver_interval_packets, raw_payloads):
        self.on_samples = on_samples
        self.spp = samples_per_packet
        self.raw = raw_payloads
        _FakeStream.made.append(self)

    def start(self):
        q = SimpleNamespace(total_gap_events=0)
        for _ in range(3):
            self.on_samples(np.full(self.spp, 0.1, dtype=np.float32), q)

    def stop(self):
        pass


def _patch(monkeypatch, channels_map, status=None):
    import ka9q.control as control_mod
    import ka9q.discovery as disc_mod
    import ka9q.stream as stream_mod
    monkeypatch.setattr(disc_mod, "discover_channels",
                        lambda host, listen_duration, interface: channels_map)
    ctl = MagicMock()
    ctl.__enter__.return_value = ctl
    if status is None:
        ctl.poll_status.side_effect = TimeoutError("no status")
    else:
        ctl.poll_status.return_value = status
    monkeypatch.setattr(control_mod, "RadiodControl", lambda *a, **k: ctl)
    _FakeStream.made = []
    monkeypatch.setattr(stream_mod, "RadiodStream", _FakeStream)


def test_run_listen_writes_raw_pcm_and_tells_how_to_play(monkeypatch, tmp_path):
    _patch(monkeypatch, {SSRC: _channel()})
    out, err = tmp_path / "a.pcm", io.StringIO()
    rc = L.run_listen("radiod.local", SSRC, output=str(out), seconds=0.01,
                      gain_db=0.0, err=err)
    assert rc == 0
    pcm = np.frombuffer(out.read_bytes(), "<i2")
    assert len(pcm) == 3 * 240 and (pcm == 3277).all()
    assert _FakeStream.made[0].spp == 240        # 12 kHz x 20 ms
    assert "14.074000 MHz usb" in err.getvalue()


def test_run_listen_names_the_ssrcs_it_found(monkeypatch):
    _patch(monkeypatch, {1: _channel(ssrc=1), 2: _channel(ssrc=2)})
    with pytest.raises(L.ListenError, match="found: 1, 2"):
        L.run_listen("radiod.local", SSRC, output="-", seconds=0.01, err=io.StringIO())


def test_run_listen_reports_silence(monkeypatch, tmp_path):
    class _Silent(_FakeStream):
        def start(self):
            pass
    _patch(monkeypatch, {SSRC: _channel()})
    import ka9q.stream as stream_mod
    monkeypatch.setattr(stream_mod, "RadiodStream", _Silent)
    err = io.StringIO()
    rc = L.run_listen("radiod.local", SSRC, output=str(tmp_path / "x.wav"),
                      seconds=0.01, err=err)
    assert rc == 1 and "no audio arrived" in err.getvalue()


def test_run_listen_uses_raw_payloads_for_opus(monkeypatch, tmp_path):
    st = ChannelStatus(ssrc=SSRC)
    st.output_encoding, st.output_channels, st.output_samprate = int(Encoding.OPUS), 1, 48000
    _patch(monkeypatch, {SSRC: _channel()}, status=st)
    import ka9q.stream as stream_mod
    dec = MagicMock()
    dec.channels = 1
    dec.decode.return_value = np.zeros(960, dtype=np.float32)
    made = {}

    def fake_decoder(sample_rate, channels):
        made["args"] = (sample_rate, channels)
        return dec
    monkeypatch.setattr(stream_mod, "OpusDecoder", fake_decoder)

    class _OpusStream(_FakeStream):
        def start(self):
            self.on_samples([b"x"], SimpleNamespace(total_gap_events=0))
    monkeypatch.setattr(stream_mod, "RadiodStream", _OpusStream)
    rc = L.run_listen("radiod.local", SSRC, output=str(tmp_path / "o.wav"),
                      seconds=0.01, err=io.StringIO())
    assert rc == 0
    assert made["args"] == (48000, 1)
    assert _OpusStream.made[0].raw is True


# --- CLI -------------------------------------------------------------------

def test_cli_parses_listen():
    a = build_parser().parse_args(["listen", "hf.local", "--ssrc", "5", "-o", "-",
                                   "--format", "f32le", "--gain", "-3"])
    assert (a.host, a.ssrc, a.output, a.format, a.gain) == ("hf.local", 5, "-", "f32le", -3.0)
    assert a.func.__name__ == "cmd_listen"


def test_a_closed_pipe_stops_listen_instead_of_failing_every_packet():
    class _Gone:
        writes = 0

        def write(self, f):
            _Gone.writes += 1
            raise BrokenPipeError

        def close(self):
            pass
    lis = L.Listener(_Gone(), channels=1, gain_db=0.0)
    q = SimpleNamespace(total_gap_events=0)
    for _ in range(5):
        lis.on_samples(np.zeros(240, dtype=np.float32), q)
    assert lis.closed.is_set()
    assert _Gone.writes == 1          # later packets are dropped, not retried


def test_run_listen_ends_when_the_reader_goes(monkeypatch, tmp_path):
    _patch(monkeypatch, {SSRC: _channel()})
    import time as _time

    class _BrokenFile(io.BytesIO):
        def write(self, b):
            raise BrokenPipeError
    monkeypatch.setattr(L, "open_sink",
                        lambda *a, **k: L.RawSink(_BrokenFile(), "s16le"))
    err = io.StringIO()
    t0 = _time.monotonic()
    L.run_listen("radiod.local", SSRC, output=str(tmp_path / "p.pcm"),
                 seconds=30, err=err)
    assert _time.monotonic() - t0 < 5
    assert "output closed" in err.getvalue()
