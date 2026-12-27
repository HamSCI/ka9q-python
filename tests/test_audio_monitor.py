"""ka9q monitor: packets to sessions, sessions to a mix, the command, the screen.

No radiod and no sound card.  The packet logic runs on hand-made packets; one
group of tests sends real multicast over loopback; the screen runs under
Textual's test pilot.
"""

import asyncio
import io
import math
import socket
import struct
import time
import wave

import numpy as np
import pytest

pytest.importorskip("soxr")

from ka9q import audio_monitor as A  # noqa: E402
from ka9q.cli import build_parser  # noqa: E402
from ka9q.control import (encode_double, encode_eol, encode_int,  # noqa: E402
                          encode_socket, encode_string)
from ka9q.listen import ListenError  # noqa: E402
from ka9q.rtp_recorder import parse_rtp_header  # noqa: E402
from ka9q.types import DemodType, Encoding, StatusType  # noqa: E402

STATUS_GROUP = "239.99.1.1"
GROUP = "239.99.1.2"
OTHER = "239.99.1.3"
SRC = "127.0.0.1"
RATE = 12000
N = 240                       # 20 ms at 12 kHz


def status(ssrc, hz=10e6, group=GROUP, port=5004, encoding=Encoding.F32LE, rate=RATE,
           channels=1, demod=DemodType.LINEAR_DEMOD, preset="am", own=STATUS_GROUP):
    b = bytearray([0])
    encode_int(b, StatusType.OUTPUT_SSRC, ssrc)
    encode_double(b, StatusType.RADIO_FREQUENCY, hz)
    encode_socket(b, StatusType.OUTPUT_DATA_DEST_SOCKET, group, port)
    encode_socket(b, StatusType.STATUS_DEST_SOCKET, own, 5006)
    encode_int(b, StatusType.OUTPUT_ENCODING, int(encoding))
    encode_int(b, StatusType.OUTPUT_SAMPRATE, rate)
    encode_int(b, StatusType.OUTPUT_CHANNELS, channels)
    encode_int(b, StatusType.DEMOD_TYPE, int(demod))
    encode_string(b, StatusType.PRESET, preset)
    encode_eol(b)
    return bytes(b)


def rtp(ssrc, seq, ts, payload=b"", pt=97, first=0x80, extra=b""):
    return struct.pack("!BBHII", first, pt, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc) \
        + extra + payload


def tone(hz, n=N, start=0, amp=0.1, rate=RATE):
    t = np.arange(start, start + n) / rate
    return (amp * np.sin(2 * np.pi * hz * t)).astype("<f4").tobytes()


def by_host(**kw):
    kw.setdefault("start_muted", False)
    m = A.AudioMonitor(STATUS_GROUP, **kw)
    m._join = lambda group, port: m._audio.setdefault((group, port), FakeSock())
    m._selector.close()
    m._selector = FakeSelector()
    return m


class FakeSock:
    closed = False

    def close(self):
        self.closed = True


class FakeSelector:
    def unregister(self, _):
        pass


def feed(m, ssrc, count, seq=0, ts=0, hz=1000.0, group=GROUP, amp=0.1):
    for i in range(count):
        m.on_audio(rtp(ssrc, seq + i, ts + i * N, tone(hz, start=ts + i * N, amp=amp)),
                   SRC, (group, 5004), time.monotonic())


def only(m):
    (s,) = m.sessions.values()
    return s


def amplitude(x, hz, rate=A.MIX_RATE):
    t = np.arange(len(x)) / rate
    return 2 * abs(np.mean(x * np.exp(-2j * np.pi * hz * t)))


# --- parsing ---------------------------------------------------------------

def test_payload_skips_csrc_extension_and_padding():
    data = rtp(1, 0, 0, first=0x80 | 0x20 | 0x10 | 2,
               extra=b"CCCCDDDD" + struct.pack("!HH", 0xBEDE, 1) + b"xxxx",
               payload=b"audio" + b"\0\0\x03")
    assert A.rtp_payload(data, parse_rtp_header(data)) == b"audio"


def test_payload_of_a_truncated_packet_is_empty():
    for data in (rtp(1, 0, 0, first=0x90), rtp(1, 0, 0, first=0x8F),
                 rtp(1, 0, 0, first=0xA0, payload=b"\xff")):
        assert A.rtp_payload(data, parse_rtp_header(data)) == b""


