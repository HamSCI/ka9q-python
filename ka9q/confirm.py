"""Did radiod do what it was asked?

radiod never answers a command with an error.  It sends a status packet that
echoes the command's tag, and a setting it will not take -- F16 on a build
without a 16-bit float, a sample rate above the front end's -- simply keeps its
old value (Phil Karn, ka9q-radio PR 377, 2026-12-28).  It may also clip, round
or fix the sign of a number.  So the only proof that a request was honored is
the value in the status that answers it.

A status packet uses the same TLV types as a command, so the check is one
comparison per type, whatever the command was.
"""
import struct
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .types import StatusType as T


@dataclass(frozen=True)
class Refused:
    """One setting that radiod reports differently from the request."""
    type: int          # StatusType number
    name: str          # StatusType name, e.g. "OUTPUT_ENCODING"
    requested: Any
    reported: Any

    def __str__(self) -> str:
        return f"{self.name}: asked for {self.requested}, radiod reports {self.reported}"


@dataclass
class Confirmation:
    """What radiod's reply to one command says about it."""
    ssrc: int
    refused: List[Refused] = field(default_factory=list)
    # Settings the reply does not mention.  radiod sends some only for certain
    # demodulators, and older ones do not send all: neither proof nor refusal.
    unreported: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.refused


def tlvs(packet: bytes) -> List[Tuple[int, bytes]]:
    """The (type, value) pairs of a command or status packet, in order."""
    out: List[Tuple[int, bytes]] = []
    cp = 1                                  # skip the packet type
    while cp + 1 < len(packet):
        t = packet[cp]
        if t == T.EOL:
            break
        n = packet[cp + 1]
        cp += 2
        if n & 0x80:
            k = n & 0x7f
            n = int.from_bytes(packet[cp:cp + k], "big")
            cp += k
        if cp + n > len(packet):
            break
        out.append((t, bytes(packet[cp:cp + n])))
        cp += n
    return out


def _int(b: bytes) -> int:
    return int.from_bytes(b, "big")


def _float(b: bytes) -> float:
    """A float or a double: both sides drop leading zero bytes, and either may
    send either (LOW_EDGE goes out as both)."""
    if len(b) > 4:
        return struct.unpack(">d", b.rjust(8, b"\0"))[0]
    return struct.unpack(">f", b.rjust(4, b"\0"))[0]


def _bool(b: bytes) -> bool:
    return any(b)


def _text(b: bytes) -> str:
    return b.decode("utf-8", "replace").lower()


def _socket(b: bytes) -> Any:
    from .control import decode_socket
    d = decode_socket(b, len(b))
    return f"{d['address']}:{d['port']}"


def _same(a: Any, b: Any) -> bool:
    return a == b


def _near(tol: float):
    """Equal within ``tol``, or within float32 rounding of a large number."""
    return lambda a, b: a == b or abs(a - b) <= max(tol, 1e-6 * abs(a))


def _near_abs(tol: float):
    """As _near, where radiod forces the sign itself: HEADROOM 15 means -15."""
    return lambda a, b: _near(tol)(abs(a), abs(b))


def _lifetime(asked: int, got: int) -> bool:
    """LIFETIME counts down, so the reply is at or just below the request."""
    return got == 0 if asked == 0 else 0 < got <= asked


