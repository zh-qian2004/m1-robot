"""Deploy geometry-v2 source support while preserving the active calibration model."""
import hashlib
import json
import py_compile
import shutil
import subprocess
import tarfile
import time
import urllib.request
from pathlib import Path


AUDIO = Path("/userdata/audio_service")
DASHBOARD = Path("/userdata/developer/dashboard")
ARCHIVE = AUDIO / "data/geometry-v2-update.tgz"
GROUPS = {
    "audio_service": (AUDIO, [
        "src/localization/dsp.py", "src/localization/service.py",
        "src/localization/calibration_quality.py", "src/localization/geometry_calibration.py",
        "src/localization_main.py", "src/main.py",
        "tests/test_geometry_calibration.py", "tests/test_localization_dsp.py",
        "tests/test_localization_service.py",
    ]),
    "dashboard": (DASHBOARD, [
        "src/sound_localization_client.py", "src/main.py",
        "tests/test_sound_localization_client.py",
    ]),
}


def get(port, path):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}{path}", timeout=12) as response:
        return json.load(response)


def run(root, script):
    subprocess.run(["bash", str(root / "scripts" / script)], check=True, timeout=70)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def main():
    calibration = get(8095, "/api/audio/localization/calibration")
    if calibration.get("collecting"):
        raise RuntimeError("interactive localization calibration is running")
    motion = get(8080, "/api/motion/status").get("command") or {}
    if motion.get("phase") in ("created", "sending", "vendor_accepted", "observing", "observed_running"):
        raise RuntimeError("dashboard has an active motion command")
    if get(8080, "/api/audio/head-tracking").get("enabled"):
        raise RuntimeError("head tracking is active")
    expected = {f"{group}/{name}" for group, (_, names) in GROUPS.items() for name in names}
    with tarfile.open(ARCHIVE, "r:gz") as bundle:
        members = bundle.getmembers()
        if {member.name for member in members} != expected or any(not member.isfile() for member in members):
            raise RuntimeError("unexpected geometry-v2 archive members")

    model_path = AUDIO / "data/localization-calibration.json"
    model_hash = digest(model_path)
    backup = AUDIO / "backups" / time.strftime("before-geometry-v2-%Y%m%d-%H%M%S")
    backup.mkdir(parents=True)
    (backup / "calibration-state.json").write_text(json.dumps(calibration), encoding="utf-8")
    if model_path.is_file():
        shutil.copy2(model_path, backup / "active-model.json")
    for group, (root, names) in GROUPS.items():
        for name in names:
            source = root / name
            if source.is_file():
                target = backup / group / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
    try:
        run(DASHBOARD, "stop.sh")
        run(AUDIO, "stop.sh")
        with tarfile.open(ARCHIVE, "r:gz") as bundle:
            for group, (root, names) in GROUPS.items():
                for name in names:
                    target = root / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with bundle.extractfile(f"{group}/{name}") as source, target.open("wb") as output:
                        shutil.copyfileobj(source, output)
                    if target.suffix == ".py":
                        py_compile.compile(str(target), doraise=True)
        run(AUDIO, "run.sh")
        run(DASHBOARD, "run.sh")
        audio = get(8091, "/api/health")
        localization = get(8095, "/api/audio/localization")
        dashboard = get(8080, "/api/health")
        root = get(8091, "/")
        if audio.get("status") != "ok" or not (audio.get("input") or {}).get("online"):
            raise RuntimeError("audio service input did not recover")
        if not (localization.get("capture") or {}).get("online"):
            raise RuntimeError("localization capture did not recover")
        if digest(model_path) != model_hash:
            raise RuntimeError("active calibration model changed during source deployment")
        if "POST /api/audio/localization/geometry/commit" not in root.get("endpoints", []):
            raise RuntimeError("audio gateway does not expose geometry commit")
        print(json.dumps({"deployed": True, "backup": str(backup),
                          "model_unchanged_sha256": model_hash,
                          "audio_status": audio.get("status"),
                          "localization_scope": (localization.get("calibration") or {}).get("scope"),
                          "localization_pid": localization.get("pid"),
                          "dashboard_status": dashboard.get("status", "ok")}), flush=True)
    except Exception:
        for root in (DASHBOARD, AUDIO):
            try:
                run(root, "stop.sh")
            except Exception as error:
                print(f"recovery stop failed for {root}: {error}", flush=True)
        for group, (root, names) in GROUPS.items():
            for name in names:
                source = backup / group / name
                target = root / name
                if source.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                elif target.is_file():
                    target.unlink()
        run(AUDIO, "run.sh")
        run(DASHBOARD, "run.sh")
        print(json.dumps({"restored_backup": str(backup)}), flush=True)
        raise


if __name__ == "__main__":
    main()