def test_labels_read_both_forms_and_skip_the_rest(tmp_path):
    f = tmp_path / "id.txt"
    f.write_text("# comment\n146.970M 123.0 Tone Repeater\n145000000 Plain\n"
                 "10M 73\n131.550 MHz = ACARS\n5000 kHz=WWV 5\nnonsense\nx = y\n")
    assert A.load_labels(f) == {146970000: "Tone Repeater", 145000000: "Plain",
                                10000000: "73", 131550000: "ACARS", 5000000: "WWV 5"}


@pytest.mark.parametrize("bad", ["10.0.0.1", "239.1.2.3:x", "239.1.2.3:0", "239.1.2.3:70000"])
def test_a_bad_group_is_refused(bad):
    with pytest.raises(ValueError):
        A.AudioMonitor(groups=[bad])


# --- one session -----------------------------------------------------------

def test_a_stream_plays_at_its_own_pitch_centred():
    m = by_host(gain_db=0.0)
    m.on_status(status(1), SRC, STATUS_GROUP, time.monotonic())
    feed(m, 1, 40)
    m.read(4800)                                   # past the resampler's start
    out = m.read(14400)
    assert amplitude(out[:, 0], 1000) == pytest.approx(0.1, rel=0.03)
    assert np.array_equal(out[:, 0], out[:, 1])


def test_iq_goes_i_left_q_right():
    m = by_host(gain_db=0.0)
    m.on_status(status(1, channels=2, preset="iq", rate=48000), SRC, STATUS_GROUP, 0)
    iq = np.tile(np.array([0.5, -0.25], "<f4"), 960).tobytes()
    for i in range(10):
        m.on_audio(rtp(1, i, i * 960, iq), SRC, (GROUP, 5004), time.monotonic())
    assert np.allclose(m.read(960), [0.5, -0.25])


def test_opus_needs_no_status():
    opuslib = pytest.importorskip("opuslib")
    enc = opuslib.Encoder(48000, 1, "audio")
    m = by_host(gain_db=0.0)
    m._fixed = [(GROUP, 5004)]
    t = np.arange(960 * 30) / 48000
    pcm = (8000 * np.sin(2 * np.pi * 1000 * t)).astype("<i2")
    for i in range(30):
        m.on_audio(rtp(5, i, i * 960, enc.encode(pcm[i * 960:(i + 1) * 960].tobytes(), 960),
                       pt=A.OPUS_PT), SRC, (GROUP, 5004), time.monotonic())
    m.read(9600)
    assert amplitude(m.read(9600)[:, 0], 1000) == pytest.approx(8000 / 32768, rel=0.1)


def test_a_group_stream_waits_for_status_then_plays():
    m = by_host()
    m._fixed = [(GROUP, 5004)]
    feed(m, 1, 5)
    assert only(m).buffer is None and only(m).packets == 5
    m.on_status(status(1), SRC, GROUP, time.monotonic())
    feed(m, 1, 5, seq=5, ts=5 * N)
    assert only(m).buffer is not None


@pytest.mark.parametrize("kw, why", [
    (dict(demod=DemodType.SPECT2_DEMOD), "spectrum"),
    (dict(encoding=Encoding.AX25), "AX.25")])
def test_streams_without_audio_say_so_and_never_play(kw, why):
    m = by_host()
    m.on_status(status(1, **kw), SRC, STATUS_GROUP, 0)
    feed(m, 1, 10)
    assert why in only(m).error and only(m).buffer is None and m.joined == []


def test_lost_packets_leave_silence_of_the_same_length():
    m = by_host(gain_db=0.0)
    m.on_status(status(1, rate=48000), SRC, STATUS_GROUP, 0)
    ones = np.ones(960, "<f4").tobytes()
    for i in (0, 1, 2, 3, 4, 7, 8):                # 5 and 6 never come
        m.on_audio(rtp(1, i, i * 960, ones), SRC, (GROUP, 5004), time.monotonic())
    x = m.read(9 * 960)[:, 0]
    assert x[:4800].all() and not x[4800:6720].any() and x[6720:].all()
    assert only(m).lost == 2


def test_late_and_repeated_packets_are_dropped():
    m = by_host()
    m.on_status(status(1), SRC, STATUS_GROUP, 0)
    feed(m, 1, 10)
    queued = only(m).buffer.queued
    feed(m, 1, 3, seq=7, ts=7 * N)
    assert only(m).late == 3 and only(m).buffer.queued == queued


