#!/usr/bin/env python3
"""Run the high-signal offline checks used during normal development."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]


def run(label: str, command: list[str]) -> float:
    print(f"\n[{label}] {' '.join(command)}", flush=True)
    started = time.perf_counter()
    completed = subprocess.run(command, cwd=ROOT)
    elapsed = time.perf_counter() - started
    print(f"[{label}] exit={completed.returncode} elapsed={elapsed:.2f}s", flush=True)
    if completed.returncode:
        raise SystemExit(completed.returncode)
    return elapsed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the fast, offline regression set (target: at most 15 seconds)."
    )
    parser.add_argument(
        "--python",
        type=Path,
        default=ROOT / ".test-venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"),
    )
    args = parser.parse_args(argv)
    python = args.python.resolve()
    if not python.is_file():
        parser.error(f"test interpreter does not exist: {python}")
    node = shutil.which("node")
    if not node:
        parser.error("node is not available on PATH")

    started = time.perf_counter()
    durations = []
    durations.append(run("docs", [sys.executable, "scripts/check_docs_links.py"]))
    durations.append(run("python", [
        str(python), "-m", "pytest", "-q",
        "audio_service/tests/test_speaker_gate.py",
        "audio_service/tests/test_shared_audio_window.py",
        "dashboard/tests/test_approach_person.py",
        "dashboard/tests/test_interaction_ros.py",
        "dashboard/tests/test_camera_stream.py",
        "vision_service/tests/test_expression.py",
    ]))
    dashboard_tests = [
        str(path.relative_to(ROOT))
        for path in sorted((ROOT / "dashboard" / "tests").iterdir())
        if path.suffix in (".js", ".cjs")
    ]
    durations.append(run("dashboard-ui", [node, "--test", *dashboard_tests]))
    durations.append(run("agent", [node, "--test",
        "deploy/audio-agent-edge/test/approach-lifecycle.test.mjs",
        "deploy/audio-agent-edge/test/audio-output-preconnect.test.mjs",
        "deploy/audio-agent-edge/test/sound-gaze-target-tool.test.mjs",
        "deploy/audio-agent-edge/test/speaker-turn-store.test.mjs",
        "deploy/audio-agent-edge/test/tool-routing-contract.test.mjs",
    ]))
    elapsed = time.perf_counter() - started
    print(f"\nfast regression passed: {sum(durations):.2f}s command time, {elapsed:.2f}s wall time")
    if elapsed > 15:
        print("warning: the 15-second development target was exceeded on this machine")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
