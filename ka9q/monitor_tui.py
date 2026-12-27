"""The screen of ``ka9q monitor``: one row per stream.

Keys follow ka9q-radio's ncurses ``monitor`` wherever both have the command.
"""

from __future__ import annotations

import math
import time
from typing import List, Optional

try:
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.widgets import DataTable, Footer, Static
except ImportError as exc:  # pragma: no cover
    raise RuntimeError("the monitor's screen needs Textual: "
                       "pip install 'ka9q-python[tui]' (or use -o or -q)") from exc

from rich.text import Text

from .audio_monitor import AudioMonitor, Session, SessionKey

COLUMNS = ("", "MHz", "Mode", "Name", "SNR", "Level", "Gain", "Vol", "Pan",
           "Queue", "Idle", "Lost", "Group", "SSRC")

HELP = """\
up/down, home/end   choose a stream        space, enter   play or mute it
m / u               mute / play            M / U          mute / play all
- / +               volume 1 dB            left/right     pan
shift+left/right    playout delay 10 ms    r / R          restart buffer / all
d                   forget the stream      A              new streams start muted
s / S               sort by latest, once / always
t / T               sort by most active, once / always
f                   sort by frequency      Q, q           quit

"play" on a radiod's list joins the stream's group; muting leaves it again.
"""


def _db(value: Optional[float], fmt: str = "{:.0f}") -> str:
    return "" if value is None or not math.isfinite(value) else fmt.format(value)


def _pan(pan: float) -> str:
    if abs(pan) < 0.05:
        return "C"
    return f"{'L' if pan < 0 else 'R'}{abs(pan) * 100:.0f}"


def row(s: Session, now: float) -> List[Text]:
    """The cells for one session."""
    st = s.status
    if s.error:
        mark, style = "x", "dim"
    elif s.muted:
        mark, style = "", "dim"
    elif s.active:
        mark, style = "▶", "bold green"
    else:
        mark, style = "…", "yellow"        # playing, but nothing arrives
    playing = not s.muted and not s.error
    idle = now - s.last_audio if s.last_audio else None
    cells = [
        mark,
        f"{s.frequency / 1e6:.6f}" if s.frequency else "",
        (st.preset or st.demod_name or "") if st else "",
        s.error or s.label or (st.description or "" if st else ""),
        _db(st.snr if st else None),
        _db(s.level_dbfs) if playing else "",
        _db(s.gain_db) if playing else "",
        f"{s.volume_db:+.0f}" if s.volume_db else "",
        _pan(s.pan),
        f"{s.queued_s * 1000:.0f}" if playing else "",
        f"{idle:.0f}" if playing and idle is not None and idle >= 1 else "",
        str(s.lost) if s.lost else "",
        s.key.group,
        str(s.key.ssrc),
    ]
    return [Text(str(c), style=style) for c in cells]


SORTS = {
    "frequency": lambda s: (s.frequency is None, s.frequency or 0.0, s.key),
    "latest": lambda s: (-s.last_audio, s.frequency or 0.0, s.key),
    "active": lambda s: (-s.active_s, s.frequency or 0.0, s.key),
}