def test_a_sender_that_restarts_its_count_is_heard_again():
    m = by_host()
    m.on_status(status(1), SRC, STATUS_GROUP, 0)
    feed(m, 1, 10, seq=40000, ts=10**9)
    feed(m, 1, 30, seq=20000, ts=0)
    s = only(m)
    assert s.late == A.RESTART_RUN and s.buffer.primed


def test_count_and_timestamp_wrap_without_loss():
    m = by_host()
    m.on_status(status(1), SRC, STATUS_GROUP, 0)
    feed(m, 1, 20, seq=65530, ts=2**32 - 5 * N)
    s = only(m)
    assert (s.lost, s.late) == (0, 0) and s.queued_s > 0.3


def test_a_squelch_pause_adds_no_silence_and_drops_an_unplayed_scrap():
    m = by_host(gain_db=0.0)
    m.on_status(status(1, rate=48000), SRC, STATUS_GROUP, 0)

    def send(value, i, ts):
        m.on_audio(rtp(1, i, ts, np.full(960, value, "<f4").tobytes()), SRC,
                   (GROUP, 5004), time.monotonic())
    for i in range(2):
        send(0.9, i, i * 960)                      # 40 ms: too short to start
    for i in range(5):
        send(0.1, 2 + i, 480000 + i * 960)         # ten seconds later
    x = m.read(4800)[:, 0]
    assert np.allclose(x, 0.1) and only(m).lost == 0


def test_a_changed_format_takes_effect():
    m = by_host(gain_db=0.0)
    m.on_status(status(1), SRC, STATUS_GROUP, 0)
    feed(m, 1, 10)
    m.on_status(status(1, encoding=Encoding.S16BE, rate=48000), SRC, STATUS_GROUP, 0)
    for i in range(10):
        m.on_audio(rtp(1, 10 + i, i * 960, np.full(960, 16384, ">i2").tobytes()), SRC,
                   (GROUP, 5004), time.monotonic())
    assert np.allclose(m.read(960), 0.5)


def test_a_nan_payload_does_not_poison_the_mix():
    m = by_host()
    m.on_status(status(1), SRC, STATUS_GROUP, 0)
    m.on_audio(rtp(1, 0, 0, np.full(N, np.nan, "<f4").tobytes()), SRC, (GROUP, 5004), 0)
    feed(m, 1, 20, seq=1, ts=N)
    out = m.read(9600)
    assert np.isfinite(out).all() and out.any()


# --- mixing ----------------------------------------------------------------

def test_two_streams_mix_with_their_own_volume_and_pan():
    m = by_host(gain_db=0.0)
    for ssrc in (1, 2):
        m.on_status(status(ssrc), SRC, STATUS_GROUP, 0)
    feed(m, 1, 40, hz=1000)
    feed(m, 2, 40, hz=2000)
    a, b = m.sessions.values()
    a.pan, b.pan, b.volume_db = -1.0, 1.0, -6.0
    m.read(4800)
    out = m.read(14400)
    assert amplitude(out[:, 0], 1000) == pytest.approx(0.1, rel=0.03)
    assert amplitude(out[:, 1], 2000) == pytest.approx(0.0501, rel=0.03)
    assert amplitude(out[:, 0], 2000) < 1e-4 and amplitude(out[:, 1], 1000) < 1e-4


def test_a_loud_mix_clips_and_counts():
    m = by_host(gain_db=40.0)
    m.on_status(status(1), SRC, STATUS_GROUP, 0)
    feed(m, 1, 20)
    out = m.read(9600)
    assert np.abs(out).max() == 1.0 and m.clipped > 0


def test_quiet_streams_come_up_to_listening_level():
    m = by_host()
    m.on_status(status(1), SRC, STATUS_GROUP, 0)
    feed(m, 1, 40, amp=1e-5)
    m.read(4800)
    rms = math.sqrt(np.mean(m.read(9600)[:, 0] ** 2))
    assert 20 * math.log10(rms) == pytest.approx(-20, abs=1)


# --- joining only what plays -----------------------------------------------

def test_a_radiod_lists_everything_and_joins_only_what_plays():
    m = by_host(start_muted=None)
    m.on_status(status(1, group=GROUP), SRC, STATUS_GROUP, 0)
    m.on_status(status(2, group=OTHER), SRC, STATUS_GROUP, 0)
    a, b = m.sessions.values()
    assert a.muted and b.muted and m.joined == []
    m.mute(b, False)
    assert m.joined == [(OTHER, 5004)]
    sock = m._audio[OTHER, 5004]
    m.mute(b)
    assert m.joined == [] and sock.closed


