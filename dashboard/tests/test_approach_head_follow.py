import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from approach_head_follow import ApproachHeadFollow
from head_command import HeadCommandError


def message(track_id, x1, x2):
    return [track_id, x1, .1, x2, .9, 0, 1, 0, 1, 1, 1]


def test_vendor_box_crossing_frame_edge_still_locks_and_controls_head():
    sent = []
    follow = ApproachHeadFollow(lambda: ("approach", 100., "approaching"),
        lambda: {"received_mono": 100., "yaw_deg": 0., "pitch_deg": -28.51},
        lambda **command: sent.append(command), pitch_feedback_offset_deg=3.51, clock=lambda: 100.)
    # Reconstructed from the 18:39 follow log in the vendor's 640x640 frame.
    box = [18, 351.84 / 640, 1.87 / 640, 510.73 / 640, 643.00 / 640, 0, 1, 0, 1, 1, 1]
    follow.observe(box)
    follow.tick()
    assert follow.snapshot()["locked_track_id"] == 18
    assert follow.snapshot()["clipped_boxes"] == 1
    assert len(sent) == 1 and sent[0]["yaw"] < 0

    follow.observe([18, .8, .1, 1.2, 1.01, 0, 1, 0, 1, 1, 1])
    assert follow.snapshot()["observed_center_x"] == .9
    follow.observe([18, 1.1, .1, 1.2, .9, 0, 1, 0, 1, 1, 1])
    assert follow.snapshot()["observed_track_id"] is None
    assert follow.snapshot()["rejected_boxes"] == 1
    assert sent[0]["cancelled"]()


def test_tracks_vendor_id_and_holds_on_loss_id_change_or_stop():
    now = [100.0]
    context = [("approach-1", 100., "acquiring")]
    sent = []

    def move(**command):
        assert not command.pop("cancelled")()
        sent.append(command)

    follow = ApproachHeadFollow(lambda: context[0],
        lambda: {"received_mono": now[0], "yaw_deg": 5., "pitch_deg": -28.51},
        move, pitch_feedback_offset_deg=3.51, clock=lambda: now[0])
    follow.observe(message(15, .1, .3))
    follow.tick()
    assert follow.snapshot()["locked_track_id"] == 15
    assert not sent

    context[0] = ("approach-1", 100., "approaching")
    follow.tick()
    assert sent[0]["yaw"] == 35.
    assert sent[0]["pitch"] == 25.

    for frame in (message(15, .4, .6), message(16, .6, .9), [-2., 0.], []):
        now[0] += .11
        follow.observe(frame)
        follow.tick()
    assert len(sent) == 1

    context[0] = None
    follow.observe(message(15, .6, .9))
    follow.tick()
    assert len(sent) == 1

    context[0] = ("approach-2", now[0]+.01, "approaching")
    follow.tick()
    assert follow.snapshot()["locked_track_id"] is None
    assert len(sent) == 1
    now[0] += .02
    follow.observe(message(16, .6, .9))
    follow.tick()
    assert follow.snapshot()["locked_track_id"] == 16
    assert sent[-1]["yaw"] == -20.


def test_updates_centring_goal_on_consecutive_frames_without_short_steps():
    now = [100.]
    pose = {"received_mono": 100., "yaw_deg": 5., "pitch_deg": -28.51}
    sent = []
    follow = ApproachHeadFollow(lambda: ("approach-1", 100., "approaching"),
        lambda: pose, lambda **command: sent.append(command),
        pitch_feedback_offset_deg=3.51, clock=lambda: now[0])

    def frame(yaw, center):
        pose.update(received_mono=now[0], yaw_deg=yaw)
        follow.observe(message(15, center-.05, center+.05))
        follow.tick()
        now[0] += .09

    frame(5., .20)
    frame(8., .26)
    frame(11., .29)  # The head is already moving toward the same goal.
    frame(12., .10)

    assert [round(command["yaw"], 1) for command in sent] == [35., 32., 38.]


def test_queued_head_command_is_cancelled_on_stop_and_stale_frames_are_ignored():
    now = [100.0]
    context = [("approach-1", 100., "approaching")]
    attempted = []

    def move(**command):
        attempted.append(command)
        context[0] = None
        assert command["cancelled"]()
        raise HeadCommandError("head_command_cancelled", "test stop")

    follow = ApproachHeadFollow(lambda: context[0],
        lambda: {"received_mono": now[0], "yaw_deg": 0., "pitch_deg": -28.51},
        move, pitch_feedback_offset_deg=3.51, clock=lambda: now[0])
    follow.observe(message(15, .1, .3))
    now[0] += .31
    follow.tick()
    assert not attempted
    follow.observe(message(15, .1, .3))
    follow.tick()
    assert len(attempted) == 1
    assert follow.snapshot()["command_count"] == 0


def test_new_frames_do_not_wait_for_a_pending_head_command():
    sending, release, finished = (threading.Event() for _ in range(3))
    cancelled = []

    def move(**command):
        sending.set()
        release.wait(1.)
        cancelled.append(command["cancelled"]())
        finished.set()
        raise HeadCommandError("head_command_cancelled", "test new frame")

    follow = ApproachHeadFollow(lambda: ("approach-1", 100., "approaching"),
        lambda: {"received_mono": 100., "yaw_deg": 0., "pitch_deg": -28.51},
        move, pitch_feedback_offset_deg=3.51, clock=lambda: 100.)
    follow.start()
    try:
        follow.observe(message(15, .1, .3))
        assert sending.wait(.5)
        follow.observe(message(16, .5, .8))
        assert follow.snapshot()["observed_track_id"] == 16
        assert not finished.is_set()
        release.set()
        assert finished.wait(.5)
        assert cancelled == [True]
    finally:
        release.set()
        follow.close()
