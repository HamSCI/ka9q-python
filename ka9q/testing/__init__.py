"""ka9q.testing: the stream-break contract as a replay harness.

replay() plays a scripted Scenario (short loss, a long fill, radiod
restarts, a reaped channel, a client restart, a channel that never starts,
an RTP wrap) through the real MultiStream, with no sockets and no threads,
and hands each delivery to the caller's on_samples exactly as a live
stream would.  A client's tests run it to check that their output resumes
when their policy says and that every label they write stays true.

    from ka9q.testing import SCENARIOS, replay

    for scenario in SCENARIOS.values():
        result = replay(scenario, on_samples=my_client.on_samples)
"""
from .replay import ReplayResult, expected_sample, replay
from .scenarios import (SCENARIOS, ChannelReaped, GapStorm, Packets,
                        RadiodRestart, Repeat, RtpJump, Scenario,
                        SequenceRestart, Silence, StartRtpNear)

__all__ = [
    "SCENARIOS", "Scenario", "ReplayResult", "replay", "expected_sample",
    "Packets", "Silence", "Repeat", "GapStorm", "RadiodRestart", "RtpJump",
    "SequenceRestart", "StartRtpNear", "ChannelReaped",
]