def test_deleting_the_last_playing_stream_leaves_its_group():
    m = by_host()
    m.on_status(status(1), SRC, STATUS_GROUP, 0)
    assert m.joined == [(GROUP, 5004)]
    m.delete(only(m))
    assert m.joined == [] and not m.sessions


def test_another_radiods_status_is_ignored():
    m = by_host()
    m.on_status(status(1, own="239.9.9.9"), SRC, STATUS_GROUP, 0)
    assert not m.sessions


def test_a_command_to_radiod_is_not_status():
    m = by_host()
    m.on_status(b"\x01" + status(1)[1:], SRC, STATUS_GROUP, 0)
    assert not m.sessions


def test_play_picks_once_so_a_later_mute_holds():
    m = by_host(start_muted=True)
    m.play_filter = A.choose_sessions([10e6], [])
    m.on_status(status(1, hz=10e6), SRC, STATUS_GROUP, 0)
    m.on_status(status(2, hz=5e6), SRC, STATUS_GROUP, 0)
    a, b = m.sessions.values()
    assert (a.muted, b.muted) == (False, True)
    m.mute(a)
    m.on_status(status(1, hz=10e6), SRC, STATUS_GROUP, 0)
    assert a.muted


def test_a_silent_unannounced_stream_is_forgotten():
    m = by_host()
    now = time.monotonic()
    m.on_status(status(1), SRC, STATUS_GROUP, now)
    m._forget(now + A.FORGET_SEC - 1)
    assert m.sessions
    m._forget(now + A.FORGET_SEC + 1)
    assert not m.sessions


# --- real multicast over loopback ------------------------------------------

@pytest.fixture
def sender():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 0)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(SRC))
        s.sendto(b"", (GROUP, 5999))
    except OSError as exc:
        pytest.skip(f"no loopback multicast here: {exc}")
    yield s
    s.close()


