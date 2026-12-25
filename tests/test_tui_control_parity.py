"""The TUI's keys and the ``ka9q set`` verbs against ka9q-radio's ``control``.

ka9q-radio's ncurses ``control`` (control.c process_keyboard) defines what
each letter does.  The TUI promises the same letter does the same thing,
so these tests pin that table, the verbs behind it, and the two library
setters the parity work changed (set_pll, set_filter2).  No radiod is
needed: the TUI runs headless under Textual's test pilot against a fake
RadiodControl.
"""

import asyncio
import threading
import time
from unittest.mock import MagicMock

import pytest

from ka9q.cli import SET_VERBS
from ka9q.control import RadiodControl, StatusType, decode_int
from ka9q.status import ChannelStatus

textual = pytest.importorskip("textual")
import textual.widgets  # noqa: E402
from ka9q import tui  # noqa: E402

SSRC = 14074


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _bare_control() -> RadiodControl:
    """A RadiodControl that touches no network (as in test_filter_edges)."""
    c = RadiodControl.__new__(RadiodControl)
    c.status_address = "test.local"
    c.socket = MagicMock()
    c.dest_addr = ("239.1.2.3", 5006)
    c._socket_lock = threading.RLock()
    c.max_commands_per_sec = 100
    c._command_count = 0
    c._command_window_start = time.time()
    c._rate_limit_lock = threading.Lock()
    c.metrics = MagicMock()
    c.client_id = "unit-test"
    return c


def _tags(control: RadiodControl, call) -> dict:
    """Run ``call(control)`` and return {tag: value bytes} of the one packet sent."""
    sent = []
    control.send_command = MagicMock(side_effect=lambda buf: sent.append(bytes(buf)))
    call(control)
    assert len(sent) == 1
    buf, out, cp = sent[0], {}, 1
    while cp < len(buf):
        t = buf[cp]
        cp += 1
        if t == StatusType.EOL:
            break
        n = buf[cp]
        cp += 1
        out[t] = buf[cp:cp + n]
        cp += n
    return out


def _binding_map() -> dict:
    """key -> action string, one entry per key of comma-joined bindings."""
    m = {}
    for b in tui.Ka9qApp.BINDINGS:
        for key in b.key.split(","):
            m[key] = b.action
    return m


class _FakeWorker:
    def __init__(self, *a, **k):
        pass

    def start(self):
        pass

    def stop(self):
        pass


def _status(**kw) -> ChannelStatus:
    st = ChannelStatus(ssrc=SSRC)
    for k, v in kw.items():
        setattr(st, k, v)
    return st


def _drive(monkeypatch, keys, status=None, step=None):
    """Run the TUI headless, press ``keys``, return the fake control."""
    fake = MagicMock(name="RadiodControl")
    fake.poll_status.side_effect = Exception("no radiod in tests")
    monkeypatch.setattr(tui, "RadiodControl", lambda *a, **k: fake)
    monkeypatch.setattr(tui, "_StatusWorker", _FakeWorker)

    async def run():
        app = tui.Ka9qApp("test.local", ssrc=SSRC)
        async with app.run_test() as pilot:
            if step is not None:
                app._step = step
            if status is not None:
                app.status = status
            await pilot.pause()
            for k in keys:
                await pilot.press(k)
            await pilot.pause()

    asyncio.run(run())
    return fake


# ---------------------------------------------------------------------------
# the key table
# ---------------------------------------------------------------------------

# Every one-letter command of control.c, with the verb its TUI key sends.
CONTROL_KEYS = {
    "f": "frequency", "p": "preset", "m": "preset", "S": "sample-rate",
    "s": "squelch-open", "t": "lifetime", "T": "agc-hangtime", "P": "pll-bw",
    "L": "agc-threshold", "R": "agc-recovery", "H": "headroom", "G": "rf-gain",
    "A": "rf-atten", "g": "gain", "a": "spectrum-avg", "b": "opus-bitrate",
    "B": "max-delay", "C": "crossover", "k": "spectrum-shape",
    "w": "spectrum-shape", "K": "filter2-beta", "W": "window",
    "v": "spectrum-overlap", "o": "options", "O": "aux-option",
    "u": "status-interval", "e": "encoding", "F": "filter2", "D": "destination",
}


