"""parse_encoding() reads an encoding's name as radiod does (src/rtp.c)."""
import pytest

from ka9q import Encoding, parse_encoding

RADIOD = {
    "s16be": Encoding.S16BE, "s16": Encoding.S16BE, "int": Encoding.S16BE,
    "s16le": Encoding.S16LE,
    "f32": Encoding.F32LE, "float": Encoding.F32LE, "f32le": Encoding.F32LE,
    "f32be": Encoding.F32BE,
    "f16": Encoding.F16LE, "f16le": Encoding.F16LE, "f16be": Encoding.F16BE,
    "opus": Encoding.OPUS, "opus-voip": Encoding.OPUS_VOIP,
    "ax25": Encoding.AX25, "ax.25": Encoding.AX25,
    "ulaw": Encoding.MULAW, "mulaw": Encoding.MULAW, "pcmu": Encoding.MULAW,
    "alaw": Encoding.ALAW, "pcma": Encoding.ALAW,
}


@pytest.mark.parametrize("name", sorted(RADIOD))
def test_every_name_radiod_takes(name):
    assert parse_encoding(name) == RADIOD[name]
    assert parse_encoding(f" {name.upper()} ") == RADIOD[name]


def test_this_library_s_own_constant_names_parse():
    assert parse_encoding("OPUS_VOIP") == Encoding.OPUS_VOIP


def test_a_number_passes_through():
    assert parse_encoding(Encoding.F32BE) == Encoding.F32BE


@pytest.mark.parametrize("bad", ["", "f64", "flaot", None, 99, -1, True, 4.0])
def test_anything_else_raises(bad):
    """Each client used to guess here: S16BE, F32 or "no encoding", so one
    typo read floats as shorts in one client and not in the next."""
    with pytest.raises(ValueError, match="encoding"):
        parse_encoding(bad)