def wait_for(what, seconds=3.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if what():
            return True
        time.sleep(0.01)
    return False


def test_over_the_network_unmuting_starts_the_audio_and_muting_ends_it(sender):
    with A.AudioMonitor(STATUS_GROUP, interface=SRC) as m:
        sender.sendto(status(1), (STATUS_GROUP, 5006))
        assert wait_for(lambda: m.sessions)
        s = only(m)

        def send(seq):
            for i in range(seq, seq + 10):
                sender.sendto(rtp(1, i, i * N, tone(1000, start=i * N)), (GROUP, 5004))
        send(0)
        time.sleep(0.2)
        assert s.packets == 0                      # muted: never joined
        m.mute(s, False)
        send(10)
        assert wait_for(lambda: s.packets == 10)
        assert m.read(960).any()
        m.mute(s)
        send(20)
        time.sleep(0.2)
        assert s.packets == 10
    assert m.joined == []


def test_a_radiod_is_asked_for_status_and_only_that(sender):
    radiod = A.open_group_socket(STATUS_GROUP, 5006, SRC)
    try:
        with A.AudioMonitor(STATUS_GROUP, interface=SRC):
            heard = []

            def got():
                try:
                    heard.append(radiod.recv(2000))
                except BlockingIOError:
                    pass
                return heard
            assert wait_for(got)
    finally:
        radiod.close()
    p = heard[0]
    # command; tag of 1 to 4 bytes; OUTPUT_SSRC = every channel; end
    assert p[:2] == b"\x01\x01" and 1 <= p[2] <= 4
    assert p[3 + p[2]:] == bytes([18, 4]) + b"\xff" * 4 + b"\0"


def test_a_group_monitor_sends_nothing(sender):
    with A.AudioMonitor(groups=[GROUP], interface=SRC) as m:
        assert m._poll_sock is None


def test_over_the_network_a_group_plays_and_a_second_monitor_hears_it_too(sender):
    with A.AudioMonitor(groups=[GROUP], interface=SRC) as a, \
            A.AudioMonitor(groups=[GROUP], interface=SRC) as b:
        sender.sendto(status(1), (GROUP, 5006))
        assert wait_for(lambda: a.sessions and b.sessions)
        for i in range(10):
            sender.sendto(rtp(1, i, i * N, tone(1000, start=i * N)), (GROUP, 5004))
        assert wait_for(lambda: only(a).packets == 10 and only(b).packets == 10)


# --- the command -----------------------------------------------------------

def test_the_command_writes_a_wav_in_real_time(sender, tmp_path):
    import threading
    stop = threading.Event()

    def send():
        i = 0
        while not stop.wait(0.02):
            if i % 10 == 0:
                sender.sendto(status(1), (STATUS_GROUP, 5006))
            sender.sendto(rtp(1, i, i * N, tone(1000, start=i * N)), (GROUP, 5004))
            i += 1
    t = threading.Thread(target=send)
    t.start()
    path = tmp_path / "mix.wav"
    try:
        code = A.run_monitor(STATUS_GROUP, frequencies=[10e6], output=str(path),
                             seconds=1.5, quiet=True, interface=SRC, err=io.StringIO())
    finally:
        stop.set()
        t.join()
    assert code == 0
    with wave.open(str(path)) as w:
        assert (w.getframerate(), w.getnchannels()) == (48000, 2)
        assert w.getnframes() == pytest.approx(72000, rel=0.15)
        x = np.frombuffer(w.readframes(w.getnframes()), "<i2")
    assert np.abs(x).max() > 1000


def test_without_a_screen_something_must_be_chosen():
    with pytest.raises(ListenError, match="nothing would play"):
        A.run_monitor(STATUS_GROUP, output="-", err=io.StringIO())


def test_a_reader_that_goes_away_ends_the_output():
    class Gone:
        def write(self, _):
            raise BrokenPipeError

        def close(self):
            pass
    pull = A.ClockedPull(by_host(), Gone())
    assert pull.closed.wait(2.0)
    pull.close()


def test_the_parser_takes_groups_and_choices():
    a = build_parser().parse_args(["monitor", "-I", "239.1.1.1", "-I", "239.1.1.2:5010",
                                   "--play", "10M", "--ssrc", "7", "--gain", "auto"])
    assert a.host is None and a.input == ["239.1.1.1", "239.1.1.2:5010"]
    assert a.play == [10e6] and a.ssrc == [7] and a.gain is None


# --- the screen ------------------------------------------------------------

def screen_test(scenario, m):
    pytest.importorskip("textual")
    from ka9q.monitor_tui import MonitorApp

    async def run():
        app = MonitorApp(m)
        async with app.run_test(size=(140, 30)) as pilot:
            app.refresh_rows()
            await pilot.pause()
            await scenario(app, pilot)
    asyncio.run(run())


def three_streams():
    m = by_host(start_muted=None)
    for ssrc, hz in ((1, 10e6), (2, 5e6), (3, 15e6)):
        m.on_status(status(ssrc, hz=hz, group=f"239.99.2.{ssrc}"), SRC, STATUS_GROUP,
                    time.monotonic())
    return m, {s.key.ssrc: s for s in m.sessions.values()}


def test_screen_keys_act_on_the_chosen_stream():
    m, s = three_streams()

    async def scenario(app, pilot):
        assert app.selected() is s[2]              # sorted by frequency
        await pilot.press("space")
        assert not s[2].muted and s[1].muted
        await pilot.press("down", "u", "minus", "minus", "plus", "right", "right", "left")
        assert app.selected() is s[1]
        assert (s[1].muted, s[1].volume_db, s[1].pan) == (False, -1.0, 0.1)
        await pilot.press("shift+right")
        assert s[1].playout_s == pytest.approx(0.11)
        await pilot.press("m")
        assert s[1].muted
        await pilot.press("U")
        assert not any(x.muted for x in s.values())
        await pilot.press("M")
        assert all(x.muted for x in s.values()) and m.joined == []
        await pilot.press("d")
        assert s[1] not in m.sessions.values() and len(m.sessions) == 2
        await pilot.press("A")
        assert m.start_muted is False
    screen_test(scenario, m)


def test_screen_keeps_the_cursor_on_its_stream_when_rows_move():
    m, s = three_streams()

    async def scenario(app, pilot):
        await pilot.press("down")
        assert app.selected() is s[1]
        s[3].last_audio = time.monotonic()
        await pilot.press("s")                     # latest first
        await pilot.pause()
        assert app._order[0].ssrc == 3 and app.selected() is s[1]
        m.on_status(status(4, hz=1e6), SRC, STATUS_GROUP, time.monotonic())
        app.refresh_rows()
        assert app._order[0].ssrc == 3             # sorted once: a new one goes last
        assert app._order[-1].ssrc == 4 and app.selected() is s[1]
    screen_test(scenario, m)


def test_screen_starts_empty_and_takes_keys():
    async def scenario(app, pilot):
        await pilot.press("space", "m", "plus", "d", "R", "M", "h")
        assert app.query_one("#help").has_class("shown")
    screen_test(scenario, by_host())
