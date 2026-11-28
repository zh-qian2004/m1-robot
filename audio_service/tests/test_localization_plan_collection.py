"""Collector integration tests: real session files, synthetic audio, no devices."""
from __future__ import annotations

import copy
import importlib.util
import json
import math
from pathlib import Path
from types import SimpleNamespace
import wave

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


COLLECT = load("m1_plan_collection_integration", "collect-localization-verification.py")
EVALUATE = load("m1_plan_evaluation_integration", "evaluate-localization-verification.py")
MODEL = {"templates": [{"azimuth_deg": 0.0}]}
FROZEN = {"identity": {"model_sha256": EVALUATE.canonical_sha256(MODEL)}, "active_model": MODEL}


def plan_value(**overrides):
    return {
        "schema": "m1-localization-sampling-plan/v1",
        "area": {"width_m": 1, "depth_m": 1},
        "mic_height_m": .35,
        "mic_height_estimated": True,
        "source_height_m": None,
        "room_label": None,
        "scope": "near_field_grid",
        "repeats": 1,
        "duration_seconds": 2,
        "playback": {"device": "computer_builtin", "channel": "left",
                     "require_effective_single_source": True},
        "points": [{"id": "front_left", "x_m": .4, "y_m": .2}],
        **overrides,
    }


def write_plan(root, value=None):
    path = root / "plan.json"
    path.write_text(json.dumps(plan_value() if value is None else value), encoding="utf-8")
    return path


def forbid(*args, **kwargs):
    raise AssertionError("unexpected hardware/network/session operation")


@pytest.fixture
def no_hardware(monkeypatch):
    monkeypatch.setattr(COLLECT.CLI, "SshTunnel", forbid)
    monkeypatch.setattr(COLLECT.CLI, "HttpClient", forbid)
    monkeypatch.setattr(COLLECT.GEOMETRY, "SignalPlayer", forbid)
    monkeypatch.setattr(COLLECT.STEERING, "record_raw", forbid)


def test_preview_needs_no_room_or_source_height_and_has_no_side_effects(tmp_path, monkeypatch, no_hardware, capsys):
    plan = write_plan(tmp_path)
    monkeypatch.setattr(COLLECT.CLI, "SessionLog", forbid)
    monkeypatch.setattr(COLLECT.GEOMETRY, "generate_calibration_signal", forbid)
    assert COLLECT.main(["--plan", str(plan), "--preview-plan"]) == 0
    printed = capsys.readouterr().out
    assert "front_left" in printed and "0.35" in printed
    assert "待" in printed and "near_field_grid" in printed
    assert list(tmp_path.iterdir()) == [plan]


def test_explicit_points_do_not_expand_to_a_cartesian_product(tmp_path):
    plan = write_plan(tmp_path, plan_value(points=[
        {"id": "p", "x_m": .4, "y_m": .2},
        {"id": "q", "x_m": -.3, "y_m": .15},
    ], repeats=2))
    args = COLLECT.parse_args(["--plan", str(plan), "--preview-plan"])
    trials = COLLECT.session_trials(args)
    assert len(args.distances) == len(args.angles) == 2
    assert len(trials) == 4  # The angle/distance product would incorrectly yield 8.
    assert len({(distance, angle) for distance, angle, _ in trials}) == 2


def test_source_height_is_not_inferred_from_microphone_height(tmp_path):
    plan = write_plan(tmp_path)
    with pytest.raises(SystemExit):
        COLLECT.parse_args(["--plan", str(plan), "--room-label", "lab", "--single-source-confirmed"])
    with pytest.raises(SystemExit):
        COLLECT.parse_args(["--plan", str(plan), "--room-label", "lab", "--source-height-m", ".5"])
    args = COLLECT.parse_args(["--plan", str(plan), "--room-label", "lab",
                              "--source-height-m", ".5", "--single-source-confirmed"])
    distance, angle, _ = COLLECT.session_trials(args)[0]
    point = COLLECT.placement_metadata(args, distance, angle)
    assert args.source_height_m == .5 and args.mic_height_m == .35
    assert point["expected_elevation_deg"] == pytest.approx(math.degrees(math.atan2(.15, distance)))
    assert point["slant_distance_m"] == pytest.approx(math.hypot(distance, .15))
    assert point["microphone_height_estimated"] is True


