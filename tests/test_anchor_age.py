"""A radiod (gps_time, rtp_timesnap) pair knows when this host received it.

Without that, a consumer cannot tell a pair from just now from one taken
before radiod restarted; course-check fault class 1 counts nine failures of
that kind in four months."""
import dataclasses

import pytest

import ka9q.discovery as discovery
from ka9q.discovery import ChannelInfo
from tests.test_status_listener import _bare_listener, _make_channel, _make_status


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 1000.0
    monkeypatch.setattr(discovery.time, "monotonic", lambda: Clock.now)
    return Clock


def _with_pair():
    return ChannelInfo(ssrc=7, preset="iq", sample_rate=24000, frequency=1e7, snr=0.0,
                       multicast_address="239.1.2.3", port=5004,
                       gps_time=10**18, rtp_timesnap=480)


def test_no_pair_has_no_age(clock):
    ci = _make_channel(7)
    assert ci.get_anchor() is None and ci.anchor_age_s() is None


def test_a_pair_given_to_the_constructor_is_of_unknown_age(clock):
    ci = _with_pair()
    assert ci.get_anchor() == (10**18, 480)
    assert ci.anchor_age_s() is None


def test_update_anchor_stamps_the_receipt(clock):
    ci = _with_pair()
    ci.update_anchor(10**18 + 5, 600)
    assert ci.anchor_age_s() == 0.0
    clock.now += 30.0
    assert ci.anchor_age_s() == 30.0
    ci.update_anchor(10**18 + 9, 900)
    assert ci.anchor_age_s() == 0.0


def test_get_anchor_with_age_returns_one_consistent_reading(clock):
    ci = _with_pair()
    assert ci.get_anchor_with_age() == ((10**18, 480), None)
    ci.update_anchor(10**18 + 5, 600)
    clock.now += 2.5
    assert ci.get_anchor_with_age() == ((10**18 + 5, 600), 2.5)
    assert ci.get_anchor() == (10**18 + 5, 600)      # still the plain 2-tuple


def test_a_copy_never_makes_an_old_pair_look_fresh(clock):
    ci = _with_pair()
    ci.update_anchor(10**18 + 5, 600)
    clock.now += 859.0
    copy = dataclasses.replace(ci, frequency=2e7)
    assert copy.anchor_age_s() is None


def test_a_pair_written_to_the_atomic_field_by_hand_has_no_age(clock):
    ci = _with_pair()
    ci.update_anchor(10**18 + 5, 600)
    ci._anchor_pair = (10**18 + 6, 700)
    assert ci.get_anchor_with_age() == ((10**18 + 6, 700), None)


def test_listener_refresh_keeps_the_pair_fresh(clock):
    listener, ci = _bare_listener(), _make_channel(7)
    listener._channels[7] = ci
    listener._apply_update(7, _make_status(7, 10**18, 480), 10**18, 480)
    clock.now += 0.5
    assert ci.anchor_age_s() == 0.5


def test_discovery_and_poll_stamp_what_they_decode(clock):
    """Both build the ChannelInfo from a packet read a moment before."""
    from pathlib import Path
    root = Path(discovery.__file__).parent
    for name in ("discovery.py", "control.py"):
        src = (root / name).read_text()
        assert src.count("gps_time=status.get(") == src.count(".mark_anchor_received()"), name
    ci = _with_pair().mark_anchor_received()
    assert ci.anchor_age_s() == 0.0 and ci.get_anchor() == (10**18, 480)
    assert _make_channel(7).mark_anchor_received().anchor_age_s() is None


def test_age_is_not_a_constructor_field():
    """Positional construction in five downstream repos must not shift."""
    assert [f.name for f in dataclasses.fields(ChannelInfo)][-2:] == [
        "output_channels", "refused"]
