"""Purpose isolation must survive collection, resume, and evaluator input."""
import importlib.util
import json
from pathlib import Path
import wave

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def module(name, file):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / file)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


C = module("development_collect", "collect-localization-verification.py")
E = module("development_evaluate", "evaluate-localization-verification.py")


def session(root, role="development"):
    schema, mode, filename, allowed = C.role_spec(role)
    signal = root / "signal.wav"
    with wave.open(str(signal), "wb") as target:
        target.setparams((1,2,16000,0,"NONE","not compressed"))
        target.writeframes(b"\0" * 2 * 16000 * 8)
    config = {"mode":mode,"dataset_role":role,"training_allowed":allowed,
              "room_label":"development-room","source_height_m":.4,"mic_height_m":.4,
              "angles":[0.,30.,-30.,180.],"distances":[1.,2.],"repeats":2,
              "duration_seconds":5.,"signal_file":str(signal),"signal_sha256":C.sha256(signal)}
    manifest = {"schema":"m1-localization-session/v1","mode":mode,"status":"draft_saved","config":config}
    (root/"manifest.json").write_text(json.dumps(manifest),encoding="utf-8")
    obj = type("Session", (), {"path":root,"manifest":manifest})()
    C.write_document(obj,{"identity":{}},[],room="development-room",source_height=.4,
                     angles=config["angles"],distances=config["distances"],repeats=2,completed=False,mic_height=.4)
    return obj, filename


def test_default_stays_verification_and_development_requires_explicit_role():
    base = ["--room-label","room","--source-height-m",".4"]
    assert C.parse_args(base).dataset_role == "verification_only"
    assert C.parse_args(base+["--dataset-role","development"]).dataset_role == "development"


def test_development_has_separate_schema_index_and_can_resume_without_role_override(tmp_path):
    _, name = session(tmp_path)
    assert name == "development-dataset.json"
    assert not (tmp_path/"verification-dataset.json").exists()
    data = json.loads((tmp_path/name).read_text())
    assert data["schema"] == "m1-localization-development/v1"
    assert data["training_allowed"] is True
    args = C.parse_args(["--resume",str(tmp_path)])
    resumed, _, accepted, _ = C.resume_session(tmp_path,args)
    assert args.dataset_role == "development"
    assert resumed.manifest["mode"] == "localization_development"
    assert accepted == []


@pytest.mark.parametrize("role,override", [("development","verification_only"),("verification_only","development")])
def test_cannot_relabel_existing_session_on_resume(tmp_path,role,override):
    _, name = session(tmp_path,role)
    before = {p.name:p.read_bytes() for p in (tmp_path/name,tmp_path/"manifest.json")}
    with pytest.raises(C.CLI.CalibrationError, match="用途"):
        C.resume_session(tmp_path,C.parse_args(["--resume",str(tmp_path),"--dataset-role",override]))
    assert before == {p.name:p.read_bytes() for p in (tmp_path/name,tmp_path/"manifest.json")}


def test_rejects_ambiguous_dual_indexes(tmp_path):
    _, name = session(tmp_path)
    (tmp_path/"verification-dataset.json").write_bytes((tmp_path/name).read_bytes())
    with pytest.raises(C.CLI.CalibrationError, match="唯一"):
        C.resume_session(tmp_path,C.parse_args(["--resume",str(tmp_path)]))


@pytest.mark.parametrize("field,bad", [("training_allowed",False),("schema","m1-localization-independent-verification/v1")])
def test_rejects_inconsistent_development_identity(tmp_path,field,bad):
    _, name = session(tmp_path)
    data = json.loads((tmp_path/name).read_text())
    data[field] = bad
    (tmp_path/name).write_text(json.dumps(data),encoding="utf-8")
    with pytest.raises(C.CLI.CalibrationError):
        C.resume_session(tmp_path,C.parse_args(["--resume",str(tmp_path)]))


def test_independent_evaluator_rejects_development_even_if_completed(tmp_path):
    _, name = session(tmp_path)
    data = json.loads((tmp_path/name).read_text())
    data["completed"] = True
    with pytest.raises(ValueError,match="schema"):
        E.validate_dataset(tmp_path,data,{})


def test_development_plan_freezes_role(tmp_path):
    path = SCRIPTS.parent/"config/sampling-plans/phone-coarse-speaking-height.json"
    plan = json.loads(path.read_text())
    plan["dataset_role"] = "development"
    target = tmp_path/"plan.json"
    target.write_text(json.dumps(plan),encoding="utf-8")
    assert C.parse_args(["--plan",str(target),"--preview-plan"]).dataset_role == "development"
    with pytest.raises(SystemExit):
        C.parse_args(["--plan",str(target),"--preview-plan","--dataset-role","verification_only"])