class MonitorApp(App):
    CSS = """
    #top { height: 1; background: $boost; padding: 0 1; }
    #help { display: none; height: auto; border: round $accent; padding: 0 1; }
    #help.shown { display: block; }
    DataTable { height: 1fr; }
    """
    BINDINGS = [
        Binding("space,enter", "toggle", "Play/mute", priority=True),
        Binding("m", "mute(True)", "Mute", show=False),
        Binding("u", "mute(False)", "Play", show=False),
        Binding("M", "mute_all(True)", "Mute all"),
        Binding("U", "mute_all(False)", "Play all", show=False),
        Binding("minus", "volume(-1)", "Vol-"),
        Binding("plus,equals_sign", "volume(1)", "Vol+"),
        Binding("left", "pan(-0.1)", "Pan", priority=True, show=False),
        Binding("right", "pan(0.1)", "Pan", priority=True, show=False),
        Binding("shift+left", "playout(-0.01)", "Playout", priority=True, show=False),
        Binding("shift+right", "playout(0.01)", "Playout", priority=True, show=False),
        Binding("r", "reset", "Restart buffer", show=False),
        Binding("R", "reset_all", "Restart all", show=False),
        Binding("d", "delete", "Forget", show=False),
        Binding("A", "start_muted", "New muted", show=False),
        Binding("s", "sort('latest', False)", "Latest", show=False),
        Binding("S", "sort('latest', True)", "Latest", show=False),
        Binding("t", "sort('active', False)", "Active", show=False),
        Binding("T", "sort('active', True)", "Active", show=False),
        Binding("f", "sort('frequency', True)", "By MHz"),
        Binding("h,question_mark", "help", "Help"),
        Binding("Q,q", "quit", "Quit"),
    ]

    def __init__(self, monitor: AudioMonitor, seconds: Optional[float] = None):
        super().__init__()
        self.monitor = monitor
        self._seconds = seconds
        self._sort = "frequency"
        self._keep_sorted = True
        self._order: List[SessionKey] = []
        self._shown: dict = {}

    def compose(self) -> ComposeResult:
        yield Static("", id="top")
        yield Static(HELP, id="help", markup=False)
        yield DataTable(cursor_type="row", zebra_stripes=False)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        self._columns = [table.add_column(name) for name in COLUMNS]
        table.focus()
        self.set_interval(0.25, self.refresh_rows)
        if self._seconds is not None:
            self.set_timer(self._seconds, self.exit)
        self.refresh_rows()

    # -- drawing -----------------------------------------------------------

    def refresh_rows(self) -> None:
        sessions = self.monitor.sessions
        if self._keep_sorted:
            order = sorted(sessions, key=lambda k: SORTS[self._sort](sessions[k]))
        else:
            known = set(self._order)
            order = [k for k in self._order if k in sessions] \
                + [k for k in sessions if k not in known]
        now = time.monotonic()
        table = self.query_one(DataTable)
        if order != self._order:
            self._rebuild(table, order, sessions, now)
        else:
            for key in order:
                cells = row(sessions[key], now)
                for column, new, old in zip(self._columns, cells, self._shown[key]):
                    if new != old:
                        table.update_cell(self._row_id(key), column, new,
                                          update_width=True)
                self._shown[key] = cells
        self._draw_top(sessions)

    def _rebuild(self, table, order, sessions, now) -> None:
        """Redraw in the new order with the cursor on the same stream."""
        at = self.selected_key()
        line = table.cursor_row
        table.clear()
        self._shown = {}
        for key in order:
            cells = row(sessions[key], now)
            table.add_row(*cells, key=self._row_id(key))
            self._shown[key] = cells
        self._order = order
        if at in self._shown:
            line = order.index(at)
        if order:
            table.move_cursor(row=min(max(line, 0), len(order) - 1), animate=False)

    @staticmethod
    def _row_id(key: SessionKey) -> str:
        return f"{key.group}:{key.port}/{key.source}/{key.ssrc}"

    def _draw_top(self, sessions) -> None:
        m = self.monitor
        playing = [s for s in sessions.values() if not s.muted and not s.error]
        text = (f"{m.host or 'groups'}   {len(sessions)} streams, {len(playing)} "
                f"playing, {sum(s.active for s in playing)} with audio, "
                f"{len(m.joined)} groups joined")
        if m.clipped:
            text += f"   clipped {m.clipped}"
        if m.start_muted:
            text += "   new streams muted"
        self.query_one("#top", Static).update(Text(text))

    # -- keys --------------------------------------------------------------

    def selected_key(self) -> Optional[SessionKey]:
        line = self.query_one(DataTable).cursor_row
        return self._order[line] if 0 <= line < len(self._order) else None

    def selected(self) -> Optional[Session]:
        return self.monitor.sessions.get(self.selected_key())

    def _do(self, act) -> None:
        session = self.selected()
        if session is not None:
            act(session)
            self.refresh_rows()

    def action_toggle(self) -> None:
        self._do(lambda s: self.monitor.mute(s, not s.muted))

    def action_mute(self, muted: bool) -> None:
        self._do(lambda s: self.monitor.mute(s, muted))

    def action_mute_all(self, muted: bool) -> None:
        self.monitor.mute_all(muted)
        self.refresh_rows()

    def action_volume(self, step: int) -> None:
        self._do(lambda s: setattr(s, "volume_db",
                                   min(max(s.volume_db + step, -60.0), 40.0)))

    def action_pan(self, step: float) -> None:
        self._do(lambda s: setattr(s, "pan", round(min(max(s.pan + step, -1.0), 1.0), 2)))

    def action_playout(self, step: float) -> None:
        def act(s: Session) -> None:
            s.set_playout(s.playout_s + step)
            self.notify(f"playout {s.playout_s * 1000:.0f} ms", timeout=1.5)
        self._do(act)

    def action_reset(self) -> None:
        self._do(lambda s: s.restart())

    def action_reset_all(self) -> None:
        for s in self.monitor.sessions.values():
            s.restart()

    def action_delete(self) -> None:
        self._do(self.monitor.delete)

    def action_start_muted(self) -> None:
        self.monitor.start_muted = not self.monitor.start_muted
        self.refresh_rows()

    def action_sort(self, by: str, keep: bool) -> None:
        self._sort, self._keep_sorted = by, True
        self.refresh_rows()
        self._keep_sorted = keep

    def action_help(self) -> None:
        self.query_one("#help").toggle_class("shown")


def run_monitor_tui(monitor: AudioMonitor, seconds: Optional[float] = None) -> None:
    MonitorApp(monitor, seconds).run()
