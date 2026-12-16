"""Names of radiod's output encodings, read the way radiod reads them."""
from typing import Union

from .types import Encoding

# Every spelling parse_encoding() in ka9q-radio's src/rtp.c accepts.
_NAMES = {
    "s16be": Encoding.S16BE, "s16": Encoding.S16BE, "int": Encoding.S16BE,
    "s16le": Encoding.S16LE,
    "f32": Encoding.F32LE, "float": Encoding.F32LE, "f32le": Encoding.F32LE,
    "f32be": Encoding.F32BE,
    "f16": Encoding.F16LE, "f16le": Encoding.F16LE,
    "f16be": Encoding.F16BE,
    "opus": Encoding.OPUS, "opus-voip": Encoding.OPUS_VOIP,
    "ax25": Encoding.AX25, "ax.25": Encoding.AX25,
    "ulaw": Encoding.MULAW, "mulaw": Encoding.MULAW, "μlaw": Encoding.MULAW,
    "pcmu": Encoding.MULAW,
    "alaw": Encoding.ALAW, "pcma": Encoding.ALAW,
}


def parse_encoding(value: Union[str, int]) -> int:
    """The ``Encoding`` number for a config's name, e.g. ``"F32"`` -> 4.

    Case does not matter, and a valid number passes through.  Anything else
    raises ValueError: a guess here makes a client read one sample format as
    another, and the data look like noise rather than like a fault.
    """
    if isinstance(value, str):
        number = _NAMES.get(value.strip().lower().replace("_", "-"))
        if number is not None:
            return number
    elif type(value) is int and (value in _NAMES.values() or value == Encoding.NO_ENCODING):
        return value
    raise ValueError(
        f"unknown encoding {value!r}; radiod takes {', '.join(sorted(_NAMES))}")
