#!/usr/bin/env python3
"""User-initiated recovery control for the robot microphone input service.

Starting port 8093 begins live microphone capture into the service's bounded
ring buffer.  For that reason this wrapper never starts it implicitly: it
explains the effect, shows the stop command, and waits for an explicit token.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys


REMOTE_ROOT = "/userdata/audio_service"
STATUS_COMMAND = (
    "if curl -fsS --max-time 2 http://127.0.0.1:8093/api/health 2>/dev/null "
    "| grep -q '\"service\":\"audio_input_service\"'; then "
    "printf 'RUNNING\\n'; else printf 'STOPPED\\n'; fi"
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="交互式查看、启动或停止机器人 8093 音频输入服务。"
    )
    parser.add_argument("--host", default="192.168.137.169")
    parser.add_argument("--user", default="root")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--start", action="store_true", help="确认后启动实时麦克风输入服务")
    action.add_argument("--stop", action="store_true", help="确认后停止实时麦克风输入服务")
    action.add_argument("--status", action="store_true", help="只读查询服务状态（默认）")
    return parser.parse_args(argv)


def _validate_target(host: str, user: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", host):
        raise ValueError("invalid SSH host")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", user):
        raise ValueError("invalid SSH user")


def run_remote(host: str, user: str, command: str) -> subprocess.CompletedProcess[str]:
    _validate_target(host, user)
    return subprocess.run(
        [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=8",
            "-o", "StrictHostKeyChecking=yes",
            f"{user}@{host}",
            command,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )


def read_status(host: str, user: str) -> str:
    result = run_remote(host, user, STATUS_COMMAND)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or f"ssh exit {result.returncode}"
        raise RuntimeError(f"无法查询 8093 服务：{detail}")
    return "RUNNING" if result.stdout.strip() == "RUNNING" else "STOPPED"


def _confirm(token: str) -> bool:
    try:
        return input(f"输入 {token} 继续，直接回车或 Ctrl+C 取消：").strip() == token
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def _print_result(result: subprocess.CompletedProcess[str]) -> None:
    if result.stdout.strip():
        print(result.stdout.strip())
    if result.stderr.strip():
        print(result.stderr.strip(), file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        status = read_status(args.host, args.user)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2

    print(f"机器人 {args.host} 的 audio_input_service：{status}")
    if not args.start and not args.stop:
        return 0

    stop_command = (
        f'python "D:/projects/m1-robot/audio_service/scripts/manage-input-service.py" '
        f"--host {args.host} --stop"
    )
    if args.start:
        if status == "RUNNING":
            print("服务已在运行；没有执行新的启动操作。")
            print(f"停止方式：{stop_command}")
            return 0
        print("用途：恢复 8093 音频事件元数据链路，供后续时间线闭环验证。")
        print("影响：确认后机器人会开始读取实时麦克风帧；本步骤不要求任何人说话。")
        print(f"停止方式：{stop_command}")
        if not _confirm("START"):
            print("已取消；没有启动麦克风输入服务。")
            return 1
        command = f"bash {REMOTE_ROOT}/scripts/run-input.sh"
        expected = "RUNNING"
    else:
        if status == "STOPPED":
            print("服务已停止；没有执行操作。")
            return 0
        print("用途：停止 8093 实时麦克风输入和事件元数据服务。")
        if not _confirm("STOP"):
            print("已取消；服务保持运行。")
            return 1
        command = f"bash {REMOTE_ROOT}/scripts/stop-input.sh"
        expected = "STOPPED"

    try:
        result = run_remote(args.host, args.user, command)
        _print_result(result)
        if result.returncode:
            return result.returncode
        final_status = read_status(args.host, args.user)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2
    print(f"操作后状态：{final_status}")
    if final_status != expected:
        print(f"错误：预期 {expected}，实际 {final_status}", file=sys.stderr)
        return 3
    if args.start:
        print(f"需要停止时运行：{stop_command}")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
