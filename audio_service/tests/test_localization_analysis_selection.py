"""Operator exclusions affect analysis denominators, never raw evidence."""
import json
import pytest

from m1_replay_test_fixtures import COMPARE, comparison_bundle


@pytest.fixture
def bundle(tmp_path):
    return comparison_bundle(tmp_path)


def exclusion(bundle):
    item=next(r for r in bundle.dataset["recordings"] if r["kind"]=="negative")
    value={"schema":"m1-localization-analysis-exclusions/v1",
           "dataset_file":"verification-dataset.json",
           "dataset_sha256":COMPARE.EVALUATE.file_sha256(bundle.root/"verification-dataset.json"),
           "exclusions":[{"wav_path":item["wav_path"],"sha256":item["sha256"],
                          "source":"operator_report","reason":"Operator reported test audio in ambient control"}]}
    path=bundle.root/"analysis-exclusions.json"
    path.write_text(json.dumps(value),encoding="utf-8")
    return path,value,item


def test_exclusion_preserves_raw_files_and_removes_negative_from_denominator(bundle):
    _,_,item=exclusion(bundle)
    before={p.name:p.read_bytes() for p in bundle.root.iterdir() if p.is_file()}
    report=COMPARE.compare(bundle.root)
    assert report["recording_counts"]=={"positive_trials":1,"negative_trials":0}
    assert report["source_recording_counts_before_exclusions"]=={"positive":1,"negative":1}
    assert report["analysis_selection"]["excluded"][0]["wav_path"]==item["wav_path"]
    assert all(t["kind"]=="positive" for t in report["baseline"]["trials"])
    assert before=={p.name:p.read_bytes() for p in bundle.root.iterdir() if p.is_file()}


@pytest.mark.parametrize("change",["dataset_hash","wav_hash","missing_reason","unknown_wav","duplicate"])
def test_invalid_or_stale_exclusion_is_rejected(bundle,change):
    path,value,_=exclusion(bundle)
    if change=="dataset_hash": value["dataset_sha256"]="0"*64
    if change=="wav_hash": value["exclusions"][0]["sha256"]="0"*64
    if change=="missing_reason": value["exclusions"][0]["reason"]=""
    if change=="unknown_wav": value["exclusions"][0]["wav_path"]="unknown.wav"
    if change=="duplicate": value["exclusions"].append(dict(value["exclusions"][0]))
    path.write_text(json.dumps(value),encoding="utf-8")
    with pytest.raises(ValueError): COMPARE.compare(bundle.root)


def test_excluded_wav_still_requires_valid_integrity(bundle):
    _,_,item=exclusion(bundle)
    with (bundle.root/item["wav_path"]).open("ab") as target: target.write(b"corrupted")
    with pytest.raises(ValueError,match="hash mismatch"): COMPARE.compare(bundle.root)