@pytest.mark.parametrize("key,verb", sorted(CONTROL_KEYS.items()))
def test_letter_sends_what_control_sends(key, verb):
    assert _binding_map()[key].startswith(f"prompt('{verb}'")


def test_keys_that_used_to_clash_now_match_control():
    m = _binding_map()
    assert m["x"] == "toggle_opus_dtx"          # was FM threshold extension
    assert "lifetime" in m["t"]                  # was PL tone
    assert "spectrum-overlap" in m["v"]          # was envelope
    assert "destination" in m["D"]               # was demod type
    assert "filter2-beta" in m["K"]              # was channel-filter β


def test_displaced_commands_moved_to_letters_control_leaves_free():
    m = _binding_map()
    for key, frag in {"c": "pl-tone", "d": "demod-type", "J": "kaiser-beta",
                      "E": "toggle_envelope", "X": "toggle_threshold_extend",
                      "i": "toggle_isb"}.items():
        assert frag in m[key]
        assert key not in CONTROL_KEYS


def test_every_prompt_key_names_a_known_verb():
    for action in _binding_map().values():
        if action.startswith("prompt('"):
            assert action.split("'")[1] in SET_VERBS


# ---------------------------------------------------------------------------
# the verbs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,call", [
    ("mono", ("set_output_channels", (SSRC, 1), {})),
    ("!mono", ("set_output_channels", (SSRC, 2), {})),
    ("stereo", ("set_output_channels", (SSRC, 2), {})),
    ("isb", ("set_independent_sideband", (SSRC, True), {})),
    ("!pll", ("set_pll", (SSRC,), {"enable": False})),
    ("square", ("set_pll", (SSRC,), {"enable": True, "square": True})),
    ("!square", ("set_pll", (SSRC,), {"square": False})),
    ("!agc", ("set_agc", (SSRC, False), {})),
])
def test_options_verb_follows_control(text, call):
    c = MagicMock()
    SET_VERBS["options"](c, SSRC, text)
    name, args, kwargs = call
    getattr(c, name).assert_called_once_with(*args, **kwargs)


def test_options_verb_rejects_text_without_a_keyword():
    with pytest.raises(ValueError):
        SET_VERBS["options"](MagicMock(), SSRC, "bogus")


def test_aux_option_sets_and_clears_one_bit():
    c = MagicMock()
    SET_VERBS["aux-option"](c, SSRC, "5")
    c.set_options.assert_called_once_with(SSRC, set_bits=32)
    c = MagicMock()
    SET_VERBS["aux-option"](c, SSRC, "!63")
    c.set_options.assert_called_once_with(SSRC, clear_bits=1 << 63)
    with pytest.raises(ValueError):
        SET_VERBS["aux-option"](MagicMock(), SSRC, "64")


def test_pll_bw_leaves_the_pll_switch_alone():
    c = MagicMock()
    SET_VERBS["pll-bw"](c, SSRC, "20")
    c.set_pll.assert_called_once_with(SSRC, bandwidth_hz=20.0)


# ---------------------------------------------------------------------------
# the library setters
# ---------------------------------------------------------------------------

def test_set_pll_square_false_sends_square_off_and_nothing_else():
    tags = _tags(_bare_control(), lambda c: c.set_pll(SSRC, square=False))
    assert StatusType.PLL_SQUARE in tags
    assert decode_int(tags[StatusType.PLL_SQUARE], len(tags[StatusType.PLL_SQUARE])) == 0
    assert StatusType.PLL_ENABLE not in tags


def test_set_pll_bandwidth_alone_sends_no_enable():
    tags = _tags(_bare_control(), lambda c: c.set_pll(SSRC, bandwidth_hz=20.0))
    assert StatusType.PLL_BW in tags
    assert StatusType.PLL_ENABLE not in tags


def test_set_pll_with_nothing_to_send_is_refused():
    with pytest.raises(Exception):
        _bare_control().set_pll(SSRC)


