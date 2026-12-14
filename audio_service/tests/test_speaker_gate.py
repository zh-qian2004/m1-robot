from types import SimpleNamespace

from speaker_gate import TargetSpeakerStreamGate


def frame(sequence, mono=None):
    captured = float(mono if mono is not None else sequence * .02)
    return SimpleNamespace(
        sequence=sequence,
        captured_at_ns=int(captured * 1_000_000_000),
        pcm=b"x",
    )


def started(turn="turn-1", start=1, mono=None):
    return {
        "type": "speaker.turn.started",
        "speaker_turn_id": turn,
        "audio_start_sequence": start,
        "audio_start_captured_mono": mono,
    }


def identity(speaker_id, *, turn="turn-1", status="verified"):
    return {
        "type": "speaker.identity",
        "speaker_turn_id": turn,
        "status": status,
        "speaker_id": speaker_id,
    }


def ended(turn="turn-1"):
    return {
        "type": "speaker.turn.ended",
        "speaker_turn_id": turn,
    }


def localized(speaker_id="target", score=.56, at=10.0, turn="turn-1", start=None,
              status="candidate"):
    event = {
        "type": "speaker.identity.localized_candidate",
        "speaker_turn_id": turn,
        "status": status,
        "speaker_id": speaker_id,
        "confidence": score,
        "audio_end_captured_mono": at,
    }
    if start is not None:
        event["audio_start_captured_mono"] = start
    return event


def test_gate_is_transparent_when_no_target_is_selected():
    target = {"value": None}
    gate = TargetSpeakerStreamGate(lambda: target["value"])

    assert [item.sequence for item in gate.accept_frame(frame(1))] == [1]
    target["value"] = "target"
    assert gate.accept_frame(frame(2))[0].pcm == b"\x00"
    target["value"] = None
    assert [item.sequence for item in gate.accept_frame(frame(3))] == [3]


def test_end_of_turn_identity_never_releases_held_audio():
    outcomes = []
    gate = TargetSpeakerStreamGate(lambda: "target", on_outcome=outcomes.append)
    for sequence in range(1, 5):
        assert gate.accept_frame(frame(sequence))[0].pcm == b"\x00"
    gate.observe(started(start=2))
    for sequence in range(5, 8):
        assert gate.accept_frame(frame(sequence))[0].pcm == b"\x00"

    assert gate.observe(identity("target")) == []
    assert outcomes == []
    assert gate.observe(ended()) == []
    assert outcomes == ["localized_window_rejected"]

    gate.observe(started("turn-2", 8))
    assert gate.accept_frame(frame(8))[0].pcm == b"\x00"
    assert gate.observe(identity("other", turn="turn-2")) == []
    assert outcomes == ["localized_window_rejected"]
    assert gate.observe(ended("turn-2")) == []
    assert outcomes[-1] == "localized_window_rejected"


def test_provisional_identity_is_not_a_dialogue_gate():
    gate = TargetSpeakerStreamGate(lambda: "target")
    gate.observe(started())
    assert gate.accept_frame(frame(1))[0].pcm == b"\x00"

    assert gate.observe({
        "type": "speaker.identity.provisional",
        "speaker_turn_id": "turn-1",
        "status": "candidate",
        "speaker_id": "target",
        "confidence": .99,
    }) == []
    assert gate.accept_frame(frame(2))[0].pcm == b"\x00"


def test_one_centralized_candidate_releases_the_turn():
    outcomes = []
    gate = TargetSpeakerStreamGate(lambda: "target", on_outcome=outcomes.append)
    gate.observe(started())
    assert gate.accept_frame(frame(1))[0].pcm == b"\x00"

    released = gate.observe(localized(score=.45, at=10.0))
    assert [item.sequence for item in released] == [1]
    assert outcomes == ["target_allowed_localized"]
    assert [item.sequence for item in gate.accept_frame(frame(2))] == [2]

    gate.observe(started("turn-2", 3))
    assert gate.accept_frame(frame(3))[0].pcm == b"\x00"
    assert gate.observe(localized(speaker_id="other", score=.99, at=11.0)) == []
    assert gate.accept_frame(frame(4))[0].pcm == b"\x00"


