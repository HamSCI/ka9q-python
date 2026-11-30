"""Unit tests for the typed status decoder."""
from __future__ import annotations

import pytest

from ka9q.control import (
    encode_double, encode_float, encode_int, encode_int64, encode_string,
    encode_eol,
)
from ka9q.status import ChannelStatus, FrontendStatus, decode_status_packet
from ka9q.types import StatusType


def _build_packet(*fields) -> bytes:
    buf = bytearray()
    buf.append(0)  # status response type
    for kind, tag, value in fields:
        if kind == "int":
            encode_int(buf, tag, value)
        elif kind == "int64":
            encode_int64(buf, tag, value)
        elif kind == "double":
            encode_double(buf, tag, value)
        elif kind == "float":
            encode_float(buf, tag, value)
        elif kind == "string":
            encode_string(buf, tag, value)
        elif kind == "bool":
            encode_int(buf, tag, 1 if value else 0)
        else:
            raise ValueError(kind)
    encode_eol(buf)
    return bytes(buf)


def test_decode_empty_and_invalid():
    assert decode_status_packet(b"") is None
    assert decode_status_packet(b"\x01stuff") is None  # not a status type


def test_decode_basic_channel():
    pkt = _build_packet(
        ("int", StatusType.OUTPUT_SSRC, 12345),
        ("int", StatusType.COMMAND_TAG, 999),
        ("double", StatusType.RADIO_FREQUENCY, 14.074e6),
        ("string", StatusType.PRESET, "usb"),
        ("int", StatusType.DEMOD_TYPE, 0),  # linear
        ("float", StatusType.LOW_EDGE, 200.0),
        ("float", StatusType.HIGH_EDGE, 2700.0),
        ("bool", StatusType.AGC_ENABLE, True),
        ("float", StatusType.GAIN, 12.0),
    )
    st = decode_status_packet(pkt)
    assert st is not None
    assert st.ssrc == 12345
    assert st.command_tag == 999
    assert st.frequency == pytest.approx(14.074e6)
    assert st.preset == "usb"
    assert st.demod_type == 0
    assert st.demod_name == "Linear"
    assert st.low_edge == pytest.approx(200.0)
    assert st.high_edge == pytest.approx(2700.0)
    assert st.bandwidth == pytest.approx(2500.0)
    assert st.agc_enable is True
    assert st.gain == pytest.approx(12.0)


def test_decode_frontend_and_gpsdo():
    pkt = _build_packet(
        ("string", StatusType.DESCRIPTION, "rx888 with GPSDO"),
        ("int", StatusType.INPUT_SAMPRATE, 64_800_000),
        ("int", StatusType.AD_BITS_PER_SAMPLE, 16),
        ("bool", StatusType.FE_ISREAL, True),
        ("double", StatusType.CALIBRATE, 1.2e-6),
        ("double", StatusType.FIRST_LO_FREQUENCY, 14.050e6),
        ("bool", StatusType.LOCK, False),
        ("float", StatusType.FE_LOW_EDGE, -500_000.0),
        ("float", StatusType.FE_HIGH_EDGE, 500_000.0),
        ("int", StatusType.LNA_GAIN, 20),
        ("int", StatusType.MIXER_GAIN, 10),
        ("int", StatusType.IF_GAIN, 5),
        ("float", StatusType.RF_LEVEL_CAL, -50.0),
        ("float", StatusType.IF_POWER, -3.0),
        ("int64", StatusType.AD_OVER, 0),
    )
    st = decode_status_packet(pkt)
    fe: FrontendStatus = st.frontend
    assert fe.description == "rx888 with GPSDO"
    assert fe.input_samprate == 64_800_000
    assert fe.ad_bits_per_sample == 16
    assert fe.isreal is True
    assert fe.calibrate == pytest.approx(1.2e-6)
    assert fe.calibrate_ppm == pytest.approx(1.2)
    assert fe.gpsdo_reference_hz == pytest.approx(10_000_012.0)
    assert fe.first_lo == pytest.approx(14.050e6)
    # First-LO mirrored onto channel too (what `control` displays).
    assert st.first_lo == pytest.approx(14.050e6)
    assert fe.lock is False
    assert st.lock is False
    assert fe.fe_low_edge == pytest.approx(-500_000.0)
    assert fe.fe_high_edge == pytest.approx(500_000.0)
    assert fe.lna_gain == 20
    assert fe.rf_level_cal == pytest.approx(-50.0)
    assert fe.if_power == pytest.approx(-3.0)
    # control.c ADDS the analog gains: -3 - 50 + (20 + 10 + 5) = -18
    assert fe.input_power_dbm == pytest.approx(-18.0)