# type -> (decode, same?).  A type that is not here is not checked.
CHECKS = {
    T.PRESET: (_text, _same),
    T.DEMOD_TYPE: (_int, _same),
    T.RADIO_FREQUENCY: (_float, _near(0.01)),
    T.FIRST_LO_FREQUENCY: (_float, _near(1.0)),       # the tuner has its own steps
    T.SHIFT_FREQUENCY: (_float, _near(0.01)),
    T.OUTPUT_SAMPRATE: (_int, _same),
    T.OUTPUT_ENCODING: (_int, _same),
    T.OUTPUT_CHANNELS: (_int, _same),
    T.OUTPUT_DATA_DEST_SOCKET: (_socket, _same),
    T.OUTPUT_TTL: (_bool, _same),                     # 0 or the radiod's network TTL
    T.LIFETIME: (_int, _lifetime),
    T.STATUS_INTERVAL: (_int, _same),
    T.MAXDELAY: (_int, _same),
    T.LOW_EDGE: (_float, _near(0.1)),
    T.HIGH_EDGE: (_float, _near(0.1)),
    T.KAISER_BETA: (_float, _near_abs(0.01)),
    T.FILTER2: (_int, _same),
    T.FILTER2_KAISER_BETA: (_float, _near_abs(0.01)),
    T.INDEPENDENT_SIDEBAND: (_bool, _same),
    T.ENVELOPE: (_bool, _same),
    T.AGC_ENABLE: (_bool, _same),
    T.GAIN: (_float, _near(0.05)),
    T.HEADROOM: (_float, _near_abs(0.05)),
    T.AGC_HANGTIME: (_float, _near_abs(0.05)),
    T.AGC_RECOVERY_RATE: (_float, _near_abs(0.05)),
    T.AGC_THRESHOLD: (_float, _near_abs(0.05)),
    T.RF_GAIN: (_float, _near(1.0)),                  # the front end has its own steps
    T.RF_ATTEN: (_float, _near_abs(1.0)),
    T.PLL_ENABLE: (_bool, _same),
    T.PLL_SQUARE: (_bool, _same),
    T.PLL_BW: (_float, _near_abs(0.05)),
    T.SNR_SQUELCH: (_bool, _same),
    T.SQUELCH_OPEN: (_float, _near(0.05)),
    T.SQUELCH_CLOSE: (_float, _near(0.05)),
    T.THRESH_EXTEND: (_bool, _same),
    T.OPUS_BIT_RATE: (_int, _same),
    T.OPUS_DTX: (_bool, _same),
    T.OPUS_APPLICATION: (_int, _same),
    T.RESOLUTION_BW: (_float, _near_abs(0.01)),
    T.BIN_COUNT: (_int, _same),
    T.CROSSOVER: (_float, _near_abs(0.1)),
    T.WINDOW_TYPE: (_int, _same),
    T.SPECTRUM_AVG: (_int, lambda a, b: b == max(a, 1)),
    T.SPECTRUM_SHAPE: (_float, _near_abs(0.01)),
    T.SPECTRUM_BASE: (_float, _near(0.05)),
    T.SPECTRUM_STEP: (_float, _near_abs(0.01)),
    T.SPECTRUM_OVERLAP: (_float, _near_abs(0.01)),
}
NAMES = {v: k for k, v in vars(T).items() if isinstance(v, int)}


def requested(cmd: bytes) -> Dict[int, bytes]:
    """The settings in a command that can be checked; the last of a type wins."""
    want = {t: v for t, v in tlvs(cmd) if t in CHECKS}
    if T.AGC_ENABLE in want and _bool(want[T.AGC_ENABLE]):
        want.pop(T.GAIN, None)              # the AGC moves it
    if {T.LOW_EDGE, T.HIGH_EDGE} <= want.keys() and \
            _float(want[T.LOW_EDGE]) > _float(want[T.HIGH_EDGE]):
        # radiod puts the edges in order
        want[T.LOW_EDGE], want[T.HIGH_EDGE] = want[T.HIGH_EDGE], want[T.LOW_EDGE]
    return want


def compare(ssrc: int, want: Dict[int, bytes], status: bytes) -> Confirmation:
    """Check requested settings against the status packet that answers them."""
    got = dict(tlvs(status))
    out = Confirmation(ssrc)
    for t, raw in want.items():
        decode, same = CHECKS[t]
        if t not in got:
            out.unreported.append(NAMES[t])
            continue
        a, b = decode(raw), decode(got[t])
        if not same(a, b):
            if t == T.OUTPUT_ENCODING:
                from .control import _encoding_name
                a, b = _encoding_name(a), _encoding_name(b)
            out.refused.append(Refused(t, NAMES[t], a, b))
    return out


def tag_and_ssrc(packet: bytes) -> Tuple[Optional[int], Optional[int]]:
    d = dict(tlvs(packet))
    return (_int(d[T.COMMAND_TAG]) if T.COMMAND_TAG in d else None,
            _int(d[T.OUTPUT_SSRC]) if T.OUTPUT_SSRC in d else None)


def names(want: Dict[int, bytes]) -> List[str]:
    return [NAMES[t] for t in want]
