import ka9q
from ka9q import (GapEvent, GapSource, StreamQuality, EPOCH_START,
                  EPOCH_SEQUENCE_RESTART, EPOCH_RTP_BACKWARD,
                  EPOCH_GAP_TOO_LONG, EPOCH_IMPLAUSIBLE_GAP,
                  EPOCH_CHANNEL_RECREATED)


def test_gap_event_to_dict_carries_reason_and_measured():
    g = GapEvent(GapSource.STREAM_INTERRUPTION, 10, 0, "t", reason=EPOCH_GAP_TOO_LONG,
                 measured_samples=900_000)
    d = g.to_dict()
    assert d["reason"] == "gap_too_long" and d["measured_samples"] == 900_000


def test_gap_event_defaults():
    g = GapEvent(GapSource.NETWORK_LOSS, 0, 5, "t")
    assert g.reason == "" and g.measured_samples is None


def test_quality_copy_carries_epoch_fields():
    q = StreamQuality(epoch=3, epoch_reason=EPOCH_RTP_BACKWARD, epoch_start=True,
                      measured_gap_samples=None)
    c = q.copy()
    assert (c.epoch, c.epoch_reason, c.epoch_start) == (3, "rtp_backward", True)
    assert c.to_dict()["epoch"] == 3


def test_quality_defaults_and_dict_keys():
    d = StreamQuality().to_dict()
    assert d["epoch"] == 0 and d["epoch_reason"] == ""
    assert d["epoch_start"] is False and d["measured_gap_samples"] is None


def test_constants_exported():
    assert (EPOCH_START, EPOCH_SEQUENCE_RESTART, EPOCH_RTP_BACKWARD,
            EPOCH_GAP_TOO_LONG, EPOCH_IMPLAUSIBLE_GAP,
            EPOCH_CHANNEL_RECREATED) == (
        "start", "sequence_restart", "rtp_backward", "gap_too_long",
        "implausible_gap", "channel_recreated")
    assert "EPOCH_START" in ka9q.__all__