def test_admitted_turn_returns_to_continuous_zero_pcm_after_end():
    gate = TargetSpeakerStreamGate(lambda: "target", frame_ms=20)
    gate.observe(started())
    gate.accept_frame(frame(1))
    gate.observe(localized())

    assert gate.observe(ended()) == []
    assert gate.accept_frame(frame(2))[0].pcm == b"\x00"
    assert gate.accept_frame(frame(3))[0].pcm == b"\x00"
    assert gate.accept_frame(frame(4))[0].pcm == b"\x00"


def test_new_speaker_turn_remains_zero_until_target_is_identified():
    gate = TargetSpeakerStreamGate(lambda: "target", frame_ms=20)
    gate.observe(started())
    gate.accept_frame(frame(1))
    gate.observe(localized())
    gate.observe(ended())
    assert gate.accept_frame(frame(2))[0].pcm == b"\x00"

    gate.observe(started("turn-2", 3))
    assert gate.accept_frame(frame(3))[0].pcm == b"\x00"
    assert gate.accept_frame(frame(4))[0].pcm == b"\x00"
    assert gate.observe(ended("turn-2")) == []
    assert gate.accept_frame(frame(5))[0].pcm == b"\x00"


def test_unknown_audio_before_target_window_is_not_replayed():
    gate = TargetSpeakerStreamGate(lambda: "target")
    gate.observe(started(mono=10.0))
    gate.accept_frame(frame(1, 10.10))
    gate.accept_frame(frame(2, 10.30))
    gate.accept_frame(frame(3, 10.55))

    released = gate.observe(localized(start=10.25, at=10.762))
    assert [item.sequence for item in released] == [2, 3]


def test_negative_window_closes_and_later_target_window_reopens_same_turn():
    outcomes = []
    gate = TargetSpeakerStreamGate(lambda: "target", on_outcome=outcomes.append)
    gate.observe(started(mono=10.0))
    gate.accept_frame(frame(1, 10.10))

    assert [item.sequence for item in gate.observe(
        localized(start=10.0, at=10.512)
    )] == [1]
    assert [item.sequence for item in gate.accept_frame(frame(2, 10.55))] == [2]

    assert gate.observe(localized(
        speaker_id=None, status="unknown", start=10.256, at=10.768
    )) == []
    assert gate.accept_frame(frame(3, 10.80))[0].pcm == b"\x00"

    released = gate.observe(localized(start=10.512, at=11.024))
    assert [item.sequence for item in released] == [3]
    assert outcomes == [
        "target_allowed_localized",
        "localized_window_revoked",
        "target_allowed_localized",
    ]


def test_forwarding_closes_when_target_is_not_reconfirmed_in_time():
    now = {"value": 100.0}
    outcomes = []
    gate = TargetSpeakerStreamGate(
        lambda: "target",
        candidate_timeout_ms=800,
        on_outcome=outcomes.append,
        clock=lambda: now["value"],
    )
    gate.observe(started(mono=10.0))
    gate.accept_frame(frame(1, 10.1))
    gate.observe(localized(start=10.0, at=10.512))

    now["value"] += .8
    assert [item.sequence for item in gate.accept_frame(frame(2, 10.6))] == [2]
    now["value"] += .001
    assert gate.accept_frame(frame(3, 10.7))[0].pcm == b"\x00"
    assert outcomes[-1] == "localized_confirmation_timeout"


def test_new_target_window_refreshes_confirmation_timeout():
    now = {"value": 100.0}
    gate = TargetSpeakerStreamGate(
        lambda: "target", candidate_timeout_ms=800,
        clock=lambda: now["value"],
    )
    gate.observe(started(mono=10.0))
    gate.accept_frame(frame(1, 10.1))
    gate.observe(localized(start=10.0, at=10.512))

    now["value"] += .7
    gate.observe(localized(start=10.256, at=10.768))
    now["value"] += .7
    assert [item.sequence for item in gate.accept_frame(frame(2, 10.9))] == [2]


def test_candidate_before_turn_start_is_applied_when_windows_overlap():
    gate = TargetSpeakerStreamGate(lambda: "target")
    gate.accept_frame(frame(1, 20.0))
    assert gate.observe(localized(start=19.7, at=20.212)) == []

    released = gate.observe(started(mono=19.9))
    assert [item.sequence for item in released] == [1]
