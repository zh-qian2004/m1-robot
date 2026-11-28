"""Install a backed-up ALSA sharing configuration and verify both consumers.

Run only on the robot, after uploading config/alsa-localization.conf and the
four staged vendor files to data/shared-capture-stage. Any validation failure
restores the original files and restarts the original media_audio process.
"""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path("/userdata/audio_service")
STAGE = ROOT / "data/shared-capture-stage"
TARGETS = {
    "media_audio.json": Path("/app/joyin/config/media_audio.json"),
    "run.sh": Path("/app/joyin/run.sh"),
    "watchdog.sh": Path("/app/joyin/watchdog.sh"),
    "ensure_media_audio.sh": Path("/userdata/developer/dashboard/scripts/ensure_media_audio.sh"),
}


def processes(executable=None, contains=None):
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode()
            binary = (entry / "exe").resolve()
        except (OSError, UnicodeError):
            continue
        if executable and str(binary) == executable:
            found.append(int(entry.name))
        elif contains and contains in command and int(entry.name) != os.getpid():
            # Match the actual shell executing watchdog.sh, not our ssh command.
            fields = command.split()
            if len(fields) > 1 and fields[1] == contains:
                found.append(int(entry.name))
    return found


def vendor_environment(pid):
    result = dict(os.environ)
    for part in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"):
        key, separator, value = part.partition(b"=")
        if separator and (key.startswith((b"ROS_", b"RMW_", b"FASTRTPS_"))
                          or key in (b"LD_LIBRARY_PATH", b"PYTHONPATH", b"AMENT_PREFIX_PATH", b"PATH")):
            result[key.decode()] = value.decode()
    return result


def terminate(pids):
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not any(Path(f"/proc/{pid}").exists() for pid in pids):
            return
        time.sleep(0.1)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def launch(environment, shared):
    environment = dict(environment)
    environment["ROS_DOMAIN_ID"] = "43"
    if shared:
        environment["ALSA_CONFIG_PATH"] = str(ROOT / "config/alsa-localization.conf")
    elif shared is False:
        environment.pop("ALSA_CONFIG_PATH", None)
    log = (ROOT / "logs/shared-capture-media.log").open("ab", buffering=0)
    started_at_ns = time.time_ns()
    process = subprocess.Popen(["taskset", "-c", "4", "/app/joyin/bin/media_audio"],
                               cwd="/app/joyin/bin", env=environment,
                               stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                               start_new_session=True)
    log.close()
    process.capture_started_at_ns = started_at_ns
    return process


def health():
    with urllib.request.urlopen("http://127.0.0.1:8091/api/audio/status", timeout=1) as response:
        return json.load(response)


def wait_for_capture(process):
    deadline = time.monotonic() + 18
    first = health()["capture"]["received_packets"]
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"media_audio exited with {process.returncode}")
        status = health()["capture"]
        source_ns = status.get("last_source_timestamp_ns") or 0
        frame_age = status.get("last_frame_age_ms")
        if (status["online"] and status["received_packets"] > first + 8
                and source_ns > process.capture_started_at_ns
                and isinstance(frame_age, (float, int)) and frame_age < 400):
            return status
        time.sleep(0.3)
    raise RuntimeError("mono capture did not resume after sharing change")


