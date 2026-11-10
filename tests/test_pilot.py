"""TS-1 pilot TLVs 228-240 and PILOT_ENABLE 218 (provisional numbers; Phil assigns final ones)."""
import struct

from ka9q.control import encode_double, encode_int, encode_int64
from ka9q.status import decode_status_packet
from ka9q.types import StatusType
from tests.test_filter_edges import _bare_control, _capture_send
from tests.test_sweep import _walk


def _vector(buf: bytearray, tag: int, values):
    raw = struct.pack(">" + "f" * len(values), *values)
    buf += bytes([tag, len(raw)]) + raw


def _status_with_pilot(report=True):
    buf = bytearray([0])
    encode_int(buf, StatusType.OUTPUT_SSRC, 45375)
    encode_int(buf, StatusType.PILOT_ENABLE, 1)
    encode_int64(buf, StatusType.INPUT_EPOCH, 1478350968879961708)
    encode_int(buf, StatusType.ANCHOR_RTP, 4084883896)
    encode_int64(buf, StatusType.ANCHOR_INPUT_SAMPLE, 57850848000)
    if report:
        encode_int64(buf, StatusType.PILOT_EDGE_SAMPLE, 54318146757)
        encode_double(buf, StatusType.PILOT_EDGE_FRAC, 0.9559444578080729)
        encode_int64(buf, StatusType.PILOT_EDGE_UTC, 1478351388000000000)
        encode_int64(buf, StatusType.PILOT_HOST_TIME, 1478351388004851141)
        encode_double(buf, StatusType.PILOT_EDGE_SIGMA, 1.71e-08)
        encode_double(buf, StatusType.PILOT_SNR, 61.4)
        encode_int(buf, StatusType.PILOT_LOCK, 1)
        encode_int(buf, StatusType.PILOT_FOLD_COUNT, 30)
        encode_double(buf, StatusType.PILOT_FILTER_DELAY, 0.0025)
        _vector(buf, StatusType.PILOT_BATTERY, [0.5, 1e-14, 0.99, 0.003, 4.7e-05, 1.0, 0.73, 11664.0])
    buf.append(StatusType.EOL)
    return bytes(buf)


def test_decode_pilot_group():
    st = decode_status_packet(_status_with_pilot())
    assert st.pilot_enable is True
    assert st.input_epoch == 1478350968879961708
    assert st.anchor_rtp == 4084883896
    assert st.anchor_input_sample == 57850848000
    assert st.pilot_edge_sample == 54318146757
    assert st.pilot_edge_frac == 0.9559444578080729
    assert st.pilot_edge_utc_ns == 1478351388000000000
    assert st.pilot_host_time_ns == 1478351388004851141
    assert st.pilot_edge_sigma == 1.71e-08
    assert st.pilot_snr == 61.4
    assert st.pilot_lock is True
    assert st.pilot_fold_count == 30
    assert st.pilot_filter_delay == 0.0025
    assert len(st.pilot_battery) == 8
    assert abs(st.pilot_battery[2] - 0.99) < 1e-6
    assert st.pilot_battery[7] == 11664.0


def test_anchor_without_report_leaves_pilot_fields_empty():
    st = decode_status_packet(_status_with_pilot(report=False))
    assert st.anchor_input_sample == 57850848000
    assert st.pilot_edge_sample is None
    assert st.pilot_lock is None


def test_pilot_enable_off_decodes_false():
    buf = bytearray([0])
    encode_int(buf, StatusType.OUTPUT_SSRC, 45375)
    encode_int(buf, StatusType.PILOT_ENABLE, 0)      # zero travels as a zero-length TLV
    buf.append(StatusType.EOL)
    assert decode_status_packet(bytes(buf)).pilot_enable is False


def test_set_pilot_sends_enable_for_the_channel():
    c = _bare_control()
    sent = _capture_send(c)
    c.set_pilot(45375, True)
    tlv = _walk(sent[0])
    assert tlv[StatusType.PILOT_ENABLE] == b"\x01"
    assert int.from_bytes(tlv[StatusType.OUTPUT_SSRC], "big") == 45375


def test_set_pilot_off_sends_zero():
    c = _bare_control()
    sent = _capture_send(c)
    c.set_pilot(45375, False)
    assert _walk(sent[0])[StatusType.PILOT_ENABLE] == b""