def test_set_filter2_beta_alone_leaves_blocksize():
    tags = _tags(_bare_control(), lambda c: c.set_filter2(SSRC, kaiser_beta=5.0))
    assert StatusType.FILTER2_KAISER_BETA in tags
    assert StatusType.FILTER2 not in tags


# ---------------------------------------------------------------------------
# the TUI, headless
# ---------------------------------------------------------------------------

def test_v_prompts_and_sends_spectrum_overlap(monkeypatch):
    fake = _drive(monkeypatch, ["v", "0", ".", "5", "enter"], status=_status())
    fake.set_spectrum.assert_called_once_with(SSRC, overlap=0.5)


def test_up_arrow_presses_add_up_before_radiod_answers(monkeypatch):
    fake = _drive(monkeypatch, ["up", "up"], step=3,
                  status=_status(frequency=14_074_000.0))
    sent = [c.args for c in fake.set_frequency.call_args_list]
    assert sent == [(SSRC, 14_075_000.0), (SSRC, 14_076_000.0)]


def test_arrows_left_right_change_the_step(monkeypatch):
    # step 3 (1 kHz) -> right twice -> 10 Hz
    fake = _drive(monkeypatch, ["right", "right", "down"], step=3,
                  status=_status(frequency=14_074_000.0))
    fake.set_frequency.assert_called_once_with(SSRC, 14_073_990.0)


def test_tab_moves_the_cursor_to_the_first_lo(monkeypatch):
    fake = _drive(monkeypatch, ["tab", "up"], step=6,
                  status=_status(frequency=14e6, first_lo=27e6))
    fake.set_first_lo.assert_called_once_with(SSRC, 28e6)
    fake.set_frequency.assert_not_called()


def test_l_locks_the_carrier_against_the_arrows(monkeypatch):
    fake = _drive(monkeypatch, ["l", "up"], status=_status(frequency=14e6))
    fake.set_frequency.assert_not_called()
    fake.set_lock.assert_not_called()   # radiod has no LOCK handler


def test_filter_low_edge_cannot_pass_the_high_edge(monkeypatch):
    fake = _drive(monkeypatch, ["tab", "tab", "up"], step=4,
                  status=_status(low_edge=-3000.0, high_edge=3000.0))
    fake.set_filter.assert_called_once_with(SSRC, low_edge=3000.0)


def test_x_toggles_opus_dtx(monkeypatch):
    st = _status()
    st.opus.dtx = False
    fake = _drive(monkeypatch, ["x"], status=st)
    fake.set_opus_dtx.assert_called_once_with(SSRC, True)


def test_tuning_panel_shows_cursor_and_lock(monkeypatch):
    shown = {}
    fake = MagicMock(name="RadiodControl")
    fake.poll_status.side_effect = Exception("no radiod in tests")
    monkeypatch.setattr(tui, "RadiodControl", lambda *a, **k: fake)
    monkeypatch.setattr(tui, "_StatusWorker", _FakeWorker)

    async def run():
        app = tui.Ka9qApp("test.local", ssrc=SSRC)
        async with app.run_test() as pilot:
            app.status = _status(frequency=14e6, first_lo=27e6)
            await pilot.pause()
            await pilot.press("tab", "l")
            await pilot.pause()
            shown["text"] = str(app.query_one(tui.TuningPanel).render())

    asyncio.run(run())
    lo_line = next(l for l in shown["text"].splitlines() if "First LO" in l)
    assert lo_line.startswith("▶")
    assert "(locked)" in lo_line


def test_prompt_keeps_literal_brackets(monkeypatch):
    seen = {}
    fake = MagicMock(name="RadiodControl")
    fake.poll_status.side_effect = Exception("no radiod in tests")
    monkeypatch.setattr(tui, "RadiodControl", lambda *a, **k: fake)
    monkeypatch.setattr(tui, "_StatusWorker", _FakeWorker)

    async def run():
        app = tui.Ka9qApp("test.local", ssrc=SSRC)
        async with app.run_test() as pilot:
            app.status = _status()
            await pilot.pause()
            await pilot.press("o")
            await pilot.pause()
            label = app.screen.query_one(textual.widgets.Label)
            seen["text"] = str(label.render())

    asyncio.run(run())
    assert "[isb pll square stereo mono agc]" in seen["text"]
