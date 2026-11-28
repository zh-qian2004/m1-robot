"""Embedding-stage evaluator tests. No microphone, network, model or recordings."""
import copy
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/evaluate_speaker_embeddings.py"
spec = importlib.util.spec_from_file_location("embedding_evaluator", SCRIPT)
evaluator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluator)


def sample(index, label="A", phase="learn", embedding=(1, 0, 0), **changes):
    item = {"id": f"s{index}", "phase": phase, "label": label, "embedding": list(embedding),
        "audio_ms": 2500, "evidence_turns": 1,
        "quality": {"snr_db": 25, "clip_ratio": 0, "playback_frames": 0, "near_end_frames": 0},
        "start_sequence": index * 200 + 1, "end_sequence": index * 200 + 125,
        "observed_at": 1000 + index * 4, "source": {"test": True}}
    item.update(changes)
    return item


def dataset(samples, known=("A",)):
    return {"schema": evaluator.SCHEMA, "known_labels": list(known), "samples": samples}


CONFIG = {"threshold": .3, "min_margin": .04, "min_audio_ms": 1000, "learning": {"enabled": False}}


def test_register_then_frozen_identification_and_unknown_rejection():
    data = dataset([sample(i) for i in range(4)] + [sample(4, phase="evaluate"),
        sample(5, label="B", phase="evaluate", embedding=(0, 1, 0))])
    before, cfg = copy.deepcopy(data), copy.deepcopy(CONFIG)
    result = evaluator.evaluate(data, CONFIG)
    report = result["report"]
    assert report["registered"] == 1
    assert report["metrics"]["correct_known"] == 1
    assert report["metrics"]["correct_reject"] == 1
    assert report["evaluation_registry_unchanged"]
    assert not report["unregistered_known_labels"]
    assert data == before and CONFIG == cfg
    assert next(iter(result["profiles"].values()))["enhancement_count"] == 0


def test_failed_registration_is_a_known_miss_not_an_unknown_success():
    result = evaluator.evaluate(dataset([sample(0), sample(1, phase="evaluate")]), CONFIG)
    report = result["report"]
    assert report["registered"] == 0
    assert report["unregistered_known_labels"] == ["A"]
    assert report["metrics"]["missed_known"] == 1
    assert report["metrics"]["correct_reject"] == 0


def test_mixed_labels_create_visible_contaminated_registration():
    items = [sample(i, label="A" if i % 2 == 0 else "B") for i in range(4)]
    items += [sample(4, label="B", phase="evaluate")]
    report = evaluator.evaluate(dataset(items), CONFIG)["report"]
    assert report["registered"] == 1
    assert report["contaminated_registrations"] == 1
    assert not report["label_bindings"]
    assert report["metrics"]["false_accept"] == 1


def test_quality_filter_and_no_evaluation_are_explicit():
    items = [sample(i, quality={"snr_db": 1, "clip_ratio": 0,
        "playback_frames": 0, "near_end_frames": 0}) for i in range(4)]
    report = evaluator.evaluate(dataset(items), CONFIG)["report"]
    assert report["registered"] == 0
    assert report["decisions"]["learn.low_snr"] == 4
    assert report["evaluation_registry_unchanged"] is None
    assert report["known_labels_without_evaluation"] == ["A"]


@pytest.mark.parametrize("change", [
    {"embedding": [float("nan"), 1, 0]}, {"embedding": [0, 0, 0]},
    {"start_sequence": -1}, {"end_sequence": 0}, {"observed_at": float("inf")},
    {"quality": {"snr_db": 25, "clip_ratio": 2}}, {"label": ""},
])
def test_invalid_input_is_rejected(change):
    with pytest.raises(ValueError):
        evaluator.evaluate(dataset([sample(0, **change)]), CONFIG)


def test_phase_order_duplicates_dimensions_and_time_order_are_rejected():
    for items in ([sample(0, phase="evaluate"), sample(1)],
                  [sample(0), sample(0)],
                  [sample(0), sample(1, embedding=(1, 0))],
                  [sample(0), sample(1, observed_at=999)]):
        with pytest.raises(ValueError):
            evaluator.evaluate(dataset(items), CONFIG)
