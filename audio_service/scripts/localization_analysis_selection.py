"""Hash-bound analysis exclusions preserve original recordings and labels."""
import hashlib
import json
from pathlib import Path

SCHEMA = "m1-localization-analysis-exclusions/v1"


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_selection(session, dataset_path, dataset, path=None):
    session, dataset_path = Path(session).resolve(), Path(dataset_path).resolve()
    path = Path(path).resolve() if path is not None else session / "analysis-exclusions.json"
    if not path.exists():
        return {"path":None,"sha256":None,"excluded":[]}
    if path.stat().st_size > 1024*1024:
        raise ValueError("analysis exclusion file is too large")
    value = json.loads(path.read_text(encoding="utf-8"))
    if (value.get("schema") != SCHEMA or value.get("dataset_sha256") != sha256(dataset_path)
            or value.get("dataset_file") != dataset_path.name):
        raise ValueError("analysis exclusions do not match the source dataset")
    entries = value.get("exclusions")
    if not isinstance(entries,list):
        raise ValueError("analysis exclusions must be a list")
    source = {item["wav_path"]:item for item in dataset["recordings"]}
    seen, result = set(), []
    for item in entries:
        name = item.get("wav_path")
        if name not in source or name in seen:
            raise ValueError("unknown or duplicate excluded recording")
        recorded = source[name]
        reason = item.get("reason")
        if (not isinstance(reason,str) or not reason.strip()
                or item.get("source") != "operator_report"
                or item.get("sha256") != recorded.get("sha256")
                or recorded.get("included") is not True):
            raise ValueError("excluded recording lacks a hash-bound operator reason")
        seen.add(name)
        result.append({"wav_path":name,"sha256":item["sha256"],"reason":reason,
                       "source":item["source"],"kind":recorded.get("kind"),
                       "negative_phase":recorded.get("negative_phase")})
    return {"path":str(path),"sha256":sha256(path),"excluded":result}


def select(recordings, selection):
    excluded = {item["wav_path"] for item in selection["excluded"]}
    available = {item["wav_path"] for item,_ in recordings}
    if not excluded <= available:
        raise ValueError("excluded recording was not present in validated source audio")
    retained = [(item,pcm) for item,pcm in recordings if item["wav_path"] not in excluded]
    if not retained:
        raise ValueError("no recordings remain after analysis exclusions")
    return retained