def restore(backup, environment):
    if not backup.is_absolute() or not all((backup / name).is_file() for name in TARGETS):
        raise RuntimeError("Restore requires an absolute complete backup directory")
    stop_worker = ROOT / "scripts/stop-localization.sh"
    if stop_worker.is_file():
        subprocess.run(["bash", str(stop_worker)], check=True, timeout=10)
    terminate(processes(executable="/app/joyin/bin/media_audio"))
    for name, target in TARGETS.items():
        shutil.copy2(backup / name, target)
    original = backup / "capture-environment.json"
    environment = dict(environment)
    if original.is_file():
        for key, value in json.loads(original.read_text()).items():
            if value is None:
                environment.pop(key, None)
            else:
                environment[key] = value
        process = launch(environment, None)
    else:
        process = launch(environment, False)
    return wait_for_capture(process)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--restore", type=Path)
    args = parser.parse_args()
    existing = processes(executable="/app/joyin/bin/media_audio")
    if len(existing) != 1:
        raise RuntimeError(f"Expected exactly one media_audio process, found {existing}")
    environment = vendor_environment(existing[0])
    try:
        alsa_entry = [part for part in Path(f"/proc/{existing[0]}/environ").read_bytes().split(b"\0")
                      if part.startswith(b"ALSA_CONFIG_PATH=")]
        original_alsa = alsa_entry[0].split(b"=", 1)[1].decode() if alsa_entry else None
    except OSError:
        original_alsa = None
    if not args.restore and original_alsa == str(ROOT / "config/alsa-localization.conf"):
        if json.loads(TARGETS["media_audio.json"].read_text())["audio"]["capture_Baidu"]["device"] == "m1_shared_capture":
            print(json.dumps({"already_installed": True, "media_pid": existing[0], "capture": health()["capture"]}))
            return
    if args.restore and (not args.restore.is_absolute()
                         or not all((args.restore / name).is_file() for name in TARGETS)):
        raise RuntimeError("Restore requires an absolute complete backup directory")
    watchdogs = processes(contains="/app/joyin/watchdog.sh")
    backup = ROOT / "backups" / time.strftime("before-shared-capture-%Y%m%d-%H%M%S")
    backup.mkdir(parents=True)
    watchdogs_stopped = False
    try:
        terminate(watchdogs)
        watchdogs_stopped = bool(watchdogs)
        if args.restore:
            print(json.dumps({"restored": str(args.restore), "capture": restore(args.restore, environment)}))
            return
        for name, target in TARGETS.items():
            if not (STAGE / name).is_file():
                raise RuntimeError(f"Missing staged file: {name}")
            shutil.copy2(target, backup / name)
        (backup / "capture-environment.json").write_text(json.dumps({
            "ALSA_CONFIG_PATH": original_alsa, "ROS_DOMAIN_ID": environment.get("ROS_DOMAIN_ID", "43"),
        }))
        baseline = health()["capture"]
        if not baseline["online"]:
            raise RuntimeError("Existing audio capture is offline")
        terminate(existing)
        for name, target in TARGETS.items():
            shutil.copyfile(STAGE / name, target)
        process = launch(environment, True)
        status = wait_for_capture(process)
        # A second independent reader must succeed while the vendor is alive.
        reader_env = dict(environment, ALSA_CONFIG_PATH=str(ROOT / "config/alsa-localization.conf"))
        probe_code = """
import json, sys, time
sys.path.insert(0, '/userdata/audio_service/src')
from localization.capture import AlsaSharedCapture
reader = AlsaSharedCapture()
counts = {'chunks': 0, 'nonzero_chunks': 0}
def on_chunk(samples, metadata):
    counts['chunks'] += 1
    counts['nonzero_chunks'] += bool(samples.any())
reader.start(on_chunk)
deadline = time.monotonic() + 5
while counts['chunks'] < 24 and time.monotonic() < deadline:
    time.sleep(.05)
status = reader.snapshot()
reader.stop()
print(json.dumps({'counts': counts, 'capture': status}))
if counts['chunks'] < 24 or not counts['nonzero_chunks'] or not status['online']:
    sys.exit(2)
"""
        probe = subprocess.run([sys.executable, "-c", probe_code],
                               env=reader_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)
        if probe.returncode != 0:
            raise RuntimeError(f"Second capture reader failed (exit {probe.returncode}): "
                               + probe.stdout.decode(errors="replace") + probe.stderr.decode(errors="replace"))
        raw_capture = json.loads(probe.stdout)
        status = wait_for_capture(process)
        (ROOT / "data/shared-capture-installed.json").write_text(json.dumps({
            "backup": str(backup), "installed_at": time.time(), "media_pid": process.pid,
            "capture_device": "m1_shared_capture", "channels": [0, 2, 3],
        }), encoding="utf-8")
        print(json.dumps({"installed": True, "backup": str(backup), "media_pid": process.pid,
                          "capture": status, "raw_capture": raw_capture}), flush=True)
    except Exception:
        if all((backup / name).exists() for name in TARGETS):
            print(json.dumps({"rollback_capture": restore(backup, environment)}), flush=True)
        raise
    finally:
        if watchdogs_stopped:
            subprocess.Popen(["/bin/bash", "/app/joyin/watchdog.sh", "10"],
                             env=environment, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)


if __name__ == "__main__":
    main()