def test_playback_probe_uses_only_selected_channel_without_robot_or_session(tmp_path, monkeypatch, no_hardware):
    plan = write_plan(tmp_path)
    monkeypatch.setattr(COLLECT.CLI, "SessionLog", forbid)
    monkeypatch.setattr(COLLECT.CLI.time, "sleep", forbid)
    observed = []

    class FakePlayer:
        def __init__(self, path):
            self.path = Path(path)

        def start(self):
            COLLECT.PLAYBACK.validate_playback_file(self.path, "right", 6)
            observed.append(self.path)

        def wait(self):
            observed.append("completed")

        def stop(self):
            observed.append("stopped")

    monkeypatch.setattr(COLLECT.GEOMETRY, "SignalPlayer", FakePlayer)
    assert COLLECT.main(["--plan", str(plan), "--test-playback", "--playback-channel", "right",
                         "--test-playback-duration", "6"]) == 0
    assert observed[1:] == ["completed", "stopped"]
    assert not observed[0].exists()  # Temporary playback data is cleaned after the probe.
    assert list(tmp_path.iterdir()) == [plan]


@pytest.mark.parametrize("seconds", ["nan", "inf", "0", "16"])
def test_playback_duration_rejects_unbounded_or_invalid_values(seconds):
    with pytest.raises(SystemExit):
        COLLECT.parse_args(["--test-playback", "--test-playback-duration", seconds])


def test_playback_duration_cannot_silently_change_a_capture():
    with pytest.raises(SystemExit):
        COLLECT.parse_args(["--preview-plan", "--test-playback-duration", "6"])


def test_phone_plan_requires_phone_output_but_preview_remains_offline(tmp_path):
    plan = write_plan(tmp_path, plan_value(playback={"device": "phone_file", "channel": "right"}))
    assert COLLECT.parse_args(["--plan", str(plan), "--preview-plan"]).external_playback is False
    with pytest.raises(SystemExit):
        COLLECT.parse_args(["--plan", str(plan), "--test-playback"])
    plan.write_text(json.dumps(plan_value()), encoding="utf-8")
    with pytest.raises(SystemExit):
        COLLECT.parse_args(["--plan", str(plan), "--preview-plan", "--external-playback"])


def test_external_mode_cannot_accidentally_play_locally(tmp_path, monkeypatch, no_hardware):
    monkeypatch.setattr(COLLECT.CLI, "SessionLog", forbid)
    with pytest.raises(SystemExit):
        COLLECT.main(["--test-playback", "--external-playback"])
    with pytest.raises(SystemExit):
        COLLECT.main(["--external-playback", "--room-label", "test", "--source-height-m", ".4"])


@pytest.mark.parametrize("failure,expected", [("device unavailable", 1), ("interrupt", 130)])
def test_playback_probe_reports_late_failure_and_stops(tmp_path, monkeypatch, no_hardware, capsys,
                                                      failure, expected):
    observed = []

    class FakePlayer:
        def __init__(self, path):
            observed.append(Path(path))

        def start(self):
            pass

        def wait(self):
            if failure == "interrupt":
                raise KeyboardInterrupt()
            raise COLLECT.CLI.CalibrationError(failure)

        def stop(self):
            observed.append("stopped")

    monkeypatch.setattr(COLLECT.GEOMETRY, "SignalPlayer", FakePlayer)
    monkeypatch.setattr(COLLECT.CLI, "SessionLog", forbid)
    assert COLLECT.main(["--test-playback"]) == expected
    assert observed[-1] == "stopped"
    assert not observed[0].exists()
    if expected == 1:
        assert failure in capsys.readouterr().err