@pytest.mark.parametrize("rf_gain, rf_atten, expected", [
    # B4's RX888, 2026-09-29 01:22Z: radiod's control shows -25.9 dBm.
    (1.4664, 0.0, -25.8197 + 1.4 - 1.4664),
    # More VGA gain means a WEAKER input for the same IF level.
    (14.2, 0.0, -25.8197 + 1.4 - 14.2),
    # Attenuation ahead of the ADC means a STRONGER input.
    (0.0, 10.0, -25.8197 + 1.4 + 10.0),
])
def test_input_power_dbm_rf_gain_and_atten_signs(rf_gain, rf_atten, expected):
    """Mirror radiod control.c: dBm = if_power + |rf_atten| - rf_gain + rf_level_cal.

    (control.c also adds lna/mixer/if gain; test_decode_frontend_and_gpsdo pins that.)

    The property once ADDED rf_gain and SUBTRACTED rf_atten, so B4's input read
    about -5 dBm when it was near -34 dBm.
    """
    pkt = _build_packet(
        ("float", StatusType.RF_GAIN, rf_gain),
        ("float", StatusType.RF_ATTEN, rf_atten),
        ("float", StatusType.RF_LEVEL_CAL, 1.4),
        ("float", StatusType.IF_POWER, -25.8197),
    )
    fe: FrontendStatus = decode_status_packet(pkt).frontend
    assert fe.input_power_dbm == pytest.approx(expected, abs=1e-4)


def test_decode_pll_fm_spectrum():
    pkt = _build_packet(
        ("int", StatusType.OUTPUT_SSRC, 1),
        ("bool", StatusType.PLL_ENABLE, True),
        ("bool", StatusType.PLL_LOCK, True),
        ("float", StatusType.PLL_BW, 100.0),
        ("float", StatusType.PLL_SNR, 20.0),
        ("float", StatusType.FREQ_OFFSET, 1.5),
        ("float", StatusType.PEAK_DEVIATION, 2500.0),
        ("float", StatusType.FM_SNR, 15.0),
        ("float", StatusType.PL_TONE, 100.0),
        ("int", StatusType.SPECTRUM_FFT_N, 1024),
        ("int", StatusType.BIN_COUNT, 512),
        ("float", StatusType.RESOLUTION_BW, 6250.0),
        ("int", StatusType.WINDOW_TYPE, 0),
    )
    st = decode_status_packet(pkt)
    assert st.pll.enable is True
    assert st.pll.lock is True
    assert st.pll.bw == pytest.approx(100.0)
    assert st.pll.snr == pytest.approx(20.0)
    assert st.pll.freq_offset == pytest.approx(1.5)
    assert st.fm.peak_deviation == pytest.approx(2500.0)
    assert st.fm.fm_snr == pytest.approx(15.0)
    assert st.fm.pl_tone == pytest.approx(100.0)
    assert st.spectrum.fft_n == 1024
    assert st.spectrum.bin_count == 512
    assert st.spectrum.resolution_bw == pytest.approx(6250.0)
    assert st.spectrum.window_type == 0


def test_field_accessors_and_snr():
    pkt = _build_packet(
        ("int", StatusType.OUTPUT_SSRC, 42),
        ("double", StatusType.RADIO_FREQUENCY, 10.0e6),
        ("double", StatusType.CALIBRATE, -2e-7),
        ("float", StatusType.LOW_EDGE, -1500.0),
        ("float", StatusType.HIGH_EDGE, 1500.0),
        ("float", StatusType.BASEBAND_POWER, -40.0),
        ("float", StatusType.NOISE_DENSITY, -170.0),
    )
    st = decode_status_packet(pkt)
    assert st.get_field("ssrc") == 42
    assert st.get_field("frontend.calibrate") == pytest.approx(-2e-7)
    assert st.get_field("pll.lock") is None
    names = st.field_names()
    assert "ssrc" in names
    assert "frequency" in names
    assert "frontend.calibrate" in names
    # S/N0 = baseband - noise_density = -40 - (-170) = 130 dB-Hz
    assert st.snr_per_hz == pytest.approx(130.0)
    # S/N ≈ baseband - (noise_density + 10log10(3000)) ≈ -40 - (-170 + 34.77) ≈ 95.2
    assert st.snr == pytest.approx(95.23, abs=0.1)


