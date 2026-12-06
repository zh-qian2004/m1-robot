#!/usr/bin/env python3
"""Build a candidate audio_track_main with external head ownership in FullPlan.

The audited build calls a shared head-only runtime from both actions. FullPlan's
start call publishes yaw=0 and creates the head-command timer. Its stop call
publishes the reset pose. Skip those two call sites in FullPlan so HeadOnly
can still use the shared functions. The other FullPlan callbacks, including
the planner timer and stop teardown, stay in place.

The input is read-only. This script only writes a new candidate file.
"""

import argparse
import hashlib
from pathlib import Path


ORIGINAL_SHA256 = "5fb4256ba1158015ad8adfa7248e15b8c4f8f54d4b06fac59aabfac64474b202"
NOP = bytes.fromhex("1f2003d5")
FULLPLAN_HEAD_CALLS = {
    0x53A34: bytes.fromhex("53feff97"),  # startPlannerRuntime -> startHeadMotionRuntime
    0x5453C: bytes.fromhex("48fcff97"),  # stopPlannerRuntime -> stopHeadMotionRuntime
}


def patch(source, target):
    data = bytearray(source.read_bytes())
    if hashlib.sha256(data).hexdigest() != ORIGINAL_SHA256:
        raise ValueError("Unsupported vendor audio_track_main build")
    for offset, original in FULLPLAN_HEAD_CALLS.items():
        if data[offset:offset + 4] != original:
            raise ValueError(f"Unexpected instruction at {offset:#x}")
        data[offset:offset + 4] = NOP
    with target.open("xb") as output:
        output.write(data)
    return hashlib.sha256(data).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    print(patch(args.source, args.target))