class CaptureHarness:
    def __init__(self, monkeypatch, root):
        self.root = root
        self.output_root = root / "sessions"
        self.plan = write_plan(root)
        self.recordings = []
        self.players = []
        self.external = False
        self.interrupt_label = None
        self.fail_after_negative = False
        self.version_calls = 0
        monkeypatch.setattr(COLLECT.CLI, "SshTunnel", forbid)
        monkeypatch.setattr(COLLECT.CLI, "HttpClient", lambda url: object())
        monkeypatch.setattr(COLLECT.CLI, "RecordingClient", lambda client, session: object())
        monkeypatch.setattr(COLLECT.CLI, "wait_ready", lambda *args: None)
        monkeypatch.setattr(COLLECT.CLI.time, "sleep", lambda seconds: None)
        monkeypatch.setattr(COLLECT, "fixed_version", self.version)
        monkeypatch.setattr(COLLECT.STEERING, "record_raw", self.record_raw)
        harness = self

        class FakePlayer:
            def __init__(self, path):
                self.path = Path(path)
                self.playing = False
                harness.players.append(self)

            def start(self):
                COLLECT.PLAYBACK.validate_playback_file(self.path, "left", 5)
                self.playing = True

            def stop(self):
                self.playing = False

            def check_playing(self):
                assert self.playing

        monkeypatch.setattr(COLLECT.GEOMETRY, "SignalPlayer", FakePlayer)
        self.monkeypatch = monkeypatch

    def version(self, client):
        self.version_calls += 1
        if self.fail_after_negative and self.version_calls >= 4:
            return {"identity": {"model_sha256": "changed"}, "active_model": {}}
        return copy.deepcopy(FROZEN)

    def record_raw(self, client, session, label, duration, destination, check):
        check()
        assert not destination.exists()
        assert not destination.with_suffix(".wav.part").exists()
        if self.external:
            assert not self.players
        elif label.startswith("verify_"):
            assert self.players[-1].playing
        else:
            assert not self.players[-1].playing
        frames = round(duration * 16000)
        with wave.open(str(destination), "wb") as output:
            output.setnchannels(6)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(b"\0" * frames * 12)
        session.audio_saved(label, f"fake-{len(self.recordings)}", destination, frames)
        self.recordings.append(destination)
        if self.interrupt_label == label:
            self.interrupt_label = None
            raise KeyboardInterrupt()
        return {"recording_id": f"fake-{len(self.recordings)}", "frames": frames,
                "wav_path": destination.name, "service": {"status": "completed"}}

    def collect(self, answers, *, resume=None):
        answers = iter(answers)
        self.monkeypatch.setattr("builtins.input", lambda message: next(answers))
        common = ["--url", "http://example.invalid"]
        if resume:
            return COLLECT.main([*common, "--resume", str(resume)])
        return COLLECT.main([*common, "--plan", str(self.plan), "--room-label", "lab-test",
                             "--source-height-m", ".5", "--single-source-confirmed",
                             "--source-description", "laptop left speaker; low fixed volume",
                             "--output-root", str(self.output_root)])

    @property
    def session(self):
        paths = list(self.output_root.iterdir())
        assert len(paths) == 1
        return paths[0]

    def dataset(self):
        return json.loads((self.session / "verification-dataset.json").read_text(encoding="utf-8"))


@pytest.fixture
def harness(monkeypatch, tmp_path):
    return CaptureHarness(monkeypatch, tmp_path)