def test_decode_setopts_options_bitmask():
    """radiod encode_int64()s chan->options under SETOPTS on every status
    packet; it must land in ChannelStatus.options (audit F12)."""
    pkt = _build_packet(
        ("int", StatusType.OUTPUT_SSRC, 42),
        ("int64", StatusType.SETOPTS, 0b1010),
    )
    st = decode_status_packet(pkt)
    assert st is not None
    assert st.options == 0b1010


def test_options_none_when_absent():
    pkt = _build_packet(("int", StatusType.OUTPUT_SSRC, 42))
    st = decode_status_packet(pkt)
    assert st.options is None


class TestFilterDropsBothDecoders:
    """FILTER_DROPS (tag 77) must decode identically in both paths.

    ``decode_status_packet`` builds the full typed ``ChannelStatus`` and
    has always handled the tag.  ``decode_status_dict`` is the
    lightweight decoder ``StatusListener`` runs on every broadcast, and
    it silently skipped unknown tags -- so radiod's per-channel output
    drop counter was decodable in the path nothing polls and invisible
    in the path every long-running client uses.
    """

    def _pkt(self, drops: int) -> bytes:
        return _build_packet(
            ("int", StatusType.OUTPUT_SSRC, 811028291),
            ("int", StatusType.FILTER_DROPS, drops),
        )

    def test_typed_decoder(self):
        st = decode_status_packet(self._pkt(443))
        assert st is not None
        assert st.filter_drops == 443

    def test_dict_decoder(self):
        from ka9q.control import decode_status_dict
        status = decode_status_dict(self._pkt(443))
        assert status["filter_drops"] == 443

    def test_the_two_decoders_agree(self):
        from ka9q.control import decode_status_dict
        pkt = self._pkt(14509)
        assert decode_status_dict(pkt)["filter_drops"] == \
            decode_status_packet(pkt).filter_drops

    def test_absent_tag_yields_no_key(self):
        # A radiod that predates the tag must not be reported as zero
        # drops -- absent and "no drops" are different claims.
        from ka9q.control import decode_status_dict
        pkt = _build_packet(("int", StatusType.OUTPUT_SSRC, 1))
        assert "filter_drops" not in decode_status_dict(pkt)
        assert decode_status_packet(pkt).filter_drops is None

    def test_zero_is_preserved_not_dropped(self):
        from ka9q.control import decode_status_dict
        assert decode_status_dict(self._pkt(0))["filter_drops"] == 0

    def test_survives_provisional_pilot_tags_ahead_of_it(self):
        # The fleet radiod (mijahauan/block-skip) sends the provisional
        # pilot tags (218, 228-240) BEFORE FILTER_DROPS.  ka9q-python does
        # not know them; skipping them must not lose the drop count.
        import struct
        from ka9q.control import decode_status_dict
        buf = bytearray([0])
        encode_int(buf, StatusType.OUTPUT_SSRC, 811028291)
        encode_int(buf, 218, 1)                              # PILOT_ENABLE
        encode_int64(buf, 240, 7)                            # INPUT_EPOCH
        encode_int(buf, 239, 0xDEADBEEF)                     # ANCHOR_RTP
        encode_double(buf, 236, 0.25)                        # PILOT_EDGE_FRAC
        buf += bytes([228, 32]) + struct.pack(">8f", *range(8))  # PILOT_BATTERY
        encode_double(buf, StatusType.SECOND_LO_FREQUENCY, 1.0e3)
        encode_int(buf, StatusType.FILTER_DROPS, 443)
        encode_eol(buf)
        pkt = bytes(buf)
        assert decode_status_dict(pkt)["filter_drops"] == 443
        assert decode_status_packet(pkt).filter_drops == 443


def test_input_power_dbm_none_when_uncalibrated_nan():
    """radiod sends rf_level_cal = NaN when uncalibrated; control.c then shows no dBm."""
    pkt = _build_packet(
        ("float", StatusType.RF_LEVEL_CAL, float("nan")),
        ("float", StatusType.IF_POWER, -25.0),
    )
    assert decode_status_packet(pkt).frontend.input_power_dbm is None
