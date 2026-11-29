#!/usr/bin/env python3
"""Finite head-only converter check on the robot; no audio or base command.

Run after stopping the voice Agent, with HeadOnly/FullPlan disabled. The default
is a plan. --execute sends 0, -38, 0, +38, 0 degrees through the vendor converter
and saves raw pose timing. A published command alone never passes a pose check.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'src'))
from control_audit import ControlAudit
from head_command import HeadCommand


def get(path):
    with urllib.request.urlopen('http://127.0.0.1:8080'+path, timeout=2) as response:
        return json.load(response)


def observe():
    head = get('/api/approach/sensors').get('sensors', {}).get('head', {})
    return head


def guard():
    state = get('/api/audio/head-tracking')
    vendor = state.get('vendor') or {}
    preflight = get('/api/approach/preflight')
    if (state.get('enabled') or vendor.get('owns_session') or vendor.get('active')
            or vendor.get('full_tracking_active') or preflight['controller'].get('active')
            or preflight['native_session'].get('active')):
        raise RuntimeError('Another head or approach owner is active')
    return preflight


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--yaw', type=float, action='append', help='Repeat for a finite custom pose sequence')
    parser.add_argument('--pitch', type=float, default=0.)
    parser.add_argument('--expected-pitch', type=float)
    parser.add_argument('--pitch-tolerance', type=float, default=.5)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    poses = args.yaw or [0., -38., 0., 38., 0.]
    if len(poses) > 5:
        parser.error('at most five poses per verification')
    report = {'purpose':'verify vendor high-level head conversion and settle timing',
        'started_at_unix':time.time(), 'planned_yaw_deg':poses, 'pitch_command_deg':args.pitch,
        'expected_feedback_pitch_deg':args.expected_pitch, 'pitch_tolerance_deg':args.pitch_tolerance,
        'base_commands':False, 'audio_recorded':False, 'audio_played':False,
        'version_sha256':hashlib.sha256((ROOT/'src/head_command.py').read_bytes()).hexdigest(),
        'poses':[], 'physical_arrival_verified':False, 'executed':args.execute}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    command = HeadCommand(ControlAudit(str(args.output.with_suffix('.commands.jsonl'))))
    try:
        if args.execute:
            initial = guard()
            report['business_before'] = initial.get('sensors', {}).get('business')
            command.start()
            # Discovery only: no output until an actual pose is submitted.
            for yaw in poses:
                guard()
                submitted = command.move(yaw, args.pitch, timeout=5)
                deadline = time.monotonic()+4
                stable = None
                stable_pose = None
                row = {'yaw_command_deg':yaw, 'submitted':submitted, 'samples':[], 'confirmed':False}
                report['poses'].append(row)
                while time.monotonic() < deadline:
                    head = observe()
                    now = time.monotonic()
                    row['samples'].append({key:head.get(key) for key in
                        ('yaw_deg','pitch_deg','received_mono','sequence')})
                    good = (isinstance(head.get('yaw_deg'), (int,float))
                        and isinstance(head.get('received_mono'), (int,float))
                        and 0 <= now-head['received_mono'] <= .5
                        and head['received_mono'] > submitted['submitted_mono']
                        and abs(head['yaw_deg']-yaw) <= 3)
                    if args.expected_pitch is not None:
                        good = good and isinstance(head.get('pitch_deg'), (int,float)) and abs(
                            head['pitch_deg']-args.expected_pitch) <= args.pitch_tolerance
                    pose = (head.get('yaw_deg'), head.get('pitch_deg'))
                    if good and stable_pose is not None:
                        good = all(isinstance(value, (int,float)) and abs(value-reference) <= .5
                                   for value, reference in zip(pose, stable_pose))
                    if not good:
                        stable, stable_pose = None, None
                    elif stable is None:
                        stable, stable_pose = now, pose
                    if stable is not None and now-stable >= .3:
                        row.update(confirmed=True, elapsed_ms=(now-submitted['submitted_mono'])*1000,
                                   final_head=head)
                        break
                    time.sleep(.1)
                if not row['confirmed']:
                    raise RuntimeError('Head pose did not settle within four seconds')
            report['passed'] = all(row['confirmed'] for row in report['poses'])
    except Exception as error:
        report.update(passed=False, error=str(error))
        if args.execute and report['poses']:
            try:
                guard()
                report['recovery'] = command.move(0., args.pitch, timeout=3)
            except Exception as recovery_error:
                report['recovery_error'] = str(recovery_error)
    finally:
        command.close()
        report['completed_at_unix'] = time.time()
        args.output.write_text(json.dumps(report, indent=2)+'\n', encoding='utf-8')
    print(json.dumps({key:report.get(key) for key in ('executed','passed','error')}))
    return 1 if report.get('passed') is False else 0


if __name__ == '__main__':
    raise SystemExit(main())