@pytest.mark.parametrize("resume", [False, True])
def test_external_capture_and_resume_never_play_locally_and_keep_exact_phone_file(harness, monkeypatch, resume):
    value = plan_value()
    value["playback"]["device"] = "phone_file"
    harness.plan.write_text(json.dumps(value), encoding="utf-8")
    harness.external = True
    monkeypatch.setattr(COLLECT.GEOMETRY, "SignalPlayer", forbid)
    mono = COLLECT.GEOMETRY.generate_calibration_signal(harness.root / "mono.wav", 8)
    signal = COLLECT.PLAYBACK.prepare_signal(mono, harness.root / "phone.wav", "left")
    answers = iter(["", "q"] if resume else ["", "", "", ""])
    monkeypatch.setattr("builtins.input", lambda message: next(answers))
    result = COLLECT.main(["--url", "http://robot.invalid", "--plan", str(harness.plan),
                          "--room-label", "test-room", "--source-height-m", ".5",
                          "--single-source-confirmed", "--external-playback", "--signal-file", str(signal),
                          "--output-root", str(harness.output_root)])
    if resume:
        assert result == 0 and harness.dataset()["completed"] is False
        result = harness.collect(["", "", ""], resume=harness.session)
    data = harness.dataset()
    assert data["playback_mode"] == "external_manual" and harness.players == []
    assert result == 0 and data["completed"] is True
    positive = next(r for r in data["recordings"] if r["kind"] == "positive")
    assert positive["playback_evidence"]["automatic_playback_verified"] is False
    assert positive["playback_evidence"]["signal_sha256"] == COLLECT.sha256(signal)
    assert COLLECT.sha256(harness.session / "playback-signal.wav") == COLLECT.sha256(signal)


def test_resume_cannot_mix_local_and_phone_sources(harness):
    assert harness.collect(["", "q"]) == 0
    args = COLLECT.parse_args(["--resume", str(harness.session),
                              "--external-playback"])
    with pytest.raises(COLLECT.CLI.CalibrationError, match="旧会话"):
        COLLECT.resume_session(harness.session, args)


def test_complete_plan_writes_frozen_labels_audio_hashes_and_routed_signal(harness):
    assert harness.collect(["", "", "", ""]) == 0
    data = harness.dataset()
    assert data["completed"] is True
    assert data["evaluation_scope"] == "near_field_grid"
    assert data["source_height_m"] == .5 and data["microphone_height_m"] == .35
    assert data["dataset_role"] == "verification_only" and data["training_allowed"] is False
    assert [r["kind"] for r in data["recordings"]] == ["negative", "positive", "negative"]
    positive = data["recordings"][1]
    assert positive["point_id"] == "front_left"
    assert positive["source_x_m"] == .4 and positive["source_y_m"] == .2
    assert positive["distance_m"] == pytest.approx(math.hypot(.4, .2))
    assert positive["expected_elevation_deg"] > 0
    for recording in data["recordings"]:
        path = harness.session / recording["wav_path"]
        assert COLLECT.sha256(path) == recording["sha256"]
        COLLECT.CLI.validate_raw_wav(path, recording["frames"])
    manifest = json.loads((harness.session / "manifest.json").read_text(encoding="utf-8"))
    config = manifest["config"]
    assert config["single_source_confirmed"] is True
    assert config["sampling_plan"] == data["sampling_plan"]
    assert COLLECT.sha256(config["signal_file"]) == config["signal_sha256"]
    COLLECT.PLAYBACK.validate_playback_file(config["signal_file"], "left", 5)
    assert all(not player.playing for player in harness.players)
    assert EVALUATE.validate_dataset(harness.session, data, MODEL) == data["recordings"]


def test_completed_grid_evaluation_keeps_scope_and_does_not_claim_project_acceptance(harness, monkeypatch):
    assert harness.collect(["", "", "", ""]) == 0
    model = harness.root / "model.json"
    model.write_text(json.dumps(MODEL), encoding="utf-8")
    monkeypatch.setattr(EVALUATE, "load_profile", lambda path: {})
    monkeypatch.setattr(EVALUATE, "Localizer", lambda config: SimpleNamespace(
        process=lambda samples: {"valid": False, "reason": "silence"}))
    result = EVALUATE.evaluate(harness.session, model, harness.root / "unused-profile.npz")
    assert result["evaluation_scope"] == "near_field_grid"
    assert result["project_acceptance_completed"] is False
    assert result["metrics"]["positive_trials"] == 1
    assert result["metrics"]["negative_trials"] == 2
    positive = next(trial for trial in result["trials"] if trial["kind"] == "positive")
    assert positive["point_id"] == "front_left"
    assert positive["microphone_height_m"] == .35


