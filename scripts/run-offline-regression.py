#!/usr/bin/env python3
"""Run service suites in isolated processes; never contacts or moves a robot."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]

# Keep tests in place so their fixture paths and direct pytest invocation still work.
# New tests run in the service suite unless explicitly classified here.
EXPERIMENTS = {
    "audio": (
        "analyze_localization_recordings", "calibrate_localization_cli",
        "collect_audio_pipeline_timing", "collect_localization_steering_cli",
        "compare_localization_methods", "generate_external_timing_signal",
        "geometry_calibration*", "localization_analysis_selection", "localization_calibration_quality",
        "localization_channel_audit", "localization_development_collection",
        "localization_fusion*", "localization_independent_verification",
        "localization_plan_collection", "localization_playback", "localization_recording",
        "localization_rotation_plan", "localization_sampling_plan", "localization_srp_*",
        "localization_steering_analysis", "localization_verification_v3", "speaker_dataset_capture",
    ),
    "dashboard-python": (
        "experimental_*", "analyze_approach_calibration", "audit_live_horizontal_association",
        "analyze_lidar_person_session", "build_static_approach_profile",
        "collect_approach_calibration", "approach_perception", "approach_route",
        "person_fusion", "visual_aim",
    ),
}


def suite_paths(name, directory, suite):
    if suite == "all":
        return [directory]
    experiments = sorted({p.relative_to(ROOT).as_posix()
                          for pattern in EXPERIMENTS.get(name, ())
                          for p in (ROOT / directory).glob(f"test_{pattern}.py")})
    if suite == "experiments":
        return experiments
    return [directory, *(f"--ignore={path}" for path in experiments)]


def junit_summary(path):
    root = ET.parse(path).getroot()
    suites = [root] if root.tag.rsplit("}", 1)[-1] == "testsuite" else root.findall(".//testsuite")
    totals = {
        key: sum(int(float(suite.attrib.get(key, 0))) for suite in suites)
        for key in ("tests", "failures", "errors", "skipped")
    }
    testcases = sum(1 for suite in suites for _ in suite.findall(".//testcase"))
    totals.update({
        "testcases": testcases,
        "subtests": max(0, totals["tests"] - testcases),
        "passed": max(0, testcases - totals["failures"] - totals["errors"] - totals["skipped"]),
    })
    return totals


def run(name, command, output, junit=None):
    completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
    log = output / f"{name}.log"
    log.write_text(completed.stdout + ("\n[stderr]\n" + completed.stderr if completed.stderr else ""), encoding="utf-8")
    result = {"name": name, "category": "offline_simulated", "command": command,
              "exit_code": completed.returncode, "log": str(log.relative_to(ROOT))}
    if junit and junit.is_file():
        result.update(junit_summary(junit)); result["junit"] = str(junit.relative_to(ROOT))
    return result


def run_ui_and_supervisor(python, output, results):
    node_tests = [str(path) for path in sorted((ROOT / "dashboard" / "tests").iterdir())
                  if path.suffix in (".js", ".cjs")]
    results.append(run("dashboard-ui", ["node", "--test", *node_tests], output))
    if platform.system() == "Linux":
        junit = output / "edge-supervisor.xml"
        results.append(run("edge-supervisor", [str(python), "-m", "pytest", "-q",
            "deploy/audio-agent-edge/test_edge_supervisor.py", f"--junitxml={junit}"], output, junit))
    else:
        results.append({"name": "edge-supervisor", "category": "linux_only", "skipped": 1,
                        "exit_code": None, "reason": "requires fcntl and the Linux supervisor runtime"})


def main(argv=None):
    parser = argparse.ArgumentParser(description="隔离运行跨服务离线回归，并输出机器可读摘要。")
    parser.add_argument("--python", type=Path,
                        default=ROOT / ".test-venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--suite", choices=("service", "experiments", "all"), default="service",
                        help="日常服务回归、实验和标定回归，或完整离线回归")
    args = parser.parse_args(argv)
    python = args.python.resolve()
    if not python.is_file():
        parser.error(f"隔离测试解释器不存在：{python}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output = (args.output or ROOT / "artifacts" / f"offline-regression-{stamp}").resolve()
    output.mkdir(parents=True, exist_ok=False)
    results = []
    for name, tests in (("audio", "audio_service/tests"), ("dashboard-python", "dashboard/tests"),
                        ("vision", "vision_service/tests")):
        paths = suite_paths(name, tests, args.suite)
        if not paths:
            continue
        junit = output / f"{name}.xml"
        results.append(run(name, [str(python), "-m", "pytest", "-q", *paths,
                                  f"--junitxml={junit}"], output, junit))
    if args.suite != "experiments":
        run_ui_and_supervisor(python, output, results)
    summary = {"schema": "m1-offline-cross-service-regression/v1", "generated_at": datetime.now(timezone.utc).isoformat(),
               "suite": args.suite,
               "scope": "offline_simulated_only", "robot_contacted": False, "active_motion_tests": False,
               "python": str(python), "platform": platform.platform(), "results": results,
               "passed": all(item["exit_code"] in (0, None) for item in results),
               "limitations": ["Read-only robot and active-motion suites are intentionally separate.",
                               "Edge supervisor executes only on Linux; Windows records an explicit platform skip.",
                               "Harness contract tests require the immutable Harness release source and are not inferred from scratch copies."]}
    path = output / "summary.json"
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(output), "suite": args.suite, "passed": summary["passed"],
                      "results": [{key: item.get(key) for key in ("name", "exit_code", "tests", "testcases",
                                                                   "subtests", "passed", "failures", "errors", "skipped")}
                                  for item in results]}, ensure_ascii=False, indent=2))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