def test_model_change_stops_before_next_recording(harness):
    harness.fail_after_negative = True
    assert harness.collect(["", ""]) == 1
    assert len(harness.recordings) == 1
    assert harness.recordings[0].name == "ambient_pre.wav"
    assert harness.dataset()["completed"] is False
    assert all(not player.playing for player in harness.players)


def test_resume_after_unaccepted_positive_keeps_original_file_and_uses_new_attempt(harness):
    assert harness.collect(["", "", "q"]) == 0
    assert len(harness.dataset()["recordings"]) == 1
    original = harness.recordings[-1]
    original_hash = COLLECT.sha256(original)
    assert harness.collect(["", "", ""], resume=harness.session) == 0
    assert harness.dataset()["completed"] is True
    accepted = next(r for r in harness.dataset()["recordings"] if r["kind"] == "positive")
    assert accepted["wav_path"] != original.name
    assert "__attempt02" in accepted["wav_path"]
    assert COLLECT.sha256(original) == original_hash


@pytest.mark.parametrize("phase,first_answers,resume_answers", [
    ("ambient_pre", [""], ["", "", "", ""]),
    ("ambient_post", ["", "", "", ""], [""]),
])
def test_resume_preserves_interrupted_negative_file(harness, phase, first_answers, resume_answers):
    harness.interrupt_label = phase
    assert harness.collect(first_answers) == 130
    interrupted = harness.session / f"{phase}.wav"
    original_hash = COLLECT.sha256(interrupted)
    assert harness.collect(resume_answers, resume=harness.session) == 0
    accepted = next(r for r in harness.dataset()["recordings"] if r.get("negative_phase") == phase)
    assert accepted["wav_path"] == f"{phase}__attempt02.wav"
    assert COLLECT.sha256(interrupted) == original_hash


def test_resume_rejects_changed_playback_signal(harness):
    assert harness.collect(["q"]) == 0
    signal = harness.session / "playback-signal.wav"
    content = bytearray(signal.read_bytes())
    content[-4] ^= 1  # Change the active left channel while retaining valid WAV routing.
    signal.write_bytes(content)
    with pytest.raises(COLLECT.CLI.CalibrationError, match="哈希"):
        COLLECT.resume_session(harness.session, COLLECT.parse_args(["--resume", str(harness.session)]))


def test_resume_rejects_changed_physical_plan(harness):
    assert harness.collect(["q"]) == 0
    changed = plan_value(room_label="lab-test", source_height_m=.5,
                         points=[{"id": "front_left", "x_m": -.4, "y_m": .2}])
    write_plan(harness.root, changed)
    args = COLLECT.parse_args(["--resume", str(harness.session), "--plan", str(harness.plan)])
    with pytest.raises(COLLECT.CLI.CalibrationError, match="计划"):
        COLLECT.resume_session(harness.session, args)


def test_next_artifact_preserves_complete_and_partial_previous_attempts(tmp_path):
    (tmp_path / "ambient_pre.wav").write_bytes(b"retained")
    partial = tmp_path / "ambient_pre__attempt02.wav.part"
    partial.write_bytes(b"retained partial")
    assert COLLECT.next_artifact(SimpleNamespace(path=tmp_path), "ambient_pre").name == "ambient_pre__attempt03.wav"
    assert (tmp_path / "ambient_pre.wav").read_bytes() == b"retained"
    assert partial.read_bytes() == b"retained partial"
